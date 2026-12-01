from __future__ import annotations

from collections import deque
from collections.abc import Generator
from pathlib import Path

import pytest
from contree_client import testing
from contree_client.profiles import Profile
from contree_client.runtime import RequestSpec, ResponseData

import contree_sdk.cli.arguments  # noqa: F401
import contree_sdk.cli.config as config_mod
from contree_sdk.cli import CLIENT, PROFILE
from contree_sdk.cli.session import SessionStore
from contree_sdk.cli.ui_state import ImageCache


@pytest.fixture(autouse=True)
def isolate_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "CONTREE_TOKEN",
        "CONTREE_URL",
        "CONTREE_PROJECT",
        "CONTREE_PROFILE",
        "CONTREE_SESSION",
        "CONTREE_SESSION_DB",
        "NEBIUS_API_KEY",
        "NEBIUS_AI_PROJECT",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    for name in ("OPENCODE_HOME", "CLINE_DIR", "AGENTS_HOME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CONTREE_HOME", str(tmp_path))
    monkeypatch.delenv("CONTREE_NO_UPDATE_CHECK", raising=False)
    monkeypatch.setenv("PYTHON_COLORS", "0")
    monkeypatch.setattr(config_mod, "CONTREE_HOME", tmp_path)
    monkeypatch.setattr(config_mod, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config_mod, "CONFIG_FILE", tmp_path / "auth.ini")


class ContreeTestClient(testing.ContreeClient):
    """Method-level mock double for CLI handler tests.

    API methods are mocked per operation via ``client.mock("name",
    result_model)`` (see ``contree_client.testing``); calls are
    recorded and available through ``calls_for("name")``.

    Two CLI handlers bypass the typed surface with a hand-built
    ``RequestSpec`` (`ls` text mode and the `session wait` session_key
    filter); ``respond_raw()`` queues buffered responses for those, and
    ``raw_requests`` records the specs for assertions.
    """

    def __init__(
        self,
        url: str = "https://contree.dev",
        token: str = "tok",
        project: str | None = None,
    ) -> None:
        super().__init__(token, base_url=url, project=project)
        self.raw_responses: deque[ResponseData] = deque()
        self.raw_requests: list[RequestSpec] = []

    def respond_raw(
        self,
        *,
        status: int = 200,
        body: bytes = b"",
        headers: dict[str, str] | None = None,
    ) -> None:
        self.raw_responses.append(ResponseData(status=status, headers=headers or {}, body=body))

    def request(self, spec: RequestSpec) -> ResponseData:
        self.raw_requests.append(spec)
        if self.raw_responses:
            return self.raw_responses.popleft()
        return self.mocked_response(spec)


class ContreeTestIAMClient(ContreeTestClient):
    """Test double configured like an IAM profile (project set)."""

    def __init__(
        self,
        url: str = "https://iam.test",
        token: str = "tok",
        project: str = "aiproject-test",
    ) -> None:
        super().__init__(url, token, project)


def make_file_item(path: str, **overrides: object) -> dict[str, object]:
    """Full FileItem payload exactly as the inspect API returns it.

    The contree-client `FileItem` model requires every field, so test
    fixtures must always send the complete realistic shape. Overrides
    replace individual fields; `is_regular` is derived from the other
    type flags unless overridden explicitly.
    """
    item: dict[str, object] = {
        "path": path,
        "size": 128,
        "owner": "root",
        "group": "root",
        "uid": 0,
        "gid": 0,
        "mode": 0o644,
        "mtime": 1700000000,
        "nlink": 1,
        "is_dir": False,
        "is_regular": True,
        "is_symlink": False,
        "is_socket": False,
        "is_fifo": False,
        "symlink_to": "",
    }
    item.update(overrides)
    if "is_regular" not in overrides:
        item["is_regular"] = not (item["is_dir"] or item["is_symlink"] or item["is_socket"] or item["is_fifo"])
    return item


def make_grep_match(path: str = "/etc/hosts", **overrides: object) -> dict[str, object]:
    """Full GrepMatch payload exactly as the inspect API returns it.

    The contree-client `GrepMatch` model requires every field
    including nested `submatches`; test fixtures must always send the
    complete realistic shape. Overrides replace individual top-level
    fields.
    """
    item: dict[str, object] = {
        "path": path,
        "line_number": 1,
        "absolute_offset": 0,
        "line_text": "127.0.0.1 localhost\n",
        "line_bytes": 20,
        "submatches": [{"text": "localhost", "start": 10, "end": 19}],
        "type": "match",
    }
    item.update(overrides)
    return item


def make_grep_result(
    path: str = "/etc",
    patterns: list[str] | None = None,
    matches: list[dict[str, object]] | None = None,
    truncated: bool = False,
) -> dict[str, object]:
    """Full GrepResult payload exactly as the inspect API returns it."""
    return {
        "path": path,
        "patterns": patterns or ["pattern"],
        "matches": matches or [],
        "truncated": truncated,
    }


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def contree_client() -> ContreeTestClient:
    tc = ContreeTestClient()
    CLIENT.set(tc)  # type: ignore[arg-type]
    return tc


@pytest.fixture()
def iam_client() -> ContreeTestIAMClient:
    tc = ContreeTestIAMClient()
    CLIENT.set(tc)  # type: ignore[arg-type]
    return tc


@pytest.fixture()
def config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Redirect CONTREE_HOME / CONFIG_DIR / CONFIG_FILE to a temp directory."""
    home = tmp_path / ".contree"
    cfg_dir = home / "contree"
    cfg_file = cfg_dir / "auth.ini"
    monkeypatch.setattr(config_mod, "CONTREE_HOME", home)
    monkeypatch.setattr(config_mod, "CONFIG_DIR", cfg_dir)
    monkeypatch.setattr(config_mod, "CONFIG_FILE", cfg_file)
    return cfg_dir


@pytest.fixture(autouse=True)
def isolate_codex_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Redirect CODEX_HOME so a skill install exercising CodexSkill (which
    writes a rules file under it) never touches the real ~/.codex.

    Applies globally, unlike `config_dir`, since `default_codex_home()`
    reads the env var directly rather than a module-level constant --
    any test that reaches it without its own explicit
    `default_codex_home` patch would otherwise fall through to the
    real home. Tests that patch the function themselves are
    unaffected: that override takes precedence over this env var.
    """
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / ".codex-home"))


@pytest.fixture(autouse=True)
def no_a_tty(monkeypatch: pytest.MonkeyPatch) -> None:
    """Force `Colors.__call__` to no-op, regardless of the ambient
    FORCE_COLOR/isatty state the test suite happens to run under.

    `STDOUT_IS_A_TTY`/`STDERR_IS_A_TTY`/`FORCE_COLOR` are computed once
    at `contree_sdk.cli.types` import time and then copied *by value* into
    every module that does `from contree_sdk.cli.types import
    STDOUT_IS_A_TTY` (output.py, cli/grep.py, ...) -- patching those
    after the fact would mean chasing down every such copy. `IS_A_TTY`
    is different: `Colors.__call__` (defined in `contree_sdk.cli.types`)
    looks it up live from its own enclosing module's globals on every
    call, so patching it here is the single choke point that actually
    decides whether ANSI escape codes get emitted, no matter which
    module calls `Colors.X(...)` or what FORCE_COLOR happened to be
    when it was imported.

    Tests that need the opposite (verifying colored output) should
    request the `is_a_tty` fixture instead of patching this by hand.
    """
    monkeypatch.setattr("contree_sdk.cli.types.IS_A_TTY", False)


@pytest.fixture()
def is_a_tty(no_a_tty: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Opt a single test into a colored-output TTY.

    Depends on `no_a_tty` so it always runs after that autouse baseline
    is applied, then flips `IS_A_TTY` back to True for this test only.
    """
    monkeypatch.setattr("contree_sdk.cli.types.IS_A_TTY", True)


@pytest.fixture()
def profile() -> Generator[Profile]:
    """Set PROFILE context var to a test profile, reset after."""
    p = Profile(name="test", url="http://localhost", token="tok")
    token = PROFILE.set(p)
    yield p  # type: ignore[misc]
    PROFILE.reset(token)


@pytest.fixture()
def session_store(tmp_path: Path) -> Generator[SessionStore]:
    """A fresh SessionStore backed by a temp DB, pre-keyed as 'test'."""
    store = SessionStore(tmp_path / "test.db", "test")
    yield store  # type: ignore[misc]
    store.close()


@pytest.fixture()
def image_cache(session_store: SessionStore) -> ImageCache:
    """ImageCache from the session_store fixture."""
    return session_store.cache
