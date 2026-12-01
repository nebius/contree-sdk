"""Transport outcomes for stage copies, including controlled live VM clients."""

from dataclasses import replace

import pytest
from contree_client.models import (
    DirectoryList,
    FileItem,
    InstanceResult,
    InstanceResultState,
    InstanceSpawnResponse,
    OperationEvent,
    OperationInstanceMetadata,
    OperationResponse,
)
from contree_client.testing import ContreeAsyncClient, ContreeClient

from tests.unit.session.lazy_clients import LiveAsyncClient, LiveClient, event, subprocess_events


def lifecycle_event(cwd: object = "/") -> OperationEvent:
    return OperationEvent.from_dict({
        **event("spawn").to_dict(),
        "type": "lifecycle",
        "data": {"cwd": cwd if isinstance(cwd, str) else "/"},
    })


def mock_copy_completion(
    client: ContreeClient | ContreeAsyncClient, response: OperationResponse, *, subprocess_count: int = 1
) -> None:
    events = [event("spawn"), lifecycle_event()]
    for spid in range(2, 2 + subprocess_count):
        events.extend(subprocess_events(spid, InstanceResult(state=InstanceResultState(exit_code=0))))
        client.mock("operation_subprocess_create", spid)
    events.append(event("completion"))
    client.mock("follow_operation_events", events)
    client.mock("get_operation_status", response)
    client.mock("apply_instance_file", None)
    client.mock("operation_subprocess_kill", None)


def stopped_response(response: OperationResponse) -> OperationResponse:
    return replace(
        response,
        metadata=OperationInstanceMetadata(
            command="sleep", image="base", result=InstanceResult(state=InstanceResultState(exit_code=143))
        ),
    )


class CopyClient(LiveClient):
    def __init__(self):
        super().__init__()
        self.sleep_operations = set()

    def spawn_instance(self, command: str, image: str, **kwargs) -> InstanceSpawnResponse:
        response = super().spawn_instance(command, image, **kwargs)
        self.streams[response.uuid].put(lifecycle_event(kwargs.get("cwd")))
        if command in {"sleep", ""}:
            self.sleep_operations.add(response.uuid)
        else:
            self.streams[response.uuid].put(event("completion"))
        return response

    def get_operation_status(self, operation_id: str, **kwargs) -> OperationResponse:
        response = super().get_operation_status(operation_id, **kwargs)
        return stopped_response(response) if operation_id in self.sleep_operations else response


class CopyAsyncClient(LiveAsyncClient):
    def __init__(self):
        super().__init__()
        self.sleep_operations = set()

    async def spawn_instance(self, command: str, image: str, **kwargs) -> InstanceSpawnResponse:
        response = await super().spawn_instance(command, image, **kwargs)
        await self.streams[response.uuid].put(lifecycle_event(kwargs.get("cwd")))
        if command in {"sleep", ""}:
            self.sleep_operations.add(response.uuid)
        else:
            await self.streams[response.uuid].put(event("completion"))
        return response

    async def get_operation_status(self, operation_id: str, **kwargs) -> OperationResponse:
        response = await super().get_operation_status(operation_id, **kwargs)
        return stopped_response(response) if operation_id in self.sleep_operations else response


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
