"""Apply prepared COPY content through SDK sessions and the live filesystem API."""

from __future__ import annotations

import asyncio
import copy
import posixpath
import tarfile
import time
from collections.abc import Callable, Generator
from dataclasses import dataclass
from typing import IO

from contree_client.models import EventDataStream, FileItem, InstanceResultState

from contree_sdk.exceptions import DockerBuildError
from contree_sdk.execution import RunRequest
from contree_sdk.session.base import exit_code_of
from contree_sdk.session.cleanup import owned_async_operation, owned_operation
from contree_sdk.session.contracts import AsyncOperationContract, OperationContract
from contree_sdk.store import JSONValue

from .archive import ArchiveBuffer, ArchiveEntry, ArchiveInfo, rewrite_image_archive
from .context import AsyncBuildContext, BuildContext, PendingFile, upload_file_spec_for
from .copy_layer import remaining
from .kw_run import check_success, require_session, require_session_async
from .metadata import inspect_destination, inspect_destination_async, restore_metadata, restore_metadata_async


MAX_ARCHIVE_ENTRIES = 10_000
SPOOL_MAX_MEMORY = 8 * 1024 * 1024


@dataclass(frozen=True)
class StagedArchive:
    """Borrow a remote upload reference and keep restoration metadata in process memory."""

    path: str
    file_uuid: str
    sha256: str
    info: ArchiveInfo
    owner: tuple[int, int] | None = None
    preserve_root: bool = True

    def validate(self) -> None:
        validate_archive_entries(self.info)

    def cache_repr(self) -> dict[str, JSONValue]:
        self.validate()
        return {
            "archive": self.sha256,
            "path": self.path,
            "owner": list(self.owner) if self.owner is not None else None,
            "preserve_root": self.preserve_root,
            "metadata": [
                [entry.path, entry.uid, entry.gid, entry.mode, entry.is_symlink, entry.is_directory]
                for entry in self.info.entries
            ],
        }


@dataclass(frozen=True)
class StagedLink:
    """Keep one deferred remote link operation in process memory until materialization."""

    path: str
    target: str
    symbolic: bool
    uid: int
    gid: int
    mode: int = 0

    def cache_repr(self) -> dict[str, JSONValue]:
        return {
            "link": self.path,
            "target": self.target,
            "symbolic": self.symbolic,
            "uid": self.uid,
            "gid": self.gid,
            "mode": self.mode,
        }


@dataclass(frozen=True)
class ArchiveUpload:
    """Borrow one seekable stream for upload while its generator remains suspended."""

    content: IO[bytes]
    path: str
    info: ArchiveInfo
    owner: tuple[int, int] | None
    preserve_root: bool
    file_entry: ArchiveEntry | None = None


def default_archive_buffer() -> IO[bytes]:
    return ArchiveBuffer(max_size=SPOOL_MAX_MEMORY)


def validate_archive_entries(info: ArchiveInfo) -> None:
    if len(info.entries) > MAX_ARCHIVE_ENTRIES:
        raise ValueError(
            f"COPY archive has {len(info.entries)} entries; the guest limit is "
            f"{MAX_ARCHIVE_ENTRIES}, including the directory root header"
        )


def archive_parts(
    content: IO[bytes],
    info: ArchiveInfo,
    path: str,
    owner: tuple[int, int] | None,
    *,
    preserve_root: bool = True,
    buffer_factory: Callable[[], IO[bytes]] = default_archive_buffer,
) -> Generator[ArchiveUpload | StagedLink, None, None]:
    """Split root extraction into API-compatible uploads and deferred link operations.

    Child archives use temporary local spools, closed when iteration exits.
    Override ``BuildContext.create_archive_buffer`` or its async counterpart
    through ``context_class`` to provide another seekable stream. See the
    building-images guide for a replacement example. Input streams remain borrowed.

    Yields:
        Upload streams valid until the next iteration, or deferred links.

    Raises:
        ValueError: An outgoing archive exceeds the service entry limit or contains missing content.

    """
    if path != "/":
        validate_archive_entries(info)
        yield ArchiveUpload(content, path, info, owner, preserve_root)
        return
    metadata = {entry.path: entry for entry in info.entries}
    links: list[StagedLink] = []
    deferred_links: set[str] = set()
    with tarfile.open(fileobj=content, mode="r:") as source:
        groups: dict[str, list[tarfile.TarInfo]] = {}
        for member in source.getmembers():
            name = posixpath.normpath(member.name)
            if name == ".":
                continue
            entry = metadata[name]
            uid, gid = owner or (entry.uid, entry.gid)
            root = name.split("/", 1)[0]
            if "/" not in name and member.issym():
                links.append(StagedLink("/" + name, member.linkname, True, uid, gid))
            elif member.islnk() and (member.linkname.split("/", 1)[0] != root or member.linkname in deferred_links):
                deferred_links.add(name)
                links.append(StagedLink("/" + name, "/" + member.linkname, False, uid, gid, entry.mode))
            elif "/" not in name and member.isreg():
                extracted = source.extractfile(member)
                if extracted is None:
                    raise ValueError(f"COPY archive has no content for {name}")
                with extracted:
                    yield ArchiveUpload(extracted, "/" + name, info, owner, preserve_root, entry)
            else:
                groups.setdefault(root, []).append(member)
        add_link_parents(groups, links)
        for root, members in groups.items():
            with (
                buffer_factory() as subtree,
                buffer_factory() as prepared,
            ):
                write_subtree(source, subtree, members, metadata)
                child_info = rewrite_image_archive(subtree, prepared)
                yield from archive_parts(
                    prepared, child_info, "/" + root, owner, preserve_root=False, buffer_factory=buffer_factory
                )
    yield from links


def add_link_parents(groups: dict[str, list[tarfile.TarInfo]], links: list[StagedLink]) -> None:
    names_by_root = {root: {posixpath.normpath(member.name) for member in members} for root, members in groups.items()}
    for link in links:
        parents = link.path.lstrip("/").split("/")[:-1]
        if not parents:
            continue
        members = groups.setdefault(parents[0], [])
        names = names_by_root.setdefault(parents[0], set())
        for index in range(1, len(parents) + 1):
            name = "/".join(parents[:index])
            if name not in names:
                parent = tarfile.TarInfo(name)
                parent.type = tarfile.DIRTYPE
                parent.mode = 0o755
                members.insert(index - 1, parent)
                names.add(name)


def write_subtree(
    source: tarfile.TarFile, output: IO[bytes], members: list[tarfile.TarInfo], metadata: dict[str, ArchiveEntry]
) -> None:
    with tarfile.open(fileobj=output, mode="w") as archive:
        for member in members:
            entry = metadata.get(posixpath.normpath(member.name))
            restored = copy.copy(member)
            if entry is not None:
                restored.uid, restored.gid, restored.mode = entry.uid, entry.gid, entry.mode
            if member.isreg():
                extracted = source.extractfile(member)
                if extracted is None:
                    raise ValueError(f"COPY archive has no content for {member.name}")
                with extracted:
                    archive.addfile(restored, extracted)
            else:
                archive.addfile(restored)
    output.seek(0)


def record_upload(ctx: BuildContext | AsyncBuildContext, part: ArchiveUpload, file_uuid: str, sha256: str) -> None:
    if part.file_entry is None:
        ctx.archives.append(StagedArchive(part.path, file_uuid, sha256, part.info, part.owner, part.preserve_root))
        return
    entry = part.file_entry
    uid, gid = part.owner or (entry.uid, entry.gid)
    ctx.pending.append(
        PendingFile(
            part.path, file_uuid, sha256, uid, gid, f"{entry.mode:04o}", replace_existing=part.info.is_directory
        )
    )


def stage_archive(
    ctx: BuildContext,
    content: IO[bytes],
    info: ArchiveInfo,
    path: str,
    owner: tuple[int, int] | None,
    *,
    preserve_root: bool = True,
) -> None:
    parts = archive_parts(
        content, info, path, owner, preserve_root=preserve_root, buffer_factory=ctx.create_archive_buffer
    )
    try:
        for part in parts:
            if isinstance(part, StagedLink):
                ctx.archives.append(part)
            else:
                stored = ctx.client.ensure_file(part.content)
                record_upload(ctx, part, str(stored.uuid), str(stored.sha256))
    finally:
        parts.close()


async def stage_archive_async(
    ctx: AsyncBuildContext,
    content: IO[bytes],
    info: ArchiveInfo,
    path: str,
    owner: tuple[int, int] | None,
    *,
    preserve_root: bool = True,
) -> None:
    parts = archive_parts(
        content, info, path, owner, preserve_root=preserve_root, buffer_factory=ctx.create_archive_buffer
    )
    try:
        for part in parts:
            if isinstance(part, StagedLink):
                ctx.archives.append(part)
            else:
                stored = await ctx.client.ensure_file(part.content)
                record_upload(ctx, part, str(stored.uuid), str(stored.sha256))
    finally:
        parts.close()


def transfer_request(ctx: BuildContext | AsyncBuildContext, pending: list[PendingFile]) -> RunRequest:
    return RunRequest(
        command="",
        files={item.instance_path: upload_file_spec_for(item) for item in pending} or None,
        uid=0,
        gid=0,
        hostname="linuxkit",
        env=dict(ctx.env) or None,
        cwd=ctx.workdir or None,
        preserve_env=True,
        preserve_cwd=True,
        timeout=ctx.timeout or None,
    )


def wait_ready(operation: OperationContract, deadline: float | None) -> None:
    events = operation.events(timeout=remaining(deadline))
    try:
        for event in events:
            if event.type == "lifecycle" and event.spid == 1:
                return
            if event.type == "completion":
                break
    finally:
        close = getattr(events, "close", None)
        if close is not None:
            close()
    raise DockerBuildError("COPY instance stopped before lifecycle readiness")


async def wait_ready_async(operation: AsyncOperationContract, deadline: float | None) -> None:
    events = operation.events(timeout=remaining(deadline))
    try:
        async for event in events:
            if event.type == "lifecycle" and event.spid == 1:
                return
            if event.type == "completion":
                break
    finally:
        close = getattr(events, "aclose", None)
        if close is not None:
            await close()
    raise DockerBuildError("COPY instance stopped before lifecycle readiness")


def run_metadata_command(
    ctx: BuildContext, operation: OperationContract, command: str, args: list[str], *, deadline: float | None = None
) -> None:
    if deadline is None:
        deadline = time.monotonic() + ctx.timeout if ctx.timeout else None
    remaining(deadline)
    process = operation.run(command, args=args, shell=False, cwd="/", uid=0, gid=0)
    for event in operation.events(spid=process.spid, timeout=remaining(deadline)):
        if event.type in {"stdout", "stderr"} and isinstance(event.data, EventDataStream):
            ctx.emit_event("stdout" if event.type == "stdout" else "stderr", data=event.data.as_bytes())
        if event.type == "exit":
            break
    result = process.wait(timeout=remaining(deadline))
    check_success(result, (command, *args), False)
    if exit_code_of(result) is None:
        raise DockerBuildError("COPY metadata command completed without an exit code")
    if isinstance(result.state, InstanceResultState) and result.state.timed_out is True:
        raise DockerBuildError("COPY metadata command timed out")


async def run_metadata_command_async(
    ctx: AsyncBuildContext,
    operation: AsyncOperationContract,
    command: str,
    args: list[str],
    *,
    deadline: float | None = None,
) -> None:
    if deadline is None:
        deadline = time.monotonic() + ctx.timeout if ctx.timeout else None
    process = await asyncio.wait_for(
        operation.run(command, args=args, shell=False, cwd="/", uid=0, gid=0), remaining(deadline)
    )
    async for event in operation.events(spid=process.spid, timeout=remaining(deadline)):
        if event.type in {"stdout", "stderr"} and isinstance(event.data, EventDataStream):
            await ctx.emit_event("stdout" if event.type == "stdout" else "stderr", data=event.data.as_bytes())
        if event.type == "exit":
            break
    result = await process.wait(timeout=remaining(deadline))
    check_success(result, (command, *args), False)
    if exit_code_of(result) is None:
        raise DockerBuildError("COPY metadata command completed without an exit code")
    if isinstance(result.state, InstanceResultState) and result.state.timed_out is True:
        raise DockerBuildError("COPY metadata command timed out")


def replacement_commands(item: PendingFile, existing: FileItem | None) -> list[tuple[str, list[str]]]:
    uid, gid, mode = (
        (existing.uid, existing.gid, existing.mode & 0o7777)
        if existing is not None and existing.is_regular
        else (0, 0, 0o644)
    )
    commands = []
    changed_owner = (item.uid, item.gid) != (uid, gid)
    if changed_owner:
        commands.append(("chown", ["-h", f"{item.uid}:{item.gid}", item.instance_path]))
    if int(item.mode, 8) != mode or (changed_owner and mode & 0o6000):
        commands.append(("chmod", [item.mode, item.instance_path]))
    return commands


def link_commands(link: StagedLink) -> list[tuple[str, list[str]]]:
    flags = "-sfnT" if link.symbolic else "-fT"
    commands = [("ln", [flags, "--", link.target, link.path])]
    if link.uid or link.gid:
        commands.append(("chown", ["-h", f"{link.uid}:{link.gid}", link.path]))
    if not link.symbolic and link.mode & 0o7000:
        commands.append(("chmod", [f"{link.mode:o}", link.path]))
    return commands


def apply_transfers(ctx: BuildContext, *, branch: str) -> None:
    for archive in ctx.archives:
        if isinstance(archive, StagedArchive):
            archive.validate()
    session = require_session(ctx.session)
    deadline = time.monotonic() + ctx.timeout if ctx.timeout else None
    listings: dict[str, dict[str, FileItem]] = {}
    startup = [
        item
        for item in ctx.pending
        if not item.replace_existing or inspect_destination(ctx, item.instance_path, listings) is None
    ]
    operation = session.spawn_request(transfer_request(ctx, startup))
    with owned_operation(operation), operation:
        if ctx.progress.current is not None:
            ctx.progress.current.operation_uuid = operation.uuid
        ctx.emit_event("operation_started")
        wait_ready(operation, deadline)
        startup_paths = {item.instance_path for item in startup}
        for item in ctx.pending:
            if item.instance_path in startup_paths:
                continue
            remaining(deadline)
            ctx.client.apply_instance_file(
                operation.uuid, item.file_uuid, item.instance_path, unpack=False, replace=True
            )
            for command, args in replacement_commands(item, inspect_destination(ctx, item.instance_path, listings)):
                run_metadata_command(ctx, operation, command, args, deadline=deadline)
        for archive in ctx.archives:
            if isinstance(archive, StagedLink):
                for command, args in link_commands(archive):
                    run_metadata_command(ctx, operation, command, args, deadline=deadline)
            else:
                remaining(deadline)
                ctx.client.apply_instance_file(
                    operation.uuid, archive.file_uuid, archive.path, unpack=True, replace=True, merge=True
                )
                restore_metadata(ctx, operation, archive, deadline=deadline)
        remaining(deadline)
        operation.signal("SIGTERM", spid=1)
        result = operation.wait(timeout=remaining(deadline))
        if ctx.progress.current is not None:
            ctx.progress.current.result = result
    entry = session.commit_result(operation, title="COPY", data={"docker_hash": branch, "docker_copy_complete": True})
    if entry is None:
        raise DockerBuildError("COPY result was not saved by the session")


async def apply_transfers_async(ctx: AsyncBuildContext, *, branch: str) -> None:
    for archive in ctx.archives:
        if isinstance(archive, StagedArchive):
            archive.validate()
    session = require_session_async(ctx.session)
    deadline = time.monotonic() + ctx.timeout if ctx.timeout else None
    listings: dict[str, dict[str, FileItem]] = {}
    startup = [
        item
        for item in ctx.pending
        if not item.replace_existing or await inspect_destination_async(ctx, item.instance_path, listings) is None
    ]
    operation = await session.spawn_request(transfer_request(ctx, startup))
    async with owned_async_operation(operation), operation:
        if ctx.progress.current is not None:
            ctx.progress.current.operation_uuid = operation.uuid
        await ctx.emit_event("operation_started")
        await wait_ready_async(operation, deadline)
        startup_paths = {item.instance_path for item in startup}
        for item in ctx.pending:
            if item.instance_path in startup_paths:
                continue
            await asyncio.wait_for(
                ctx.client.apply_instance_file(
                    operation.uuid, item.file_uuid, item.instance_path, unpack=False, replace=True
                ),
                remaining(deadline),
            )
            existing = await inspect_destination_async(ctx, item.instance_path, listings)
            for command, args in replacement_commands(item, existing):
                await run_metadata_command_async(ctx, operation, command, args, deadline=deadline)
        for archive in ctx.archives:
            if isinstance(archive, StagedLink):
                for command, args in link_commands(archive):
                    await run_metadata_command_async(ctx, operation, command, args, deadline=deadline)
            else:
                await asyncio.wait_for(
                    ctx.client.apply_instance_file(
                        operation.uuid, archive.file_uuid, archive.path, unpack=True, replace=True, merge=True
                    ),
                    remaining(deadline),
                )
                await restore_metadata_async(ctx, operation, archive, deadline=deadline)
        await asyncio.wait_for(operation.signal("SIGTERM", spid=1), remaining(deadline))
        result = await operation.wait(timeout=remaining(deadline))
        if ctx.progress.current is not None:
            ctx.progress.current.result = result
    entry = await session.commit_result(
        operation, title="COPY", data={"docker_hash": branch, "docker_copy_complete": True}
    )
    if entry is None:
        raise DockerBuildError("COPY result was not saved by the session")
