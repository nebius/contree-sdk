import pytest


pytest.importorskip("harbor")

from tests.e2e.harbor.oracle import run_oracle_trial


async def test_dockerfile_oracle_trial(tmp_path, monkeypatch, record_property):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    await run_oracle_trial("dockerfile", tmp_path, record_property)
