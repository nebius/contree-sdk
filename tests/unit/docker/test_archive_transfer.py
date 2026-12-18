"""Archive transfers use the public operation lifecycle and retain only completed layers."""

import asyncio
import io
import tarfile
from dataclasses import replace
from threading import Event, get_ident

import pytest
from contree_client.models import DirectoryList, FileResponse

from contree_sdk.docker.archive import ArchiveEntry, ArchiveInfo, StagedArchive, StagedLink
from contree_sdk.docker.context import AsyncBuildContext, BuildContext, PendingFile
from contree_sdk.docker.kw_from import FromKeyword
from contree_sdk.docker.local_context import LocalContext
from contree_sdk.docker.transfer import (
    ArchiveUpload,
    apply_transfers,
    apply_transfers_async,
    archive_parts,
    stage_archive,
    stage_archive_async,
)
from contree_sdk.exceptions import DockerBuildError
from contree_sdk.store import AsyncMemoryStore, SyncMemoryStore
from tests.unit.docker.copy_clients import source_item
from tests.unit.session.lazy_clients import LiveAsyncClient, LiveClient, event


@pytest.fixture(params=[False, True], ids=["sync", "async"])
async def transfer_case(request, tmp_path):
    client = LiveAsyncClient() if request.param else LiveClient()
    client.mock("inspect_image_list", DirectoryList(path="/", files=[]))
    client.mock("check_image_archive", True)
    client.mock("apply_instance_file", None)
    local = LocalContext.from_dir(tmp_path)
    if isinstance(client, LiveAsyncClient):
        context = AsyncBuildContext(client, AsyncMemoryStore(), local, session_id="build")
        await FromKeyword(image_ref="base").execute_async(context)
    else:
        context = BuildContext(client, SyncMemoryStore(), local, session_id="build")
        FromKeyword(image_ref="base").execute(context)
    return client, context


async def apply(context):
    if isinstance(context, AsyncBuildContext):
        await apply_transfers_async(context, branch="layer:archive")
    else:
        await asyncio.to_thread(apply_transfers, context, branch="layer:archive")


def directory_archive():
    return StagedArchive(
        "/dest",
        "archive",
        "a" * 64,
        ArchiveInfo(True, (ArchiveEntry(".", 0, 0, 0o755, False, True), ArchiveEntry("file", 0, 0, 0o644, False))),
    )


async def test_headless_transfer_preserves_only_docker_env_and_commits_after_save(transfer_case):
    client, context = transfer_case
    context.env = {"SAVED": "value"}
    context.workdir = "/work"
    context.declared_args.add("TEMP")
    context.build_args["TEMP"] = "build-only"
    context.archives.append(directory_archive())
    await apply(context)
    (spawn,) = client.calls_for("spawn_instance")
    assert spawn.kwargs["command"] == ""
    assert spawn.kwargs["env"] == {"SAVED": "value"}
    assert spawn.kwargs["cwd"] == "/work"
    assert spawn.kwargs["preserve_env"] is True
    assert spawn.kwargs["preserve_cwd"] is True
    (application,) = client.calls_for("apply_instance_file")
    assert application.args == ("op-1", "archive", "/dest")
    assert application.kwargs == {"unpack": True, "replace": True, "merge": True}
    assert client.calls_for("operation_subprocess_kill")[0].args == ("op-1", 1)
    assert context.last_image == "image-op-1"
    assert len(context.archives) == 1
    assert not client.calls_for("operation_subprocess_create")
    assert len(client.calls_for("follow_operation_events")) == 1


async def test_root_replacement_restores_owner_before_special_mode(transfer_case):
    client, context = transfer_case
    existing = replace(source_item("file", mode=0o4755, uid=0, gid=0), size=3)
    client.mocks["inspect_image_list"].clear()
    client.mock("inspect_image_list", DirectoryList(path="/", files=[existing]))
    context.pending.append(PendingFile("/file", "replacement", "b" * 64, 5, 6, "4755", replace_existing=True))
    await apply(context)
    assert client.calls_for("spawn_instance")[0].kwargs["files"] is ...
    (application,) = client.calls_for("apply_instance_file")
    assert application.args == ("op-1", "replacement", "/file")
    assert application.kwargs == {"unpack": False, "replace": True}
    commands = client.calls_for("operation_subprocess_create")
    assert [call.args[1] for call in commands] == ["chown", "chmod"]
    assert commands[0].kwargs["args"] == ["-h", "5:6", "/file"]
    assert commands[1].kwargs["args"] == ["4755", "/file"]
    assert all(call.kwargs["shell"] is False for call in commands)


async def test_missing_root_file_uses_startup_attachment(transfer_case):
    client, context = transfer_case
    context.pending.append(PendingFile("/new", "file", "b" * 64, 0, 0, "0640", replace_existing=True))
    await apply(context)
    files = client.calls_for("spawn_instance")[0].kwargs["files"]
    assert files["/new"].uuid == "file"
    assert files["/new"].mode == "0640"
    assert not client.calls_for("apply_instance_file")


@pytest.mark.parametrize("failure", ["apply", "metadata", "save"])
async def test_failed_transfer_cancels_without_committing(transfer_case, failure):
    client, context = transfer_case
    initial = context.session.tip_id
    if failure == "metadata":
        context.archives.append(StagedLink("/link", "/file", False, 0, 0))
        client.exit_code = 1
    else:
        context.archives.append(directory_archive())
    if failure == "apply":
        client.mocks["apply_instance_file"].clear()
        client.mock("apply_instance_file", error=OSError("apply failed"))
    elif failure == "save":
        client.wait_error = OSError("save failed")
    with pytest.raises((OSError, DockerBuildError)):
        await apply(context)
    assert context.session.tip_id == initial
    assert client.calls_for("cancel_operation")


async def test_async_cancellation_during_apply_cancels_remote(transfer_case, monkeypatch):
    client, context = transfer_case
    if not isinstance(context, AsyncBuildContext):
        pytest.skip("async cancellation")
    initial = context.session.tip_id
    context.archives.append(directory_archive())
    started = asyncio.Event()

    async def stalled(*args, **kwargs):
        started.set()
        await asyncio.Future()

    monkeypatch.setattr(client, "apply_instance_file", stalled)
    task = asyncio.create_task(apply(context))
    await asyncio.wait_for(started.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert context.session.tip_id == initial
    assert client.calls_for("cancel_operation")


def root_archive():
    buffer = io.BytesIO()
    entries = []
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, kind, target in [
            (".", "dir", ""),
            ("plain", "file", ""),
            ("link", "symlink", "plain"),
            ("dir/hard", "hardlink", "plain"),
            ("dir/chained", "hardlink", "dir/hard"),
        ]:
            member = tarfile.TarInfo(name)
            member.mode = 0o755 if kind == "dir" else 0o644
            member.type = {
                "dir": tarfile.DIRTYPE,
                "file": tarfile.REGTYPE,
                "symlink": tarfile.SYMTYPE,
                "hardlink": tarfile.LNKTYPE,
            }[kind]
            member.linkname = target
            member.size = 4 if kind == "file" else 0
            archive.addfile(member, io.BytesIO(b"data") if kind == "file" else None)
            entries.append(ArchiveEntry(name, 0, 0, member.mode, kind == "symlink", kind == "dir"))
    buffer.seek(0)
    return buffer, ArchiveInfo(True, tuple(entries))


async def test_root_split_preserves_files_and_cross_tree_links(transfer_case, monkeypatch):
    client, context = transfer_case
    uploaded = []
    buffers = []

    def archive_buffer():
        buffer = io.BytesIO()
        buffers.append(buffer)
        return buffer

    def upload(content, **kwargs):
        uploaded.append(content.read())
        return FileResponse(uuid=f"file-{len(uploaded)}", sha256=str(len(uploaded)) * 64, size=len(uploaded[-1]))

    async def upload_async(content, **kwargs):
        return upload(content, **kwargs)

    monkeypatch.setattr(client, "ensure_file", upload_async if isinstance(context, AsyncBuildContext) else upload)
    monkeypatch.setattr(context, "create_archive_buffer", archive_buffer)
    content, info = root_archive()
    if isinstance(context, AsyncBuildContext):
        await stage_archive_async(context, content, info, "/", None)
    else:
        stage_archive(context, content, info, "/", None)
    assert uploaded[0] == b"data"
    assert context.pending[0].instance_path == "/plain"
    assert context.pending[0].replace_existing
    archive, symbolic, hard, chained = context.archives
    assert isinstance(archive, StagedArchive)
    assert archive.path == "/dir"
    assert archive.preserve_root is False
    assert symbolic == StagedLink("/link", "plain", True, 0, 0)
    assert hard == StagedLink("/dir/hard", "/plain", False, 0, 0, 0o644)
    assert chained == StagedLink("/dir/chained", "/dir/hard", False, 0, 0, 0o644)
    with tarfile.open(fileobj=io.BytesIO(uploaded[1])) as result:
        assert result.getnames() == ["."]
    assert len(buffers) == 2
    assert all(buffer.closed for buffer in buffers)
    assert not content.closed


def test_root_split_rejects_missing_metadata_before_next_upload():
    content = io.BytesIO()
    with tarfile.open(fileobj=content, mode="w") as archive:
        archive.addfile(tarfile.TarInfo("dir/helper"))
        archive.addfile(tarfile.TarInfo("plain"))
    content.seek(0)
    info = ArchiveInfo(True, (ArchiveEntry("plain", 0, 0, 0o644, False),))
    with pytest.raises(KeyError, match="dir/helper"):
        next(archive_parts(content, info, "/", None))


def test_root_split_keeps_repeated_deferred_links_in_archive_order():
    content = io.BytesIO()
    entries = []
    with tarfile.open(fileobj=content, mode="w") as archive:
        for name, target in [
            ("first", ""),
            ("second", ""),
            ("dir/link", "first"),
            ("dir/earlier", "dir/link"),
            ("dir/link", "second"),
        ]:
            member = tarfile.TarInfo(name)
            if target:
                member.type = tarfile.LNKTYPE
                member.linkname = target
            archive.addfile(member)
            entries.append(ArchiveEntry(name, 0, 0, 0o644, False))
    content.seek(0)
    parts = archive_parts(content, ArchiveInfo(True, tuple(entries)), "/", None)
    links = [(part.path, part.target) for part in parts if isinstance(part, StagedLink)]
    assert links == [("/dir/link", "/first"), ("/dir/earlier", "/dir/link"), ("/dir/link", "/second")]


async def test_async_root_split_joins_worker_before_cancelling(tmp_path, monkeypatch):
    client = LiveAsyncClient()
    client.mock("ensure_file", FileResponse(uuid="plain", sha256="a" * 64, size=4))
    context = AsyncBuildContext(client, AsyncMemoryStore(), LocalContext.from_dir(tmp_path), session_id="build")
    loop = asyncio.get_running_loop()
    loop_thread = get_ident()
    started = asyncio.Event()
    release = Event()
    buffers = []
    worker_threads = []

    def archive_buffer():
        buffer = io.BytesIO()
        buffers.append(buffer)
        worker_threads.append(get_ident())
        if len(buffers) == 2:
            loop.call_soon_threadsafe(started.set)
            assert release.wait(timeout=5)
        return buffer

    monkeypatch.setattr(context, "create_archive_buffer", archive_buffer)
    content, info = root_archive()
    task = asyncio.create_task(stage_archive_async(context, content, info, "/", None))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        assert all(thread != loop_thread for thread in worker_threads)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        assert all(not buffer.closed for buffer in buffers)
    finally:
        release.set()
        if not task.done():
            task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert len(buffers) == 2
    assert all(buffer.closed for buffer in buffers)
    assert not content.closed
    assert len(client.calls_for("ensure_file")) == 1


def test_outgoing_archive_limit_counts_root_header():
    entries = tuple(ArchiveEntry(str(index), 0, 0, 0o644, False) for index in range(10_001))
    with pytest.raises(ValueError, match="including the directory root header"):
        list(archive_parts(io.BytesIO(), ArchiveInfo(True, entries), "/dest", None))


async def test_direct_staged_archive_limit_rejects_before_cache_lookup_or_spawn(transfer_case):
    client, context = transfer_case
    entries = tuple(ArchiveEntry(str(index), 0, 0, 0o644, False) for index in range(10_001))
    archive = replace(directory_archive(), info=ArchiveInfo(True, entries))
    context.archives.append(archive)
    with pytest.raises(ValueError, match="guest limit is 10000"):
        archive.cache_repr()
    with pytest.raises(ValueError, match="guest limit is 10000"):
        await apply(context)
    assert not client.calls_for("spawn_instance")
    assert not client.calls_for("apply_instance_file")
    assert context.last_image == "base"


def test_split_streams_close_after_generator_close():
    content, info = root_archive()
    parts = archive_parts(content, info, "/", None)
    first = next(parts)
    assert isinstance(first, ArchiveUpload)
    assert first.content.read() == b"data"
    parts.close()
    assert first.content.closed
    assert not content.closed


async def test_spawn_without_lifecycle_is_not_ready(transfer_case, monkeypatch):
    client, context = transfer_case
    context.archives.append(directory_archive())

    def stopped(operation_id, **kwargs):
        yield event("spawn")
        yield event("completion")

    async def stopped_async(operation_id, **kwargs):
        for item in stopped(operation_id, **kwargs):
            yield item

    monkeypatch.setattr(
        client, "follow_operation_events", stopped_async if isinstance(context, AsyncBuildContext) else stopped
    )
    with pytest.raises(DockerBuildError, match="lifecycle readiness"):
        await apply(context)
    assert not client.calls_for("apply_instance_file")
    assert client.calls_for("cancel_operation")
    assert context.last_image == "base"


async def test_async_apply_uses_shared_operation_deadline(transfer_case, monkeypatch):
    client, context = transfer_case
    if not isinstance(context, AsyncBuildContext):
        pytest.skip("async timeout")
    context.timeout = 1
    context.archives.append(directory_archive())

    async def stalled(*args, **kwargs):
        await asyncio.Future()

    monkeypatch.setattr(client, "apply_instance_file", stalled)
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(apply(context), 2)
    assert context.last_image == "base"
    assert client.calls_for("cancel_operation")
