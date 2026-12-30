---
icon: anchor
description: Run Harbor benchmarks and task verifiers in ConTree sandboxes.
---

# Harbor

Use ConTree as the sandbox backend for [Harbor](https://docs.harborframework.com/)
trials. Harbor runs your agents and verifiers and records the results.

## Run a smoke test

[Configure your ConTree connection](#connection-configuration), then run one
task with Harbor's Oracle agent. `uv` installs Harbor and the ConTree adapter
in a temporary environment. The Oracle agent uses the task's reference solution.

```bash
uv run --no-project --python 3.12 --with 'contree-sdk[harbor]' \
  harbor run -t hello-world/hello-world -a oracle \
  --env contree_sdk.harbor:ConTreeEnvironment
```

The trial should finish with reward `1.0`. Harbor saves the results under `jobs/`.

## Switch an existing Harbor job to ConTree

The adapter requires Harbor 0.22.x and Python 3.12 or newer. In the Python
environment you use to run Harbor, install the SDK extra.

```bash
uv pip install 'contree-sdk[harbor]'
```

Select the adapter on the command line with `--env contree_sdk.harbor:ConTreeEnvironment`,
as in the smoke test. If you run from a [job config](https://docs.harborframework.com/jobs/configs),
replace `environment.type` with this `import_path` in the existing `environment`
block.

```yaml
environment:
  import_path: contree_sdk.harbor:ConTreeEnvironment
```

With your [ConTree connection](#connection-configuration) set up, run the updated
job with `harbor run --config job.yaml`.

## Task requirements

- **Images.** Set `docker_image` under `[environment]` in `task.toml` or provide
  `environment/Dockerfile`. Use a Linux image with `/bin/bash`. If both are
  present, ConTree uses the prebuilt image unless you pass `--force-build`.
- **Resources.** Sandboxes are CPU-only. Harbor's `cpus` and `memory_mb` configure
  the VM, and `storage_mb` limits each writable filesystem layer.
- **Task features.** Docker Compose, custom host mounts, and task-defined MCP
  servers are unsupported.
- **Network.** Harbor supports `public`, `no-network`, and `allowlist` on ConTree.
  Include the model endpoint when an allowlisted agent calls a model from the
  sandbox.
- **User override.** Use `root` or a numeric UID.
- **Teardown.** The adapter stops the VM when the trial ends, even with `--no-delete`.

:::{note}
**Changing the network policy mid-trial stops the VM.** ConTree waits for active
commands to finish and snapshots the filesystem before stopping the VM.
The next command starts a VM from the snapshot with the new policy. Files
carry over and background processes end.
:::

ConTree also snapshots and stops the VM after 20 idle minutes by default. Set
`--ek snapshot_idle_sec=1800` for a 30-minute timeout, or set
`environment.kwargs.snapshot_idle_sec` in the job config.

## Connection configuration

Harbor uses your active ConTree profile. To use another saved profile, set
`CONTREE_PROFILE`. To connect with a Token Factory API key, export these
variables on the host running Harbor.

```bash
export CONTREE_URL="https://api.tokenfactory.nebius.com/sandboxes"
export CONTREE_TOKEN="your-api-key"
export CONTREE_PROJECT="your-ai-project"
```

When both URL and token are set, the environment variables take precedence over
the saved profile. See the [SDK connection guide](../python_sdk/getting-started.md#connection-sources)
for credential aliases and profile locations. In Python, you can also pass a
configured async `contree_client` and manage its lifetime yourself.

## Verified benchmark tasks

- SWE-bench
- Terminal-Bench 2.1

## Related guide

The {doc}`MILES + Harbor recipe <miles>` shows how to run SWE-bench rollouts in
ConTree sandboxes.
