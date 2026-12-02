from dataclasses import replace

import pytest
from contree_client.models import EventDataExit

from contree_sdk.session.lazy_state import LazyState
from tests.unit.session.lazy_clients import event


@pytest.mark.parametrize("kind", ["spawn", "lifecycle"])
@pytest.mark.parametrize("spid", [1, 2])
def test_readiness_requires_a_root_start_event(kind, spid):
    state = LazyState(phase="starting")
    state.observe(event(kind, spid), None)
    assert state.ready is (spid == 1)


@pytest.mark.parametrize("phase", ["running", "draining", "snapshotting"])
@pytest.mark.parametrize("keep_alive", [False, True])
def test_vm_timeout_is_failure_even_during_snapshot(phase, keep_alive):
    state = LazyState(phase=phase)
    exited = event("exit", 1, keep_alive=keep_alive)
    assert isinstance(exited.data, EventDataExit)
    state.observe(replace(exited, data=replace(exited.data, timed_out=True)), None)
    assert state.phase == "failed"
    assert isinstance(state.error, TimeoutError)
    assert "execution timeout" in str(state.error)
    assert state.snapshots == 0
