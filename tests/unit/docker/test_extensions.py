import pytest
from contree_client.models import DirectoryList, FileResponse
from contree_client.testing import ContreeAsyncClient, ContreeClient

from contree_sdk import ContreeAsyncSession, ContreeSession
from contree_sdk.docker import (
    AsyncBuildContext,
    BuildContext,
    ContreeAsyncDockerBuilder,
    ContreeDockerBuilder,
    DockerfileParser,
    EnvKeyword,
    RunKeyword,
)
from contree_sdk.docker.local_context import LocalContext, MappedFile
from contree_sdk.store import AsyncMemoryStore, SyncMemoryStore
from tests.unit.docker.copy_clients import mock_copy_completion, source_item
from tests.unit.session.factories import mock_completion, operation_response, spawn_response


class CustomEnv(EnvKeyword):
    NAME = "CUSTOMENV"


def make_parser():
    parser = DockerfileParser()
    parser.register(CustomEnv)
    return parser


class CustomContext(BuildContext):
    pass


class CustomAsyncContext(AsyncBuildContext):
    pass


class CustomSession(ContreeSession):
    pass


class CustomAsyncSession(ContreeAsyncSession):
    pass


class CustomBuilder(ContreeDockerBuilder):
    context_class = CustomContext


class CustomAsyncBuilder(ContreeAsyncDockerBuilder):
    context_class = CustomAsyncContext


@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("hook", ["collect", "walk_file"])
@pytest.mark.parametrize("existing", [False, True], ids=["new", "replacement"])
async def test_local_mapping_overrides_survive_build(tmp_path, monkeypatch, asynchronous, hook, existing):
    (tmp_path / "Dockerfile").write_text(
        "FROM base\nARG SOURCE=data\nARG DEST=/requested\nARG OWNER=7:8\nARG MODE=0600\n"
        "COPY --chown=$OWNER --chmod=$MODE $SOURCE $DEST\n"
    )
    (tmp_path / "data").write_bytes(b"original")
    replacement = tmp_path / "replacement"
    replacement.write_bytes(b"custom bytes")
    calls = []
    mapped = MappedFile(str(replacement), "/mapped", 41, 42, 0o640)

    class CollectContext(LocalContext):
        def collect(self, sources, dest, *, uid, gid, mode_override):
            calls.append((sources, dest, uid, gid, mode_override))
            return [mapped]

    class WalkContext(LocalContext):
        def walk_file(self, host_path, dest, sources, uid, gid, mode_override):
            assert host_path == tmp_path / "data"
            calls.append((sources, dest, uid, gid, mode_override))
            return [mapped]

    local = (CollectContext if hook == "collect" else WalkContext).from_dir(tmp_path)

    class MappingBuilder(ContreeDockerBuilder):
        def create_context(self, request):
            context = super().create_context(request)
            context.local = local
            return context

    class MappingAsyncBuilder(ContreeAsyncDockerBuilder):
        async def create_context(self, request):
            context = await super().create_context(request)
            context.local = local
            return context

    uploaded = []

    def receive(content, *, sha256):
        uploaded.append(content.read())
        return FileResponse(uuid="custom-file", sha256=sha256, size=len(uploaded[-1]))

    async def receive_async(content, *, sha256):
        return receive(content, sha256=sha256)

    client = ContreeAsyncClient() if asynchronous else ContreeClient()
    client.mock("resolve_image", "base-image")
    listing = [source_item("mapped", mode=0o640, uid=41, gid=42)] if existing else []
    client.mock("inspect_image_list", DirectoryList(path="/", files=listing))
    client.mock("spawn_instance", spawn_response())
    mock_copy_completion(client, operation_response(), subprocess_count=2)
    monkeypatch.setattr(client, "ensure_file", receive_async if asynchronous else receive)
    if isinstance(client, ContreeAsyncClient):
        assert await MappingAsyncBuilder(client).build(tmp_path) == "img-uuid-1"
    else:
        assert MappingBuilder(client).build(tmp_path) == "img-uuid-1"

    assert calls == [(("data",), "/requested", 7, 8, 0o600)]
    assert uploaded == [b"custom bytes"]
    assert len(client.calls_for("spawn_instance")) == 1
    if existing:
        applied = client.calls_for("apply_instance_file")
        assert len(applied) == 1
        assert applied[0].args[1:] == ("custom-file", "/mapped")
        assert applied[0].kwargs == {"unpack": False, "replace": True}
        owner, mode = client.calls_for("operation_subprocess_create")
        assert owner.kwargs["args"] == ["-h", "41:42", "/mapped"]
        assert mode.kwargs["args"] == ["0640", "/mapped"]
    else:
        files = client.calls_for("spawn_instance")[0].kwargs["files"]
        assert set(files) == {"/mapped"}
        assert (files["/mapped"].uuid, files["/mapped"].uid, files["/mapped"].gid, files["/mapped"].mode) == (
            "custom-file",
            41,
            42,
            "0640",
        )


def test_local_mapping_subclass_can_select_archive_hooks(tmp_path):
    (tmp_path / "Dockerfile").write_text("FROM base\nCOPY data /target\n")
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "file").write_bytes(b"archive bytes")
    archived = []

    class ArchiveContext(LocalContext):
        def collect(self, *args, **kwargs):
            raise AssertionError("flat-file mapping must not run")

        def uses_file_mapping(self):
            return False

        def write_archive(self, source, output, *, mode_override=None):
            archived.append(source)
            return super().write_archive(source, output, mode_override=mode_override)

    class ArchiveBuilder(ContreeDockerBuilder):
        def create_context(self, request):
            context = super().create_context(request)
            context.local = ArchiveContext.from_dir(tmp_path)
            return context

    client = ContreeClient()
    client.mock("resolve_image", "base-image")
    client.mock("inspect_image_list", DirectoryList(path="/", files=[]))
    client.mock("ensure_file", FileResponse(uuid="archive", sha256="a" * 64, size=10240))
    client.mock("spawn_instance", spawn_response())
    mock_copy_completion(client, operation_response())

    assert ArchiveBuilder(client).build(tmp_path) == "img-uuid-1"
    assert archived == ["data"]
    assert client.calls_for("apply_instance_file")[0].kwargs["unpack"] is True


def test_registry_is_local_and_accepts_whitespace():
    parser = make_parser()
    assert parser.parse("CUSTOMENV\tBUILD_MODE=test") == [CustomEnv.parse("BUILD_MODE=test")]
    with pytest.raises(ValueError, match="unknown"):
        DockerfileParser().parse("CUSTOMENV BUILD_MODE=test")


def test_context_session_and_directive_extensions_survive_cache_hits(tmp_path):
    (tmp_path / "Dockerfile").write_text("FROM base\nCUSTOMENV BUILD_MODE=test\nRUN echo hi\n")
    client = ContreeClient()
    client.mock("resolve_image", "base-image")
    client.mock("check_image_archive", True)
    client.mock("spawn_instance", spawn_response())
    mock_completion(client, operation_response())
    store = SyncMemoryStore()
    for _ in range(2):
        builder = CustomBuilder(client, store=store, parser=make_parser(), session_factory=CustomSession)
        assert builder.build(tmp_path, session_id="custom") == "img-uuid-1"
        assert isinstance(builder.ctx, CustomContext)
        assert isinstance(builder.session, CustomSession)
    assert len(client.calls_for("spawn_instance")) == 2
    assert client.calls_for("spawn_instance")[0].kwargs["env"] == {"BUILD_MODE": "test"}


async def test_async_context_session_and_directive_extensions_survive_cache_hits(tmp_path):
    (tmp_path / "Dockerfile").write_text("FROM base\nCUSTOMENV BUILD_MODE=release\nRUN echo hi\n")
    client = ContreeAsyncClient()
    client.mock("resolve_image", "base-image")
    client.mock("check_image_archive", True)
    client.mock("spawn_instance", spawn_response())
    mock_completion(client, operation_response())
    store = AsyncMemoryStore()
    for _ in range(2):
        builder = CustomAsyncBuilder(client, store=store, parser=make_parser(), session_factory=CustomAsyncSession)
        assert await builder.build(tmp_path, session_id="custom") == "img-uuid-1"
        assert isinstance(builder.ctx, CustomAsyncContext)
        assert isinstance(builder.session, CustomAsyncSession)
    assert len(client.calls_for("spawn_instance")) == 2
    assert client.calls_for("spawn_instance")[0].kwargs["env"] == {"BUILD_MODE": "release"}


class NoRunBuilder(ContreeDockerBuilder):
    def execute_directive(self, directive, context):
        if isinstance(directive, RunKeyword):
            raise TypeError("RUN disabled by policy")
        super().execute_directive(directive, context)


class NoRunAsyncBuilder(ContreeAsyncDockerBuilder):
    async def execute_directive(self, directive, context):
        if isinstance(directive, RunKeyword):
            raise TypeError("RUN disabled by policy")
        await super().execute_directive(directive, context)


@pytest.mark.parametrize("next_stage", ["", "FROM base\n"])
def test_final_file_materialization_uses_directive_policy(tmp_path, next_stage):
    (tmp_path / "Dockerfile").write_text("FROM base\nCOPY data /data\n" + next_stage)
    (tmp_path / "data").write_bytes(b"data")
    client = ContreeClient()
    client.mock("resolve_image", "base-image")
    client.mock("check_image_archive", True)
    client.mock("inspect_image_list", DirectoryList(path="/", files=[]))
    client.mock("ensure_file", FileResponse(uuid="file", sha256="a" * 64, size=4))
    with pytest.raises(TypeError, match="RUN disabled by policy"):
        NoRunBuilder(client).build(tmp_path)
    assert client.calls_for("spawn_instance") == []


@pytest.mark.parametrize("next_stage", ["", "FROM base\n"])
async def test_async_final_file_materialization_uses_directive_policy(tmp_path, next_stage):
    (tmp_path / "Dockerfile").write_text("FROM base\nCOPY data /data\n" + next_stage)
    (tmp_path / "data").write_bytes(b"data")
    client = ContreeAsyncClient()
    client.mock("resolve_image", "base-image")
    client.mock("check_image_archive", True)
    client.mock("inspect_image_list", DirectoryList(path="/", files=[]))
    client.mock("ensure_file", FileResponse(uuid="file", sha256="a" * 64, size=4))
    with pytest.raises(TypeError, match="RUN disabled by policy"):
        await NoRunAsyncBuilder(client).build(tmp_path)
    assert client.calls_for("spawn_instance") == []


async def test_async_from_only_build_initializes_custom_session_on_cache_hit_and_miss(tmp_path):
    (tmp_path / "Dockerfile").write_text("FROM base\n")
    client = ContreeAsyncClient()
    client.mock("resolve_image", "base-image")
    client.mock("check_image_archive", True)
    store = AsyncMemoryStore()
    for _ in range(2):
        builder = ContreeAsyncDockerBuilder(client, store=store, session_factory=CustomAsyncSession)
        assert await builder.build(tmp_path, session_id="from-only") == "base-image"
        assert isinstance(builder.session, CustomAsyncSession)
        assert builder.session.ready
    assert client.calls_for("spawn_instance") == []
