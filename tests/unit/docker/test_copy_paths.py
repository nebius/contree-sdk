"""COPY resolves destination components against immutable image directory listings."""

import hashlib
import os
import stat
import tarfile
from dataclasses import replace

import pytest
from contree_client.models import FileResponse

from contree_sdk.docker import ContreeAsyncDockerBuilder, ContreeDockerBuilder
from tests.unit.docker.copy_clients import CopyAsyncClient, CopyClient, mock_image_listings, source_item
from tests.unit.docker.test_live_copy import build


def directory(path):
    return source_item(path, is_dir=True, uid=0, gid=0, mode=0o755)


def symlink(path, target):
    return replace(source_item(path), is_regular=False, is_symlink=True, symlink_to=target)


@pytest.fixture(params=[False, True], ids=["sync", "async"])
def copy_paths(request, tmp_path, monkeypatch):
    client = CopyAsyncClient() if request.param else CopyClient()
    client.mock("check_image_archive", True)
    client.mock("check_file_exists", True)
    client.mock("inspect_image_download_stream", [b"input"])
    client.mock("apply_instance_file", None)

    def upload(content, **kwargs):
        data = content.read()
        client.record_call("ensure_file", (), kwargs)
        return FileResponse(uuid="upload", sha256=hashlib.sha256(data).hexdigest(), size=len(data))

    async def upload_async(content, **kwargs):
        return upload(content, **kwargs)

    monkeypatch.setattr(client, "ensure_file", upload_async if request.param else upload)
    (tmp_path / "input").write_bytes(b"input")
    builder = ContreeAsyncDockerBuilder(client) if isinstance(client, CopyAsyncClient) else ContreeDockerBuilder(client)
    return client, builder


@pytest.mark.parametrize("remote", [False, True], ids=["local", "stage"])
@pytest.mark.parametrize(
    ("destination", "listings", "expected"),
    [
        ("/dest", {"/": [directory("dest")]}, "/dest/input"),
        ("/alias/.", {"/": [symlink("alias", "/dest"), directory("dest")]}, "/dest/input"),
        ("/alias/file", {"/": [symlink("alias", "/real"), directory("real")]}, "/real/file"),
        (
            "/alias/../out",
            {"/": [symlink("alias", "/real/deep"), directory("real")], "/real": [directory("deep")]},
            "/real/out",
        ),
        (
            "/parent/alias/out",
            {
                "/": [symlink("parent", "/real/dir"), directory("real")],
                "/real": [directory("dir"), directory("target")],
                "/real/dir": [symlink("alias", "../target")],
            },
            "/real/target/out",
        ),
    ],
    ids=["existing-directory", "symlink-dot", "symlink-parent", "symlink-before-parent", "relative-symlink"],
)
async def test_copy_destination_resolves_image_paths(
    copy_paths, tmp_path, monkeypatch, remote, destination, listings, expected
):
    client, builder = copy_paths
    listings = {**listings, "/": [source_item("input"), *listings["/"]]}
    mock_image_listings(client, monkeypatch, listings)
    source = "--from=source /input" if remote else "input"
    (tmp_path / "Dockerfile").write_text(f"FROM base\nCOPY {source} {destination}\n")

    assert await build(builder, tmp_path) == "image-op-1"

    files = client.calls_for("spawn_instance")[0].kwargs["files"]
    assert list(files) == [expected]
    assert not client.calls_for("apply_instance_file")
    assert not client.calls_for("operation_subprocess_create")


@pytest.mark.parametrize(
    ("destination", "entries", "message"),
    [
        ("/file/child", [source_item("file")], "not a directory"),
        ("/loop", [symlink("loop", "/loop")], "too many symlinks"),
    ],
)
async def test_invalid_destination_fails_before_upload(
    copy_paths, tmp_path, monkeypatch, destination, entries, message
):
    client, builder = copy_paths
    mock_image_listings(client, monkeypatch, {"/": entries})
    (tmp_path / "Dockerfile").write_text(f"FROM base\nCOPY input {destination}\n")

    with pytest.raises(ValueError, match=message):
        await build(builder, tmp_path)

    assert not client.calls_for("ensure_file")
    assert not client.calls_for("spawn_instance")


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="OS cannot create FIFO files")
async def test_local_copy_rejects_fifo_before_upload(copy_paths, tmp_path, monkeypatch):
    client, builder = copy_paths
    mock_image_listings(client, monkeypatch, {})
    fifo = tmp_path / "pipe"
    os.mkfifo(fifo)
    (tmp_path / "Dockerfile").write_text("FROM base\nCOPY pipe /pipe\n")
    original_open = type(fifo).open

    def checked_open(path, *args, **kwargs):
        assert path != fifo, "COPY must reject a FIFO before opening it"
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(type(fifo), "open", checked_open)
    with pytest.raises(ValueError, match="unsupported file type"):
        await build(builder, tmp_path)

    assert not client.calls_for("ensure_file")
    assert not client.calls_for("spawn_instance")


async def test_local_copy_reapplies_requested_metadata_after_replacement(copy_paths, tmp_path, monkeypatch):
    client, builder = copy_paths
    mock_image_listings(client, monkeypatch, {"/": [source_item("tool", uid=5, gid=6, mode=0o755)]})
    (tmp_path / "Dockerfile").write_text("FROM base\nCOPY --chown=5:6 --chmod=755 input /tool\n")

    assert await build(builder, tmp_path) == "image-op-1"

    (application,) = client.calls_for("apply_instance_file")
    ownership, mode = client.calls_for("operation_subprocess_create")
    assert application.args[2] == "/tool"
    assert ownership.args[1] == "chown"
    assert ownership.kwargs["args"] == ["-h", "5:6", "/tool"]
    assert mode.args[1] == "chmod"
    assert mode.kwargs["args"] == ["0755", "/tool"]
    assert client.calls.index(application) < client.calls.index(ownership) < client.calls.index(mode)


async def test_local_copy_uses_the_same_mode_as_archive(copy_paths, tmp_path, monkeypatch):
    client, builder = copy_paths
    mock_image_listings(client, monkeypatch, {})
    directory = tmp_path / "data"
    directory.mkdir()
    source = directory / "tool"
    source.write_bytes(b"content")
    source.chmod(stat.S_IREAD)
    try:
        (tmp_path / "Dockerfile").write_text("FROM base\nCOPY data/tool /tool\nCOPY data /target\n")
        archive_modes = []
        ensure_file = client.ensure_file

        def upload(content, **kwargs):
            if "sha256" not in kwargs:
                with tarfile.open(fileobj=content) as archive:
                    archive_modes.append(archive.getmember("tool").mode)
                content.seek(0)
            return ensure_file(content, **kwargs)

        monkeypatch.setattr(client, "ensure_file", upload)

        await build(builder, tmp_path)

        files = client.calls_for("spawn_instance")[0].kwargs["files"]
        expected = stat.S_IMODE(source.stat().st_mode)
        assert files["/tool"].mode == f"{expected:04o}"
        assert archive_modes == [expected & 0o777]
    finally:
        source.chmod(stat.S_IREAD | stat.S_IWRITE)
