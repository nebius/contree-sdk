import asyncio
import io
import stat
import tarfile
from collections.abc import AsyncIterator

import pytest
from contree_client.models import DirectoryList, FileResponse
from contree_client.testing import ContreeAsyncClient

from contree_sdk.docker import ContreeAsyncDockerBuilder
from contree_sdk.exceptions import DockerBuildError
from contree_sdk.store import AsyncMemoryStore, AsyncSQLiteStore
from tests.unit.docker.copy_clients import mock_copy_completion, source_item
from tests.unit.session.factories import mock_completion, operation_response, spawn_response


@pytest.fixture
def client() -> ContreeAsyncClient:
    client = ContreeAsyncClient()
    client.mock("resolve_image", "img-uuid-0")
    client.mock("check_image_archive", True)
    client.mock("inspect_image_list", DirectoryList(path="/", files=[]))
    client.mock("check_file_exists", True)
    return client


def write_dockerfile(tmp_path, text: str) -> None:
    (tmp_path / "Dockerfile").write_text(text)


async def test_simple_build(tmp_path, client: ContreeAsyncClient):
    write_dockerfile(tmp_path, "FROM tag:python:3.11\nRUN echo hi\n")
    client.mock("spawn_instance", spawn_response())
    mock_completion(client, operation_response(result_image_uuid="img-uuid-1", exit_code=0))

    builder = ContreeAsyncDockerBuilder(client, store=AsyncMemoryStore())
    image = await builder.build(tmp_path, session_id="sess")

    assert image == "img-uuid-1"
    assert len(client.calls_for("spawn_instance")) == 1
    assert builder.session is not None
    entries, _ = await builder.session.history()
    assert [entry.kind for entry in entries] == ["use", "run"]


async def test_missing_from_raises(tmp_path, client: ContreeAsyncClient):
    write_dockerfile(tmp_path, "RUN echo hi\n")
    builder = ContreeAsyncDockerBuilder(client, store=AsyncMemoryStore())
    with pytest.raises(ValueError, match="FROM"):
        await builder.build(tmp_path, session_id="sess")


async def test_run_nonzero_exit_raises_docker_build_error(tmp_path, client: ContreeAsyncClient):
    write_dockerfile(tmp_path, "FROM tag:python:3.11\nRUN false\n")
    client.mock("spawn_instance", spawn_response())
    mock_completion(client, operation_response(exit_code=1, stdout="", stderr="boom"))

    builder = ContreeAsyncDockerBuilder(client, store=AsyncMemoryStore())
    with pytest.raises(DockerBuildError, match="boom"):
        await builder.build(tmp_path, session_id="sess")


async def test_tag_applied_on_success(tmp_path, client: ContreeAsyncClient):
    write_dockerfile(tmp_path, "FROM tag:python:3.11\nRUN echo hi\n")
    client.mock("spawn_instance", spawn_response())
    mock_completion(client, operation_response(result_image_uuid="img-uuid-1", exit_code=0))
    client.mock("update_image_tag", None)

    builder = ContreeAsyncDockerBuilder(client, store=AsyncMemoryStore())
    await builder.build(tmp_path, session_id="sess", tag="myapp:latest")

    calls = client.calls_for("update_image_tag")
    assert len(calls) == 1
    assert calls[0].args == ("img-uuid-1", "myapp:latest")


class TestCache:
    async def test_rebuilt_parent_does_not_reuse_old_child(self, tmp_path, client):
        full = "FROM tag:python:3.11\nRUN echo A\nRUN echo B\n"
        write_dockerfile(tmp_path, full)
        for index, image in enumerate(("a-old", "b-old", "a-new", "b-new"), start=1):
            operation = f"op-{index}"
            client.mock("spawn_instance", spawn_response(operation))
            mock_completion(client, operation_response(operation_uuid=operation, result_image_uuid=image))

        store = AsyncMemoryStore()
        first = await ContreeAsyncDockerBuilder(client, store=store).build(tmp_path, session_id="sess")
        assert first == "b-old"

        write_dockerfile(tmp_path, "FROM tag:python:3.11\nRUN echo A\n")
        rebuilt = await ContreeAsyncDockerBuilder(client, store=store).build(tmp_path, session_id="sess", no_cache=True)
        assert rebuilt == "a-new"

        write_dockerfile(tmp_path, full)
        events = []
        final = await ContreeAsyncDockerBuilder(client, store=store).build(
            tmp_path, session_id="sess", on_step=events.append
        )
        assert final == "b-new"
        assert [event.cache_hit for event in events] == [True, True, False]
        spawns = client.calls_for("spawn_instance")
        assert len(spawns) == 4
        assert spawns[-1].kwargs["image"] == "a-new"

    async def test_second_identical_build_is_full_cache_hit(self, tmp_path, client: ContreeAsyncClient):
        write_dockerfile(tmp_path, "FROM tag:python:3.11\nRUN echo hi\n")
        client.mock("spawn_instance", spawn_response())
        mock_completion(client, operation_response(result_image_uuid="img-uuid-1", exit_code=0))

        store = AsyncMemoryStore()
        image1 = await ContreeAsyncDockerBuilder(client, store=store).build(tmp_path, session_id="sess")
        image2 = await ContreeAsyncDockerBuilder(client, store=store).build(tmp_path, session_id="sess")

        assert image1 == image2
        assert len(client.calls_for("spawn_instance")) == 1

    async def test_no_cache_forces_rebuild(self, tmp_path, client: ContreeAsyncClient):
        write_dockerfile(tmp_path, "FROM tag:python:3.11\nRUN echo hi\n")
        client.mock("spawn_instance", spawn_response("op-1"))
        client.mock("spawn_instance", spawn_response("op-2"))
        mock_completion(client, operation_response(operation_uuid="op-1", result_image_uuid="img-1", exit_code=0))
        mock_completion(client, operation_response(operation_uuid="op-2", result_image_uuid="img-2", exit_code=0))

        store = AsyncMemoryStore()
        await ContreeAsyncDockerBuilder(client, store=store).build(tmp_path, session_id="sess")
        await ContreeAsyncDockerBuilder(client, store=store).build(tmp_path, session_id="sess", no_cache=True)

        assert len(client.calls_for("spawn_instance")) == 2

    async def test_failed_run_is_not_cached(self, tmp_path, client: ContreeAsyncClient):
        # a RUN that fails still commits an image (the container ran, just exited nonzero) -
        # a later identical build must re-run it, not silently reuse the failed layer
        write_dockerfile(tmp_path, "FROM tag:python:3.11\nRUN maybe-flaky\n")
        client.mock("spawn_instance", spawn_response("op-1"))
        client.mock("spawn_instance", spawn_response("op-2"))
        mock_completion(
            client,
            operation_response(operation_uuid="op-1", result_image_uuid="img-failed", exit_code=1, stderr="boom"),
        )
        mock_completion(client, operation_response(operation_uuid="op-2", result_image_uuid="img-ok", exit_code=0))

        store = AsyncMemoryStore()
        with pytest.raises(DockerBuildError):
            await ContreeAsyncDockerBuilder(client, store=store).build(tmp_path, session_id="sess")

        image = await ContreeAsyncDockerBuilder(client, store=store).build(tmp_path, session_id="sess")

        assert image == "img-ok"
        assert len(client.calls_for("spawn_instance")) == 2


class TestOnStep:
    async def test_on_step_reports_cache_hit_across_rebuild(self, tmp_path, client: ContreeAsyncClient):
        write_dockerfile(tmp_path, "FROM tag:python:3.11\nRUN echo hi\n")
        client.mock("spawn_instance", spawn_response())
        mock_completion(client, operation_response(result_image_uuid="img-uuid-1", exit_code=0))

        store = AsyncMemoryStore()
        first_events = []
        await ContreeAsyncDockerBuilder(client, store=store).build(
            tmp_path, session_id="sess", on_step=first_events.append
        )
        assert [event.cache_hit for event in first_events] == [False, False]
        assert first_events[0].keyword.startswith("FROM")
        assert first_events[1].image_before == first_events[0].image_after
        assert first_events[1].image_after == "img-uuid-1"
        assert all(event.error is None for event in first_events)

        second_events = []
        await ContreeAsyncDockerBuilder(client, store=store).build(
            tmp_path, session_id="sess", on_step=second_events.append
        )
        assert [event.cache_hit for event in second_events] == [True, True]

    async def test_on_step_accepts_an_async_callback(self, tmp_path, client: ContreeAsyncClient):
        write_dockerfile(tmp_path, "FROM tag:python:3.11\nRUN echo hi\n")
        client.mock("spawn_instance", spawn_response())
        mock_completion(client, operation_response(result_image_uuid="img-uuid-1", exit_code=0))

        events = []

        async def on_step(event):
            events.append(event)

        await ContreeAsyncDockerBuilder(client, store=AsyncMemoryStore()).build(
            tmp_path, session_id="sess", on_step=on_step
        )
        assert len(events) == 2

    async def test_on_step_reports_error_and_reraises(self, tmp_path, client: ContreeAsyncClient):
        write_dockerfile(tmp_path, "FROM tag:python:3.11\nRUN boom\n")
        client.mock("spawn_instance", spawn_response())
        mock_completion(client, operation_response(result_image_uuid="img-failed", exit_code=1, stderr="boom"))

        events = []
        with pytest.raises(DockerBuildError):
            await ContreeAsyncDockerBuilder(client, store=AsyncMemoryStore()).build(
                tmp_path, session_id="sess", on_step=events.append
            )

        assert len(events) == 2
        assert events[1].error is not None
        assert events[1].image_after is None


class TestCopy:
    async def test_local_file_rides_next_run(self, tmp_path, client: ContreeAsyncClient):
        (tmp_path / "app.py").write_text("print(1)\n")
        write_dockerfile(tmp_path, "FROM tag:python:3.11\nCOPY app.py /app.py\nRUN echo hi\n")
        client.mock("ensure_file", FileResponse(uuid="file-uuid-1", sha256="deadbeef", size=10))
        client.mock("spawn_instance", spawn_response())
        mock_completion(client, operation_response(result_image_uuid="img-uuid-1", exit_code=0))

        builder = ContreeAsyncDockerBuilder(client, store=AsyncMemoryStore())
        await builder.build(tmp_path, session_id="sess")

        assert len(client.calls_for("spawn_instance")) == 1
        call = client.calls_for("spawn_instance")[0]
        files = call.kwargs["files"]
        assert files["/app.py"].uuid == "file-uuid-1"
        expected_mode = stat.S_IMODE((tmp_path / "app.py").stat().st_mode)
        assert files["/app.py"].mode == f"{expected_mode:04o}"


class TestMultistage:
    async def test_copy_from_alias(self, tmp_path):
        client = ContreeAsyncClient()
        write_dockerfile(
            tmp_path,
            "FROM tag:builder AS builder\nRUN echo build\n"
            "FROM tag:runtime\nCOPY --from=builder /out /out\nRUN echo done\n",
        )
        client.mock("resolve_image", "img-uuid-builder")
        client.mock("check_image_archive", True)
        client.mock("resolve_image", "img-uuid-runtime")
        client.mock("check_image_archive", True)
        client.mock("spawn_instance", spawn_response("op-1"))
        client.mock("spawn_instance", spawn_response("op-2"))
        mock_completion(client, operation_response(operation_uuid="op-1", result_image_uuid="img-build", exit_code=0))
        mock_copy_completion(
            client, operation_response(operation_uuid="op-2", result_image_uuid="img-copy", exit_code=143)
        )
        client.mock("spawn_instance", spawn_response("op-3"))
        mock_completion(client, operation_response(operation_uuid="op-3", result_image_uuid="img-final", exit_code=0))

        client.mock("inspect_image_list", DirectoryList(path="/", files=[source_item("out", is_dir=True)]))
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            data = b"binary"
            info = tarfile.TarInfo(name="out")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        buf.seek(0)
        client.mock("inspect_image_archive", [buf.read()])
        client.mock("ensure_file", FileResponse(uuid="tar-uuid", sha256="tarsha", size=6))

        builder = ContreeAsyncDockerBuilder(client, store=AsyncMemoryStore())
        image = await builder.build(tmp_path, session_id="sess-multi")

        assert image == "img-final"
        # "echo build", the COPY --from live transfer, and "echo done"
        assert len(client.calls_for("spawn_instance")) == 3


class TestAddUrl:
    async def test_etag_dedup_when_server_ignores_conditional_get(self, tmp_path, client: ContreeAsyncClient):
        # server always answers 200 with a stable ETag (never honors If-None-Match) -
        # fetch_url_async must still dedup the *upload* via the post-fetch ETag comparison
        write_dockerfile(tmp_path, "FROM tag:python:3.11\nADD https://example.com/f.txt /f.txt\nRUN echo hi\n")
        client.mock("ensure_file", FileResponse(uuid="url-file-uuid", sha256="urlsha", size=11))
        client.mock("spawn_instance", spawn_response())
        mock_completion(client, operation_response(result_image_uuid="img-uuid-1", exit_code=0))

        calls = {"n": 0}

        async def body() -> AsyncIterator[bytes]:
            yield b"hello world"

        async def fake_http_fetch_async(url, method, headers):
            calls["n"] += 1
            return 200, [("ETag", "abc123")], body()

        store = AsyncMemoryStore()
        await ContreeAsyncDockerBuilder(client, store=store, http_fetch_async=fake_http_fetch_async).build(
            tmp_path, session_id="sess-add"
        )
        assert calls["n"] == 1
        assert len(client.calls_for("ensure_file")) == 1

        await ContreeAsyncDockerBuilder(client, store=store, http_fetch_async=fake_http_fetch_async).build(
            tmp_path, session_id="sess-add", no_cache=True
        )
        assert calls["n"] == 2
        # ETag cache hit: no additional ensure_file call for the URL body
        assert len(client.calls_for("ensure_file")) == 1

    async def test_conditional_get_sends_cached_etag_and_short_circuits_on_304(
        self, tmp_path, client: ContreeAsyncClient
    ):
        write_dockerfile(tmp_path, "FROM tag:python:3.11\nADD https://example.com/f.txt /f.txt\nRUN echo hi\n")
        client.mock("ensure_file", FileResponse(uuid="url-file-uuid", sha256="urlsha", size=11))
        client.mock("spawn_instance", spawn_response())
        mock_completion(client, operation_response(result_image_uuid="img-uuid-1", exit_code=0))

        requests = []

        async def empty_body() -> AsyncIterator[bytes]:
            return
            yield b""

        async def body() -> AsyncIterator[bytes]:
            yield b"hello world"

        async def fake_http_fetch_async(url, method, headers):
            header_map = dict(headers)
            requests.append(header_map)
            if header_map.get("If-None-Match") == "abc123":
                return 304, [], empty_body()
            return 200, [("ETag", "abc123")], body()

        store = AsyncMemoryStore()
        await ContreeAsyncDockerBuilder(client, store=store, http_fetch_async=fake_http_fetch_async).build(
            tmp_path, session_id="sess-add"
        )
        assert len(requests) == 1
        assert "If-None-Match" not in requests[0]
        assert len(client.calls_for("ensure_file")) == 1

        await ContreeAsyncDockerBuilder(client, store=store, http_fetch_async=fake_http_fetch_async).build(
            tmp_path, session_id="sess-add", no_cache=True
        )
        assert len(requests) == 2
        assert requests[1]["If-None-Match"] == "abc123"
        # 304 short-circuit: no additional ensure_file call for the URL body
        assert len(client.calls_for("ensure_file")) == 1


class TestEnvWorkdirUser:
    async def test_env_workdir_user_thread_into_run(self, tmp_path, client: ContreeAsyncClient):
        write_dockerfile(tmp_path, "FROM tag:python:3.11\nENV FOO=bar\nWORKDIR /app\nUSER 1000\nRUN echo hi\n")
        client.mock("spawn_instance", spawn_response())
        mock_completion(client, operation_response(result_image_uuid="img-uuid-1", exit_code=0))

        builder = ContreeAsyncDockerBuilder(client, store=AsyncMemoryStore())
        await builder.build(tmp_path, session_id="sess")

        call = client.calls_for("spawn_instance")[-1]
        assert call.kwargs["command"] == "su -s /bin/sh -c 'echo hi' 1000"
        assert call.kwargs["env"] == {"FOO": "bar"}
        assert call.kwargs["cwd"] == "/app"


class TestRunSubstitution:
    async def test_run_does_not_pre_expand_local_shell_variables(self, tmp_path, client: ContreeAsyncClient):
        # RUN is not one of Docker's ${VAR}-substituted instructions - $x here is a local
        # shell variable, not a declared ARG/ENV, and must reach the remote shell untouched
        write_dockerfile(tmp_path, 'FROM tag:python:3.11\nRUN x=hello; echo "$x"\n')
        client.mock("spawn_instance", spawn_response())
        mock_completion(client, operation_response(result_image_uuid="img-uuid-1", exit_code=0))

        builder = ContreeAsyncDockerBuilder(client, store=AsyncMemoryStore())
        await builder.build(tmp_path, session_id="sess")

        call = client.calls_for("spawn_instance")[0]
        assert call.kwargs["command"] == 'x=hello; echo "$x"'

    async def test_declared_arg_reaches_run_env_without_promotion(self, tmp_path, client: ContreeAsyncClient):
        # VERSION is a declared ARG, never promoted via ENV - Docker still exposes it to
        # this RUN's process environment, so the remote shell (not us) expands $VERSION
        write_dockerfile(tmp_path, "FROM tag:python:3.11\nARG VERSION=1.0\nRUN echo $VERSION\n")
        client.mock("spawn_instance", spawn_response())
        mock_completion(client, operation_response(result_image_uuid="img-uuid-1", exit_code=0))

        builder = ContreeAsyncDockerBuilder(client, store=AsyncMemoryStore())
        await builder.build(tmp_path, session_id="sess", build_args={"VERSION": "2.0"})

        call = client.calls_for("spawn_instance")[0]
        assert call.kwargs["command"] == "echo $VERSION"
        assert call.kwargs["env"] == {"VERSION": "2.0"}

    async def test_env_takes_priority_over_arg_of_same_name(self, tmp_path, client: ContreeAsyncClient):
        write_dockerfile(tmp_path, "FROM tag:python:3.11\nARG FOO=arg-value\nENV FOO=env-value\nRUN echo $FOO\n")
        client.mock("spawn_instance", spawn_response())
        mock_completion(client, operation_response(result_image_uuid="img-uuid-1", exit_code=0))

        builder = ContreeAsyncDockerBuilder(client, store=AsyncMemoryStore())
        await builder.build(tmp_path, session_id="sess")

        call = client.calls_for("spawn_instance")[0]
        assert call.kwargs["env"] == {"FOO": "env-value"}


class TestArgCacheBusting:
    async def test_same_build_args_is_cache_hit(self, tmp_path, client: ContreeAsyncClient):
        write_dockerfile(tmp_path, "FROM tag:python:3.11\nARG VERSION=3.11\nRUN echo hi\n")
        client.mock("spawn_instance", spawn_response())
        mock_completion(client, operation_response(result_image_uuid="img-uuid-1", exit_code=0))

        store = AsyncMemoryStore()
        await ContreeAsyncDockerBuilder(client, store=store).build(
            tmp_path, session_id="sess", build_args={"VERSION": "3.11"}
        )
        await ContreeAsyncDockerBuilder(client, store=store).build(
            tmp_path, session_id="sess", build_args={"VERSION": "3.11"}
        )

        assert len(client.calls_for("spawn_instance")) == 1

    async def test_different_build_args_is_cache_miss(self, tmp_path, client: ContreeAsyncClient):
        # RUN's own text never references ${VERSION} - only the ARG's *value* differs,
        # proving the chain hash is sensitive to declared-arg state, not just command text
        write_dockerfile(tmp_path, "FROM tag:python:3.11\nARG VERSION=3.11\nRUN echo hi\n")
        client.mock("spawn_instance", spawn_response("op-1"))
        client.mock("spawn_instance", spawn_response("op-2"))
        mock_completion(client, operation_response(operation_uuid="op-1", result_image_uuid="img-1", exit_code=0))
        mock_completion(client, operation_response(operation_uuid="op-2", result_image_uuid="img-2", exit_code=0))

        store = AsyncMemoryStore()
        await ContreeAsyncDockerBuilder(client, store=store).build(
            tmp_path, session_id="sess", build_args={"VERSION": "3.11"}
        )
        await ContreeAsyncDockerBuilder(client, store=store).build(
            tmp_path, session_id="sess", build_args={"VERSION": "3.12"}
        )

        assert len(client.calls_for("spawn_instance")) == 2


class TestSqlitePersistence:
    async def test_cache_hit_across_fresh_store_and_cache_instances(self, tmp_path, client: ContreeAsyncClient):
        (tmp_path / "app.py").write_text("print(1)\n")
        write_dockerfile(tmp_path, "FROM tag:python:3.11\nCOPY app.py /app.py\nRUN echo hi\n")
        client.mock("ensure_file", FileResponse(uuid="file-uuid-1", sha256="deadbeef", size=10))
        client.mock("spawn_instance", spawn_response())
        mock_completion(client, operation_response(result_image_uuid="img-uuid-1", exit_code=0))

        store_path = tmp_path / "store.db"

        store1 = AsyncSQLiteStore(store_path)
        await ContreeAsyncDockerBuilder(client, store=store1).build(tmp_path, session_id="sess")
        await store1.close()

        store2 = AsyncSQLiteStore(store_path)
        await ContreeAsyncDockerBuilder(client, store=store2).build(tmp_path, session_id="sess")
        await store2.close()

        assert len(client.calls_for("spawn_instance")) == 1
        assert len(client.calls_for("ensure_file")) == 1


async def test_concurrent_cache_misses_preserve_both_results(tmp_path, monkeypatch):
    clients = [ContreeAsyncClient(), ContreeAsyncClient()]
    for index, client in enumerate(clients):
        client.mock("resolve_image", "base")
        client.mock("check_image_archive", True)
        client.mock("spawn_instance", spawn_response(f"op-{index}"))
        mock_completion(client, operation_response(operation_uuid=f"op-{index}", result_image_uuid=f"image-{index}"))
    async with AsyncSQLiteStore(tmp_path / "shared.db") as first, AsyncSQLiteStore(tmp_path / "shared.db") as second:
        write_dockerfile(tmp_path, "FROM tag:python:3.11\n")
        await ContreeAsyncDockerBuilder(clients[0], store=first).build(tmp_path, session_id="shared")
        parent = (await first.list_nodes("shared", kind="use")).items[0].id
        write_dockerfile(tmp_path, "FROM tag:python:3.11\nRUN echo work\n")
        ready = asyncio.Event()
        waiting = 0

        def synchronize(store):
            append = store.append

            async def save(session_id, node):
                nonlocal waiting
                if node.kind == "run":
                    waiting += 1
                    if waiting == 2:
                        ready.set()
                    await asyncio.wait_for(ready.wait(), timeout=10)
                await append(session_id, node)

            monkeypatch.setattr(store, "append", save)

        synchronize(first)
        synchronize(second)
        builders = [
            ContreeAsyncDockerBuilder(clients[0], store=first),
            ContreeAsyncDockerBuilder(clients[1], store=second),
        ]
        images = await asyncio.gather(*(builder.build(tmp_path, session_id="shared") for builder in builders))
        assert set(images) == {"image-0", "image-1"}
        nodes = (await first.list_children("shared", parent, kind="run")).items
        assert {node.data["image_uuid"] for node in nodes} == set(images)
        hashes = []
        for node in nodes:
            user = node.data["user"]
            assert isinstance(user, dict)
            hashes.append(user["docker_hash"])
        assert hashes[0] == hashes[1]
        reused = await builders[0].build(tmp_path, session_id="shared")
        assert reused in images
        assert sum(len(client.calls_for("spawn_instance")) for client in clients) == 2
