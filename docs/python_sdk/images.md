---
icon: layer-group
---

# Import a Docker image

Use `sync_import_image` or `async_import_image` to import or reuse a registry
image. Both return a ConTree image UUID you can pass to `create_sandbox_session`.

{ref}`Configure your ConTree connection <sandbox-connection>` and choose an
image from a registry the server can reach.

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
from contree_sdk import create_sandbox_session, sync_import_image

image_uuid = sync_import_image("alpine:latest")
with create_sandbox_session(image=image_uuid) as sandbox:
    print(sandbox.run("echo", args=["Hello from an imported image!"]).stdout)
```

<!--
name: test_import_image
```python
client = sandbox_api.sync
assert client.calls_for("import_image")[0].kwargs["tag"] == "alpine:latest"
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
    image_uuid = await async_import_image("alpine:latest")
    async with create_sandbox_session(image=image_uuid) as sandbox:
        result = await sandbox.run("echo", args=["Hello from an imported image!"])
        print(result.stdout)


asyncio.run(main())
```

<!--
name: test_import_image_async
```python
client = sandbox_api.async_client
assert client.calls_for("import_image")[0].kwargs["tag"] == "alpine:latest"
assert client.calls_for("wait_operation")[0].args == ("operation-1",)
assert client.calls_for("spawn_instance")[0].kwargs["image"] == "image-1"
assert client.calls_for("operation_subprocess_create")[0].kwargs["args"] == ["Hello from an imported image!"]
assert capsys.readouterr().out == "Hello from an imported image!\n\n"
```
-->

::::

Keep the returned UUID to use the same image in another sandbox. The image's
`WORKDIR` is the default working directory. Set `cwd` on `sandbox.run()` to override it.

## Import options

### ConTree tag (`tag`)

The registry reference selects what to pull. A ConTree tag identifies an
existing image for reuse and names the result when an import runs.

- Omit `tag` or pass `...` to derive a ConTree tag from the registry reference.
- Pass a string such as `tag="base"` to choose the exact ConTree tag.
- Pass `tag=None` to import without a tag.

Different registry sources can derive the same ConTree tag. Use distinct
explicit tags to keep their images separate.

### When to import (`import_policy`)

| `import_policy`       | With an inferred or explicit tag        | With `tag=None`        |
| --------------------- | --------------------------------------- | ---------------------- |
| `"missing"` (default) | Reuse by tag, or import if missing.     | Import every time.     |
| `"always"`            | Import every time and assign the tag.   | Import every time.     |
| `"never"`             | Reuse by tag, or raise `NotFoundError`. | Raise `NotFoundError`. |

(image-import-cache)=

### Cache options

The SDK checks its cache before looking up a tag on the server, so a moved tag
can still return an older UUID. Untagged imports skip the cache.

- `no_cache=True` skips cache reads and writes.
- `cache_ttl` sets the lifetime in seconds (one hour by default). Use
  `cache_ttl=None` to keep entries indefinitely.
- `cache_dir` sets the directory for the SQLite cache.
- `store` supplies a custom cache backend.

See {doc}`reference/images` for the full parameter list.
