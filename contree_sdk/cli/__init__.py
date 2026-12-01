from __future__ import annotations

import argparse
from collections.abc import Callable
from contextvars import ContextVar
from typing import TYPE_CHECKING, Protocol


if TYPE_CHECKING:
    from contree_client.profiles import Profile
    from contree_client.types import ContreeSyncClient

    from contree_sdk.cli.output import OutputFormatter
    from contree_sdk.cli.session import SessionStore

PROFILE: ContextVar[Profile] = ContextVar("PROFILE")
CLIENT: ContextVar[ContreeSyncClient] = ContextVar("CLIENT")
FORMATTER: ContextVar[OutputFormatter] = ContextVar("FORMATTER")
SESSION_STORE: ContextVar[SessionStore] = ContextVar("SESSION_STORE")
IN_SHELL: ContextVar[bool] = ContextVar("IN_SHELL", default=False)


class ArgumentsProtocol(Protocol):
    @classmethod
    def from_args(cls, ns: argparse.Namespace) -> ArgumentsProtocol: ...


Handler = Callable[..., int | None]
SetupResult = tuple[Handler, type[ArgumentsProtocol]]
