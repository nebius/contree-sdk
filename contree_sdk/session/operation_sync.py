"""Operation lifecycle and subprocesses backed by one shared event reader.

Open -> cancel() requests DELETE and keeps observation open.
Open -> shutdown() can signal and fall back to DELETE. Replay remains available.
Open -> kill() shares any pending DELETE -> closed after the request settles.
Closed -> consumers wake immediately. Reader cleanup and observer EOF continue separately.
"""

from __future__ import annotations

import queue
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from concurrent.futures import Future
from contextlib import suppress
from typing import IO

from contree_client.exceptions import ConflictError, TooEarlyError
from contree_client.models import TERMINAL_STATUSES, FileSpec, InstanceResult, OperationEvent, OperationResponse
from contree_client.types import ContreeSyncClient

from contree_sdk.compat import Self
from contree_sdk.execution import OperationContext
from contree_sdk.session.base import encode_stdin_chunk, instance_result, stream_repr_for_stdin, write_stream_chunk
from contree_sdk.session.contracts import OperationContract, OperationObserver, SubprocessContract
from contree_sdk.session.live_files import validate_live_files
from contree_sdk.session.stdin import DEFAULT_STDIN_CHUNK_SIZE, NoPrimaryProcessStdinError, StdinResult, stdin_chunks
from contree_sdk.session.subprocess_result import SubprocessResult


DEFAULT_SHUTDOWN_SIGNAL = "SIGTERM"
SUBPROCESS_READY_TIMEOUT = 30.0
HANDLE_CLOSED = "operation handle is closed"


class Operation(OperationContract):  # noqa: PLR0904 - Lifecycle helpers share the handle's condition.
    """Handle to a spawned instance operation, identified by its UUID."""

    def __init__(
        self,
        client: ContreeSyncClient,
        operation_uuid: str,
        *,
        timeout: float | None = None,
        shutdown_timeout: float = 10.0,
        files: tuple[str, ...] = (),
        context: OperationContext | None = None,
    ) -> None:
        self.client = client
        self.uuid = operation_uuid
        self.timeout = timeout
        self.shutdown_timeout = shutdown_timeout
        # destination paths already uploaded for this spawn (set by ContreeSession.spawn(),
        # so commit_result() can record them without uploading the same content again)
        self.context = context
        self.files = context.files if context is not None else files
        self.response: OperationResponse | None = None
        self.queues: dict[int, queue.Queue[OperationEvent | None]] = {}
        # events for a spid `run()` hasn't registered a queue for yet - the pump
        # thread can race ahead of run() and observe a spid's events (including its
        # own exit) before the caller gets a chance to claim them; buffering here and
        # flushing on registration (see claim_queue()) closes that race
        self.pending_events: dict[int, queue.Queue[OperationEvent]] = {}
        self.size_cap: OperationEvent | None = None
        self.terminal = False
        self.stream_error: Exception | None = None
        self.observers: list[OperationObserver] = []
        self.consumer_thread: threading.Thread | None = None
        self.lock = threading.Lock()
        self.history: list[OperationEvent] = []
        self.spawned: set[int] = set()
        self.keep_alive = False
        self.exited: set[int] = set()
        self.completion_received = False
        self.terminal_status_received = False
        self.entered = False
        self.changed = threading.Condition(self.lock)
        self.terminal_event = threading.Event()
        self.querying_result = False
        self.final_response: OperationResponse | None = None
        self.cancel_requested = False
        self.cancel_attempt: Future[None] | None = None
        self.cancel_owner: int | None = None
        self.closing = False
        self.closed = False
        self.observer_lock = threading.Lock()
        self.observer_eof = False

    def check_open(self) -> None:
        if self.closed:
            raise RuntimeError(HANDLE_CLOSED)

    def completion_known(self) -> bool:
        return (
            self.completion_received
            or self.terminal_status_received
            or any(
                response is not None and response.status in TERMINAL_STATUSES
                for response in (self.response, self.final_response)
            )
        )

    def add_observer(self, observer: OperationObserver) -> None:
        with self.lock:
            if self.consumer_thread is not None or self.closed:
                raise RuntimeError("register observers before starting the event reader")
            self.observers.append(observer)

    def open_event_stream(self) -> Iterator[OperationEvent]:
        """Open the unfiltered source. Override this hook to supply custom events.

        Returns:
            The single transport stream consumed by the operation.

        """
        return self.client.follow_operation_events(self.uuid)

    def _start_reader(self) -> None:
        with self.lock:
            if not self.closed and self.consumer_thread is None:
                self.consumer_thread = threading.Thread(target=self.pump, daemon=True)
                self.consumer_thread.start()

    def events(
        self, *, since: int | None = None, spid: int | None = None, timeout: float | None = None
    ) -> Iterator[OperationEvent]:
        """Replay buffered events, then follow the shared reader with local filters.

        The timeout bounds this subscription. A closed handle raises RuntimeError.

        Yields:
            Events after ``since`` whose process matches ``spid``, when specified.

        Raises:
            TimeoutError: The subscription did not finish before timeout.

        """
        self._start_reader()
        deadline = None if timeout is None else time.monotonic() + timeout
        cursor = 0
        while True:
            with self.changed:
                self.check_open()
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    raise TimeoutError(f"operation {self.uuid} events did not complete in time")
                if not self.changed.wait_for(
                    lambda cursor=cursor: cursor < len(self.history) or self.terminal_event.is_set(), timeout=remaining
                ):
                    raise TimeoutError(f"operation {self.uuid} events did not complete in time")
                self.check_open()
                if cursor == len(self.history):
                    if self.stream_error is not None:
                        raise self.stream_error
                    return
                event = self.history[cursor]
                cursor += 1
            if (since is None or event.id > since) and (spid is None or event.spid == spid):
                yield event

    def status(self, *, inflight: bool = False) -> OperationResponse:
        response = self.client.get_operation_status(self.uuid, inflight=inflight)
        with self.changed:
            self.response = response
            self.terminal_status_received |= response.status in TERMINAL_STATUSES
        return response

    def apply_files(self, files: Mapping[str, FileSpec]) -> None:
        """Apply already-uploaded files to this running VM."""
        with self.changed:
            self.check_open()
        # Until CONTREE-236 aligns placement, apply prepared regular files one at a time.
        # Live placement cannot honor FileSpec ownership or mode overrides.
        for path, file_uuid in validate_live_files(files).items():
            with self.changed:
                self.check_open()
            self.client.apply_instance_file(self.uuid, file_uuid, path, replace=True)

    def send_stdin(self, data: str | bytes, *, spid: int = 1, close: bool = True) -> None:
        with self.changed:
            self.check_open()
        value, encoding = encode_stdin_chunk(data)
        with self.changed:
            self.check_open()
        self.client.operation_subprocess_stdin(self.uuid, spid, value, encoding=encoding, close=close)

    def _process_ended(self, spid: int) -> bool:
        self.check_open()
        if self.stream_error is not None:
            raise self.stream_error
        return spid in self.exited or self.completion_received or self.terminal_event.is_set()

    def pipe_stdin(
        self,
        chunks: Iterable[str | bytes],
        *,
        spid: int = 1,
        close: bool = True,
        chunk_size: int = DEFAULT_STDIN_CHUNK_SIZE,
    ) -> StdinResult:
        """Forward chunks after spawn, using the operation's shared event reader.

        The caller owns the source and must make blocking reads interruptible.
        Use one writer per process. Errors stop the target process and propagate.
        Errors for spid=1 cancel the operation. A keep-alive root without a
        primary process rejects input without opening the source or stopping the VM.

        Returns:
            Acknowledged bytes, EOF delivery, and observed early completion.

        Raises:
            ValueError: chunk_size or spid is not positive, or the target is a
                keep-alive root without a primary process.

        """
        if chunk_size <= 0 or spid < 1:
            raise ValueError("chunk_size and spid must be positive")
        try:
            return self._pipe_stdin(chunks, spid, close=close, chunk_size=chunk_size)
        except NoPrimaryProcessStdinError as error:
            raise ValueError(str(error)) from error
        except BaseException:
            if not self.closed:
                with suppress(Exception):
                    if spid == 1:
                        self.cancel()
                    else:
                        self.signal("SIGKILL", spid=spid)
            raise

    def _pipe_stdin(self, chunks: Iterable[str | bytes], spid: int, *, close: bool, chunk_size: int) -> StdinResult:
        self._start_reader()
        with self.changed:
            self.changed.wait_for(
                lambda: self._process_ended(spid) or spid in self.spawned or (spid == 1 and self.keep_alive)
            )
            if spid == 1 and self.keep_alive:
                raise NoPrimaryProcessStdinError("keep-alive VM has no primary process stdin; pass a subprocess spid")
        source = iter(chunks)
        sent = 0
        while True:
            with self.changed:
                if self._process_ended(spid):
                    return StdinResult(sent, process_exited=True)
            try:
                data = next(source)
            except StopIteration:
                break
            for part in stdin_chunks(data, chunk_size):
                with self.changed:
                    if self._process_ended(spid):
                        return StdinResult(sent, process_exited=True)
                self.send_stdin(part, spid=spid, close=False)
                sent += len(part)
        with self.changed:
            if self._process_ended(spid):
                return StdinResult(sent, process_exited=True)
        if close:
            self.send_stdin(b"", spid=spid, close=True)
        return StdinResult(sent, eof_sent=close)

    def signal(self, sig: str | None = None, *, spid: int = 1) -> None:
        self.check_open()
        self.client.operation_subprocess_kill(self.uuid, spid, signal=sig)

    def cancel(self) -> None:
        if self.cancel_owner == threading.get_ident():
            # A cancel override can delegate to super() from the request owner.
            if not self.cancel_requested:
                self.delete_operation()
                with self.changed:
                    self.cancel_requested = True
            return
        with self.changed:
            if self.closed:
                return
            attempt = self.cancel_attempt
            owner = attempt is None
            if attempt is None:
                if self.cancel_requested or self.closing:
                    return
                attempt = self.reserve_cancel_request()
        if owner:
            self.request_cancel(attempt, self.delete_operation)
        attempt.result()

    def delete_operation(self) -> None:
        self.client.cancel_operation(self.uuid)

    def reserve_cancel_request(self) -> Future[None]:
        # The caller holds the condition until the request is reserved.
        self.cancel_owner = threading.get_ident()
        self.cancel_attempt = Future()
        return self.cancel_attempt

    def request_cancel(self, attempt: Future[None], cancel: Callable[[], None]) -> None:
        error = None
        try:
            cancel()
        except BaseException as failure:
            error = failure
        with self.changed:
            self.cancel_owner = None
            if error is None:
                self.cancel_requested = True
                attempt.set_result(None)
            else:
                attempt.set_exception(error)
            # Shutdown may still be waiting for SIGTERM when kill settles.
            if not self.closing:
                self.cancel_attempt = None

    def wait(self, *, timeout: float | None = None) -> InstanceResult:
        try:
            self._start_reader()
            self.check_open()
            if not self.terminal_event.wait(self.timeout if timeout is None else timeout):
                self.check_open()
                raise TimeoutError(f"operation {self.uuid} did not complete in time")  # noqa: TRY301
            return self._completed_result()
        except BaseException:
            self.check_open()
            with suppress(Exception):
                self.cancel()
            raise

    def _completed_result(self) -> InstanceResult:
        with self.changed:
            self.changed.wait_for(lambda: not self.querying_result or self.closed)
            self.check_open()
            if self.stream_error is not None:
                raise self.stream_error
            if self.final_response is not None:
                return instance_result(self.final_response)
            self.querying_result = True
        try:
            response = self.status()
            with self.changed:
                self.check_open()
                self.final_response = response
            return instance_result(response)
        finally:
            with self.changed:
                self.querying_result = False
                self.changed.notify_all()

    def __enter__(self) -> Self:
        self.entered = True
        self._start_reader()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        if exc_type is None:
            self.shutdown()
        else:
            with suppress(Exception):
                self.shutdown()

    def _remember_event(self, event: OperationEvent) -> None:
        self.history.append(event)
        if event.type == "spawn" and isinstance(event.spid, int):
            self.spawned.add(event.spid)
        elif event.type == "lifecycle" and event.spid == 1:
            self.keep_alive = True
        elif event.type == "exit" and isinstance(event.spid, int):
            self.exited.add(event.spid)

    def pump(self) -> None:
        # single background reader for the whole operation's event stream (unfiltered:
        # a server-side spid filter would also drop the operation-wide `completion`
        # event, since `completion` carries no spid at all), demultiplexed by spid
        # into whichever queue `run()` registered for that spid - or buffered in
        # pending_events if run() hasn't registered one yet (see __init__)
        source: Iterator[OperationEvent] | None = None
        try:  # noqa: PLW0717 - one event stream must have one error and cleanup boundary
            with self.changed:
                if self.closed:
                    return
            source = self.open_event_stream()
            for event in source:
                with self.changed:
                    if self.closed:
                        break
                    if event.type == "completion":
                        self.completion_received = True
                self.notify_observers(event)
                with self.changed:
                    if self.closed:
                        break
                    self._remember_event(event)
                    self.changed.notify_all()
                if event.type == "completion":
                    break
                self.route_event(event)
        except Exception as error:
            with self.changed:
                if not self.closed:
                    self.stream_error = error
        finally:
            self._close_event_stream(source)
            try:
                self.notify_observers(None)
            finally:
                with self.changed:
                    self.end_delivery()

    def notify_observers(self, event: OperationEvent | None) -> None:
        with self.observer_lock:
            if event is None:
                if self.observer_eof:
                    return
                self.observer_eof = True
            for observer in self.observers:
                with self.changed:
                    if self.closed and event is not None:
                        return
                    stream_error = self.stream_error if event is None else None
                try:
                    observer(event, stream_error)
                except Exception as error:
                    if event is not None:
                        raise
                    with self.changed:
                        if self.stream_error is None:
                            self.stream_error = error

    def end_delivery(self) -> None:
        """End event delivery while holding the condition."""
        if not self.terminal:
            self.terminal = True
            for target in self.queues.values():
                target.put(None)
            self.terminal_event.set()
        self.changed.notify_all()

    def route_event(self, event: OperationEvent) -> None:
        with self.lock:
            if self.closed:
                return
            if event.type == "size_cap":
                self.size_cap = event
                for target in (*self.queues.values(), *self.pending_events.values()):
                    target.put(event)
                return
            spid = event.spid
            if not isinstance(spid, int) or spid == 1:
                return
            target = self.queues.get(spid)
            if target is not None:
                target.put(event)
                return
            buffer = self.pending_events.get(spid)
            if buffer is None:
                buffer = self.pending_events[spid] = queue.Queue()
                if self.size_cap is not None:
                    buffer.put(self.size_cap)
            buffer.put(event)

    def _close_event_stream(self, source: Iterator[OperationEvent] | None) -> None:
        close = getattr(source, "close", None)
        if close is not None:
            try:
                close()
            except Exception as error:
                with self.changed:
                    if self.stream_error is None:
                        self.stream_error = error

    def claim_queue(self, spid: int) -> queue.Queue[OperationEvent | None]:
        # registers spid's queue, flushing anything pump() buffered for it before this
        # call could run; if the operation already ended, closes the handle immediately
        # so a subprocess whose exit raced ahead of this registration doesn't hang forever
        subprocess_queue: queue.Queue[OperationEvent | None] = queue.Queue()
        with self.lock:
            self.check_open()
            buffered = self.pending_events.pop(spid, None)
            if buffered is not None:
                while not buffered.empty():
                    subprocess_queue.put(buffered.get_nowait())
            elif self.size_cap is not None:
                subprocess_queue.put(self.size_cap)
            if self.terminal:
                subprocess_queue.put(None)
            else:
                self.queues[spid] = subprocess_queue
        return subprocess_queue

    def run(
        self,
        command: str,
        *,
        shell: bool = False,
        args: Iterable[str] = (),
        env: dict[str, str] | None = None,
        cwd: str | None = None,
        uid: int | None = None,
        gid: int | None = None,
        stdin: str | bytes | None = None,
        stdin_open: bool = False,
        truncate_output_at: int | None = None,
    ) -> SubprocessContract:
        self.check_open()
        if not self.entered:
            raise RuntimeError("Operation.run() requires the operation to be used as a context manager ('with')")
        stdin_repr = (
            stream_repr_for_stdin(stdin or b"", close=not stdin_open) if stdin is not None or stdin_open else ...
        )
        subprocess_args = list(args) if args else ...
        deadline = time.monotonic() + SUBPROCESS_READY_TIMEOUT
        while True:
            self.check_open()
            try:
                spid = self.client.operation_subprocess_create(
                    self.uuid,
                    command,
                    args=subprocess_args,
                    shell=shell,
                    env=env if env is not None else ...,
                    cwd=cwd if cwd is not None else ...,
                    uid=uid if uid is not None else ...,
                    gid=gid if gid is not None else ...,
                    stdin=stdin_repr,
                    truncate_output_at=truncate_output_at if truncate_output_at is not None else ...,
                )
                break
            except (TooEarlyError, ConflictError) as error:
                if isinstance(error, ConflictError) and "PENDING" not in str(error.error):
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                time.sleep(min(remaining, error.retry_after or 1))
        return self.create_subprocess(spid, self.claim_queue(spid))

    def create_subprocess(self, spid: int, events_queue: queue.Queue[OperationEvent | None]) -> SubprocessContract:
        """Create a subprocess handle. Override to return a custom implementation.

        Returns:
            A handle consuming the supplied event queue.

        """
        return SubprocessHandle(self, spid, events_queue)

    def kill(self) -> None:
        """Request immediate cancellation and permanently close this handle."""
        with self.changed:
            if self.closed:
                return
            self.closing = True
            attempt = self.cancel_attempt
            owner = attempt is None and not (self.cancel_requested or self.completion_known())
            if owner:
                attempt = self.reserve_cancel_request()
        try:
            if attempt is not None:
                if owner:
                    self.request_cancel(attempt, self.cancel)
                with suppress(ConflictError):
                    attempt.result()
        finally:
            with self.changed:
                closed_now = not self.closed
                if closed_now:
                    self.closed = True
                    self.stream_error = RuntimeError(HANDLE_CLOSED)
                    self.end_delivery()
            if closed_now and self.observers and not self.observer_eof:
                threading.Thread(target=self.notify_observers, args=(None,), daemon=True).start()

    def shutdown(self) -> None:
        with self.changed:
            if self.closed:
                return
            attempt = self.cancel_attempt
            signal = (
                attempt is None
                and not (self.closing or self.terminal or self.cancel_requested)
                and not self.completion_known()
                and self.stream_error is None
                and self.consumer_thread is not None
            )
        try:
            try:
                if signal:
                    self.signal(DEFAULT_SHUTDOWN_SIGNAL)
                    self.terminal_event.wait(timeout=self.shutdown_timeout)
            finally:
                self.cancel_after_grace(attempt)
        finally:
            if self.consumer_thread is not None and not self.terminal:
                self.terminal_event.wait(timeout=self.shutdown_timeout)
        if self.stream_error is not None and not self.closing:
            raise self.stream_error

    def cancel_after_grace(self, attempt: Future[None] | None) -> None:
        with self.changed:
            attempt = attempt if attempt is not None else self.cancel_attempt
            owner = (
                attempt is None
                and not (self.closing or self.cancel_requested or self.completion_known())
                and (not self.terminal or self.stream_error is not None)
            )
            if owner:
                attempt = self.reserve_cancel_request()
        if attempt is not None:
            if owner:
                self.request_cancel(attempt, self.cancel)
            try:
                attempt.result()
            except ConflictError:
                with self.changed:
                    if not self.closing:
                        raise


class SubprocessHandle(SubprocessContract):
    """Both blocking-waitable (final result) and iterable (live events) for one spid."""

    def __init__(self, operation: Operation, spid: int, events_queue: queue.Queue[OperationEvent | None]) -> None:
        self.operation = operation
        self.spid = spid
        self.queue = events_queue
        self.finished = False
        self.result: InstanceResult | None = None
        self.accumulator = SubprocessResult()

    def __iter__(self) -> Iterator[OperationEvent]:
        while not self.finished:
            if self.accumulator.error is not None:
                raise self.accumulator.error
            item = self.queue.get()
            if item is None:
                self.finished = True
                if self.operation.stream_error is not None:
                    raise self.operation.stream_error
                return
            self.accumulator.observe(item)
            if item.type == "exit":
                self.finished = True
            yield item

    def wait(self, *, timeout: float | None = None) -> InstanceResult:
        deadline = None if timeout is None else time.monotonic() + timeout
        while not self.finished:
            if self.accumulator.error is not None:
                raise self.accumulator.error
            remaining: float | None = None
            if deadline is not None:
                remaining = max(0.0, deadline - time.monotonic())
                if remaining <= 0:
                    raise TimeoutError(f"subprocess spid={self.spid} did not exit within {timeout}s")
            try:
                item = self.queue.get(timeout=remaining)
            except queue.Empty:
                raise TimeoutError(f"subprocess spid={self.spid} did not exit within {timeout}s") from None
            if item is not None:
                self.accumulator.observe(item)
            if item is None or item.type == "exit":
                self.finished = True
                if item is None and self.operation.stream_error is not None:
                    raise self.operation.stream_error
        if self.result is None:
            self.result = self.accumulator.result()
        return self.result

    def pipe_to(
        self, *, stdout: IO[str] | IO[bytes] | None = None, stderr: IO[str] | IO[bytes] | None = None
    ) -> InstanceResult:
        for event in self:
            if event.type == "stdout" and stdout is not None:
                write_stream_chunk(stdout, event.data)
            elif event.type == "stderr" and stderr is not None:
                write_stream_chunk(stderr, event.data)
        if self.result is None:
            self.result = self.accumulator.result()
        return self.result
