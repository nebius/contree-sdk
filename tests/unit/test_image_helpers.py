import asyncio
import inspect
import time
from dataclasses import replace
from pathlib import Path
from uuid import UUID

import pytest
from contree_client.exceptions import APIConnectionError, NotFoundError, PermissionDeniedError
from contree_client.models import (
    DirectoryList,
    FileResponse,
    ImageImportRegistry,
    ImageImportRegistryCredentials,
    OperationStatus,
)
from contree_client.profiles import Profile
from contree_client.testing import ContreeAsyncClient, ContreeClient

from contree_sdk import async_build_image, async_import_image, sync_build_image, sync_import_image
from contree_sdk.docker import ContreeAsyncDockerBuilder, ContreeDockerBuilder
from contree_sdk.exceptions import FailedOperationError
from contree_sdk.images import derive_import_tag, image_cache_directory
from contree_sdk.store import AsyncMemoryStore, SyncMemoryStore
from tests.unit.session.factories import mock_completion, operation_response, spawn_response


DIGEST = "sha256:" + "a" * 64


class TrackingClient(ContreeClient):
    instances = []

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.opened = 0
        self.closed = 0
        self.instances.append(self)
        seed(self)

    def open(self):
        self.opened += 1

    def close(self):
        self.closed += 1


class TrackingAsyncClient(ContreeAsyncClient):
    instances = []

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.opened = 0
        self.closed = 0
        self.instances.append(self)
        seed(self)

    async def open(self):
        self.opened += 1

    async def close(self):
        self.closed += 1


def seed(client):
    client.mock("resolve_image", "base")
    client.mock("inspect_image_list", DirectoryList(path="/", files=[]))
    client.mock("check_image_archive", True)
    client.mock("check_file_exists", True)
    client.mock("import_image", "import-1")
    client.mock("wait_operation", operation_response(operation_uuid="import-1", result_image_uuid="imported"))
    client.mock("update_image_tag", None)
    client.mock("cancel_operation", None)
    client.mock("ensure_file", FileResponse(uuid="file-1", sha256="a" * 64, size=4))
    client.mock("spawn_instance", spawn_response())
    mock_completion(client, operation_response(result_image_uuid="built"))


async def invoke(function, *args, **kwargs):
    result = function(*args, **kwargs)
    return await result if inspect.isawaitable(result) else result


@pytest.fixture(autouse=True)
def isolated_cache(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    TrackingClient.instances.clear()
    TrackingAsyncClient.instances.clear()


@pytest.fixture(params=[False, True], ids=["sync", "async"])
def mode(request):
    return request.param


@pytest.fixture
def api(mode):
    return TrackingAsyncClient if mode else TrackingClient


@pytest.fixture
def import_image(mode):
    return async_import_image if mode else sync_import_image


@pytest.fixture
def profile():
    return Profile(name="test", token="secret", url="https://test.invalid", project="project", auth_type="iam")


@pytest.fixture
def context(tmp_path):
    (tmp_path / "Dockerfile").write_text("FROM base\nCOPY message.txt /message.txt\nRUN cat /message.txt\n")
    (tmp_path / "message.txt").write_text("hello\n")
    return tmp_path


@pytest.mark.parametrize(
    ("source", "tag"),
    [
        ("ubuntu", "ubuntu"),
        ("ubuntu:latest", "ubuntu:latest"),
        ("docker://docker.io/library/ubuntu:noble", "ubuntu:noble"),
        ("team/app", "team/app"),
        ("ghcr.io/team/app:v1", "team/app:v1"),
        ("registry.example:5000/team/app:v1", "team/app:v1"),
        ("localhost:5000/team/app:v1", "localhost:5000/team/app:v1"),
        (f"ghcr.io/team/app@{DIGEST}", f"team/app-{DIGEST}"),
        (f"ubuntu:noble@{DIGEST}", f"ubuntu:noble-{DIGEST}"),
    ],
)
def test_derive_import_tag(source, tag):
    assert derive_import_tag(source) == tag


@pytest.mark.parametrize(
    ("source", "registry_url", "tag"),
    [
        ("ubuntu", "docker://docker.io/library/ubuntu:latest", "ubuntu"),
        ("ubuntu:noble", "docker://docker.io/library/ubuntu:noble", "ubuntu:noble"),
        pytest.param(
            ImageImportRegistry(url="docker://ghcr.io/team/app:v1"),
            "docker://ghcr.io/team/app:v1",
            "team/app:v1",
            id="registry-object",
        ),
    ],
)
async def test_missing_import_uses_source_tag(import_image, api, source, registry_url, tag):
    client = api()
    client.mock("inspect_find_image_by_tag", error=NotFoundError(404, "missing"))

    assert await invoke(import_image, source, client=client) == "imported"

    [lookup] = client.calls_for("inspect_find_image_by_tag")
    assert lookup.args == (tag,)
    [request] = client.calls_for("import_image")
    assert request.args[0].url == registry_url
    assert request.kwargs["tag"] == tag
    assert not client.calls_for("update_image_tag")


async def test_explicit_tag_controls_import_and_cache_key(import_image, api):
    tag = "custom"
    client = api()
    client.mock("inspect_find_image_by_tag", error=NotFoundError(404, "missing"))
    source = ImageImportRegistry(
        url="registry-1.docker.io/nebius/image:v1",
        credentials=ImageImportRegistryCredentials(username="user", password="secret"),
    )
    assert await invoke(import_image, source, tag=tag, timeout=17, client=client) == "imported"
    [request] = client.calls_for("import_image")
    assert request.args[0] is source
    assert request.kwargs == {"tag": tag, "timeout": 17}
    [wait] = client.calls_for("wait_operation")
    assert wait.args == ("import-1",)
    assert wait.kwargs["timeout"] == 17
    rotated = replace(source, credentials=ImageImportRegistryCredentials(username="user", password="new-secret"))
    assert await invoke(import_image, rotated, tag=tag, client=client, import_policy="never") == "imported"
    with pytest.raises(NotFoundError):
        await invoke(import_image, source, tag="other", client=client, import_policy="never")
    assert [c.args for c in client.calls_for("inspect_find_image_by_tag")] == [(tag,), ("other",)]


async def test_cross_registry_alias_is_reused_and_cached(import_image, api):
    publisher = api()
    uuid = await invoke(import_image, "docker.io/team/app:v1", import_policy="always", no_cache=True, client=publisher)
    [published] = publisher.calls_for("import_image")
    assert published.kwargs["tag"] == "team/app:v1"

    reader = api()
    reader.mock("inspect_find_image_by_tag", uuid)
    source = "ghcr.io/team/app:v1"
    assert await invoke(import_image, source, client=reader) == uuid
    assert await invoke(import_image, source, import_policy="never", client=reader) == uuid
    [lookup] = reader.calls
    assert lookup.operation == "inspect_find_image_by_tag"
    assert lookup.args == ("team/app:v1",)


async def test_never_fails_on_miss_without_import(import_image, api):
    client = api()
    client.mock("inspect_find_image_by_tag", error=NotFoundError(404, "missing"))
    with pytest.raises(NotFoundError, match="alpine"):
        await invoke(import_image, "alpine", import_policy="never", client=client)
    assert not client.calls_for("import_image")


async def test_always_reimports_and_replaces_cached_uuid(mode, import_image, api, mocker):
    mocker.patch("contree_sdk.reuse.time.time", return_value=100)
    mocker.patch("contree_sdk.store.tree.uuid4", side_effect=[UUID(int=2), UUID(int=1)])
    client = api()
    store = AsyncMemoryStore() if mode else SyncMemoryStore()
    client.mocks["wait_operation"].clear()
    client.mock("wait_operation", operation_response(result_image_uuid="first"))
    client.mock("wait_operation", operation_response(result_image_uuid="second"))
    for uuid in ("first", "second"):
        result = await invoke(import_image, "alpine", tag="base", import_policy="always", store=store, client=client)
        assert result == uuid
    assert await invoke(import_image, "alpine", tag="base", store=store, client=client) == "second"
    assert len(client.calls_for("import_image")) == 2
    assert not client.calls_for("inspect_find_image_by_tag")


@pytest.mark.parametrize(
    ("import_policy", "result", "lookup_count", "import_count"),
    [("missing", "remote-uuid", 1, 0), ("never", "remote-uuid", 1, 0), ("always", "imported", 0, 1)],
)
async def test_no_cache_bypasses_populated_store(
    mode, import_image, api, import_policy, result, lookup_count, import_count
):
    store = AsyncMemoryStore() if mode else SyncMemoryStore()
    client = api()
    client.mock("inspect_find_image_by_tag", "cached-uuid")
    assert await invoke(import_image, "alpine", store=store, client=client) == "cached-uuid"

    reader = api()
    reader.mock("inspect_find_image_by_tag", "remote-uuid")
    assert (
        await invoke(import_image, "alpine", import_policy=import_policy, no_cache=True, store=store, client=reader)
        == result
    )
    assert len(reader.calls_for("inspect_find_image_by_tag")) == lookup_count
    assert len(reader.calls_for("import_image")) == import_count
    assert await invoke(import_image, "alpine", import_policy="never", store=store, client=client) == "cached-uuid"
    assert len(client.calls_for("inspect_find_image_by_tag")) == 1


async def test_import_cache_shared_between_sync_and_async(profile):
    assert (
        sync_import_image("alpine", import_policy="always", profile=profile, client_type=TrackingClient) == "imported"
    )
    assert (
        await async_import_image("alpine", import_policy="never", profile=profile, client_type=TrackingAsyncClient)
        == "imported"
    )
    assert not TrackingAsyncClient.instances[-1].calls_for("inspect_find_image_by_tag")
    for changed in ({"project": "other"}, {"url": "https://other.invalid"}, {"token": "other-token"}):
        other = TrackingAsyncClient.from_profile(replace(profile, **changed))
        other.mock("inspect_find_image_by_tag", error=NotFoundError(404, "missing"))
        with pytest.raises(NotFoundError):
            await async_import_image("alpine", import_policy="never", client=other)
        assert not other.calls_for("import_image")


async def test_untagged_import_bypasses_cache(import_image, api, tmp_path):
    client = api()
    for import_policy in ("missing", "missing", "always"):
        assert (
            await invoke(
                import_image, "alpine", tag=None, import_policy=import_policy, cache_dir=tmp_path, client=client
            )
            == "imported"
        )
    with pytest.raises(NotFoundError, match="tag=None"):
        await invoke(import_image, "alpine", tag=None, import_policy="never", cache_dir=tmp_path, client=client)
    assert [call.kwargs["tag"] for call in client.calls_for("import_image")] == [None, None, None]
    assert not client.calls_for("inspect_find_image_by_tag")
    assert not client.calls_for("update_image_tag")
    assert not (tmp_path / "images.sqlite3").exists()


@pytest.mark.parametrize(
    ("options", "elapsed", "expires"),
    [({}, 3600, True), ({"cache_ttl": 45}, 45, True), ({"cache_ttl": None}, 86400, False)],
    ids=["default-hour", "custom-ttl", "no-expiration"],
)
async def test_import_cache_lifetime(import_image, api, monkeypatch, options, elapsed, expires):
    client = api()
    client.mock("inspect_find_image_by_tag", "remote-uuid")
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    assert await invoke(import_image, "alpine", client=client, import_policy="always", **options) == "imported"
    now += elapsed - 1
    assert await invoke(import_image, "alpine", client=client, import_policy="never") == "imported"
    now += 1
    assert await invoke(import_image, "alpine", client=client, import_policy="never") == (
        "remote-uuid" if expires else "imported"
    )
    assert len(client.calls_for("inspect_find_image_by_tag")) == int(expires)


async def test_import_refresh_and_zero_ttl(import_image, api):
    client = api()
    client.mock("inspect_find_image_by_tag", error=NotFoundError(404, "missing"))
    await invoke(import_image, "alpine", client=client)
    await invoke(import_image, "alpine", client=client, import_policy="always", cache_ttl=0)
    with pytest.raises(NotFoundError):
        await invoke(import_image, "alpine", client=client, import_policy="never")
    assert len(client.calls_for("inspect_find_image_by_tag")) == len(client.calls_for("import_image")) == 2


@pytest.mark.parametrize(
    ("source", "options", "message"),
    [
        ("alpine", {"import_policy": True}, "import_policy"),
        ("alpine", {"timeout": 0}, "timeout"),
        ("alpine", {"cache_ttl": -1}, "ttl"),
        ("  ", {}, "source"),
    ],
)
async def test_invalid_import_rejected_before_opening_client(import_image, api, profile, source, options, message):
    with pytest.raises(ValueError, match=message):
        await invoke(import_image, source, profile=profile, client_type=api, **options)
    assert not api.instances


@pytest.mark.parametrize("error", [PermissionDeniedError(403, "denied"), APIConnectionError("offline")])
async def test_tag_lookup_error_propagates(import_image, api, error):
    client = api()
    client.mock("inspect_find_image_by_tag", error=error)
    with pytest.raises(type(error)) as raised:
        await invoke(import_image, "alpine", client=client)
    assert raised.value is error
    assert not client.calls_for("import_image")


@pytest.mark.parametrize("outcome", ["submission-error", "failed-operation"])
async def test_failed_refresh_preserves_cached_uuid(import_image, api, outcome):
    client = api()
    if outcome == "submission-error":
        client.mock("import_image", error=APIConnectionError("offline"))
        error = APIConnectionError
    else:
        client.mock("wait_operation", operation_response(status=OperationStatus.FAILED))
        error = FailedOperationError
    assert await invoke(import_image, "alpine", tag="base", import_policy="always", client=client) == "imported"
    with pytest.raises(error):
        await invoke(import_image, "ubuntu", tag="base", import_policy="always", client=client)
    assert await invoke(import_image, "ubuntu", tag="base", import_policy="never", client=client) == "imported"
    assert len(client.calls_for("wait_operation")) == (1 if outcome == "submission-error" else 2)
    assert not client.calls_for("cancel_operation")


@pytest.mark.parametrize("outcome", ["failed", "missing", "timeout"])
async def test_import_failure_keeps_cache_empty_and_borrowed_client_open(mode, import_image, api, outcome):
    client = api()
    client.mocks["wait_operation"].clear()
    if outcome == "timeout":
        client.mock("wait_operation", error=TimeoutError("wait failed"))
        client.mocks["cancel_operation"].clear()
        client.mock("cancel_operation", error=APIConnectionError("cancel failed"))
        error = TimeoutError
    else:
        response = (
            operation_response(status=OperationStatus.FAILED, error="registry denied")
            if outcome == "failed"
            else operation_response(result_image_uuid=None)
        )
        client.mock("wait_operation", response)
        error = FailedOperationError
    store = AsyncMemoryStore() if mode else SyncMemoryStore()
    with pytest.raises(error) as raised:
        await invoke(import_image, "alpine:latest", client=client, store=store, import_policy="always")
    if isinstance(raised.value, FailedOperationError):
        assert raised.value.operation_uuid == "import-1"
        assert raised.value.error == ("registry denied" if outcome == "failed" else "image import produced no image")
    assert not (await invoke(store.list_sessions)).items
    assert not client.calls_for("update_image_tag")
    assert client.closed == client.opened == 0
    assert len(client.calls_for("cancel_operation")) == (outcome == "timeout")


async def test_build_persists_layers_and_uploads_without_rebuilding(mode, api, profile, context, tmp_path):
    helper = async_build_image if mode else sync_build_image
    for _ in range(2):
        assert await invoke(helper, context, profile=profile, client_type=api, tag="app") == "built"
    first, second = api.instances
    assert len(first.calls_for("spawn_instance")) == 1
    assert not second.calls_for("spawn_instance")
    assert not second.calls_for("ensure_file")
    assert second.calls_for("update_image_tag")[0].args == ("built", "app")
    assert first.closed == second.closed == 1
    assert not (tmp_path / "xdg/contree/builds.sqlite3").exists()
    assert (tmp_path / "xdg/contree/images.sqlite3").is_file()


@pytest.mark.parametrize(
    ("filename", "content"),
    [
        ("message.txt", "changed\n"),
        ("Dockerfile", "FROM base\nCOPY message.txt /message.txt\nRUN wc -c /message.txt\n"),
    ],
)
async def test_build_cache_invalidates_changed_inputs(mode, api, profile, context, filename, content):
    helper = async_build_image if mode else sync_build_image
    await invoke(helper, context, profile=profile, client_type=api)
    (context / filename).write_text(content)

    assert await invoke(helper, context, profile=profile, client_type=api) == "built"
    assert len(api.instances[1].calls_for("spawn_instance")) == 1


async def test_build_no_cache_bypasses_layers_but_reuses_uploads(mode, api, profile, context):
    helper = async_build_image if mode else sync_build_image
    await invoke(helper, context, profile=profile, client_type=api)
    await invoke(helper, context, profile=profile, client_type=api, no_cache=True)
    first, second = api.instances
    assert len(first.calls_for("spawn_instance")) == len(second.calls_for("spawn_instance")) == 1
    assert not second.calls_for("ensure_file")


async def test_build_scopes_default_history_by_connection(mode, api, profile, context):
    helper = async_build_image if mode else sync_build_image
    for selected in [profile, replace(profile, project="other")]:
        assert await invoke(helper, context, profile=selected, client_type=api) == "built"
    assert all(len(c.calls_for("spawn_instance")) == 1 for c in api.instances)


async def test_build_custom_components_and_builder_remain_caller_owned(mode, api, context):
    client = api()
    store = AsyncMemoryStore() if mode else SyncMemoryStore()

    class CustomBuilder(ContreeDockerBuilder):
        def __init__(self, client, *, marker, **kwargs):
            assert marker == "custom"
            super().__init__(client, **kwargs)

    class CustomAsyncBuilder(ContreeAsyncDockerBuilder):
        def __init__(self, client, *, marker, **kwargs):
            assert marker == "custom"
            super().__init__(client, **kwargs)

    options = {"marker": "custom", "store": None}
    helper = async_build_image if mode else sync_build_image
    assert (
        await invoke(
            helper,
            context,
            client=client,
            store=store,
            builder_type=CustomAsyncBuilder if mode else CustomBuilder,
            builder_kwargs=options,
            session_id="custom-build",
        )
        == "built"
    )
    assert client.closed == client.opened == 0
    assert options == {"marker": "custom", "store": None}
    assert await invoke(store.get_session, "custom-build")
    kinds = {info.kind for info in (await invoke(store.list_sessions)).items}
    assert {"docker-build", "upload-cache", "file-sources"} <= kinds
    await invoke(store.create_session, "after", kind="custom")
    assert (await invoke(store.get_session, "after")).kind == "custom"


async def test_build_failure_closes_owned_client(mode, api, profile, context):
    (context / "Dockerfile").write_text("INVALID\n")
    helper = async_build_image if mode else sync_build_image
    with pytest.raises(ValueError):
        await invoke(helper, context, profile=profile, client_type=api)
    assert api.instances[0].closed == 1


async def test_connection_sources_and_conflicts(import_image, api, profile, monkeypatch, tmp_path):
    monkeypatch.setenv("CONTREE_URL", "https://env.invalid")
    monkeypatch.setenv("CONTREE_TOKEN", "env-token")
    monkeypatch.setenv("CONTREE_PROJECT", "env-project")
    await invoke(import_image, "alpine:latest", client_type=api, import_policy="always")
    assert api.instances[-1].project == "env-project"
    assert api.instances[-1].opened == api.instances[-1].closed == 1
    await invoke(
        import_image,
        "alpine:latest",
        client_type=api,
        import_policy="always",
        token="direct-token",
        project="direct-project",
    )
    assert api.instances[-1].project == "direct-project"
    ini = tmp_path / "config.ini"
    ini.write_text(
        "[DEFAULT]\nprofile=local\n[profile:local]\ntype=iam\nurl=https://ini.invalid\ntoken=ini-token\nproject=ini-project\n"
    )
    await invoke(import_image, "alpine:latest", client_type=api, import_policy="always", config_path=ini)
    assert api.instances[-1].project == "ini-project"
    with pytest.raises(ValueError, match="cannot be combined"):
        await invoke(
            import_image, "alpine:latest", client_type=api, import_policy="always", profile=profile, token="other"
        )
    with pytest.raises(ValueError, match="client cannot"):
        await invoke(import_image, "alpine:latest", client=api(), profile=profile)


def test_xdg_fallback_and_explicit_directory(monkeypatch, tmp_path):
    monkeypatch.delenv("XDG_CACHE_HOME")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert image_cache_directory() == tmp_path / ".cache/contree"
    monkeypatch.setenv("XDG_CACHE_HOME", "relative")
    assert image_cache_directory() == tmp_path / ".cache/contree"
    assert image_cache_directory(tmp_path / "custom") == tmp_path / "custom"


async def test_async_import_cancellation_waits_for_cleanup(profile):
    started, closing, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class CancelClient(TrackingAsyncClient):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.mock("inspect_find_image_by_tag", error=NotFoundError(404, "missing"))
            del self.wait_operation

        async def wait_operation(self, *args, **kwargs):
            started.set()
            await asyncio.Future()

        async def close(self):
            closing.set()
            await release.wait()
            await super().close()

    task = asyncio.create_task(async_import_image("alpine:latest", profile=profile, client_type=CancelClient))
    await asyncio.wait_for(started.wait(), 1)
    task.cancel()
    await asyncio.wait_for(closing.wait(), 1)
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    client = TrackingAsyncClient.instances[-1]
    assert len(client.calls_for("cancel_operation")) == 1
    assert client.closed == 1


async def test_sync_and_async_build_helpers_share_persistent_cache(profile, context):
    assert sync_build_image(context, profile=profile, client_type=TrackingClient) == "built"
    assert await async_build_image(context, profile=profile, client_type=TrackingAsyncClient) == "built"
    assert not TrackingAsyncClient.instances[-1].calls_for("spawn_instance")


@pytest.mark.parametrize("action", ["import", "build"])
@pytest.mark.parametrize("component", ["client", "store"])
async def test_helpers_reject_wrong_component_mode(mode, action, component, context):
    helpers = {
        (False, "import"): sync_import_image,
        (True, "import"): async_import_image,
        (False, "build"): sync_build_image,
        (True, "build"): async_build_image,
    }
    wrong = {
        "client": TrackingClient() if mode else TrackingAsyncClient(),
        "store": SyncMemoryStore() if mode else AsyncMemoryStore(),
    }
    with pytest.raises(TypeError, match=component):
        await invoke(
            helpers[mode, action], context if action == "build" else "alpine:latest", **{component: wrong[component]}
        )
