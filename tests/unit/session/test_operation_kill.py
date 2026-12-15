import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import replace

import pytest
from contree_client.exceptions import APIConnectionError, ConflictError, ServerError
from contree_client.models import FileSpec, OperationStatus
from contree_client.testing import ContreeAsyncClient, ContreeClient

from contree_sdk import AsyncLazySession, ContreeAsyncSession, LazySession
from contree_sdk.session import AsyncOperation, ContreeSession, Operation
from contree_sdk.session.operation_async import AsyncSubprocessHandle
from contree_sdk.session.operation_sync import SubprocessHandle
from tests.unit.session.factories import mock_completion, operation_response, spawn_response
from tests.unit.session.lazy_clients import LiveAsyncClient, LiveClient, event


HANG_GUARD = 5
CLOSED = "operation handle is closed"


@pytest.mark.parametrize("failure", [None, ConflictError(409, "conflict"), ServerError(503, "unavailable")])
def test_kill_closes_session_spawned_handle_before_reader_start(failure):
    client = ContreeClient()
    client.mock("resolve_image", "img-uuid-0")
    client.mock("spawn_instance", spawn_response())
    client.mock("cancel_operation", None, error=failure)
    operation = ContreeSession(client, image="base").spawn("sleep")

    outcome = pytest.raises(ServerError, match="unavailable") if isinstance(failure, ServerError) else nullcontext()
    with outcome:
        operation.kill()
    with operation, pytest.raises(RuntimeError, match=CLOSED):
        operation.run("echo")
    with pytest.raises(RuntimeError, match=CLOSED):
        next(operation.events(timeout=0))
    operation.kill()

    assert [call.args for call in client.calls_for("cancel_operation")] == [("op-1",)]
    assert not client.calls_for("follow_operation_events")
    assert not client.calls_for("get_operation_status")
    assert not client.calls_for("operation_subprocess_kill")
    assert not client.calls_for("operation_subprocess_create")


@pytest.mark.parametrize("completed", [False, True])
async def test_async_kill_skips_known_completion_or_prior_acknowledgement(completed):
    client = ContreeAsyncClient()
    operation = AsyncOperation(client, "op-1")
    if completed:
        mock_completion(client, operation_response(exit_code=7))
        result = await operation.wait()
    else:
        client.mock("cancel_operation", None)
        await operation.cancel()

    await operation.kill()

    with pytest.raises(RuntimeError, match=CLOSED):
        await operation.wait(timeout=0)
    assert len(client.calls_for("cancel_operation")) == int(not completed)
    assert not client.calls_for("operation_subprocess_kill")
    if completed:
        state = result.state
        assert state is not ...
        assert state.exit_code == 7


def test_sync_kill_releases_consumers_while_transport_read_is_held(monkeypatch):
    client = ContreeClient()
    client.mock("cancel_operation", None)
    reading = threading.Event()
    unblock = threading.Event()
    eof = threading.Event()
    observed = []
    first = event("spawn", 1)

    def stream(*_args, **_kwargs):
        yield first
        reading.set()
        unblock.wait()
        yield event("exit", 1)

    def observe(message, error):
        observed.append((message, error))
        if message is None:
            eof.set()

    monkeypatch.setattr(client, "follow_operation_events", stream)
    operation = Operation(client, "op-1")
    operation.add_observer(observe)
    subscriber = operation.events()
    assert next(subscriber) == first
    assert reading.wait(HANG_GUARD)

    with ThreadPoolExecutor(max_workers=4) as pool:
        try:
            waiting = pool.submit(operation.wait)
            following = pool.submit(next, subscriber)
            writing = pool.submit(operation.pipe_stdin, (), spid=2)
            pool.submit(operation.kill).result(timeout=HANG_GUARD)
            for consumer in (waiting, following, writing):
                with pytest.raises(RuntimeError, match=CLOSED):
                    consumer.result(timeout=HANG_GUARD)
        finally:
            unblock.set()

    assert eof.wait(HANG_GUARD)
    assert [message for message, _ in observed] == [first, None]
    assert str(observed[-1][1]) == CLOSED
    assert len(client.calls_for("cancel_operation")) == 1
    assert not client.calls_for("get_operation_status")
    assert not client.calls_for("operation_subprocess_kill")


async def test_async_kill_releases_consumers_during_reader_cleanup(monkeypatch):
    client = ContreeAsyncClient()
    client.mock("cancel_operation", None)
    reading = asyncio.Event()
    cleaning = asyncio.Event()
    finish_cleanup = asyncio.Event()
    eof = asyncio.Event()
    observed = []
    first = event("spawn", 1)

    async def stream(*_args, **_kwargs):
        try:
            yield first
            reading.set()
            await asyncio.Future()
        except asyncio.CancelledError:
            cleaning.set()
            await finish_cleanup.wait()
            raise

    async def chunks():
        yield b"input"

    async def observe(message, error):
        observed.append((message, error))
        if message is None:
            eof.set()

    monkeypatch.setattr(client, "follow_operation_events", stream)
    operation = AsyncOperation(client, "op-1")
    operation.add_observer(observe)
    subscriber = operation.events()
    assert await anext(subscriber) == first
    await asyncio.wait_for(reading.wait(), HANG_GUARD)
    waiting = asyncio.create_task(operation.wait())
    following = asyncio.ensure_future(anext(subscriber))
    writing = asyncio.create_task(operation.pipe_stdin(chunks(), spid=2))
    killing = asyncio.create_task(operation.kill())
    try:
        await asyncio.wait_for(asyncio.shield(killing), HANG_GUARD)
        await asyncio.wait_for(cleaning.wait(), HANG_GUARD)
        await asyncio.wait_for(eof.wait(), HANG_GUARD)
        for consumer in (waiting, following, writing):
            with pytest.raises(RuntimeError, match=CLOSED):
                await asyncio.wait_for(consumer, HANG_GUARD)
    finally:
        finish_cleanup.set()
        await asyncio.gather(killing, waiting, following, writing, return_exceptions=True)

    await asyncio.wait_for(eof.wait(), HANG_GUARD)
    assert [message for message, _ in observed] == [first, None]
    assert str(observed[-1][1]) == CLOSED
    assert len(client.calls_for("cancel_operation")) == 1
    assert not client.calls_for("get_operation_status")
    assert not client.calls_for("operation_subprocess_kill")
    assert not client.calls_for("operation_subprocess_stdin")


async def test_async_kill_does_not_interrupt_graceful_reader_cleanup(monkeypatch):
    client = ContreeAsyncClient()
    client.mock("cancel_operation", None)
    client.mock("operation_subprocess_kill", None)
    reading = asyncio.Event()
    cleaning = asyncio.Event()
    release_cleanup = asyncio.Event()
    cleaned = asyncio.Event()
    eof = asyncio.Event()
    first = event("spawn", 1)

    async def stream(*_args, **_kwargs):
        yield first
        reading.set()
        try:
            await asyncio.Future()
        finally:
            cleaning.set()
            await release_cleanup.wait()
            cleaned.set()

    async def observe(message, _error):
        if message is None:
            eof.set()

    monkeypatch.setattr(client, "follow_operation_events", stream)
    operation = AsyncOperation(client, "op-1", shutdown_timeout=0)
    operation.add_observer(observe)
    async with operation:
        await asyncio.wait_for(reading.wait(), HANG_GUARD)
        graceful = asyncio.create_task(operation.shutdown())
        try:
            await asyncio.wait_for(cleaning.wait(), HANG_GUARD)
            await asyncio.wait_for(operation.kill(), HANG_GUARD)
            await asyncio.wait_for(graceful, HANG_GUARD)
            await asyncio.wait_for(eof.wait(), HANG_GUARD)
            with pytest.raises(RuntimeError, match=CLOSED):
                await operation.wait()
        finally:
            release_cleanup.set()
            await asyncio.wait_for(graceful, HANG_GUARD)
    await asyncio.wait_for(cleaned.wait(), HANG_GUARD)
    assert len(client.calls_for("cancel_operation")) == 1


async def test_async_kill_releases_wait_queued_behind_status(monkeypatch):
    client = ContreeAsyncClient()
    client.mock("cancel_operation", None)
    client.mock("follow_operation_events", [])
    checking = asyncio.Event()
    unblock = asyncio.Event()
    queued = asyncio.Event()

    async def status(*_args, **_kwargs):
        checking.set()
        await unblock.wait()
        return operation_response()

    monkeypatch.setattr(client, "get_operation_status", status)
    operation = AsyncOperation(client, "op-1")

    async def wait_again():
        queued.set()
        await operation.wait()

    first = asyncio.create_task(operation.wait())
    await asyncio.wait_for(checking.wait(), HANG_GUARD)
    second = asyncio.create_task(wait_again())
    try:
        await asyncio.wait_for(queued.wait(), HANG_GUARD)
        await asyncio.wait_for(operation.kill(), HANG_GUARD)
        with pytest.raises(RuntimeError, match=CLOSED):
            await asyncio.wait_for(second, HANG_GUARD)
        assert not first.done()
    finally:
        unblock.set()
        await asyncio.gather(first, second, return_exceptions=True)
    with pytest.raises(RuntimeError, match=CLOSED):
        first.result()


async def test_async_kill_uses_completion_after_stale_status_reply(monkeypatch):
    client = ContreeAsyncClient()
    client.mock("cancel_operation", None)
    client.mock("follow_operation_events", [])
    polling = asyncio.Event()
    unblock = asyncio.Event()
    stale = operation_response(status=OperationStatus.EXECUTING)

    async def status(_uuid, *, inflight=False):
        if inflight:
            polling.set()
            await unblock.wait()
            return stale
        return operation_response(exit_code=7)

    monkeypatch.setattr(client, "get_operation_status", status)
    operation = AsyncOperation(client, "op-1")
    poll = asyncio.create_task(operation.status(inflight=True))
    try:
        await asyncio.wait_for(polling.wait(), HANG_GUARD)
        result = await asyncio.wait_for(operation.wait(), HANG_GUARD)
    finally:
        unblock.set()
        assert await asyncio.wait_for(poll, HANG_GUARD) is stale
    assert operation.response is stale

    await operation.kill()

    assert not client.calls_for("cancel_operation")
    state = result.state
    assert state is not ...
    assert state.exit_code == 7


@pytest.mark.parametrize("cancel_caller", [False, True])
async def test_async_kill_joins_failure_and_closes_before_propagating(monkeypatch, cancel_caller):
    client = ContreeAsyncClient()
    client.mock("follow_operation_events", [])
    request_started = asyncio.Event()
    unblock = asyncio.Event()
    joining = asyncio.Event()
    calls = []
    failure = ServerError(503, "unavailable")

    async def cancel(uuid):
        calls.append(uuid)
        request_started.set()
        await unblock.wait()
        raise failure

    monkeypatch.setattr(client, "cancel_operation", cancel)
    operation = AsyncOperation(client, "op-1")

    async def join():
        joining.set()
        try:
            await operation.kill()
        except asyncio.CancelledError:
            with pytest.raises(RuntimeError, match=CLOSED):
                await operation.wait()
            raise

    async with operation:
        first = asyncio.create_task(operation.kill())
        await asyncio.wait_for(request_started.wait(), HANG_GUARD)
        second = asyncio.create_task(join())
        try:
            await asyncio.wait_for(joining.wait(), HANG_GUARD)
            if cancel_caller:
                second.cancel()
                # Give the event loop a turn to deliver cancellation before the
                # simulated client responds.
                tick = asyncio.Event()
                asyncio.get_running_loop().call_soon(tick.set)
                await tick.wait()
            assert not second.done()
        finally:
            unblock.set()
            outcomes = await asyncio.wait_for(asyncio.gather(first, second, return_exceptions=True), HANG_GUARD)
        assert outcomes[0] is failure
        if cancel_caller:
            assert isinstance(outcomes[1], asyncio.CancelledError)
        else:
            assert outcomes[1] is failure
        await operation.kill()

    assert calls == ["op-1"]
    assert not client.calls_for("get_operation_status")
    assert not client.calls_for("operation_subprocess_kill")


@pytest.mark.parametrize("first_method", ["kill", "shutdown"])
@pytest.mark.parametrize("conflict", [False, True])
async def test_async_kill_and_shutdown_join_the_same_request(monkeypatch, first_method, conflict):
    client = ContreeAsyncClient()
    started = asyncio.Event()
    release = asyncio.Event()
    joining = asyncio.Event()
    requests = []
    failure = ConflictError(409, "already settled") if conflict else ServerError(503, "unavailable")

    async def cancel(uuid):
        requests.append(uuid)
        started.set()
        await release.wait()
        raise failure

    monkeypatch.setattr(client, "cancel_operation", cancel)
    operation = AsyncOperation(client, "op-1")
    second_method = "kill" if first_method == "shutdown" else "shutdown"

    async def join():
        joining.set()
        await getattr(operation, second_method)()

    first = asyncio.create_task(getattr(operation, first_method)())
    await asyncio.wait_for(started.wait(), HANG_GUARD)
    second = asyncio.create_task(join())
    try:
        await asyncio.wait_for(joining.wait(), HANG_GUARD)
        assert not second.done()
    finally:
        release.set()
        outcomes = await asyncio.wait_for(asyncio.gather(first, second, return_exceptions=True), HANG_GUARD)

    assert outcomes == ([None, None] if conflict else [failure, failure])
    await operation.shutdown()
    await operation.kill()
    assert requests == ["op-1"]


@pytest.mark.parametrize(
    "failure",
    [
        None,
        ConflictError(409, "already settled"),
        ServerError(503, "unavailable"),
        APIConnectionError("connection lost"),
    ],
    ids=["202", "409", "503", "transport"],
)
def test_sync_kill_shares_outcome_with_graceful_shutdown(monkeypatch, failure):
    client = ContreeClient()
    client.mock("cancel_operation", error=failure)
    signaled = threading.Event()
    release_signal = threading.Event()
    release_stream = threading.Event()
    spawn = event("spawn", 1)
    signals = []

    def stream(*_args, **_kwargs):
        yield spawn
        release_stream.wait(HANG_GUARD)
        yield event("exit", 1)

    def signal(uuid, spid, *, signal):
        signals.append((uuid, spid, signal))
        signaled.set()
        assert release_signal.wait(HANG_GUARD)

    monkeypatch.setattr(client, "follow_operation_events", stream)
    monkeypatch.setattr(client, "operation_subprocess_kill", signal)
    operation = Operation(client, "op-1", shutdown_timeout=HANG_GUARD)
    subscriber = operation.events()
    assert next(subscriber) == spawn

    with ThreadPoolExecutor(max_workers=2) as pool:
        graceful = pool.submit(operation.shutdown)
        try:
            assert signaled.wait(HANG_GUARD)
            immediate = pool.submit(operation.kill)
            if failure is None or isinstance(failure, ConflictError):
                assert immediate.result(timeout=HANG_GUARD) is None
            else:
                assert immediate.exception(timeout=HANG_GUARD) is failure
            pool.submit(operation.shutdown).result(timeout=HANG_GUARD)
        finally:
            release_signal.set()
            release_stream.set()
        assert graceful.exception(timeout=HANG_GUARD) is (None if isinstance(failure, ConflictError) else failure)

    with operation, pytest.raises(RuntimeError, match=CLOSED):
        next(subscriber)
    operation.kill()
    assert [call.args for call in client.calls_for("cancel_operation")] == [("op-1",)]
    assert signals == [("op-1", 1, "SIGTERM")]


@pytest.mark.parametrize(
    "failure",
    [
        None,
        ConflictError(409, "already settled"),
        ServerError(503, "unavailable"),
        APIConnectionError("connection lost"),
    ],
    ids=["202", "409", "503", "transport"],
)
async def test_async_kill_shares_outcome_with_graceful_shutdown(monkeypatch, failure):
    client = ContreeAsyncClient()
    client.mock("cancel_operation", error=failure)
    signaled = asyncio.Event()
    spawn = event("spawn", 1)
    signals = []

    async def stream(*_args, **_kwargs):
        yield spawn
        await asyncio.Future()

    async def signal(uuid, spid, *, signal):
        signals.append((uuid, spid, signal))
        signaled.set()

    monkeypatch.setattr(client, "follow_operation_events", stream)
    monkeypatch.setattr(client, "operation_subprocess_kill", signal)
    operation = AsyncOperation(client, "op-1", shutdown_timeout=HANG_GUARD)
    subscriber = operation.events()
    assert await asyncio.wait_for(anext(subscriber), HANG_GUARD) == spawn

    graceful = asyncio.create_task(operation.shutdown())
    try:
        await asyncio.wait_for(signaled.wait(), HANG_GUARD)
        outcomes = await asyncio.wait_for(
            asyncio.gather(operation.kill(), graceful, return_exceptions=True),
            HANG_GUARD,
        )
    finally:
        await operation.kill()
        await asyncio.gather(graceful, return_exceptions=True)

    expected = None if isinstance(failure, ConflictError) else failure
    assert all(outcome is expected for outcome in outcomes)
    async with operation:
        with pytest.raises(RuntimeError, match=CLOSED):
            await anext(subscriber)
        with pytest.raises(RuntimeError, match=CLOSED):
            await anext(operation.events(timeout=0))
    await operation.shutdown()
    assert [call.args for call in client.calls_for("cancel_operation")] == [("op-1",)]
    assert signals == [("op-1", 1, "SIGTERM")]


@pytest.mark.parametrize("failure", [None, ServerError(503, "unavailable")], ids=["202", "503"])
def test_sync_kill_rejects_writes_and_stops_admitting_file_batch(monkeypatch, failure):
    client = ContreeClient()
    client.mock("cancel_operation", error=failure)
    client.mock("operation_subprocess_stdin", None)
    applying = threading.Event()
    release = threading.Event()

    applied = []

    def apply(uuid, file_uuid, path, *, replace):
        applied.append((uuid, file_uuid, path, replace))
        applying.set()
        assert release.wait(HANG_GUARD)

    monkeypatch.setattr(client, "apply_instance_file", apply)
    operation = Operation(client, "op-1")
    operation.send_stdin(b"before")
    files = {"/first": FileSpec(uuid="file-1"), "/second": FileSpec(uuid="file-2")}
    with ThreadPoolExecutor(max_workers=2) as pool:
        batch = pool.submit(operation.apply_files, files)
        try:
            assert applying.wait(HANG_GUARD)
            assert pool.submit(operation.kill).exception(timeout=HANG_GUARD) is failure
            with pytest.raises(RuntimeError, match=CLOSED):
                operation.send_stdin(b"after")
            with pytest.raises(RuntimeError, match=CLOSED):
                operation.apply_files({"relative": FileSpec(uuid="file-3")})
        finally:
            release.set()
        with pytest.raises(RuntimeError, match=CLOSED):
            batch.result(timeout=HANG_GUARD)

    assert len(client.calls_for("operation_subprocess_stdin")) == 1
    assert applied == [("op-1", "file-1", "/first", True)]


@pytest.mark.parametrize("failure", [None, ServerError(503, "unavailable")], ids=["202", "503"])
async def test_async_kill_rejects_writes_and_stops_admitting_file_batch(monkeypatch, failure):
    client = ContreeAsyncClient()
    client.mock("cancel_operation", error=failure)
    client.mock("operation_subprocess_stdin", None)
    applying = asyncio.Event()
    release = asyncio.Event()

    applied = []

    async def apply(uuid, file_uuid, path, *, replace):
        applied.append((uuid, file_uuid, path, replace))
        applying.set()
        await release.wait()

    monkeypatch.setattr(client, "apply_instance_file", apply)
    operation = AsyncOperation(client, "op-1")
    await operation.send_stdin(b"before")
    files = {"/first": FileSpec(uuid="file-1"), "/second": FileSpec(uuid="file-2")}
    batch = asyncio.create_task(operation.apply_files(files))
    try:
        await asyncio.wait_for(applying.wait(), HANG_GUARD)
        if failure is None:
            await asyncio.wait_for(operation.kill(), HANG_GUARD)
        else:
            with pytest.raises(ServerError) as error:
                await asyncio.wait_for(operation.kill(), HANG_GUARD)
            assert error.value is failure
        with pytest.raises(RuntimeError, match=CLOSED):
            await operation.send_stdin(b"after")
        with pytest.raises(RuntimeError, match=CLOSED):
            await operation.apply_files({"relative": FileSpec(uuid="file-3")})
    finally:
        release.set()
        (outcome,) = await asyncio.wait_for(asyncio.gather(batch, return_exceptions=True), HANG_GUARD)

    assert type(outcome) is RuntimeError
    assert str(outcome) == CLOSED
    assert len(client.calls_for("operation_subprocess_stdin")) == 1
    assert applied == [("op-1", "file-1", "/first", True)]


async def test_async_kill_closes_when_cancellation_fails_with_eager_task_factory():
    eager_task_factory = getattr(asyncio, "eager_task_factory", None)
    if eager_task_factory is None:
        pytest.skip("requires Python 3.12 task factory")

    client = ContreeAsyncClient()
    client.mock("cancel_operation", error=ServerError(503, "unavailable"))
    operation = AsyncOperation(client, "op-1")
    loop = asyncio.get_running_loop()
    old_task_factory = loop.get_task_factory()
    loop.set_task_factory(eager_task_factory)
    try:
        with pytest.raises(ServerError, match="unavailable"):
            await operation.kill()
        await operation.kill()
        await operation.shutdown()
    finally:
        loop.set_task_factory(old_task_factory)
    assert len(client.calls_for("cancel_operation")) == 1


@pytest.mark.parametrize("delegate", [False, True], ids=["custom", "super"])
def test_sync_kill_reuses_successful_graceful_cancel_override(delegate):
    calls = []

    class OverriddenCancel(Operation):
        def cancel(self):
            calls.append(self.uuid)
            if delegate:
                super().cancel()
            else:
                self.client.cancel_operation(self.uuid)

    client = ContreeClient()
    client.mock("cancel_operation", None)
    operation = OverriddenCancel(client, "op-1")

    operation.shutdown()
    assert operation.cancel_requested
    operation.kill()

    assert calls == ["op-1"]
    assert len(client.calls_for("cancel_operation")) == 1


@pytest.mark.parametrize("delegate", [False, True], ids=["custom", "super"])
async def test_async_kill_reuses_successful_graceful_cancel_override(delegate):
    calls = []

    class OverriddenCancel(AsyncOperation):
        async def cancel(self):
            calls.append(self.uuid)
            if delegate:
                await super().cancel()
            else:
                await self.client.cancel_operation(self.uuid)

    client = ContreeAsyncClient()
    client.mock("cancel_operation", None)
    operation = OverriddenCancel(client, "op-1")

    await operation.shutdown()
    assert operation.cancel_requested
    await operation.kill()

    assert calls == ["op-1"]
    assert len(client.calls_for("cancel_operation")) == 1


@pytest.mark.parametrize("method", ["cancel", "kill", "shutdown"])
async def test_async_cancel_override_delegates_through_child_task(method):
    class ChildTaskCancel(AsyncOperation):
        async def cancel(self):
            await asyncio.wait_for(super().cancel(), HANG_GUARD)

    client = ContreeAsyncClient()
    client.mock("cancel_operation", None)
    operation = ChildTaskCancel(client, "op-1")

    await getattr(operation, method)()
    assert [call.args for call in client.calls_for("cancel_operation")] == [("op-1",)]


async def test_async_cancel_override_cannot_delegate_after_request_failure():
    release = asyncio.Event()
    delegates = []
    failure = ServerError(503, "unavailable")

    class DeferredCancel(AsyncOperation):
        async def cancel(self):
            base_cancel = super().cancel

            async def delegate():
                await release.wait()
                await base_cancel()

            delegates.append(asyncio.create_task(delegate()))
            raise failure

    client = ContreeAsyncClient()
    client.mock("cancel_operation", None)
    operation = DeferredCancel(client, "op-1")

    try:
        with pytest.raises(ServerError) as caught:
            await operation.shutdown()
        assert caught.value is failure
    finally:
        release.set()
        await asyncio.gather(*delegates)

    assert not client.calls_for("cancel_operation")


@pytest.mark.parametrize("error", [OSError("transport failed"), ConflictError(409, "already settled")])
def test_standalone_cancel_error_preserves_observation_and_can_retry(error):
    client = ContreeClient()
    client.mock("cancel_operation", error=error)
    operation = Operation(client, "op-1")

    for _ in range(2):
        with pytest.raises(type(error)) as caught:
            operation.cancel()
        assert caught.value is error

    mock_completion(client, operation_response(exit_code=7))
    assert operation.wait() is not None
    assert len(client.calls_for("cancel_operation")) == 2


async def test_async_immediate_graceful_exit_finishes_reader_startup():
    client = ContreeAsyncClient()
    client.mock("operation_subprocess_kill", None)
    client.mock("cancel_operation", None)
    client.mock("follow_operation_events", [])

    async def use_operation():
        async with AsyncOperation(client, "op-1", shutdown_timeout=0):
            pass

    await asyncio.wait_for(use_operation(), HANG_GUARD)


@pytest.mark.parametrize("interrupted", ["stream close", "EOF observer"])
async def test_async_graceful_shutdown_finishes_delivery_when_cleanup_is_interrupted(interrupted):
    client = ContreeAsyncClient()
    closing = asyncio.Event()
    observed = []
    output = event("stdout")
    completion = replace(event("completion"), id=2, spid=...)

    class HeldCleanup(AsyncOperation):
        async def open_event_stream(self):
            try:
                yield output
                yield completion
            finally:
                if interrupted == "stream close":
                    closing.set()
                    await asyncio.Future()

    async def hold_observer(message, _error):
        if interrupted == "EOF observer" and message is None:
            closing.set()
            await asyncio.Future()

    async def observe(message, error):
        observed.append((message, error))

    operation = HeldCleanup(client, "op-1", shutdown_timeout=0)
    operation.add_observer(hold_observer)
    operation.add_observer(observe)
    async with operation:
        await asyncio.wait_for(closing.wait(), HANG_GUARD)

    assert [message async for message in operation.events(timeout=HANG_GUARD)] == [output, completion]
    assert observed == [(output, None), (completion, None), (None, None)]
    assert not client.calls_for("operation_subprocess_kill")
    assert not client.calls_for("cancel_operation")


async def test_async_kill_waits_for_admitted_observer_before_eof():
    client = ContreeAsyncClient()
    completion_admitted = asyncio.Event()
    finish_callback = asyncio.Event()
    eof = asyncio.Event()
    observed = []
    completion = event("completion")

    class CompletionStream(AsyncOperation):
        async def open_event_stream(self):
            yield completion

    async def hold(message, _error):
        if message == completion:
            completion_admitted.set()
            await finish_callback.wait()

    async def observe(message, error):
        observed.append((message, error))
        if message is None:
            eof.set()

    operation = CompletionStream(client, "op-1")
    operation.add_observer(hold)
    operation.add_observer(observe)
    async with operation:
        await asyncio.wait_for(completion_admitted.wait(), HANG_GUARD)
        try:
            await asyncio.wait_for(operation.kill(), HANG_GUARD)
            assert not eof.is_set()
            with pytest.raises(RuntimeError, match=CLOSED):
                await operation.wait()
        finally:
            finish_callback.set()
    await asyncio.wait_for(eof.wait(), HANG_GUARD)

    assert len(observed) == 1
    assert observed[0][0] is None
    assert str(observed[0][1]) == CLOSED
    assert not client.calls_for("cancel_operation")


async def test_async_kill_joins_delete_published_before_terminal_status(monkeypatch):
    client = ContreeAsyncClient()
    client.mock("get_operation_status", operation_response())
    first = event("spawn", 1)
    client.mock("follow_operation_events", [first])
    started = asyncio.Event()
    release = asyncio.Event()
    requests = []

    async def cancel(uuid):
        requests.append(uuid)
        started.set()
        await release.wait()

    monkeypatch.setattr(client, "cancel_operation", cancel)
    operation = AsyncOperation(client, "op-1")
    kill = asyncio.create_task(operation.kill())
    ordinary_cancel = asyncio.create_task(operation.cancel())
    status = asyncio.create_task(operation.status())
    subscriber = operation.events()
    try:
        await asyncio.wait_for(started.wait(), HANG_GUARD)
        assert (await status).status is OperationStatus.SUCCESS
        assert await asyncio.wait_for(anext(subscriber), HANG_GUARD) == first
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(kill, ordinary_cancel, status), HANG_GUARD)

    assert requests == ["op-1"]
    with pytest.raises(RuntimeError, match=CLOSED):
        await anext(subscriber)
    with pytest.raises(RuntimeError, match=CLOSED):
        await operation.wait()


async def test_async_kill_closes_when_cancelled_during_admission(monkeypatch):
    client = ContreeAsyncClient()
    client.mock("cancel_operation", None)
    operation = AsyncOperation(client, "op-1")

    async def held_stream(*_args, **_kwargs):
        await asyncio.Future()
        yield event("completion")

    monkeypatch.setattr(client, "follow_operation_events", held_stream)
    # On Python 3.10 the timed subscriber still holds the condition when kill starts.
    observer = asyncio.ensure_future(anext(operation.events(timeout=HANG_GUARD)))
    killer = asyncio.create_task(operation.kill())
    asyncio.get_running_loop().call_soon(killer.cancel)
    try:
        with pytest.raises(asyncio.CancelledError):
            await killer
        assert len(client.calls_for("cancel_operation")) == 1
        with pytest.raises(RuntimeError, match=CLOSED):
            await asyncio.wait_for(observer, HANG_GUARD)
    finally:
        observer.cancel()
        await asyncio.gather(observer, return_exceptions=True)
        await operation.kill()


@pytest.mark.parametrize("signal_fails", [False, True], ids=["normal-context-exit", "failed-signal"])
async def test_async_context_exit_finishes_delete_after_owner_cancellation(monkeypatch, signal_fails):
    client = ContreeAsyncClient()
    client.mock("cancel_operation", None)
    owner_waiting = asyncio.Event()
    release_owner = asyncio.Event()
    stream_started = asyncio.Event()
    release_stream = asyncio.Event()
    signals = []

    async def stream(*_args, **_kwargs):
        stream_started.set()
        await release_stream.wait()
        yield event("completion")

    async def signal(uuid, spid, *, signal):
        signals.append((uuid, spid, signal))
        if signal_fails:
            owner_waiting.set()
            await release_owner.wait()
            raise APIConnectionError("signal failed")

    monkeypatch.setattr(client, "follow_operation_events", stream)
    monkeypatch.setattr(client, "operation_subprocess_kill", signal)
    operation = AsyncOperation(client, "op-1", shutdown_timeout=0)

    async def use_operation():
        async with operation:
            if not signal_fails:
                owner_waiting.set()
                await release_owner.wait()

    owner = asyncio.create_task(use_operation())
    await asyncio.wait_for(owner_waiting.wait(), HANG_GUARD)
    await asyncio.wait_for(stream_started.wait(), HANG_GUARD)
    # Older asyncio.wait_for implementations briefly hold the reader condition.
    subscriber = asyncio.ensure_future(anext(operation.events(timeout=HANG_GUARD)))
    release_owner.set()
    asyncio.get_running_loop().call_soon(owner.cancel, "stop owner")
    try:
        done, _ = await asyncio.wait([owner], timeout=HANG_GUARD)
        assert owner in done
        with pytest.raises(asyncio.CancelledError):
            await owner
        assert [call.args for call in client.calls_for("cancel_operation")] == [("op-1",)]
        assert signals == [("op-1", 1, "SIGTERM")]
        await asyncio.wait_for(operation.shutdown(), HANG_GUARD)
        assert len(client.calls_for("cancel_operation")) == 1
    finally:
        release_stream.set()
        await asyncio.gather(subscriber, return_exceptions=True)
        if not owner.done():
            owner.cancel()
            await asyncio.gather(owner, return_exceptions=True)


async def test_async_graceful_shutdown_preserves_signal_error_after_reader_failure(monkeypatch):
    client = ContreeAsyncClient()
    client.mock("cancel_operation", None)
    fail_read = asyncio.Event()
    observer_eof = asyncio.Event()
    observed = []
    spawn = event("spawn", 1)
    signal_error = OSError("SIGTERM transport failed")
    stream_error = OSError("SSE transport failed")

    async def stream(*_args, **_kwargs):
        yield spawn
        await fail_read.wait()
        raise stream_error

    async def signal(*_args, **_kwargs):
        fail_read.set()
        await asyncio.wait_for(observer_eof.wait(), HANG_GUARD)
        raise signal_error

    async def observe(item, error):
        if item is None:
            observed.append(error)
            observer_eof.set()

    monkeypatch.setattr(client, "operation_subprocess_kill", signal)
    monkeypatch.setattr(client, "follow_operation_events", stream)
    operation = AsyncOperation(client, "op-1")
    operation.add_observer(observe)

    with pytest.raises(OSError) as failure:
        async with operation:
            assert await asyncio.wait_for(anext(operation.events()), HANG_GUARD) == spawn
    assert failure.value is signal_error
    assert observed == [stream_error]
    assert [call.args for call in client.calls_for("cancel_operation")] == [("op-1",)]


async def test_async_context_exit_propagates_cancellation_concurrent_with_completion(monkeypatch):
    client = ContreeAsyncClient()
    signaled = asyncio.Event()
    completion = event("completion")

    async def signal(*_args, **_kwargs):
        signaled.set()

    async def stream(*_args, **_kwargs):
        await signaled.wait()
        asyncio.get_running_loop().call_soon(owner.cancel)
        yield completion

    monkeypatch.setattr(client, "operation_subprocess_kill", signal)
    monkeypatch.setattr(client, "follow_operation_events", stream)
    operation = AsyncOperation(client, "op-1")

    async def use_operation():
        async with operation:
            pass

    owner = asyncio.create_task(use_operation())
    done, _ = await asyncio.wait([owner], timeout=HANG_GUARD)
    assert owner in done
    with pytest.raises(asyncio.CancelledError):
        await owner
    assert [item async for item in operation.events(timeout=HANG_GUARD)] == [completion]
    assert not client.calls_for("cancel_operation")


@pytest.mark.parametrize("method", ["kill", "shutdown"])
@pytest.mark.parametrize("cancel_joiner", [False, True], ids=["request-failure", "caller-cancellation"])
async def test_async_cleanup_joins_pending_standalone_cancel_failure(monkeypatch, method, cancel_joiner):
    client = ContreeAsyncClient()
    started = asyncio.Event()
    release = asyncio.Event()
    joining = asyncio.Event()
    requests = []
    cancellation_messages = []
    failure = ServerError(503, "unavailable")

    async def cancel(uuid):
        requests.append(uuid)
        started.set()
        await release.wait()
        raise failure

    monkeypatch.setattr(client, "cancel_operation", cancel)
    operation = AsyncOperation(client, "op-1")

    async def join():
        joining.set()
        try:
            await getattr(operation, method)()
        except asyncio.CancelledError as error:
            cancellation_messages.append(error.args)
            raise

    direct = asyncio.create_task(operation.cancel())
    await asyncio.wait_for(started.wait(), HANG_GUARD)
    joiner = asyncio.create_task(join())
    try:
        await asyncio.wait_for(joining.wait(), HANG_GUARD)
        if cancel_joiner:
            joiner.cancel("stop joiner")
            tick = asyncio.Event()
            asyncio.get_running_loop().call_soon(tick.set)
            await tick.wait()
        assert not joiner.done()
        release.set()
        _, pending = await asyncio.wait([direct, joiner], timeout=HANG_GUARD)
        assert not pending
        assert direct.exception() is failure
        if cancel_joiner:
            with pytest.raises(asyncio.CancelledError):
                await joiner
            assert cancellation_messages == [("stop joiner",)]
        else:
            assert joiner.exception() is failure
        if method == "kill":
            with pytest.raises(RuntimeError, match=CLOSED):
                await operation.wait()
        assert requests == ["op-1"]
    finally:
        release.set()
        await asyncio.gather(direct, joiner, return_exceptions=True)


def test_kill_prevents_lazy_child_failure_from_signaling(monkeypatch):
    waiting = threading.Event()

    class WaitingSubprocess(SubprocessHandle):
        def wait(self, *, timeout=None):
            waiting.set()
            return super().wait(timeout=timeout)

    class RetainingSession(ContreeSession):
        def create_operation(self, response, context):
            operation = super().create_operation(response, context)
            assert isinstance(operation, Operation)

            def create_subprocess(spid, events_queue):
                return WaitingSubprocess(operation, spid, events_queue)

            monkeypatch.setattr(operation, "create_subprocess", create_subprocess)
            self.operation = operation
            return operation

    client = LiveClient()
    client.auto_exit = False

    def acknowledge_cancel(uuid):
        client.record_call("cancel_operation", (uuid,), {})

    monkeypatch.setattr(client, "cancel_operation", acknowledge_cancel)
    base = RetainingSession(client, image="base")
    lazy = LazySession(base)
    with ThreadPoolExecutor(max_workers=1) as pool:
        caller = pool.submit(lazy.run, "sleep")
        try:
            assert waiting.wait(HANG_GUARD)
            base.operation.kill()
            with pytest.raises(RuntimeError, match=CLOSED):
                caller.result(timeout=HANG_GUARD)
        finally:
            lazy.abort()
            client.streams[base.operation.uuid].put(None)

    assert len(client.calls_for("cancel_operation")) == 1
    assert not client.calls_for("operation_subprocess_kill")


async def test_async_kill_prevents_lazy_child_failure_from_signaling(monkeypatch):
    waiting = asyncio.Event()

    class WaitingSubprocess(AsyncSubprocessHandle):
        async def wait(self, *, timeout=None):
            waiting.set()
            return await super().wait(timeout=timeout)

    class RetainingSession(ContreeAsyncSession):
        def create_operation(self, response, context):
            operation = super().create_operation(response, context)
            assert isinstance(operation, AsyncOperation)

            def create_subprocess(spid, events_queue):
                return WaitingSubprocess(operation, spid, events_queue)

            monkeypatch.setattr(operation, "create_subprocess", create_subprocess)
            self.operation = operation
            return operation

    client = LiveAsyncClient()
    client.auto_exit = False

    async def acknowledge_cancel(uuid):
        client.record_call("cancel_operation", (uuid,), {})

    monkeypatch.setattr(client, "cancel_operation", acknowledge_cancel)
    base = RetainingSession(client, image="base")
    lazy = AsyncLazySession(base)
    caller = asyncio.create_task(lazy.run("sleep"))
    try:
        await asyncio.wait_for(waiting.wait(), HANG_GUARD)
        await base.operation.kill()
        with pytest.raises(RuntimeError, match=CLOSED):
            await asyncio.wait_for(caller, HANG_GUARD)
    finally:
        await lazy.abort()
        await asyncio.gather(caller, return_exceptions=True)

    assert len(client.calls_for("cancel_operation")) == 1
    assert not client.calls_for("operation_subprocess_kill")
