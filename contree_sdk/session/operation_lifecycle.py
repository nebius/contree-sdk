"""Shared transition rules for synchronous and asynchronous operation handles."""

from __future__ import annotations

from collections.abc import Callable
from enum import Enum, auto
from typing import Generic, TypeVar


class HandlePhase(Enum):
    OPEN = auto()
    KILLING = auto()
    CLOSED = auto()


class VMEvidence(Enum):
    UNCONFIRMED = auto()
    CANCEL_SETTLED = auto()
    TERMINAL_OBSERVED = auto()


Attempt = TypeVar("Attempt")


class OperationLifecycle(Generic[Attempt]):
    """Track local closure and VM evidence independently of reader delivery.

    Callers serialize transitions and publish effects before releasing their condition.
    """

    def __init__(self) -> None:
        self.phase = HandlePhase.OPEN
        self.vm = VMEvidence.UNCONFIRMED
        self._attempt: Attempt | None = None
        # Public cancel() still sends DELETE after terminal status unless a
        # previous DELETE settled. Terminal evidence alone cannot answer that.
        self.cancel_acknowledged = False

    @property
    def closed(self) -> bool:
        return self.phase is HandlePhase.CLOSED

    @property
    def may_cancel_vm(self) -> bool:
        return self.vm is VMEvidence.UNCONFIRMED

    @property
    def may_signal(self) -> bool:
        return self.phase is HandlePhase.OPEN and self._attempt is None and self.may_cancel_vm

    def observe_terminal(self) -> None:
        self.vm = VMEvidence.TERMINAL_OBSERVED

    def observe_cancel_acknowledgement(self) -> None:
        self.cancel_acknowledged = True
        if self.may_cancel_vm:
            self.vm = VMEvidence.CANCEL_SETTLED

    def observe_cancel_return(self) -> None:
        """Infer acknowledgement from a successful hook only while the VM is unconfirmed."""
        if self.may_cancel_vm:
            self.observe_cancel_acknowledgement()

    def observe_cancel_conflict(self) -> None:
        self.cancel_acknowledged = True
        self.observe_terminal()

    def may_send_cancel(self) -> bool:
        # Recheck after acquiring the transport lock, including when an
        # override delegates to another thread or task.
        return not self.closed and not self.cancel_acknowledged and (self._attempt is None or self.may_cancel_vm)

    def begin_kill(self, create: Callable[[], Attempt]) -> tuple[Attempt | None, bool]:
        if self.closed:
            return None, False
        if self.phase is HandlePhase.KILLING:
            return self._attempt, False
        self.phase = HandlePhase.KILLING
        return self._begin(create)

    def begin_shutdown(self, create: Callable[[], Attempt], *, fallback: bool) -> tuple[Attempt | None, bool]:
        if self._attempt is not None or (fallback and self.may_signal):
            return self._begin(create)
        return None, False

    def _begin(self, create: Callable[[], Attempt]) -> tuple[Attempt, bool]:
        if self._attempt is not None:
            return self._attempt, False
        self._attempt = create()
        return self._attempt, True

    def finish(self) -> bool:
        if self.phase is HandlePhase.KILLING:
            # Graceful shutdown already in its signal path can join this result.
            self.phase = HandlePhase.CLOSED
            return True
        self._attempt = None
        return False
