"""Import and build sandbox images with managed clients.

Each helper returns a ConTree image UUID for create_sandbox_session. Connection
settings follow the sandbox factory. Supplied clients and stores remain
caller-owned; helpers close only the resources they create.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable, Mapping
from contextlib import suppress
from pathlib import Path
from types import EllipsisType
from typing import Any, Literal

from contree_client.exceptions import NotFoundError
from contree_client.models import ImageImportRegistry, OperationResponse, OperationStatus
from contree_client.profiles import Profile
from contree_client.types import ContreeAsyncClient, ContreeSyncClient

from contree_sdk.connection import ConnectionConfig, owned_resources, owned_resources_async
from contree_sdk.docker import BuildEvent, BuildStepEvent, ContreeAsyncDockerBuilder, ContreeDockerBuilder
from contree_sdk.docker.context import BUILD_TIMEOUT_DEFAULT
from contree_sdk.docker.parser import make_session_key
from contree_sdk.docker.references import normalize_registry_url
from contree_sdk.exceptions import FailedOperationError
from contree_sdk.reuse import async_lookup_result, async_remember_result, lookup_result, remember_result
from contree_sdk.scope import StoreScope
from contree_sdk.session.cleanup import await_cleanup
from contree_sdk.store import AsyncSQLiteStore, AsyncStore, SyncSQLiteStore, SyncStore
from contree_sdk.store.ttl import validate_ttl


ImportPolicy = Literal["always", "never", "missing"]
IMPORT_CACHE_TTL = 3600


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


def derive_import_tag(ref: str) -> str:
    """Derive a ConTree tag from a registry reference.

    Returns:
        The reference without the Docker scheme, a dotted registry host, or
        a leading `library/`. The source tag is preserved, and digest
        references use `-` in place of `@`.

    """
    name = ref.removeprefix("docker://")
    host, slash, path = name.partition("/")
    if slash and "." in host:
        name = path
    return name.removeprefix("library/").replace("@", "-")


def _registry_request_from_source(source: str | ImageImportRegistry) -> ImageImportRegistry:
    if isinstance(source, ImageImportRegistry):
        return source
    if not source.strip():
        raise ValueError("image source must not be empty")
    return ImageImportRegistry(url=normalize_registry_url(source))


def _prepare_image_import(
    source: str | ImageImportRegistry, tag: str | EllipsisType | None, import_policy: ImportPolicy, timeout: int
) -> tuple[ImageImportRegistry, str | None]:
    if import_policy not in {"always", "never", "missing"}:
        raise ValueError("import_policy must be 'always', 'never' or 'missing'")
    if timeout <= 0:
        raise ValueError("timeout must be positive")
    registry = _registry_request_from_source(source)
    if import_policy == "never" and tag is None:
        raise NotFoundError(404, "Cannot look up an image with tag=None and import_policy='never'")
    if tag is ...:
        ref = source if isinstance(source, str) else source.url
        tag = derive_import_tag(ref)
    return registry, tag


def _require_imported_image_uuid(operation_id: str, response: OperationResponse) -> str:
    if (
        response.status != OperationStatus.SUCCESS
        or not isinstance(response.result_image_uuid, str)
        or not response.result_image_uuid
    ):
        error = response.error if isinstance(response.error, str) else "image import produced no image"
        raise FailedOperationError(operation_id, error)
    return response.result_image_uuid


def _sync_import_image_and_wait(
    client: ContreeSyncClient, registry: ImageImportRegistry, tag: str | None, timeout: int
) -> str:
    operation_id = client.import_image(registry, tag=tag, timeout=timeout)
    try:
        response = client.wait_operation(operation_id, timeout=timeout)
    except BaseException:
        with suppress(Exception):
            client.cancel_operation(operation_id)
        raise
    return _require_imported_image_uuid(operation_id, response)


def sync_import_image(  # noqa: PLR0913 - explicit connection and import options
    source: str | ImageImportRegistry,
    *,
    tag: str | EllipsisType | None = ...,
    timeout: int = 300,
    import_policy: ImportPolicy = "missing",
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
    """Reuse or import a ConTree image and return its UUID.

    ``import_policy="missing"`` (default) looks up the tag in the local cache, then in ConTree.
    It imports the image if both lookups miss. ``"always"`` imports on every call.
    ``"never"`` raises ``NotFoundError`` if both lookups miss.
    Pass ``no_cache=True`` to skip reading and writing the Store for this call.

    Omit ``tag`` or pass ``...`` to derive a tag from the source. A string selects an exact tag.
    With ``tag=None``, ``"missing"`` and ``"always"`` import without a tag or cache entry.
    ``"never"`` raises ``NotFoundError`` immediately. Supply private registry credentials
    through ``ImageImportRegistry``.

    The default cache stores UUIDs for one hour in ``images.sqlite3`` under the XDG
    cache directory. Set ``cache_dir`` to change the directory or pass a ``SyncStore``
    via ``store`` to use another backend. See :ref:`image-import-cache`.

    Timeout or interruption after submission requests cancellation of the import operation.
    Import failure or a missing result image raises FailedOperationError.

    Returns:
        The ConTree image UUID.

    Raises:
        TypeError: The supplied store does not implement SyncStore.
        NotFoundError: The image is missing and ``import_policy="never"``.

    """
    registry, import_tag = _prepare_image_import(source, tag, import_policy, timeout)
    validate_ttl(cache_ttl)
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
        if import_tag is None:
            return _sync_import_image_and_wait(active_client, registry, None, timeout)
        if no_cache:
            active_store = None
        elif store is not None:
            active_store = store
        else:
            active_store = SyncSQLiteStore(image_cache_directory(cache_dir) / "images.sqlite3")
            stack.callback(active_store.close)
        if active_store is not None:
            namespace = StoreScope.from_client(active_client).namespace("image-import-tag")

        image_uuid = None
        if import_policy != "always":
            if active_store is not None:
                record = lookup_result(active_store, namespace, import_tag)
                if record and isinstance(cached := record.get("image_uuid"), str):
                    return cached
            with suppress(NotFoundError):
                image_uuid = active_client.inspect_find_image_by_tag(import_tag)
            if import_policy == "never" and image_uuid is None:
                raise NotFoundError(404, f"No cached or tagged image for {import_tag!r}")
        if image_uuid is None:
            image_uuid = _sync_import_image_and_wait(active_client, registry, import_tag, timeout)
        if active_store is not None:
            remember_result(
                active_store,
                namespace,
                import_tag,
                {"image_uuid": image_uuid},
                ttl=cache_ttl,
                order_after_existing=True,
            )
        return image_uuid


async def _async_import_image_and_wait(
    client: ContreeAsyncClient, registry: ImageImportRegistry, tag: str | None, timeout: int
) -> str:
    operation_id = await client.import_image(registry, tag=tag, timeout=timeout)
    try:
        response = await client.wait_operation(operation_id, timeout=timeout)
    except BaseException:
        with suppress(Exception, asyncio.CancelledError):
            await await_cleanup(client.cancel_operation(operation_id))
        raise
    return _require_imported_image_uuid(operation_id, response)


async def async_import_image(  # noqa: PLR0913 - explicit connection and import options
    source: str | ImageImportRegistry,
    *,
    tag: str | EllipsisType | None = ...,
    timeout: int = 300,
    import_policy: ImportPolicy = "missing",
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
    """Reuse or import a ConTree image and return its UUID.

    ``import_policy="missing"`` (default) looks up the tag in the local cache, then in ConTree.
    It imports the image if both lookups miss. ``"always"`` imports on every call.
    ``"never"`` raises ``NotFoundError`` if both lookups miss.
    Pass ``no_cache=True`` to skip reading and writing the Store for this call.

    Omit ``tag`` or pass ``...`` to derive a tag from the source. A string selects an exact tag.
    With ``tag=None``, ``"missing"`` and ``"always"`` import without a tag or cache entry.
    ``"never"`` raises ``NotFoundError`` immediately. Supply private registry credentials
    through ``ImageImportRegistry``.

    The default cache stores UUIDs for one hour in ``images.sqlite3`` under the XDG
    cache directory. Set ``cache_dir`` to change the directory or pass an ``AsyncStore``
    via ``store`` to use another backend. See :ref:`image-import-cache`.

    Timeout or interruption after submission requests cancellation of the import operation.
    Import failure or a missing result image raises FailedOperationError.

    Returns:
        The ConTree image UUID.

    Raises:
        TypeError: The supplied store does not implement AsyncStore.
        NotFoundError: The image is missing and ``import_policy="never"``.

    """
    registry, import_tag = _prepare_image_import(source, tag, import_policy, timeout)
    validate_ttl(cache_ttl)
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
        if import_tag is None:
            return await _async_import_image_and_wait(active_client, registry, None, timeout)
        if no_cache:
            active_store = None
        elif store is not None:
            active_store = store
        else:
            active_store = AsyncSQLiteStore(image_cache_directory(cache_dir) / "images.sqlite3")
            stack.push_async_callback(active_store.close)
        if active_store is not None:
            namespace = StoreScope.from_client(active_client).namespace("image-import-tag")

        image_uuid = None
        if import_policy != "always":
            if active_store is not None:
                record = await async_lookup_result(active_store, namespace, import_tag)
                if record and isinstance(cached := record.get("image_uuid"), str):
                    return cached
            with suppress(NotFoundError):
                image_uuid = await active_client.inspect_find_image_by_tag(import_tag)
            if import_policy == "never" and image_uuid is None:
                raise NotFoundError(404, f"No cached or tagged image for {import_tag!r}")
        if image_uuid is None:
            image_uuid = await _async_import_image_and_wait(active_client, registry, import_tag, timeout)
        if active_store is not None:
            await async_remember_result(
                active_store,
                namespace,
                import_tag,
                {"image_uuid": image_uuid},
                ttl=cache_ttl,
                order_after_existing=True,
            )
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
