---
icon: layer-group
---

# Import a Docker image

Use `sync_import_image` or `async_import_image` to import a registry image.
By default, the helper reuses an existing image with the same ConTree tag.
If it needs to import the image, it waits for completion. In either case,
it returns an image UUID for the sandbox factory.

An imported image can be the common starting point for several experiments.
{doc}`Work with a Session <session-model>` explains how to save changes, branch
from a checkpoint, and return to an earlier state.

Configure the endpoint, token, and AI project as described in
{ref}`sandbox-connection`. The registry must be reachable from the ConTree server.
The example imports Alpine through a Docker Hub mirror and assigns the ConTree
tag `alpine:latest`. Replace the registry URL with one available to your server.

## Import and run a command

Save either program as `import_image.py` and run it with Python. Both programs
wait for the import to finish, open a sandbox, and print `Hello from an imported image!`.
The helpers use the same connection configuration as the sandbox factory.

::::{tab} Sync

<!--
name: test_import_image; fixtures: sandbox_api, capsys
```python
from contree_client.exceptions import NotFoundError
from tests.unit.session.factories import operation_response

sandbox_api.command("Hello from an imported image!\n")
for client in (sandbox_api.sync, sandbox_api.async_client):
    client.mock("inspect_find_image_by_tag", error=NotFoundError(404, "missing"))
    client.mock("import_image", "operation-1")
    client.mock("wait_operation", operation_response(result_image_uuid="image-1"))
    client.mocks["resolve_image"].clear()
    client.mock("resolve_image", "image-1")
```
-->

```python
"""Import a registry image and run a command in a sandbox."""

from contree_sdk import create_sandbox_session, sync_import_image


def main() -> None:
    image = sync_import_image("docker://mirror.gcr.io/library/alpine:latest", tag="alpine:latest")
    with create_sandbox_session(image=image) as sandbox:
        result = sandbox.run("echo", args=["Hello from an imported image!"])
        print(result.stdout)


main()
```

<!--
name: test_import_image
```python
client = sandbox_api.sync
assert client.calls_for("import_image")[0].kwargs["tag"] == "alpine:latest"
assert not client.calls_for("update_image_tag")
assert client.calls_for("wait_operation")[0].args == ("operation-1",)
assert client.calls_for("spawn_instance")[0].kwargs["image"] == "image-1"
assert client.calls_for("operation_subprocess_create")[0].kwargs["args"] == ["Hello from an imported image!"]
assert capsys.readouterr().out == "Hello from an imported image!\n\n"
```
-->

::::

::::{tab} Async

<!--
name: test_import_image_async; fixtures: sandbox_api, capsys
```python
from contree_client.exceptions import NotFoundError
from tests.unit.session.factories import operation_response

sandbox_api.command("Hello from an imported image!\n")
for client in (sandbox_api.sync, sandbox_api.async_client):
    client.mock("inspect_find_image_by_tag", error=NotFoundError(404, "missing"))
    client.mock("import_image", "operation-1")
    client.mock("wait_operation", operation_response(result_image_uuid="image-1"))
    client.mocks["resolve_image"].clear()
    client.mock("resolve_image", "image-1")
```
-->

```python
import asyncio

from contree_sdk import create_sandbox_session, async_import_image


async def main() -> None:
    image = await async_import_image("docker://mirror.gcr.io/library/alpine:latest", tag="alpine:latest")
    async with create_sandbox_session(image=image) as sandbox:
        result = await sandbox.run("echo", args=["Hello from an imported image!"])
        print(result.stdout)


asyncio.run(main())
```

<!--
name: test_import_image_async
```python
client = sandbox_api.async_client
assert client.calls_for("import_image")[0].kwargs["tag"] == "alpine:latest"
assert not client.calls_for("update_image_tag")
assert client.calls_for("wait_operation")[0].args == ("operation-1",)
assert client.calls_for("spawn_instance")[0].kwargs["image"] == "image-1"
assert client.calls_for("operation_subprocess_create")[0].kwargs["args"] == ["Hello from an imported image!"]
assert capsys.readouterr().out == "Hello from an imported image!\n\n"
```
-->

::::

When an import is needed, the helper waits for it to finish. A failed import raises
`FailedOperationError`. Assigning an existing ConTree tag moves it to the imported image.

The import supplies a filesystem. It does not start the registry image's `CMD`
or `ENTRYPOINT`, and it does not apply its `WORKDIR`. Select the command and
working directory when running the sandbox.

## Choose when to import

The `"missing"` and `"never"` policies look up the ConTree tag in the local cache
first, then in ConTree if the cache has no entry.

| `pull`                | When to use it                                                                                                  |
| --------------------- | --------------------------------------------------------------------------------------------------------------- |
| `"missing"` (default) | Reuse the image if found. If both lookups miss, import it.                                                      |
| `"always"`            | Import on every call and refresh the cached UUID. Use this when a registry tag such as `latest` may have moved. |
| `"never"`             | Reuse an existing image. If both lookups miss, raise `NotFoundError`.                                           |

Pass `no_cache=True` to skip all Store reads and writes for this call. With
`"missing"` or `"never"`, the helper looks up the tag directly in ConTree.
With `"always"`, it imports the image and leaves the cached UUID untouched.

## Write a Docker URL

Pass the registry source as the first argument to `sync_import_image` or
`async_import_image`. A full URL has this form:

```text
docker://<registry>[:<port>]/<repository>:<tag>
```

Replace the angle-bracket placeholders; the port is optional. The repository
includes its namespace, such as `library/alpine` or `my-team/my-app`.

| Source URL                                             | Meaning                                                            |
| ------------------------------------------------------ | ------------------------------------------------------------------ |
| `docker://docker.io/library/alpine:latest`             | Official Alpine image on Docker Hub.                               |
| `docker://mirror.gcr.io/library/alpine:latest`         | The mirror used in the example above.                              |
| `docker://ghcr.io/my-team/my-app:v1`                   | An organization's image on GitHub Container Registry.              |
| `docker://registry.example.com:5000/my-team/my-app:v1` | A registry with an explicit port. Replace the host and repository. |

For Docker Hub official images, use the `library/` namespace. Keep the
`docker://` prefix when writing a full source URL; do not replace it with
`https://` or a registry's web page URL.

To select an exact registry manifest, replace `:<tag>` with
`@sha256:<64-hex-digit-digest>`. Copy the complete digest from the registry.
See the [Docker transport reference](https://github.com/containers/image/blob/main/docs/containers-transports.5.md#dockerdocker-reference)
for the underlying syntax.

String arguments also accept short names. The SDK expands `alpine` to
`docker://docker.io/library/alpine:latest`, `alpine:3.22` to
`docker://docker.io/library/alpine:3.22`, and `my-team/my-app:v1` to
`docker://docker.io/my-team/my-app:v1`. A string that starts with `docker://`
is passed through unchanged, so use the complete form shown above.

The source tag selects the registry image to import. The helper's `tag=` argument
assigns a separate ConTree tag to the result; these names can differ.
For private registries, pass credentials through `ImageImportRegistry` as
described under Configuration below.

### Choose a ConTree tag

With `tag="base"`, the helper looks up `base` when reusing an image.
Pass the tag as a Python argument because a `?tag=` suffix stays in the source URL.

If you omit `tag`, the helper derives it from the source as `contree images import`
does. For example, `alpine` and `alpine:latest` select the same registry image
but have different ConTree tags. Sources from different registries can also
share a tag. For instance, `docker.io/team/app:v1` and `ghcr.io/team/app:v1`
both use `team/app:v1`, so looking up either can return the other's UUID.
A concurrent import can reassign that tag. Use distinct tags to keep the images
separate.

For a digest reference such as `team/app@sha256:<digest>`, the automatic
ConTree tag is `team/app-sha256:<digest>`. The import URL keeps the `@`.

Pass `tag=None` to import without a tag or cache entry. Both `"missing"` and
`"always"` then import on every call. `"never"` raises `NotFoundError` immediately.

## Reuse the imported image

Pass either of these references to `create_sandbox_session(image=...)`:

| Reference               | Use                                                            |
| ----------------------- | -------------------------------------------------------------- |
| `tag:alpine:latest`     | ConTree tag passed to the sandbox factory.                     |
| The returned image UUID | The specific imported filesystem, even if its tag later moves. |

The factory does not import missing images; an unknown tag raises `NotFoundError`.

Dockerfile `FROM` has separate behavior: the builder imports a missing base image
from its registry. See {doc}`building-images`.

## Configuration

### Import cache

The cache stores the UUID for a ConTree tag for one hour by default. If another
worker moves the tag, a cache hit still returns the previous UUID. When the entry
expires, the next lookup checks ConTree again.
Set `cache_ttl` to change the lifetime or `cache_ttl=None` to keep entries indefinitely.

The default SQLite file is `$XDG_CACHE_HOME/contree/images.sqlite3`, or
`~/.cache/contree/images.sqlite3` when XDG is unset. Set `cache_dir` to choose
another directory. To use a different backend, pass a `SyncStore` or `AsyncStore`
through `store=`. This example looks up an existing image and keeps the cache
in memory for the duration of the `with` block.

<!--
name: test_import_memory_store; fixtures: sandbox_api
```python
sandbox_api.sync.mock("inspect_find_image_by_tag", "existing-uuid")
```
-->

```python
from contree_sdk import sync_import_image
from contree_sdk.store import SyncMemoryStore

with SyncMemoryStore() as store:
    image = sync_import_image("alpine:3.21", pull="never", store=store)
```

<!--
name: test_import_memory_store
```python
assert image == "existing-uuid"
assert sandbox_api.sync.calls_for("inspect_find_image_by_tag")[0].args == ("alpine:3.21",)
assert not sandbox_api.sync.calls_for("import_image")
```
-->

### Connection and registry credentials

For several operations, initialize a client once and pass it through `client=`.
The client is a shared dependency for import, build, and sandbox operations.
See the complete Sync/Async example in {ref}`shared-image-client`.
The caller closes a supplied client. Helpers close clients they create themselves.

Pass an `ImageImportRegistry` object instead of a string when the registry needs
credentials. Pass `store=` to use your own Store for import results.
See {doc}`reference/images` for connection and retention parameters.

Continue with {doc}`building-images` to build a Docker image from a Dockerfile.
