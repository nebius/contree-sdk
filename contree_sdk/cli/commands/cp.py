"""Copy a file from the session image to a local path.

Downloads the file at PATH inside the current session image and writes
it to DEST on the local filesystem. Progress is logged for large files.
Unlike `cat`, this command handles binary content and does not require
a terminal.
"""

from __future__ import annotations

import argparse
import logging
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from contree_sdk.cli import CLIENT, FORMATTER, SESSION_STORE, ArgumentsProtocol, SetupResult
from contree_sdk.cli.output import DefaultFormatter
from contree_sdk.file_io import TransferProgress, write_download


logger = logging.getLogger(__name__)

LOG_INTERVAL = 5.0  # seconds between progress logs

EPILOG = """\
for coding agents:
  read-only command against remote image, writes local file DEST
  suitable for binary files
  --format is ignored; command writes bytes directly
"""


def fmt_size(n: int | float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if abs(n) < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TiB"


@dataclass(frozen=True)
class CpArgs(ArgumentsProtocol):
    path: str
    dest: str

    @classmethod
    def from_args(cls, ns: argparse.Namespace) -> CpArgs:
        return cls(path=ns.path, dest=ns.dest)


def setup_parser(p: argparse.ArgumentParser) -> SetupResult:
    p.add_argument("path", help="Path inside image")
    p.add_argument("dest", help="Local destination path")
    return cmd_cp, CpArgs


def cmd_cp(args: CpArgs) -> int | None:
    client = CLIENT.get()
    formatter = FORMATTER.get()
    if not isinstance(formatter, DefaultFormatter):
        logger.warning("cp always outputs raw content; --format is ignored")

    store = SESSION_STORE.get()
    path = store.resolve_path(args.path)
    inspector = store.open_session(client).inspect()

    dest = Path(args.dest)
    if dest.is_dir():
        dest = dest / Path(path).name

    start = time.monotonic()
    last_log = start

    def progress(event: TransferProgress) -> None:
        nonlocal last_log
        now = time.monotonic()
        if now - last_log >= LOG_INTERVAL:
            last_log = now
            logger.info(
                "%s downloaded | %s/s",
                fmt_size(event.bytes_transferred),
                fmt_size(event.bytes_transferred / (now - start)),
            )

    with closing(inspector.iter_file(path)) as chunks:
        downloaded = write_download(chunks, dest, path=path, on_progress=progress)

    elapsed = time.monotonic() - start
    speed = downloaded / elapsed if elapsed > 0 else 0
    logger.info(
        "Written %s to %s (%s/s)",
        fmt_size(downloaded),
        dest,
        fmt_size(speed),
    )
    return None
