"""\
Spawn a sandbox instance from the current session image and execute a command.

Uses the image from the active session (set via `contree use IMAGE`),
or an image specified inline via ``--use IMAGE``.
Commands are passed after -- separator; without --, the first
positional arg is the command.

The CLI streams output until the operation reaches a terminal status.
Use -d/--detach to exit immediately after spawning.

File attachments:
  Use --file to inject host files or directories into the sandbox
  before execution. Files are uploaded to the API (with SHA256 dedup)
  and mounted at the specified instance path. Ownership and
  permissions default to host file stat unless overridden.

  Note: non-disposable runs persist filesystem changes into a
  new image. Files attached once are already part of that image
  and do not need re-attachment. Use --disposable to discard
  changes after execution.

  Format: host_path[:instance_path][:uUID][:gGID][:mMODE]

    host_path                             all defaults from stat
    host_path:/inst/path                  point a destination path
    host_path:m0755                       override only mode
    host_path:/inst/path:u0:g0:m0755      all explicit
    host_path:uroot:groot                 uid/gid by name (local)

  Tagged options (u/g/m) can appear in any order after host_path.
  instance_path is detected by its leading /.
  For directory attachments, files are walked recursively and default
  excludes are applied: .*, .git, *.pyc, __pycache__, .venv,
  .mypy_cache, .pytest_cache, node_modules, dist, build.
  Add extra patterns with --file-excludes.

  The CLI also keeps a local upload cache keyed by
  file content and reuses known file UUIDs to avoid
  unnecessary re-upload checks/uploads.

  Note: named uid/gid (e.g. uroot) are resolved locally via
  pwd/grp — use numeric IDs if unsure about host/sandbox mismatch.
"""

from __future__ import annotations

import argparse
import contextlib
import fnmatch
import io
import logging
import os
import queue
import re
import shlex
import sys
import threading
from contextlib import AbstractContextManager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from contree_client.exceptions import ContreeError
from contree_client.models import ClosableStreamRepr, decode_chunk, decode_stream

from contree_sdk.cli import CLIENT, FORMATTER, SESSION_STORE, ArgumentsProtocol, SetupResult
from contree_sdk.cli.mapped_file import MAPPING_RULES, MappedFile
from contree_sdk.cli.output import DefaultFormatter, OutputFormatter
from contree_sdk.cli.pty_utils import PlatformStdInReader, StdInReader
from contree_sdk.cli.types import FLAGS
from contree_sdk.exceptions import FailedOperationError
from contree_sdk.execution import RunRequest
from contree_sdk.files import UploadFileSpec
from contree_sdk.session import OperationContract


logger = logging.getLogger(__name__)

EPILOG = """\
examples:
  contree use ubuntu && contree run -- uname -a
  contree run --use tag:ubuntu:latest -- uname -a
  contree run --shell -- 'echo hello && ls /'
  contree run -e FOO=bar DEBUG=1 -- ./app
  contree run --file ./app.py:/app.py --disposable -- python /app.py
  contree run --file ./src:/app/src --file-excludes '*.log' -- make -C /app/src
  contree run -d -- sleep 3600

for coding agents:
  `run` executes remotely inside the instance image (not on local host)
  local files/dirs must be mapped with --file to be available remotely
  mutates session image unless --disposable is set
  supports directory attachments via --file host_dir:/instance_dir
  local file cache avoids re-upload when file content is unchanged
  returns command exit code when available
  default formatter prints raw stdout/stderr only
  use -o json for structured operation metadata
"""

DEFAULT_FILE_EXCLUDES = (
    ".*",
    ".git",
    "*.pyc",
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
    ".venv",
    "node_modules",
    "dist",
    "build",
)


class StdinForwarder(threading.Thread):
    """Drain a StdInReader's queue, forwarding each item to a still-open
    operation's stdin. The queue's first item was already sent as part
    of the spawn payload; this only forwards what comes after."""

    def __init__(
        self,
        operation: OperationContract,
        source: queue.Queue[ClosableStreamRepr],
    ) -> None:
        super().__init__(daemon=True)
        self.operation = operation
        self.source = source
        self.error: Exception | None = None
        self.abandoned = threading.Event()

    def abandon(self) -> None:
        self.abandoned.set()

    def send(self, chunk: ClosableStreamRepr) -> None:
        self.operation.send_stdin(decode_chunk(chunk.to_dict()), close=chunk.close is True)

    def run(self) -> None:
        while True:
            sr = self.source.get()
            if self.abandoned.is_set():
                return
            try:
                self.send(sr)
            except Exception as exc:
                self.error = exc
                logger.error("stdin forwarding failed, remaining input was not sent: %s", exc)
                return
            if sr.close:
                return


# Escape sequences that corrupt the terminal when replayed from captured output.
# Matches CSI sequences that are NOT SGR (colors end with 'm') — cursor movement,
# screen clearing, mode set/reset, scroll regions, etc. Also matches RIS (\033c),
# DEC cursor save/restore (\0337/\0338), and OSC sequences (title setting, etc.).
_BREAKING_ESC_RE = re.compile(
    r"\033\[\??[0-9;]*[ABCDEFGHJKSTfhlrsu]"  # CSI non-SGR
    r"|\033c"  # RIS (full reset)
    r"|\0337|\0338"  # DEC cursor save/restore
    r"|\033\][^\033\x07]*(?:\033\\|\x07)"  # OSC sequences
)


@dataclass(frozen=True)
class RunArgs(ArgumentsProtocol):
    command_args: list[str] = field(default_factory=list)
    timeout: int | None = None
    env: list[str] = field(default_factory=list)
    hostname: str = "linuxkit"
    disposable: bool = False
    interpreter: bool = False
    shell: bool = False
    file: list[MappedFile] = field(default_factory=list)
    file_excludes: list[str] = field(default_factory=list)
    truncate: int = 65536
    detach: bool = False
    preserve_env: bool = False
    cwd: str = ""
    use: str = ""

    @classmethod
    def from_args(cls, ns: argparse.Namespace) -> RunArgs:
        raw = ns.command_args
        if raw and raw[0] == "--":
            raw = raw[1:]
        excludes = [pattern for group in ns.file_excludes for pattern in group]
        return cls(
            command_args=raw,
            timeout=ns.timeout,
            env=ns.env,
            hostname=ns.hostname,
            disposable=ns.disposable,
            interpreter=ns.interpreter,
            shell=ns.shell,
            file=[MappedFile.parse(f) for f in ns.file],
            file_excludes=excludes,
            truncate=ns.truncate,
            detach=ns.detach,
            preserve_env=ns.preserve_env,
            cwd=ns.cwd,
            use=ns.use or "",
        )


def setup_parser(p: argparse.ArgumentParser) -> SetupResult:
    p.add_argument(
        "command_args",
        nargs=argparse.REMAINDER,
        help="Command and arguments (after --)",
    )
    p.add_argument(*FLAGS["timeout"], type=int, help="Timeout in seconds", default=120)
    p.add_argument(
        *FLAGS["cwd"],
        default="",
        help="Working directory inside sandbox, absolute path or empty string for use sandbox WORKDIR",
    )
    p.add_argument(
        *FLAGS["env"],
        action="append",
        default=[],
        help="Environment variable KEY=VALUE (repeatable)",
    )
    p.add_argument(
        *FLAGS["hostname"],
        default="linuxkit",
        help="Container hostname",
    )
    p.add_argument(
        *FLAGS["disposable"],
        action="store_true",
        help="Drop filesystem changes after run",
    )
    p.add_argument(
        *FLAGS["interpreter"],
        action="store_true",
        help="Interpreter (shebang) mode. Read the script file given "
        "as the first argument, strip the #! line, and send the "
        "body as stdin to /bin/sh -s. "
        "Usage: #!/usr/bin/env -S contree run -I",
    )
    p.add_argument(
        *FLAGS["shell"],
        action="store_true",
        help="Join command args into a single shell expression",
    )
    p.add_argument(
        *FLAGS["file"],
        action="append",
        default=[],
        metavar="FILE",
        help=MAPPING_RULES,
    )
    p.add_argument(
        *FLAGS["file_excludes"],
        nargs="+",
        action="append",
        default=[],
        metavar="PATTERN",
        help="Additional glob exclude patterns for directory attachments (repeatable).",
    )
    p.add_argument(
        *FLAGS["truncate"],
        type=int,
        default=65536,
        help="Truncate output to N bytes",
    )
    p.add_argument(
        *FLAGS["preserve_env"],
        action="store_true",
        help="Preserve env vars from previous run (server-side)",
    )
    p.add_argument(
        *FLAGS["detach"],
        action="store_true",
        help="Exit immediately after spawning (do not wait for result)",
    )
    p.add_argument(
        *FLAGS["use"],
        default="",
        metavar="IMAGE",
        help=(
            "Switch session to IMAGE before running "
            "(UUID or tag:NAME). Equivalent to "
            "'contree use IMAGE' followed by 'run'. "
            "Recorded in session history and can be "
            "rolled back with 'session rollback'."
        ),
    )
    return cmd_run, RunArgs


def _is_excluded(rel_path: str, patterns: tuple[str, ...]) -> bool:
    parts = rel_path.split("/")
    for pattern in patterns:
        if fnmatch.fnmatch(rel_path, pattern):
            return True
        if any(fnmatch.fnmatch(part, pattern) for part in parts):
            return True
    return False


def _expand_mapped_files(
    mapped: list[MappedFile],
    extra_excludes: list[str],
) -> list[MappedFile]:
    patterns = (*DEFAULT_FILE_EXCLUDES, *extra_excludes)
    result: list[MappedFile] = []

    for mf in mapped:
        if os.path.isfile(mf.host_path):
            result.append(mf)
            continue

        if not os.path.isdir(mf.host_path):
            raise ValueError(
                f"host path {mf.host_path!r} is neither file nor directory",
            )

        base_instance = mf.instance_path.rstrip("/") or "/"
        for root, dirnames, filenames in os.walk(mf.host_path, topdown=True):
            rel_root = os.path.relpath(root, mf.host_path)
            rel_root_posix = "" if rel_root == "." else rel_root.replace(os.sep, "/")

            kept_dirs: list[str] = []
            for d in dirnames:
                rel_dir = d if not rel_root_posix else f"{rel_root_posix}/{d}"
                if not _is_excluded(rel_dir, patterns):
                    kept_dirs.append(d)
            dirnames[:] = kept_dirs

            for name in filenames:
                rel_file = name if not rel_root_posix else f"{rel_root_posix}/{name}"
                if _is_excluded(rel_file, patterns):
                    continue

                host_file = os.path.join(root, name)
                if not os.path.isfile(host_file):
                    continue
                st = os.stat(host_file)
                result.append(
                    MappedFile(
                        host_path=host_file,
                        instance_path=f"{base_instance.rstrip('/')}/{rel_file}",
                        uid=mf.uid if mf.uid_explicit else st.st_uid,
                        gid=mf.gid if mf.gid_explicit else st.st_gid,
                        mode=mf.mode if mf.mode_explicit else (st.st_mode & 0o7777),
                        uid_explicit=mf.uid_explicit,
                        gid_explicit=mf.gid_explicit,
                        mode_explicit=mf.mode_explicit,
                    )
                )

    return result


def _display_operation(
    op: dict[str, Any],
    formatter: OutputFormatter,
    live_streamed: bool = False,
) -> None:
    """Display an operation result using the given formatter.

    ``live_streamed=True`` means the SSE path already wrote stdout/
    stderr to stdio incrementally — DefaultFormatter then has nothing
    left to print.  ``live_streamed=False`` is the GET-fallback path
    (legacy server or aborted stream) — DefaultFormatter prints
    sanitized stdout/stderr from the operation's metadata blob.
    """
    result = op.get("result") or {}
    assert isinstance(result, dict)
    metadata = op.get("metadata") or {}
    assert isinstance(metadata, dict)
    instance_result = metadata.get("result") or {}
    assert isinstance(instance_result, dict)

    exit_code = None
    state = instance_result.get("state") or {}
    assert isinstance(state, dict)
    if state:
        exit_code = state.get("exit_code")

    if formatter.STREAM:
        formatter.configure(tail=("error",))
        formatter(
            **{
                **op,
                "exit_code": exit_code,
                "image": op.get("result_image_uuid") or result.get("image") or "",
                "tag": result.get("tag") or "",
                "stdout": decode_stream(instance_result.get("stdout")),
                "stderr": decode_stream(instance_result.get("stderr")),
            }
        )
        formatter.flush()
        return

    if live_streamed:
        # stdout/stderr already streamed live via SSE — nothing more to print.
        return

    # Legacy / fallback path (no completion event received): print
    # sanitized stdout/stderr from op metadata.
    stdout = _BREAKING_ESC_RE.sub("", decode_stream(instance_result.get("stdout")))
    stderr = _BREAKING_ESC_RE.sub("", decode_stream(instance_result.get("stderr")))
    if stdout:
        sys.stdout.write(stdout)
        if not stdout.endswith("\n"):
            sys.stdout.write("\n")
    if stderr:
        sys.stderr.write(stderr)
        if not stderr.endswith("\n"):
            sys.stderr.write("\n")


STDIN_FIRST_CHUNK_TIMEOUT = 0.05  # how long cmd_run waits before spawning anyway


def build_request(args: RunArgs) -> RunRequest:
    parts = args.command_args
    command = parts[0] if parts else ""
    arguments = tuple(parts[1:])
    shell = None
    stdin = None
    if args.interpreter and parts:
        source = Path(command).read_bytes().replace(b"\r\n", b"\n")
        stdin = source.partition(b"\n")[2]
        shell = "/bin/sh"
        arguments = ("-s", "--", *arguments) if arguments else ("-s",)
    elif args.shell:
        shell = command if len(parts) == 1 else shlex.join(parts)
        arguments = ()
    env = {}
    for item in args.env:
        key, _, value = item.partition("=")
        env[key] = value
    files: list[str | Path | UploadFileSpec] = [
        UploadFileSpec(path=item.instance_path, source=Path(item.host_path), uid=item.uid, gid=item.gid, mode=item.mode)
        for item in _expand_mapped_files(args.file, args.file_excludes)
    ]
    return RunRequest(
        command=None if shell is not None else command,
        shell=shell,
        args=arguments,
        stdin=stdin,
        files=files or None,
        cwd=args.cwd or None,
        env=env or None,
        preserve_env=args.preserve_env,
        disposable=args.disposable,
        timeout=args.timeout,
        hostname=args.hostname,
        truncate_output_at=args.truncate,
    )


def stream_output(operation: OperationContract, formatter: OutputFormatter, forwarder: StdinForwarder | None) -> bool:
    last_event = None
    interrupted = False
    streamed = False
    while True:
        try:
            for event in operation.events(since=last_event):
                last_event = event.id
                if forwarder is not None and forwarder.ident is None and event.spid == 1:
                    forwarder.start()
                if event.type in ("stdout", "stderr") and isinstance(formatter, DefaultFormatter):
                    sink = sys.stdout if event.type == "stdout" else sys.stderr
                    sink.buffer.write(decode_chunk(event.data))
                    sink.buffer.flush()
                    streamed = True
            return streamed
        except KeyboardInterrupt:
            if not interrupted:
                try:
                    operation.signal("INT")
                except ContreeError:
                    pass
                else:
                    interrupted = True
                    logger.info("Sent SIGINT to operation %s; Ctrl-C again cancels it", operation.uuid)
                    continue
            with contextlib.suppress(ContreeError, KeyboardInterrupt):
                operation.cancel()
            raise


def cmd_run(args: RunArgs) -> int | None:
    formatter = FORMATTER.get()
    if not (args.detach or formatter.STREAM or isinstance(formatter, DefaultFormatter)):
        print(f"Unsupported output format for foreground runs ({type(formatter).__name__})", file=sys.stderr)
        return 1

    client = CLIENT.get()
    store = SESSION_STORE.get()
    if args.use:
        store.set_image(client.resolve_image(args.use), kind="use", title=args.use, client=client)
    try:
        request = build_request(args)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    sdk = store.open_session(client)
    origin = sdk.tip_id
    branch = next(name for name, active in sdk.list_branches() if active)
    reader_cm: AbstractContextManager[PlatformStdInReader | None] = contextlib.nullcontext(None)
    if request.stdin is None:
        try:
            stdin_fd = sys.stdin.fileno()
        except (OSError, ValueError, io.UnsupportedOperation):
            stdin_fd = -1
        if isinstance(stdin_fd, int) and stdin_fd >= 0:
            reader_cm = StdInReader(fd=stdin_fd)

    with reader_cm as reader:
        if reader is not None:
            try:
                first = reader.queue.get(timeout=STDIN_FIRST_CHUNK_TIMEOUT)
            except queue.Empty:
                request = replace(request, stdin_open=True)
            else:
                if not first.close:
                    request = replace(request, stdin=decode_chunk(first.to_dict()), stdin_open=True)
        operation = sdk.spawn_request(request)
        forwarder = StdinForwarder(operation, reader.queue) if request.stdin_open and reader is not None else None
        if args.detach:
            try:
                sdk.detach(operation)
            except BaseException:
                with contextlib.suppress(Exception):
                    operation.cancel()
                raise
            store.create_operation_branch(
                operation.uuid, disposable=args.disposable, node_id=origin, title=request.title
            )
            row = {"uuid": operation.uuid, "status": "PENDING"}
            if forwarder is not None:
                # Close this temporary subscription while the detached operation continues.
                events = client.follow_operation_events(operation.uuid)
                try:
                    for event in events:
                        if event.spid == 1:
                            forwarder.run()
                            break
                finally:
                    close = getattr(events, "close", None)
                    if close is not None:
                        close()
                row = operation.status().to_dict()
            formatter.configure(tail=("error",))
            formatter(**row)
            formatter.flush()
            return 1 if forwarder is not None and forwarder.error else None

        try:
            with operation:
                try:
                    streamed = stream_output(operation, formatter, forwarder)
                except BrokenPipeError:
                    with contextlib.suppress(ContreeError):
                        operation.cancel()
                    raise
                try:
                    operation.wait()
                except (FailedOperationError, InterruptedError):
                    if operation.response is None:
                        raise
                else:
                    if args.disposable:
                        store.create_operation_branch(
                            operation.uuid, disposable=True, node_id=origin, title=request.title
                        )
                    else:
                        sdk.commit_result(operation, title=" ".join(args.command_args))
                        store.save_position(sdk, expected_node=origin, branch=branch)
        except BrokenPipeError:
            with contextlib.suppress(OSError), open(os.devnull, "wb") as sink:
                os.dup2(sink.fileno(), sys.stdout.fileno())
            raise SystemExit(141) from None
        finally:
            if forwarder is not None:
                forwarder.abandon()

        if operation.response is None:
            raise RuntimeError("Completed operation has no response")
        op = operation.response.to_dict()
        store.cache[(operation.uuid, "operation")] = op
        metadata = op.get("metadata") or {}
        state = (metadata.get("result") or {}).get("state") or {}
        if state.get("timed_out"):
            logger.warning("Operation %s timed out after %ss", operation.uuid, args.timeout)
        elif op["status"] != "SUCCESS":
            logger.critical("Operation %s ended with status %s: %s", operation.uuid, op["status"], op.get("error"))
        _display_operation(op, formatter, live_streamed=streamed)
        code = state.get("exit_code")
        return code if isinstance(code, int) else (None if op["status"] == "SUCCESS" else 1)
