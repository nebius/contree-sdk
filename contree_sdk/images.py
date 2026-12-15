"""Import and build sandbox images with managed clients and persistent caches.

Each helper returns a ConTree image UUID for create_sandbox_session. Connection
settings follow the sandbox factory. Supplied clients and stores remain
caller-owned; helpers close only the resources they create.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, Literal

from contree_client.exceptions import NotFoundError
from contree_client.models import ImageImportRegistry, OperationResponse, OperationStatus
from contree_client.profiles import Profile
from contree_client.types import ContreeAsyncClient, ContreeSyncClient

from contree_sdk.connection import ConnectionConfig, owned_resources, owned_resources_async
from contree_sdk.docker import BuildEvent, BuildStepEvent, ContreeAsyncDockerBuilder, ContreeDockerBuilder
from contree_sdk.docker.context import BUILD_TIMEOUT_DEFAULT
from contree_sdk.docker.parser import make_session_key
from contree_sdk.docker.registry import RegistryReference
from contree_sdk.exceptions import FailedOperationError
from contree_sdk.reuse import async_lookup_result, async_remember_result, lookup_result, remember_result
from contree_sdk.scope import StoreScope
from contree_sdk.session.cleanup import await_cleanup
from contree_sdk.store import AsyncSQLiteStore, AsyncStore, SyncSQLiteStore, SyncStore
from contree_sdk.store.ttl import expiration


IMPORT_CACHE_TTL = 3600
MAX_IMAGE_TAG_LENGTH = 256
IMAGE_TAG_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*(?:[:/.][A-Za-z0-9_-]+)*")


def image_cache_directory(cache_dir: str | Path | None = None) -> Path:
    """Select the image store directory without creating it.

    Returns:
        The explicit directory or $XDG_CACHE_HOME/contree (default ~/.cache/contree).

    """
    if cache_dir is not None:
        return Path(cache_dir).expanduser()
    configured = os.environ.get("XDG_CACHE_HOME")
    root = Path(configured) if configured else Path.home() / ".cache"
    if not root.is_absolute():
        root = Path.home() / ".cache"
    return root / "contree"


def _import_key(registry: ImageImportRegistry, cache_tag: str) -> str:
    # Hash registry credentials as well; never persist them in keys or records.
    value = json.dumps(asdict(replace(registry, url=cache_tag)), sort_keys=True, default=repr)
    return hashlib.sha256(value.encode()).hexdigest()


def _import_result(operation_id: str, response: OperationResponse) -> str:
    if (
        response.status != OperationStatus.SUCCESS
        or not isinstance(response.result_image_uuid, str)
        or not response.result_image_uuid
    ):
        error = response.error if isinstance(response.error, str) else "image import produced no image"
        raise FailedOperationError(operation_id, error)
    return response.result_image_uuid


def import_cache_tag(name: str) -> str:
    if len(name) <= MAX_IMAGE_TAG_LENGTH and IMAGE_TAG_PATTERN.fullmatch(name):
        return name
    return "sdk-import-sha256-" + hashlib.sha256(name.encode()).hexdigest()


def sync_import_registry(
    client: ContreeSyncClient, registry: ImageImportRegistry, tag: str | None, timeout: int
) -> str:
    operation_id = client.import_image(registry, tag=tag, timeout=timeout)
    try:
        response = client.wait_operation(operation_id, timeout=timeout)
    except BaseException:
        with suppress(Exception):
            client.cancel_operation(operation_id)
        raise
    return _import_result(operation_id, response)


def sync_resolve_import(
    client: ContreeSyncClient, ref: RegistryReference, cache_tag: str, timeout: int, *, refresh: bool
) -> str:
    if not refresh:
        with suppress(NotFoundError):
            return client.inspect_find_image_by_tag(cache_tag)

    digest_tag = ref.sync_resolve_digest(timeout)
    image_uuid = None
    with suppress(NotFoundError):
        image_uuid = client.inspect_find_image_by_tag(digest_tag)
    if image_uuid is None:
        image_uuid = sync_import_registry(client, ref.pinned(digest_tag), digest_tag, timeout)
    client.update_image_tag(image_uuid, cache_tag)
    return image_uuid


def sync_import_image(  # noqa: PLR0913 - explicit connection and import options
    source: str | ImageImportRegistry,
    *,
    tag: str | None = None,
    timeout: int = 300,
    no_cache: bool = False,
    store: SyncStore | None = None,
    cache_dir: str | Path | None = None,
    cache_ttl: float | None = IMPORT_CACHE_TTL,
    url: str | None = None,
    project: str | None = None,
    token: str | None = None,
    auth_type: Literal["iam", "jwt"] | None = None,
    profile: Profile | str | None = None,
    config_path: str | Path | None = None,
    client: ContreeSyncClient | None = None,
    client_type: type[ContreeSyncClient] | None = None,
    **client_kwargs: Any,
) -> str:
    """Import a registry image and wait for a usable filesystem image.

    Registry names such as alpine:latest and docker:// URLs are accepted. Pass
    ImageImportRegistry for registry credentials. By default, the SDK looks
    up the source tag in the local cache and verifies that the cached image
    is available. If absent, it looks up the source tag in ConTree before
    resolving the registry digest and importing the pinned image if needed.
    no_cache=True skips both source-tag lookups and checks the current digest
    in ConTree. An explicit tag adds an alias to the result.

    The default SQLite cache stores UUIDs on this machine under
    $XDG_CACHE_HOME/contree (default ~/.cache/contree) for one hour.
    Use cache_dir or cache_ttl to configure it, or pass a custom SyncStore
    via store (see the image import guide). Timeout or
    interruption after submission requests cancellation of the import operation.
    Import failure or a missing result image raises FailedOperationError.

    Returns:
        The imported ConTree image UUID.

    Raises:
        TypeError: A supplied component uses the wrong execution mode.
        ValueError: The source, timeout, TTL, or connection settings are invalid.

    """
    ref = RegistryReference.parse(source)
    expiration(cache_ttl, 0)
    cache_tag = import_cache_tag(ref.name)
    if timeout <= 0:
        raise ValueError("timeout must be positive")
    if store is not None and not isinstance(store, SyncStore):
        raise TypeError("store must implement SyncStore")
    connection = ConnectionConfig(
        url=url,
        project=project,
        token=token,
        auth_type=auth_type,
        profile=profile,
        config_path=config_path,
        client=client,
        client_type=client_type,
        client_kwargs=client_kwargs,
    )
    with owned_resources() as stack:
        active_client = connection.open_sync(stack)
        active_store = store
        if active_store is None:
            active_store = SyncSQLiteStore(image_cache_directory(cache_dir) / "images.sqlite3")
            stack.callback(active_store.close)
        namespace = StoreScope.from_client(active_client).namespace("image-import-tag")
        key = _import_key(ref.source, cache_tag)
        image_uuid = None
        if not no_cache and cache_ttl != 0:
            record = lookup_result(active_store, namespace, key)
            cached = None if record is None else record.get("image_uuid")
            if isinstance(cached, str) and cached and active_client.check_image_archive(cached, "/"):
                image_uuid = cached
        if image_uuid is None:
            image_uuid = sync_resolve_import(active_client, ref, cache_tag, timeout, refresh=no_cache)
            remember_result(active_store, namespace, key, {"image_uuid": image_uuid}, ttl=cache_ttl)
        if tag is not None and tag != cache_tag:
            active_client.update_image_tag(image_uuid, tag)
        return image_uuid


async def async_import_registry(
    client: ContreeAsyncClient, registry: ImageImportRegistry, tag: str | None, timeout: int
) -> str:
    operation_id = await client.import_image(registry, tag=tag, timeout=timeout)
    try:
        response = await client.wait_operation(operation_id, timeout=timeout)
    except BaseException:
        with suppress(Exception, asyncio.CancelledError):
            await await_cleanup(client.cancel_operation(operation_id))
        raise
    return _import_result(operation_id, response)


async def async_resolve_import(
    client: ContreeAsyncClient, ref: RegistryReference, cache_tag: str, timeout: int, *, refresh: bool
) -> str:
    if not refresh:
        with suppress(NotFoundError):
            return await client.inspect_find_image_by_tag(cache_tag)

    digest_tag = await ref.async_resolve_digest(timeout)
    image_uuid = None
    with suppress(NotFoundError):
        image_uuid = await client.inspect_find_image_by_tag(digest_tag)
    if image_uuid is None:
        image_uuid = await async_import_registry(client, ref.pinned(digest_tag), digest_tag, timeout)
    await client.update_image_tag(image_uuid, cache_tag)
    return image_uuid


async def async_import_image(  # noqa: PLR0913 - explicit connection and import options
    source: str | ImageImportRegistry,
    *,
    tag: str | None = None,
    timeout: int = 300,
    no_cache: bool = False,
    store: AsyncStore | None = None,
    cache_dir: str | Path | None = None,
    cache_ttl: float | None = IMPORT_CACHE_TTL,
    url: str | None = None,
    project: str | None = None,
    token: str | None = None,
    auth_type: Literal["iam", "jwt"] | None = None,
    profile: Profile | str | None = None,
    config_path: str | Path | None = None,
    client: ContreeAsyncClient | None = None,
    client_type: type[ContreeAsyncClient] | None = None,
    **client_kwargs: Any,
) -> str:
    """Import a registry image and wait for a usable filesystem image.

    Registry names such as alpine:latest and docker:// URLs are accepted. Pass
    ImageImportRegistry for registry credentials. By default, the SDK looks
    up the source tag in the local cache and verifies that the cached image
    is available. If absent, it looks up the source tag in ConTree before
    resolving the registry digest and importing the pinned image if needed.
    no_cache=True skips both source-tag lookups and checks the current digest
    in ConTree. An explicit tag adds an alias to the result.

    The default SQLite cache stores UUIDs on this machine under
    $XDG_CACHE_HOME/contree (default ~/.cache/contree) for one hour.
    Use cache_dir or cache_ttl to configure it, or pass a custom AsyncStore
    via store (see the image import guide). Timeout or
    interruption after submission requests cancellation of the import operation.
    Import failure or a missing result image raises FailedOperationError.

    Returns:
        The imported ConTree image UUID.

    Raises:
        TypeError: A supplied component uses the wrong execution mode.
        ValueError: The source, timeout, TTL, or connection settings are invalid.

    """
    ref = RegistryReference.parse(source)
    expiration(cache_ttl, 0)
    cache_tag = import_cache_tag(ref.name)
    if timeout <= 0:
        raise ValueError("timeout must be positive")
    if store is not None and not isinstance(store, AsyncStore):
        raise TypeError("store must implement AsyncStore")
    connection = ConnectionConfig(
        url=url,
        project=project,
        token=token,
        auth_type=auth_type,
        profile=profile,
        config_path=config_path,
        client=client,
        client_type=client_type,
        client_kwargs=client_kwargs,
    )
    async with owned_resources_async() as stack:
        active_client = await connection.open_async(stack)
        active_store = store
        if active_store is None:
            active_store = AsyncSQLiteStore(image_cache_directory(cache_dir) / "images.sqlite3")
            stack.push_async_callback(active_store.close)
        namespace = StoreScope.from_client(active_client).namespace("image-import-tag")
        key = _import_key(ref.source, cache_tag)
        image_uuid = None
        if not no_cache and cache_ttl != 0:
            record = await async_lookup_result(active_store, namespace, key)
            cached = None if record is None else record.get("image_uuid")
            if isinstance(cached, str) and cached and await active_client.check_image_archive(cached, "/"):
                image_uuid = cached
        if image_uuid is None:
            image_uuid = await async_resolve_import(active_client, ref, cache_tag, timeout, refresh=no_cache)
            await async_remember_result(active_store, namespace, key, {"image_uuid": image_uuid}, ttl=cache_ttl)
        if tag is not None and tag != cache_tag:
            await active_client.update_image_tag(image_uuid, tag)
        return image_uuid


def sync_build_image(  # noqa: PLR0913 - explicit connection and build options
    context: str | Path,
    *,
    dockerfile: str | Path | None = None,
    tag: str | None = None,
    build_args: dict[str, str] | None = None,
    no_cache: bool = False,
    timeout: int = BUILD_TIMEOUT_DEFAULT,
    session_id: str | None = None,
    store: SyncStore | None = None,
    cache_dir: str | Path | None = None,
    on_event: Callable[[BuildEvent], None] | None = None,
    on_step: Callable[[BuildStepEvent], None] | None = None,
    builder_type: type[ContreeDockerBuilder] = ContreeDockerBuilder,
    builder_kwargs: Mapping[str, Any] | None = None,
    url: str | None = None,
    project: str | None = None,
    token: str | None = None,
    auth_type: Literal["iam", "jwt"] | None = None,
    profile: Profile | str | None = None,
    config_path: str | Path | None = None,
    client: ContreeSyncClient | None = None,
    client_type: type[ContreeSyncClient] | None = None,
    **client_kwargs: Any,
) -> str:
    """Build a Dockerfile with persistent layer history and upload caching.

    The default Dockerfile is context/Dockerfile. A SQLite store in the XDG
    cache directory holds history and reusable results unless supplied explicitly.
    no_cache=True disables layer reuse; content-addressed uploads remain cached.
    Use builder_type and builder_kwargs to extend the existing Docker builder.
    The connection scope is part of the default build session identity.
    Invalid inputs raise ValueError; failed build steps raise DockerBuildError.

    Returns:
        The built ConTree filesystem image UUID.

    Raises:
        TypeError: A supplied component uses the wrong execution mode.

    """
    if store is not None and not isinstance(store, SyncStore):
        raise TypeError("store must implement SyncStore")
    if not isinstance(builder_type, type) or not issubclass(builder_type, ContreeDockerBuilder):
        raise TypeError("builder_type must extend ContreeDockerBuilder")
    connection = ConnectionConfig(
        url=url,
        project=project,
        token=token,
        auth_type=auth_type,
        profile=profile,
        config_path=config_path,
        client=client,
        client_type=client_type,
        client_kwargs=client_kwargs,
    )
    options = dict(builder_kwargs or {})
    for name in ("client", "store"):
        options.pop(name, None)
    with owned_resources() as stack:
        active_client = connection.open_sync(stack)
        directory = image_cache_directory(cache_dir)
        active_store = store
        if active_store is None:
            active_store = SyncSQLiteStore(directory / "images.sqlite3")
            stack.callback(active_store.close)
        selected_id = session_id
        if selected_id is None:
            resolved = Path(context).resolve()
            selected_id = f"{make_session_key(resolved)}:{StoreScope.from_client(active_client).digest}"
        builder = builder_type(active_client, store=active_store, **options)
        return builder.build(
            context,
            dockerfile=dockerfile,
            tag=tag,
            build_args=build_args,
            no_cache=no_cache,
            timeout=timeout,
            session_id=selected_id,
            on_event=on_event,
            on_step=on_step,
        )


async def async_build_image(  # noqa: PLR0913 - explicit connection and build options
    context: str | Path,
    *,
    dockerfile: str | Path | None = None,
    tag: str | None = None,
    build_args: dict[str, str] | None = None,
    no_cache: bool = False,
    timeout: int = BUILD_TIMEOUT_DEFAULT,
    session_id: str | None = None,
    store: AsyncStore | None = None,
    cache_dir: str | Path | None = None,
    on_event: Callable[[BuildEvent], object] | None = None,
    on_step: Callable[[BuildStepEvent], object] | None = None,
    builder_type: type[ContreeAsyncDockerBuilder] = ContreeAsyncDockerBuilder,
    builder_kwargs: Mapping[str, Any] | None = None,
    url: str | None = None,
    project: str | None = None,
    token: str | None = None,
    auth_type: Literal["iam", "jwt"] | None = None,
    profile: Profile | str | None = None,
    config_path: str | Path | None = None,
    client: ContreeAsyncClient | None = None,
    client_type: type[ContreeAsyncClient] | None = None,
    **client_kwargs: Any,
) -> str:
    """Build a Dockerfile with persistent layer history and upload caching.

    The default Dockerfile is context/Dockerfile. A SQLite store in the XDG
    cache directory holds history and reusable results unless supplied explicitly.
    no_cache=True disables layer reuse; content-addressed uploads remain cached.
    Use builder_type and builder_kwargs to extend the existing Docker builder.
    The connection scope is part of the default build session identity.
    Invalid inputs raise ValueError; failed build steps raise DockerBuildError.

    Returns:
        The built ConTree filesystem image UUID.

    Raises:
        TypeError: A supplied component uses the wrong execution mode.

    """
    if store is not None and not isinstance(store, AsyncStore):
        raise TypeError("store must implement AsyncStore")
    if not isinstance(builder_type, type) or not issubclass(builder_type, ContreeAsyncDockerBuilder):
        raise TypeError("builder_type must extend ContreeAsyncDockerBuilder")
    connection = ConnectionConfig(
        url=url,
        project=project,
        token=token,
        auth_type=auth_type,
        profile=profile,
        config_path=config_path,
        client=client,
        client_type=client_type,
        client_kwargs=client_kwargs,
    )
    options = dict(builder_kwargs or {})
    for name in ("client", "store"):
        options.pop(name, None)
    async with owned_resources_async() as stack:
        active_client = await connection.open_async(stack)
        directory = image_cache_directory(cache_dir)
        active_store = store
        if active_store is None:
            active_store = AsyncSQLiteStore(directory / "images.sqlite3")
            stack.push_async_callback(active_store.close)
        selected_id = session_id
        if selected_id is None:
            resolved = await asyncio.to_thread(Path(context).resolve)
            selected_id = f"{make_session_key(resolved)}:{StoreScope.from_client(active_client).digest}"
        builder = builder_type(active_client, store=active_store, **options)
        return await builder.build(
            context,
            dockerfile=dockerfile,
            tag=tag,
            build_args=build_args,
            no_cache=no_cache,
            timeout=timeout,
            session_id=selected_id,
            on_event=on_event,
            on_step=on_step,
        )
