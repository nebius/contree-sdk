"""Exercise CLI resource ownership, command dispatch, and public errors."""

from __future__ import annotations

import logging
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from contree_client.exceptions import APIConnectionError, APIStatusError
from contree_client.profiles import Profile

from contree_sdk.cli.__main__ import main
from contree_sdk.cli.config import Config


class DummyChecker:
    """UpdateChecker stand-in: no PyPI traffic, always up to date."""

    def refresh(self) -> None:
        pass

    def is_latest(self) -> bool:
        return True


class SpyClient:
    """Records context-manager transitions instead of doing HTTP."""

    def __init__(self, events: list[str], raises: BaseException | None = None) -> None:
        self.events = events
        self.raises = raises

    def __enter__(self) -> SpyClient:
        self.events.append("enter")
        return self

    def __exit__(self, *exc: object) -> None:
        self.events.append("exit")

    def iter_images(self, **kwargs: object) -> Iterator[object]:
        if self.raises is not None:
            raise self.raises
        return iter(())


def write_profile(tmp_path: Path) -> Path:
    cfg_path = tmp_path / "auth.ini"
    cfg = Config(cfg_path)
    cfg["default"] = Profile(
        name="default",
        url="https://contree.dev",
        token="tok",
    )
    return cfg_path


def run_main(
    monkeypatch: pytest.MonkeyPatch,
    cfg_path: Path,
    events: list[str],
    command: str,
    raises: BaseException | None = None,
) -> pytest.ExceptionInfo[SystemExit]:
    monkeypatch.setattr(logging.getLogger(), "handlers", [])
    monkeypatch.setattr(logging.getLogger(), "level", logging.WARNING)
    monkeypatch.setattr("contree_sdk.cli.__main__.UpdateChecker", DummyChecker)
    monkeypatch.setattr(
        "contree_sdk.cli.__main__.client_from_profile",
        lambda profile, timeout=300.0: SpyClient(events, raises=raises),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["contree", "--config", str(cfg_path), command],
    )
    with pytest.raises(SystemExit) as exc_info:
        main()
    return exc_info


@pytest.mark.parametrize(
    "error",
    [
        APIConnectionError("Connection refused"),
        APIStatusError(503, "Service unavailable"),
        PermissionError("Unable to read local file"),
        TimeoutError("Operation deadline exceeded"),
    ],
)
def test_command_error(tmp_path, monkeypatch, capsys, error):
    events: list[str] = []
    result = run_main(monkeypatch, write_profile(tmp_path), events, "images", raises=error)
    assert result.value.code == 1
    assert f"[ERROR] {error}" in capsys.readouterr().err
    assert events == ["enter", "exit"]


def test_closed_pipe_uses_sigpipe_exit_code(tmp_path, monkeypatch):
    result = run_main(monkeypatch, write_profile(tmp_path), [], "images", raises=BrokenPipeError())
    assert result.value.code == 141


class TestClientLifecycle:
    def test_client_entered_and_exited(self, tmp_path, monkeypatch, capsys):
        """main() drives the client through __enter__/__exit__ so
        session-based transports release pooled connections."""
        cfg_path = write_profile(tmp_path)
        events: list[str] = []

        # `session` without an active session prints an error and
        # exits 1 without touching the API: the lifecycle is observed
        # without mocking any API method.
        run_main(monkeypatch, cfg_path, events, "session")

        assert events == ["enter", "exit"]

    def test_local_command_creates_no_client(self, tmp_path, monkeypatch, capsys):
        cfg_path = write_profile(tmp_path)
        events: list[str] = []

        run_main(monkeypatch, cfg_path, events, "agent")

        assert events == []


def test_main_routes_named_session_to_supplied_backend(tmp_path, monkeypatch, contree_client):
    from contree_sdk.cli.session import SessionStore
    from contree_sdk.store import SyncMemoryStore

    monkeypatch.setattr("contree_sdk.cli.__main__.client_from_profile", lambda profile: contree_client)
    config_path = write_profile(tmp_path)
    image = "a1b2c3d4-5678-9abc-def0-111111111111"
    monkeypatch.setattr("contree_sdk.cli.__main__.UpdateChecker", DummyChecker)
    monkeypatch.setattr(sys, "argv", ["contree", "-c", str(config_path), "-S", "work", "use", image])
    monkeypatch.setenv("CONTREE_SESSION_DB", str(tmp_path / "session.db"))
    monkeypatch.setattr(logging.getLogger(), "handlers", [])
    monkeypatch.setattr(logging.getLogger(), "level", logging.WARNING)
    with SyncMemoryStore() as backend:
        with pytest.raises(SystemExit) as result:
            main(session_store_factory=lambda path, key: SessionStore(path, key, backend=backend))
        assert result.value.code == 0
        assert backend.list_children("work", None).items[0].data["image_uuid"] == image
        assert not (tmp_path / "session.db").exists()
