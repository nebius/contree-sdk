---
icon: layer-group
---

# Import a Docker image

Use `sync_import_image` or `async_import_image` to import a registry image.
By default, each helper reuses an image by its ConTree tag or imports it if
the tag is missing. Both return an image UUID for the sandbox factory.

An imported image can be the common starting point for several experiments.
{doc}`Work with a Session <session-model>` explains how to save changes, branch
from a checkpoint, and return to an earlier state.

Configure the endpoint, token, and AI project as described in
{ref}`sandbox-connection`. The SDK needs HTTPS access to resolve registry tags on a cache miss or refresh.
The ConTree server needs registry access for the import.
The example imports Alpine through a Docker Hub mirror and assigns the ConTree
tag `alpine:latest`. Replace the registry URL with one available to your server.

## Import and run a command

Save either program as `import_image.py` and run it with Python. Both programs
wait for the import to finish, open a sandbox, and print `Hello from an imported image!`.
The helpers use the same connection configuration as the sandbox factory.

::::{tab} Sync

<!--
name: test_import_image; fixtures: sandbox_api, capsys, registry_manifest
```python
from contree_client.exceptions import NotFoundError
from tests.docs_fixtures import MANIFEST_DIGEST
from tests.unit.session.factories import operation_response

sandbox_api.command("Hello from an imported image!\n")
for client in (sandbox_api.sync, sandbox_api.async_client):
    client.mock("inspect_find_image_by_tag", error=NotFoundError(404, "missing"))
    client.mock("update_image_tag", None)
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
assert client.calls_for("import_image")[0].kwargs["tag"] == MANIFEST_DIGEST
assert [c.args for c in client.calls_for("update_image_tag")] == [
    ("image-1", "mirror.gcr.io/library/alpine:latest"),
    ("image-1", "alpine:latest"),
]
assert client.calls_for("wait_operation")[0].args == ("operation-1",)
assert client.calls_for("spawn_instance")[0].kwargs["image"] == "image-1"
assert client.calls_for("operation_subprocess_create")[0].kwargs["args"] == ["Hello from an imported image!"]
assert capsys.readouterr().out == "Hello from an imported image!\n\n"
```
-->

::::

::::{tab} Async

<!--
name: test_import_image_async; fixtures: sandbox_api, capsys, registry_manifest
```python
from contree_client.exceptions import NotFoundError
from tests.docs_fixtures import MANIFEST_DIGEST
from tests.unit.session.factories import operation_response

sandbox_api.command("Hello from an imported image!\n")
for client in (sandbox_api.sync, sandbox_api.async_client):
    client.mock("inspect_find_image_by_tag", error=NotFoundError(404, "missing"))
    client.mock("update_image_tag", None)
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
assert client.calls_for("import_image")[0].kwargs["tag"] == MANIFEST_DIGEST
assert [c.args for c in client.calls_for("update_image_tag")] == [
    ("image-1", "mirror.gcr.io/library/alpine:latest"),
    ("image-1", "alpine:latest"),
]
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
`docker://docker.io/my-team/my-app:v1`. Full `docker://` URLs can also identify the source registry explicitly.

The source tag selects the registry image to import. The helper's `tag=` argument
assigns a separate ConTree tag to the result; these names can differ.
For private registries, pass credentials through `ImageImportRegistry` as
described under Configuration below.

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

### Share imports across workers by tag

By default, the SDK looks up the source tag in the client cache first, then in
ConTree. A new worker can reuse an imported image without sharing a local disk.
On a miss, the SDK resolves the current manifest digest over HTTPS. It reuses
the ConTree image tagged with that digest or imports the image pinned to that
digest. The result has both a source tag (for example
`docker.io/library/ubuntu:noble`) and a digest tag (`sha256:…`).
Pass `tag="base"` to give the result an additional name. Choose an alias distinct
from source and digest tags, since assigning a tag moves it to the resulting image.

Use `no_cache=True` to skip both source-tag lookups. The SDK checks the current
registry digest and imports only if that digest is missing in ConTree. It then
updates the source tag and the client cache. A digest-pinned source skips the
registry lookup. The first manifest request is anonymous. If the registry requires
a Bearer token, the SDK sends any supplied registry credentials to the token service.
It also passes those credentials to ConTree when importing the image.

The default SQLite cache stores UUIDs for one hour in
`$XDG_CACHE_HOME/contree/images.sqlite3` (default `~/.cache/contree/images.sqlite3`).
On a cache hit, the SDK checks that the image is still available in ConTree.
If it was deleted, the SDK looks up the source tag again and caches the resulting UUID.
If the image is available but the registry tag has moved, use `no_cache=True` to refresh.
Set `cache_ttl=0` to disable local retention, `cache_ttl=None` for no expiry,
or `cache_dir=` to choose another directory. To avoid a local file, pass a
`SyncStore` or `AsyncStore` through `store=`, for example:

<!--
name: test_import_memory_store; fixtures: doc_api
```python
doc_api.sync.mock("inspect_find_image_by_tag", "cached-ubuntu")
```
-->

```python
from contree_sdk import sync_import_image
from contree_sdk.store import SyncMemoryStore

with SyncMemoryStore() as store:
    image = sync_import_image("ubuntu:noble", store=store)
```

<!--
name: test_import_memory_store
```python
assert image == "cached-ubuntu"
assert not doc_api.sync.calls_for("import_image")
```
-->

### Connection and registry credentials

For several operations, initialize a client once and pass it through `client=`.
The client is a shared dependency for import, build, and sandbox operations.
See the complete Sync/Async example in {ref}`shared-image-client`.
The caller closes a supplied client. Helpers close clients they create themselves.

For a private registry, pass the username and password in
`ImageImportRegistry.credentials`. Keep the registry URL free of credentials.
See {doc}`reference/images` for connection and retention parameters.

Continue with {doc}`building-images` to build a Docker image from a Dockerfile.
