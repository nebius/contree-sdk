"""Transport outcomes for stage copies, including controlled live VM clients."""

from types import EllipsisType

import pytest
from contree_client.models import (
    DirectoryList,
    FileItem,
    InstanceResult,
    InstanceResultState,
    InstanceSpawnResponse,
    OperationResponse,
)
from contree_client.testing import ContreeAsyncClient, ContreeClient

from tests.unit.session.lazy_clients import LiveAsyncClient, LiveClient, event, subprocess_events


def mock_copy_completion(
    client: ContreeClient | ContreeAsyncClient, response: OperationResponse, *, subprocess_count: int = 1
) -> None:
    events = [event("lifecycle")]
    for spid in range(2, 2 + subprocess_count):
        events.extend(subprocess_events(spid, InstanceResult(state=InstanceResultState(exit_code=0))))
        client.mock("operation_subprocess_create", spid)
    events.extend([event("exit", keep_alive=True), event("completion")])
    client.mock("follow_operation_events", events)
    client.mock("get_operation_status", response)
    client.mock("apply_instance_file", None)
    client.mock("operation_subprocess_kill", None)


class CopyClient(LiveClient):
    def spawn_instance(
        self, image: str, *, command: str | EllipsisType | None = ..., **kwargs
    ) -> InstanceSpawnResponse:
        response = super().spawn_instance(image, command=command, **kwargs)
        if isinstance(command, str) and command:
            self.streams[response.uuid].put(event("completion"))
        return response


class CopyAsyncClient(LiveAsyncClient):
    async def spawn_instance(
        self, image: str, *, command: str | EllipsisType | None = ..., **kwargs
    ) -> InstanceSpawnResponse:
        response = await super().spawn_instance(image, command=command, **kwargs)
        if isinstance(command, str) and command:
            await self.streams[response.uuid].put(event("completion"))
        return response


def source_item(path: str, *, is_dir: bool = False, mode: int = 0o751, uid: int = 1234, gid: int = 2345) -> FileItem:
    return FileItem(
        size=4,
        path=path,
        owner=uid,
        group=gid,
        uid=uid,
        gid=gid,
        mode=mode,
        mtime=0,
        nlink=1,
        is_dir=is_dir,
        is_regular=not is_dir,
        is_symlink=False,
        is_socket=False,
        is_fifo=False,
        symlink_to="",
    )


def mock_image_listings(
    client: CopyClient | CopyAsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    listings: dict[str | tuple[str, str], list[FileItem]],
) -> None:
    def inspect(image: str, parent: str) -> DirectoryList:
        client.record_call("inspect_image_list", (image, parent), {})
        items = listings.get((image, parent), listings.get(parent, []))
        return DirectoryList(path=parent, files=items)

    async def inspect_async(image: str, parent: str) -> DirectoryList:
        return inspect(image, parent)

    monkeypatch.setattr(client, "inspect_image_list", inspect_async if isinstance(client, CopyAsyncClient) else inspect)
