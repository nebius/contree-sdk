import pytest


pytest.importorskip("harbor")

from tests.e2e.harbor.oracle import run_oracle_trial


async def test_agent_allowlist_and_restored_environment(tmp_path, record_property):
    await run_oracle_trial("networking", tmp_path, record_property)
