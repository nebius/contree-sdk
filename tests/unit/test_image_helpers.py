import asyncio
import hashlib
import inspect
import time
from dataclasses import replace
from pathlib import Path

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
from contree_sdk.images import image_cache_directory
from contree_sdk.store import AsyncMemoryStore, SyncMemoryStore
from tests.docs_fixtures import MANIFEST_DIGEST as DIGEST
from tests.unit.session.factories import mock_completion, operation_response, spawn_response


pytestmark = pytest.mark.usefixtures("registry_manifest")


class TrackingClient(ContreeClient):
    instances = []

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.opened = 0
        self.closed = 0
        self.instances.append(self)
        seed(self)

    def inspect_find_image_by_tag(self, tag):
        raise NotFoundError(404, "missing")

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

    async def inspect_find_image_by_tag(self, tag):
        raise NotFoundError(404, "missing")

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
def profile():
    return Profile(name="test", token="secret", url="https://test.invalid", project="project", auth_type="iam")


@pytest.fixture
def context(tmp_path):
    (tmp_path / "Dockerfile").write_text("FROM base\nCOPY message.txt /message.txt\nRUN cat /message.txt\n")
    (tmp_path / "message.txt").write_text("hello\n")
    return tmp_path


async def test_local_tag_cache_persists_across_calls(mode, api, profile, tmp_path):
    helper = async_import_image if mode else sync_import_image
    for _ in range(2):
        image = await invoke(helper, "alpine:latest", profile=profile, client_type=api, tag="base")
        assert image == "imported"
    first, second = api.instances
    assert first.calls_for("import_image")[0].args[0].url == f"docker://docker.io/library/alpine@{DIGEST}"
    assert not second.calls_for("inspect_find_image_by_tag")
    assert not second.calls_for("import_image")
    assert second.calls_for("update_image_tag")[0].args == ("imported", "base")
    assert first.opened == first.closed == second.opened == second.closed == 1
    assert (tmp_path / "xdg/contree/images.sqlite3").is_file()
    assert b"secret" not in (tmp_path / "xdg/contree/images.sqlite3").read_bytes()


async def test_import_refreshes_missing_cached_image(mode, api, profile):
    helper = async_import_image if mode else sync_import_image
    await invoke(helper, "alpine:latest", profile=profile, client_type=api, cache_ttl=None)
    client = api.from_profile(profile)
    client.mocks["check_image_archive"].clear()
    client.mock("check_image_archive", False)
    client.mock("check_image_archive", True)
    client.mocks["wait_operation"].clear()
    client.mock("wait_operation", operation_response(result_image_uuid="refreshed"))

    for _ in range(2):
        assert await invoke(helper, "alpine:latest", client=client, cache_ttl=None) == "refreshed"
    assert [call.args for call in client.calls_for("check_image_archive")] == [("imported", "/"), ("refreshed", "/")]
    assert len(client.calls_for("import_image")) == 1


@pytest.mark.parametrize(
    "error", [PermissionDeniedError(403, "denied"), APIConnectionError("offline")], ids=["forbidden", "connection"]
)
async def test_import_cache_check_error_does_not_trigger_import(mode, api, profile, error):
    helper = async_import_image if mode else sync_import_image
    await invoke(helper, "alpine:latest", profile=profile, client_type=api, cache_ttl=None)
    client = api.from_profile(profile)
    client.mocks["check_image_archive"].clear()
    client.mock("check_image_archive", error=error)

    with pytest.raises(type(error)) as raised:
        await invoke(helper, "alpine:latest", client=client, cache_ttl=None)
    assert raised.value is error
    assert not client.calls_for("inspect_find_image_by_tag")
    assert not client.calls_for("import_image")


async def test_default_tag_cache_shares_import_between_workers(mode, api, tmp_path, mocker, registry_manifest):
    helper = async_import_image if mode else sync_import_image
    first, second = api(), api()
    tags = {}

    def lookup(tag):
        if tag not in tags:
            raise NotFoundError(404, "missing")
        return tags[tag]

    def import_image(registry, *, tag, timeout):
        tags[tag] = "imported"
        return "import-1"

    def update_tag(image_uuid, tag):
        tags[tag] = image_uuid

    for worker in (first, second):
        mocker.patch.object(worker, "inspect_find_image_by_tag", side_effect=lookup)
        mocker.patch.object(worker, "import_image", side_effect=import_image)
        mocker.patch.object(worker, "update_image_tag", side_effect=update_tag)

    name = "docker.io/nebius/image:v1"
    image = await invoke(helper, "nebius/image:v1", client=first, tag="base")
    assert [call.args for call in first.inspect_find_image_by_tag.call_args_list] == [(name,), (DIGEST,)]
    first.import_image.assert_called_once()
    assert tags == {DIGEST: image, name: image, "base": image}

    assert (
        await invoke(
            helper, "docker://nebius/image:v1", client=second, tag="other", cache_dir=tmp_path / "second-worker"
        )
        == image
    )
    second.inspect_find_image_by_tag.assert_called_once_with(name)
    second.import_image.assert_not_called()
    assert tags == {DIGEST: image, name: image, "base": image, "other": image}
    registry_manifest[mode].assert_called_once()
    assert (tmp_path / "xdg/contree/images.sqlite3").is_file()


async def test_tag_cache_force_refresh(mode, api, tmp_path):
    helper = async_import_image if mode else sync_import_image
    client = api()
    client.mock("inspect_find_image_by_tag", error=NotFoundError(404, "missing"))
    source = ImageImportRegistry(
        url="docker://registry.example:5000/org/base:dev",
        credentials=ImageImportRegistryCredentials(username="user", password="secret"),
    )
    assert await invoke(helper, source, client=client, no_cache=True) == "imported"
    request = client.calls_for("import_image")[0]
    assert request.args == (replace(source, url=f"docker://registry.example:5000/org/base@{DIGEST}"),)
    assert request.kwargs["tag"] == DIGEST
    assert [c.args for c in client.calls_for("inspect_find_image_by_tag")] == [(DIGEST,)]
    assert client.calls_for("update_image_tag")[0].args == ("imported", "registry.example:5000/org/base:dev")
    assert (tmp_path / "xdg/contree/images.sqlite3").is_file()


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("alpine", "docker.io/library/alpine:latest"),
        ("docker://alpine:latest", "docker.io/library/alpine:latest"),
        ("docker://docker.io/alpine", "docker.io/library/alpine:latest"),
        ("nebius/image:v1", "docker.io/nebius/image:v1"),
        ("docker://nebius/image:v1", "docker.io/nebius/image:v1"),
        (
            "nebius/image:v1?variant=dev",
            "sdk-import-sha256-" + hashlib.sha256(b"docker.io/nebius/image:v1?variant=dev").hexdigest(),
        ),
        (
            "nebius/image:v1#dev",
            "sdk-import-sha256-" + hashlib.sha256(b"docker.io/nebius/image:v1#dev").hexdigest(),
        ),
        (
            "nebius/image@sha256:" + "a" * 64,
            "sdk-import-sha256-" + hashlib.sha256(b"docker.io/nebius/image@sha256:" + b"a" * 64).hexdigest(),
        ),
        (
            "registry.example/" + "a" * 245 + ":v1",
            "sdk-import-sha256-" + hashlib.sha256(b"registry.example/" + b"a" * 245 + b":v1").hexdigest(),
        ),
    ],
)
async def test_tag_cache_registry_names(mode, api, source, expected, registry_manifest):
    helper = async_import_image if mode else sync_import_image
    client = api()
    client.mock("inspect_find_image_by_tag", "existing")
    assert await invoke(helper, source, client=client) == "existing"
    assert client.calls_for("inspect_find_image_by_tag")[0].args == (expected,)
    assert not client.calls_for("import_image")
    registry_manifest[mode].assert_not_called()


@pytest.mark.parametrize(
    ("source", "import_url", "cache_tag"),
    [
        ("alpine", f"docker://docker.io/library/alpine@{DIGEST}", "docker.io/library/alpine:latest"),
        ("alpine:3.22", f"docker://docker.io/library/alpine@{DIGEST}", "docker.io/library/alpine:3.22"),
        ("localhost/org/base", f"docker://localhost/org/base@{DIGEST}", "localhost/org/base:latest"),
        ("docker://localhost/org/base:v1", f"docker://localhost/org/base@{DIGEST}", "localhost/org/base:v1"),
        (
            "docker://docker.io/localhost/org/base:v1",
            f"docker://docker.io/localhost/org/base@{DIGEST}",
            "docker.io/localhost/org/base:v1",
        ),
        ("docker://docker.io/alpine", f"docker://docker.io/library/alpine@{DIGEST}", "docker.io/library/alpine:latest"),
        ("nebius/image:v1", f"docker://docker.io/nebius/image@{DIGEST}", "docker.io/nebius/image:v1"),
        ("docker://nebius/image:v1", f"docker://docker.io/nebius/image@{DIGEST}", "docker.io/nebius/image:v1"),
        (
            "registry.example:5000/org/base:dev",
            f"docker://registry.example:5000/org/base@{DIGEST}",
            "registry.example:5000/org/base:dev",
        ),
        (
            f"nebius/image@{DIGEST}",
            f"docker://docker.io/nebius/image@{DIGEST}",
            "sdk-import-sha256-" + hashlib.sha256(f"docker.io/nebius/image@{DIGEST}".encode()).hexdigest(),
        ),
        (
            f"docker://ubuntu:noble@{DIGEST}",
            f"docker://docker.io/library/ubuntu@{DIGEST}",
            "sdk-import-sha256-" + hashlib.sha256(f"docker.io/library/ubuntu:noble@{DIGEST}".encode()).hexdigest(),
        ),
    ],
)
async def test_tag_cache_miss_imports_source_with_lookup_tag(
    mode, api, source, import_url, cache_tag, registry_manifest
):
    helper = async_import_image if mode else sync_import_image
    client = api()
    client.mock("inspect_find_image_by_tag", error=NotFoundError(404, "missing"))

    assert await invoke(helper, source, client=client) == "imported"
    lookups = client.calls_for("inspect_find_image_by_tag")
    [request] = client.calls_for("import_image")
    assert [c.args for c in lookups] == [(cache_tag,), (DIGEST,)]
    assert request.args[0].url == import_url
    if "@" in source:
        registry_manifest[mode].assert_not_called()
    else:
        registry, _, path = cache_tag.partition("/")
        repo, _, tag = path.rpartition(":")
        host = "registry-1.docker.io" if registry == "docker.io" else registry
        manifest_request = registry_manifest[mode].call_args.args[0]
        assert (manifest_request if mode else manifest_request.full_url) == f"https://{host}/v2/{repo}/manifests/{tag}"
    assert request.kwargs["tag"] == DIGEST
    assert client.calls_for("update_image_tag")[0].args == ("imported", cache_tag)


@pytest.mark.parametrize("error", [PermissionDeniedError(403, "denied"), APIConnectionError("offline")])
async def test_tag_lookup_error_propagates(mode, api, error):
    helper = async_import_image if mode else sync_import_image
    client = api()
    client.mock("inspect_find_image_by_tag", error=error)
    with pytest.raises(type(error)) as raised:
        await invoke(helper, "alpine", client=client)
    assert raised.value is error
    assert not client.calls_for("import_image")


async def test_mismatched_manifest_digest_stops_before_contree_lookup(mode, api, registry_manifest):
    helper = async_import_image if mode else sync_import_image
    client = api()
    client.mock("inspect_find_image_by_tag", "cached-uuid")
    sync_get, async_get = registry_manifest
    if mode:
        async_get.return_value.__aenter__.return_value.read.return_value = b"changed manifest"
    else:
        sync_get.return_value = ({"docker-content-digest": DIGEST}, b"changed manifest")

    with pytest.raises(ValueError, match="Docker-Content-Digest"):
        await invoke(helper, "ubuntu:noble", client=client, no_cache=True)
    assert not client.calls_for("inspect_find_image_by_tag")
    assert not client.calls_for("import_image")


async def test_refresh_reuses_digest_and_replaces_local_record(mode, api, registry_manifest):
    helper = async_import_image if mode else sync_import_image
    first, refresh, last = api(), api(), api()
    first.mock("inspect_find_image_by_tag", "old")
    refresh.mock("inspect_find_image_by_tag", "current")
    assert await invoke(helper, "alpine", client=first) == "old"
    assert await invoke(helper, "alpine", no_cache=True, client=refresh) == "current"
    assert [c.args for c in refresh.calls_for("inspect_find_image_by_tag")] == [(DIGEST,)]
    assert not refresh.calls_for("import_image")
    assert refresh.calls_for("update_image_tag")[0].args == ("current", "docker.io/library/alpine:latest")
    assert await invoke(helper, "alpine", client=last) == "current"
    assert not last.calls_for("inspect_find_image_by_tag")
    registry_manifest[mode].assert_called_once()


async def test_failed_tag_update_can_retry_by_digest(mode, api, registry_manifest):
    helper = async_import_image if mode else sync_import_image
    first, retry = api(), api()
    first.mocks["update_image_tag"].clear()
    first.mock("update_image_tag", error=PermissionDeniedError(403, "denied"))
    with pytest.raises(PermissionDeniedError):
        await invoke(helper, "ubuntu:noble", client=first)
    assert first.calls_for("import_image")[0].kwargs["tag"] == DIGEST

    retry.mock("inspect_find_image_by_tag", error=NotFoundError(404, "missing"))
    retry.mock("inspect_find_image_by_tag", "imported")
    assert await invoke(helper, "ubuntu:noble", client=retry) == "imported"
    assert not retry.calls_for("import_image")
    assert retry.calls_for("update_image_tag")[0].args == ("imported", "docker.io/library/ubuntu:noble")
    assert registry_manifest[mode].call_count == 2


@pytest.mark.parametrize(
    ("options", "reimports"), [({}, True), ({"cache_ttl": None}, False)], ids=["default-ttl", "no-expiration"]
)
async def test_import_cache_lifetime(mode, api, profile, monkeypatch, options, reimports):
    helper = async_import_image if mode else sync_import_image
    assert await invoke(helper, "alpine:latest", profile=profile, client_type=api, **options) == "imported"
    tomorrow = time.time() + 24 * 60 * 60
    monkeypatch.setattr(time, "time", lambda: tomorrow)

    assert await invoke(helper, "alpine:latest", profile=profile, client_type=api, **options) == "imported"
    assert len(api.instances[1].calls_for("import_image")) == int(reimports)


async def test_import_refresh_and_zero_ttl(mode, api, profile):
    helper = async_import_image if mode else sync_import_image
    for options in [{}, {"no_cache": True, "cache_ttl": 0}, {}]:
        await invoke(helper, "alpine:latest", profile=profile, client_type=api, **options)
    assert all(len(c.calls_for("import_image")) == 1 for c in api.instances)


@pytest.mark.parametrize("field", ["url", "project", "token"])
async def test_import_cache_connection_scope(mode, api, profile, field):
    helper = async_import_image if mode else sync_import_image
    for selected in [profile, replace(profile, **{field: "https://other.invalid" if field == "url" else "other"})]:
        await invoke(helper, "alpine:latest", profile=selected, client_type=api)
    assert all(len(c.calls_for("import_image")) == 1 for c in api.instances)


async def test_registry_credentials_scope(mode, api, profile):
    helper = async_import_image if mode else sync_import_image
    for password in ["one", "two"]:
        source = ImageImportRegistry(
            url="docker://registry.invalid/team/base:latest",
            credentials=ImageImportRegistryCredentials(username="user", password=password),
        )
        await invoke(helper, source, profile=profile, client_type=api)
    assert all(len(c.calls_for("import_image")) == 1 for c in api.instances)


@pytest.mark.parametrize("outcome", ["failed", "missing", "timeout"])
async def test_import_failure_is_not_cached_and_borrowed_client_remains_open(mode, api, outcome):
    client = api()
    client.mocks["wait_operation"].clear()
    if outcome == "timeout":
        client.mock("wait_operation", error=TimeoutError("wait failed"))
        error = TimeoutError
    else:
        response = operation_response(status=OperationStatus.FAILED if outcome == "failed" else OperationStatus.SUCCESS)
        client.mock("wait_operation", replace(response, result_image_uuid=None))
        error = FailedOperationError
    helper = async_import_image if mode else sync_import_image
    cache = AsyncMemoryStore() if mode else SyncMemoryStore()
    with pytest.raises(error):
        await invoke(helper, "alpine:latest", client=client, store=cache)
    assert not (await invoke(cache.list_sessions)).items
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


async def test_connection_sources_and_conflicts(mode, api, profile, monkeypatch, tmp_path):
    helper = async_import_image if mode else sync_import_image
    monkeypatch.setenv("CONTREE_URL", "https://env.invalid")
    monkeypatch.setenv("CONTREE_TOKEN", "env-token")
    monkeypatch.setenv("CONTREE_PROJECT", "env-project")
    await invoke(helper, "alpine:latest", client_type=api, no_cache=True)
    assert api.instances[-1].project == "env-project"
    await invoke(
        helper, "alpine:latest", client_type=api, no_cache=True, token="direct-token", project="direct-project"
    )
    assert api.instances[-1].project == "direct-project"
    ini = tmp_path / "config.ini"
    ini.write_text(
        "[DEFAULT]\nprofile=local\n[profile:local]\ntype=iam\nurl=https://ini.invalid\ntoken=ini-token\nproject=ini-project\n"
    )
    await invoke(helper, "alpine:latest", client_type=api, no_cache=True, config_path=ini)
    assert api.instances[-1].project == "ini-project"
    with pytest.raises(ValueError, match="cannot be combined"):
        await invoke(helper, "alpine:latest", client_type=api, no_cache=True, profile=profile, token="other")
    with pytest.raises(ValueError, match="client cannot"):
        await invoke(helper, "alpine:latest", client=api(), profile=profile)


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


async def test_sync_and_async_helpers_share_persistent_cache(profile, context):
    assert sync_import_image("alpine:latest", profile=profile, client_type=TrackingClient) == "imported"
    assert await async_import_image("alpine:latest", profile=profile, client_type=TrackingAsyncClient) == "imported"
    assert not TrackingAsyncClient.instances[-1].calls_for("import_image")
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
    options = {component: wrong[component]}
    with pytest.raises(TypeError, match=component):
        await invoke(helpers[mode, action], context if action == "build" else "alpine:latest", **options)
