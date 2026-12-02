"""Controlled input delivery with the real SDK lifecycle and testing transport."""

from types import EllipsisType

from contree_client.models import InstanceSpawnResponse, StreamRepr

from tests.unit.session.lazy_clients import LiveAsyncClient, LiveClient, event


class StdinClient(LiveClient):
    def __init__(self):
        super().__init__(auto_spawn=False)
        self.ready = True
        self.finish_on_eof = True
        self.write_error: Exception | None = None
        self.received = bytearray()
        self.auto_exit = False

    def spawn_instance(
        self, image: str, *, command: str | EllipsisType | None = ..., **kwargs
    ) -> InstanceSpawnResponse:
        response = super().spawn_instance(image, command=command, **kwargs)
        if self.ready:
            self.streams[response.uuid].put(event("lifecycle" if command in {"", None, Ellipsis} else "spawn"))
        return response

    def operation_subprocess_stdin(self, operation_id: str, spid: int, value: str, **kwargs) -> None:
        self.record_call("operation_subprocess_stdin", (operation_id, spid, value), kwargs)
        if self.write_error is not None:
            raise self.write_error
        self.received.extend(StreamRepr(value=value, encoding=kwargs["encoding"]).as_bytes())
        if kwargs["close"] and self.finish_on_eof:
            self.streams[operation_id].put(event("exit", spid))
            if spid == 1:
                self.streams[operation_id].put(event("completion"))


class AsyncStdinClient(LiveAsyncClient):
    def __init__(self):
        super().__init__(auto_spawn=False)
        self.ready = True
        self.finish_on_eof = True
        self.write_error: Exception | None = None
        self.received = bytearray()
        self.auto_exit = False

    async def spawn_instance(
        self, image: str, *, command: str | EllipsisType | None = ..., **kwargs
    ) -> InstanceSpawnResponse:
        response = await super().spawn_instance(image, command=command, **kwargs)
        if self.ready:
            await self.streams[response.uuid].put(event("lifecycle" if command in {"", None, Ellipsis} else "spawn"))
        return response

    async def operation_subprocess_stdin(self, operation_id: str, spid: int, value: str, **kwargs) -> None:
        self.record_call("operation_subprocess_stdin", (operation_id, spid, value), kwargs)
        if self.write_error is not None:
            raise self.write_error
        self.received.extend(StreamRepr(value=value, encoding=kwargs["encoding"]).as_bytes())
        if kwargs["close"] and self.finish_on_eof:
            await self.streams[operation_id].put(event("exit", spid))
            if spid == 1:
                await self.streams[operation_id].put(event("completion"))
