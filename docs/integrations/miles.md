---
icon: chart-line
description: Run MILES training rollouts in ConTree sandboxes through Harbor.
---

# MILES

[MILES](https://github.com/radixark/miles) relies on environment integrations
to run tasks and collect rewards for training. The ConTree {doc}`Harbor adapter <harbor>`
runs those tasks in ConTree sandboxes. ConTree support for OpenEnv and Verifiers
is planned.

## Verify your ConTree connection

Set up [ConTree credentials](harbor.md#connection-configuration) and run a
standalone Harbor trial. This command uses a separate Python environment and
requires only `uv` and a ConTree connection.

```bash
uv run --no-project --python 3.12 --with 'contree-sdk[harbor]' \
  harbor run -t hello-world/hello-world -a oracle \
  --env contree_sdk.harbor:ConTreeEnvironment
```

A passing Oracle trial confirms that Harbor can launch a ConTree sandbox and
collect a reward. See the {doc}`Harbor guide <harbor>` for supported task settings.

## Run the MILES SWE-bench recipe on ConTree

Follow the public
[MILES + Harbor SWE-agent recipe](https://github.com/radixark/miles/tree/21fa0a71e858e5fcd423e61581f639f0a2ba7f21/examples/swe-agent-harbor-docker)
for data preparation and training. To run the trials on ConTree, use the
Harbor agent-server setup below in place of the recipe's server setup, then
point the MILES launcher at that server.

### Why the recipe needs a patch

Harbor already supports [custom sandboxes](https://docs.harborframework.com/sandboxes/custom-sandboxes)
through an import path. The recipe's
[pinned agent server](https://github.com/harbor-framework/harbor/blob/856c7e11e377578b395593a6362782039c16904b/agent_server/trial_runner.py#L192-L242)
selects only Docker or Daytona through `HARBOR_ENV_TYPE`. The patch exposes
Harbor's existing import-path support through `HARBOR_ENV_IMPORT_PATH`. It also
adjusts the server's Docker-specific cleanup and adds the log paths the ConTree
adapter expects on Harbor 0.20.

### Prepare the Harbor agent server

On the host that will run the Harbor agent server, clone and pin the recipe's
Harbor branch.

```bash
git clone --branch harbor-miles-v0.20.0 https://github.com/harbor-framework/harbor.git harbor-miles
cd harbor-miles
git checkout --detach 856c7e11e377578b395593a6362782039c16904b
```

```{only} html and not mintlify
[Download the ConTree patch](../_static/miles-harbor-0.20-contree.patch)
and save it in the Harbor checkout.
```

````{only} mintlify
```{raw} html
<p><a href="../static/miles-harbor-0.20-contree.patch" download="miles-harbor-0.20-contree.patch">Download the ConTree patch</a> and save it in the Harbor checkout.</p>
```
````

```bash
git apply --check miles-harbor-0.20-contree.patch
git apply miles-harbor-0.20-contree.patch
uv sync --locked --no-dev --python 3.12
uv pip install --python .venv/bin/python \
  'contree-sdk[httpx]==0.5.8' 'contree-client==0.6.2' 'aiosqlite==0.22.1'
```

The standalone check uses the SDK's Harbor extra, which requires Harbor
0.22.x. Here you install the adapter's dependencies explicitly to keep the
recipe on Harbor 0.20.

### Start the agent server with ConTree

Configure [ConTree credentials](harbor.md#connection-configuration) on the
agent-server host and set `HARBOR_TASKS_DIR` to the directory holding your
SWE-bench tasks. Launch with `.venv/bin/python` to use the dependencies you
just installed.

```bash
export HARBOR_TASKS_DIR=/path/to/swe-bench-tasks
export HARBOR_ENV_IMPORT_PATH=contree_sdk.harbor:ConTreeEnvironment
export HARBOR_MINI_SWE_AGENT_VERSION=2.4.7

.venv/bin/python miles_agent_server.py \
  --host 127.0.0.1 --port 11000 --dashboard-port 0 \
  --max-concurrent 32 --trials-dir ./contree-trials
```

Keep the `mini-swe-agent` version pin for this Harbor 0.20 recipe. Version 3
requires a model context-window setting that the recipe's runner does not pass.

The server accepts 32 concurrent trials, matching the recipe's four prompts
with eight samples each. If your ConTree project has less capacity, reduce the
rollout batch and server concurrency together.

### Launch MILES

In the recipe's training command, set `--agent-server-url http://127.0.0.1:11000`
and `--num-rollout 1` for an initial run. If the trainer runs on a separate
host, bind Harbor to a private address the trainer can reach and use that
address in `--agent-server-url`. Set `--session-server-external-host` to an
address the ConTree sandboxes can reach for model calls.

Confirm that MILES receives a verifier reward before increasing the rollout
size. If the patched server or a trial worker is force-killed, check your
ConTree project for active sandboxes before restarting.
