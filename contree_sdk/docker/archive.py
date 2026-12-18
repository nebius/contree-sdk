"""Prepare and retain archive metadata for Docker COPY."""

from __future__ import annotations

import tarfile
from dataclasses import dataclass
from typing import IO

from contree_sdk.archive import (  # noqa: F401 - preserve existing Docker module imports
    MAX_ARCHIVE_ENTRIES,
    ArchiveBuffer,
    ArchiveEntry,
    ArchiveInfo,
    StagedLink,
    archive_leaf_name,
    archive_path,
    canonical_member,
    rewrite_image_archive,
    strip_archive_root,
    validate_archive_entries,
    write_local_entry,
)
from contree_sdk.store import JSONValue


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


def archive_is_directory(source: IO[bytes]) -> bool:
    """Inspect a caller-owned seekable stream and rewind it before returning.

    The function requires no host files and retains no stream after the call.
    ``source`` accepts any compatible ``IO[bytes]``, including ``io.BytesIO``.

    Returns:
        Whether the first member describes a directory or a nested path.

    Raises:
        ValueError: The archive is empty or its first member path is unsafe.

    """
    source.seek(0)
    try:
        with tarfile.open(fileobj=source, mode="r:*") as archive:
            first = next(iter(archive), None)
            if first is None:
                raise ValueError("COPY --from: source archive is empty")
            name = archive_path(first.name)
            return first.isdir() or "/" in name
    finally:
        source.seek(0)
