"""Prepare directory archives and split them for application at the guest root."""

from __future__ import annotations

import copy
import os
import posixpath
import stat
import tarfile
import tempfile
from collections.abc import Callable, Generator
from dataclasses import dataclass
from pathlib import Path
from typing import IO

from contree_sdk.store import JSONValue


MAX_ARCHIVE_ENTRIES = 10_000
SPOOL_MAX_MEMORY = 8 * 1024 * 1024


class ArchiveBuffer(tempfile.SpooledTemporaryFile[bytes]):
    """Hold a seekable archive in process memory or a temporary host file.

    ``max_size`` controls automatic rollover; zero disables that limit. Explicit
    rollover or ``fileno()`` also creates a temporary file. Closing the buffer
    releases its memory and removes its temporary file. No durable host state
    is required. Archive helpers accept caller-owned ``IO[bytes]`` through
    ``source`` and ``output``; supply a different seekable stream to replace
    this buffer. See the building-images guide for an in-memory example.
    """

    def seekable(self) -> bool:
        self.tell()
        return True


@dataclass(frozen=True)
class ArchiveEntry:
    """Keep one member's restoration metadata in process memory for the caller's lifetime."""

    path: str
    uid: int
    gid: int
    mode: int
    is_symlink: bool
    is_directory: bool = False


@dataclass(frozen=True)
class ArchiveInfo:
    """Keep archive metadata in process memory without retaining source streams or files."""

    is_directory: bool
    entries: tuple[ArchiveEntry, ...]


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


def validate_archive_entries(info: ArchiveInfo) -> None:
    if len(info.entries) > MAX_ARCHIVE_ENTRIES:
        raise ValueError(
            f"COPY archive has {len(info.entries)} entries; the guest limit is "
            f"{MAX_ARCHIVE_ENTRIES}, including the directory root header"
        )


def canonical_member(member: tarfile.TarInfo, mode_override: int | None) -> tuple[tarfile.TarInfo, ArchiveEntry]:
    """Keep restoration metadata separately from the runtime archive format.

    Returns:
        The normalized header and its original restoration attributes.

    """
    member = copy.copy(member)
    mode = member.mode if mode_override is None or member.issym() else mode_override
    entry = ArchiveEntry(member.name, member.uid, member.gid, mode, member.issym(), member.isdir())
    member.mode = mode & 0o777
    if member.isreg():
        member.type = tarfile.REGTYPE
        member.sparse = None
    member.uid = member.gid = 0
    member.uname = member.gname = ""
    member.mtime = 0
    member.pax_headers = {}
    return member, entry


def write_local_entry(
    archive: tarfile.TarFile,
    path: Path,
    name: str,
    mode_override: int | None,
    entries: list[ArchiveEntry],
    hardlinks: dict[tuple[int, int], str],
    *,
    follow_symlink: bool = False,
) -> None:
    status = path.stat() if follow_symlink else path.lstat()
    member = tarfile.TarInfo(name)
    member.mode = stat.S_IMODE(status.st_mode)
    if stat.S_ISDIR(status.st_mode):
        member.type = tarfile.DIRTYPE
    elif stat.S_ISLNK(status.st_mode):
        member.type = tarfile.SYMTYPE
        member.linkname = os.readlink(path)  # noqa: PTH115 - preserve the link target text without Path normalization
    elif stat.S_ISREG(status.st_mode):
        key = (status.st_dev, status.st_ino)
        if status.st_nlink > 1 and key in hardlinks:
            member.type = tarfile.LNKTYPE
            member.linkname = hardlinks[key]
        else:
            member.size = status.st_size
            hardlinks[key] = name
    else:
        raise ValueError(f"COPY/ADD source has unsupported file type: {path}")
    member, entry = canonical_member(member, mode_override)
    entries.append(entry)
    if member.isreg():
        with path.open("rb") as content:
            archive.addfile(member, content)
    else:
        archive.addfile(member)


def archive_path(name: str) -> str:
    """Validate an archive path before removing redundant dot components.

    Returns:
        The normalized relative path.

    Raises:
        ValueError: The path is absolute or contains parent traversal or a null byte.

    """
    if name.startswith("/") or ".." in name.split("/") or "\x00" in name:
        raise ValueError(f"COPY archive contains an unsafe path: {name!r}")
    return posixpath.normpath(name)


def archive_leaf_name(name: str, is_directory: bool, name_override: str | None) -> str:
    if name_override is None:
        return name
    if is_directory:
        raise ValueError("Directory archives cannot rename their root")
    if not name_override or name_override in {".", ".."} or "/" in name_override or "\x00" in name_override:
        raise ValueError(f"Invalid COPY destination filename: {name_override!r}")
    return name_override


def rewrite_image_archive(  # noqa: PLR0912 - preserve validation and member ordering in one archive pass
    source: IO[bytes],
    output: IO[bytes],
    *,
    mode_override: int | None = None,
    name_override: str | None = None,
) -> ArchiveInfo:
    """Normalize an archive between caller-owned seekable streams.

    The function requires no host files and does not close ``source`` or
    ``output``. It holds metadata in process memory for this call. Supply any
    compatible ``IO[bytes]`` through these parameters to choose storage; see
    the building-images guide for an in-memory example.

    Returns:
        Restoration metadata for the normalized archive in ``output``.

    Raises:
        ValueError: The archive is empty, unsafe, or contains unsupported entries.

    """
    source.seek(0)
    output.seek(0)
    output.truncate()
    entries: list[ArchiveEntry] = []
    regular_paths: set[str] = set()
    symlink_paths: set[str] = set()
    with (
        tarfile.open(fileobj=source, mode="r:*") as original,
        tarfile.open(fileobj=output, mode="w", format=tarfile.PAX_FORMAT) as result,
    ):
        first = next(iter(original), None)
        if first is None:
            raise ValueError("COPY --from: source archive is empty")
        first_name = archive_path(first.name)
        root = first_name.split("/", 1)[0]
        is_directory = first.isdir() or "/" in first_name
        leaf = archive_leaf_name(root, is_directory, name_override)
        for member in original:
            source_name = archive_path(member.name)
            if root not in {".", source_name} and not source_name.startswith(root + "/"):
                raise ValueError("COPY --from: archive contains multiple roots")
            if not is_directory and source_name != root:
                raise ValueError("COPY --from: file archive contains extra entries")
            name = strip_archive_root(source_name, root) if is_directory else leaf
            parents = name.split("/")[:-1]
            if any("/".join(parents[:i]) in symlink_paths for i in range(1, len(parents) + 1)):
                raise ValueError(f"COPY archive traverses a symlink: {source_name!r}")
            rewritten = copy.copy(member)
            rewritten.name = name
            if member.islnk():
                target = archive_path(member.linkname)
                rewritten.linkname = strip_archive_root(target, root)
                if rewritten.linkname not in regular_paths:
                    raise ValueError(f"COPY archive hardlink target is not an earlier file: {target!r}")
                regular_paths.add(name)
            elif member.issym():
                symlink_paths.add(name)
            elif member.isreg():
                regular_paths.add(name)
            elif not member.isdir():
                raise ValueError(f"COPY archive has unsupported file type: {source_name!r}")
            rewritten, entry = canonical_member(rewritten, mode_override)
            entries.append(entry)
            if member.isreg():
                content = original.extractfile(member)
                if content is None:
                    raise ValueError(f"COPY archive has no file content: {source_name!r}")
                with content:
                    result.addfile(rewritten, content)
            else:
                result.addfile(rewritten)
    source.seek(0)
    output.seek(0)
    return ArchiveInfo(is_directory, tuple(entries))


def strip_archive_root(name: str, root: str) -> str:
    if root == ".":
        return name
    if name == root:
        return "."
    if not name.startswith(root + "/"):
        raise ValueError(f"COPY archive path is outside its root: {name!r}")
    return name[len(root) + 1 :]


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
    The async builder advances and closes root splits in worker threads.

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
                # Docker rejects a directory merge over a symlink such as /bin during COPY into /.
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
