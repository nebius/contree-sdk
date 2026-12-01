from __future__ import annotations

import io
import json
import logging
import os
import queue
from contextvars import copy_context
from unittest.mock import MagicMock, patch

import pytest
from contree_client.exceptions import APIStatusError, NotFoundError
from contree_client.models import (
    ClosableStreamRepr,
    File,
    FileResponse,
    InstanceSpawnResponse,
    OperationEvent,
    OperationResponse,
    StreamRepr,
)

import contree_sdk.cli.commands.run as run_module
from contree_sdk.cli import FORMATTER, SESSION_STORE
from contree_sdk.cli.commands.run import (
    RunArgs,
    StdinForwarder,
    _expand_mapped_files,
    _is_excluded,
    cmd_run,
    stream_output,
)
from contree_sdk.cli.mapped_file import MappedFile
from contree_sdk.cli.output import CSVFormatter, DefaultFormatter, JSONFormatter, TableFormatter, TSVFormatter
from contree_sdk.cli.session import SessionStore
from tests.unit.cli.conftest import ContreeTestClient


IMG_UUID = "a1b2c3d4-5678-9abc-def0-111111111111"
IMG_NEW = "c3d4e5f6-789a-bcde-f012-333333333333"
IMG_NEW2 = "d4e5f6a7-89ab-cdef-0123-444444444444"
IMG_SOME = "b2c3d4e5-6789-abcd-ef01-222222222222"

# A prepared mock outcome: (operation name, result model or exception).
MockSpec = tuple[str, object]


def _spawn_response(uuid: str = "op-1") -> MockSpec:
    return ("spawn_instance", InstanceSpawnResponse.from_dict({"uuid": uuid}))


def op_body(
    uuid: str = "op-1",
    status: str = "SUCCESS",
    *,
    exit_code: int | None = 0,
    stdout: dict | None = None,
    stderr: dict | None = None,
    duration: float | None = 2.0,
    error: str | None = None,
    image: str = IMG_NEW,
    state_extra: dict | None = None,
) -> dict:
    """Full GET /v1/operations/{uuid} payload as the API returns it."""
    state: dict = {}
    if exit_code is not None:
        state["exit_code"] = exit_code
    if state_extra:
        state.update(state_extra)
    instance_result: dict | None = None
    if stdout is not None or stderr is not None or state:
        instance_result = {
            "stdout": stdout,
            "stderr": stderr,
            "state": state or None,
        }
    # OperationInstanceMetadata requires `command` and `image` on the
    # wire; the API always echoes the spawn parameters back here.
    return {
        "uuid": uuid,
        "kind": "instance",
        "result_image_uuid": image,
        "status": status,
        "error": error,
        "created_at": "2026-01-01T00:00:00+00:00",
        "duration": duration,
        "metadata": {
            "command": "echo",
            "image": IMG_UUID,
            "shell": False,
            "result": instance_result,
        },
        "result": {"image": image, "tag": "latest"},
    }


def _op_response(uuid: str = "op-1", status: str = "SUCCESS", **kwargs) -> MockSpec:
    return (
        "get_operation_status",
        OperationResponse.from_dict(op_body(uuid, status, **kwargs)),
    )


def tag_lookup(uuid: str) -> MockSpec:
    """GET /v1/images?tag=... resolution result."""
    return ("inspect_find_image_by_tag", uuid)


def file_info_response(uuid: str) -> MockSpec:
    """GET /v1/files/{sha256} dedup hit: the full File record."""
    return (
        "get_file",
        File.from_dict(
            {
                "uuid": uuid,
                "sha256": "0" * 64,
                "size": 7,
                "created_at": "2026-01-01T00:00:00+00:00",
                "updated_at": "2026-01-01T00:00:00+00:00",
            }
        ),
    )


def file_missing_response() -> MockSpec:
    """GET /v1/files/{sha256} dedup miss: 404."""
    return ("get_file", NotFoundError(404, "not found"))


def file_upload_response(uuid: str, sha256: str = "0" * 64) -> MockSpec:
    """POST /v1/files success: uuid + sha256 + size."""
    return ("upload_file", FileResponse(uuid=uuid, sha256=sha256, size=7))


def apply_mocks(tc: ContreeTestClient, mocks: list[MockSpec]) -> None:
    """Queue API outcomes and complete event streams for terminal snapshots."""
    explicit_events = any(name == "iter_operation_events" for name, _ in mocks)
    for name, value in mocks:
        if isinstance(value, BaseException):
            tc.mock(name, error=value)
        else:
            tc.mock(name, value)
        if not explicit_events and name == "get_operation_status" and isinstance(value, OperationResponse):
            tc.mock("iter_operation_events", events_from_operation(value))


def events_from_operation(response: OperationResponse) -> list[OperationEvent]:
    body = response.to_dict()
    result = (body.get("metadata") or {}).get("result") or {}
    events = []
    for kind in ("stdout", "stderr"):
        if result.get(kind):
            events.append(make_event(kind, result[kind], event_id=len(events) + 1, spid=1))
    state = result.get("state") or {}
    if "exit_code" in state:
        events.append(
            make_event(
                "exit",
                exit_data(
                    state["exit_code"],
                    timed_out=state.get("timed_out", False),
                    signal=state.get("signal", -1),
                ),
                event_id=len(events) + 1,
                spid=1,
            )
        )
    events.append(
        completion_event(
            body["status"],
            event_id=len(events) + 1,
            result_image_uuid=(body.get("result") or {}).get("image"),
            error=body.get("error"),
            duration_ms=int((body.get("duration") or 0) * 1000),
        )
    )
    return events


def call_ops(tc: ContreeTestClient) -> list[str]:
    """Operation names of every recorded API call, in order."""
    return [c.operation for c in tc.calls]


def spawn_payload(tc: ContreeTestClient, index: int = 0) -> dict:
    """Reassemble the spawn_instance call into the wire-payload shape
    the old tests asserted against: positional (command, image) merged
    with the kwargs, FileSpec/StreamRepr models rendered as dicts."""
    call = tc.calls_for("spawn_instance")[index]
    payload = dict(call.kwargs)
    files = payload.get("files")
    if isinstance(files, dict):
        payload["files"] = {path: spec.to_dict() if hasattr(spec, "to_dict") else spec for path, spec in files.items()}
    stdin = payload.get("stdin")
    if stdin is not None and hasattr(stdin, "to_dict"):
        payload["stdin"] = stdin.to_dict()
    return {key: value for key, value in payload.items() if value is not Ellipsis}


def _tty_stdin() -> MagicMock:
    """Return a mock stdin that reports as a TTY (no piped input)."""
    mock = MagicMock()
    mock.isatty.return_value = True
    return mock


def _run_cmd(
    tc: ContreeTestClient,
    args: RunArgs,
    mocks: list[MockSpec],
    *,
    store: SessionStore,
    formatter=None,
    stdin_mock: MagicMock | io.IOBase | None = None,
):
    """Run cmd_run with prepared method-level mocks and mocked sleep.

    Tests that invoke cmd_run twice on the same client must queue all
    mocks in the first call (outcome queues are FIFO with a sticky
    tail) and pass [] on the second.
    """
    apply_mocks(tc, mocks)

    FORMATTER.set(formatter or JSONFormatter())
    SESSION_STORE.set(store)
    ctx = copy_context()

    with (
        patch("contree_sdk.cli.commands.run.sys.stdin", stdin_mock or _tty_stdin()),
    ):
        rc = ctx.run(cmd_run, args)
    return rc


def _default_args(**overrides) -> RunArgs:
    defaults: dict = {
        "command_args": ["echo", "hello"],
    }
    defaults.update(overrides)
    return RunArgs(**defaults)


# ── Detach mode ──────────────────────────────────────────────────────────


class TestDetach:
    def test_detach_exits_after_spawn(self, contree_client, session_store, capsys):
        session_store.set_image(IMG_UUID, kind="test")
        args = _default_args(detach=True)
        rc = _run_cmd(contree_client, args, [_spawn_response()], store=session_store)
        assert rc is None
        out = capsys.readouterr().out
        assert "op-1" in out

    def test_detach_no_poll_request(self, contree_client, session_store):
        """Only the spawn call is made, no status poll."""
        session_store.set_image(IMG_UUID, kind="test")
        args = _default_args(detach=True)
        _run_cmd(contree_client, args, [_spawn_response()], store=session_store)
        assert call_ops(contree_client) == ["spawn_instance"]

    def test_detach_shows_status(self, contree_client, session_store, capsys):
        session_store.set_image(IMG_UUID, kind="test")
        args = _default_args(detach=True)
        _run_cmd(
            contree_client,
            args,
            [_spawn_response()],
            store=session_store,
            formatter=JSONFormatter(),
        )
        parsed = json.loads(capsys.readouterr().out)
        assert parsed["uuid"] == "op-1"
        assert parsed["status"] == "PENDING"

    def test_detach_accepts_tabular_output(self, contree_client, session_store, capsys):
        session_store.set_image(IMG_UUID, kind="test")
        rc = _run_cmd(
            contree_client,
            _default_args(detach=True),
            [_spawn_response()],
            store=session_store,
            formatter=CSVFormatter(),
        )
        assert rc is None
        assert capsys.readouterr().out.splitlines() == ["uuid,status", "op-1,PENDING"]


@pytest.mark.parametrize("formatter_type", [CSVFormatter, TSVFormatter, TableFormatter])
def test_foreground_rejects_tabular_output_before_use(contree_client, session_store, capsys, formatter_type):
    session_store.set_image(IMG_UUID, kind="test")
    history = session_store.history_dag()
    rc = _run_cmd(
        contree_client,
        _default_args(use="tag:latest"),
        [tag_lookup(IMG_SOME), _spawn_response(), _op_response()],
        store=session_store,
        formatter=formatter_type(),
    )
    assert rc == 1
    assert "Unsupported output format for foreground runs" in capsys.readouterr().err
    assert call_ops(contree_client) == []
    assert session_store.current_image == IMG_UUID
    assert session_store.history_dag() == history


# ── Poll loop ────────────────────────────────────────────────────────────


class TestPollLoop:
    def test_poll_until_success(self, contree_client, session_store, capsys):
        """A completion event supplies the final operation state."""
        session_store.set_image(IMG_UUID, kind="test")
        args = _default_args()
        mocks = [
            _spawn_response(),
            _op_response(status="SUCCESS", exit_code=0),
        ]
        rc = _run_cmd(contree_client, args, mocks, store=session_store)
        assert rc == 0
        parsed = json.loads(capsys.readouterr().out)
        assert parsed["status"] == "SUCCESS"

    def test_unknown_field_filtered_by_typed_client(self, contree_client, session_store, capsys):
        """Typed response models keep only spec fields: unknown server
        fields are dropped by contree-client instead of passing through
        to JSON output, while known fields still land as-is."""
        session_store.set_image(IMG_UUID, kind="test")
        args = _default_args()
        body = op_body(status="SUCCESS", exit_code=0)
        body["future_field"] = "anything"
        mocks: list[MockSpec] = [
            _spawn_response(),
            ("get_operation_status", OperationResponse.from_dict(body)),
        ]
        _run_cmd(contree_client, args, mocks, store=session_store)
        parsed = json.loads(capsys.readouterr().out)
        assert "future_field" not in parsed
        assert parsed["status"] == "SUCCESS"
        assert parsed["uuid"] == "op-1"

    def test_poll_default_shows_stdout(self, contree_client, session_store, capsys):
        session_store.set_image(IMG_UUID, kind="test")
        args = _default_args()
        mocks = [
            _spawn_response(),
            _op_response(
                status="SUCCESS",
                exit_code=0,
                stdout={"value": "hello\n", "encoding": "ascii"},
            ),
        ]
        rc = _run_cmd(
            contree_client,
            args,
            mocks,
            store=session_store,
            formatter=DefaultFormatter(),
        )
        assert rc == 0
        out = capsys.readouterr().out
        assert "hello\n" in out

    def test_poll_until_failed(self, contree_client, session_store):
        session_store.set_image(IMG_UUID, kind="test")
        args = _default_args()
        mocks = [
            _spawn_response(),
            _op_response(status="FAILED", exit_code=None, error="timeout"),
        ]
        rc = _run_cmd(contree_client, args, mocks, store=session_store)
        assert rc == 1

    def test_poll_until_cancelled(self, contree_client, session_store):
        session_store.set_image(IMG_UUID, kind="test")
        args = _default_args()
        mocks = [
            _spawn_response(),
            _op_response(status="CANCELLED", exit_code=None),
        ]
        rc = _run_cmd(contree_client, args, mocks, store=session_store)
        assert rc == 1

    def test_failed_with_exit_code(self, contree_client, session_store):
        """FAILED with exit code (e.g. timeout kill) returns the exit code."""
        session_store.set_image(IMG_UUID, kind="test")
        args = _default_args()
        mocks = [
            _spawn_response(),
            _op_response(status="FAILED", exit_code=137, error="timeout"),
        ]
        rc = _run_cmd(contree_client, args, mocks, store=session_store)
        assert rc == 137

    def test_timed_out_logs_warning(self, contree_client, session_store, caplog):
        """``state.timed_out=true`` triggers a WARNING regardless of status.

        The API can report SUCCESS while still flagging the process as killed
        by the user-set timeout (signal=9, exit_code=-1, timed_out=true).
        """
        session_store.set_image(IMG_UUID, kind="test")
        args = _default_args(timeout=60)
        mocks = [
            _spawn_response(),
            _op_response(
                status="SUCCESS",
                exit_code=-1,
                state_extra={"timed_out": True, "signal": 9},
            ),
        ]
        with caplog.at_level(logging.WARNING, logger="contree_sdk.cli.commands.run"):
            _run_cmd(contree_client, args, mocks, store=session_store)

        records = [r for r in caplog.records if "timed out" in r.getMessage()]
        assert len(records) == 1
        assert records[0].levelno == logging.WARNING
        assert "60s" in records[0].getMessage()

    def test_failed_without_timeout_still_fatal(self, contree_client, session_store, caplog):
        """A non-timeout FAILED keeps emitting at FATAL severity."""
        session_store.set_image(IMG_UUID, kind="test")
        args = _default_args()
        mocks = [
            _spawn_response(),
            _op_response(status="FAILED", exit_code=1, error="oom"),
        ]
        with caplog.at_level(logging.WARNING, logger="contree_sdk.cli.commands.run"):
            _run_cmd(contree_client, args, mocks, store=session_store)

        ended = [r for r in caplog.records if "ended with status" in r.getMessage()]
        assert len(ended) == 1
        assert ended[0].levelno == logging.CRITICAL

    def test_success_without_timeout_logs_nothing(self, contree_client, session_store, caplog):
        """Plain SUCCESS does not emit a timeout warning."""
        session_store.set_image(IMG_UUID, kind="test")
        args = _default_args()
        mocks = [
            _spawn_response(),
            _op_response(status="SUCCESS", exit_code=0),
        ]
        with caplog.at_level(logging.WARNING, logger="contree_sdk.cli.commands.run"):
            _run_cmd(contree_client, args, mocks, store=session_store)
        assert [r for r in caplog.records if "timed out" in r.getMessage()] == []

    def test_exit_code_propagated(self, contree_client, session_store):
        session_store.set_image(IMG_UUID, kind="test")
        args = _default_args()
        mocks = [
            _spawn_response(),
            _op_response(status="SUCCESS", exit_code=42),
        ]
        rc = _run_cmd(contree_client, args, mocks, store=session_store)
        assert rc == 42

    def test_success_no_exit_code(self, contree_client, session_store):
        session_store.set_image(IMG_UUID, kind="test")
        args = _default_args()
        mocks = [
            _spawn_response(),
            _op_response(status="SUCCESS", exit_code=None),
        ]
        rc = _run_cmd(contree_client, args, mocks, store=session_store)
        assert rc is None


# ── Ctrl+C cancellation ─────────────────────────────────────────────────


# ── File upload ──────────────────────────────────────────────────────────


class TestDirectoryAttachments:
    def test_expand_directory_respects_default_excludes(self, tmp_path):
        root = tmp_path / "src"
        root.mkdir()
        (root / "main.py").write_text("print('ok')\n")
        (root / ".env").write_text("SECRET=1\n")
        git_dir = root / ".git"
        git_dir.mkdir()
        (git_dir / "config").write_text("[core]\n")
        pycache = root / "__pycache__"
        pycache.mkdir()
        (pycache / "x.pyc").write_bytes(b"x")

        mf = MappedFile.parse(f"{root}:/app")
        expanded = _expand_mapped_files([mf], [])

        instance_paths = {m.instance_path for m in expanded}
        assert "/app/main.py" in instance_paths
        assert "/app/.env" not in instance_paths
        assert "/app/.git/config" not in instance_paths
        assert "/app/__pycache__/x.pyc" not in instance_paths

    def test_expand_directory_custom_excludes(self, tmp_path):
        root = tmp_path / "proj"
        root.mkdir()
        (root / "a.txt").write_text("a")
        (root / "skip.log").write_text("log")

        mf = MappedFile.parse(f"{root}:/app")
        expanded = _expand_mapped_files([mf], ["*.log"])

        instance_paths = {m.instance_path for m in expanded}
        assert "/app/a.txt" in instance_paths
        assert "/app/skip.log" not in instance_paths


class TestFileUpload:
    def test_file_upload(self, contree_client, session_store, tmp_path):
        """upload_file is called for each attached file after dedup miss."""
        session_store.set_image(IMG_UUID, kind="test")
        host_file = tmp_path / "data.txt"
        host_file.write_text("content")
        mf = MappedFile(
            host_path=str(host_file),
            instance_path="/app/data.txt",
            uid=0,
            gid=0,
            mode=0o644,
        )
        args = _default_args(file=[mf])

        mocks = [
            file_missing_response(),  # GET dedup miss
            file_upload_response("file-uuid-1"),  # POST /v1/files
            _spawn_response(),
            _op_response(status="SUCCESS", exit_code=0),
        ]
        rc = _run_cmd(contree_client, args, mocks, store=session_store)
        assert rc == 0

        # Verify dedup check then file upload, before the spawn
        assert call_ops(contree_client)[:3] == [
            "get_file",
            "upload_file",
            "spawn_instance",
        ]

    def test_file_uuid_in_spawn_payload(self, contree_client, session_store, tmp_path):
        """Uploaded file UUID appears in the spawn payload."""
        session_store.set_image(IMG_UUID, kind="test")
        host_file = tmp_path / "script.sh"
        host_file.write_text("#!/bin/sh")
        mf = MappedFile(
            host_path=str(host_file),
            instance_path="/app/script.sh",
            uid=1000,
            gid=1000,
            mode=0o755,
        )
        args = _default_args(file=[mf])

        mocks = [
            file_missing_response(),  # GET dedup miss
            file_upload_response("file-42"),
            _spawn_response(),
            _op_response(status="SUCCESS", exit_code=0),
        ]
        _run_cmd(contree_client, args, mocks, store=session_store)

        body = spawn_payload(contree_client)
        assert "/app/script.sh" in body["files"]
        assert body["files"]["/app/script.sh"]["uuid"] == "file-42"
        assert body["files"]["/app/script.sh"]["uid"] == 1000

    def test_file_dedup_skips_upload(self, contree_client, session_store, tmp_path):
        """get_file returns the record -> no upload, UUID reused."""
        session_store.set_image(IMG_UUID, kind="test")
        host_file = tmp_path / "data.txt"
        host_file.write_text("content")
        mf = MappedFile(
            host_path=str(host_file),
            instance_path="/app/data.txt",
            uid=0,
            gid=0,
            mode=0o644,
        )
        args = _default_args(file=[mf])

        mocks = [
            file_info_response("existing-uuid"),  # GET dedup hit
            _spawn_response(),
            _op_response(status="SUCCESS", exit_code=0),
        ]
        rc = _run_cmd(contree_client, args, mocks, store=session_store)
        assert rc == 0

        assert call_ops(contree_client)[:2] == ["get_file", "spawn_instance"]
        assert contree_client.calls_for("upload_file") == []

        # Spawn uses the existing UUID
        body = spawn_payload(contree_client)
        assert body["files"]["/app/data.txt"]["uuid"] == "existing-uuid"

    def test_file_dedup_non_404_raises(self, contree_client, session_store, tmp_path):
        """Non-404 error from get_file propagates."""
        session_store.set_image(IMG_UUID, kind="test")
        host_file = tmp_path / "data.txt"
        host_file.write_text("content")
        mf = MappedFile(
            host_path=str(host_file),
            instance_path="/app/data.txt",
            uid=0,
            gid=0,
            mode=0o644,
        )
        args = _default_args(file=[mf])

        mocks: list[MockSpec] = [("get_file", APIStatusError(403, "forbidden"))]
        with pytest.raises(APIStatusError) as exc_info:
            _run_cmd(contree_client, args, mocks, store=session_store)
        assert exc_info.value.status == 403


# ── Spawn payload ────────────────────────────────────────────────────────


class TestSpawnPayload:
    def _get_payload(self, tc: ContreeTestClient, args: RunArgs, store: SessionStore) -> dict:
        store.set_image(IMG_UUID, kind="test")
        mocks = [
            _spawn_response(),
            _op_response(status="SUCCESS", exit_code=0),
        ]
        _run_cmd(tc, args, mocks, store=store)
        return spawn_payload(tc)

    def test_basic_fields(self, contree_client, session_store):
        args = _default_args()
        payload = self._get_payload(contree_client, args, session_store)
        assert payload["image"] == IMG_UUID
        assert payload["command"] == "echo"
        assert payload["args"] == ["hello"]
        assert payload["shell"] is False
        assert payload["disposable"] is False
        assert payload["hostname"] == "linuxkit"

    def test_timeout_included(self, contree_client, session_store):
        args = _default_args(timeout=60)
        payload = self._get_payload(contree_client, args, session_store)
        assert payload["timeout"] == 60

    def test_cwd_included(self, contree_client, session_store):
        args = _default_args(cwd="/app")
        payload = self._get_payload(contree_client, args, session_store)
        assert payload["cwd"] == "/app"

    def test_cwd_empty_omitted(self, contree_client, session_store):
        args = _default_args(cwd="")
        payload = self._get_payload(contree_client, args, session_store)
        assert "cwd" not in payload

    def test_cwd_defaults_to_session_cwd(self, contree_client, session_store):
        session_store.set_image(IMG_UUID, kind="test")
        session_store.set_cwd("/work")
        args = _default_args(cwd="")
        payload = self._get_payload(contree_client, args, session_store)
        assert payload["cwd"] == "/work"

    def test_truncate_field(self, contree_client, session_store):
        args = _default_args(truncate=1024)
        payload = self._get_payload(contree_client, args, session_store)
        assert payload["truncate_output_at"] == 1024

    def test_single_command_no_args(self, contree_client, session_store):
        args = _default_args(command_args=["ls"])
        payload = self._get_payload(contree_client, args, session_store)
        assert payload["command"] == "ls"
        assert not payload.get("args")

    def test_empty_command(self, contree_client, session_store):
        args = _default_args(command_args=[])
        payload = self._get_payload(contree_client, args, session_store)
        assert payload["command"] == ""
        assert not payload.get("args")


# ── Tag resolution ───────────────────────────────────────────────────────


class TestTagResolution:
    def test_tag_resolved_before_spawn(self, contree_client, session_store):
        args = _default_args(use="tag:latest")
        mocks = [
            tag_lookup("resolved-uuid"),  # GET /v1/images?tag=latest
            _spawn_response(),
            _op_response(status="SUCCESS", exit_code=0),
        ]
        _run_cmd(contree_client, args, mocks, store=session_store)

        # First call is the tag lookup
        assert call_ops(contree_client)[0] == "inspect_find_image_by_tag"
        lookup = contree_client.calls_for("inspect_find_image_by_tag")[0]
        assert lookup.args == ("latest",)

        # Spawn uses resolved UUID
        body = spawn_payload(contree_client)
        assert body["image"] == "resolved-uuid"

    def test_uuid_passthrough(self, contree_client, session_store):
        session_store.set_image(IMG_SOME, kind="test")
        args = _default_args()
        mocks = [
            _spawn_response(),
            _op_response(status="SUCCESS", exit_code=0),
        ]
        _run_cmd(contree_client, args, mocks, store=session_store)
        assert contree_client.calls_for("inspect_find_image_by_tag") == []
        body = spawn_payload(contree_client)
        assert body["image"] == IMG_SOME


# ── Env parsing ──────────────────────────────────────────────────────────


class TestEnvParsing:
    def test_env_key_value(self, contree_client, session_store):
        session_store.set_image(IMG_UUID, kind="test")
        args = _default_args(env=["FOO=bar", "BAZ=qux"])
        mocks = [
            _spawn_response(),
            _op_response(status="SUCCESS", exit_code=0),
        ]
        _run_cmd(contree_client, args, mocks, store=session_store)
        body = spawn_payload(contree_client)
        assert body["env"] == {"FOO": "bar", "BAZ": "qux"}

    def test_env_empty_value(self, contree_client, session_store):
        session_store.set_image(IMG_UUID, kind="test")
        args = _default_args(env=["KEY="])
        mocks = [
            _spawn_response(),
            _op_response(status="SUCCESS", exit_code=0),
        ]
        _run_cmd(contree_client, args, mocks, store=session_store)
        body = spawn_payload(contree_client)
        assert body["env"] == {"KEY": ""}

    def test_no_env_omitted(self, contree_client, session_store):
        session_store.set_image(IMG_UUID, kind="test")
        args = _default_args(env=[])
        mocks = [
            _spawn_response(),
            _op_response(status="SUCCESS", exit_code=0),
        ]
        _run_cmd(contree_client, args, mocks, store=session_store)
        body = spawn_payload(contree_client)
        assert "env" not in body

    def test_session_env_no_auto_preserve(self, contree_client, session_store):
        session_store.set_image(IMG_UUID, kind="test")
        session_store.set_env("PATH", "/usr/bin:/bin")
        args = _default_args(env=[])
        mocks = [
            _spawn_response(),
            _op_response(status="SUCCESS", exit_code=0),
        ]
        _run_cmd(contree_client, args, mocks, store=session_store)
        body = spawn_payload(contree_client)
        assert body["env"] == {"PATH": "/usr/bin:/bin"}
        assert not body.get("preserve_env")

    def test_session_env_with_per_run_override(self, contree_client, session_store):
        session_store.set_image(IMG_UUID, kind="test")
        session_store.set_env("PATH", "/usr/bin:/bin")
        args = _default_args(env=["DEBUG=1"])
        mocks = [
            _spawn_response(),
            _op_response(status="SUCCESS", exit_code=0),
        ]
        _run_cmd(contree_client, args, mocks, store=session_store)
        body = spawn_payload(contree_client)
        assert body["env"] == {"PATH": "/usr/bin:/bin", "DEBUG": "1"}
        assert not body.get("preserve_env")

    def test_session_env_with_preserve_flag(self, contree_client, session_store):
        session_store.set_image(IMG_UUID, kind="test")
        session_store.set_env("PATH", "/usr/bin:/bin")
        args = _default_args(preserve_env=True)
        mocks = [
            _spawn_response(),
            _op_response(status="SUCCESS", exit_code=0),
        ]
        _run_cmd(contree_client, args, mocks, store=session_store)
        body = spawn_payload(contree_client)
        assert body["env"] == {"PATH": "/usr/bin:/bin"}
        assert body["preserve_env"] is True

    def test_preserve_env_flag(self, contree_client, session_store):
        session_store.set_image(IMG_UUID, kind="test")
        args = _default_args(preserve_env=True)
        mocks = [
            _spawn_response(),
            _op_response(status="SUCCESS", exit_code=0),
        ]
        _run_cmd(contree_client, args, mocks, store=session_store)
        body = spawn_payload(contree_client)
        assert body["preserve_env"] is True

    def test_preserve_env_with_per_run_env(self, contree_client, session_store):
        session_store.set_image(IMG_UUID, kind="test")
        args = _default_args(env=["FOO=bar"], preserve_env=True)
        mocks = [
            _spawn_response(),
            _op_response(status="SUCCESS", exit_code=0),
        ]
        _run_cmd(contree_client, args, mocks, store=session_store)
        body = spawn_payload(contree_client)
        assert body["env"] == {"FOO": "bar"}
        assert body["preserve_env"] is True


# ── Shell mode ───────────────────────────────────────────────────────────


class TestShellMode:
    def test_shell_joins_command(self, contree_client, session_store):
        session_store.set_image(IMG_UUID, kind="test")
        args = _default_args(
            command_args=["echo", "hello", "world"],
            shell=True,
        )
        mocks = [
            _spawn_response(),
            _op_response(status="SUCCESS", exit_code=0),
        ]
        _run_cmd(contree_client, args, mocks, store=session_store)
        body = spawn_payload(contree_client)
        assert body["command"] == "echo hello world"
        assert body["shell"] is True
        assert not body.get("args")

    def test_non_shell_splits_command(self, contree_client, session_store):
        session_store.set_image(IMG_UUID, kind="test")
        args = _default_args(
            command_args=["echo", "hello", "world"],
            shell=False,
        )
        mocks = [
            _spawn_response(),
            _op_response(status="SUCCESS", exit_code=0),
        ]
        _run_cmd(contree_client, args, mocks, store=session_store)
        body = spawn_payload(contree_client)
        assert body["command"] == "echo"
        assert body["args"] == ["hello", "world"]
        assert body["shell"] is False

    def test_non_shell_passes_args_raw(self, contree_client, session_store):
        """Non-shell mode: command + args go to direct exec, no shell quoting.

        The API exec's argv directly, so adding shell quotes would put
        literal quote characters into the program's argv.
        """
        session_store.set_image(IMG_UUID, kind="test")
        args = _default_args(
            command_args=["python3", "-c", "print('hello world')"],
            shell=False,
        )
        mocks = [
            _spawn_response(),
            _op_response(status="SUCCESS", exit_code=0),
        ]
        _run_cmd(contree_client, args, mocks, store=session_store)
        body = spawn_payload(contree_client)
        assert body["command"] == "python3"
        assert body["args"] == ["-c", "print('hello world')"]

    def test_shell_quotes_arg_with_spaces(self, contree_client, session_store):
        session_store.set_image(IMG_UUID, kind="test")
        args = _default_args(
            command_args=["python3", "-c", "print('hello world')"],
            shell=True,
        )
        mocks = [
            _spawn_response(),
            _op_response(status="SUCCESS", exit_code=0),
        ]
        _run_cmd(contree_client, args, mocks, store=session_store)
        body = spawn_payload(contree_client)
        # shlex.join must round-trip back through shlex.split to the
        # original argv when the remote shell parses the command.
        import shlex

        assert shlex.split(body["command"]) == [
            "python3",
            "-c",
            "print('hello world')",
        ]

    def test_shell_does_not_overquote_simple_tokens(self, contree_client, session_store):
        session_store.set_image(IMG_UUID, kind="test")
        args = _default_args(
            command_args=["ls", "-la", "/etc"],
            shell=True,
        )
        mocks = [
            _spawn_response(),
            _op_response(status="SUCCESS", exit_code=0),
        ]
        _run_cmd(contree_client, args, mocks, store=session_store)
        body = spawn_payload(contree_client)
        assert body["command"] == "ls -la /etc"

    def test_shell_passes_single_expression_verbatim(self, contree_client, session_store):
        """Single arg is treated as a pre-formed shell expression.

        `contree run -s -- 'echo 1 ; echo 2'` produces command_args with one
        element. Wrapping it via shlex.join would quote the whole string and
        sh -c would try to exec the literal as a command name.
        """
        session_store.set_image(IMG_UUID, kind="test")
        args = _default_args(
            command_args=["echo 1 ; echo 2"],
            shell=True,
        )
        mocks = [
            _spawn_response(),
            _op_response(status="SUCCESS", exit_code=0),
        ]
        _run_cmd(contree_client, args, mocks, store=session_store)
        body = spawn_payload(contree_client)
        assert body["command"] == "echo 1 ; echo 2"
        assert body["shell"] is True


# ── Session update on success ────────────────────────────────────────────


class TestStdinHandling:
    def test_skips_unready_stdin(self, contree_client, session_store):
        session_store.set_image(IMG_UUID, kind="use")
        read_fd, write_fd = os.pipe()
        os.close(write_fd)  # immediate EOF, nothing at all

        args = _default_args()
        mocks = [
            _spawn_response(),
            _op_response(status="SUCCESS", exit_code=0, image=IMG_NEW),
        ]
        fake = os.fdopen(read_fd, "rb", buffering=0)
        _run_cmd(contree_client, args, mocks, store=session_store, stdin_mock=fake)
        body = spawn_payload(contree_client)
        assert "stdin" not in body

    def test_reads_ready_stdin(self, contree_client, session_store):
        session_store.set_image(IMG_UUID, kind="use")
        read_fd, write_fd = os.pipe()
        os.write(write_fd, b"echo hi\n")
        os.close(write_fd)

        args = _default_args()
        mocks = [
            _spawn_response(),
            _op_response(status="SUCCESS", exit_code=0, image=IMG_NEW),
        ]
        fake = os.fdopen(read_fd, "rb", buffering=0)
        _run_cmd(contree_client, args, mocks, store=session_store, stdin_mock=fake)
        body = spawn_payload(contree_client)
        assert "stdin" in body
        assert body["stdin"]["value"]


class TestSessionUpdate:
    def test_success_updates_session(self, contree_client, session_store):
        """On SUCCESS with new image, session is updated."""
        session_store.set_image(IMG_UUID, kind="use")
        args = _default_args()
        mocks = [
            _spawn_response(),
            _op_response(status="SUCCESS", exit_code=0, image=IMG_NEW),
        ]
        _run_cmd(contree_client, args, mocks, store=session_store)
        assert session_store.current_image == IMG_NEW
        s = session_store.session
        assert s is not None
        assert s.last_kind == "run"

    def test_disposable_creates_branch_no_image_update(self, contree_client, session_store):
        """Disposable runs create disposable branch without changing image."""
        session_store.set_image(IMG_UUID, kind="use")
        args = _default_args(disposable=True)
        mocks = [
            _spawn_response("op-dispose"),
            _op_response("op-dispose", status="SUCCESS", exit_code=0, image=IMG_NEW),
        ]
        _run_cmd(contree_client, args, mocks, store=session_store)
        assert session_store.current_image == IMG_UUID
        branches = dict(session_store.list_branches())
        assert "disposable-op-dispose" in branches
        assert branches["disposable-op-dispose"] is False

    def test_disposable_detach_creates_branch(self, contree_client, session_store, capsys) -> None:
        session_store.set_image(IMG_UUID, kind="use")
        args = _default_args(disposable=True, detach=True)
        _run_cmd(
            contree_client,
            args,
            [_spawn_response("op-dispose-det")],
            store=session_store,
        )
        branches = dict(session_store.list_branches())
        assert "disposable-op-dispose-det" in branches
        assert branches["disposable-op-dispose-det"] is False

    def test_disposable_does_not_update_session(self, contree_client, session_store):
        """Disposable runs do not update the session image."""
        session_store.set_image(IMG_UUID, kind="use")
        args = _default_args(disposable=True)
        mocks = [
            _spawn_response(),
            _op_response(status="SUCCESS", exit_code=0, image=IMG_NEW),
        ]
        _run_cmd(contree_client, args, mocks, store=session_store)
        assert session_store.current_image == IMG_UUID

    def test_failed_does_not_update_session(self, contree_client, session_store):
        """Failed runs do not update the session image."""
        session_store.set_image(IMG_UUID, kind="use")
        args = _default_args()
        mocks = [
            _spawn_response(),
            _op_response(status="FAILED", exit_code=None, error="timeout"),
        ]
        _run_cmd(contree_client, args, mocks, store=session_store)
        assert session_store.current_image == IMG_UUID


# ── Operation caching ─────────────────────────────────────────────────────


class TestOperationCaching:
    def test_terminal_op_cached_after_run(self, contree_client, session_store):
        """Completed run caches the operation so `show` skips the API."""
        session_store.set_image(IMG_UUID, kind="use")
        args = _default_args()
        mocks = [
            _spawn_response("op-cached"),
            _op_response("op-cached", status="SUCCESS", exit_code=0),
        ]
        _run_cmd(contree_client, args, mocks, store=session_store)
        cached = session_store.cache.get(("op-cached", "operation"))
        assert cached is not None
        assert cached["status"] == "SUCCESS"

    def test_failed_op_cached_after_run(self, contree_client, session_store):
        """Failed runs also cache the terminal operation."""
        session_store.set_image(IMG_UUID, kind="use")
        args = _default_args()
        mocks = [
            _spawn_response("op-fail"),
            _op_response("op-fail", status="FAILED", exit_code=None, error="boom"),
        ]
        _run_cmd(contree_client, args, mocks, store=session_store)
        cached = session_store.cache.get(("op-fail", "operation"))
        assert cached is not None
        assert cached["status"] == "FAILED"

    def test_detach_does_not_cache(self, contree_client, session_store):
        """Detached runs exit before terminal state, nothing to cache."""
        session_store.set_image(IMG_UUID, kind="use")
        args = _default_args(detach=True)
        _run_cmd(contree_client, args, [_spawn_response("op-detach")], store=session_store)
        assert session_store.cache.get(("op-detach", "operation")) is None


# ── Pending file inclusion ────────────────────────────────────────────────


# --- Stdin forwarder ---


# --- Stdin passthrough ---


class TestStdinPassthrough:
    @staticmethod
    def _piped_stdin(data: bytes):
        read_fd, write_fd = os.pipe()
        if data:
            os.write(write_fd, data)
        os.close(write_fd)
        return os.fdopen(read_fd, "rb", buffering=0)

    def test_stdin_piped(self, contree_client, session_store):
        """Piped stdin is included in payload as base64 StreamRepr."""
        session_store.set_image(IMG_UUID, kind="test")
        args = _default_args()
        mocks = [
            _spawn_response(),
            _op_response(status="SUCCESS", exit_code=0),
        ]
        stdin_content = b"print('hello')\n"
        _run_cmd(
            contree_client,
            args,
            mocks,
            store=session_store,
            stdin_mock=self._piped_stdin(stdin_content),
        )
        body = spawn_payload(contree_client)
        assert "stdin" in body
        # Printable payloads travel verbatim; the encoding rule lives
        # in StreamRepr.from_bytes.
        assert body["stdin"]["encoding"] == "ascii"
        assert StreamRepr.from_dict(body["stdin"]).as_bytes() == stdin_content

    def test_stdin_tty_not_included(self, contree_client, session_store):
        """When stdin is a TTY, no stdin key in payload."""
        session_store.set_image(IMG_UUID, kind="test")
        args = _default_args()
        mocks = [
            _spawn_response(),
            _op_response(status="SUCCESS", exit_code=0),
        ]
        _run_cmd(contree_client, args, mocks, store=session_store)
        body = spawn_payload(contree_client)
        assert "stdin" not in body

    def test_stdin_empty_not_included(self, contree_client, session_store):
        """Piped but empty stdin does not add stdin key."""
        session_store.set_image(IMG_UUID, kind="test")
        args = _default_args()
        mocks = [
            _spawn_response(),
            _op_response(status="SUCCESS", exit_code=0),
        ]
        _run_cmd(
            contree_client,
            args,
            mocks,
            store=session_store,
            stdin_mock=self._piped_stdin(b""),
        )
        body = spawn_payload(contree_client)
        assert "stdin" not in body


# ── Interpreter mode (-I) ─────────────────────────────────────────────────


class TestInterpreterMode:
    def test_script_sent_as_stdin(self, contree_client, session_store, tmp_path):
        """With -I, script file is read, shebang stripped, body sent as stdin."""
        script = tmp_path / "script.sh"
        script.write_text("#!/usr/bin/env -S contree run -I\necho hello\n")
        session_store.set_image(IMG_UUID, kind="test")
        args = _default_args(
            command_args=[str(script)],
            interpreter=True,
        )
        mocks = [
            _spawn_response(),
            _op_response(status="SUCCESS", exit_code=0),
        ]
        rc = _run_cmd(contree_client, args, mocks, store=session_store)
        assert rc == 0
        body = spawn_payload(contree_client)
        assert body["command"] == "/bin/sh"
        assert body["shell"] is True
        assert body["args"] == ["-s"]
        assert StreamRepr.from_dict(body["stdin"]).as_bytes() == b"echo hello\n"

    def test_extra_args(self, contree_client, session_store, tmp_path):
        """Extra args after script path are passed as -s -- args."""
        script = tmp_path / "script.sh"
        script.write_text("#!/usr/bin/env -S contree run -I\nset -e\n")
        session_store.set_image(IMG_UUID, kind="test")
        args = _default_args(
            command_args=[str(script), "arg1", "arg2"],
            interpreter=True,
        )
        mocks = [
            _spawn_response(),
            _op_response(status="SUCCESS", exit_code=0),
        ]
        _run_cmd(contree_client, args, mocks, store=session_store)
        body = spawn_payload(contree_client)
        assert body["command"] == "/bin/sh"
        assert body["args"] == ["-s", "--", "arg1", "arg2"]

    def test_without_flag_no_magic(self, contree_client, session_store, tmp_path):
        """Without -I, script file is treated as a regular command."""
        script = tmp_path / "script.sh"
        script.write_text("#!/usr/bin/env -S contree run -I\necho hello\n")
        session_store.set_image(IMG_UUID, kind="test")
        args = _default_args(command_args=[str(script)])
        mocks = [
            _spawn_response(),
            _op_response(status="SUCCESS", exit_code=0),
        ]
        _run_cmd(contree_client, args, mocks, store=session_store)
        body = spawn_payload(contree_client)
        assert body["command"] == str(script)
        assert "stdin" not in body

    def test_skips_piped_stdin(self, contree_client, session_store, tmp_path):
        """When -I sets stdin from file, piped stdin is ignored."""
        script = tmp_path / "script.sh"
        script.write_text("#!/usr/bin/env -S contree run -I\necho from script\n")
        session_store.set_image(IMG_UUID, kind="test")
        args = _default_args(
            command_args=[str(script)],
            interpreter=True,
        )
        mocks = [
            _spawn_response(),
            _op_response(status="SUCCESS", exit_code=0),
        ]
        piped = MagicMock()
        piped.isatty.return_value = False
        piped.buffer = io.BytesIO(b"piped data")
        _run_cmd(
            contree_client,
            args,
            mocks,
            store=session_store,
            stdin_mock=piped,
        )
        body = spawn_payload(contree_client)
        stdin = StreamRepr.from_dict(body["stdin"])
        assert stdin.as_bytes() == b"echo from script\n"


# ── Escape sequence sanitization ─────────────────────────────────────


class TestEscapeSanitization:
    """DefaultFormatter strips breaking escape sequences from output."""

    @pytest.mark.parametrize(
        ("stream", "raw", "present", "removed"),
        [
            (
                "stdout",
                "\033[1;32mgreen\033[0m normal",
                "\033[1;32mgreen\033[0m normal",
                (),
            ),
            (
                "stdout",
                "\033[2;5Htext\033[Aup\033[Bdown\033[10Gcol",
                "text",
                ("\033[2;5H", "\033[A"),
            ),
            (
                "stdout",
                "\033[?1049hhtop output\033[?1049l",
                "htop output",
                ("\033[?1049h", "\033[?1049l"),
            ),
            ("stdout", "\033[2Jcontent\033[K", "content", ("\033[2J", "\033[K")),
            ("stderr", "\033[?25lerror msg\033[?25h", "error msg", ("\033[?25l",)),
        ],
        ids=["colors", "cursor-movement", "alternate-screen", "clear-screen", "stderr"],
    )
    def test_default_formatter_sanitizes_escapes(self, capsys, stream, raw, present, removed):
        response = op_body(
            status="SUCCESS",
            exit_code=0,
            stdout={"value": raw, "encoding": "ascii"} if stream == "stdout" else None,
            stderr={"value": raw, "encoding": "ascii"} if stream == "stderr" else None,
        )
        run_module._display_operation(response, DefaultFormatter())
        captured = capsys.readouterr()
        output = captured.out if stream == "stdout" else captured.err
        assert present in output
        assert all(escape not in output for escape in removed)

    def test_json_formatter_not_sanitized(self, capsys):
        """Non-default formatters get raw output (for structured data)."""
        raw = "\033[2Jcontent"
        response = op_body(
            status="SUCCESS",
            exit_code=0,
            stdout={"value": raw, "encoding": "ascii"},
        )
        run_module._display_operation(response, JSONFormatter())
        out = capsys.readouterr().out
        parsed = json.loads(out)
        assert "\033[2J" in parsed["stdout"]


# ── _is_excluded ─────────────────────────────────────────────────────────


class TestIsExcluded:
    def test_matches_full_path_pattern(self):
        assert _is_excluded("test.pyc", ("*.pyc",)) is True

    def test_matches_part_pattern(self):
        assert _is_excluded("src/__pycache__/x.py", ("__pycache__",)) is True

    def test_no_match(self):
        assert _is_excluded("src/main.py", ("*.pyc", "__pycache__")) is False

    def test_hidden_file(self):
        assert _is_excluded(".git", (".*",)) is True

    def test_nested_hidden(self):
        assert _is_excluded("src/.env", (".*",)) is True


# ── _expand_mapped_files extended ────────────────────────────────────────


class TestExpandMappedFilesExtended:
    def test_nonexistent_path_raises(self, tmp_path):
        # Construct MappedFile directly to bypass parse()'s os.stat call
        mf = MappedFile(
            host_path=str(tmp_path / "nope"),
            instance_path="/app",
            uid=0,
            gid=0,
            mode=0o644,
        )
        with pytest.raises(ValueError, match="neither file nor directory"):
            _expand_mapped_files([mf], [])

    def test_file_passthrough(self, tmp_path):
        f = tmp_path / "single.txt"
        f.write_text("content")
        mf = MappedFile.parse(f"{f}:/app/single.txt")
        result = _expand_mapped_files([mf], [])
        assert len(result) == 1
        assert result[0].host_path == str(f)

    def test_includes_regular_file_in_dir(self, tmp_path):
        """Expand a regular file under a mapped directory."""
        root = tmp_path / "d"
        root.mkdir()
        (root / "real.txt").write_text("ok")
        mf = MappedFile.parse(f"{root}:/app")
        result = _expand_mapped_files([mf], [])
        paths = {m.instance_path for m in result}
        assert "/app/real.txt" in paths


# ── RunArgs.from_args ────────────────────────────────────────────────────


class TestRunArgsFromArgs:
    def test_file_excludes_flattening(self):
        import argparse

        ns = argparse.Namespace(
            command_args=["echo", "hi"],
            timeout=30,
            env=[],
            hostname="linuxkit",
            disposable=False,
            interpreter=False,
            shell=False,
            file=[],
            file_excludes=[["*.log", "*.tmp"], ["*.bak"]],
            truncate=65536,
            detach=False,
            preserve_env=False,
            cwd="",
            use="",
            stdin_open=False,
        )
        args = RunArgs.from_args(ns)
        assert args.file_excludes == ["*.log", "*.tmp", "*.bak"]

    def test_strips_leading_double_dash(self):
        import argparse

        ns = argparse.Namespace(
            command_args=["--", "echo", "hi"],
            timeout=30,
            env=[],
            hostname="linuxkit",
            disposable=False,
            interpreter=False,
            shell=False,
            file=[],
            file_excludes=[],
            truncate=65536,
            detach=False,
            preserve_env=False,
            cwd="",
            use="",
            stdin_open=False,
        )
        args = RunArgs.from_args(ns)
        assert args.command_args == ["echo", "hi"]


# ── Detach pending ops cache ─────────────────────────────────────────────


# ── --use flag ──────────────────────────────────────────────────────────


class TestUseFlag:
    def test_use_resolves_tag_and_runs(self, contree_client, session_store):
        """--use resolves a tag, sets session image, then runs."""
        args = _default_args(use="tag:ubuntu:latest")
        mocks = [
            tag_lookup(IMG_UUID),
            _spawn_response(),
            _op_response(status="SUCCESS", exit_code=0, image=IMG_NEW),
        ]
        rc = _run_cmd(contree_client, args, mocks, store=session_store)
        assert rc == 0
        assert session_store.current_image == IMG_NEW

    def test_use_with_uuid(self, contree_client, session_store):
        """--use with a UUID skips tag resolution."""
        args = _default_args(use=IMG_SOME)
        mocks = [
            _spawn_response(),
            _op_response(status="SUCCESS", exit_code=0, image=IMG_NEW),
        ]
        rc = _run_cmd(contree_client, args, mocks, store=session_store)
        assert rc == 0
        assert contree_client.calls_for("inspect_find_image_by_tag") == []
        body = spawn_payload(contree_client)
        assert body["image"] == IMG_SOME

    def test_use_works_without_existing_session(self, contree_client, session_store):
        """--use creates a session even when none exists."""
        assert session_store.session is None
        args = _default_args(use=IMG_UUID)
        mocks = [
            _spawn_response(),
            _op_response(status="SUCCESS", exit_code=0, image=IMG_NEW),
        ]
        rc = _run_cmd(contree_client, args, mocks, store=session_store)
        assert rc == 0
        assert session_store.session is not None
        assert session_store.current_image == IMG_NEW

    def test_use_disposable(self, contree_client, session_store):
        """--use + --disposable sets session to use-image, run doesn't advance."""
        args = _default_args(use=IMG_UUID, disposable=True)
        mocks = [
            _spawn_response("op-use-disp"),
            _op_response(
                "op-use-disp",
                status="SUCCESS",
                exit_code=0,
                image=IMG_NEW,
            ),
        ]
        _run_cmd(contree_client, args, mocks, store=session_store)
        assert session_store.current_image == IMG_UUID

    def test_use_creates_history_entry(self, contree_client, session_store):
        """--use creates a 'use' kind history entry before the run."""
        args = _default_args(use="tag:myimage")
        mocks = [
            tag_lookup(IMG_UUID),
            _spawn_response(),
            _op_response(status="SUCCESS", exit_code=0, image=IMG_NEW),
        ]
        _run_cmd(contree_client, args, mocks, store=session_store)
        s = session_store.session
        assert s is not None
        assert s.last_kind == "run"

    def test_use_without_command_still_sets_image(
        self,
        contree_client,
        session_store,
    ):
        """--use with no command args still switches session image."""
        args = RunArgs(use=IMG_UUID)
        mocks = [
            _spawn_response(),
            _op_response(status="SUCCESS", exit_code=0, image=IMG_NEW),
        ]
        _run_cmd(contree_client, args, mocks, store=session_store)
        assert session_store.session is not None


# ---------------------------------------------------------------------------
# SSE streaming (`stream_events_until_close` and `build_op_from_summary`)
# ---------------------------------------------------------------------------


EVENT_TS = "2026-01-01T00:00:00.000000+00:00"


def full_resources() -> dict:
    """The complete per-process resource usage block every real `exit`
    event carries (all counters are required by the API schema)."""
    counters = (
        "user_time_us",
        "sys_time_us",
        "max_rss_kb",
        "shared_memory",
        "unshared_memory",
        "swaps",
        "minor_faults",
        "major_faults",
        "voluntary_ctx_switches",
        "involuntary_ctx_switches",
        "block_input_ops",
        "block_output_ops",
        "ipc_msgs_sent",
        "ipc_msgs_received",
        "signals_received",
    )
    return dict.fromkeys(counters, 0)


def exit_data(code: int = 0, *, timed_out: bool = False, signal: int = -1) -> dict:
    """Full `exit` event payload as the API emits it."""
    return {
        "pid": 4242,
        "code": code,
        "signal": signal,
        "timed_out": timed_out,
        "duration_ms": 1500,
        "resources": full_resources(),
    }


def completion_data(status: str = "SUCCESS", **overrides) -> dict:
    """Full `completion` event payload as the API emits it."""
    data: dict = {
        "status": status,
        "duration_ms": 1500,
        "result_image_uuid": IMG_NEW,
        "error": None,
        "image_size_bytes": 4096,
    }
    data.update(overrides)
    return data


def make_event(
    event_type: str,
    data: dict,
    *,
    event_id: int = 1,
    spid: int | None = None,
) -> OperationEvent:
    """Build a typed OperationEvent the way the SSE decoder does:
    payloads matching the schema become models, sparse payloads stay
    raw dicts."""
    payload: dict = {"id": event_id, "ts": EVENT_TS, "type": event_type, "data": data}
    if spid is not None:
        payload["spid"] = spid
    return OperationEvent.from_dict(payload)


def completion_event(status: str = "SUCCESS", *, event_id: int = 2, **overrides) -> OperationEvent:
    return make_event("completion", completion_data(status, **overrides), event_id=event_id)


@pytest.mark.parametrize("interrupts", [1, 2])
def test_interrupts_signal_then_cancel(interrupts):
    operation = MagicMock()
    operation.events.side_effect = [KeyboardInterrupt()] * interrupts + [iter(())]
    if interrupts == 2:
        with pytest.raises(KeyboardInterrupt):
            stream_output(operation, DefaultFormatter(), None)
        operation.cancel.assert_called_once_with()
    else:
        stream_output(operation, DefaultFormatter(), None)
        operation.cancel.assert_not_called()
    operation.signal.assert_called_once_with("INT")


def test_stdin_forwarder_preserves_binary_and_eof():
    operation = MagicMock()
    chunks = queue.Queue()
    chunks.put(ClosableStreamRepr(value="/w==", encoding="base64", close=False))
    chunks.put(ClosableStreamRepr(value="", encoding="ascii", close=True))
    forwarder = StdinForwarder(operation, chunks)
    forwarder.run()
    assert forwarder.error is None
    assert [call.args[0] for call in operation.send_stdin.call_args_list] == [b"\xff", b""]
    assert [call.kwargs["close"] for call in operation.send_stdin.call_args_list] == [False, True]


def test_detach_persists_sdk_record(contree_client, session_store):
    session_store.set_image(IMG_UUID, kind="use")
    _run_cmd(contree_client, _default_args(detach=True), [_spawn_response()], store=session_store)
    (record,) = session_store.open_session(contree_client).list_operations()
    assert record.uuid == "op-1"
    assert record.image_uuid == IMG_UUID


def test_broken_pipe_cancels_remote_run(contree_client, session_store, monkeypatch):
    session_store.set_image(IMG_UUID)
    mocks = [_spawn_response(), _op_response(), ("cancel_operation", None)]
    monkeypatch.setattr(run_module, "stream_output", MagicMock(side_effect=BrokenPipeError))
    monkeypatch.setattr(run_module.os, "dup2", MagicMock())
    with pytest.raises(SystemExit) as exc:
        _run_cmd(contree_client, _default_args(), mocks, store=session_store)
    assert exc.value.code == 141
    assert len(contree_client.calls_for("cancel_operation")) == 1


def test_staged_file_survives_reopen_and_rollback(contree_client, tmp_path):
    from contree_sdk.cli.commands.file import FileCpArgs, cmd_file_cp

    db = tmp_path / "session.db"
    source = tmp_path / "script.sh"
    source.write_bytes(b"echo staged")
    with SessionStore(db, "work") as store:
        store.set_image(IMG_UUID)
        SESSION_STORE.set(store)
        apply_mocks(contree_client, [file_info_response("staged-uuid")])
        cmd_file_cp(FileCpArgs(src=str(source), dest="/work/script.sh"))
    with SessionStore(db, "work") as store:
        mocks = [_spawn_response(), _op_response()]
        assert _run_cmd(contree_client, _default_args(), mocks, store=store) == 0
        assert spawn_payload(contree_client)["files"]["/work/script.sh"]["uuid"] == "staged-uuid"
        assert not store.pending_files()
    with SessionStore(db, "work") as store:
        store.rollback(1)
        (attachment,) = store.pending_files()
        assert attachment.instance_path == "/work/script.sh"
        assert attachment.file_uuid == "staged-uuid"
