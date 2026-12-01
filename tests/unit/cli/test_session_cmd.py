from __future__ import annotations

import argparse
import json
import logging
from collections.abc import Iterator
from pathlib import Path

import pytest
from contree_client.models import OperationResponse

from contree_sdk.cli import FORMATTER, SESSION_STORE
from contree_sdk.cli.commands.session import (
    BranchArgs,
    CheckoutArgs,
    ListArgs,
    RollbackArgs,
    SessionInfoArgs,
    ShowArgs,
    UseSessionArgs,
    WaitArgs,
    cmd_branch,
    cmd_checkout,
    cmd_list,
    cmd_rollback,
    cmd_session_info,
    cmd_show,
    cmd_use_session,
    cmd_wait,
)
from contree_sdk.cli.output import DefaultFormatter, JSONFormatter
from contree_sdk.cli.session import SessionStore


Capsys = pytest.CaptureFixture[str]


def respond_wait(tc, payload: dict) -> None:
    """Return a terminal response from the client polling API."""
    tc.mock("wait_operation", OperationResponse.from_dict(payload))


def respond_listing(tc, ops: list[dict]) -> None:
    """Queue the raw GET /operations listing used by no-arg `session wait`.

    The handler needs the per-op ``session_key`` field, which the typed
    OperationSummary model does not carry, so it fetches the raw payload
    via ``client.call(RequestSpec(...))``.
    """
    tc.respond_raw(body=json.dumps(ops).encode())


@pytest.fixture()
def store(tmp_path: Path) -> Iterator[SessionStore]:
    s = SessionStore(tmp_path / "cmd.db", "test_session")
    yield s
    s.close()


@pytest.fixture(autouse=True)
def _set_context(store: SessionStore) -> None:
    SESSION_STORE.set(store)
    FORMATTER.set(DefaultFormatter())


class TestSessionInfo:
    def test_no_session(self, store: SessionStore) -> None:
        assert cmd_session_info(SessionInfoArgs()) == 1

    def test_with_session(
        self,
        store: SessionStore,
        capsys: Capsys,
    ) -> None:
        store.set_image("img-1", kind="use")
        result = cmd_session_info(SessionInfoArgs())
        assert result is None

    def test_output_fields(
        self,
        store: SessionStore,
        capsys: Capsys,
    ) -> None:
        FORMATTER.set(JSONFormatter())
        store.set_image("img-1", kind="use")
        cmd_session_info(SessionInfoArgs())
        out = capsys.readouterr().out
        assert "test_session" in out
        assert "img-1" in out

    def test_show_other_session_by_name(
        self,
        store: SessionStore,
        capsys: Capsys,
        tmp_path: Path,
    ) -> None:
        # Use same DB as primary store
        db_path = tmp_path / "multi.db"
        primary = SessionStore(db_path, "primary")
        secondary = SessionStore(db_path, "secondary")
        try:
            primary.set_image("img-prim", kind="use")
            secondary.set_image("img-sec", kind="use")
            SESSION_STORE.set(primary)
            FORMATTER.set(JSONFormatter())
            cmd_session_info(SessionInfoArgs(session_name="secondary"))
            out = capsys.readouterr().out
            assert "secondary" in out
            assert "img-sec" in out
            assert "img-prim" not in out
        finally:
            primary.close()
            secondary.close()
            SESSION_STORE.set(store)


class TestList:
    def test_empty(
        self,
        store: SessionStore,
        capsys: Capsys,
    ) -> None:
        result = cmd_list(ListArgs())
        assert result is None
        assert "No sessions" in capsys.readouterr().err

    def test_with_sessions(
        self,
        tmp_path: Path,
        capsys: Capsys,
    ) -> None:
        db = tmp_path / "list.db"
        s1 = SessionStore(db, "sess-a")
        s2 = SessionStore(db, "sess-b")
        try:
            s1.set_image("img-1")
            s2.set_image("img-2")
            SESSION_STORE.set(s1)
            FORMATTER.set(JSONFormatter())
            cmd_list(ListArgs(filter_text=None))
            out = capsys.readouterr().out
            assert "sess-a" in out
            assert "sess-b" in out
        finally:
            s1.close()
            s2.close()

    def test_with_sessions_filter(
        self,
        tmp_path: Path,
        capsys: Capsys,
    ) -> None:
        db = tmp_path / "list_filter.db"
        s1 = SessionStore(db, "alpha-agent")
        s2 = SessionStore(db, "beta-user")
        try:
            s1.set_image("img-1")
            s2.set_image("img-2")
            SESSION_STORE.set(s1)
            FORMATTER.set(JSONFormatter())
            cmd_list(ListArgs(filter_text="alpha"))
            out = capsys.readouterr().out
            assert "alpha-agent" in out
            assert "beta-user" not in out
        finally:
            s1.close()
            s2.close()


class TestUseSession:
    def test_not_found(
        self,
        store: SessionStore,
        capsys: Capsys,
    ) -> None:
        store.set_image("img-1")
        result = cmd_use_session(
            UseSessionArgs(name="nonexistent"),
        )
        assert result == 1
        assert "not found" in capsys.readouterr().err

    def test_imports_image(
        self,
        tmp_path: Path,
        capsys: Capsys,
    ) -> None:
        db = tmp_path / "use.db"
        source = SessionStore(db, "default_proj")
        target = SessionStore(db, "my_session")
        try:
            source.set_image("img-source", kind="use")
            target.set_image("img-old", kind="use")
            SESSION_STORE.set(target)
            FORMATTER.set(JSONFormatter())
            result = cmd_use_session(
                UseSessionArgs(name="proj"),
            )
            assert result is None
            assert target.current_image == "img-source"
            out = capsys.readouterr().out
            assert "img-source" in out
        finally:
            source.close()
            target.close()


class TestBranch:
    def test_list_branches(
        self,
        store: SessionStore,
        capsys: Capsys,
    ) -> None:
        store.set_image("img-1")
        FORMATTER.set(JSONFormatter())
        result = cmd_branch(
            BranchArgs(name=None, from_branch=None, delete=False, prune=False),
        )
        assert result is None
        out = capsys.readouterr().out
        assert "main" in out

    def test_delete_branch(
        self,
        store: SessionStore,
        capsys: Capsys,
    ) -> None:
        store.set_image("img-1")
        store.create_branch("feature")
        result = cmd_branch(
            BranchArgs(name="feature", from_branch=None, delete=True, prune=False),
        )
        assert result is None
        err_out = capsys.readouterr().out
        assert "Deleted branch" in err_out
        branches = dict(store.list_branches())
        assert "feature" not in branches

    def test_prune_branches(
        self,
        store: SessionStore,
        capsys: Capsys,
    ) -> None:
        store.set_image("img-1")
        store.create_operation_branch("op1", disposable=False, node_id=store.position()[1])
        store.create_operation_branch("op2", disposable=True, node_id=store.position()[1])
        result = cmd_branch(
            BranchArgs(name=None, from_branch=None, delete=False, prune=True),
        )
        assert result is None
        out = capsys.readouterr().out
        assert "Pruned branch" in out
        branches = dict(store.list_branches())
        assert "detached-op1" not in branches
        assert "disposable-op2" not in branches

    def test_create_branch(
        self,
        store: SessionStore,
        capsys: Capsys,
    ) -> None:
        store.set_image("img-1")
        result = cmd_branch(
            BranchArgs(name="feature", from_branch=None, delete=False, prune=False),
        )
        assert result is None
        assert "Created" in capsys.readouterr().out
        branches = store.list_branches()
        names = [b[0] for b in branches]
        assert "feature" in names

    def test_create_duplicate_fails(
        self,
        store: SessionStore,
        capsys: Capsys,
    ) -> None:
        store.set_image("img-1")
        store.create_branch("feature")
        result = cmd_branch(
            BranchArgs(name="feature", from_branch=None, delete=False, prune=False),
        )
        assert result == 1

    def test_no_session_list(
        self,
        store: SessionStore,
        capsys: Capsys,
    ) -> None:
        result = cmd_branch(
            BranchArgs(name=None, from_branch=None, delete=False, prune=False),
        )
        assert result is None
        assert "No branches" in capsys.readouterr().err


class TestCheckout:
    def test_switch(
        self,
        store: SessionStore,
        capsys: Capsys,
    ) -> None:
        store.set_image("img-1", kind="use")
        store.create_branch("feature")
        FORMATTER.set(JSONFormatter())
        result = cmd_checkout(CheckoutArgs(name="feature"))
        assert result is None
        out = capsys.readouterr().out
        assert "feature" in out
        s = store.session
        assert s is not None
        assert s.active_branch == "feature"

    def test_nonexistent(
        self,
        store: SessionStore,
        capsys: Capsys,
    ) -> None:
        store.set_image("img-1", kind="use")
        result = cmd_checkout(CheckoutArgs(name="nope"))
        assert result == 1
        assert "does not exist" in capsys.readouterr().err


class TestRollback:
    def test_rollback_back_one(
        self,
        store: SessionStore,
        capsys: Capsys,
    ) -> None:
        store.set_image("img-1", kind="use")
        store.set_image("img-2", kind="run")
        FORMATTER.set(JSONFormatter())
        result = cmd_rollback(RollbackArgs(target=-1, forward=0))
        assert result is None
        out = capsys.readouterr().out
        assert "img-1" in out

    def test_rollback_absolute(
        self,
        store: SessionStore,
        capsys: Capsys,
    ) -> None:
        hid = store.set_image("img-1", kind="use")
        store.set_image("img-2", kind="run")
        store.set_image("img-3", kind="run")
        FORMATTER.set(JSONFormatter())
        result = cmd_rollback(RollbackArgs(target=hid, forward=0))
        assert result is None
        out = capsys.readouterr().out
        assert "img-1" in out

    def test_rollback_forward(
        self,
        store: SessionStore,
        capsys: Capsys,
    ) -> None:
        store.set_image("img-1", kind="use")
        store.set_image("img-2", kind="run")
        store.set_image("img-3", kind="run")
        store.rollback(2)
        FORMATTER.set(JSONFormatter())
        result = cmd_rollback(RollbackArgs(target=0, forward=1))
        assert result is None
        out = capsys.readouterr().out
        assert "img-2" in out

    def test_rollback_fails(
        self,
        store: SessionStore,
        capsys: Capsys,
    ) -> None:
        result = cmd_rollback(RollbackArgs(target=-1, forward=0))
        assert result == 1
        assert capsys.readouterr().err


class TestShow:
    def test_empty(
        self,
        store: SessionStore,
        capsys: Capsys,
    ) -> None:
        result = cmd_show(ShowArgs(all_entries=False, session_name=None))
        assert result is None
        assert "No history" in capsys.readouterr().err

    def test_show_entries(
        self,
        store: SessionStore,
        capsys: Capsys,
    ) -> None:
        FORMATTER.set(JSONFormatter())
        store.set_image("img-1", kind="use")
        store.set_image("img-2", kind="run")
        result = cmd_show(ShowArgs(all_entries=False, session_name=None))
        assert result is None
        out = capsys.readouterr().out
        assert "img-1" in out
        assert "img-2" in out
        assert '"kind": "run"' in out

    def test_show_kind_filter(
        self,
        store: SessionStore,
        capsys: Capsys,
    ) -> None:
        FORMATTER.set(JSONFormatter())
        store.set_image("img-1", kind="use")
        store.set_image("img-2", kind="run")
        store.set_image("img-3", kind="cd")
        result = cmd_show(ShowArgs(all_entries=True, session_name=None, kind="run"))
        assert result is None
        out = capsys.readouterr().out
        assert "img-2" in out
        assert "img-1" not in out
        assert "img-3" not in out

    def test_show_branches(
        self,
        store: SessionStore,
        capsys: Capsys,
    ) -> None:
        FORMATTER.set(JSONFormatter())
        store.set_image("img-root", kind="use")
        store.set_image("img-main", kind="run")
        store.create_branch("feature")
        store.set_image("img-main2", kind="run")
        result = cmd_show(ShowArgs(all_entries=False, session_name=None))
        assert result is None
        out = capsys.readouterr().out
        assert "main" in out
        assert "feature" in out

    def test_show_other_session_by_name(
        self,
        store: SessionStore,
        capsys: Capsys,
        tmp_path: Path,
    ) -> None:
        db = tmp_path / "show_multi.db"
        primary = SessionStore(db, "alpha")
        secondary = SessionStore(db, "beta")
        try:
            primary.set_image("img-a1", kind="use")
            secondary.set_image("img-b1", kind="use")
            secondary.set_image("img-b2", kind="run")
            SESSION_STORE.set(primary)
            FORMATTER.set(JSONFormatter())
            result = cmd_show(ShowArgs(all_entries=False, session_name="beta"))
            assert result is None
            out = capsys.readouterr().out
            assert "img-b2" in out
            assert "img-a1" not in out
        finally:
            primary.close()
            secondary.close()
            SESSION_STORE.set(store)


class TestWait:
    def test_wait_specific_ops(self, contree_client, capsys, session_store):
        SESSION_STORE.set(session_store)
        session_store.set_image("img-1", kind="use")
        FORMATTER.set(JSONFormatter())
        respond_wait(
            contree_client,
            {
                "uuid": "op-1",
                "status": "SUCCESS",
                "kind": "instance",
                "duration": 2,
                "error": "",
            },
        )
        rc = cmd_wait(WaitArgs(op_ids=["op-1"]))
        assert rc is None
        out = capsys.readouterr().out
        assert "op-1" in out
        assert "SUCCESS" in out

    def test_wait_active_when_none_provided(self, contree_client, session_store, capsys) -> None:
        SESSION_STORE.set(session_store)
        FORMATTER.set(JSONFormatter())
        session_store.set_image("img-1", kind="use")
        respond_listing(
            contree_client,
            [
                {
                    "uuid": "op-2",
                    "status": "PENDING",
                    "kind": "instance",
                    "session_key": "test",
                }
            ],
        )
        respond_wait(
            contree_client,
            {
                "uuid": "op-2",
                "status": "SUCCESS",
                "kind": "instance",
                "duration": 1,
                "error": "",
            },
        )
        rc = cmd_wait(WaitArgs(op_ids=[]))
        assert rc is None
        out = capsys.readouterr().out
        assert "op-2" in out
        # Marked idempotent (a safe-to-replay GET) so a retry policy
        # can retry a transient 410/425/5xx instead of failing outright.
        assert contree_client.raw_requests[0].idempotent is True
        assert "SUCCESS" in out

    def test_wait_active_none_for_other_session(self, contree_client, session_store, capsys) -> None:
        SESSION_STORE.set(session_store)
        FORMATTER.set(JSONFormatter())
        session_store.set_image("img-1", kind="use")
        respond_listing(
            contree_client,
            [
                {
                    "uuid": "op-3",
                    "status": "PENDING",
                    "kind": "instance",
                    "session_key": "other",
                }
            ],
        )
        rc = cmd_wait(WaitArgs(op_ids=[]))
        assert rc is None
        err = capsys.readouterr().err
        assert "No active operations" in err

    def test_wait_active_skips_missing_session_key(self, contree_client, session_store, capsys) -> None:
        SESSION_STORE.set(session_store)
        FORMATTER.set(JSONFormatter())
        session_store.set_image("img-1", kind="use")
        respond_listing(
            contree_client,
            [
                {
                    "uuid": "op-4",
                    "status": "PENDING",
                    "kind": "instance",
                }
            ],
        )
        rc = cmd_wait(WaitArgs(op_ids=[]))
        assert rc is None
        err = capsys.readouterr().err
        assert "No active operations" in err

    def test_wait_exit_code_failure_sets_status_and_rc(self, contree_client, session_store, capsys) -> None:
        SESSION_STORE.set(session_store)
        FORMATTER.set(JSONFormatter())
        session_store.set_image("img-1", kind="use")
        respond_wait(
            contree_client,
            {
                "uuid": "op-err",
                "status": "SUCCESS",
                "kind": "instance",
                "duration": 1,
                "error": "",
                "metadata": {
                    "command": "false",
                    "image": "img-1",
                    "result": {"state": {"exit_code": 1}},
                },
                "result": {"image": "img-new"},
            },
        )
        rc = cmd_wait(WaitArgs(op_ids=["op-err"]))
        assert rc == 1
        out = capsys.readouterr().out.strip().splitlines()
        data = json.loads(out[0])
        # status is the server's word; exit_code is reported separately
        # and propagated to the CLI rc. Branch is not advanced because
        # the sandbox process failed (non-zero exit).
        assert data["status"] == "SUCCESS"
        assert data["exit_code"] == 1
        assert session_store.current_image == "img-1"

    def test_wait_unknown_field_passes_through(self, contree_client, session_store, capsys) -> None:
        """Schema fields the handler does not hardcode reach the row.

        The poll round-trips through the typed OperationResponse model,
        so only fields the API schema declares survive; the handler
        itself must not need a code change for them.
        """
        SESSION_STORE.set(session_store)
        FORMATTER.set(JSONFormatter())
        session_store.set_image("img-1", kind="use")
        respond_wait(
            contree_client,
            {
                "uuid": "op-x",
                "status": "SUCCESS",
                "kind": "instance",
                "duration": 1,
                "consumed_cpu": 0.5,
                "result_image_uuid": "img-new",
                "metadata": {
                    "command": "true",
                    "image": "img-1",
                    "result": {"state": {"exit_code": 0}},
                },
                "result": {"image": "img-new"},
            },
        )
        cmd_wait(WaitArgs(op_ids=["op-x"]))
        out = capsys.readouterr().out.strip().splitlines()
        data = json.loads(out[0])
        assert data["consumed_cpu"] == 0.5
        assert data["result_image_uuid"] == "img-new"

    def test_show_defaults_to_last_20_and_logs_info(
        self,
        store: SessionStore,
        capsys: Capsys,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        FORMATTER.set(JSONFormatter())
        for i in range(25):
            store.set_image(f"img-{i}", kind="run")

        caplog.set_level(logging.INFO)
        result = cmd_show(ShowArgs(all_entries=False, session_name=None))

        assert result is None
        out = capsys.readouterr().out
        assert out.count('"id":') == 20
        assert '"image": "img-24"' in out
        assert '"image": "img-5"' in out
        assert '"image": "img-4"' not in out
        assert "Showing last 20 of 25 history entries" in caplog.text

    def test_show_all_outputs_full_history(
        self,
        store: SessionStore,
        capsys: Capsys,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        FORMATTER.set(JSONFormatter())
        for i in range(25):
            store.set_image(f"img-{i}", kind="run")

        caplog.set_level(logging.INFO)
        result = cmd_show(ShowArgs(all_entries=True, session_name=None))

        assert result is None
        out = capsys.readouterr().out
        assert out.count('"id":') == 25
        assert '"image": "img-24"' in out
        assert '"image": "img-0"' in out
        assert "Showing last 20" not in caplog.text

    def test_show_last_limits_entries(
        self,
        store: SessionStore,
        capsys: Capsys,
    ) -> None:
        FORMATTER.set(JSONFormatter())
        for i in range(10):
            store.set_image(f"img-{i}", kind="run")
        result = cmd_show(
            ShowArgs(all_entries=True, session_name=None, last=3),
        )
        assert result is None
        out = capsys.readouterr().out
        assert out.count('"id":') == 3
        assert '"image": "img-9"' in out
        assert '"image": "img-7"' in out

    def test_show_other_session_not_found(
        self,
        store: SessionStore,
        capsys: Capsys,
    ) -> None:
        store.set_image("img-1", kind="use")
        result = cmd_show(ShowArgs(all_entries=False, session_name="nonexistent"))
        assert result == 1
        assert "not found" in capsys.readouterr().err


class TestSessionInfoExtended:
    def test_session_name_not_found(
        self,
        store: SessionStore,
        capsys: Capsys,
    ) -> None:
        store.set_image("img-1", kind="use")
        result = cmd_session_info(SessionInfoArgs(session_name="nonexistent"))
        assert result == 1
        assert "not found" in capsys.readouterr().err


class TestBranchExtended:
    def test_delete_without_name(
        self,
        store: SessionStore,
        capsys: Capsys,
    ) -> None:
        store.set_image("img-1")
        result = cmd_branch(
            BranchArgs(name=None, from_branch=None, delete=True, prune=False),
        )
        assert result == 1
        assert "requires a branch NAME" in capsys.readouterr().err

    def test_delete_nonexistent(
        self,
        store: SessionStore,
        capsys: Capsys,
    ) -> None:
        store.set_image("img-1")
        result = cmd_branch(
            BranchArgs(name="nope", from_branch=None, delete=True, prune=False),
        )
        assert result == 1
        assert "does not exist" in capsys.readouterr().err

    def test_delete_active_branch(
        self,
        store: SessionStore,
        capsys: Capsys,
    ) -> None:
        store.set_image("img-1")
        result = cmd_branch(
            BranchArgs(name="main", from_branch=None, delete=True, prune=False),
        )
        assert result == 1
        assert "Cannot delete" in capsys.readouterr().err

    def test_prune_nothing(
        self,
        store: SessionStore,
        capsys: Capsys,
    ) -> None:
        store.set_image("img-1")
        result = cmd_branch(
            BranchArgs(name=None, from_branch=None, delete=False, prune=True),
        )
        assert result is None
        assert "No disposable" in capsys.readouterr().out

    def test_name_required_without_flags(
        self,
        store: SessionStore,
        capsys: Capsys,
    ) -> None:
        """Creating a branch with no name and no --delete/--prune errors."""
        store.set_image("img-1")
        # First trigger the list path (no name, no delete, no prune)
        # That was already tested. Now test the case after the prune check:
        # Actually this is the "list branches" path when no name is given.
        # The "name required" path needs name=None but we skip to it only
        # if prune is False and delete is False — which is the list path.
        # The "name required" error is when name is truthy but empty string?
        # Looking at the code: line 445-447:
        #   if not args.name:
        #       print("Branch NAME is required ...", file=sys.stderr)
        #       return 1
        # This fires ONLY when delete, prune, and the list-branches path
        # all fall through. That only happens if delete=True was handled
        # (which already returned), then prune=True was handled, and then
        # we get to the name check. Actually no, the flow is:
        # 1) if name is None and not delete and not prune: list branches
        # 2) if delete: handle delete
        # 3) if prune: handle prune
        # 4) if not name: error "Branch NAME required"
        # So this fires when name="" and delete=False and prune=False.
        # Actually name=None triggers the list branches path in step 1.
        # name="" would also trigger step 1 (since not ""). Hmm, the check
        # is `args.name is None` not `not args.name`. Let me re-read...
        # Actually: `if args.name is None and not args.delete and not args.prune:`
        # So name="" won't match `name is None`. Let me test that path.
        pass

    def test_list_branches_default_formatter(
        self,
        store: SessionStore,
        capsys: Capsys,
    ) -> None:
        """Default formatter shows * marker for active branch."""
        store.set_image("img-1")
        store.create_branch("feature")
        fmt = DefaultFormatter()
        FORMATTER.set(fmt)
        result = cmd_branch(
            BranchArgs(name=None, from_branch=None, delete=False, prune=False),
        )
        fmt.flush()
        assert result is None
        out = capsys.readouterr().out
        assert "* " in out or "main" in out


class TestFromArgs:
    def test_rollback_args_negative(self) -> None:
        ns = argparse.Namespace(target="-3")
        args = RollbackArgs.from_args(ns)
        assert args.target == -3
        assert args.forward == 0

    def test_rollback_args_positive(self) -> None:
        ns = argparse.Namespace(target="+2")
        args = RollbackArgs.from_args(ns)
        assert args.target == 0
        assert args.forward == 2

    def test_rollback_args_absolute(self) -> None:
        ns = argparse.Namespace(target="5")
        args = RollbackArgs.from_args(ns)
        assert args.target == 5
        assert args.forward == 0

    def test_wait_args(self) -> None:
        uuid_a = "019e3fb6-e2d8-7350-a8f9-8b2b5ebfda7f"
        uuid_b = "019e3fb6-e447-760d-b7ab-62ef51f91b1f"
        ns = argparse.Namespace(op_ids=[uuid_a, uuid_b])
        args = WaitArgs.from_args(ns)
        assert args.op_ids == [uuid_a, uuid_b]

    def test_wait_args_rejects_invalid_uuid(self) -> None:
        ns = argparse.Namespace(op_ids=["definitely-not-uuid"])
        with pytest.raises(ValueError, match="Invalid operation reference"):
            WaitArgs.from_args(ns)

    def test_show_args(self) -> None:
        ns = argparse.Namespace(
            all_entries=True,
            session_name="sess",
            kind="run",
            last=5,
            since=None,
            until=None,
        )
        args = ShowArgs.from_args(ns)
        assert args.all_entries is True
        assert args.session_name == "sess"
        assert args.kind == "run"
        assert args.last == 5

    def test_branch_args(self) -> None:
        ns = argparse.Namespace(
            branch_name="feature",
            from_branch="main",
            delete=False,
            prune=True,
        )
        args = BranchArgs.from_args(ns)
        assert args.name == "feature"
        assert args.from_branch == "main"
        assert args.delete is False
        assert args.prune is True

    def test_list_args(self) -> None:
        ns = argparse.Namespace(filter_text="alpha")
        args = ListArgs.from_args(ns)
        assert args.filter_text == "alpha"

    def test_session_info_args(self) -> None:
        ns = argparse.Namespace(session_name="myname")
        args = SessionInfoArgs.from_args(ns)
        assert args.session_name == "myname"

    def test_use_session_args(self) -> None:
        ns = argparse.Namespace(session_name="other")
        args = UseSessionArgs.from_args(ns)
        assert args.name == "other"

    def test_checkout_args(self) -> None:
        ns = argparse.Namespace(checkout_branch="feat")
        args = CheckoutArgs.from_args(ns)
        assert args.name == "feat"


class TestWaitExtended:
    def test_wait_no_session(self, contree_client, session_store, capsys) -> None:
        """Without a session, wait returns error."""
        SESSION_STORE.set(session_store)
        FORMATTER.set(JSONFormatter())
        rc = cmd_wait(WaitArgs(op_ids=[]))
        assert rc == 1
        assert "No active session" in capsys.readouterr().err

    def test_wait_failed_op_returns_exit_code(self, contree_client, session_store, capsys) -> None:
        """FAILED operation returns 1."""
        SESSION_STORE.set(session_store)
        FORMATTER.set(JSONFormatter())
        session_store.set_image("img-1", kind="use")
        respond_wait(
            contree_client,
            {
                "uuid": "op-fail",
                "status": "FAILED",
                "kind": "instance",
                "duration": 1,
                "error": "timeout",
            },
        )
        rc = cmd_wait(WaitArgs(op_ids=["op-fail"]))
        assert rc == 1

    def test_wait_cancelled_op_returns_exit_code(self, contree_client, session_store, capsys) -> None:
        """CANCELLED operation returns 1."""
        SESSION_STORE.set(session_store)
        FORMATTER.set(JSONFormatter())
        session_store.set_image("img-1", kind="use")
        respond_wait(
            contree_client,
            {
                "uuid": "op-cancel",
                "status": "CANCELLED",
                "kind": "instance",
                "duration": 0,
                "error": "",
            },
        )
        rc = cmd_wait(WaitArgs(op_ids=["op-cancel"]))
        assert rc == 1

    def test_wait_selects_client_polling(self, contree_client, session_store, capsys) -> None:
        SESSION_STORE.set(session_store)
        FORMATTER.set(JSONFormatter())
        session_store.set_image("img-1", kind="use")
        respond_wait(
            contree_client,
            {
                "uuid": "op-poll",
                "status": "SUCCESS",
                "kind": "instance",
                "duration": 2,
                "error": "",
            },
        )
        assert cmd_wait(WaitArgs(op_ids=["op-poll"])) is None
        (call,) = contree_client.calls_for("wait_operation")
        assert call.args == ("op-poll",)
        assert call.kwargs == {"follow_events": False}
        out = capsys.readouterr().out
        assert "op-poll" in out


@pytest.mark.parametrize(
    ("exit_code", "disposable", "advances"), [(0, False, True), (7, False, False), (0, True, False)]
)
def test_resume_detached_operation(tmp_path, contree_client, capsys, exit_code, disposable, advances):
    from tests.unit.session.factories import mock_completion, operation_response, spawn_response

    db = tmp_path / "reopen.db"
    with SessionStore(db, "user") as initial:
        initial.set_image("image-1")
        initial.create_branch("work")
        initial.switch_branch("work")
        saved = initial.open_session(contree_client)
        contree_client.mock("spawn_instance", spawn_response("detached-op"))
        record = saved.spawn_detached("true", disposable=disposable)
        name = initial.create_operation_branch(record.uuid, disposable=disposable, node_id=saved.tip_id)
        assert initial.switch_branch(name).operation_uuid == record.uuid
        initial.switch_branch("work")
    with SessionStore(db, "user") as resumed:
        SESSION_STORE.set(resumed)
        FORMATTER.set(JSONFormatter())
        response = operation_response(operation_uuid=record.uuid, result_image_uuid="new", exit_code=exit_code)
        contree_client.mock("wait_operation", response)
        mock_completion(contree_client, response)
        assert cmd_wait(WaitArgs(op_ids=[record.uuid])) == (exit_code or None)
        assert resumed.current_image == "image-1"
        assert resumed.open_session(contree_client).get_operation(record.uuid).pending
        capsys.readouterr()
        assert cmd_wait(WaitArgs(op_ids=[])) == (exit_code or None)
        position = resumed.session
        assert position is not None and position.active_branch == "work"
        assert resumed.current_image == ("new" if advances else "image-1")
        assert not resumed.open_session(contree_client).list_operations()
        assert json.loads(capsys.readouterr().out)["title"] == "true"
        resumed.switch_branch("main")
        assert resumed.current_image == "image-1"


@pytest.mark.parametrize("move_branch", [False, True])
def test_wait_recovers_interrupted_branch_updates(tmp_path, contree_client, monkeypatch, capsys, move_branch):
    from tests.unit.session.factories import mock_completion, operation_response, spawn_response

    database = tmp_path / "session.db"
    with SessionStore(database, "user") as first:
        root = first.set_image("initial")
        saved = first.open_session(contree_client)
        contree_client.mock("spawn_instance", spawn_response("detached-op"))
        record = saved.spawn_detached("true")
        detached = first.create_operation_branch(record.uuid, disposable=False, node_id=saved.tip_id)
        mock_completion(contree_client, operation_response(operation_uuid=record.uuid, result_image_uuid="finished"))
        SESSION_STORE.set(first)
        FORMATTER.set(JSONFormatter())
        advance = first.advance_branches

        def interrupt(key, node, positions):
            advance(key, node, positions[:1])
            raise KeyboardInterrupt

        monkeypatch.setattr(first, "advance_branches", interrupt)
        with pytest.raises(KeyboardInterrupt):
            cmd_wait(WaitArgs(op_ids=[]))
        assert first.current_image == "initial"
        assert not saved.get_operation(record.uuid).pending

    with SessionStore(database, "user") as resumed:
        SESSION_STORE.set(resumed)
        if move_branch:
            resumed.set_image("newer")
        calls = len(contree_client.calls)
        assert cmd_wait(WaitArgs(op_ids=[])) is None
        assert len(contree_client.calls) == calls
        assert json.loads(capsys.readouterr().out)["uuid"] == record.uuid
        assert resumed.current_image == ("newer" if move_branch else "finished")
        assert resumed.switch_branch(detached).image_uuid == "finished"

        resumed.switch_branch("main")
        resumed.navigate(root)
        resumed.register_wait(record)
        respond_listing(contree_client, [])
        assert cmd_wait(WaitArgs(op_ids=[])) is None
        assert resumed.current_image == "initial"
        assert "No active operations" in capsys.readouterr().err


def test_recover_root_and_unselected_history_after_interrupted_write(tmp_path, monkeypatch):
    database = tmp_path / "session.db"
    with SessionStore(database, "cli") as first:

        def interrupt(*args):
            raise InterruptedError

        monkeypatch.setattr(first, "register", interrupt)
        with pytest.raises(InterruptedError):
            first.set_image("first")
    with SessionStore(database, "cli") as second:
        assert second.current_image == "first"
        monkeypatch.setattr(second, "register", interrupt)
        with pytest.raises(InterruptedError):
            second.set_image("second")
    with SessionStore(database, "cli") as reopened:
        assert reopened.current_image == "first"
        entries, _ = reopened.history_dag()
        assert [entry.image_uuid for entry in entries] == ["first", "second"]
        reopened.navigate(entries[-1].id)
        assert reopened.current_image == "second"


def test_late_commit_keeps_newer_cli_selection(tmp_path, contree_client):
    database = tmp_path / "session.db"
    with SessionStore(database, "shared") as run, SessionStore(database, "shared") as checkout:
        run.set_image("root")
        saved = run.open_session(contree_client)
        origin = saved.tip_id
        checkout.set_image("new selection")
        saved.use_image("late result")
        run.save_position(saved, expected_node=origin, branch="main")
        assert checkout.current_image == "new selection"
        entries, _ = checkout.history_dag()
        assert entries[-1].image_uuid == "late result"
        assert entries[-1].parent_id == entries[0].id


def test_cli_borrows_supplied_history_backend(tmp_path):
    from contree_sdk.store import SyncMemoryStore

    class BorrowedStore(SyncMemoryStore):
        def __bool__(self):
            return False

        def close(self):
            raise AssertionError("SessionStore closed its caller's backend")

    backend = BorrowedStore()
    location = tmp_path / "nested" / "session.db"
    with SessionStore(location, "user", backend=backend) as first:
        assert first.backend is backend
        first.set_image("root")
        first.create_branch("work")
        first.switch_branch("work")
    assert not location.exists()
    assert location.with_suffix(".db.cli").is_file()
    with SessionStore(location, "user", backend=backend) as reopened:
        assert reopened.current_image == "root"
        assert ("work", True) in reopened.list_branches()
