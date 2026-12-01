"""`COPY [--from=...] [--chown=...] [--chmod=...] SRC... DEST`.

Local sources are uploaded from the build context and attached to the next
RUN. `--from=<stage|index|image>` sources are exported from the referenced
image as ordinary file attachments or directory archives. The live API
unpacks directories directly at their destination. Explicit directory
attribute overrides run before the VM is saved.
"""

from __future__ import annotations

import asyncio
import json
import posixpath
import shlex
import stat
from collections import deque
from dataclasses import dataclass, field, replace
from functools import partial
from typing import ClassVar, TypedDict

from contree_client.models import FileItem

from contree_sdk.file_io import run_file_io
from contree_sdk.files import UploadFileSpec
from contree_sdk.reuse import async_lookup_result, async_remember_result, lookup_result, remember_result
from contree_sdk.upload_cache import async_upload_snapshot, upload_snapshot

from .archive import StagedArchive
from .context import AsyncBuildContext, BuildContext, PendingFile, resolve_stage_ref
from .copy_source import CopySource, export_source, export_source_async
from .keyword import DockerKeyword
from .kw_from import resolve_or_import, resolve_or_import_async
from .kw_run import MaterializeKeyword
from .local_context import MappedFile, local_source
from .metadata import inspect_destination, inspect_destination_async
from .transfer import apply_transfers, apply_transfers_async, stage_archive, stage_archive_async


MAX_DESTINATION_SYMLINKS = 40
SPOOL_MAX_MEMORY = 8 * 1024 * 1024

MIN_COPY_LIKE_ARGS = 2
OVERRIDE_COMMAND_MAX_LENGTH = 16 * 1024


class CopyLikeArgs(TypedDict, total=False):
    sources: tuple[str, ...]
    dest: str
    chown: str
    chmod: str
    from_stage: str


@dataclass(frozen=True, repr=False)
class CopyKeyword(DockerKeyword):
    NAME: ClassVar[str] = "COPY"
    sources: tuple[str, ...] = field(default_factory=tuple)
    dest: str = ""
    chown: str = ""
    chmod: str = ""
    from_stage: str = ""

    def __repr__(self) -> str:
        return format_copy_like("COPY", self)

    @classmethod
    def parse(cls, args_text: str) -> CopyKeyword:
        return cls(**parse_copy_like(args_text, "COPY"))

    def serialize(self) -> str:
        return (
            f"COPY from={self.from_stage} chown={self.chown} chmod={self.chmod} "
            f"sources={json.dumps(list(self.sources))} dest={self.dest}"
        )

    def execute(self, ctx: BuildContext) -> None:
        if self.from_stage:
            copy_from_image(ctx, self.from_stage, self.sources, self.dest, self.chown, self.chmod)
            return
        stage_copy(ctx, self.sources, self.dest, self.chown, self.chmod)

    async def execute_async(self, ctx: AsyncBuildContext) -> None:
        if self.from_stage:
            await copy_from_image_async(ctx, self.from_stage, self.sources, self.dest, self.chown, self.chmod)
            return
        await stage_copy_async(ctx, self.sources, self.dest, self.chown, self.chmod)


def parse_copy_like(args_text: str, label: str) -> CopyLikeArgs:
    # shared shell-style parser for COPY and ADD; each class's own .parse() builds itself from the result
    raw = args_text.strip()
    if not raw:
        raise ValueError(f"{label} requires SRC and DEST")
    stripped = raw.lstrip()
    if stripped.startswith("["):
        try:
            parsed = json.loads(stripped)
        except ValueError as exc:
            raise ValueError(f"invalid JSON exec-form: {raw!r}") from exc
        valid = (
            isinstance(parsed, list) and len(parsed) >= MIN_COPY_LIKE_ARGS and all(isinstance(p, str) for p in parsed)
        )
        if not valid:
            raise ValueError(f"{label} exec-form must be a list of >=2 strings")
        return {"sources": tuple(parsed[:-1]), "dest": parsed[-1]}

    tokens = shlex.split(raw)
    chown = ""
    chmod = ""
    from_stage = ""
    positional: list[str] = []
    for token in tokens:
        if token.startswith("--chown="):
            chown = token.partition("=")[2]
        elif token.startswith("--chmod="):
            chmod = token.partition("=")[2]
        elif token.startswith("--from="):
            from_stage = token.partition("=")[2]
        elif token.startswith("--"):
            raise ValueError(f"unknown {label} option: {token!r}")
        else:
            positional.append(token)
    if len(positional) < MIN_COPY_LIKE_ARGS:
        raise ValueError(f"{label} requires at least one source and a destination")
    return {
        "sources": tuple(positional[:-1]),
        "dest": positional[-1],
        "chown": chown,
        "chmod": chmod,
        "from_stage": from_stage,
    }


def format_copy_like(name: str, kw: object) -> str:
    flags: list[str] = []
    chown = getattr(kw, "chown", "")
    chmod = getattr(kw, "chmod", "")
    from_stage = getattr(kw, "from_stage", "")
    if from_stage:
        flags.append(f"--from={from_stage}")
    if chown:
        flags.append(f"--chown={chown}")
    if chmod:
        flags.append(f"--chmod={chmod}")
    sources = list(getattr(kw, "sources", ()))
    dest = getattr(kw, "dest", "")
    return " ".join([name, *flags, *sources, dest])


def parse_chown(spec: str) -> tuple[int, int]:
    if not spec:
        return 0, 0
    user, _, group = spec.partition(":")
    uid = resolve_id(user) if user else 0
    gid = resolve_id(group) if group else uid
    return uid, gid


def parse_chmod(spec: str) -> int | None:
    if not spec:
        return None
    try:
        return int(spec, 8)
    except ValueError:
        raise ValueError(f"invalid chmod value: {spec!r}") from None


def resolve_id(value: str) -> int:
    try:
        return int(value)
    except ValueError:
        return 0


# -- local file cache (content sha256 -> uploaded uuid) --

LOCAL_FILE_CACHE_NAMESPACE = "docker.copy"


def cached_local_uuid(ctx: BuildContext, sha256: str) -> str | None:
    cached = lookup_result(ctx.store, ctx.cache_namespace(LOCAL_FILE_CACHE_NAMESPACE), sha256)
    if isinstance(cached, dict) and cached.get("uuid") and ctx.client.check_file_exists(sha256):
        return str(cached["uuid"])
    return None


def record_local_uuid(ctx: BuildContext, sha256: str, file_uuid: str) -> None:
    remember_result(
        ctx.store,
        ctx.cache_namespace(LOCAL_FILE_CACHE_NAMESPACE),
        sha256,
        {"uuid": file_uuid},
        ttl=ctx.upload_cache_ttl,
    )


def upload_files(ctx: BuildContext, files: list[MappedFile]) -> dict[str, tuple[str, str]]:
    uploaded: dict[str, tuple[str, str]] = {}
    for mf in files:
        with upload_snapshot(UploadFileSpec(source=mf.host_path)) as snapshot:
            sha256 = snapshot.sha256
            file_uuid = cached_local_uuid(ctx, sha256)
            if file_uuid is None:
                with snapshot.open() as handle:
                    stored = ctx.client.ensure_file(handle, sha256=sha256)
                file_uuid = str(stored.uuid)
                record_local_uuid(ctx, sha256, file_uuid)
            uploaded[mf.host_path] = (file_uuid, sha256)
            ctx.file_sources.record(file_uuid, sha256, mf.host_path)
    return uploaded


def stage_copy(ctx: BuildContext, sources: tuple[str, ...], dest: str, chown: str, chmod: str) -> None:
    if ctx.pending or ctx.archives:
        ctx.execute_directive(MaterializeKeyword())
    sources = tuple(ctx.substitute(source) for source in sources)
    target = ctx.substitute(dest)
    if not posixpath.isabs(target):
        target = posixpath.join(ctx.resolve_workdir(), target)
    owner = parse_chown(ctx.substitute(chown)) if chown else None
    mode = parse_chmod(ctx.substitute(chmod))
    if ctx.local.uses_file_mapping():
        stage_mapped_files(ctx, sources, target, owner or (0, 0), mode)
        return
    for source in sources:
        path = local_source(ctx.local, source)
        if next(ctx.local.archive_paths(path, follow_symlink=True), None) is None:
            continue
        if ctx.pending or ctx.archives:
            ctx.execute_directive(MaterializeKeyword())
        source_mode = path.stat().st_mode
        directory = stat.S_ISDIR(source_mode)
        if not directory and not stat.S_ISREG(source_mode):
            raise ValueError(f"COPY/ADD source has unsupported file type: {path}")
        destination, name = archive_destination(ctx, target, path.name, directory, len(sources) > 1)
        if directory:
            with ctx.create_archive_buffer() as buffer:
                info = ctx.local.write_archive(source, buffer, mode_override=mode)
                if info is not None:
                    stage_archive(ctx, buffer, info, destination, owner)
        else:
            destination = posixpath.join(destination, name or path.name)
            mapped = MappedFile(
                str(path), destination, *(owner or (0, 0)), mode=stat.S_IMODE(source_mode) if mode is None else mode
            )
            file_uuid, sha256 = upload_files(ctx, [mapped])[str(path)]
            existing = inspect_destination(ctx, destination, {})
            ctx.pending.append(
                replace(
                    pending_file_for(mapped, file_uuid=file_uuid, sha256=sha256), replace_existing=existing is not None
                )
            )


def stage_mapped_files(
    ctx: BuildContext, sources: tuple[str, ...], target: str, owner: tuple[int, int], mode: int | None
) -> None:
    mapped = ctx.local.collect(sources, target, uid=owner[0], gid=owner[1], mode_override=mode)
    uploaded = upload_files(ctx, mapped)
    for item in mapped:
        file_uuid, sha256 = uploaded[item.host_path]
        existing = inspect_destination(ctx, item.instance_path, {})
        ctx.pending.append(
            replace(pending_file_for(item, file_uuid=file_uuid, sha256=sha256), replace_existing=existing is not None)
        )


def resolve_stage_image(ctx: BuildContext, ref: str) -> str:
    # map a `--from` reference (stage alias/index, or external image) to an image UUID
    local = resolve_stage_ref(ctx, ref)
    if local is not None:
        return local
    return resolve_or_import(ctx, ref)


def resolve_image_copy(
    ctx: BuildContext | AsyncBuildContext,
    image_uuid: str,
    sources: tuple[str, ...],
    dest: str,
    chown: str,
    chmod: str,
    *,
    workdir: str | None = None,
) -> CopyKeyword:
    target = ctx.substitute(dest)
    is_directory = target.endswith("/") or len(sources) > 1
    base = (ctx.workdir or "/") if workdir is None else workdir
    target = posixpath.normpath(posixpath.join(base, target))
    return CopyKeyword(
        from_stage=image_uuid,
        sources=tuple(posixpath.normpath(posixpath.join("/", ctx.substitute(src))) for src in sources),
        dest=target.rstrip("/") + "/" if is_directory else target,
        chown=ctx.substitute(chown),
        chmod=ctx.substitute(chmod),
    )


def stage_image_file(ctx: BuildContext | AsyncBuildContext, source: CopySource, path: str, copy: CopyKeyword) -> None:
    destination = posixpath.join(copy.dest, posixpath.basename(path)) if copy.dest.endswith("/") else copy.dest
    uid, gid = parse_chown(copy.chown) if copy.chown else (source.uid, source.gid)
    mode = parse_chmod(copy.chmod)
    ctx.pending.append(
        PendingFile(destination, source.uuid, source.sha256, uid, gid, f"{source.mode if mode is None else mode:04o}")
    )


def directory_overrides(source: CopySource, copy: CopyKeyword) -> list[str]:
    # Apply explicit attributes only to archive entries, in bounded subprocess batches.
    commands = []
    destination = posixpath.normpath(copy.dest)
    uid, gid = parse_chown(copy.chown)
    mode = parse_chmod(copy.chmod)
    for name, symlink in source.entries:
        path = shlex.quote(posixpath.normpath(posixpath.join(destination, name)))
        if copy.chown:
            commands.append(f"chown -h {uid}:{gid} {path}")
        if mode is not None and not symlink:
            commands.append(f"chmod {mode:o} {path}")
    batches: list[str] = []
    for command in commands:
        if not batches or len(batches[-1]) + len(command) > OVERRIDE_COMMAND_MAX_LENGTH:
            batches.append(command)
        else:
            batches[-1] += " && " + command
    return batches


def copy_from_image(
    ctx: BuildContext, from_stage: str, sources: tuple[str, ...], dest: str, chown: str, chmod: str
) -> None:
    if ctx.pending or ctx.archives:
        ctx.execute_directive(MaterializeKeyword())
    image = resolve_stage_image(ctx, ctx.substitute(from_stage))
    target = ctx.substitute(dest)
    if not posixpath.isabs(target):
        target = posixpath.join(ctx.resolve_workdir(), target)
    owner = parse_chown(ctx.substitute(chown)) if chown else None
    mode = parse_chmod(ctx.substitute(chmod))
    for path in sources:
        if ctx.pending or ctx.archives:
            ctx.execute_directive(MaterializeKeyword())
        path = posixpath.normpath(posixpath.join("/", ctx.substitute(path)))
        directive = CopyKeyword(
            from_stage=image, sources=(path,), dest=target, chown=ctx.substitute(chown), chmod=ctx.substitute(chmod)
        )
        chain = ctx.chain(
            directive.serialize()
            + " archive=normalized replacement=restore-metadata preserve_root=True preserve_env=True preserve_cwd=True"
        )
        branch = f"layer:{chain}"
        if ctx.try_cache_hit(branch) is not None:
            ctx.parent_hash = chain
            ctx.remember_metadata()
            continue
        source = export_source(ctx, image, path, mode_override=mode)
        destination, name = archive_destination(ctx, target, posixpath.basename(path), source.is_dir, len(sources) > 1)
        if not source.is_dir:
            resolved = replace(directive, dest=posixpath.join(destination, name or posixpath.basename(path)))
            stage_image_file(ctx, source, path, resolved)
            existing = inspect_destination(ctx, resolved.dest, {})
            ctx.pending[-1] = replace(ctx.pending[-1], replace_existing=existing is not None)
            continue
        if destination == "/":
            with ctx.create_archive_buffer() as buffer:
                prepared = export_source(ctx, image, path, mode_override=mode, prepared=buffer)
                if prepared.archive_info is None:
                    raise ValueError("directory export has no archive metadata")
                stage_archive(ctx, buffer, prepared.archive_info, destination, owner)
        else:
            if source.archive_info is None:
                raise ValueError("directory export has no archive metadata")
            ctx.archives.append(StagedArchive(destination, source.uuid, source.sha256, source.archive_info, owner))
        apply_transfers(ctx, branch=branch)
        ctx.parent_hash = chain
        ctx.pending.clear()
        ctx.archives.clear()
        ctx.remember_metadata()


def pending_file_for(mf: MappedFile, *, file_uuid: str, sha256: str) -> PendingFile:
    return PendingFile(
        instance_path=mf.instance_path,
        file_uuid=file_uuid,
        sha256=sha256,
        uid=mf.uid,
        gid=mf.gid,
        mode=f"{mf.mode:04o}",
    )


# -- async mirrors ---------------------------------------------------------


async def resolve_stage_image_async(ctx: AsyncBuildContext, ref: str) -> str:
    local = resolve_stage_ref(ctx, ref)
    if local is not None:
        return local
    return await resolve_or_import_async(ctx, ref)


async def cached_local_uuid_async(ctx: AsyncBuildContext, sha256: str) -> str | None:
    cached = await async_lookup_result(ctx.store, ctx.cache_namespace(LOCAL_FILE_CACHE_NAMESPACE), sha256)
    if isinstance(cached, dict) and cached.get("uuid") and await ctx.client.check_file_exists(sha256):
        return str(cached["uuid"])
    return None


async def record_local_uuid_async(ctx: AsyncBuildContext, sha256: str, file_uuid: str) -> None:
    await async_remember_result(
        ctx.store,
        ctx.cache_namespace(LOCAL_FILE_CACHE_NAMESPACE),
        sha256,
        {"uuid": file_uuid},
        ttl=ctx.upload_cache_ttl,
    )


async def upload_one_file_async(ctx: AsyncBuildContext, mf: MappedFile) -> tuple[str, str]:
    async with async_upload_snapshot(UploadFileSpec(source=mf.host_path)) as snapshot:
        sha256 = snapshot.sha256
        file_uuid = await cached_local_uuid_async(ctx, sha256)
        if file_uuid is None:
            with snapshot.open() as handle:
                stored = await ctx.client.ensure_file(handle, sha256=sha256)
            file_uuid = str(stored.uuid)
            await record_local_uuid_async(ctx, sha256, file_uuid)
        await ctx.file_sources.record(file_uuid, sha256, mf.host_path)
        return file_uuid, sha256


async def upload_files_async(ctx: AsyncBuildContext, files: list[MappedFile]) -> dict[str, tuple[str, str]]:
    if ctx.upload_concurrency < 1:
        raise ValueError("upload_concurrency must be positive")
    pending = iter(files)
    uploaded: dict[str, tuple[str, str]] = {}

    async def worker() -> None:
        for mf in pending:
            uploaded[mf.host_path] = await upload_one_file_async(ctx, mf)

    tasks = [asyncio.create_task(worker()) for _ in range(min(ctx.upload_concurrency, len(files)))]
    try:
        await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    return uploaded


async def stage_copy_async(ctx: AsyncBuildContext, sources: tuple[str, ...], dest: str, chown: str, chmod: str) -> None:
    if ctx.pending or ctx.archives:
        await ctx.execute_directive(MaterializeKeyword())
    sources = tuple(ctx.substitute(source) for source in sources)
    target = ctx.substitute(dest)
    if not posixpath.isabs(target):
        target = posixpath.join(await ctx.resolve_workdir(), target)
    owner = parse_chown(ctx.substitute(chown)) if chown else None
    mode = parse_chmod(ctx.substitute(chmod))
    if ctx.local.uses_file_mapping():
        await stage_mapped_files_async(ctx, sources, target, owner or (0, 0), mode)
        return
    for source in sources:
        path = local_source(ctx.local, source)
        if next(ctx.local.archive_paths(path, follow_symlink=True), None) is None:
            continue
        if ctx.pending or ctx.archives:
            await ctx.execute_directive(MaterializeKeyword())
        source_mode = path.stat().st_mode
        directory = stat.S_ISDIR(source_mode)
        if not directory and not stat.S_ISREG(source_mode):
            raise ValueError(f"COPY/ADD source has unsupported file type: {path}")
        destination, name = await archive_destination_async(ctx, target, path.name, directory, len(sources) > 1)
        if directory:
            with ctx.create_archive_buffer() as buffer:
                info = await run_file_io(partial(ctx.local.write_archive, source, buffer, mode_override=mode))
                if info is not None:
                    await stage_archive_async(ctx, buffer, info, destination, owner)
        else:
            destination = posixpath.join(destination, name or path.name)
            mapped = MappedFile(
                str(path), destination, *(owner or (0, 0)), mode=stat.S_IMODE(source_mode) if mode is None else mode
            )
            file_uuid, sha256 = (await upload_files_async(ctx, [mapped]))[str(path)]
            existing = await inspect_destination_async(ctx, destination, {})
            ctx.pending.append(
                replace(
                    pending_file_for(mapped, file_uuid=file_uuid, sha256=sha256), replace_existing=existing is not None
                )
            )


async def stage_mapped_files_async(
    ctx: AsyncBuildContext, sources: tuple[str, ...], target: str, owner: tuple[int, int], mode: int | None
) -> None:
    mapped = await run_file_io(
        partial(ctx.local.collect, sources, target, uid=owner[0], gid=owner[1], mode_override=mode)
    )
    uploaded = await upload_files_async(ctx, mapped)
    for item in mapped:
        file_uuid, sha256 = uploaded[item.host_path]
        existing = await inspect_destination_async(ctx, item.instance_path, {})
        ctx.pending.append(
            replace(pending_file_for(item, file_uuid=file_uuid, sha256=sha256), replace_existing=existing is not None)
        )


async def copy_from_image_async(
    ctx: AsyncBuildContext, from_stage: str, sources: tuple[str, ...], dest: str, chown: str, chmod: str
) -> None:
    if ctx.pending or ctx.archives:
        await ctx.execute_directive(MaterializeKeyword())
    image = await resolve_stage_image_async(ctx, ctx.substitute(from_stage))
    target = ctx.substitute(dest)
    if not posixpath.isabs(target):
        target = posixpath.join(await ctx.resolve_workdir(), target)
    owner = parse_chown(ctx.substitute(chown)) if chown else None
    mode = parse_chmod(ctx.substitute(chmod))
    for path in sources:
        if ctx.pending or ctx.archives:
            await ctx.execute_directive(MaterializeKeyword())
        path = posixpath.normpath(posixpath.join("/", ctx.substitute(path)))
        directive = CopyKeyword(
            from_stage=image, sources=(path,), dest=target, chown=ctx.substitute(chown), chmod=ctx.substitute(chmod)
        )
        chain = ctx.chain(
            directive.serialize()
            + " archive=normalized replacement=restore-metadata preserve_root=True preserve_env=True preserve_cwd=True"
        )
        branch = f"layer:{chain}"
        if await ctx.try_cache_hit(branch) is not None:
            ctx.parent_hash = chain
            ctx.remember_metadata()
            continue
        source = await export_source_async(ctx, image, path, mode_override=mode)
        destination, name = await archive_destination_async(
            ctx, target, posixpath.basename(path), source.is_dir, len(sources) > 1
        )
        if not source.is_dir:
            resolved = replace(directive, dest=posixpath.join(destination, name or posixpath.basename(path)))
            stage_image_file(ctx, source, path, resolved)
            existing = await inspect_destination_async(ctx, resolved.dest, {})
            ctx.pending[-1] = replace(ctx.pending[-1], replace_existing=existing is not None)
            continue
        if destination == "/":
            with ctx.create_archive_buffer() as buffer:
                prepared = await export_source_async(ctx, image, path, mode_override=mode, prepared=buffer)
                if prepared.archive_info is None:
                    raise ValueError("directory export has no archive metadata")
                await stage_archive_async(ctx, buffer, prepared.archive_info, destination, owner)
        else:
            if source.archive_info is None:
                raise ValueError("directory export has no archive metadata")
            ctx.archives.append(StagedArchive(destination, source.uuid, source.sha256, source.archive_info, owner))
        await apply_transfers_async(ctx, branch=branch)
        ctx.parent_hash = chain
        ctx.pending.clear()
        ctx.archives.clear()
        ctx.remember_metadata()


def archive_destination(
    ctx: BuildContext, dest: str, source_name: str, directory: bool, multiple: bool
) -> tuple[str, str | None]:
    destination_directory = dest.endswith(("/", "/.", "/..")) or multiple
    dest, existing_directory = resolve_destination(ctx, dest)
    if directory:
        return dest, None
    destination_directory = destination_directory or existing_directory
    target = posixpath.join(dest, source_name) if destination_directory else dest
    return posixpath.dirname(target) or "/", posixpath.basename(target)


def resolve_destination(ctx: BuildContext, dest: str) -> tuple[str, bool]:
    """Resolve image symlinks before processing subsequent parent components.

    Returns:
        The resolved absolute path and whether it identifies an existing directory.

    Raises:
        ValueError: A parent is not a directory or the symlink limit is exceeded.

    """
    listings: dict[str, dict[str, FileItem]] = {}
    components = deque(dest.split("/"))
    resolved: list[str] = []
    entries: list[FileItem | None] = []
    missing_depth: int | None = None
    links = 0
    while components:
        component = components.popleft()
        if not component or component == ".":
            continue
        if entries and entries[-1] is not None and not entries[-1].is_dir:
            raise ValueError(f"COPY destination parent is not a directory: {dest}")
        if component == "..":
            if resolved:
                resolved.pop()
                entries.pop()
            if missing_depth is not None and len(resolved) < missing_depth:
                missing_depth = None
            continue
        path = "/" + "/".join((*resolved, component))
        entry = inspect_destination(ctx, path, listings) if missing_depth is None else None
        if entry is not None and entry.is_symlink:
            links += 1
            if links > MAX_DESTINATION_SYMLINKS:
                raise ValueError(f"COPY destination has too many symlinks: {dest}")
            if posixpath.isabs(entry.symlink_to):
                resolved.clear()
                entries.clear()
                missing_depth = None
            components.extendleft(reversed(entry.symlink_to.split("/")))
            continue
        resolved.append(component)
        entries.append(entry)
        if entry is None and missing_depth is None:
            missing_depth = len(resolved)
    return "/" + "/".join(resolved), not entries or (entries[-1] is not None and entries[-1].is_dir)


async def archive_destination_async(
    ctx: AsyncBuildContext, dest: str, source_name: str, directory: bool, multiple: bool
) -> tuple[str, str | None]:
    destination_directory = dest.endswith(("/", "/.", "/..")) or multiple
    dest, existing_directory = await resolve_destination_async(ctx, dest)
    if directory:
        return dest, None
    destination_directory = destination_directory or existing_directory
    target = posixpath.join(dest, source_name) if destination_directory else dest
    return posixpath.dirname(target) or "/", posixpath.basename(target)


async def resolve_destination_async(ctx: AsyncBuildContext, dest: str) -> tuple[str, bool]:
    """Resolve image symlinks before processing subsequent parent components.

    Returns:
        The resolved absolute path and whether it identifies an existing directory.

    Raises:
        ValueError: A parent is not a directory or the symlink limit is exceeded.

    """
    listings: dict[str, dict[str, FileItem]] = {}
    components = deque(dest.split("/"))
    resolved: list[str] = []
    entries: list[FileItem | None] = []
    missing_depth: int | None = None
    links = 0
    while components:
        component = components.popleft()
        if not component or component == ".":
            continue
        if entries and entries[-1] is not None and not entries[-1].is_dir:
            raise ValueError(f"COPY destination parent is not a directory: {dest}")
        if component == "..":
            if resolved:
                resolved.pop()
                entries.pop()
            if missing_depth is not None and len(resolved) < missing_depth:
                missing_depth = None
            continue
        path = "/" + "/".join((*resolved, component))
        entry = await inspect_destination_async(ctx, path, listings) if missing_depth is None else None
        if entry is not None and entry.is_symlink:
            links += 1
            if links > MAX_DESTINATION_SYMLINKS:
                raise ValueError(f"COPY destination has too many symlinks: {dest}")
            if posixpath.isabs(entry.symlink_to):
                resolved.clear()
                entries.clear()
                missing_depth = None
            components.extendleft(reversed(entry.symlink_to.split("/")))
            continue
        resolved.append(component)
        entries.append(entry)
        if entry is None and missing_depth is None:
            missing_depth = len(resolved)
    return "/" + "/".join(resolved), not entries or (entries[-1] is not None and entries[-1].is_dir)
