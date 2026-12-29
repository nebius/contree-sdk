"""Store reusable results in typed trees using the public Store contract."""

from __future__ import annotations

import hashlib
import time
from math import inf, nextafter
from typing import cast

from contree_sdk.store import AsyncStore, JSONValue, Node, SyncStore
from contree_sdk.store.ttl import expiration


def result_tree(namespace: str, fingerprint: str) -> str:
    return namespace + "/" + hashlib.sha256(fingerprint.encode()).hexdigest()


def result_order(node: Node) -> tuple[float, str]:
    return cast("float", node.data["recorded_at"]), node.id


def _latest_result_node(store: SyncStore, session_id: str) -> Node | None:
    if store.get_session(session_id) is None:
        return None
    candidate = None
    cursor = None
    while True:
        page = store.list_nodes(session_id, kind="result", cursor=cursor)
        for node in page.items:
            if node.data["expires_at"] is not None and cast("float", node.data["expires_at"]) <= time.time():
                continue
            if candidate is None or result_order(node) > result_order(candidate):
                candidate = node
        cursor = page.next_cursor
        if cursor is None:
            break
    return candidate


def lookup_result(store: SyncStore, namespace: str, fingerprint: str) -> dict[str, JSONValue] | None:
    candidate = _latest_result_node(store, result_tree(namespace, fingerprint))
    return cast("dict[str, JSONValue]", candidate.data["value"]) if candidate is not None else None


def _result_node(
    data: dict[str, JSONValue], recorded_at: float, expires_at: float | None, previous: Node | None
) -> Node:
    if previous is not None:
        # Keep sequential updates ordered even when the wall clock repeats or moves backward.
        recorded_at = max(recorded_at, nextafter(result_order(previous)[0], inf))
    return Node(
        parent_id="root", kind="result", data={"value": data, "recorded_at": recorded_at, "expires_at": expires_at}
    )


def remember_result(
    store: SyncStore,
    namespace: str,
    fingerprint: str,
    data: dict[str, JSONValue],
    *,
    ttl: float | None = None,
    order_after_existing: bool = False,
) -> None:
    now = time.time()
    expires_at = expiration(ttl, now)
    session_id = result_tree(namespace, fingerprint)
    if ttl == 0:
        store.delete_session(session_id)
        return
    previous = _latest_result_node(store, session_id) if order_after_existing else None
    store.create_session(session_id, kind="upload-cache", ttl=ttl)
    store.append(session_id, Node(id="root", parent_id=None, kind="input", data={"fingerprint": fingerprint}))
    store.append(
        session_id,
        _result_node(data, now, expires_at, previous),
    )
    store.set_session_ttl(session_id, ttl)


async def _async_latest_result_node(store: AsyncStore, session_id: str) -> Node | None:
    if await store.get_session(session_id) is None:
        return None
    candidate = None
    cursor = None
    while True:
        page = await store.list_nodes(session_id, kind="result", cursor=cursor)
        for node in page.items:
            if node.data["expires_at"] is not None and cast("float", node.data["expires_at"]) <= time.time():
                continue
            if candidate is None or result_order(node) > result_order(candidate):
                candidate = node
        cursor = page.next_cursor
        if cursor is None:
            break
    return candidate


async def async_lookup_result(store: AsyncStore, namespace: str, fingerprint: str) -> dict[str, JSONValue] | None:
    candidate = await _async_latest_result_node(store, result_tree(namespace, fingerprint))
    return cast("dict[str, JSONValue]", candidate.data["value"]) if candidate is not None else None


async def async_remember_result(
    store: AsyncStore,
    namespace: str,
    fingerprint: str,
    data: dict[str, JSONValue],
    *,
    ttl: float | None = None,
    order_after_existing: bool = False,
) -> None:
    now = time.time()
    expires_at = expiration(ttl, now)
    session_id = result_tree(namespace, fingerprint)
    if ttl == 0:
        await store.delete_session(session_id)
        return
    previous = await _async_latest_result_node(store, session_id) if order_after_existing else None
    await store.create_session(session_id, kind="upload-cache", ttl=ttl)
    await store.append(session_id, Node(id="root", parent_id=None, kind="input", data={"fingerprint": fingerprint}))
    await store.append(
        session_id,
        _result_node(data, now, expires_at, previous),
    )
    await store.set_session_ttl(session_id, ttl)
