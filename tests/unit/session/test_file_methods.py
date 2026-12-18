import asyncio
import base64
import inspect
import sys
import tarfile
import tempfile
import threading
from pathlib import Path

import pytest
from contree_client.models import DirectoryList, FileResponse, GrepResult

from contree_sdk import AsyncLazySession, ContreeAsyncSession, ContreeSession, LazySession
from tests.unit.session.lazy_clients import LiveAsyncClient, LiveClient


async def invoke(function, *args, **kwargs):
    result = function(*args, **kwargs)
    return await result if inspect.isawaitable(result) else result


@pytest.fixture(params=["sync", "async", "lazy-sync", "lazy-async"])
async def session_files(request):
    asynchronous = request.param.endswith("async")
    lazy = request.param.startswith("lazy")
    if asynchronous:
        client = LiveAsyncClient()
        base = ContreeAsyncSession(client, image="base")
        session = AsyncLazySession(base) if lazy else base
    else:
        client = LiveClient()
        base = ContreeSession(client, image="base")
        session = LazySession(base) if lazy else base
    for source in ("image", "instance"):
        client.mock(f"inspect_{source}_list", DirectoryList(path="/work", files=[]))
        client.mock(
            f"inspect_{source}_grep",
            GrepResult(path="/work", patterns=["hello"], matches=[], truncated=True),
        )
        client.mock(f"inspect_{source}_download", b"hello\x00\xff")
    try:
        yield session, client, lazy
    finally:
        if isinstance(session, (AsyncLazySession, LazySession)):
            await invoke(session.abort)


async def test_direct_reads_use_saved_image_without_starting_vm(session_files):
    session, client, _ = session_files
    assert (await invoke(session.list_dir)).path == "/work"
    options = {
        "path": ["/work", "/etc"],
        "glob": ["*.txt", "!secret*"],
        "max_count": 2,
        "max_total": 5,
        "case": "smart",
        "before": 1,
        "after": 3,
    }
    result = await invoke(session.grep, ["hello", "world"], **options)
    assert result.truncated is True
    assert await invoke(session.read_file, "/work/message") == b"hello\x00\xff"
    assert client.calls_for("inspect_image_list")[0].args == ("base", "/")
    assert client.calls_for("inspect_image_grep")[0].args == ("base", ["hello", "world"])
    assert client.calls_for("inspect_image_grep")[0].kwargs == options
    assert not client.calls_for("spawn_instance")


@pytest.mark.parametrize("session_files", ["lazy-sync", "lazy-async"], indirect=True)
async def test_direct_files_follow_live_vm_and_saved_snapshot(session_files):
    session, client, _ = session_files
    await invoke(session.write_file, "/work/message", b"hello\x00\xff")
    assert (await invoke(session.list_dir, "/work")).path == "/work"
    assert (await invoke(session.grep, "hello", path="/work")).truncated is True
    assert await invoke(session.read_file, "/work/message") == b"hello\x00\xff"
    for operation in ("list", "grep", "download"):
        assert client.calls_for(f"inspect_instance_{operation}")[0].args[0] == "op-1"
        assert not client.calls_for(f"inspect_image_{operation}")
    assert not client.calls_for("operation_subprocess_kill")
    assert not client.calls_for("get_operation_status")
    assert len(client.calls_for("spawn_instance")) == 1
    stdin = client.calls_for("operation_subprocess_create")[0].kwargs["stdin"]
    assert stdin.encoding == "base64"
    assert base64.b64decode(stdin.value) == b"hello\x00\xff"
    await invoke(session.snapshot, timeout=2)
    await invoke(session.list_dir, "/work")
    await invoke(session.grep, "hello", path="/work")
    await invoke(session.read_file, "/work/message")
    for operation in ("list", "grep", "download"):
        assert client.calls_for(f"inspect_image_{operation}")[0].args[0] == "image-op-1"


@pytest.mark.parametrize(
    ("method", "endpoint", "args"),
    [
        ("list_dir", "list", ("/missing",)),
        ("grep", "grep", ("invalid pattern",)),
        ("read_file", "download", ("/missing",)),
    ],
)
async def test_direct_file_errors_propagate_without_snapshot_fallback(session_files, method, endpoint, args):
    session, client, lazy = session_files
    if lazy:
        await invoke(session.run, "start")
    source = "instance" if lazy else "image"
    failure = OSError("inspection failed")
    client.mocks[f"inspect_{source}_{endpoint}"].clear()
    client.mock(f"inspect_{source}_{endpoint}", None, error=failure)
    with pytest.raises(OSError, match="inspection failed") as caught:
        await invoke(getattr(session, method), *args)
    assert caught.value is failure
    assert not client.calls_for("operation_subprocess_kill")
    if lazy:
        assert not client.calls_for(f"inspect_image_{endpoint}")
        assert session.state.inspecting == 0
        await invoke(session.run, "still usable")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions and symlinks")
@pytest.mark.parametrize("session_files", ["lazy-sync", "lazy-async"], indirect=True)
@pytest.mark.parametrize("fail", [False, True])
async def test_upload_dir_packages_tree_and_releases_resources(session_files, tmp_path, monkeypatch, fail):
    session, client, _ = session_files
    source = tmp_path / "source"
    source.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(source))
    helper = source / "helper.sh"
    helper.write_bytes(b"#!/bin/sh\nexit 0\n")
    helper.chmod(0o755)
    nested = source / "nested"
    nested.mkdir()
    (nested / "link").symlink_to("../helper.sh")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "host-only").touch()
    (source / "external").symlink_to("../outside", target_is_directory=True)
    (source / "empty").mkdir()
    temporary = []

    def ensure_file(stream, **kwargs):
        temporary.append(Path(stream.name))
        with tarfile.open(fileobj=stream) as archive:
            assert archive.getnames() == ["empty", "external", "helper.sh", "nested", "nested/link"]
            external = archive.getmember("external")
            assert external.issym()
            assert external.linkname == "../outside"
            assert archive.getmember("empty").isdir()
            assert archive.getmember("helper.sh").mode == 0o755
            content = archive.extractfile("helper.sh")
            assert content is not None
            assert content.read() == helper.read_bytes()
            link = archive.getmember("nested/link")
            assert link.issym()
            assert link.linkname == "../helper.sh"
        return FileResponse(uuid="archive", sha256="a" * 64, size=1)

    async def ensure_file_async(stream, **kwargs):
        return ensure_file(stream, **kwargs)

    asynchronous = isinstance(session, AsyncLazySession)
    monkeypatch.setattr(client, "ensure_file", ensure_file_async if asynchronous else ensure_file)
    error = OSError("remote apply failed") if fail else None
    client.mock("apply_instance_file", None, error=error)
    if fail:
        with pytest.raises(OSError, match="remote apply failed") as caught:
            await invoke(session.upload_dir, source, "/work")
        assert caught.value is error
    else:
        await invoke(session.upload_dir, source, "/work")
    assert len(temporary) == 1
    assert not temporary[0].parent.exists()
    [application] = client.calls_for("apply_instance_file")
    assert application.args == ("op-1", "archive", "/work")
    assert application.kwargs == {"unpack": True, "replace": True, "merge": True}
    assert not client.calls_for("operation_subprocess_create")
    assert (await invoke(session.snapshot, timeout=2)).image_uuid == "image-op-1"


@pytest.mark.parametrize(
    ("session_files", "cancel"),
    [("lazy-sync", False), ("lazy-async", False), ("lazy-async", True)],
    indirect=["session_files"],
)
@pytest.mark.parametrize("finish", ["snapshot", "close"])
@pytest.mark.parametrize("target", ["/work", "/"], ids=["child", "root"])
async def test_archive_application_delays_saving(session_files, monkeypatch, tmp_path, finish, cancel, target):
    session, client, _ = session_files
    started = threading.Event()
    release = threading.Event()

    def apply(*args, **kwargs):
        started.set()
        assert release.wait(timeout=5)

    async def apply_async(*args, **kwargs):
        await asyncio.to_thread(apply, *args, **kwargs)

    (tmp_path / "helper").write_bytes(b"helper")
    client.mock("ensure_file", FileResponse(uuid="part", sha256="a" * 64, size=6))
    asynchronous = isinstance(session, AsyncLazySession)
    monkeypatch.setattr(client, "apply_instance_file", apply_async if asynchronous else apply)
    upload = session.upload_dir
    pending = upload(tmp_path, target) if asynchronous else asyncio.to_thread(upload, tmp_path, target)
    task = asyncio.create_task(pending)
    cancelled = False
    try:
        assert await asyncio.to_thread(started.wait, 2)
        with pytest.raises(TimeoutError, match="pending"):
            await invoke(getattr(session, finish), timeout=0.01)
        assert not client.calls_for("operation_subprocess_kill")
        if cancel:
            cancelled = task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
            assert not client.calls_for("operation_subprocess_kill")
    finally:
        release.set()
        if cancelled:
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            await task
    await invoke(getattr(session, finish), timeout=2)
    assert len(client.calls_for("operation_subprocess_kill")) == 1
    commands = client.calls_for("operation_subprocess_create")
    assert [call.args for call in commands] == ([("op-1", "chmod")] if target == "/" else [])
