"""Image defaults survive build boundaries without retaining build arguments."""

import asyncio
from dataclasses import replace

import pytest
from contree_client.models import DirectoryList, FileResponse
from contree_client.testing import ContreeAsyncClient, ContreeClient

from contree_sdk import ContreeAsyncSession, ContreeSession
from contree_sdk.docker import AsyncBuildContext, BuildContext, ContreeAsyncDockerBuilder, ContreeDockerBuilder
from contree_sdk.docker.kw_run import MaterializeKeyword
from contree_sdk.exceptions import DockerBuildError
from contree_sdk.execution import RunRequest
from tests.unit.session.factories import mock_completion, operation_response, spawn_response


@pytest.fixture(params=[False, True], ids=["sync", "async"])
def configuration_case(request):
    client = ContreeAsyncClient() if request.param else ContreeClient()
    client.mock("resolve_image", "base-image")
    client.mock("check_image_archive", True)
    client.mock("inspect_image_list", DirectoryList(path="/", files=[]))
    client.mock("cancel_operation", None)
    builder = (
        ContreeAsyncDockerBuilder(client) if isinstance(client, ContreeAsyncClient) else ContreeDockerBuilder(client)
    )
    return client, builder


def queue_operation(client, number, *, image=None, **kwargs):
    uuid = f"op-{number}"
    client.mock("spawn_instance", spawn_response(uuid))
    mock_completion(
        client,
        operation_response(operation_uuid=uuid, result_image_uuid=image or f"image-{number}", **kwargs),
    )


async def build(builder, path, **kwargs):
    if isinstance(builder, ContreeAsyncDockerBuilder):
        return await builder.build(path, **kwargs)
    return await asyncio.to_thread(builder.build, path, **kwargs)


@pytest.mark.parametrize("run", ["echo $BUILD_ONLY", '["echo", "$BUILD_ONLY"]'])
async def test_run_arguments_are_temporary_and_trailing_env_is_saved(configuration_case, tmp_path, run):
    client, builder = configuration_case
    (tmp_path / "Dockerfile").write_text(
        f"FROM base\nARG BUILD_ONLY=secret\nENV SAVED=value\nRUN {run}\nENV FINAL=end\n"
    )
    for number in range(1, 4):
        queue_operation(client, number)

    assert await build(builder, tmp_path) == "image-3"
    before, command, final = client.calls_for("spawn_instance")
    assert before.kwargs["env"] == {"SAVED": "value"}
    assert final.kwargs["env"] == {"SAVED": "value", "FINAL": "end"}
    for materialize in (before, final):
        assert materialize.kwargs["command"] == ":"
        assert materialize.kwargs["preserve_env"] is True
        assert materialize.kwargs["preserve_cwd"] is True
        assert (materialize.kwargs["uid"], materialize.kwargs["gid"]) == (0, 0)
    assert command.kwargs["env"] == {"BUILD_ONLY": "secret", "SAVED": "value"}
    assert command.kwargs["preserve_env"] is False
    assert command.kwargs["preserve_cwd"] is False
    if run.startswith("["):
        assert command.kwargs["command"] == "echo"
        assert command.kwargs["args"] == ["$BUILD_ONLY"]
        assert command.kwargs["shell"] is False
    else:
        assert command.kwargs["command"] == run
        assert command.kwargs["shell"] is True


async def test_each_workdir_materializes_without_a_following_run(configuration_case, tmp_path):
    client, builder = configuration_case
    (tmp_path / "Dockerfile").write_text("FROM base\nWORKDIR /first\nWORKDIR /second\n")
    queue_operation(client, 1)
    queue_operation(client, 2)

    assert await build(builder, tmp_path) == "image-2"
    calls = client.calls_for("spawn_instance")
    assert [call.kwargs["cwd"] for call in calls] == ["/first", "/second"]
    assert all(call.kwargs["preserve_cwd"] for call in calls)


async def test_relative_workdir_uses_image_default_and_explicit_root_overrides_it(configuration_case, tmp_path):
    client, builder = configuration_case
    (tmp_path / "Dockerfile").write_text("FROM base\nWORKDIR child\nWORKDIR /\n")
    queue_operation(client, 1, stdout="/inherited\n")
    queue_operation(client, 2)
    queue_operation(client, 3)

    assert await build(builder, tmp_path) == "image-3"
    probe, child, root = client.calls_for("spawn_instance")
    assert probe.kwargs["command"] == "pwd"
    assert probe.kwargs["disposable"] is True
    assert child.kwargs["image"] == "base-image"
    assert child.kwargs["cwd"] == "/inherited/child"
    assert root.kwargs["cwd"] == "/"


@pytest.mark.parametrize("reference", ["first", "0"])
async def test_from_stage_inherits_environment_and_workdir(configuration_case, tmp_path, reference):
    client, builder = configuration_case
    (tmp_path / "Dockerfile").write_text(
        f"FROM base AS first\nENV SAVED=value\nWORKDIR /work\nFROM {reference}\nWORKDIR child\nRUN echo $SAVED\n"
    )
    for number in range(1, 4):
        queue_operation(client, number)

    assert await build(builder, tmp_path) == "image-3"
    first, child, command = client.calls_for("spawn_instance")
    assert first.kwargs["cwd"] == "/work"
    assert child.kwargs["image"] == "image-1"
    assert child.kwargs["cwd"] == "/work/child"
    assert child.kwargs["env"] == {"SAVED": "value"}
    assert command.kwargs["cwd"] == "/work/child"
    assert command.kwargs["env"] == {"SAVED": "value"}


async def test_external_from_seals_previous_env_and_resets_tracked_defaults(configuration_case, tmp_path):
    client, builder = configuration_case
    (tmp_path / "Dockerfile").write_text("FROM base\nENV OLD=value\nFROM other\nENV NEW=value\n")
    queue_operation(client, 1)
    queue_operation(client, 2)

    assert await build(builder, tmp_path) == "image-2"
    first, second = client.calls_for("spawn_instance")
    assert first.kwargs["env"] == {"OLD": "value"}
    assert second.kwargs["image"] == "base-image"
    assert second.kwargs["env"] == {"NEW": "value"}
    assert second.kwargs["cwd"] is ...


async def test_metadata_cache_hit_does_not_materialize_again(configuration_case, tmp_path):
    client, builder = configuration_case
    (tmp_path / "Dockerfile").write_text("FROM base\nENV SAVED=value\nWORKDIR /work\nENV FINAL=end\n")
    queue_operation(client, 1)
    queue_operation(client, 2)

    assert await build(builder, tmp_path) == "image-2"
    assert await build(builder, tmp_path) == "image-2"
    assert len(client.calls_for("spawn_instance")) == 2


async def test_failed_materialization_is_not_tagged_or_reused(configuration_case, tmp_path):
    client, builder = configuration_case
    (tmp_path / "Dockerfile").write_text("FROM base\nENV SAVED=value\n")
    queue_operation(client, 1, exit_code=7)
    queue_operation(client, 2)
    client.mock("update_image_tag", None)

    with pytest.raises(DockerBuildError):
        await build(builder, tmp_path, tag="result")
    assert not client.calls_for("update_image_tag")
    assert await build(builder, tmp_path, tag="result") == "image-2"
    assert len(client.calls_for("spawn_instance")) == 2
    assert client.calls_for("update_image_tag")[0].args == ("image-2", "result")


async def test_materialization_uses_the_builder_dispatch_hook(configuration_case, tmp_path):
    client, builder = configuration_case
    (tmp_path / "Dockerfile").write_text("FROM base\nENV SAVED=value\n")

    class RejectMaterialize(ContreeDockerBuilder):
        def execute_directive(self, directive, context):
            if directive.NAME == "MATERIALIZE":
                raise ValueError("metadata policy rejected")
            super().execute_directive(directive, context)

    class RejectMaterializeAsync(ContreeAsyncDockerBuilder):
        async def execute_directive(self, directive, context):
            if directive.NAME == "MATERIALIZE":
                raise ValueError("metadata policy rejected")
            await super().execute_directive(directive, context)

    guarded = (
        RejectMaterializeAsync(client) if isinstance(builder, ContreeAsyncDockerBuilder) else RejectMaterialize(client)
    )
    with pytest.raises(ValueError, match="metadata policy rejected"):
        await build(guarded, tmp_path)
    assert not client.calls_for("spawn_instance")


async def test_env_values_use_the_state_before_the_instruction(configuration_case, tmp_path):
    client, builder = configuration_case
    (tmp_path / "Dockerfile").write_text("FROM base\nENV FIRST=old\nENV FIRST=new SECOND=$FIRST\n")
    queue_operation(client, 1)

    assert await build(builder, tmp_path) == "image-1"
    assert client.calls_for("spawn_instance")[0].kwargs["env"] == {"FIRST": "new", "SECOND": "old"}


@pytest.mark.parametrize("value", ['""', "$UNDEFINED"])
async def test_empty_env_is_sent_as_removal(configuration_case, tmp_path, value):
    client, builder = configuration_case
    (tmp_path / "Dockerfile").write_text(f"FROM base\nENV EMPTY={value}\n")

    queue_operation(client, 1)

    assert await build(builder, tmp_path) == "image-1"
    (request,) = client.calls_for("spawn_instance")
    assert request.kwargs["env"] == {"EMPTY": ""}
    assert request.kwargs["preserve_env"] is True


async def test_old_run_cache_without_image_defaults_is_not_reused(configuration_case, tmp_path):
    client, builder = configuration_case
    (tmp_path / "Dockerfile").write_text("FROM base\n")
    await build(builder, tmp_path)
    context = builder.ctx
    context.env = {"SAVED": "value"}
    context.workdir = "/work"
    contribution = 'RUN shell=True parts=["echo hi"]'
    branch = f"layer:{context.chain(contribution)}"
    for number in range(1, 4):
        queue_operation(client, number)
    request = RunRequest(shell="echo hi", env={"SAVED": "value"}, cwd="/work")
    if isinstance(builder, ContreeAsyncDockerBuilder):
        await context.run_operation(request, branch=branch)
    else:
        context.run_operation(request, branch=branch)
    (tmp_path / "Dockerfile").write_text("FROM base\nENV SAVED=value\nWORKDIR /work\nRUN echo hi\n")
    assert await build(builder, tmp_path) == "image-3"
    legacy, materialize, command = client.calls_for("spawn_instance")
    assert legacy.kwargs["preserve_env"] is False
    assert materialize.kwargs["preserve_env"] is True
    assert materialize.kwargs["preserve_cwd"] is True
    assert command.kwargs["image"] == "image-2"


async def test_rejected_materialization_commit_does_not_save_defaults_or_tag(configuration_case, tmp_path):
    client, builder = configuration_case
    (tmp_path / "Dockerfile").write_text("FROM base\nENV SAVED=value\n")
    queue_operation(client, 1)

    class RejectCommit(ContreeSession):
        def commit_result(self, operation, **kwargs):
            return None

    class RejectCommitAsync(ContreeAsyncSession):
        async def commit_result(self, operation, **kwargs):
            return None

    builder.session_factory = RejectCommitAsync if isinstance(builder, ContreeAsyncDockerBuilder) else RejectCommit
    with pytest.raises(DockerBuildError):
        await build(builder, tmp_path, tag="result")
    assert builder.ctx.last_image == "base-image"
    assert builder.ctx.persisted_env == {}
    assert not client.calls_for("update_image_tag")


async def test_stage_defaults_are_not_overwritten_by_another_stage_with_the_same_image(configuration_case, tmp_path):
    client, builder = configuration_case
    (tmp_path / "Dockerfile").write_text(
        "FROM base AS first\nENV FLAG=value\nFROM base AS second\nFROM first\nENV COPIED=$FLAG\n"
    )
    queue_operation(client, 1, image="base-image")
    queue_operation(client, 2)

    assert await build(builder, tmp_path) == "image-2"
    assert client.calls_for("spawn_instance")[-1].kwargs["env"] == {"FLAG": "value", "COPIED": "value"}


async def test_custom_metadata_command_and_directory_probe(configuration_case, tmp_path):
    client, builder = configuration_case
    (tmp_path / "Dockerfile").write_text("FROM base\nWORKDIR child\n")
    queue_operation(client, 1)
    queue_operation(client, 2)

    class CustomMaterialize(MaterializeKeyword):
        def build_request(self, ctx):
            return replace(super().build_request(ctx), shell=None, command="/save-defaults")

    class OtherMaterialize(MaterializeKeyword):
        def build_request(self, ctx):
            return replace(super().build_request(ctx), shell=None, command="/other-save-defaults")

    materializer = CustomMaterialize

    class Context(BuildContext):
        def resolve_workdir(self):
            return self.workdir or "/injected"

    class AsyncContext(AsyncBuildContext):
        async def resolve_workdir(self):
            return self.workdir or "/injected"

    class Builder(ContreeDockerBuilder):
        context_class = Context

        def execute_directive(self, directive, context):
            if isinstance(directive, MaterializeKeyword):
                directive = materializer()
            super().execute_directive(directive, context)

    class AsyncBuilder(ContreeAsyncDockerBuilder):
        context_class = AsyncContext

        async def execute_directive(self, directive, context):
            if isinstance(directive, MaterializeKeyword):
                directive = materializer()
            await super().execute_directive(directive, context)

    selected = AsyncBuilder(client) if isinstance(client, ContreeAsyncClient) else Builder(client)
    assert await build(selected, tmp_path) == "image-1"
    (call,) = client.calls_for("spawn_instance")
    assert call.kwargs["command"] == "/save-defaults"
    assert call.kwargs["shell"] is False
    assert call.kwargs["cwd"] == "/injected/child"
    assert call.kwargs["preserve_cwd"] is True

    materializer = OtherMaterialize
    assert await build(selected, tmp_path) == "image-2"
    assert await build(selected, tmp_path) == "image-2"
    assert [call.kwargs["command"] for call in client.calls_for("spawn_instance")] == [
        "/save-defaults",
        "/other-save-defaults",
    ]


@pytest.mark.parametrize("instruction", ["COPY", "ADD"])
async def test_relative_file_destinations_reuse_inherited_workdir(configuration_case, tmp_path, instruction):
    client, builder = configuration_case
    (tmp_path / "Dockerfile").write_text(f"FROM base\n{instruction} data child\n{instruction} data next\n")
    (tmp_path / "data").write_bytes(b"data")
    client.mock("ensure_file", FileResponse(uuid="file", sha256="a" * 64, size=4))
    client.mock("check_file_exists", True)
    queue_operation(client, 1, stdout="/inherited\n")
    queue_operation(client, 2)
    queue_operation(client, 3)

    assert await build(builder, tmp_path) == "image-3"
    assert await build(builder, tmp_path) == "image-3"
    probe, first, second = client.calls_for("spawn_instance")
    assert probe.kwargs["command"] == "pwd"
    assert probe.kwargs["disposable"] is True
    assert first.kwargs["disposable"] is second.kwargs["disposable"] is False
    assert set(first.kwargs["files"]) == {"/inherited/child"}
    assert set(second.kwargs["files"]) == {"/inherited/next"}
