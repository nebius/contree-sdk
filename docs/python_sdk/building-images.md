---
icon: file-code
---

# Build a Docker image

Use `sync_build_image` or `async_build_image` when your setup lives in a Dockerfile.
You need a Dockerfile, any local files referenced by `COPY` or `ADD`, and a
configured ConTree connection. No Docker installation, Docker daemon, or Docker API
access is required.

The SDK translates supported Dockerfile instructions into ConTree image layers
and executes build commands on ConTree. The result is a ConTree filesystem image
UUID that you can pass to `create_sandbox_session`.

Use that image as a prepared baseline, then try changes on session branches.
{doc}`Work with a Session <session-model>` explains snapshots, rollback, and
resuming saved work without rebuilding the baseline.

Build caching is enabled by default. Later builds reuse layers whose instructions
and inputs have not changed. If you change an instruction, a source file, or the
base image, the SDK rebuilds the affected layers. You do not need to rebuild
unchanged layers each time you start your application.

## Create a small build context

Configure a connection as described in {ref}`sandbox-connection`. For
`FROM alpine:latest`, the builder first resolves the image in ConTree. If it is
missing, the builder imports it from Docker Hub. This fallback belongs to
Dockerfile builds; `create_sandbox_session` requires an existing ConTree image.

Create `build-context/Dockerfile`:

```dockerfile
FROM alpine:latest
COPY message.txt /message.txt
RUN cat /message.txt > /built.txt
```

Create `build-context/message.txt` with this content and a final newline:

```text
Hello from a built image!
```

## Build and read the result

Run this code from the directory containing `build-context`. Build history and
file uploads are cached on disk by default.

::::{tab} Sync

<!--
name: test_build; fixtures: doc_api, doc_build_context, capsys
```python
doc_api.complete()
doc_api.download(b"Hello from a built image!\n")
for client in (doc_api.sync, doc_api.async_client):
    client.mock("resolve_image", "image-1")
```
-->

```python
"""Build an image and read its output in a sandbox."""

from contree_sdk import create_sandbox_session, sync_build_image


def main() -> None:
    image = sync_build_image("build-context")
    with create_sandbox_session(image=image) as sandbox:
        content = sandbox.read_file("/built.txt")
        print(content.decode())


main()
```

<!--
name: test_build
```python
assert doc_api.sync.calls_for("spawn_instance")[0].kwargs["disposable"] is False
from pathlib import Path

source_file = doc_api.sync.calls_for("ensure_file")[0].args[0]
assert source_file.closed
assert not Path(source_file.name).exists()
assert doc_api.sync.calls_for("inspect_image_download")[0].args == ("image-1", "/built.txt")
assert capsys.readouterr().out == "Hello from a built image!\n\n"
```
-->

::::
::::{tab} Async

<!--
name: test_build_async; fixtures: doc_api, doc_build_context, capsys
```python
doc_api.complete()
doc_api.download(b"Hello from a built image!\n")
for client in (doc_api.sync, doc_api.async_client):
    client.mock("resolve_image", "image-1")
```
-->

```python
import asyncio

from contree_sdk import create_sandbox_session, async_build_image


async def main() -> None:
    image = await async_build_image("build-context")
    async with create_sandbox_session(image=image) as sandbox:
        content = await sandbox.read_file("/built.txt")
        print(content.decode())


asyncio.run(main())
```

<!--
name: test_build_async
```python
assert doc_api.async_client.calls_for("spawn_instance")[0].kwargs["disposable"] is False
assert doc_api.async_client.calls_for("ensure_file")[0].args[0].closed
assert doc_api.async_client.calls_for("inspect_image_download")[0].args == ("image-1", "/built.txt")
assert capsys.readouterr().out == "Hello from a built image!\n\n"
```
-->

::::

The output is `Hello from a built image!`. Changing `message.txt` changes the input
hash and invalidates the dependent layer. The build result is a ConTree filesystem
image. Dockerfile support is a subset listed below; this does not create a local
Docker image.

## Supported Dockerfile behavior

`FROM`, `RUN`, `COPY`, `ADD`, `WORKDIR`, `ENV`, `ARG`, and `USER` are implemented.
The builder supports multiple stages, `COPY --from`, `.dockerignore`, and build
arguments. It interprets a subset of Dockerfile syntax, not the complete Docker build specification.

`CMD`, `ENTRYPOINT`, `LABEL`, `EXPOSE`, `VOLUME`, `STOPSIGNAL`, `MAINTAINER`,
`HEALTHCHECK`, `ONBUILD`, and `SHELL` are accepted but have no effect.
Unknown instructions raise `ValueError`. A nonzero `RUN` exit raises `DockerBuildError`.

The output is a filesystem image. `ENV` and `WORKDIR` are saved as image defaults,
including instructions at the end of a stage without a following `RUN`.
Each `WORKDIR` creates its directory. Relative paths use the current stage's
working directory, including the inherited image default; `WORKDIR /` selects the root.
`FROM <stage>` inherits that stage's environment and working directory.

`ARG` values remain available to build commands but are not saved as image defaults.
An empty `ENV` value removes the variable from the image environment when ConTree
saves it. Interpolation uses declared build arguments and Dockerfile environment
values. It does not load environment values from external base images.
`USER` guides build commands but is not saved as a runtime default.
Startup instructions are not reproduced.

The builder saves changed defaults with a synthetic `MATERIALIZE` step through
its normal Session and builder hooks. Default-only saves use the image's shell as
root. Saves with archives or replacement files use the live transfer path.
An inherited directory is read with a disposable `pwd` command and cached by image
identity in the supplied Store. These commands use the image's shell; images used
with these paths must provide it. All execution remains on ConTree, and no durable
local files are required by these steps. To replace metadata materialization,
override `MaterializeKeyword.build_request`; to replace directory discovery,
override `BuildContext.resolve_workdir` or `AsyncBuildContext.resolve_workdir`.
The example below uses the existing builder injection points.

ConTree saves environment variables added by Session request hooks when the
request uses `preserve_env=True`. A build policy should add runtime-only
variables only to requests with `preserve_env=False`.

<!-- name: test_image_metadata_hooks; fixtures: doc_api, tmp_path -->

```python
from dataclasses import replace

from contree_sdk.docker import BuildContext, ContreeDockerBuilder
from contree_sdk.docker.kw_run import MaterializeKeyword


class CustomMaterialize(MaterializeKeyword):
    def build_request(self, ctx):
        request = super().build_request(ctx)
        return replace(request, shell=None, command="/usr/local/bin/save-defaults")


class ImageContext(BuildContext):
    def resolve_workdir(self):
        return self.workdir or "/app"


class ImageBuilder(ContreeDockerBuilder):
    context_class = ImageContext

    def execute_directive(self, directive, context):
        if isinstance(directive, MaterializeKeyword):
            directive = CustomMaterialize()
        super().execute_directive(directive, context)
```

`/usr/local/bin/save-defaults` in this example is an application-supplied executable
that exits successfully without changing files. Its image must provide it.
Supply `builder_type=ImageBuilder` to `sync_build_image` to use this implementation.
The async builder exposes the matching hooks; its `resolve_workdir` and
`execute_directive` overrides are awaited.

Materialization cache keys include the directive class. Override `serialize()`
to include configuration or implementation changes that affect the result
within that class.

## COPY archives and temporary storage

Local directories and `COPY --from` directories use deterministic archives.
The builder preserves empty directories, symbolic links, and hard links. It resolves
destination symlinks before subsequent `..` components and applies overlapping
sources in order. Archive extraction into `/` is split into root files, child
archives, and link operations. Each outgoing archive is limited to 10,000 entries,
including its root header.
Replacing an existing regular file through live transfer uses the image's
`chown` and `chmod` commands to set its final owner and mode.

Archive preparation uses process memory and temporary files on the SDK host.
Each default buffer spills to a temporary file above 8 MiB and closes when its
preparation scope exits. These files are temporary workspaces, not durable build
state. Uploaded data and execution remain on ConTree; Store records do not retain
remote uploads or images.

Override the synchronous `create_archive_buffer` hook on `BuildContext` or
`AsyncBuildContext` through the builder's `context_class` to remove temporary host
files. Async builds can call this factory on a worker thread. Its streams
must support sequential use across threads. This example keeps archives in memory,
so memory consumption can grow with archive size:

<!-- name: test_memory_archive_context -->

```python
from io import BytesIO

from contree_sdk.docker import BuildContext, ContreeDockerBuilder


class MemoryArchiveContext(BuildContext):
    def create_archive_buffer(self):
        return BytesIO()


class MemoryArchiveBuilder(ContreeDockerBuilder):
    context_class = MemoryArchiveContext
```

Supply `builder_type=MemoryArchiveBuilder` to `sync_build_image`. The async builder
uses the same synchronous buffer factory. A factory can also supply another
seekable binary stream; archive preparation owns and closes each returned stream.
Standalone `write_local_archive` and `rewrite_image_archive` helpers accept a
caller-owned `IO[bytes]` output, including `BytesIO`, and do not close it.

`LocalContext.archive_paths` selects archive entries, including recursive traversal.
Override it to customize selection while retaining the default archive writer.
`LocalContext.write_archive` is the synchronous hook for replacing archive creation.
Supply the custom context through the build context's `local` argument.
The default implementation reads host files only during the call, retains metadata
in process memory, and leaves the caller's output stream open.
Existing overrides of `collect`, `walk`, `walk_file`, or `walk_dir` retain the
flat-file upload behavior, including their destination, ownership, and mode mappings.
`LocalContext.uses_file_mapping()` detects these overrides. Override it to return
`False` when migrating a subclass to `archive_paths` and `write_archive`.

## Configuration

### Persistent cache

`session_id` selects the build's cached layer history in the Store. Within that
history, each layer is identified by a hash of its instruction, inputs, and
preceding state. Reusing a session ID lets later builds find matching layers;
changing it starts a separate build history.

The default ID derives from the context path and connection scope. Supply a
stable `session_id=` to keep the same build history after moving the context.
Concurrent builds retain separate continuations in the same tree.

The `store=` argument supplies one Store for build history, uploaded files,
and URL-download metadata. Tree kinds separate these records.

The helpers use `$XDG_CACHE_HOME/contree/images.sqlite3` by default, with
`~/.cache/contree/images.sqlite3` as the fallback. Import and build results share
this database. Set `cache_dir=` to change the directory.
Keep referenced images and uploaded files
available on the server. `no_cache=True` disables layer reuse; it does not force
identical file content to be uploaded again.

For a workflow that imports, builds, and runs with one connection, see
{ref}`shared-image-client` in {doc}`advanced`.

Continue with {doc}`advanced` to select components, manage them directly,
or observe individual build steps.
