import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import replace

import pytest
from contree_client.exceptions import ConflictError, ServerError
from contree_client.models import OperationStatus
from contree_client.testing import ContreeAsyncClient, ContreeClient

from contree_sdk.session import AsyncOperation, ContreeSession, Operation
from tests.unit.session.factories import mock_completion, operation_response, spawn_response
from tests.unit.session.lazy_clients import event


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
        next(operation.events())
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
        await operation.wait()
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


def test_kill_respects_terminal_response_from_status_override():
    class CustomOperation(Operation):
        def status(self, *, inflight=False):
            self.response = operation_response()
            return self.response

    client = ContreeClient()
    client.mock("cancel_operation", None)
    operation = CustomOperation(client, "op-1")

    assert operation.status().status is OperationStatus.SUCCESS
    operation.kill()

    assert not client.calls_for("cancel_operation")


async def test_async_kill_respects_terminal_response_from_status_override():
    class CustomOperation(AsyncOperation):
        async def status(self, *, inflight=False):
            self.response = operation_response()
            return self.response

    client = ContreeAsyncClient()
    client.mock("cancel_operation", None)
    operation = CustomOperation(client, "op-1")

    assert (await operation.status()).status is OperationStatus.SUCCESS
    await operation.kill()

    assert not client.calls_for("cancel_operation")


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


@pytest.mark.parametrize("terminal_before_shutdown", [False, True])
def test_sync_shutdown_skips_cancel_when_vm_completion_is_known(monkeypatch, terminal_before_shutdown):
    client = ContreeClient()
    client.mock("cancel_operation", None)
    reader_released = threading.Event()
    requests = []
    output = event("stdout", 1)
    completion = replace(event("completion"), id=2, spid=...)

    def stream(*_args, **_kwargs):
        yield output
        assert reader_released.wait(HANG_GUARD)
        yield completion

    def signal(*_args, **_kwargs):
        requests.append("signal")
        reader_released.set()

    monkeypatch.setattr(client, "follow_operation_events", stream)
    monkeypatch.setattr(client, "operation_subprocess_kill", signal)
    operation = Operation(client, "op-1", shutdown_timeout=0 if terminal_before_shutdown else HANG_GUARD)
    if terminal_before_shutdown:
        client.mock("get_operation_status", operation_response())
        assert operation.status().status is OperationStatus.SUCCESS
        operation.shutdown()
    try:
        with operation:
            assert next(operation.events()) == output
    finally:
        reader_released.set()
    assert list(operation.events(timeout=HANG_GUARD)) == [output, completion]
    assert not client.calls_for("cancel_operation")
    assert requests == ([] if terminal_before_shutdown else ["signal"])


@pytest.mark.parametrize("terminal_before_shutdown", [False, True])
async def test_async_shutdown_skips_cancel_when_vm_completion_is_known(monkeypatch, terminal_before_shutdown):
    client = ContreeAsyncClient()
    client.mock("cancel_operation", None)
    reader_released = asyncio.Event()
    requests = []
    output = event("stdout", 1)
    completion = replace(event("completion"), id=2, spid=...)

    async def stream(*_args, **_kwargs):
        yield output
        await asyncio.wait_for(reader_released.wait(), HANG_GUARD)
        yield completion

    async def signal(*_args, **_kwargs):
        requests.append("signal")
        reader_released.set()

    monkeypatch.setattr(client, "follow_operation_events", stream)
    monkeypatch.setattr(client, "operation_subprocess_kill", signal)
    operation = AsyncOperation(client, "op-1", shutdown_timeout=0 if terminal_before_shutdown else HANG_GUARD)
    if terminal_before_shutdown:
        client.mock("get_operation_status", operation_response())
        assert (await operation.status()).status is OperationStatus.SUCCESS
        await operation.shutdown()
    async with operation:
        assert await anext(operation.events(timeout=HANG_GUARD)) == output
    expected = [output] if terminal_before_shutdown else [output, completion]
    assert [item async for item in operation.events(timeout=HANG_GUARD)] == expected
    assert not client.calls_for("cancel_operation")
    assert requests == ([] if terminal_before_shutdown else ["signal"])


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


@pytest.mark.parametrize("finalizer", ["kill", "shutdown"])
@pytest.mark.parametrize("status_code", [202, 409, 503])
async def test_async_lifecycle_cancel_preserves_concurrent_terminal_status(monkeypatch, finalizer, status_code):
    client = ContreeAsyncClient()
    terminal = operation_response()
    client.mock("get_operation_status", terminal)
    first_started = asyncio.Event()
    lifecycle_started = asyncio.Event()
    release = asyncio.Event()
    calls = []
    failure = {409: ConflictError(409, "already settled"), 503: ServerError(503, "unavailable")}.get(status_code)
    conflict = ConflictError(409, "already settled")

    async def cancel(uuid):
        calls.append(uuid)
        if len(calls) > 1:
            raise conflict
        first_started.set()
        await release.wait()
        if failure is not None:
            raise failure

    class OverriddenCancel(AsyncOperation):
        async def cancel(self):
            if first_started.is_set():
                lifecycle_started.set()
            await asyncio.shield(super().cancel())

    monkeypatch.setattr(client, "cancel_operation", cancel)
    operation = OverriddenCancel(client, "op-1")
    ordinary = asyncio.create_task(operation.cancel())
    await asyncio.wait_for(first_started.wait(), HANG_GUARD)
    finalizing = asyncio.create_task(getattr(operation, finalizer)())
    try:
        await asyncio.wait_for(lifecycle_started.wait(), HANG_GUARD)
        assert (await operation.status()).status is OperationStatus.SUCCESS
    finally:
        release.set()
        completed = await asyncio.wait_for(asyncio.gather(ordinary, finalizing, return_exceptions=True), HANG_GUARD)

    assert completed == [failure, None]
    assert operation.response is terminal
    assert calls == ["op-1"]
    assert operation.cancel_requested is (status_code != 503)
    if finalizer == "shutdown":
        if status_code == 503:
            with pytest.raises(ConflictError) as caught:
                await operation.cancel()
            assert caught.value is conflict
            assert operation.cancel_requested
            assert calls == ["op-1", "op-1"]
        else:
            await operation.cancel()
            assert calls == ["op-1"]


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


def test_sync_kill_reuses_successful_graceful_cancel_override():
    class OverriddenCancel(Operation):
        def cancel(self):
            self.client.cancel_operation(self.uuid)

    client = ContreeClient()
    client.mock("cancel_operation", None)
    operation = OverriddenCancel(client, "op-1")

    operation.shutdown()
    assert operation.cancel_requested
    operation.kill()

    assert len(client.calls_for("cancel_operation")) == 1


async def test_async_kill_reuses_successful_graceful_cancel_override():
    class OverriddenCancel(AsyncOperation):
        async def cancel(self):
            await self.client.cancel_operation(self.uuid)

    client = ContreeAsyncClient()
    client.mock("cancel_operation", None)
    operation = OverriddenCancel(client, "op-1")

    await operation.shutdown()
    assert operation.cancel_requested
    await operation.kill()

    assert len(client.calls_for("cancel_operation")) == 1


async def test_async_shutdown_cancels_without_signaling_after_read_failure():
    client = ContreeAsyncClient()
    client.mock("cancel_operation", None)
    closing = asyncio.Event()
    failure = OSError("source read failed")

    class BrokenSource:
        def __aiter__(self):
            return self

        async def __anext__(self):
            raise failure

        async def aclose(self):
            closing.set()
            await asyncio.Future()

    class BrokenStream(AsyncOperation):
        def open_event_stream(self):
            return BrokenSource()

    operation = BrokenStream(client, "op-1", shutdown_timeout=0)
    with pytest.raises(OSError) as caught:
        async with operation:
            await asyncio.wait_for(closing.wait(), HANG_GUARD)
    assert caught.value is failure
    assert not client.calls_for("operation_subprocess_kill")
    assert len(client.calls_for("cancel_operation")) == 1


@pytest.mark.parametrize("finalizer", ["kill", "shutdown"])
@pytest.mark.parametrize("status_code", [202, 409, 503])
def test_sync_lifecycle_cancel_preserves_concurrent_terminal_status(monkeypatch, finalizer, status_code):
    client = ContreeClient()
    terminal = operation_response()
    client.mock("get_operation_status", terminal)
    first_started = threading.Event()
    delegated = threading.Event()
    release = threading.Event()
    requests = []
    failure = {409: ConflictError(409, "already settled"), 503: ServerError(503, "unavailable")}.get(status_code)
    conflict = ConflictError(409, "already settled")

    def cancel(uuid):
        requests.append(uuid)
        if len(requests) > 1:
            raise conflict
        first_started.set()
        assert release.wait(HANG_GUARD)
        if failure is not None:
            raise failure

    monkeypatch.setattr(client, "cancel_operation", cancel)
    with ThreadPoolExecutor(max_workers=1) as transport, ThreadPoolExecutor(max_workers=2) as callers:

        class DelegatedCancel(Operation):
            def cancel(self):
                lifecycle = first_started.is_set()
                result = transport.submit(super().cancel)
                if lifecycle:
                    delegated.set()
                result.result(timeout=HANG_GUARD)

        operation = DelegatedCancel(client, "op-1")
        ordinary = callers.submit(operation.cancel)
        assert first_started.wait(HANG_GUARD)
        finalizing = callers.submit(getattr(operation, finalizer))
        try:
            assert delegated.wait(HANG_GUARD)
            assert operation.status().status is OperationStatus.SUCCESS
        finally:
            release.set()
        assert ordinary.exception(timeout=HANG_GUARD) is failure
        finalizing.result(timeout=HANG_GUARD)

        assert operation.response is terminal
        assert requests == ["op-1"]
        assert operation.cancel_requested is (status_code != 503)
        if finalizer == "shutdown":
            if status_code == 503:
                with pytest.raises(ConflictError) as caught:
                    operation.cancel()
                assert caught.value is conflict
                assert operation.cancel_requested
                assert requests == ["op-1", "op-1"]
            else:
                operation.cancel()
                assert requests == ["op-1"]


def test_sync_standalone_shutdown_reports_409_and_settles_cancellation():
    client = ContreeClient()
    conflict = ConflictError(409, "already settled")
    client.mock("cancel_operation", error=conflict)
    operation = Operation(client, "op-1")

    with pytest.raises(ConflictError) as caught:
        operation.shutdown()
    assert caught.value is conflict
    operation.shutdown()
    operation.kill()
    assert len(client.calls_for("cancel_operation")) == 1


async def test_async_standalone_shutdown_reports_409_and_settles_cancellation():
    client = ContreeAsyncClient()
    conflict = ConflictError(409, "already settled")
    client.mock("cancel_operation", error=conflict)
    operation = AsyncOperation(client, "op-1")

    with pytest.raises(ConflictError) as caught:
        await operation.shutdown()
    assert caught.value is conflict
    await operation.shutdown()
    await operation.kill()
    assert len(client.calls_for("cancel_operation")) == 1
