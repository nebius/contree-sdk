from __future__ import annotations

import json
import platform
import sys
from contextvars import ContextVar
from copy import copy
from dataclasses import replace
from importlib.metadata import PackageNotFoundError, distribution

from contree_client.models import OperationResponse
from contree_client.profiles import AUTH_TYPE_IAM, Profile
from contree_client.runtime import RequestSpec, ResponseData, RetryPolicy
from contree_client.sync import ContreeClient as SyncClient


def cli_version() -> str:
    try:
        dist = distribution("contree-sdk")
    except PackageNotFoundError:
        return "editable"
    raw = dist.read_text("direct_url.json")
    if raw:
        try:
            if json.loads(raw).get("dir_info", {}).get("editable"):
                return "editable"
        except ValueError:
            pass
    return dist.version


CLI_IDENTITY = f"contree-sdk/{cli_version()}"
DEFAULT_RETRY = RetryPolicy(max_attempts=6)
WAIT_RETRY = RetryPolicy(max_attempts=None)
request_deadline: ContextVar[float | None] = ContextVar("request_deadline", default=None)

# Standalone User-Agent for requests that do not go through the API
# client (the PyPI update check) and for `contree --version`.
CLI_USER_AGENT = f"{CLI_IDENTITY} Python/{'.'.join(map(str, sys.version_info))} {platform.platform()} "


# The client module selects the concrete base class at runtime.
class CliClient(SyncClient):  # ty: ignore[unsupported-base]
    def call(self, spec: RequestSpec) -> ResponseData:
        deadline = request_deadline.get()
        if deadline is not None and (spec.deadline is None or spec.deadline > deadline):
            spec = replace(spec, deadline=deadline)
        return super().call(spec)

    def wait_operation(
        self,
        operation_id: str,
        *,
        timeout: float | None = None,
        follow_events: bool | None = None,
        idle_timeout: float = 15.0,
    ) -> OperationResponse:
        # Borrow the open transport while the observer uses its own retry policy.
        observer = copy(self)
        observer.retry = WAIT_RETRY
        return SyncClient.wait_operation(
            observer, operation_id, timeout=timeout, follow_events=follow_events, idle_timeout=idle_timeout
        )


def client_from_profile(
    profile: Profile,
    timeout: float | None = 300.0,
    *,
    retry: RetryPolicy | None = DEFAULT_RETRY,
) -> CliClient:
    """Create an SDK transport for the validated CLI profile."""
    if not profile.token:
        raise ValueError(f"No token configured for profile {profile.name!r}. Run `contree auth` first.")
    if profile.auth_type == AUTH_TYPE_IAM and not profile.project:
        raise ValueError(f"No project configured for IAM profile {profile.name!r}. Run `contree auth` first.")
    if profile.auth_type != AUTH_TYPE_IAM and not profile.url:
        raise ValueError(f"No URL configured for JWT profile {profile.name!r}. Run `contree auth` or pass --url.")
    return CliClient.from_profile(
        profile,
        identity=CLI_IDENTITY,
        timeout=timeout,
        retry=retry,
    )
