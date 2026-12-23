import os

import pytest
from contree_client.asyncio import ContreeAsyncClient
from contree_client.exceptions import UnprocessableEntityError
from contree_client.models import InstanceResultResources, OperationInstanceMetadata, ProcessResourcesLimits, StreamRepr
from contree_client.sync import ContreeClient

from contree_sdk.session import AsyncLazySession, ContreeAsyncSession, ContreeSession, IdleSnapshotPolicy
from contree_sdk.session.base import exit_code_of
from contree_sdk.store import AsyncSQLiteStore, SyncSQLiteStore


@pytest.fixture
def image() -> str:
    image = os.getenv("CONTREE_E2E_IMAGE")
    if not image:
        pytest.skip("Set CONTREE_E2E_IMAGE to a shell-capable image and configure a ConTree profile")
    return image


def test_files_branching_and_persistent_resume(image, tmp_path):
    store = SyncSQLiteStore(tmp_path / "sessions.db")
    try:
        with ContreeClient.from_profile() as client:
            session = ContreeSession(client, image=image, store=store, session_id="test", cwd="/", env={"MODE": "main"})
            result = session.run(
                shell="cat /contree-test-input", files={"/contree-test-input": b"first"}, disposable=False
            )
            assert isinstance(result.stdout, StreamRepr)
            assert result.stdout.as_bytes() == b"first"
            session.create_branch("experiment")
            session.switch_branch("experiment")
            session.set_cwd("/usr")
            session.set_env({"MODE": "experiment"})
            session.run(shell="echo second > /contree-test-input", disposable=False)
            session.switch_branch("main")
            restored = session.run(shell='printf "%s:%s" "$PWD" "$MODE"', disposable=True)
            assert isinstance(restored.stdout, StreamRepr)
            assert restored.stdout.as_text() == "/:main"
            assert client.inspect_image_download(session.image_uuid, "/contree-test-input") == b"first"
            store.close()
            store = SyncSQLiteStore(tmp_path / "sessions.db")
            resumed = ContreeSession(client, store=store, session_id="test", node_id=session.tip_id)
            assert resumed.image_uuid == session.image_uuid
            assert resumed.cwd == "/"
            assert resumed.env == {"MODE": "main"}
    finally:
        store.close()


async def test_async_files_branching_and_persistent_resume(image, tmp_path):
    store = AsyncSQLiteStore(tmp_path / "sessions.db")
    try:
        async with ContreeAsyncClient.from_profile() as client:
            session = ContreeAsyncSession(
                client, image=image, store=store, session_id="test", cwd="/", env={"MODE": "main"}
            )
            result = await session.run(
                shell="cat /contree-test-input", files={"/contree-test-input": b"first"}, disposable=False
            )
            assert isinstance(result.stdout, StreamRepr)
            assert result.stdout.as_bytes() == b"first"
            await session.create_branch("experiment")
            await session.switch_branch("experiment")
            await session.set_cwd("/usr")
            await session.set_env({"MODE": "experiment"})
            await session.run(shell="echo second > /contree-test-input", disposable=False)
            await session.switch_branch("main")
            restored = await session.run(shell='printf "%s:%s" "$PWD" "$MODE"', disposable=True)
            assert isinstance(restored.stdout, StreamRepr)
            assert restored.stdout.as_text() == "/:main"
            assert session.image_uuid is not None
            assert await client.inspect_image_download(session.image_uuid, "/contree-test-input") == b"first"
            await store.close()
            store = AsyncSQLiteStore(tmp_path / "sessions.db")
            resumed = ContreeAsyncSession(client, store=store, session_id="test", node_id=session.tip_id)
            await resumed.ensure_ready()
            assert resumed.image_uuid == session.image_uuid
            assert resumed.cwd == "/"
            assert resumed.env == {"MODE": "main"}
    finally:
        await store.close()


async def test_lazy_vm_and_process_swap(image):
    async with ContreeAsyncClient.from_profile(timeout=30, retry=None) as client:
        base = ContreeAsyncSession(client, image=image, network_enabled=False, swap=True, swap_ratio=0.5)
        async with AsyncLazySession(base, vm_timeout=120) as session:
            result = await session.run("true", process_resources_limits=ProcessResourcesLimits(swap=False), timeout=20)
            assert exit_code_of(result) == 0
            assert isinstance(result.resources, InstanceResultResources)
            assert type(result.resources.swaps) is int

            assert session.operation is not None
            operation_id = session.operation.uuid

        operation = await client.get_operation_status(operation_id)
        assert isinstance(operation.metadata, OperationInstanceMetadata)
        assert operation.metadata.swap is True
        assert operation.metadata.swap_ratio == pytest.approx(0.5)


async def test_missing_cwd_keeps_note_in_same_vm(image, monkeypatch):
    delete_requests = []
    async with ContreeAsyncClient.from_profile(timeout=30, retry=None) as client:
        request = client.request

        async def record_request(spec):
            if spec.method == "DELETE":
                delete_requests.append(spec.path)
            return await request(spec)

        monkeypatch.setattr(client, "request", record_request)
        session = ContreeAsyncSession(client, image=image, network_enabled=False)
        async with AsyncLazySession(session, snapshot_policy=IdleSnapshotPolicy(120), vm_timeout=180) as lazy:
            written = await lazy.run(shell="echo 'черновик' > /tmp/note.txt && cat /proc/sys/kernel/random/boot_id")
            assert exit_code_of(written) == 0
            assert isinstance(written.stdout, StreamRepr)
            boot_id = written.stdout.as_text().strip()
            assert boot_id
            assert lazy.operation is not None
            operation_id = lazy.operation.uuid

            with pytest.raises(UnprocessableEntityError, match="invalid working directory") as rejected:
                await lazy.run("/bin/ls", cwd="/__contree_missing_cwd__")
            assert rejected.value.status == 422
            assert not delete_requests

            read = await lazy.run(shell="cat /tmp/note.txt && cat /proc/sys/kernel/random/boot_id", cwd="/")
            assert exit_code_of(read) == 0
            assert isinstance(read.stdout, StreamRepr)
            assert read.stdout.as_text().splitlines() == ["черновик", boot_id]
            assert lazy.operation is not None
            assert lazy.operation.uuid == operation_id
            assert not delete_requests
        assert f"/operations/{operation_id}" not in delete_requests
