"""Preparation for sync and async live filesystem writes."""

import tarfile
from collections.abc import Generator, Mapping
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from shutil import copyfileobj

from contree_client.models import FileSpec, InstanceResult, StreamRepr

from contree_sdk.archive import ArchiveEntry, ArchiveInfo, StagedLink, archive_parts, write_local_entry
from contree_sdk.exceptions import FileWriteError
from contree_sdk.file_io import run_file_io
from contree_sdk.files import AsyncFileTransfer, RunFiles, SyncFileTransfer, UploadFileSpec
from contree_sdk.session.base import exit_code_of
from contree_sdk.session.cleanup import await_cleanup
from contree_sdk.session.contracts import AsyncOperationContract, OperationContract
from contree_sdk.utils.models.file import DEFAULT_MODE


def validate_live_destination(path: str) -> None:
    if not PurePosixPath(path).is_absolute() or "\x00" in path:
        raise ValueError(f"live file destination must be absolute: {path!r}")


def is_guest_root(path: str) -> bool:
    return PurePosixPath(path).parts in {("/",), ("//",)}


def create_directory_archive(source: str | Path, destination: Path) -> ArchiveInfo:
    root = Path(source)
    if root.is_symlink() or not root.is_dir():
        raise ValueError(f"expected a regular directory: {root}")
    root = root.resolve()
    staging = destination.parent.resolve()
    entries: list[ArchiveEntry] = []
    hardlinks: dict[tuple[int, int], str] = {}

    def write_entries(archive: tarfile.TarFile, directory: Path) -> None:
        for entry in sorted(directory.iterdir()):
            # The host temporary directory can be inside the source tree.
            if entry == staging:
                continue
            name = entry.relative_to(root).as_posix()
            write_local_entry(archive, entry, name, None, entries, hardlinks)
            if not entry.is_symlink() and entry.is_dir():
                write_entries(archive, entry)

    with tarfile.open(destination, "w") as archive:
        write_entries(archive, root)
    return ArchiveInfo(True, tuple(entries))


@dataclass(frozen=True)
class ArchivePart:
    path: str
    source: Path | None
    command: tuple[str, list[str]] | None = None


def directory_upload_parts(archive: Path, info: ArchiveInfo, path: str) -> Generator[ArchivePart, None, None]:
    """Adapt prepared archive streams to paths accepted by FileTransfer.

    Yields:
        A part whose file, if any, is valid until iteration advances.

    """
    root = is_guest_root(path)
    with archive.open("rb") as content, closing(archive_parts(content, info, "/" if root else path, None)) as parts:
        for part in parts:
            if isinstance(part, StagedLink):
                flags = "-sfnT" if part.symbolic else "-fT"
                yield ArchivePart(part.path, None, ("ln", [flags, "--", part.target, part.path]))
            elif root:
                staged = archive.with_name("part")
                with staged.open("wb") as handle:
                    copyfileobj(part.content, handle)
                entry = part.file_entry
                command = ("chmod", [f"{entry.mode & 0o777:04o}", part.path]) if entry is not None else None
                yield ArchivePart(part.path, staged, command)
            else:
                yield ArchivePart(part.path, archive)


def check_archive_command(path: str, command: str, result: InstanceResult) -> None:
    if exit_code_of(result) != 0:
        message = result.stderr.as_text() if isinstance(result.stderr, StreamRepr) else ""
        raise FileWriteError(path, message or f"{command} failed while applying the archive")


def apply_archive_parts(
    operation: OperationContract, transfer: SyncFileTransfer, parts: Generator[ArchivePart, None, None]
) -> None:
    with closing(parts):
        for part in parts:
            if part.source is not None:
                uploaded = transfer.upload(UploadFileSpec(path=part.path, source=part.source))
                if part.command is None:
                    operation.apply_files({part.path: uploaded}, unpack=True, merge=True)
                else:
                    operation.apply_files({part.path: uploaded})
            if part.command is not None:
                command, args = part.command
                process = operation.run(command, args=args, cwd="/")
                check_archive_command(part.path, command, process.wait())


async def apply_archive_part_async(
    operation: AsyncOperationContract, part: ArchivePart, uploaded: FileSpec | None
) -> None:
    if uploaded is not None:
        if part.command is None:
            await operation.apply_files({part.path: uploaded}, unpack=True, merge=True)
        else:
            await operation.apply_files({part.path: uploaded})
    if part.command is not None:
        command, args = part.command
        process = await operation.run(command, args=args, cwd="/")
        check_archive_command(part.path, command, await process.wait())


async def apply_archive_parts_async(
    operation: AsyncOperationContract, transfer: AsyncFileTransfer, parts: Generator[ArchivePart, None, None]
) -> None:
    try:
        while (part := await run_file_io(next, parts, None)) is not None:
            uploaded = None
            if part.source is not None:
                uploaded = await transfer.upload(UploadFileSpec(path=part.path, source=part.source))
            await await_cleanup(apply_archive_part_async(operation, part, uploaded))
    finally:
        await run_file_io(parts.close)


def prepare_live_sources(files: RunFiles) -> list[str | Path | UploadFileSpec]:
    """Expand inputs while enforcing live placement's fixed metadata.

    Returns:
        Regular file sources with live-compatible destination metadata.

    Raises:
        ValueError: A destination or explicit metadata setting is unsupported.

    """
    sources = files.values() if isinstance(files, dict) else files or ()
    for source in sources:
        if isinstance(source, UploadFileSpec) and (source.uid != 0 or source.gid != 0 or source.mode != DEFAULT_MODE):
            raise ValueError("live file upload cannot set uid, gid, or mode")
    prepared = UploadFileSpec.prepare_files(files or [])
    for file in prepared:
        if not PurePosixPath(str(file.path)).is_absolute() or "\x00" in str(file.path):
            raise ValueError(f"live file destination must be absolute: {file.path!s}")
    return [replace(file, mode=DEFAULT_MODE) for file in prepared]


def validate_live_files(files: Mapping[str, FileSpec], *, unpack: bool = False, merge: bool = False) -> dict[str, str]:
    """Validate file references before any file is applied.

    Returns:
        Destination paths mapped to uploaded UUIDs.

    Raises:
        ValueError: An application option, destination, UUID, or file metadata is invalid.

    """
    if merge and not unpack:
        raise ValueError("merge requires unpack=True")
    validated = {}
    for path, spec in files.items():
        validate_live_destination(path)
        if unpack and is_guest_root(path):
            raise ValueError("a live archive destination must be below the guest root")
        if not isinstance(spec.uuid, str) or not spec.uuid:
            raise ValueError(f"live file at {path!r} requires an uploaded file UUID")
        if spec.uid not in {..., 0} or spec.gid not in {..., 0} or spec.mode not in {..., 0o644, "0644"}:
            raise ValueError(f"live file at {path!r} cannot set uid, gid, or mode")
        validated[path] = spec.uuid
    return validated
