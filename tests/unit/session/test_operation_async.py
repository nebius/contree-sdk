import asyncio
import io
from datetime import datetime, timezone

import pytest
from contree_client.exceptions import ConflictError, ServerError, TooEarlyError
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
from contree_client.runtime import RequestSpec, ResponseData
from contree_client.testing import ContreeAsyncClient

from contree_sdk import ContreeAsyncSession
from contree_sdk.exceptions import FailedOperationError
from contree_sdk.execution import OperationContext, RunRequest
from contree_sdk.session import AsyncSubprocessHandle
from contree_sdk.session.base import or_none
from contree_sdk.session.operation_async import AsyncOperation
from tests.unit.session.factories import mock_completion, operation_response, spawn_response
from tests.unit.session.lazy_clients import LiveAsyncClient
from tests.unit.session.lazy_clients import event as live_event


@pytest.fixture
def client() -> ContreeAsyncClient:
    return ContreeAsyncClient()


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


async def test_run_retries_only_pre_admission_for_standalone_operation(monkeypatch):
    client = LiveAsyncClient()
    await client.spawn_instance("base", command="sleep")
    create = client.operation_subprocess_create
    received_args = []

    async def not_ready_then_create(operation_id, command, **kwargs):
        received_args.append(kwargs["args"])
        if len(received_args) == 1:
            raise TooEarlyError(425, "control channel not connected")
        return await create(operation_id, command, **kwargs)

    monkeypatch.setattr(client, "operation_subprocess_create", not_ready_then_create)
    async with AsyncOperation(client, "op-1") as operation:
        assert (await operation.run("echo", args=(value for value in ["hello", "world"]))).spid == 2
    assert received_args == [["hello", "world"], ["hello", "world"]]

    attempts = 0

    async def ambiguous_create(operation_id, command, **kwargs):
        nonlocal attempts
        attempts += 1
        raise ServerError(504, "guest spawn timed out")

    monkeypatch.setattr(client, "operation_subprocess_create", ambiguous_create)
    await client.spawn_instance("base", command="sleep")
    async with AsyncOperation(client, "op-2") as operation:
        with pytest.raises(ServerError):
            await operation.run("echo")
    assert attempts == 1


class TestSimpleMode:
    async def test_apply_files_applies_prepared_references(self, client: ContreeAsyncClient):
        client.mock("apply_instance_file", None)
        context = OperationContext(RunRequest(command="sleep"), "session", "image", "root", "main")
        operation = AsyncOperation(client, "op-1", context=context)

        await operation.apply_files({"/work/input": FileSpec(uuid="file-1")})

        call = client.calls_for("apply_instance_file")[0]
        assert call.args == ("op-1", "file-1", "/work/input")
        assert call.kwargs == {"replace": True}
        assert operation.files == ()
        assert operation.context is not None
        assert operation.context is context
        assert operation.context.files == ()

    async def test_apply_files_validates_all_references_before_applying(self, client: ContreeAsyncClient):
        operation = AsyncOperation(client, "op-1")

        with pytest.raises(ValueError, match="cannot set uid, gid, or mode"):
            await operation.apply_files({"/ok": FileSpec(uuid="file-1"), "/bad": FileSpec(uuid="file-2", mode=0o755)})

        assert client.calls_for("apply_instance_file") == []

    async def test_wait_uses_shared_stream_and_returns_instance_result(self, client: ContreeAsyncClient):
        mock_completion(client, operation_response(result_image_uuid="img-1", exit_code=0, stdout="hi\n"))
        operation = AsyncOperation(client, "op-1")

        result = await operation.wait()

        stdout = or_none(result.stdout)
        assert stdout is not None
        assert stdout.as_text() == "hi\n"
        assert operation.response is not None
        assert operation.response.result_image_uuid == "img-1"
        assert client.calls_for("wait_operation") == []
        call = client.calls_for("follow_operation_events")[0]
        assert call.args[0] == "op-1"

    async def test_status_forwards_to_get_operation_status(self, client: ContreeAsyncClient):
        client.mock("get_operation_status", operation_response(result_image_uuid="img-1"))
        operation = AsyncOperation(client, "op-1")

        response = await operation.status(inflight=True)

        assert response.result_image_uuid == "img-1"
        call = client.calls_for("get_operation_status")[0]
        assert call.args[0] == "op-1"
        assert call.kwargs["inflight"] is True

    async def test_send_stdin_encodes_text_as_ascii(self, client: ContreeAsyncClient):
        client.mock("operation_subprocess_stdin", None)
        operation = AsyncOperation(client, "op-1")

        await operation.send_stdin("hello\n")

        call = client.calls_for("operation_subprocess_stdin")[0]
        assert call.args == ("op-1", 1, "hello\n")
        assert call.kwargs["encoding"] == "ascii"
        assert call.kwargs["close"] is True

    async def test_send_stdin_encodes_bytes_as_base64(self, client: ContreeAsyncClient):
        client.mock("operation_subprocess_stdin", None)
        operation = AsyncOperation(client, "op-1")

        await operation.send_stdin(b"\x00\x01", spid=2, close=False)

        call = client.calls_for("operation_subprocess_stdin")[0]
        assert call.args[0] == "op-1"
        assert call.args[1] == 2
        assert call.kwargs["encoding"] == "base64"
        assert call.kwargs["close"] is False

    async def test_signal_forwards_to_operation_subprocess_kill(self, client: ContreeAsyncClient):
        client.mock("operation_subprocess_kill", None)
        operation = AsyncOperation(client, "op-1")

        await operation.signal("SIGINT", spid=2)

        call = client.calls_for("operation_subprocess_kill")[0]
        assert call.args == ("op-1", 2)
        assert call.kwargs["signal"] == "SIGINT"

    async def test_cancel_forwards_to_cancel_operation(self, client: ContreeAsyncClient):
        client.mock("cancel_operation", None)
        operation = AsyncOperation(client, "op-1")

        await operation.cancel()

        assert client.calls_for("cancel_operation")[0].args == ("op-1",)

    async def test_events_forwards_to_follow_operation_events(self, client: ContreeAsyncClient):
        events = [make_event(1, "stdout", 1), make_event(2, "completion", ...)]
        client.mock("follow_operation_events", events)
        operation = AsyncOperation(client, "op-1")

        collected = [event async for event in operation.events()]

        assert collected == events

    async def test_bare_operation_reattaches_by_uuid_alone(self, client: ContreeAsyncClient):
        # every method is stateless per-UUID, so reattaching after a process restart
        # is just constructing a new handle with the same UUID - no extra state needed
        mock_completion(client, operation_response(result_image_uuid="img-1"))
        operation = AsyncOperation(client, "op-1")

        result = await operation.wait()

        assert result is not None


class TestShutdown:
    async def test_shutdown_is_a_noop_once_terminal(self, client: ContreeAsyncClient):
        operation = AsyncOperation(client, "op-1")
        operation.terminal = True

        await operation.shutdown()

        assert client.calls_for("operation_subprocess_kill") == []
        assert client.calls_for("cancel_operation") == []

    @pytest.mark.parametrize("cancel_first", [False, True])
    async def test_shutdown_without_reader_does_not_wait(self, client, monkeypatch, cancel_first):
        client.mock("cancel_operation", None)
        operation = AsyncOperation(client, "op-1")

        async def unexpected_wait(*args, **kwargs):
            pytest.fail("shutdown waited without an event reader")

        monkeypatch.setattr(operation.terminal_event, "wait", unexpected_wait)
        if cancel_first:
            await operation.cancel()
        await operation.shutdown()
        await operation.shutdown()

        assert len(client.calls_for("cancel_operation")) == 1
        assert client.calls_for("operation_subprocess_kill") == []
        assert client.calls_for("follow_operation_events") == []
        assert not operation.terminal  # An accepted cancellation is not a completion event.

    async def test_shutdown_retries_failed_cancel(self, client):
        client.mock("cancel_operation", error=OSError("cancel failed"))
        client.mock("cancel_operation", None)
        operation = AsyncOperation(client, "op-1")
        with pytest.raises(OSError, match="cancel failed"):
            await operation.shutdown()
        assert not operation.cancel_requested

        await operation.shutdown()
        await operation.shutdown()
        assert len(client.calls_for("cancel_operation")) == 2

    @pytest.mark.parametrize("explicit_shutdown", [False, True])
    @pytest.mark.parametrize("cancel_first", [False, True])
    async def test_immediate_shutdown_cancels_directly(self, client, explicit_shutdown, cancel_first):
        stalled, release = asyncio.Event(), asyncio.Event()

        class StalledOperation(AsyncOperation):
            async def open_event_stream(self):
                yield live_event("spawn")
                stalled.set()
                await release.wait()

        client.mock("cancel_operation", None)
        operation = StalledOperation(client, "op-1", shutdown_mode="immediate")
        events = operation.events(timeout=2)

        async def close_operation():
            async with operation:
                assert (await anext(events)).type == "spawn"
                await stalled.wait()
                if cancel_first:
                    await operation.cancel()
                if explicit_shutdown:
                    await operation.shutdown()
                    assert len(client.calls_for("cancel_operation")) == 1

        try:
            await asyncio.wait_for(close_operation(), 2)
            with pytest.raises(StopAsyncIteration):
                await anext(events)
            assert not release.is_set()
        finally:
            release.set()
            if operation.consumer_task is not None:
                await asyncio.wait_for(asyncio.gather(operation.consumer_task, return_exceptions=True), 2)

        (cancel,) = client.calls_for("cancel_operation")
        assert cancel.args == ("op-1",)
        assert not client.calls_for("operation_subprocess_kill")
        assert not client.calls_for("get_operation_status")

    async def test_immediate_context_exit_closes_subscription_before_reader_starts(self, client):
        client.mock("cancel_operation", None)
        client.mock("follow_operation_events", [])
        operation = AsyncOperation(client, "op-1", shutdown_mode="immediate")
        await operation.cancel()

        async def exit_context():
            async with operation:
                pass

        await asyncio.wait_for(exit_context(), timeout=1)

        with pytest.raises(StopAsyncIteration):
            await anext(operation.events(timeout=1))
        assert len(client.calls_for("cancel_operation")) == 1
        assert not client.calls_for("follow_operation_events")

    async def test_immediate_shutdown_does_not_cache_active_status_for_wait(self, client, monkeypatch):
        reading, vm_finished = asyncio.Event(), asyncio.Event()
        seen_statuses = []

        async def follow_events(_operation_id):
            reading.set()
            await vm_finished.wait()
            yield live_event("completion")

        async def get_status(_operation_id, **_kwargs):
            status = OperationStatus.CANCELLED if vm_finished.is_set() else OperationStatus.EXECUTING
            seen_statuses.append(status)
            return operation_response(status=status)

        client.mock("cancel_operation", None)
        monkeypatch.setattr(client, "follow_operation_events", follow_events)
        monkeypatch.setattr(client, "get_operation_status", get_status)
        operation = AsyncOperation(client, "op-1", shutdown_mode="immediate")
        pending_result = asyncio.create_task(operation.wait(timeout=2))

        try:
            await asyncio.wait_for(reading.wait(), timeout=1)
            await asyncio.wait_for(operation.shutdown(), timeout=1)
            with pytest.raises(FailedOperationError):
                await pending_result
            assert seen_statuses == [OperationStatus.EXECUTING]
        finally:
            vm_finished.set()
            await asyncio.gather(pending_result, return_exceptions=True)

        with pytest.raises(InterruptedError):
            await operation.wait(timeout=1)
        assert seen_statuses == [OperationStatus.EXECUTING, OperationStatus.CANCELLED]
        assert len(client.calls_for("cancel_operation")) == 1

    async def test_immediate_context_exit_discards_non_disposable_vm(self, client, monkeypatch):
        stalled, release = asyncio.Event(), asyncio.Event()
        requests = []

        async def follow_events(_operation_id):
            yield live_event("spawn")
            stalled.set()
            await release.wait()

        async def accept_cancel(spec: RequestSpec) -> ResponseData:
            requests.append((spec.method, spec.path))
            return ResponseData(status=202, headers={}, body=b"")

        client.mock("resolve_image", "base")
        client.mock("spawn_instance", spawn_response())
        monkeypatch.setattr(client, "follow_operation_events", follow_events)
        monkeypatch.setattr(client, "request", accept_cancel)
        session = ContreeAsyncSession(client, image="base")
        operation = await session.spawn("sleep", args=["60"], disposable=False, shutdown_mode="immediate")
        events = operation.events()

        async def discard_operation():
            async with operation:
                assert (await anext(events)).type == "spawn"
                await stalled.wait()
            with pytest.raises(StopAsyncIteration):
                await anext(events)

        try:
            await asyncio.wait_for(discard_operation(), timeout=2)
        finally:
            release.set()

        assert client.calls_for("spawn_instance")[0].kwargs["disposable"] is False
        assert requests == [("DELETE", "/operations/op-1")]

    async def test_immediate_context_exit_does_not_interrupt_reader_cleanup(self, client, monkeypatch):
        cleanup_started, allow_cleanup, cleanup_finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def follow_events(_operation_id):
            try:
                yield live_event("completion")
            finally:
                cleanup_started.set()
                await allow_cleanup.wait()
                cleanup_finished.set()

        client.mock("cancel_operation", None)
        monkeypatch.setattr(client, "follow_operation_events", follow_events)
        operation = AsyncOperation(client, "op-1", shutdown_mode="immediate")
        events = operation.events()

        async def exit_context():
            async with operation:
                await operation.cancel()
                assert (await anext(events)).type == "completion"
                await cleanup_started.wait()

        try:
            await asyncio.wait_for(exit_context(), timeout=1)
        finally:
            allow_cleanup.set()

        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(anext(events), timeout=1)
        assert cleanup_finished.is_set()
        assert len(client.calls_for("cancel_operation")) == 1

    async def test_immediate_context_exit_reports_observer_error_without_waiting_for_sse(self, client, monkeypatch):
        cleanup_started, allow_cleanup = asyncio.Event(), asyncio.Event()
        observer_error = OSError("log sink unavailable")

        async def follow_events(_operation_id):
            try:
                yield make_stream_event(1, "stdout", 1, "rollout output")
            finally:
                cleanup_started.set()
                await allow_cleanup.wait()

        async def observe(event, _error):
            if event is not None:
                raise observer_error

        client.mock("cancel_operation", None)
        monkeypatch.setattr(client, "follow_operation_events", follow_events)
        operation = AsyncOperation(client, "op-1", shutdown_mode="immediate")
        operation.add_observer(observe)

        async def exit_context():
            async with operation:
                await cleanup_started.wait()

        try:
            with pytest.raises(OSError, match="log sink unavailable") as raised:
                await asyncio.wait_for(exit_context(), timeout=1)
            assert raised.value is observer_error
            assert operation.consumer_task is not None
            assert not operation.consumer_task.done()
        finally:
            allow_cleanup.set()
            if operation.consumer_task is not None:
                await asyncio.wait_for(operation.consumer_task, timeout=1)

        assert len(client.calls_for("cancel_operation")) == 1

    async def test_immediate_context_exit_closes_reader_after_failed_delete(self, client, monkeypatch):
        release, closed = asyncio.Event(), asyncio.Event()
        body_error = OSError("journal write failed")

        async def follow_events(_operation_id):
            try:
                yield live_event("spawn")
                await release.wait()
            finally:
                closed.set()

        client.mock("cancel_operation", error=ServerError(503, "unavailable"))
        monkeypatch.setattr(client, "follow_operation_events", follow_events)
        operation = AsyncOperation(client, "op-1", shutdown_mode="immediate")
        events = operation.events()

        async def exit_context():
            async with operation:
                assert (await anext(events)).type == "spawn"
                raise body_error

        try:
            with pytest.raises(OSError, match="journal write failed") as raised:
                await asyncio.wait_for(exit_context(), timeout=1)
            assert raised.value is body_error
            with pytest.raises(StopAsyncIteration):
                await asyncio.wait_for(anext(events), timeout=1)
            assert closed.is_set()
        finally:
            release.set()

        assert len(client.calls_for("cancel_operation")) == 1

    async def test_immediate_shutdown_closes_stalled_reader_after_confirmed_conflict(self, client):
        class StalledOperation(AsyncOperation):
            async def open_event_stream(self):
                yield live_event("spawn")
                await asyncio.Event().wait()

        client.mock("cancel_operation", error=ConflictError(409, "already finished"))
        client.mock("get_operation_status", operation_response())
        operation = StalledOperation(client, "op-1", shutdown_mode="immediate")
        events = operation.events(timeout=1)

        assert (await anext(events)).type == "spawn"
        await asyncio.wait_for(operation.shutdown(), timeout=1)

        with pytest.raises(StopAsyncIteration):
            await anext(events)
        assert len(client.calls_for("get_operation_status")) == 1

    async def test_immediate_context_exit_reuses_terminal_status_after_conflict(self, client):
        mock_completion(client, operation_response())
        client.mock("get_operation_status", error=ServerError(503, "status unavailable"))
        client.mock("cancel_operation", error=ConflictError(409, "already finished"))
        operation = AsyncOperation(client, "op-1", shutdown_mode="immediate")

        async with operation:
            assert exit_code_of(await operation.wait(timeout=1)) == 0

        assert len(client.calls_for("cancel_operation")) == 1
        assert len(client.calls_for("get_operation_status")) == 1

    async def test_immediate_context_exit_does_not_repeat_confirmed_conflict(self, client, monkeypatch):
        status_started, release_status = asyncio.Event(), asyncio.Event()
        running = operation_response(status=OperationStatus.EXECUTING)
        finished = operation_response()

        async def get_status(_operation_id, *, inflight=False):
            if inflight:
                status_started.set()
                await release_status.wait()
                return running
            return finished

        mock_completion(client, finished)
        client.mock("cancel_operation", error=ConflictError(409, "already finished"))
        monkeypatch.setattr(client, "get_operation_status", get_status)
        operation = AsyncOperation(client, "op-1", shutdown_mode="immediate")

        async with operation:
            status_task = asyncio.create_task(operation.status(inflight=True))
            try:
                await asyncio.wait_for(status_started.wait(), timeout=1)
                await operation.shutdown()
                assert operation.response is finished
            finally:
                release_status.set()
                await status_task
            assert operation.response is running

        assert len(client.calls_for("cancel_operation")) == 1

    @pytest.mark.parametrize("status_unavailable", [False, True])
    async def test_immediate_shutdown_keeps_unconfirmed_conflict_after_sse_eof(self, client, status_unavailable):
        conflict = ConflictError(409, "cannot cancel")
        client.mock("cancel_operation", error=conflict)
        client.mock("follow_operation_events", [])
        if status_unavailable:
            client.mock("get_operation_status", error=OSError("status unavailable"))
        else:
            client.mock("get_operation_status", operation_response(status=OperationStatus.EXECUTING))
        operation = AsyncOperation(client, "op-1", shutdown_mode="immediate")
        assert [event async for event in operation.events(timeout=1)] == []

        with pytest.raises(ConflictError) as raised:
            await operation.shutdown()

        assert raised.value is conflict
        assert len(client.calls_for("get_operation_status")) == 1

    async def test_shutdown_signals_then_cancels_if_deadline_passes(self, client, monkeypatch):
        released = asyncio.Event()

        class WaitingOperation(AsyncOperation):
            async def open_event_stream(self):
                await released.wait()
                yield make_event(1, "completion", ...)

        async def cancel(uuid):
            released.set()

        monkeypatch.setattr(client, "cancel_operation", cancel)
        client.mock("operation_subprocess_kill", None)
        async with WaitingOperation(client, "op-1", shutdown_timeout=0.05) as operation:
            pass

        signal_call = client.calls_for("operation_subprocess_kill")[0]
        assert signal_call.args == ("op-1", 1)
        assert signal_call.kwargs["signal"] == "SIGTERM"
        assert operation.cancel_requested
        assert operation.terminal

    @pytest.mark.parametrize("cancel_first", [False, True])
    async def test_shutdown_closes_reader_when_cancel_does_not_end_stream(self, client, cancel_first):
        closed = asyncio.Event()

        class OpenStreamOperation(AsyncOperation):
            async def open_event_stream(self):
                try:
                    yield live_event("spawn")
                    await asyncio.Event().wait()
                finally:
                    closed.set()

        client.mock("cancel_operation", None)
        client.mock("operation_subprocess_kill", None)
        operation = OpenStreamOperation(client, "op-1", shutdown_timeout=0.01)
        await anext(operation.events(spid=1, timeout=1))
        if cancel_first:
            await operation.cancel()

        await operation.shutdown()
        await operation.shutdown()

        assert closed.is_set()
        assert operation.stream_error is None
        assert len(client.calls_for("cancel_operation")) == 1

    @pytest.mark.parametrize("failure", ["cancel", "transport"])
    async def test_shutdown_preserves_unexpected_reader_failure(self, failure):
        client = LiveAsyncClient()
        await client.spawn_instance("base", command="sleep")
        operation = AsyncOperation(client, "op-1", shutdown_timeout=0.01)
        await anext(operation.events(spid=1, timeout=1))
        if failure == "cancel":
            assert operation.consumer_task is not None
            operation.consumer_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await operation.consumer_task
        else:
            await client.streams["op-1"].put(OSError("stream failed"))
            await asyncio.wait_for(operation.terminal_event.wait(), 1)

        error = RuntimeError if failure == "cancel" else OSError
        message = "operation event reader was cancelled" if failure == "cancel" else "stream failed"
        with pytest.raises(error, match=message):
            await operation.shutdown()


class TestRichMode:
    async def test_run_outside_with_block_raises(self, client: ContreeAsyncClient):
        operation = AsyncOperation(client, "op-1")
        with pytest.raises(RuntimeError, match="context manager"):
            await operation.run("echo hi")

    async def test_enter_starts_consumer_task(self, client: ContreeAsyncClient):
        client.mock("follow_operation_events", [make_event(1, "completion", ...)])
        # the pump task may or may not have already observed `completion` by the
        # time the `async with` block exits (a real race) - mock the escalation
        # path too so either outcome of that race succeeds
        client.mock("operation_subprocess_kill", None)
        client.mock("cancel_operation", None)
        async with AsyncOperation(client, "op-1") as operation:
            assert operation.consumer_task is not None

    async def test_run_spawns_subprocess_and_demuxes_its_events(self, client: ContreeAsyncClient):
        client.mock("operation_subprocess_create", 2)
        # exit-time race guard: see test_enter_starts_consumer_task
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

        async with AsyncOperation(client, "op-1") as operation:
            handle = await operation.run("echo sub")
            collected = [event async for event in handle]
            result = await handle.wait()

        assert [event.id for event in collected] == [0, 2, 3]
        assert client.calls_for("operation_subprocess") == []
        assert isinstance(result.stdout, StreamRepr)
        assert result.stdout.as_text() == "sub output\n"
        assert exit_code_of(result) == 0
        create_call = client.calls_for("operation_subprocess_create")[0]
        assert create_call.args == ("op-1", "echo sub")

    async def test_subprocess_await_unblocks_when_operation_completes_without_its_exit(
        self, client: ContreeAsyncClient
    ):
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

        async with AsyncOperation(client, "op-1") as operation:
            handle = await operation.run("sleep 100")
            with pytest.raises(RuntimeError, match="incomplete"):
                await handle
        assert client.calls_for("operation_subprocess") == []

    async def test_pipe_to_writes_decoded_chunks_to_text_and_binary_streams(self, client: ContreeAsyncClient):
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
        async with AsyncOperation(client, "op-1") as operation:
            handle = await operation.run("echo")
            result = await handle.pipe_to(stdout=text_out, stderr=binary_err)

        assert text_out.getvalue() == "out\n"
        assert binary_err.getvalue() == b"err\n"
        assert exit_code_of(result) == 0

    async def test_exit_signals_then_waits_then_joins_consumer(self, client: ContreeAsyncClient):
        client.mock("operation_subprocess_kill", None)
        client.mock("cancel_operation", None)
        events = [make_event(1, "completion", ...)]
        client.mock("follow_operation_events", events)

        async with AsyncOperation(client, "op-1", shutdown_timeout=2) as operation:
            pass

        assert operation.terminal is True
        assert operation.consumer_task is not None
        assert operation.consumer_task.done()


class TestClaimQueue:
    # deterministic regression coverage for the pump()/run() race: pump() can observe
    # a spid's events (including its own exit) before run() gets to register a queue
    # for it, so claim_queue() must flush anything buffered rather than dropping it -
    # exercised here directly, without depending on real task scheduling to reproduce
    async def test_claim_queue_flushes_events_buffered_before_registration(self, client: ContreeAsyncClient):
        operation = AsyncOperation(client, "op-1")
        buffered = asyncio.Queue()
        buffered.put_nowait(make_stream_event(1, "stdout", 2, "sub output\n"))
        buffered.put_nowait(make_event(2, "exit", 2))
        operation.pending_events[2] = buffered

        subprocess_queue = await operation.claim_queue(2)

        first = subprocess_queue.get_nowait()
        second = subprocess_queue.get_nowait()
        assert first is not None
        assert second is not None
        assert first.id == 1
        assert second.id == 2
        assert 2 not in operation.pending_events
        assert operation.queues[2] is subprocess_queue

    async def test_claim_queue_closes_handle_immediately_if_already_terminal(self, client: ContreeAsyncClient):
        operation = AsyncOperation(client, "op-1")
        operation.terminal = True

        subprocess_queue = await operation.claim_queue(2)

        assert subprocess_queue.get_nowait() is None
        assert 2 not in operation.queues


async def test_wait_after_consuming_exit_and_repeated_wait_do_not_block(client):
    operation = AsyncOperation(client, "op-1")
    events = asyncio.Queue()
    events.put_nowait(make_event(0, "spawn", 2))
    events.put_nowait(make_event(1, "exit", 2, live_event("exit", 2, exit_code=7).data))
    handle = AsyncSubprocessHandle(operation, 2, events)
    assert len([event async for event in handle]) == 2
    first = await handle.wait(timeout=0.01)
    second = await handle.wait(timeout=0.01)
    assert first is second
    assert exit_code_of(first) == 7
    assert client.calls_for("operation_subprocess") == []


async def test_stream_failure_is_delivered_to_subprocess_waiter(client):
    client.mock("follow_operation_events", [], error=OSError("stream disconnected"))
    operation = AsyncOperation(client, "op-1")
    events = await operation.claim_queue(2)
    await operation.pump()
    handle = AsyncSubprocessHandle(operation, 2, events)
    with pytest.raises(OSError, match="stream disconnected"):
        await handle.wait(timeout=0.01)


async def test_wait_failure_cancels_operation_and_preserves_original_error(client):
    mock_completion(client, error=TimeoutError("original timeout"))
    client.mock("cancel_operation", error=OSError("cleanup failed"))
    with pytest.raises(TimeoutError, match="original timeout"):
        await AsyncOperation(client, "op-1").wait()
    assert len(client.calls_for("cancel_operation")) == 1


async def test_main_output_is_not_buffered_without_a_subprocess_consumer(client):
    client.mock("follow_operation_events", [make_stream_event(1, "stdout", 1, "data")])
    operation = AsyncOperation(client, "op-1")
    await operation.pump()
    assert operation.pending_events == {}


async def test_cancelled_wait_cancels_remote_operation(client):
    mock_completion(client, error=asyncio.CancelledError())
    client.mock("cancel_operation", None)
    with pytest.raises(asyncio.CancelledError):
        await AsyncOperation(client, "op-1").wait()
    assert len(client.calls_for("cancel_operation")) == 1


class CustomAsyncSubprocess(AsyncSubprocessHandle):
    pass


class EventOverrideOperation(AsyncOperation):
    async def open_event_stream(self):
        try:
            yield make_event(0, "spawn", 2)
            yield make_stream_event(1, "stdout", 2, "custom stream\n")
            yield make_event(2, "exit", 2)
            yield make_event(3, "completion", ...)
        finally:
            self.source_closed = True

    def create_subprocess(self, spid, events_queue):
        return CustomAsyncSubprocess(self, spid, events_queue)


async def test_rich_mode_uses_public_event_and_subprocess_hooks(client):
    client.mock("operation_subprocess_create", 2)
    async with EventOverrideOperation(client, "op-1") as operation:
        assert operation.consumer_task is not None
        await operation.consumer_task
        handle = await operation.run("echo")
        assert isinstance(handle, CustomAsyncSubprocess)
        output = io.BytesIO()
        assert exit_code_of(await handle.pipe_to(stdout=output)) == 0
        assert exit_code_of(await handle.wait()) == 0
    assert operation.source_closed
    assert output.getvalue() == b"custom stream\n"
    assert client.calls_for("follow_operation_events") == []
    assert client.calls_for("operation_subprocess") == []


async def test_wait_preserves_output_consumed_by_partial_iteration(client):
    operation = AsyncOperation(client, "op-1")
    events = asyncio.Queue()
    for event in (
        make_event(0, "spawn", 2),
        make_stream_event(1, "stdout", 2, "before"),
        make_stream_event(2, "stdout", 2, " after"),
        make_stream_event(3, "stderr", 2, "warning"),
        make_event(4, "exit", 2),
    ):
        events.put_nowait(event)
    handle = AsyncSubprocessHandle(operation, 2, events)
    iterator = handle.iterate()
    assert (await anext(iterator)).type == "spawn"
    assert (await anext(iterator)).type == "stdout"
    result = await handle.wait(timeout=1)
    assert isinstance(result.stdout, StreamRepr)
    assert isinstance(result.stderr, StreamRepr)
    assert result.stdout.as_text() == "before after"
    assert result.stderr.as_text() == "warning"
    assert await handle.pipe_to() is result
    assert client.calls_for("operation_subprocess") == []


@pytest.mark.parametrize("claim_first", [False, True])
@pytest.mark.parametrize("cap_first", [False, True])
async def test_global_size_cap_marks_existing_and_future_subprocess_output(client, claim_first, cap_first):
    cap = make_event(2, "size_cap", None, EventDataSizeCap(limit_bytes=100, file_size=100))
    events = [make_event(0, "spawn", 2), make_stream_event(1, "stdout", 2, "partial")]
    events.insert(0 if cap_first else len(events), cap)
    events.extend((make_event(3, "exit", 2), make_event(4, "completion", None)))
    client.mock("follow_operation_events", events)
    operation = AsyncOperation(client, "op-1")
    if claim_first:
        subprocess_queue = await operation.claim_queue(2)
    await operation.pump()
    if not claim_first:
        subprocess_queue = await operation.claim_queue(2)
    handle = AsyncSubprocessHandle(operation, 2, subprocess_queue)
    result = await handle.wait(timeout=1)
    assert isinstance(result.stdout, StreamRepr)
    assert isinstance(result.stderr, StreamRepr)
    assert result.stdout.as_text() == "partial"
    assert result.stdout.truncated is True
    assert result.stderr.truncated is True
    assert client.calls_for("operation_subprocess") == []


async def test_malformed_stream_error_is_preserved_for_repeated_wait(client):
    operation = AsyncOperation(client, "op-1")
    events = asyncio.Queue()
    events.put_nowait(make_event(0, "spawn", 2))
    events.put_nowait(make_event(1, "stdout", 2, EventDataStream(value="??", encoding="base64")))
    events.put_nowait(make_event(2, "exit", 2))
    handle = AsyncSubprocessHandle(operation, 2, events)
    for timeout in (1, 2):
        with pytest.raises(RuntimeError, match="invalid subprocess stdout"):
            await handle.wait(timeout=timeout)
    assert client.calls_for("operation_subprocess") == []
