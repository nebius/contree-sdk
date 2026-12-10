import io
import queue
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import pytest
from contree_client.exceptions import APIConnectionError, ConflictError, ServerError, TooEarlyError
from contree_client.models import (
    EventDataSizeCap,
    EventDataStream,
    FileSpec,
    InstanceResult,
    OperationEvent,
    OperationEventType,
    OperationStatus,
    StreamRepr,
)
from contree_client.testing import ContreeClient

from contree_sdk import ContreeSession
from contree_sdk.exceptions import FailedOperationError
from contree_sdk.execution import OperationContext, RunRequest
from contree_sdk.session import SubprocessHandle
from contree_sdk.session.base import or_none
from contree_sdk.session.operation_sync import Operation
from tests.unit.session.factories import mock_completion, operation_response, spawn_response
from tests.unit.session.lazy_clients import LiveClient
from tests.unit.session.lazy_clients import event as live_event


@pytest.fixture
def client() -> ContreeClient:
    return ContreeClient()


def make_event(id: int, type: OperationEventType, spid, data=None) -> OperationEvent:  # noqa: A002
    if data is None and type in {"spawn", "exit"}:
        data = live_event(type, spid).data
    return OperationEvent(
        id=id, ts=datetime.now(timezone.utc), type=type, data=data if data is not None else {}, spid=spid
    )


def make_stream_event(id: int, type: OperationEventType, spid: int, text: str) -> OperationEvent:  # noqa: A002
    return make_event(id, type, spid, EventDataStream(value=text, encoding="ascii"))


def exit_code_of(result: InstanceResult) -> int | None:
    state = or_none(result.state)
    return None if state is None else or_none(state.exit_code)


def test_run_retries_too_early_for_standalone_operation(monkeypatch):
    client = LiveClient()
    client.spawn_instance("base", command="sleep")
    create = client.operation_subprocess_create
    received_args = []

    def not_ready_then_create(operation_id, command, **kwargs):
        received_args.append(kwargs["args"])
        if len(received_args) == 1:
            raise TooEarlyError(425, "control channel not connected")
        return create(operation_id, command, **kwargs)

    monkeypatch.setattr(client, "operation_subprocess_create", not_ready_then_create)
    with Operation(client, "op-1") as operation:
        assert operation.run("echo", args=(value for value in ["hello", "world"])).spid == 2
    assert received_args == [["hello", "world"], ["hello", "world"]]


class TestSimpleMode:
    def test_apply_files_applies_prepared_references(self, client: ContreeClient):
        client.mock("apply_instance_file", None)
        context = OperationContext(RunRequest(command="sleep"), "session", "image", "root", "main")
        operation = Operation(client, "op-1", context=context)

        operation.apply_files({"/work/input": FileSpec(uuid="file-1")})

        call = client.calls_for("apply_instance_file")[0]
        assert call.args == ("op-1", "file-1", "/work/input")
        assert call.kwargs == {"replace": True}
        assert operation.files == ()
        assert operation.context is not None
        assert operation.context is context
        assert operation.context.files == ()

    def test_apply_files_validates_all_references_before_applying(self, client: ContreeClient):
        operation = Operation(client, "op-1")

        with pytest.raises(ValueError, match="cannot set uid, gid, or mode"):
            operation.apply_files({"/ok": FileSpec(uuid="file-1"), "/bad": FileSpec(uuid="file-2", mode=0o755)})

        assert client.calls_for("apply_instance_file") == []

    def test_wait_uses_shared_stream_and_returns_instance_result(self, client: ContreeClient):
        mock_completion(client, operation_response(result_image_uuid="img-1", exit_code=0, stdout="hi\n"))
        operation = Operation(client, "op-1")

        result = operation.wait()

        stdout = or_none(result.stdout)
        assert stdout is not None
        assert stdout.as_text() == "hi\n"
        assert operation.response is not None
        assert operation.response.result_image_uuid == "img-1"
        assert client.calls_for("wait_operation") == []
        call = client.calls_for("follow_operation_events")[0]
        assert call.args[0] == "op-1"

    def test_status_forwards_to_get_operation_status(self, client: ContreeClient):
        client.mock("get_operation_status", operation_response(result_image_uuid="img-1"))
        operation = Operation(client, "op-1")

        response = operation.status(inflight=True)

        assert response.result_image_uuid == "img-1"
        call = client.calls_for("get_operation_status")[0]
        assert call.args[0] == "op-1"
        assert call.kwargs["inflight"] is True

    def test_send_stdin_encodes_text_as_ascii(self, client: ContreeClient):
        client.mock("operation_subprocess_stdin", None)
        operation = Operation(client, "op-1")

        operation.send_stdin("hello\n")

        call = client.calls_for("operation_subprocess_stdin")[0]
        assert call.args == ("op-1", 1, "hello\n")
        assert call.kwargs["encoding"] == "ascii"
        assert call.kwargs["close"] is True

    def test_send_stdin_encodes_bytes_as_base64(self, client: ContreeClient):
        client.mock("operation_subprocess_stdin", None)
        operation = Operation(client, "op-1")

        operation.send_stdin(b"\x00\x01", spid=2, close=False)

        call = client.calls_for("operation_subprocess_stdin")[0]
        assert call.args[0] == "op-1"
        assert call.args[1] == 2
        assert call.kwargs["encoding"] == "base64"
        assert call.kwargs["close"] is False

    def test_signal_forwards_to_operation_subprocess_kill(self, client: ContreeClient):
        client.mock("operation_subprocess_kill", None)
        operation = Operation(client, "op-1")

        operation.signal("SIGINT", spid=2)

        call = client.calls_for("operation_subprocess_kill")[0]
        assert call.args == ("op-1", 2)
        assert call.kwargs["signal"] == "SIGINT"

    def test_cancel_forwards_to_cancel_operation(self, client: ContreeClient):
        client.mock("cancel_operation", None)
        operation = Operation(client, "op-1")

        operation.cancel()

        assert client.calls_for("cancel_operation")[0].args == ("op-1",)

    def test_events_forwards_to_follow_operation_events(self, client: ContreeClient):
        events = [make_event(1, "stdout", 1), make_event(2, "completion", ...)]
        client.mock("follow_operation_events", events)
        operation = Operation(client, "op-1")

        collected = list(operation.events())

        assert collected == events

    def test_bare_operation_reattaches_by_uuid_alone(self, client: ContreeClient):
        # every method is stateless per-UUID, so reattaching after a process restart
        # is just constructing a new handle with the same UUID - no extra state needed
        mock_completion(client, operation_response(result_image_uuid="img-1"))
        operation = Operation(client, "op-1")

        result = operation.wait()

        assert result is not None


class TestShutdown:
    def test_shutdown_is_a_noop_once_terminal(self, client: ContreeClient):
        operation = Operation(client, "op-1")
        operation.terminal = True

        operation.shutdown()

        assert client.calls_for("operation_subprocess_kill") == []
        assert client.calls_for("cancel_operation") == []

    @pytest.mark.parametrize("cancel_first", [False, True])
    def test_shutdown_without_reader_does_not_wait(self, client, monkeypatch, cancel_first):
        client.mock("cancel_operation", None)
        operation = Operation(client, "op-1")

        def unexpected_wait(*args, **kwargs):
            pytest.fail("shutdown waited without an event reader")

        monkeypatch.setattr(operation.terminal_event, "wait", unexpected_wait)
        if cancel_first:
            operation.cancel()
        operation.shutdown()
        operation.shutdown()

        assert len(client.calls_for("cancel_operation")) == 1
        assert client.calls_for("operation_subprocess_kill") == []
        assert client.calls_for("follow_operation_events") == []
        assert not operation.terminal  # An accepted cancellation is not a completion event.

    def test_shutdown_retries_failed_cancel(self, client):
        client.mock("cancel_operation", error=OSError("cancel failed"))
        client.mock("cancel_operation", None)
        operation = Operation(client, "op-1")
        with pytest.raises(OSError, match="cancel failed"):
            operation.shutdown()
        assert not operation.cancel_requested

        operation.shutdown()
        operation.shutdown()
        assert len(client.calls_for("cancel_operation")) == 2

    @pytest.mark.parametrize("explicit_shutdown", [False, True])
    def test_immediate_shutdown_discards_non_disposable_vm(self, client, monkeypatch, explicit_shutdown):
        stalled, release = threading.Event(), threading.Event()

        def follow_events(_operation_id):
            yield live_event("spawn")
            stalled.set()
            assert release.wait(5)

        def unexpected_join(*args, **kwargs):
            pytest.fail("immediate shutdown joined the blocked reader")

        client.mock("resolve_image", "base")
        client.mock("spawn_instance", spawn_response())
        client.mock("cancel_operation", None)
        monkeypatch.setattr(client, "follow_operation_events", follow_events)
        session = ContreeSession(client, image="base")
        operation = session.spawn("sleep", args=["60"], disposable=False, shutdown_mode="immediate")
        assert isinstance(operation, Operation)
        try:
            with monkeypatch.context() as patch, operation:
                events = operation.events(timeout=2)
                assert next(events).type == "spawn"
                assert stalled.wait(2)
                assert operation.consumer_thread is not None
                patch.setattr(operation.consumer_thread, "join", unexpected_join)
                if explicit_shutdown:
                    operation.shutdown()
                    assert len(client.calls_for("cancel_operation")) == 1

            with pytest.raises(StopIteration):
                next(events)
            assert not release.is_set()
        finally:
            release.set()
            if operation.consumer_thread is not None:
                operation.consumer_thread.join(2)
                assert not operation.consumer_thread.is_alive()

        assert client.calls_for("spawn_instance")[0].kwargs["disposable"] is False
        (cancel,) = client.calls_for("cancel_operation")
        assert cancel.args == ("op-1",)
        assert not client.calls_for("operation_subprocess_kill")
        assert not client.calls_for("get_operation_status")

    def test_immediate_shutdown_does_not_open_sse_if_reader_starts_after_eof(self, client):
        thread_ready, allow_reader = threading.Event(), threading.Event()

        class DelayedOperation(Operation):
            def pump(self):
                thread_ready.set()
                assert allow_reader.wait(5)
                super().pump()

        client.mock("cancel_operation", None)
        client.mock("follow_operation_events", [make_event(1, "completion", ...)])
        operation = DelayedOperation(client, "op-1", shutdown_mode="immediate")

        try:
            with operation:
                assert thread_ready.wait(2)
                operation.cancel()
            assert list(operation.events(timeout=1)) == []
        finally:
            allow_reader.set()
            if operation.consumer_thread is not None:
                operation.consumer_thread.join(2)
                assert not operation.consumer_thread.is_alive()

        assert not client.calls_for("follow_operation_events")
        assert len(client.calls_for("cancel_operation")) == 1

    def test_immediate_shutdown_does_not_cache_active_status_for_wait(self, client, monkeypatch):
        reading, vm_finished = threading.Event(), threading.Event()
        seen_statuses = []

        def follow_events(_operation_id):
            reading.set()
            assert vm_finished.wait(5)
            yield live_event("completion")

        def get_status(_operation_id, **_kwargs):
            status = OperationStatus.CANCELLED if vm_finished.is_set() else OperationStatus.EXECUTING
            seen_statuses.append(status)
            return operation_response(status=status)

        client.mock("cancel_operation", None)
        monkeypatch.setattr(client, "follow_operation_events", follow_events)
        monkeypatch.setattr(client, "get_operation_status", get_status)
        operation = Operation(client, "op-1", shutdown_mode="immediate")

        with ThreadPoolExecutor(max_workers=1) as executor:
            pending_result = executor.submit(operation.wait, timeout=2)
            try:
                assert reading.wait(1)
                operation.shutdown()
                assert operation.consumer_thread is not None
                assert operation.consumer_thread.is_alive()
                with pytest.raises(FailedOperationError):
                    pending_result.result(timeout=1)
                assert seen_statuses == [OperationStatus.EXECUTING]
            finally:
                vm_finished.set()
                if operation.consumer_thread is not None:
                    operation.consumer_thread.join(2)

        with pytest.raises(InterruptedError):
            operation.wait(timeout=1)
        assert seen_statuses == [OperationStatus.EXECUTING, OperationStatus.CANCELLED]
        assert len(client.calls_for("cancel_operation")) == 1

    def test_immediate_shutdown_ignores_events_after_subscription_ends(self, client, monkeypatch):
        stalled, release = threading.Event(), threading.Event()
        observed_events = []

        def follow_events(_operation_id):
            yield make_event(1, "spawn", 1)
            stalled.set()
            assert release.wait(5)
            yield make_stream_event(2, "stdout", 1, "last line")

        def observe(event, _error):
            if event is not None:
                observed_events.append(event)

        client.mock("cancel_operation", None)
        monkeypatch.setattr(client, "follow_operation_events", follow_events)
        operation = Operation(client, "op-1", shutdown_mode="immediate")
        operation.add_observer(observe)
        events = operation.events(timeout=2)

        try:
            with operation:
                first = next(events)
                assert stalled.wait(2)
                operation.cancel()
            assert list(events) == []
            assert operation.consumer_thread is not None
            assert operation.consumer_thread.is_alive()
        finally:
            release.set()
            if operation.consumer_thread is not None:
                operation.consumer_thread.join(2)
                assert not operation.consumer_thread.is_alive()

        assert list(operation.events(since=first.id, timeout=1)) == []
        assert observed_events == [first]
        assert len(client.calls_for("cancel_operation")) == 1

    def test_immediate_shutdown_does_not_report_late_stream_error_after_eof(self, client, monkeypatch):
        stalled, release = threading.Event(), threading.Event()
        stream_error = APIConnectionError("SSE connection reset")

        def follow_events(_operation_id):
            yield make_event(1, "spawn", 1)
            stalled.set()
            assert release.wait(5)
            raise stream_error

        client.mock("cancel_operation", None)
        monkeypatch.setattr(client, "follow_operation_events", follow_events)
        operation = Operation(client, "op-1", shutdown_mode="immediate")
        events = operation.events(timeout=2)

        try:
            with operation:
                first = next(events)
                assert stalled.wait(2)
                operation.cancel()
            assert list(events) == []
        finally:
            release.set()
            if operation.consumer_thread is not None:
                operation.consumer_thread.join(2)
                assert not operation.consumer_thread.is_alive()

        assert list(operation.events(since=first.id, timeout=1)) == []

    def test_immediate_context_exit_reports_observer_error_without_waiting_for_sse(self, client, monkeypatch):
        cleanup_started, allow_cleanup = threading.Event(), threading.Event()
        observer_error = OSError("log sink unavailable")

        def follow_events(_operation_id):
            try:
                yield make_stream_event(1, "stdout", 1, "rollout output")
            finally:
                cleanup_started.set()
                assert allow_cleanup.wait(5)

        def observe(event, _error):
            if event is not None:
                raise observer_error

        client.mock("cancel_operation", None)
        monkeypatch.setattr(client, "follow_operation_events", follow_events)
        operation = Operation(client, "op-1", shutdown_mode="immediate")
        operation.add_observer(observe)

        def exit_context():
            with operation:
                assert cleanup_started.wait(2)

        try:
            with pytest.raises(OSError, match="log sink unavailable") as raised:
                exit_context()
            assert raised.value is observer_error
            assert operation.consumer_thread is not None
            assert operation.consumer_thread.is_alive()
        finally:
            allow_cleanup.set()
            if operation.consumer_thread is not None:
                operation.consumer_thread.join(2)

        assert len(client.calls_for("cancel_operation")) == 1

    def test_immediate_context_exit_closes_subscription_after_failed_delete(self, client, monkeypatch):
        stalled, release = threading.Event(), threading.Event()
        body_error = OSError("journal write failed")

        def follow_events(_operation_id):
            yield live_event("spawn")
            stalled.set()
            assert release.wait(5)

        client.mock("cancel_operation", error=ServerError(503, "unavailable"))
        monkeypatch.setattr(client, "follow_operation_events", follow_events)
        operation = Operation(client, "op-1", shutdown_mode="immediate")
        events = operation.events(timeout=2)

        def exit_context():
            with operation:
                assert next(events).type == "spawn"
                assert stalled.wait(2)
                raise body_error

        try:
            with pytest.raises(OSError, match="journal write failed") as raised:
                exit_context()
            assert raised.value is body_error
            with pytest.raises(StopIteration):
                next(events)
            assert operation.consumer_thread is not None
            assert operation.consumer_thread.is_alive()
        finally:
            release.set()
            if operation.consumer_thread is not None:
                operation.consumer_thread.join(2)

        assert len(client.calls_for("cancel_operation")) == 1

    def test_immediate_context_exit_accepts_conflict_with_terminal_status(self, client):
        mock_completion(client, operation_response())
        client.mock("get_operation_status", error=ServerError(503, "status unavailable"))
        client.mock("cancel_operation", error=ConflictError(409, "already finished"))

        with Operation(client, "op-1", shutdown_mode="immediate") as operation:
            assert exit_code_of(operation.wait(timeout=1)) == 0

        assert len(client.calls_for("cancel_operation")) == 1
        assert len(client.calls_for("get_operation_status")) == 1

    def test_immediate_context_exit_does_not_repeat_confirmed_conflict(self, client, monkeypatch):
        status_started, release_status = threading.Event(), threading.Event()
        running = operation_response(status=OperationStatus.EXECUTING)
        finished = operation_response()

        def get_status(_operation_id, *, inflight=False):
            if inflight:
                status_started.set()
                assert release_status.wait(2)
                return running
            return finished

        mock_completion(client, finished)
        client.mock("cancel_operation", error=ConflictError(409, "already finished"))
        monkeypatch.setattr(client, "get_operation_status", get_status)
        operation = Operation(client, "op-1", shutdown_mode="immediate")

        with ThreadPoolExecutor(max_workers=1) as executor, operation:
            status_future = executor.submit(operation.status, inflight=True)
            try:
                assert status_started.wait(1)
                operation.shutdown()
                assert operation.response is finished
            finally:
                release_status.set()
            assert status_future.result(timeout=1) is running
            assert operation.response is running

        assert len(client.calls_for("cancel_operation")) == 1

    @pytest.mark.parametrize("status_unavailable", [False, True])
    def test_immediate_shutdown_keeps_unconfirmed_conflict_after_sse_eof(self, client, status_unavailable):
        conflict = ConflictError(409, "cannot cancel")
        client.mock("cancel_operation", error=conflict)
        client.mock("follow_operation_events", [])
        if status_unavailable:
            client.mock("get_operation_status", error=OSError("status unavailable"))
        else:
            client.mock("get_operation_status", operation_response(status=OperationStatus.EXECUTING))
        operation = Operation(client, "op-1", shutdown_mode="immediate")
        assert list(operation.events(timeout=1)) == []

        with pytest.raises(ConflictError) as raised:
            operation.shutdown()

        assert raised.value is conflict
        assert len(client.calls_for("get_operation_status")) == 1

    def test_shutdown_signals_then_cancels_if_deadline_passes(self, client, monkeypatch):
        released = threading.Event()

        class WaitingOperation(Operation):
            def open_event_stream(self):
                assert released.wait(2)
                yield make_event(1, "completion", ...)

        def cancel(uuid):
            released.set()

        monkeypatch.setattr(client, "cancel_operation", cancel)
        client.mock("operation_subprocess_kill", None)
        operation = WaitingOperation(client, "op-1", shutdown_timeout=0.05)
        try:
            with operation:
                pass
        finally:
            released.set()
            assert operation.consumer_thread is not None
            operation.consumer_thread.join(2)

        signal_call = client.calls_for("operation_subprocess_kill")[0]
        assert signal_call.args == ("op-1", 1)
        assert signal_call.kwargs["signal"] == "SIGTERM"
        assert operation.cancel_requested
        assert operation.terminal


class TestRichMode:
    def test_run_outside_with_block_raises(self, client: ContreeClient):
        operation = Operation(client, "op-1")
        with pytest.raises(RuntimeError, match="context manager"):
            operation.run("echo hi")

    def test_enter_starts_consumer_thread(self, client: ContreeClient):
        client.mock("follow_operation_events", [make_event(1, "completion", ...)])
        # the pump thread may or may not have already observed `completion` by the
        # time the `with` block exits (a real race) - mock the escalation path too
        # so either outcome of that race succeeds
        client.mock("operation_subprocess_kill", None)
        client.mock("cancel_operation", None)
        with Operation(client, "op-1") as operation:
            assert operation.consumer_thread is not None
            assert operation.consumer_thread.is_alive() or operation.terminal

    def test_run_spawns_subprocess_and_demuxes_its_events(self, client: ContreeClient):
        client.mock("operation_subprocess_create", 2)
        # exit-time race guard: see test_enter_starts_consumer_thread
        client.mock("operation_subprocess_kill", None)
        client.mock("cancel_operation", None)
        events = [
            make_event(0, "spawn", 2),
            make_stream_event(1, "stdout", 1, "main output\n"),
            make_stream_event(2, "stdout", 2, "sub output\n"),
            make_event(3, "exit", 2),
            make_event(4, "completion", ...),
        ]
        client.mock("follow_operation_events", events)

        with Operation(client, "op-1") as operation:
            handle = operation.run("echo sub")
            collected = list(handle)
            result = handle.wait()

        assert [event.id for event in collected] == [0, 2, 3]
        assert client.calls_for("operation_subprocess") == []
        assert isinstance(result.stdout, StreamRepr)
        assert result.stdout.as_text() == "sub output\n"
        assert exit_code_of(result) == 0
        create_call = client.calls_for("operation_subprocess_create")[0]
        assert create_call.args == ("op-1", "echo sub")

    def test_subprocess_wait_unblocks_when_operation_completes_without_its_exit(self, client: ContreeClient):
        # spid=1 finished (and the whole operation completed) before the spawned
        # subprocess's own exit event ever arrived - the handle must not hang forever
        client.mock("operation_subprocess_create", 2)
        client.mock("operation_subprocess_kill", None)
        client.mock("cancel_operation", None)
        events = [
            make_event(0, "spawn", 2),
            make_stream_event(1, "stdout", 2, "partial\n"),
            make_event(2, "completion", ...),
        ]
        client.mock("follow_operation_events", events)

        with Operation(client, "op-1") as operation:
            handle = operation.run("sleep 100")
            with pytest.raises(RuntimeError, match="incomplete"):
                handle.wait(timeout=2)
        assert client.calls_for("operation_subprocess") == []

    def test_pipe_to_writes_decoded_chunks_to_text_and_binary_streams(self, client: ContreeClient):
        client.mock("operation_subprocess_create", 2)
        client.mock("operation_subprocess_kill", None)
        client.mock("cancel_operation", None)
        events = [
            make_event(0, "spawn", 2),
            make_stream_event(1, "stdout", 2, "out\n"),
            make_stream_event(2, "stderr", 2, "err\n"),
            make_event(3, "exit", 2),
            make_event(4, "completion", ...),
        ]
        client.mock("follow_operation_events", events)

        text_out = io.StringIO()
        binary_err = io.BytesIO()
        with Operation(client, "op-1") as operation:
            handle = operation.run("echo")
            result = handle.pipe_to(stdout=text_out, stderr=binary_err)

        assert text_out.getvalue() == "out\n"
        assert binary_err.getvalue() == b"err\n"
        assert exit_code_of(result) == 0

    def test_exit_signals_then_waits_then_joins_consumer(self, client: ContreeClient):
        client.mock("operation_subprocess_kill", None)
        client.mock("cancel_operation", None)
        events = [make_event(1, "completion", ...)]
        client.mock("follow_operation_events", events)

        with Operation(client, "op-1", shutdown_timeout=2) as operation:
            pass

        assert operation.terminal is True
        assert operation.consumer_thread is not None
        assert not operation.consumer_thread.is_alive()


class TestClaimQueue:
    # deterministic regression coverage for the pump()/run() race: pump() can observe
    # a spid's events (including its own exit) before run() gets to register a queue
    # for it, so claim_queue() must flush anything buffered rather than dropping it -
    # exercised here directly, without depending on real thread timing to reproduce
    def test_claim_queue_flushes_events_buffered_before_registration(self, client: ContreeClient):
        operation = Operation(client, "op-1")
        buffered = queue.Queue()
        buffered.put(make_stream_event(1, "stdout", 2, "sub output\n"))
        buffered.put(make_event(2, "exit", 2))
        operation.pending_events[2] = buffered

        subprocess_queue = operation.claim_queue(2)

        first = subprocess_queue.get_nowait()
        second = subprocess_queue.get_nowait()
        assert first is not None
        assert second is not None
        assert first.id == 1
        assert second.id == 2
        assert 2 not in operation.pending_events
        assert operation.queues[2] is subprocess_queue

    def test_claim_queue_closes_handle_immediately_if_already_terminal(self, client: ContreeClient):
        operation = Operation(client, "op-1")
        operation.terminal = True

        subprocess_queue = operation.claim_queue(2)

        assert subprocess_queue.get_nowait() is None
        assert 2 not in operation.queues


def test_wait_after_consuming_exit_and_repeated_wait_do_not_block(client):
    operation = Operation(client, "op-1")
    events = queue.Queue()
    events.put_nowait(make_event(0, "spawn", 2))
    events.put_nowait(make_event(1, "exit", 2, live_event("exit", 2, exit_code=7).data))
    handle = SubprocessHandle(operation, 2, events)
    assert len(list(handle)) == 2
    first = handle.wait(timeout=0.01)
    second = handle.wait(timeout=0.01)
    assert first is second
    assert exit_code_of(first) == 7
    assert client.calls_for("operation_subprocess") == []


def test_stream_failure_is_delivered_to_subprocess_waiter(client):
    client.mock("follow_operation_events", [], error=OSError("stream disconnected"))
    operation = Operation(client, "op-1")
    events = operation.claim_queue(2)
    operation.pump()
    handle = SubprocessHandle(operation, 2, events)
    with pytest.raises(OSError, match="stream disconnected"):
        handle.wait(timeout=0.01)


def test_wait_failure_cancels_operation_and_preserves_original_error(client):
    mock_completion(client, error=TimeoutError("original timeout"))
    client.mock("cancel_operation", error=OSError("cleanup failed"))
    with pytest.raises(TimeoutError, match="original timeout"):
        Operation(client, "op-1").wait()
    assert len(client.calls_for("cancel_operation")) == 1


def test_main_output_is_not_buffered_without_a_subprocess_consumer(client):
    client.mock("follow_operation_events", [make_stream_event(1, "stdout", 1, "data")])
    operation = Operation(client, "op-1")
    operation.pump()
    assert operation.pending_events == {}


class CustomSubprocess(SubprocessHandle):
    pass


class EventOverrideOperation(Operation):
    def open_event_stream(self):
        try:
            yield make_event(0, "spawn", 2)
            yield make_stream_event(1, "stdout", 2, "custom stream\n")
            yield make_event(2, "exit", 2)
            yield make_event(3, "completion", ...)
        finally:
            self.source_closed = True

    def create_subprocess(self, spid, events_queue):
        return CustomSubprocess(self, spid, events_queue)


def test_rich_mode_uses_public_event_and_subprocess_hooks(client):
    client.mock("operation_subprocess_create", 2)
    with EventOverrideOperation(client, "op-1") as operation:
        # Let the finite stream finish; the handle must also receive buffered events.
        assert operation.consumer_thread is not None
        operation.consumer_thread.join(timeout=1)
        handle = operation.run("echo")
        assert isinstance(handle, CustomSubprocess)
        output = io.BytesIO()
        assert exit_code_of(handle.pipe_to(stdout=output)) == 0
        assert exit_code_of(handle.wait()) == 0
    assert operation.source_closed
    assert output.getvalue() == b"custom stream\n"
    assert client.calls_for("follow_operation_events") == []
    assert client.calls_for("operation_subprocess") == []


def test_wait_preserves_output_consumed_by_partial_iteration(client):
    operation = Operation(client, "op-1")
    events = queue.Queue()
    for event in (
        make_event(0, "spawn", 2),
        make_stream_event(1, "stdout", 2, "before"),
        make_stream_event(2, "stdout", 2, " after"),
        make_stream_event(3, "stderr", 2, "warning"),
        make_event(4, "exit", 2),
    ):
        events.put_nowait(event)
    handle = SubprocessHandle(operation, 2, events)
    iterator = iter(handle)
    assert (next(iterator)).type == "spawn"
    assert (next(iterator)).type == "stdout"
    result = handle.wait(timeout=1)
    assert isinstance(result.stdout, StreamRepr)
    assert isinstance(result.stderr, StreamRepr)
    assert result.stdout.as_text() == "before after"
    assert result.stderr.as_text() == "warning"
    assert handle.pipe_to() is result
    assert client.calls_for("operation_subprocess") == []


@pytest.mark.parametrize("claim_first", [False, True])
@pytest.mark.parametrize("cap_first", [False, True])
def test_global_size_cap_marks_existing_and_future_subprocess_output(client, claim_first, cap_first):
    cap = make_event(2, "size_cap", None, EventDataSizeCap(limit_bytes=100, file_size=100))
    events = [make_event(0, "spawn", 2), make_stream_event(1, "stdout", 2, "partial")]
    events.insert(0 if cap_first else len(events), cap)
    events.extend((make_event(3, "exit", 2), make_event(4, "completion", None)))
    client.mock("follow_operation_events", events)
    operation = Operation(client, "op-1")
    if claim_first:
        subprocess_queue = operation.claim_queue(2)
    operation.pump()
    if not claim_first:
        subprocess_queue = operation.claim_queue(2)
    handle = SubprocessHandle(operation, 2, subprocess_queue)
    result = handle.wait(timeout=1)
    assert isinstance(result.stdout, StreamRepr)
    assert isinstance(result.stderr, StreamRepr)
    assert result.stdout.as_text() == "partial"
    assert result.stdout.truncated is True
    assert result.stderr.truncated is True
    assert client.calls_for("operation_subprocess") == []


def test_malformed_stream_error_is_preserved_for_repeated_wait(client):
    operation = Operation(client, "op-1")
    events = queue.Queue()
    events.put_nowait(make_event(0, "spawn", 2))
    events.put_nowait(make_event(1, "stdout", 2, EventDataStream(value="??", encoding="base64")))
    events.put_nowait(make_event(2, "exit", 2))
    handle = SubprocessHandle(operation, 2, events)
    for timeout in (1, 2):
        with pytest.raises(RuntimeError, match="invalid subprocess stdout"):
            handle.wait(timeout=timeout)
    assert client.calls_for("operation_subprocess") == []
