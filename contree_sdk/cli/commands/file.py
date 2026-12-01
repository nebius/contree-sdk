"""Manage files in the session image.

Subcommands:
  edit (e)  Download a file from the session image, open it in $EDITOR
            (or vi), and upload the modified version as a pending file
            attachment. The change takes effect on the next `run`.

  cp        Copy a local file into the session image as a pending file
            attachment. The file is uploaded immediately but injected
            into the sandbox on the next `run`.

Pending files are branch-aware — switching branches changes which
files are visible.
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import posixpath
import shlex
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from contree_client.exceptions import NotFoundError

from contree_sdk.cli import CLIENT, FORMATTER, SESSION_STORE, ArgumentsProtocol, SetupResult
from contree_sdk.cli.config import EDITOR
from contree_sdk.cli.session import SessionStore
from contree_sdk.cli.types import FLAGS, parse_interval, positive_int
from contree_sdk.file_sources import SyncFileSources
from contree_sdk.scope import StoreScope
from contree_sdk.session import ContreeSession


logger = logging.getLogger(__name__)

EPILOG = """\
for coding agents:
  mutating command (stages pending file changes for next run)
  file edit PATH uses local editor and uploads on change
  file cp SRC DEST uploads local file and stages DEST path
"""


@dataclass(frozen=True)
class FileEditArgs(ArgumentsProtocol):
    path: str
    editor: str | None = None

    @classmethod
    def from_args(cls, ns: argparse.Namespace) -> FileEditArgs:
        return cls(path=ns.path, editor=getattr(ns, "editor", None))


@dataclass(frozen=True)
class FileCpArgs(ArgumentsProtocol):
    src: str
    dest: str

    @classmethod
    def from_args(cls, ns: argparse.Namespace) -> FileCpArgs:
        return cls(src=ns.src, dest=ns.dest)


PAGE_SIZE = 1000
FILE_LIST_LIMIT_DEFAULT = 1000


@dataclass(frozen=True)
class FileListArgs(ArgumentsProtocol):
    since: datetime | None = None
    until: datetime | None = None
    limit: int = FILE_LIST_LIMIT_DEFAULT
    quiet: bool = False

    @classmethod
    def from_args(cls, ns: argparse.Namespace) -> FileListArgs:
        return cls(
            since=getattr(ns, "since", None),
            until=getattr(ns, "until", None),
            limit=getattr(ns, "limit", FILE_LIST_LIMIT_DEFAULT),
            quiet=bool(getattr(ns, "quiet", False)),
        )


def setup_parser(p: argparse.ArgumentParser) -> SetupResult:
    sub = p.add_subparsers(dest="file_action", required=True)
    edit_p = sub.add_parser(
        "edit",
        aliases=["e"],
        help="Edit a file in the session image",
        description=(
            "Edit a remote file via a local editor. The updated content is "
            "uploaded and staged as a pending file for the next run."
        ),
        epilog=(
            "for coding agents:\n"
            "  mutates session state (adds pending file entry)\n"
            "  does not apply immediately; effect appears on next `contree run`"
        ),
    )
    edit_p.add_argument(
        *FLAGS["editor"],
        default=EDITOR,
        help=f"Editor command (default: {EDITOR})",
    )
    edit_p.add_argument("path", help="Path inside image")
    edit_p.set_defaults(handler=cmd_file_edit, load_args=FileEditArgs)

    cp_p = sub.add_parser(
        "cp",
        help="Copy a local file into the session image",
        description=("Upload a local file and stage it as a pending attachment to be injected on the next run."),
        epilog=(
            "for coding agents:\n"
            "  mutates session state (adds pending file entry)\n"
            "  destination path is inside sandbox filesystem"
        ),
    )
    cp_p.add_argument("src", help="Local file path")
    cp_p.add_argument("dest", help="Destination path inside image")
    cp_p.set_defaults(handler=cmd_file_cp, load_args=FileCpArgs)

    ls_p = sub.add_parser(
        "ls",
        aliases=["list"],
        help="List uploaded files (joined with local cache)",
        description=(
            "List remote files uploaded to the project and, when present in"
            " the local upload cache, show what produced them under the"
            " 'source' column: either an absolute host path (for run --file"
            " / COPY uploads) or a URL (for ADD URL).\n"
            "\n"
            "source is THIS-MACHINE ONLY: the mapping lives in the local"
            " CLI cache ($CONTREE_HOME/cli/sdk-sessions/<profile>.db) and is"
            " never synced. Files uploaded from a different host, by a"
            " teammate, or before tracking landed will show an empty source"
            " -- that is expected, not a bug. Use the remote uuid or sha256"
            " for cross-machine identity."
        ),
        epilog=(
            "examples:\n"
            "  contree file ls\n"
            "  contree file ls --since 1d\n"
            "  contree file ls --limit 5000\n"
            "  contree file ls -q              # uuid + sha256 + source\n"
            "  contree -o json file ls\n"
        ),
    )
    ls_p.add_argument(
        *FLAGS["since"],
        type=parse_interval,
        help=parse_interval.__doc__,
    )
    ls_p.add_argument(
        *FLAGS["until"],
        type=parse_interval,
        help="Show files before. " + str(parse_interval.__doc__),
    )
    ls_p.add_argument(
        *FLAGS["limit"],
        type=positive_int,
        default=FILE_LIST_LIMIT_DEFAULT,
        help="Stop after this many files and warn if more are available",
    )
    ls_p.add_argument(
        *FLAGS["quiet"],
        action="store_true",
        help=(
            "Emit only uuid, sha256, and source columns. source is populated"
            " only for files uploaded from this very machine."
        ),
    )
    ls_p.set_defaults(handler=cmd_file_ls, load_args=FileListArgs)

    return cmd_file_edit, FileEditArgs


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(256 * 1024):
            h.update(chunk)
    return h.hexdigest()


def stage_file(store: SessionStore, sdk: ContreeSession, local: Path, destination: str) -> None:
    origin = sdk.tip_id
    branch = next(name for name, active in sdk.list_branches() if active)
    entry = sdk.stage_files({destination: local})
    store.save_position(sdk, expected_node=origin, branch=branch)
    logger.info("Staged %s (%s)", destination, entry.attachments[0].uuid)


def cmd_file_edit(args: FileEditArgs) -> int | None:
    store = SESSION_STORE.get()
    sdk = store.open_session(CLIENT.get())
    destination = posixpath.normpath(posixpath.join(sdk.cwd or "/", args.path))
    with tempfile.TemporaryDirectory(prefix="contree-") as directory:
        local = Path(directory) / (Path(destination).name or "file")
        try:
            sdk.inspect().download_file(destination, local)
        except NotFoundError:
            local.write_bytes(b"")
        original = _file_sha256(local)
        logger.info("Opening %s in %s", args.path, args.editor)
        # The user's editor command can contain shell options and environment assignments.
        rc = subprocess.call(f"{args.editor} {shlex.quote(str(local))}", shell=True)
        if rc:
            logger.error("Editor exited with code %d", rc)
            return 1
        if _file_sha256(local) != original:
            stage_file(store, sdk, local, destination)
        else:
            logger.info("No changes detected, skipping upload")
    return None


def cmd_file_cp(args: FileCpArgs) -> int | None:
    local = Path(args.src)
    if not local.is_file():
        logger.error("File not found: %s", args.src)
        return 1
    store = SESSION_STORE.get()
    sdk = store.open_session(CLIENT.get())
    destination = posixpath.normpath(posixpath.join(sdk.cwd or "/", args.dest))
    stage_file(store, sdk, local, destination)
    return None


def cmd_file_ls(args: FileListArgs) -> int | None:
    client = CLIENT.get()
    store = SESSION_STORE.get()
    formatter = FORMATTER.get()

    records = SyncFileSources(store.backend, StoreScope.from_client(client)).sources()
    sources = {record.file_uuid: record.source for record in records}

    hit_limit = False
    # Fetch one extra record past the budget so truncation is
    # detectable and the warning below can fire.
    files = client.iter_files(
        since=args.since,
        until=args.until,
        page_size=PAGE_SIZE,
        limit=args.limit + 1,
    )
    for emitted, file in enumerate(files):
        if emitted >= args.limit:
            hit_limit = True
            break
        entry = file.to_dict()
        uuid_str = entry.get("uuid")
        source = sources.get(uuid_str, "") if isinstance(uuid_str, str) else ""
        if args.quiet:
            formatter(
                uuid=uuid_str,
                sha256=entry.get("sha256", ""),
                source=source,
            )
        else:
            formatter(**{**entry, "source": source})
        # Buffering formatters (table) print nothing until the end, so
        # each consumed page reports progress while the next one loads.
        if (emitted + 1) % PAGE_SIZE == 0:
            logger.info("Fetched %d files, loading more...", emitted + 1)
    formatter.flush()

    if hit_limit:
        logger.warning(
            "Output truncated at --limit=%d files; more results are"
            " available. Raise --limit or narrow with --since/--until.",
            args.limit,
        )
    return None
