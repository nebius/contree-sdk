"""COPY metadata commands preserve destination roots and new-directory ownership."""

import asyncio

import pytest
from contree_client.exceptions import NotFoundError
from contree_client.models import DirectoryList

from contree_sdk.docker import ContreeAsyncDockerBuilder, ContreeDockerBuilder
from contree_sdk.docker.archive import ArchiveEntry, ArchiveInfo
from contree_sdk.docker.context import AsyncBuildContext, BuildRequest
from contree_sdk.docker.kw_from import FromKeyword
from contree_sdk.docker.metadata import (
    METADATA_BATCH_BYTES,
    METADATA_BATCH_PATHS,
    metadata_batches,
    restore_metadata,
    restore_metadata_async,
)
from contree_sdk.docker.transfer import StagedArchive
from tests.unit.docker.copy_clients import CopyAsyncClient, CopyClient, source_item


@pytest.fixture(params=[False, True], ids=["sync", "async"])
async def metadata_case(request, tmp_path):
    client = CopyAsyncClient() if request.param else CopyClient()
    client.mock("check_image_archive", True)
    build_request = BuildRequest(context_dir=tmp_path, dockerfile_path=tmp_path / "Dockerfile", session_id="metadata")
    if isinstance(client, CopyAsyncClient):
        ctx = await ContreeAsyncDockerBuilder(client).create_context(build_request)
        await FromKeyword.parse("base").execute_async(ctx)
    else:
        ctx = ContreeDockerBuilder(client).create_context(build_request)
        FromKeyword.parse("base").execute(ctx)
    return ctx


def archive(entries, *, owner=None, preserve_root=True, path="/dst"):
    return StagedArchive(path, "archive", "sha", ArchiveInfo(True, tuple(entries)), owner, preserve_root)


def list_directory(ctx, path, *items):
    ctx.client.mock("inspect_image_list", DirectoryList(path=path, files=list(items)))


def commands(ctx):
    return [(call.args[1], call.kwargs["args"]) for call in ctx.client.calls_for("operation_subprocess_create")]


def restore_sync(ctx, content):
    with ctx.session.spawn("sleep", args=("infinity",)) as operation:
        restore_metadata(ctx, operation, content)
        operation.signal("SIGTERM", spid=1)
        operation.wait()


async def restore(ctx, content):
    if isinstance(ctx, AsyncBuildContext):
        async with await ctx.session.spawn("sleep", args=("infinity",)) as operation:
            await restore_metadata_async(ctx, operation, content)
            await operation.signal("SIGTERM", spid=1)
            await operation.wait()
    else:
        await asyncio.to_thread(restore_sync, ctx, content)


@pytest.mark.parametrize("owner", [None, (0, 0), (2000, 2001)])
async def test_existing_root_keeps_owner_and_mode(metadata_case, owner):
    ctx = metadata_case
    list_directory(ctx, "/", source_item("dst", is_dir=True, uid=1000, gid=1000, mode=0o700))
    list_directory(ctx, "/dst", source_item("sub", is_dir=True, uid=1000, gid=1000, mode=0o700))

    await restore(
        ctx,
        archive(
            [ArchiveEntry(".", 0, 0, 0o755, False, True), ArchiveEntry("sub", 0, 0, 0o750, False, True)], owner=owner
        ),
    )

    uid, gid = owner or (0, 0)
    assert commands(ctx) == [("chown", ["-h", f"{uid}:{gid}", "/dst/sub"]), ("chmod", ["700", "/dst"])]


@pytest.mark.parametrize("owner", [None, (0, 0), (2000, 2001)])
async def test_new_root_uses_explicit_owner_and_children_keep_source_owner(metadata_case, owner):
    ctx = metadata_case
    list_directory(ctx, "/")

    await restore(
        ctx,
        archive(
            [ArchiveEntry(".", 1234, 1235, 0o755, False, True), ArchiveEntry("sub", 1234, 1235, 0o755, False, True)],
            owner=owner,
        ),
    )

    expected = []
    if owner is None:
        expected = [("chown", ["-h", "1234:1235", "/dst/sub"])]
    elif owner != (0, 0):
        expected = [("chown", ["-h", "2000:2001", "/dst/sub", "/dst"])]
    assert commands(ctx) == expected


@pytest.mark.parametrize("existing", [False, True])
async def test_split_root_child_restores_source_owner(metadata_case, existing):
    ctx = metadata_case
    items = [source_item("dst", is_dir=True, uid=1000, gid=1000, mode=0o700)] if existing else []
    list_directory(ctx, "/", *items)

    await restore(ctx, archive([ArchiveEntry(".", 1234, 1235, 0o755, False, True)], preserve_root=False))

    assert commands(ctx) == [("chown", ["-h", "1234:1235", "/dst"])]


async def test_new_default_entries_need_no_commands_or_nested_lookups(metadata_case):
    ctx = metadata_case
    list_directory(ctx, "/")

    await restore(
        ctx,
        archive([
            ArchiveEntry(".", 0, 0, 0o755, False, True),
            ArchiveEntry("sub", 0, 0, 0o755, False, True),
            ArchiveEntry("sub/nested", 0, 0, 0o755, False, True),
            ArchiveEntry("file", 0, 0, 0o640, False),
            ArchiveEntry("link", 0, 0, 0o777, True),
        ]),
    )

    assert commands(ctx) == []
    assert [call.args for call in ctx.client.calls_for("inspect_image_list")] == [("base", "/")]


async def test_missing_parent_uses_archive_mode(metadata_case):
    ctx = metadata_case
    ctx.client.mock("inspect_image_list", error=NotFoundError(404, "missing parent"))

    await restore(ctx, archive([ArchiveEntry("sub", 0, 0, 0o710, False, True)]))

    assert commands(ctx) == []


async def test_setgid_children_restore_group_before_special_modes(metadata_case):
    ctx = metadata_case
    list_directory(ctx, "/", source_item("dst", is_dir=True, uid=0, gid=1234, mode=0o2755))
    list_directory(ctx, "/dst")

    await restore(
        ctx,
        archive([
            ArchiveEntry(".", 0, 0, 0o755, False, True),
            ArchiveEntry("sub", 0, 0, 0o2755, False, True),
            ArchiveEntry("sub/nested", 0, 0, 0o755, False, True),
        ]),
    )

    assert commands(ctx) == [
        ("chown", ["-h", "0:0", "/dst/sub/nested", "/dst/sub"]),
        ("chmod", ["2755", "/dst/sub", "/dst"]),
    ]


async def test_existing_child_without_setgid_stops_inheritance(metadata_case):
    ctx = metadata_case
    list_directory(ctx, "/", source_item("dst", is_dir=True, uid=0, gid=1234, mode=0o2755))
    list_directory(ctx, "/dst", source_item("sub", is_dir=True, uid=0, gid=5678, mode=0o755))
    list_directory(ctx, "/dst/sub")

    await restore(ctx, archive([ArchiveEntry("sub/nested", 0, 0, 0o755, False, True)]))

    assert commands(ctx) == []


async def test_new_destination_and_files_inherit_setgid_parent(metadata_case):
    ctx = metadata_case
    list_directory(ctx, "/", source_item("parent", is_dir=True, uid=0, gid=1234, mode=0o2755))
    list_directory(ctx, "/parent")

    await restore(
        ctx,
        archive(
            [
                ArchiveEntry(".", 0, 0, 0o755, False, True),
                ArchiveEntry("sub", 0, 0, 0o755, False, True),
                ArchiveEntry("sub/file", 0, 0, 0o644, False),
                ArchiveEntry("link", 0, 0, 0o777, True),
            ],
            path="/parent/new/dst",
        ),
    )

    assert commands(ctx) == [
        (
            "chown",
            ["-h", "0:0", "/parent/new/dst/link", "/parent/new/dst/sub/file", "/parent/new/dst/sub", "/parent/new/dst"],
        )
    ]
    assert [call.args[1] for call in ctx.client.calls_for("inspect_image_list")] == ["/", "/parent"]


async def test_metadata_batches_finish_chown_before_chmod(metadata_case):
    ctx = metadata_case
    list_directory(ctx, "/")
    count = 260

    await restore(
        ctx,
        archive([ArchiveEntry(f"file{index}", 0, 0, 0o4755, False) for index in range(count)], owner=(1000, 1001)),
    )

    calls = commands(ctx)
    assert [name for name, args in calls] == ["chown"] * 3 + ["chmod"] * 3
    assert sum(len(args[2:]) for name, args in calls if name == "chown") == count
    assert sum(len(args[1:]) for name, args in calls if name == "chmod") == count
    assert all(len(args[2:]) <= METADATA_BATCH_PATHS for name, args in calls if name == "chown")


def test_metadata_batches_bound_encoded_bytes():
    paths = [f"/dst/{index}" + "é" * 1000 for index in range(40)]

    batches = list(metadata_batches(paths))

    assert [path for batch in batches for path in batch] == paths
    assert all(sum(len(path.encode("utf-8")) + 1 for path in batch) <= METADATA_BATCH_BYTES for batch in batches)


@pytest.mark.parametrize(("path", "entry", "error"), [("/dst", "../outside", "escapes"), ("relative", ".", "absolute")])
async def test_metadata_rejects_invalid_paths_before_commands(metadata_case, path, entry, error):
    ctx = metadata_case

    with pytest.raises(ValueError, match=error):
        await restore(ctx, archive([ArchiveEntry(entry, 1000, 1000, 0o644, False)], path=path))

    assert not ctx.client.calls_for("inspect_image_list")
    assert commands(ctx) == []
