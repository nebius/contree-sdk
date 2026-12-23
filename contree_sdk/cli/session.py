"""CLI names and numeric references for durable SDK session history."""

from __future__ import annotations

import os
import posixpath
import sqlite3
import sys
import time
import uuid
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

from contree_client.types import ContreeSyncClient

from contree_sdk.cli import CLIENT
from contree_sdk.cli.ui_state import ImageCache, add_shell_history, load_shell_history, trim_shell_history
from contree_sdk.files import ClientFileTransfer
from contree_sdk.scope import StoreScope
from contree_sdk.session.models import HistoryEntry as SavedEntry
from contree_sdk.session.records import OperationRecord
from contree_sdk.session.sync import ContreeSession
from contree_sdk.session.tree import entry_from_node, entry_node, order_entries
from contree_sdk.store import SyncSQLiteStore, SyncStore
from contree_sdk.upload_cache import CachedFileTransfer


CONTREE_CONCURRENCY = int(os.getenv("CONTREE_CONCURRENCY", "8"))
CACHE_TTL = 90 * 24 * 3600


@dataclass(frozen=True)
class Session:
    session_key: str
    active_branch: str
    current_image: str
    last_kind: str
    last_title: str
    updated_at: str
    cwd: str = ""


@dataclass(frozen=True)
class HistoryEntry:
    id: int
    image_uuid: str
    parent_id: int | None
    kind: str
    title: str
    operation_uuid: str
    created_at: str


@dataclass(frozen=True)
class PendingFile:
    instance_path: str
    file_uuid: str
    uid: int | None
    gid: int | None
    mode: str | None


class SessionStore:
    """Keep SDK history and CLI navigation between commands.

    The default SyncSQLiteStore stores history at db_path on the CLI machine.
    Pass a caller-owned SyncStore through backend to store history elsewhere.
    The CLI keeps branch names, selected nodes, numeric references, environment,
    shell history, and pending branch updates in a local SQLite database named
    db_path + ".cli".
    Keep local files on persistent storage on the same machine. Replacing the
    history database loses local history. Replacing the .cli file loses the
    saved CLI selections and settings. Ephemeral storage cannot retain them.

    Each invocation closes its local connections and any backend it constructs.
    Supply a custom session_store_factory to main to replace local CLI state
    management. See "Use the command line" in the README for an example.
    """

    def __init__(self, db_path: Path, session_key: str, *, backend: SyncStore | None = None) -> None:
        self.session_key = session_key
        self.resources = ExitStack()
        db_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.backend = backend if backend is not None else self.resources.enter_context(SyncSQLiteStore(db_path))
            self.connection = sqlite3.connect(str(db_path) + ".cli", timeout=30)
            self.resources.callback(self.connection.close)
            self.connection.row_factory = sqlite3.Row
            self.connection.executescript(
                "CREATE TABLE IF NOT EXISTS cli_branch (session TEXT, name TEXT, node TEXT NOT NULL,"
                " active INTEGER NOT NULL, PRIMARY KEY(session, name));"
                "CREATE UNIQUE INDEX IF NOT EXISTS cli_selection ON cli_branch(session) WHERE active=1;"
                "CREATE TABLE IF NOT EXISTS cli_ref (id INTEGER PRIMARY KEY AUTOINCREMENT, session TEXT,"
                " node TEXT NOT NULL, UNIQUE(session,node));"
                "CREATE TABLE IF NOT EXISTS cli_env (session TEXT, name TEXT, value TEXT, PRIMARY KEY(session,name));"
                "CREATE TABLE IF NOT EXISTS cli_wait (session TEXT NOT NULL, operation TEXT NOT NULL,"
                " applied INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(session, operation));"
            )
            self.cache = ImageCache(self.connection)
            self.recover_selection(session_key)
        except BaseException:
            self.resources.close()
            raise

    def __enter__(self) -> SessionStore:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def close(self) -> None:
        self.resources.close()

    @contextmanager
    def write(self) -> Iterator[None]:
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            yield

    def recover_selection(self, key: str) -> None:
        """Recover an interrupted root insertion or deletion under the CLI writer lock."""
        with self.write():
            info = self.backend.get_session(key)
            selected = self.selection(key)
            if info is None and selected is not None:
                self.purge(key)
            elif info is not None and info.kind == "cli-session" and selected is None:
                roots = self.backend.list_children(key, None).items
                if roots:
                    node = roots[0].id
                    self.register(key, node)
                    self.connection.execute("INSERT INTO cli_branch VALUES(?,?,?,1)", (key, "main", node))

    def select_session(self, session_key: str) -> None:
        self.recover_selection(session_key)
        self.session_key = session_key

    def selection(self, key: str) -> tuple[str, str] | None:
        row = self.connection.execute(
            "SELECT name,node FROM cli_branch WHERE session=? AND active=1", (key,)
        ).fetchone()
        return (row[0], row[1]) if row else None

    def position(self) -> tuple[str, str]:
        selected = self.selection(self.session_key)
        if selected is None:
            raise ValueError("No active session")
        return selected

    def entry(self, key: str, node: str) -> SavedEntry:
        return entry_from_node(key, self.backend.get_node(key, node))

    def open_session(self, client: ContreeSyncClient) -> ContreeSession:
        branch, node = self.position()
        transfer = CachedFileTransfer(
            ClientFileTransfer(client, max_concurrency=CONTREE_CONCURRENCY),
            self.backend,
            scope=StoreScope.from_client(client),
            ttl=CACHE_TTL,
        )
        saved = ContreeSession(
            client, store=self.backend, session_id=self.session_key, node_id=node, file_transfer=transfer
        )
        if branch != "main":
            saved.create_branch(branch)
            saved.switch_branch(branch)
        saved.env = self.get_env()
        return saved

    def save_position(self, session: ContreeSession, *, expected_node: str, branch: str) -> None:
        self.advance(session.session_id, branch, expected_node, session.tip_id)

    def advance(self, key: str, branch: str, expected: str, node: str) -> None:
        with self.write():
            self.advance_branches(key, node, ((branch, expected),))

    def advance_branches(self, key: str, node: str, positions: tuple[tuple[str, str], ...]) -> None:
        """Advance branches at their expected positions inside a CLI write transaction."""
        if self.selection(key) is None or self.backend.get_nodes(key, (node,))[0] is None:
            return
        self.register(key, node)
        self.connection.executemany(
            "UPDATE cli_branch SET node=? WHERE session=? AND name=? AND node=?",
            ((node, key, branch, expected) for branch, expected in positions),
        )

    def pending_wait_ids(self, key: str) -> list[str]:
        rows = self.connection.execute("SELECT operation FROM cli_wait WHERE session=? AND applied=0", (key,))
        return [row[0] for row in rows]

    def register_wait(self, record: OperationRecord) -> None:
        """Record the branch update before the SDK can finish the operation."""
        with self.write():
            if self.backend.get_nodes(record.session_id, (record.parent_id,))[0] is None:
                return
            self.connection.execute(
                "INSERT OR IGNORE INTO cli_wait (session, operation) VALUES (?,?)", (record.session_id, record.uuid)
            )

    def finish_wait(self, record: OperationRecord) -> None:
        """Apply a completed operation to both CLI branches at most once."""
        with self.write():
            updated = self.connection.execute(
                "UPDATE cli_wait SET applied=1 WHERE session=? AND operation=? AND applied=0",
                (record.session_id, record.uuid),
            )
            if updated.rowcount and record.history_id is not None:
                branch = f"detached-{record.uuid}"
                self.advance_branches(
                    record.session_id, record.history_id, ((record.branch, record.parent_id), (branch, f"cli:{branch}"))
                )

    def register(self, key: str, node: str) -> int:
        row = self.connection.execute("SELECT id FROM cli_ref WHERE session=? AND node=?", (key, node)).fetchone()
        if row is not None:
            return row[0]
        cursor = self.connection.execute("INSERT INTO cli_ref(session,node) VALUES(?,?)", (key, node))
        if cursor.lastrowid is None:
            raise RuntimeError("SQLite did not assign a history reference")
        return cursor.lastrowid

    def snapshot(self, key: str) -> Session | None:
        selected = self.selection(key)
        if selected is None:
            return None
        name, node = selected
        entry = self.entry(key, node)
        return Session(
            key, name, entry.image_uuid, entry.kind, entry.title, entry.created_at.isoformat(), entry.cwd or ""
        )

    @property
    def current_image(self) -> str:
        value = self.session
        if value is None:
            print("No active session. Run `contree use IMAGE` to start one.", file=sys.stderr)
            raise SystemExit(1)
        return value.current_image

    @property
    def session(self) -> Session | None:
        return self.snapshot(self.session_key)

    def list_sessions(self) -> list[Session]:
        keys = self.connection.execute("SELECT session FROM cli_branch WHERE active=1 ORDER BY session").fetchall()
        return sorted(
            (value for (key,) in keys if (value := self.snapshot(key))), key=lambda item: item.updated_at, reverse=True
        )

    def find_session(self, name: str) -> Session:
        sessions = self.list_sessions()
        matches = [item for item in sessions if item.session_key.endswith(("_" + name, "+" + name))]
        if not matches:
            matches = [item for item in sessions if item.session_key == name]
        if len(matches) != 1:
            raise ValueError(f"Ambiguous session {name!r}" if matches else f"Session {name!r} not found")
        return matches[0]

    def delete_session(self, key: str) -> bool:
        with self.write():
            if self.selection(key) is None:
                return False
            self.backend.delete_session(key)
            self.purge(key)
            return True

    def purge(self, key: str) -> None:
        self.connection.execute("DELETE FROM cli_branch WHERE session=?", (key,))
        self.connection.execute("DELETE FROM cli_ref WHERE session=?", (key,))
        self.connection.execute("DELETE FROM cli_env WHERE session=?", (key,))
        self.connection.execute("DELETE FROM cli_shell_history WHERE session_key=?", (key,))
        self.connection.execute("DELETE FROM cli_wait WHERE session=?", (key,))

    def set_image(
        self,
        image_uuid: str,
        *,
        kind: str = "use",
        title: str = "",
        operation_uuid: str = "",
        client: ContreeSyncClient | None = None,
    ) -> int:
        with self.write():
            if client is not None and kind == "use" and self.selection(self.session_key):
                saved = self.open_session(client)
                branch = self.position()[0]
                entry = saved.use_image(image_uuid, title=title)
                self.connection.execute(
                    "UPDATE cli_branch SET node=? WHERE session=? AND name=?", (entry.id, self.session_key, branch)
                )
                return self.register(self.session_key, entry.id)
            return self.append_image(image_uuid, kind, title, operation_uuid)

    def append_image(self, image: str, kind: str, title: str, operation: str) -> int:
        key = self.session_key
        selected = self.selection(key)
        branch, parent = selected if selected else ("main", None)
        self.backend.create_session(key, kind="cli-session")
        if parent is None and (roots := self.backend.list_children(key, None).items):
            parent = roots[0].id
            self.register(key, parent)
        before = self.entry(key, parent) if parent else None
        node = entry_node(
            parent_id=parent,
            image_uuid=image,
            kind=kind,
            created_at=time.time(),
            title=title,
            operation_uuid=operation or None,
            cwd=title if kind == "cd" else before.cwd if before else None,
            env=self.get_env(),
            network_enabled=before.network_enabled if before else True,
            network_policy_uuids=before.network_policy_uuids if before else (),
            resources_limits=before.resources_limits if before else None,
            swap=before.swap if before else None,
            swap_ratio=before.swap_ratio if before else None,
        )
        self.backend.append(key, node)
        self.connection.execute(
            "INSERT INTO cli_branch VALUES(?,?,?,1) ON CONFLICT(session,name) DO UPDATE SET node=excluded.node",
            (key, branch, node.id),
        )
        return self.register(key, node.id)

    def view(self, key: str, node: str) -> HistoryEntry:
        value = self.entry(key, node)

        def number(node_id: str) -> int:
            row = self.connection.execute(
                "SELECT id FROM cli_ref WHERE session=? AND node=?", (key, node_id)
            ).fetchone()
            if row:
                return row[0]
            if self.connection.in_transaction:
                return self.register(key, node_id)
            with self.write():
                return self.register(key, node_id)

        return HistoryEntry(
            number(node),
            value.image_uuid,
            number(value.parent_id) if value.parent_id else None,
            value.kind,
            value.title,
            value.operation_uuid or "",
            value.created_at.isoformat(),
        )

    def history_dag_for(self, key: str) -> tuple[list[HistoryEntry], dict[int, list[str]]]:
        if self.selection(key) is None:
            return [], {}
        entries = []
        cursor = None
        with self.write():
            while True:
                page = self.backend.list_nodes(key, cursor=cursor)
                entries.extend(
                    entry_from_node(key, node)
                    for node in page.items
                    if node.kind != "operation-pending" and node.data.get("image_uuid")
                )
                cursor = page.next_cursor
                if cursor is None:
                    break
            numbers = dict(self.connection.execute("SELECT node,id FROM cli_ref WHERE session=?", (key,)))
            for entry in order_entries(entries):
                if entry.id not in numbers:
                    numbers[entry.id] = self.register(key, entry.id)
        display = [
            HistoryEntry(
                numbers[entry.id],
                entry.image_uuid,
                numbers[entry.parent_id] if entry.parent_id else None,
                entry.kind,
                entry.title,
                entry.operation_uuid or "",
                entry.created_at.isoformat(),
            )
            for entry in entries
        ]
        display.sort(key=lambda entry: entry.id)
        tips: dict[int, list[str]] = {}
        for ref, branch in self.connection.execute(
            "SELECT r.id,b.name FROM cli_branch b JOIN cli_ref r ON b.session=r.session AND b.node=r.node "
            "WHERE b.session=? ORDER BY b.name",
            (key,),
        ):
            tips.setdefault(ref, []).append(branch)
        return display, tips

    def history_dag(self) -> tuple[list[HistoryEntry], dict[int, list[str]]]:
        return self.history_dag_for(self.session_key)

    def history_depth(self) -> int:
        selected = self.selection(self.session_key)
        if selected is None:
            return 0
        count = 0
        cursor = None
        while True:
            page = self.backend.list_history(self.session_key, selected[1], cursor=cursor)
            count += len(page.items)
            cursor = page.next_cursor
            if cursor is None:
                return count

    def resolve_node(self, spec: str) -> str:
        key = self.session_key
        _, node = self.position()
        if not spec:
            return node
        sign = spec[0] if spec[0] in "+-" else ""
        digits = spec[1:] if sign else spec
        if not digits.isdigit() or int(digits) == 0:
            raise ValueError("History reference must be a non-zero number")
        steps = int(digits)
        if not sign:
            row = self.connection.execute("SELECT node FROM cli_ref WHERE session=? AND id=?", (key, steps)).fetchone()
            if row is None:
                raise ValueError(f"History entry {steps} not found in this session")
            return row[0]
        for index in range(steps):
            if sign == "-":
                parent = self.backend.get_node(key, node).parent_id
                if parent is None:
                    raise ValueError(f"Cannot go back {steps} steps: only {index} ancestors available")
                node = parent
            else:
                descendants = self.backend.list_children(key, node)
                children = list(descendants.items)
                while descendants.next_cursor:
                    descendants = self.backend.list_children(key, node, cursor=descendants.next_cursor)
                    children.extend(descendants.items)
                candidates = [
                    item for item in children if item.kind != "operation-pending" and item.data.get("image_uuid")
                ]
                if not candidates:
                    raise ValueError(f"Cannot go forward {steps} steps: only {index} children available")
                node = max(candidates, key=lambda item: (entry_from_node(key, item).created_at, item.id)).id
        return node

    def resolve_history_spec(self, spec: str) -> HistoryEntry:
        return self.view(self.session_key, self.resolve_node(spec))

    def move(self, spec: str) -> HistoryEntry:
        with self.write():
            branch, _ = self.position()
            node = self.resolve_node(spec)
            self.register(self.session_key, node)
            self.connection.execute(
                "UPDATE cli_branch SET node=? WHERE session=? AND name=?", (node, self.session_key, branch)
            )
            return self.view(self.session_key, node)

    def navigate(self, target: int) -> HistoryEntry:
        return self.move(str(target))

    def rollback(self, n: int = 1) -> HistoryEntry:
        if n < 1:
            raise ValueError("Rollback steps must be >= 1")
        return self.move(f"-{n}")

    def navigate_forward(self, steps: int) -> HistoryEntry:
        return self.move(f"+{steps}")

    def tip_history_id(self) -> int:
        return self.resolve_history_spec("").id

    def list_branches(self) -> list[tuple[str, bool]]:
        return [
            (name, bool(active))
            for name, active in self.connection.execute(
                "SELECT name,active FROM cli_branch WHERE session=? ORDER BY name", (self.session_key,)
            )
        ]

    def create_branch(self, name: str, from_branch: str | None = None) -> None:
        with self.write():
            source = from_branch or self.position()[0]
            key = self.session_key
            row = self.connection.execute(
                "SELECT node FROM cli_branch WHERE session=? AND name=?", (key, source)
            ).fetchone()
            if row is None:
                raise ValueError(f"Source branch {source!r} does not exist")
            try:
                self.connection.execute("INSERT INTO cli_branch VALUES(?,?,?,0)", (key, name, row[0]))
            except sqlite3.IntegrityError as exc:
                raise ValueError(f"Branch {name!r} already exists") from exc

    def switch_branch(self, name: str) -> HistoryEntry:
        with self.write():
            key = self.session_key
            self.connection.execute("UPDATE cli_branch SET active=0 WHERE session=? AND active=1", (key,))
            if not self.connection.execute(
                "UPDATE cli_branch SET active=1 WHERE session=? AND name=?", (key, name)
            ).rowcount:
                raise ValueError(f"Branch {name!r} does not exist")
            return self.resolve_history_spec("")

    def delete_branch(self, name: str) -> None:
        with self.write():
            if self.position()[0] == name:
                raise ValueError("Cannot delete the active branch")
            if not self.connection.execute(
                "DELETE FROM cli_branch WHERE session=? AND name=?", (self.session_key, name)
            ).rowcount:
                raise ValueError(f"Branch {name!r} does not exist")

    def prune_branches(self) -> list[str]:
        removed = [
            name
            for name, active in self.list_branches()
            if not active and name.startswith(("disposable-", "detached-"))
        ]
        for name in removed:
            self.delete_branch(name)
        return removed

    def create_operation_branch(self, operation_uuid: str, *, disposable: bool, node_id: str, title: str = "") -> str:
        name = ("disposable-" if disposable else "detached-") + operation_uuid
        key = self.session_key
        marker_id = "cli:" + name
        with self.write():
            if self.backend.get_nodes(key, (marker_id,))[0] is None:
                source = self.entry(key, node_id)
                marker = entry_node(
                    node_id=marker_id,
                    parent_id=node_id,
                    kind="run-disposable" if disposable else "run-detached",
                    image_uuid=source.image_uuid,
                    operation_uuid=operation_uuid,
                    title=title,
                    created_at=time.time(),
                    cwd=source.cwd,
                    env=source.env,
                    network_enabled=source.network_enabled,
                    network_policy_uuids=source.network_policy_uuids,
                    resources_limits=source.resources_limits,
                    swap=source.swap,
                    swap_ratio=source.swap_ratio,
                )
                self.backend.append(key, marker)
            self.register(key, marker_id)
            self.connection.execute("INSERT OR IGNORE INTO cli_branch VALUES(?,?,?,0)", (key, name, marker_id))
        return name

    def get_cwd(self) -> str:
        session = self.session
        return session.cwd if session else ""

    def resolve_path(self, path: str) -> str:
        return posixpath.normpath(posixpath.join(self.get_cwd() or "/", path))

    def set_cwd(self, cwd: str) -> None:
        with self.write():
            if value := self.session:
                self.append_image(value.current_image, "cd", cwd, "")

    def get_env(self) -> dict[str, str | None]:
        return dict(self.connection.execute("SELECT name,value FROM cli_env WHERE session=?", (self.session_key,)))

    def update_env(self, values: dict[str, str | None]) -> None:
        with self.write():
            for key, value in values.items():
                if value is None:
                    self.connection.execute("DELETE FROM cli_env WHERE session=? AND name=?", (self.session_key, key))
                else:
                    self.connection.execute(
                        "INSERT OR REPLACE INTO cli_env VALUES(?,?,?)", (self.session_key, key, value)
                    )

    def set_env(self, key: str, value: str) -> None:
        self.update_env({key: value})

    def unset_env(self, *keys: str) -> None:
        self.update_env(dict.fromkeys(keys))

    def pending_files(self) -> list[PendingFile]:
        if self.session is None:
            return []
        return [
            PendingFile(item.path, item.uuid, item.uid, item.gid, None if item.mode is None else f"{item.mode:04o}")
            for item in self.open_session(CLIENT.get()).pending_files()
        ]

    def load_shell_history(self) -> list[str]:
        return load_shell_history(self.connection, self.session_key)

    def add_shell_history(self, line: str) -> None:
        add_shell_history(self.connection, self.session_key, line)

    def trim_shell_history(self) -> None:
        trim_shell_history(self.connection, self.session_key)


def get_session_key(profile_name: str, override: str | None = None) -> str:
    if override:
        return override

    env = os.environ.get("CONTREE_SESSION")
    if env:
        return env

    base = Path.cwd().name or "session"
    ppid = os.getppid()
    try:
        tty = os.ttyname(sys.stdin.fileno())
        tty_part = tty.replace("/", "_")
    except (OSError, AttributeError):
        tty_part = "notty"
    stable = uuid.uuid5(uuid.NAMESPACE_OID, f"{profile_name}_{ppid}_{tty_part}")
    suffix = stable.hex[:8]
    return f"{base}+{suffix}"
