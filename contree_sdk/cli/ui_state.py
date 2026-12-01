"""Persist CLI completion data and readline history in the selected local session database."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator, MutableMapping


CacheKey = tuple[str, str]


class ImageCache(MutableMapping[CacheKey, object]):
    """Store JSON for CLI display and completion using a borrowed SQLite connection."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection
        connection.execute(
            "CREATE TABLE IF NOT EXISTS cli_cache "
            "(scope TEXT NOT NULL, kind TEXT NOT NULL, value TEXT NOT NULL, PRIMARY KEY(scope, kind))"
        )
        connection.execute(
            "CREATE TABLE IF NOT EXISTS cli_shell_history "
            "(id INTEGER PRIMARY KEY, session_key TEXT NOT NULL, line TEXT NOT NULL)"
        )
        connection.execute("CREATE INDEX IF NOT EXISTS cli_shell_session ON cli_shell_history(session_key, id)")

    def __getitem__(self, key: CacheKey) -> object:
        row = self.connection.execute("SELECT value FROM cli_cache WHERE scope=? AND kind=?", key).fetchone()
        if row is None:
            raise KeyError(key)
        return json.loads(row[0])

    def __setitem__(self, key: CacheKey, value: object) -> None:
        with self.connection:
            self.connection.execute("INSERT OR REPLACE INTO cli_cache VALUES (?, ?, ?)", (*key, json.dumps(value)))

    def __delitem__(self, key: CacheKey) -> None:
        with self.connection:
            cursor = self.connection.execute("DELETE FROM cli_cache WHERE scope=? AND kind=?", key)
            if not cursor.rowcount:
                raise KeyError(key)

    def __iter__(self) -> Iterator[CacheKey]:
        return iter(
            (scope, kind) for scope, kind in self.connection.execute("SELECT scope, kind FROM cli_cache").fetchall()
        )

    def __len__(self) -> int:
        return self.connection.execute("SELECT COUNT(*) FROM cli_cache").fetchone()[0]


def load_shell_history(connection: sqlite3.Connection, session_key: str) -> list[str]:
    rows = connection.execute("SELECT line FROM cli_shell_history WHERE session_key=? ORDER BY id", (session_key,))
    return [row[0] for row in rows]


def add_shell_history(connection: sqlite3.Connection, session_key: str, line: str) -> None:
    with connection:
        connection.execute("INSERT INTO cli_shell_history(session_key, line) VALUES (?, ?)", (session_key, line))


def trim_shell_history(connection: sqlite3.Connection, session_key: str) -> None:
    with connection:
        connection.execute(
            "DELETE FROM cli_shell_history WHERE session_key=? AND id < "
            "(SELECT id FROM cli_shell_history WHERE session_key=? ORDER BY id DESC LIMIT 1 OFFSET 9999)",
            (session_key, session_key),
        )
