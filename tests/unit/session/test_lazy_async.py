import asyncio
from dataclasses import replace

import pytest
from contree_client import RetryPolicy
from contree_client.base import ContreeAsyncClient
from contree_client.exceptions import APIConnectionError, ConflictError, TooEarlyError, UnprocessableEntityError
from contree_client.models import (
    FileResponse,
    InstanceResourcesLimits,
    InstanceResultState,
    OperationStatus,
    ProcessResourcesLimits,
    StreamRepr,
)

from contree_sdk import AsyncLazySession, ContreeAsyncSession, RunRequest
from contree_sdk.files import UploadedFile, UploadFileSpec
from contree_sdk.session import AbstractSnapshotPolicy, CommandCountSnapshotPolicy, IdleSnapshotPolicy
from contree_sdk.session.base import exit_code_of
from contree_sdk.session.snapshot_policy import DurationSnapshotPolicy
from tests.unit.session.factories import operation_response
from tests.unit.session.lazy_clients import LiveAsyncClient, event
from tests.unit.session.timers import ManualTimers


async def wait_state(lazy, predicate):
    async with lazy.condition:
        await asyncio.wait_for(lazy.condition.wait_for(predicate), 2)


async def test_shared_vm_snapshot_and_next_image():
    resources = InstanceResourcesLimits(cpu=2, memory_mib=2048)
    client = LiveAsyncClient()
    base = ContreeAsyncSession(client, image="base", resources_limits=resources, swap=True, swap_ratio=0.5)
    async with AsyncLazySession(base) as lazy:
        assert not client.calls_for("spawn_instance")
        assert (await lazy.prepare_request(RunRequest(command="first"))).resources_limits == resources
        assert (await lazy.run("first")).stdout == StreamRepr(value="first", encoding="ascii", truncated=False)
        assert (await lazy.run("second")).stdout == StreamRepr(value="second", encoding="ascii", truncated=False)
        assert len(client.calls_for("spawn_instance")) == 1
        assert client.calls_for("spawn_instance")[0].kwargs["timeout"] == 3600
        assert client.calls_for("spawn_instance")[0].kwargs["command"] == ""
        assert client.calls_for("spawn_instance")[0].kwargs["args"] == []
        assert len(client.calls_for("follow_operation_events")) == 1
        assert len((await base.history())[0]) == 1
        entry = await lazy.snapshot(timeout=2)
        assert entry is not None
        assert entry.image_uuid == "image-op-1"
        await lazy.run(
            "third", env={"REMOVE": None, "EMPTY": ""}, process_resources_limits=ProcessResourcesLimits(swap=False)
        )
        assert client.calls_for("spawn_instance")[1].kwargs["image"] == "image-op-1"
        assert all(call.kwargs["resources_limits"] == resources for call in client.calls_for("spawn_instance"))
        assert all(
            call.kwargs["swap"] is True and call.kwargs["swap_ratio"] == pytest.approx(0.5)
            for call in client.calls_for("spawn_instance")
        )
        first, second, third = client.calls_for("operation_subprocess_create")
        assert first.kwargs.get("resources_limits", ...) is ...
        assert second.kwargs.get("resources_limits", ...) is ...
        assert third.kwargs["resources_limits"] == ProcessResourcesLimits(swap=False)
        assert third.kwargs["env"] == {"REMOVE": None, "EMPTY": ""}
    assert lazy.phase == "closed"
    assert lazy.worker is not None
    assert lazy.worker.done()
    assert len((await base.history())[0]) == 3


@pytest.mark.parametrize("warm", [False, True])
@pytest.mark.parametrize("resources", [InstanceResourcesLimits(), InstanceResourcesLimits(cpu=1)])
async def test_explicit_resource_limits_are_rejected_before_submission(warm, resources):
    client = LiveAsyncClient()
    base = ContreeAsyncSession(client, image="base", resources_limits=InstanceResourcesLimits(cpu=2))
    async with AsyncLazySession(base) as session:
        if warm:
            await session.run("first")
        with pytest.raises(ValueError, match="resources_limits"):
            await session.execute(RunRequest(command="echo", resources_limits=resources))
        assert len(client.calls_for("spawn_instance")) == int(warm)
        assert len(client.calls_for("operation_subprocess_create")) == int(warm)
        assert exit_code_of(await session.run("next")) == 0
        assert len(client.calls_for("spawn_instance")) == 1


async def test_run_files_are_applied_before_subprocess_on_cold_and_running_vm(tmp_path):
    client = LiveAsyncClient()
    client.mock("apply_instance_file", None)
    client.mock("ensure_file", FileResponse(uuid="directory-file", sha256="a" * 64, size=4))
    source = tmp_path / "project"
    source.mkdir()
    (source / "script").write_bytes(b"data")
    (source / "script").chmod(0o755)
    base = ContreeAsyncSession(client, image="base")

    async with AsyncLazySession(base) as lazy:
        await lazy.run("first", files={"/first": UploadFileSpec(source=UploadedFile("first-file", "a" * 64))})
        await lazy.run("second", files={"/app": source})
        assert len(client.calls_for("spawn_instance")) == 1
        assert client.calls_for("spawn_instance")[0].kwargs["files"] is Ellipsis
        calls = [call.operation for call in client.calls]
        applies = [index for index, name in enumerate(calls) if name == "apply_instance_file"]
        subprocesses = [index for index, name in enumerate(calls) if name == "operation_subprocess_create"]
        assert applies[0] < subprocesses[0]
        assert applies[1] < subprocesses[1]
        assert [call.args[2] for call in client.calls_for("apply_instance_file")] == ["/first", "/app/script"]
        await lazy.snapshot(timeout=2)


async def test_run_files_rejects_unsupported_live_metadata_before_start():
    client = LiveAsyncClient()
    lazy = AsyncLazySession(ContreeAsyncSession(client, image="base"))

    with pytest.raises(ValueError, match="cannot set uid, gid, or mode"):
        await lazy.run("first", files={"/script": UploadFileSpec(source=b"data", mode=0o755)})

    assert not client.calls_for("spawn_instance")


async def test_vm_deadline_drains_and_resumes_from_snapshot(monkeypatch):
    timers = ManualTimers()
    monkeypatch.setattr(
        "contree_sdk.session.lazy_async.DurationSnapshotPolicy",
        lambda seconds: DurationSnapshotPolicy(seconds, timer_factory=timers.start),
    )
    client = LiveAsyncClient()
    async with AsyncLazySession(
        ContreeAsyncSession(client, image="base"),
        snapshot_policy=IdleSnapshotPolicy(1000),
        vm_timeout=60,
        snapshot_timeout=10,
    ) as lazy:
        await lazy.run("first")
        timers.advance(49)
        await lazy.run("second")
        assert len(client.calls_for("spawn_instance")) == 1
        client.auto_exit = False
        handle = await lazy.spawn("active")
        timers.advance(1)
        await wait_state(lazy, lambda: lazy.phase == "draining")
        assert not client.calls_for("operation_subprocess_kill")
        following = asyncio.create_task(lazy.run("next"))
        await asyncio.sleep(0)
        assert len(client.calls_for("operation_subprocess_create")) == 3
        client.auto_exit = True
        await client.streams["op-1"].put(event("exit", handle.spid))
        assert (await asyncio.wait_for(following, 2)).stdout == StreamRepr(
            value="next", encoding="ascii", truncated=False
        )
        assert client.calls_for("spawn_instance")[1].kwargs["image"] == "image-op-1"
        assert all(call.kwargs["timeout"] == 60 for call in client.calls_for("spawn_instance"))
    assert all(timer.cancelled for timer in timers.timers)


@pytest.mark.parametrize("timeout", [0, -1, 30, float("inf"), float("nan")])
async def test_invalid_vm_timeout(timeout):
    with pytest.raises(ValueError, match="vm_timeout"):
        AsyncLazySession(ContreeAsyncSession(LiveAsyncClient(), image="base"), vm_timeout=timeout)


async def test_snapshot_with_unchanged_image_stops_vm_and_records_checkpoint(monkeypatch):
    client = LiveAsyncClient()

    async def unchanged_image(operation_id, **kwargs):
        return operation_response(operation_uuid=operation_id, result_image_uuid="base")

    monkeypatch.setattr(client, "get_operation_status", unchanged_image)
    base = ContreeAsyncSession(client, image="base")
    async with AsyncLazySession(base) as lazy:
        await lazy.run("true")
        first = await lazy.snapshot(timeout=2)
        assert lazy.phase == "cold"

        await lazy.run("true")
        second = await lazy.snapshot(timeout=2)
        assert lazy.phase == "cold"

    assert first is not None
    assert second is not None
    assert first.image_uuid == second.image_uuid == "base"
    assert second.parent_id == first.id
    assert second.id != first.id
    assert len((await base.history())[0]) == 3
    assert [call.kwargs["image"] for call in client.calls_for("spawn_instance")] == ["base", "base"]
    assert len(client.calls_for("operation_subprocess_kill")) == 2


async def test_idle_timer_waits_for_exit_without_user_wait():
    client = LiveAsyncClient()
    client.auto_exit = False
    timers = ManualTimers()
    lazy = AsyncLazySession(
        ContreeAsyncSession(client, image="base"), snapshot_policy=IdleSnapshotPolicy(5, timer_factory=timers.start)
    )
    try:
        handle = await lazy.spawn("long")
        timers.advance(100)
        assert not client.calls_for("operation_subprocess_kill")
        await client.streams["op-1"].put(event("exit", handle.spid))
        await wait_state(lazy, lambda: not lazy.state.active)
        timers.advance(5)
        await wait_state(lazy, lambda: lazy.phase == "cold")
    finally:
        await lazy.abort()


async def test_real_idle_timer_saves_without_another_session_call_across_vm_cycles():
    client = LiveAsyncClient()
    policy = IdleSnapshotPolicy(0.02)
    base = ContreeAsyncSession(client, image="base")
    lazy = AsyncLazySession(base, snapshot_policy=policy)
    try:
        for cycle in (1, 2):
            client.saving.clear()
            await lazy.run(f"command-{cycle}")
            await asyncio.wait_for(client.saving.wait(), 1)
            await wait_state(lazy, lambda: lazy.state.phase == "cold")
            assert lazy.state.snapshots == cycle
            assert base.image_uuid == f"image-op-{cycle}"
            assert policy._timer is None
        assert [call.kwargs["image"] for call in client.calls_for("spawn_instance")] == ["base", "image-op-1"]
        assert len(client.calls_for("operation_subprocess_kill")) == 2
    finally:
        await lazy.abort()
    assert lazy.worker is not None
    assert lazy.worker.done()
    assert policy.should_snapshot().cancelled()
    assert policy._timer is None
    assert lazy.duration_policy.timer is None


async def test_parallel_commands_reserve_exact_count_and_wait_for_snapshot():
    client = LiveAsyncClient()
    client.wait_gate = asyncio.Event()
    lazy = AsyncLazySession(ContreeAsyncSession(client, image="base"), snapshot_policy=CommandCountSnapshotPolicy(2))
    try:
        await asyncio.wait_for(asyncio.gather(lazy.run("one"), lazy.run("two")), 2)
        await asyncio.wait_for(client.saving.wait(), 2)
        three = asyncio.create_task(lazy.run("three"))
        await asyncio.sleep(0)
        assert len(client.calls_for("operation_subprocess_create")) == 2
        client.wait_gate.set()
        await asyncio.wait_for(three, 2)
        assert [call.args[0] for call in client.calls_for("operation_subprocess_create")] == ["op-1", "op-1", "op-2"]
    finally:
        client.wait_gate.set()
        await lazy.close(timeout=2)


@pytest.mark.parametrize("failure", [OSError("stream broken"), None, event("exit", 1)])
async def test_unexpected_stream_end_does_not_claim_snapshot(failure):
    client = LiveAsyncClient()
    client.auto_exit = False
    base = ContreeAsyncSession(client, image="base")
    lazy = AsyncLazySession(base)
    await lazy.spawn("long")
    await client.streams["op-1"].put(failure)
    await wait_state(lazy, lambda: lazy.error is not None)
    with pytest.raises(RuntimeError):
        await lazy.snapshot(timeout=2)
    assert len((await base.history())[0]) == 1
    await lazy.abort()
    assert lazy.worker is not None
    assert lazy.worker.done()


@pytest.mark.parametrize("missing_image", [False, True])
async def test_snapshot_failure_preserves_history(missing_image):
    client = LiveAsyncClient()
    client.result_image = not missing_image
    if not missing_image:
        client.wait_error = OSError("wait failed")
    base = ContreeAsyncSession(client, image="base")
    lazy = AsyncLazySession(base)
    await lazy.run("one")
    with pytest.raises(RuntimeError):
        await lazy.snapshot(timeout=2)
    assert base.image_uuid == "base"
    assert len((await base.history())[0]) == 1
    await lazy.abort()


async def test_nonzero_result_creation_error_and_navigation():
    client = LiveAsyncClient()
    client.exit_code = 3
    base = ContreeAsyncSession(client, image="base")
    lazy = AsyncLazySession(base)
    state = (await lazy.run("false")).state
    assert isinstance(state, InstanceResultState)
    assert state.exit_code == 3
    with pytest.raises(RuntimeError, match="snapshot"):
        await lazy.rollback()
    with pytest.raises(ValueError, match="disposable"):
        await lazy.run("echo", disposable=True)
    await lazy.snapshot(timeout=2)
    await lazy.create_branch("experiment")
    await lazy.switch_branch("experiment")
    client.create_error = OSError("create failed")
    with pytest.raises(OSError):
        await lazy.spawn("broken")
    with pytest.raises(RuntimeError):
        await lazy.close(timeout=2)
    assert lazy.phase == "closed"


async def test_timeout_kills_only_the_subprocess():
    client = LiveAsyncClient()
    client.auto_exit = False
    lazy = AsyncLazySession(ContreeAsyncSession(client, image="base"))
    try:
        with pytest.raises(TimeoutError):
            await lazy.run("long", timeout=0.01)
        assert client.calls_for("operation_subprocess_kill")[0].args == ("op-1", 2)
    finally:
        await lazy.close(timeout=2)


@pytest.mark.parametrize("retry", [None, RetryPolicy(), RetryPolicy(retry_unsafe=True, max_attempts=1)])
async def test_definitive_create_rejection_preserves_vm_and_releases_idle_activity(retry):
    client = LiveAsyncClient()
    client.retry = retry
    timers = ManualTimers()
    policy = IdleSnapshotPolicy(1, timer_factory=timers.start)
    async with AsyncLazySession(ContreeAsyncSession(client, image="base"), snapshot_policy=policy) as lazy:
        await lazy.run("first")
        client.create_error = UnprocessableEntityError(422, "invalid working directory")
        with pytest.raises(UnprocessableEntityError, match="invalid working directory") as rejected:
            await lazy.run("bad", cwd="/missing")
        assert rejected.value.status == 422
        assert lazy.error is None
        assert lazy.state.creating == 0
        assert not client.calls_for("cancel_operation")
        assert not client.calls_for("operation_subprocess_kill")

        client.create_error = None
        assert exit_code_of(await lazy.run("next", cwd="/")) == 0
        assert [call.args[0] for call in client.calls_for("operation_subprocess_create")] == ["op-1"] * 3
        assert len(client.calls_for("spawn_instance")) == 1
        assert not client.calls_for("cancel_operation")

        timers.advance(1)
        await wait_state(lazy, lambda: lazy.phase == "cold")
        assert lazy.last_entry is not None
        assert lazy.last_entry.image_uuid == "image-op-1"


@pytest.mark.parametrize(
    ("error_type", "status", "message"),
    [
        (UnprocessableEntityError, 422, "invalid working directory"),
        (TooEarlyError, 425, "control channel not connected"),
        (ConflictError, 409, "PENDING"),
    ],
)
async def test_unsafe_retry_error_blocks_snapshot(monkeypatch, error_type, status, message):
    client = LiveAsyncClient()
    client.retry = RetryPolicy(retry_unsafe=True, max_attempts=2, delays=(0,))
    client.auto_exit = False
    create = client.operation_subprocess_create
    rejected = error_type(status, message)
    requests = []

    async def request(spec):
        requests.append(spec)
        if len(requests) == 1:
            await create("op-1", "ambiguous")
            raise APIConnectionError("response lost after spawn")
        raise rejected

    monkeypatch.setattr(client, "request", request)
    create_with_retry = ContreeAsyncClient.operation_subprocess_create.__get__(client)
    monkeypatch.setattr(client, "operation_subprocess_create", create_with_retry)
    lazy = AsyncLazySession(ContreeAsyncSession(client, image="base"))
    try:
        with pytest.raises(error_type) as raised:
            await lazy.spawn("ambiguous")
        assert [(spec.method, spec.path) for spec in requests] == [("POST", "/operations/op-1/subprocesses")] * 2
        assert client.processes == 2
        with pytest.raises(RuntimeError, match="LazySession failed"):
            await lazy.snapshot(timeout=2)
        assert raised.value is rejected
        assert lazy.error is rejected
        assert client.calls_for("cancel_operation")
        assert not client.calls_for("operation_subprocess_kill")
    finally:
        await lazy.abort()


@pytest.mark.parametrize(
    ("timer_error_type", "expected_error_type"),
    [(OSError, UnprocessableEntityError), (asyncio.CancelledError, asyncio.CancelledError)],
)
async def test_spawn_error_when_idle_policy_fails(timer_error_type, expected_error_type):
    client = LiveAsyncClient()
    client.create_error = UnprocessableEntityError(422, "invalid working directory")
    timer_error = timer_error_type("cannot schedule idle snapshot")

    def failing_timer_factory(seconds, callback):
        raise timer_error

    policy = IdleSnapshotPolicy(1, timer_factory=failing_timer_factory)
    lazy = AsyncLazySession(ContreeAsyncSession(client, image="base"), snapshot_policy=policy)
    try:
        with pytest.raises(expected_error_type) as rejected:
            await lazy.spawn("bad", cwd="/missing")
        if isinstance(rejected.value, UnprocessableEntityError):
            assert rejected.value.status == 422
            assert rejected.value.__cause__ is client.create_error
        else:
            assert rejected.value is timer_error
        assert lazy.error is timer_error
        assert lazy.phase == "failed"
        assert lazy.state.creating == 0
        assert client.calls_for("cancel_operation")
    finally:
        await lazy.abort()


async def test_lost_create_response_after_guest_start_fails_without_retry(monkeypatch):
    client = LiveAsyncClient()
    create = client.operation_subprocess_create

    async def create_then_lose_response(operation_id, command, **kwargs):
        await create(operation_id, command, **kwargs)
        raise APIConnectionError("response lost after spawn")

    monkeypatch.setattr(client, "operation_subprocess_create", create_then_lose_response)
    lazy = AsyncLazySession(ContreeAsyncSession(client, image="base"))
    try:
        with pytest.raises(APIConnectionError, match="response lost after spawn"):
            await lazy.spawn("ambiguous")
        assert client.processes == 2
        assert lazy.phase == "failed"
        assert client.calls_for("cancel_operation")
        with pytest.raises(RuntimeError, match="LazySession failed"):
            await lazy.spawn("next")
        assert len(client.calls_for("operation_subprocess_create")) == 1
    finally:
        await lazy.abort()


async def test_cancelled_create_fails_epoch_without_claiming_no_active_processes():
    client = LiveAsyncClient()
    client.create_gate = asyncio.Event()
    lazy = AsyncLazySession(ContreeAsyncSession(client, image="base"))
    task = asyncio.create_task(lazy.spawn("ambiguous"))
    await asyncio.wait_for(client.created.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert lazy.phase == "failed"
    with pytest.raises(RuntimeError):
        await lazy.spawn("next")
    await lazy.abort()
    assert len(client.calls_for("cancel_operation")) >= 1


async def test_snapshot_preserves_another_actors_continuation():
    from contree_sdk.store import Node

    client = LiveAsyncClient()
    base = ContreeAsyncSession(client, image="base")
    lazy = AsyncLazySession(base)
    await lazy.run("one")
    root = base.tip_id
    sibling = Node(parent_id=root, kind="run", data={"image_uuid": "external"})
    await base.store.append(base.session_id, sibling)
    entry = await lazy.snapshot(timeout=2)
    assert entry is not None
    assert entry.parent_id == root
    assert base.image_uuid == "image-op-1"
    assert (await base.store.get_node(base.session_id, sibling.id)) == sibling
    assert len((await base.store.list_children(base.session_id, root)).items) == 2
    await lazy.close(timeout=2)


async def test_pending_create_excludes_timer_and_close_until_admission_finishes():
    client = LiveAsyncClient()
    client.create_gate = asyncio.Event()
    lazy = AsyncLazySession(ContreeAsyncSession(client, image="base"), snapshot_policy=CommandCountSnapshotPolicy(1))
    command = asyncio.create_task(lazy.run("one"))
    await asyncio.wait_for(client.created.wait(), 2)
    closing = asyncio.create_task(lazy.close(timeout=2))
    await asyncio.sleep(0)
    assert not client.calls_for("operation_subprocess_kill")
    client.create_gate.set()
    await asyncio.wait_for(asyncio.gather(command, closing), 2)
    assert len(client.calls_for("follow_operation_events")) == 1
    assert not client.calls_for("wait_operation")


async def test_eof_reaches_handle_wait_instead_of_returning_a_synthetic_result():
    client = LiveAsyncClient()
    client.auto_exit = False
    lazy = AsyncLazySession(ContreeAsyncSession(client, image="base"))
    handle = await lazy.spawn("long")
    await client.streams["op-1"].put(None)
    with pytest.raises(RuntimeError, match="completion"):
        await handle.wait(timeout=2)
    await lazy.abort()


@pytest.mark.parametrize(
    ("method", "args"), [("snapshot", ()), ("change_resources_limits", (InstanceResourcesLimits(cpu=1),))]
)
async def test_cancelled_snapshot_wait_keeps_worker_and_active_command_alive(method, args):
    client = LiveAsyncClient()
    client.auto_exit = False
    lazy = AsyncLazySession(ContreeAsyncSession(client, image="base"))
    handle = await lazy.spawn("long")
    waiting = asyncio.create_task(getattr(lazy, method)(*args))
    await wait_state(lazy, lambda: lazy.phase == "draining")
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    assert not client.calls_for("operation_subprocess_kill")
    await client.streams["op-1"].put(event("exit", handle.spid))
    client.auto_exit = True
    await asyncio.wait_for(lazy.run("next"), 2)
    assert lazy.resources_limits is None
    await lazy.close(timeout=2)
    assert lazy.worker is not None
    assert lazy.worker.done()


async def test_resource_and_network_changes_drain_work_before_admitting_commands():
    client = LiveAsyncClient()
    client.auto_exit = False
    limits = InstanceResourcesLimits(cpu=1)
    async with AsyncLazySession(ContreeAsyncSession(client, image="base")) as lazy:
        handle = await lazy.spawn("long")
        changing = asyncio.create_task(lazy.change_resources_limits(limits))
        await wait_state(lazy, lambda: lazy.phase == "draining")
        network = asyncio.create_task(lazy.change_network_enabled(False))
        command = asyncio.create_task(lazy.run("later"))
        try:
            await asyncio.sleep(0)
            assert not any(task.done() for task in (changing, network, command))
            assert len(client.calls_for("operation_subprocess_create")) == 1
            assert not client.calls_for("operation_subprocess_kill")
        finally:
            client.auto_exit = True
            await client.streams["op-1"].put(event("exit", handle.spid))
            await asyncio.wait_for(asyncio.gather(changing, network, command), 2)
        await lazy.run("last")
        assert lazy.resources_limits == limits
        assert client.calls_for("spawn_instance")[-1].kwargs["resources_limits"] == limits
        assert client.calls_for("spawn_instance")[-1].kwargs["networking"].enabled is False


async def test_cold_close_and_context_exception_release_resources():
    client = LiveAsyncClient()
    lazy = AsyncLazySession(ContreeAsyncSession(client, image="base"))
    async with lazy:
        assert await lazy.snapshot() is None
    await lazy.close()
    await lazy.close()
    assert not client.calls_for("spawn_instance")
    with pytest.raises(ValueError, match="application"):  # noqa: PT012 - exercise exceptional context exit
        async with AsyncLazySession(ContreeAsyncSession(client, image="base")) as lazy:
            await lazy.run("one")
            raise ValueError("application")
    assert client.calls_for("cancel_operation")
    assert not client.calls_for("get_operation_status")


async def test_idle_deadline_during_startup_still_admits_first_command():
    timers = ManualTimers()

    class SlowStartClient(LiveAsyncClient):
        async def spawn_instance(self, image, *, command=..., **kwargs):
            response = await super().spawn_instance(image, command=command, **kwargs)
            timers.advance(100)
            return response

    client = SlowStartClient()
    async with AsyncLazySession(
        ContreeAsyncSession(client, image="base"), snapshot_policy=IdleSnapshotPolicy(5, timer_factory=timers.start)
    ) as lazy:
        await lazy.run("first")
        assert len(client.calls_for("spawn_instance")) == 1
        assert len(client.calls_for("operation_subprocess_create")) == 1


@pytest.mark.parametrize("status", [OperationStatus.FAILED, OperationStatus.CANCELLED])
async def test_unsuccessful_snapshot_never_advances_history(status):
    client = LiveAsyncClient()
    client.final_status = status
    base = ContreeAsyncSession(client, image="base")
    lazy = AsyncLazySession(base)
    await lazy.run("one")
    with pytest.raises(RuntimeError, match="snapshot"):
        await lazy.snapshot(timeout=2)
    assert base.image_uuid == "base"
    assert len((await base.history())[0]) == 1
    await lazy.abort()


async def test_custom_future_wakes_controller_but_does_not_stop_active_command():
    class ManualPolicy(AbstractSnapshotPolicy):
        def notify(self, event):
            super().notify(event)

    client = LiveAsyncClient()
    client.auto_exit = False
    policy = ManualPolicy()
    lazy = AsyncLazySession(ContreeAsyncSession(client, image="base"), snapshot_policy=policy)
    handle = await lazy.spawn("long")
    policy.future.set_result(None)
    await wait_state(lazy, lambda: lazy.phase == "draining")
    assert not client.calls_for("operation_subprocess_kill")
    await client.streams["op-1"].put(event("exit", handle.spid))
    await wait_state(lazy, lambda: lazy.phase == "cold")
    await lazy.close(timeout=2)


async def test_policy_future_failure_wakes_controller_and_preserves_error():
    class FailingPolicy(AbstractSnapshotPolicy):
        def notify(self, event):
            super().notify(event)

    client = LiveAsyncClient()
    policy = FailingPolicy()
    lazy = AsyncLazySession(ContreeAsyncSession(client, image="base"), snapshot_policy=policy)
    await lazy.run("one")
    error = ValueError("policy decision failed")
    policy.future.set_exception(error)
    await wait_state(lazy, lambda: lazy.phase == "failed")
    assert lazy.error is error
    await lazy.abort()


async def test_staged_files_are_consumed_only_when_lazy_vm_is_snapshotted():
    from contree_sdk.files import UploadedFile, UploadFileSpec

    client = LiveAsyncClient()
    base = ContreeAsyncSession(client, image="base")
    staged = await base.stage_files({"/input": UploadFileSpec(source=UploadedFile("upload", "a" * 64))})
    async with AsyncLazySession(base) as lazy:
        await lazy.run("cat /input")
        assert await base.pending_files() == staged.attachments
        assert client.calls_for("spawn_instance")[0].kwargs["files"]["/input"].uuid == "upload"
        await lazy.snapshot(timeout=2)
        assert await base.pending_files() == ()
    await base.rollback()
    assert await base.pending_files() == staged.attachments


async def test_rejected_snapshot_does_not_restart_from_stale_image():
    from contree_sdk.session import AbstractCommitPolicy

    class RejectSnapshot(AbstractCommitPolicy):
        def should_commit(self, context, result):
            return False

    client = LiveAsyncClient()
    base = ContreeAsyncSession(client, image="base", commit_policy=RejectSnapshot())
    lazy = AsyncLazySession(base)
    await lazy.run("write")
    try:
        with pytest.raises(RuntimeError):
            await lazy.snapshot(timeout=2)
        assert lazy.last_entry is None
        assert base.image_uuid == "base"
        assert len((await base.history())[0]) == 1
        with pytest.raises(RuntimeError):
            await lazy.run("read")
        assert len(client.calls_for("spawn_instance")) == 1
    finally:
        await lazy.abort()


@pytest.mark.parametrize("override", ["keepalive", "prepare_request"])
@pytest.mark.parametrize(("vm_timeout", "effective_timeout", "startup"), [(3600, 60, 20), (60, 120, 55)])
async def test_vm_deadline_uses_effective_timeout_and_original_start_time(
    override, vm_timeout, effective_timeout, startup
):
    timers = ManualTimers()

    class SlowClient(LiveAsyncClient):
        async def spawn_instance(self, image, *, command=..., **kwargs):
            response = await super().spawn_instance(image, command=command, **kwargs)
            timers.advance(startup)
            return response

    class CustomSession(ContreeAsyncSession):
        async def prepare_request(self, request):
            request = await super().prepare_request(request)
            if override == "prepare_request" and request.command == "":
                return replace(request, timeout=effective_timeout)
            return request

    class CustomLazy(AsyncLazySession):
        def keepalive_request(self):
            request = super().keepalive_request()
            return replace(request, timeout=effective_timeout) if override == "keepalive" else request

    client = SlowClient()
    lazy = CustomLazy(CustomSession(client, image="base"), snapshot_timeout=10, vm_timeout=vm_timeout)
    lazy.duration_policy.timer_factory = timers.start
    lazy.duration_policy.clock = lambda: timers.now
    async with lazy:
        await lazy.run("first")
        assert client.calls_for("spawn_instance")[0].kwargs["timeout"] == effective_timeout
        deadline = effective_timeout - 10
        assert lazy.duration_policy.seconds == deadline
        assert timers.timers[-1].deadline == deadline
        timers.advance(deadline - startup - 1)
        await lazy.run("second")
        assert len(client.calls_for("spawn_instance")) == 1
        timers.advance(1)
        await wait_state(lazy, lambda: lazy.phase == "cold")
        effective_timeout *= 2
        startup = deadline + 5
        await lazy.run("third")
        assert client.calls_for("spawn_instance")[1].kwargs["image"] == "image-op-1"
        assert timers.timers[-1].deadline == deadline + effective_timeout - 10
        assert not lazy.duration_policy.should_snapshot().done()
    assert all(timer.cancelled for timer in timers.timers)


@pytest.mark.parametrize("inspection", [False, True])
async def test_vm_deadline_expiring_during_startup_rejects_admission(inspection):
    timers = ManualTimers()

    class SlowClient(LiveAsyncClient):
        async def spawn_instance(self, image, *, command=..., **kwargs):
            response = await super().spawn_instance(image, command=command, **kwargs)
            timers.advance(60)
            return response

    client = SlowClient()
    base = ContreeAsyncSession(client, image="base")
    if inspection:
        await base.stage_files({"/input": UploadFileSpec(source=UploadedFile("upload", "a" * 64))})
    lazy = AsyncLazySession(base, vm_timeout=60, snapshot_timeout=10)
    lazy.duration_policy.timer_factory = timers.start
    lazy.duration_policy.clock = lambda: timers.now
    try:
        if inspection:
            with pytest.raises(TimeoutError, match="renewal deadline expired during startup"):
                async with lazy.inspection_source():
                    pytest.fail("inspection was admitted after the deadline")
        else:
            with pytest.raises(TimeoutError, match="renewal deadline expired during startup"):
                await lazy.run("first")
        assert not client.calls_for("operation_subprocess_create")
        assert client.calls_for("cancel_operation")
        assert lazy.worker is None
        assert all(timer.cancelled for timer in timers.timers)
    finally:
        await lazy.abort()


async def test_inspection_spawn_failure_cancels_duration_timer_without_worker():
    timers = ManualTimers()

    class FailedSpawnClient(LiveAsyncClient):
        async def spawn_instance(self, image, *, command=..., **kwargs):
            raise OSError("spawn failed")

    base = ContreeAsyncSession(FailedSpawnClient(), image="base")
    await base.stage_files({"/input": UploadFileSpec(source=UploadedFile("upload", "a" * 64))})
    lazy = AsyncLazySession(base)
    lazy.duration_policy.timer_factory = timers.start
    try:
        with pytest.raises(OSError, match="spawn failed"):
            async with lazy.inspection_source():
                pytest.fail("inspection was admitted after spawn failure")
        assert lazy.worker is None
        assert lazy.duration_policy.should_snapshot().cancelled()
        assert all(timer.cancelled for timer in timers.timers)
    finally:
        await lazy.abort()


@pytest.mark.parametrize("timeout", [None, 0, -1, 30])
async def test_invalid_effective_keepalive_timeout_is_rejected(timeout):
    class CustomLazy(AsyncLazySession):
        def keepalive_request(self):
            return replace(super().keepalive_request(), timeout=timeout)

    client = LiveAsyncClient()
    lazy = CustomLazy(ContreeAsyncSession(client, image="base"))
    try:
        with pytest.raises(ValueError, match="keepalive timeout"):
            await lazy.run("first")
        assert not client.calls_for("operation_subprocess_create")
        assert lazy.duration_policy.timer is None
    finally:
        await lazy.abort()


@pytest.mark.parametrize("inspection", [False, True])
async def test_commands_and_inspections_wait_for_primary_spawn(inspection):
    client = LiveAsyncClient()
    client.auto_spawn = False
    base = ContreeAsyncSession(client, image="base")
    if inspection:
        await base.stage_files({"/input": UploadFileSpec(source=UploadedFile("upload", "a" * 64))})
    lazy = AsyncLazySession(base)

    async def first_request():
        if inspection:
            async with lazy.inspection_source() as source:
                assert source == "op-1"
        else:
            assert exit_code_of(await lazy.run("first")) == 0

    try:
        first = asyncio.create_task(first_request())
        await wait_state(lazy, lambda: lazy.phase == "starting")
        second = asyncio.create_task(lazy.run("second"))
        await asyncio.sleep(0)
        assert not first.done()
        assert not client.calls_for("operation_subprocess_create")
        await client.streams["op-1"].put(event("spawn"))
        await asyncio.wait_for(asyncio.gather(first, second), 2)
        assert len(client.calls_for("spawn_instance")) == 1
    finally:
        await lazy.abort()


@pytest.mark.parametrize("finish", ["close", "abort", "snapshot"])
async def test_lifecycle_during_resumed_vm_startup(finish):
    client = LiveAsyncClient()
    lazy = AsyncLazySession(ContreeAsyncSession(client, image="base"))
    await lazy.run("initial")
    await lazy.snapshot(timeout=2)
    client.auto_spawn = False
    try:
        command = asyncio.create_task(lazy.run("next"))
        await wait_state(lazy, lambda: lazy.phase == "starting")
        finishing = asyncio.create_task(getattr(lazy, finish)())
        if finish == "abort":
            await asyncio.wait_for(finishing, 2)
        else:
            await wait_state(lazy, lambda: lazy.state.closing or lazy.state.snapshot_pending)
            assert len(client.calls_for("operation_subprocess_kill")) == 1
            client.auto_spawn = True
            await client.streams["op-2"].put(event("spawn"))
            await asyncio.wait_for(finishing, 2)
        if finish == "snapshot":
            assert exit_code_of(await asyncio.wait_for(command, 2)) == 0
            assert client.calls_for("spawn_instance")[-1].kwargs["image"] == "image-op-2"
        else:
            with pytest.raises(RuntimeError, match="closed"):
                await asyncio.wait_for(command, 2)
            assert lazy.phase == "closed"
            assert lazy.error is None
    finally:
        await lazy.abort()


@pytest.mark.parametrize("failure", ["timeout", "stream", "cancel"])
async def test_startup_failure_cleans_up_without_starting_command(failure, monkeypatch):
    client = LiveAsyncClient()
    client.auto_spawn = False
    lazy = AsyncLazySession(ContreeAsyncSession(client, image="base"))
    if failure == "timeout":
        monkeypatch.setattr("contree_sdk.session.lazy_async.STARTUP_TIMEOUT", 0.01)
    command = asyncio.create_task(lazy.run("first"))
    await wait_state(lazy, lambda: lazy.phase == "starting")
    if failure == "stream":
        await client.streams["op-1"].put(OSError("startup stream failed"))
    elif failure == "cancel":
        command.cancel()
    expected = {"timeout": TimeoutError, "stream": RuntimeError, "cancel": asyncio.CancelledError}[failure]
    try:
        with pytest.raises(expected):
            await asyncio.wait_for(command, 2)
        assert lazy.phase == "failed"
        assert not client.calls_for("operation_subprocess_create")
        assert client.calls_for("cancel_operation")
    finally:
        await lazy.abort()
