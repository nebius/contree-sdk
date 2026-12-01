"""Restore COPY ownership and modes without changing an existing destination root."""

from __future__ import annotations

import asyncio
import posixpath
import time
from collections.abc import Iterator
from dataclasses import dataclass

from contree_client.exceptions import NotFoundError
from contree_client.models import EventDataStream, FileItem, InstanceResultState

from contree_sdk.exceptions import DockerBuildError
from contree_sdk.session.base import exit_code_of
from contree_sdk.session.contracts import AsyncOperationContract, OperationContract

from .archive import ArchiveEntry, StagedArchive
from .context import AsyncBuildContext, BuildContext
from .copy_layer import remaining
from .kw_run import check_success


METADATA_BATCH_PATHS = 128
METADATA_BATCH_BYTES = 16 * 1024


def metadata_batches(paths: list[str]) -> Iterator[list[str]]:
    batch: list[str] = []
    size = 0
    for path in paths:
        path_size = len(path.encode("utf-8")) + 1
        if batch and (len(batch) >= METADATA_BATCH_PATHS or size + path_size > METADATA_BATCH_BYTES):
            yield batch
            batch = []
            size = 0
        batch.append(path)
        size += path_size
    if batch:
        yield batch


def inspect_destination(ctx: BuildContext, path: str, listings: dict[str, dict[str, FileItem]]) -> FileItem | None:
    parent = posixpath.dirname(path)
    if parent not in listings:
        try:
            listing = ctx.client.inspect_image_list(ctx.last_image, parent)
        except NotFoundError:
            listings[parent] = {}
        else:
            listings[parent] = {posixpath.normpath(posixpath.join(parent, item.path)): item for item in listing.files}
    return listings[parent].get(path)


async def inspect_destination_async(
    ctx: AsyncBuildContext, path: str, listings: dict[str, dict[str, FileItem]]
) -> FileItem | None:
    parent = posixpath.dirname(path)
    if parent not in listings:
        try:
            listing = await ctx.client.inspect_image_list(ctx.last_image, parent)
        except NotFoundError:
            listings[parent] = {}
        else:
            listings[parent] = {posixpath.normpath(posixpath.join(parent, item.path)): item for item in listing.files}
    return listings[parent].get(path)


@dataclass(frozen=True)
class DirectoryState:
    existing: FileItem | None
    uid: int = 0
    gid: int = 0
    mode: int = 0o755


def resolved_directory_state(existing: FileItem | None, parent: DirectoryState) -> DirectoryState:
    if existing is not None and existing.is_dir and not existing.is_symlink:
        return DirectoryState(existing, existing.uid, existing.gid, existing.mode)
    setgid = parent.mode & 0o2000
    return DirectoryState(None, gid=parent.gid if setgid else 0, mode=0o755 | setgid)


def directory_state(
    ctx: BuildContext,
    path: str,
    listings: dict[str, dict[str, FileItem]],
    states: dict[str, DirectoryState],
) -> DirectoryState:
    """Infer ownership before merge applies directory modes in postorder.

    Returns:
        Existing directory metadata or the defaults inherited by a new directory.

    """
    if path not in states:
        if path == "/":
            states[path] = DirectoryState(None)
        else:
            parent = posixpath.dirname(path)
            parent_state = directory_state(ctx, parent, listings, states)
            existing = (
                inspect_destination(ctx, path, listings) if parent == "/" or parent_state.existing is not None else None
            )
            states[path] = resolved_directory_state(existing, parent_state)
    return states[path]


async def directory_state_async(
    ctx: AsyncBuildContext,
    path: str,
    listings: dict[str, dict[str, FileItem]],
    states: dict[str, DirectoryState],
) -> DirectoryState:
    """Infer ownership through native async inspection before restoring archive metadata.

    Returns:
        Existing directory metadata or the defaults inherited by a new directory.

    """
    if path not in states:
        if path == "/":
            states[path] = DirectoryState(None)
        else:
            parent = posixpath.dirname(path)
            parent_state = await directory_state_async(ctx, parent, listings, states)
            existing = (
                await inspect_destination_async(ctx, path, listings)
                if parent == "/" or parent_state.existing is not None
                else None
            )
            states[path] = resolved_directory_state(existing, parent_state)
    return states[path]


def metadata_paths(archive: StagedArchive) -> list[tuple[str, ArchiveEntry]]:
    root = posixpath.normpath(archive.path)
    if not posixpath.isabs(root):
        raise ValueError(f"COPY metadata destination is not absolute: {root}")
    entries = []
    for entry in reversed(archive.info.entries):
        path = posixpath.normpath(posixpath.join(root, entry.path))
        if path != root and not path.startswith(root.rstrip("/") + "/"):
            raise ValueError(f"COPY metadata path escapes destination: {entry.path}")
        entries.append((path, entry))
    return entries


def metadata_commands(
    archive: StagedArchive, entries: list[tuple[str, ArchiveEntry]], states: dict[str, DirectoryState]
) -> Iterator[tuple[str, list[str]]]:
    """Plan owner changes before restoring special modes cleared by chown.

    Yields:
        Guest commands and bounded argument batches, with chown before chmod.

    """
    root = posixpath.normpath(archive.path)
    staging_parent = states[posixpath.dirname(root)]
    staging_gid = staging_parent.gid if staging_parent.mode & 0o2000 else 0
    owners: dict[tuple[int, int], list[str]] = {}
    modes: dict[int, list[str]] = {}
    for path, entry in entries:
        state = states[path] if entry.is_directory else None
        existing = state.existing if state is not None else None
        if path == root and archive.preserve_root and existing is not None:
            mode = existing.mode & 0o7777
            if mode != (entry.mode & 0o777):
                modes.setdefault(mode, []).append(path)
            continue
        owner = archive.owner or (entry.uid, entry.gid)
        if path == root and archive.preserve_root and archive.owner is None:
            owner = (0, 0)
        current_owner = (state.uid, state.gid) if state is not None else (0, staging_gid)
        if owner != current_owner:
            owners.setdefault(owner, []).append(path)
        if entry.is_symlink:
            continue
        mode = entry.mode & 0o7777
        if mode & 0o7000:
            modes.setdefault(mode, []).append(path)
    for (uid, gid), paths in owners.items():
        for batch in metadata_batches(paths):
            yield "chown", ["-h", f"{uid}:{gid}", *batch]
    for mode, paths in modes.items():
        for batch in metadata_batches(paths):
            yield "chmod", [f"{mode:o}", *batch]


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


def restore_metadata(
    ctx: BuildContext, operation: OperationContract, archive: StagedArchive, *, deadline: float | None = None
) -> None:
    entries = metadata_paths(archive)
    listings: dict[str, dict[str, FileItem]] = {}
    states: dict[str, DirectoryState] = {}
    directory_state(ctx, posixpath.dirname(posixpath.normpath(archive.path)), listings, states)
    for path, entry in entries:
        if entry.is_directory:
            directory_state(ctx, path, listings, states)
    for command, args in metadata_commands(archive, entries, states):
        run_metadata_command(ctx, operation, command, args, deadline=deadline)


async def restore_metadata_async(
    ctx: AsyncBuildContext,
    operation: AsyncOperationContract,
    archive: StagedArchive,
    *,
    deadline: float | None = None,
) -> None:
    entries = metadata_paths(archive)
    listings: dict[str, dict[str, FileItem]] = {}
    states: dict[str, DirectoryState] = {}
    await directory_state_async(ctx, posixpath.dirname(posixpath.normpath(archive.path)), listings, states)
    for path, entry in entries:
        if entry.is_directory:
            await directory_state_async(ctx, path, listings, states)
    for command, args in metadata_commands(archive, entries, states):
        await run_metadata_command_async(ctx, operation, command, args, deadline=deadline)
