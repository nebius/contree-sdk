---
icon: wrench
description: Run mini-swe-agent in ConTree sandboxes.
---

# mini-swe-agent

Use `--environment-class contree` to run
[mini-swe-agent](https://mini-swe-agent.com/latest/) in ConTree sandboxes. See the
[adapter reference](https://mini-swe-agent.com/latest/reference/environments/contree/)
for environment options.

:::{warning}
Use `contree-sdk==0.3.6` with the bundled adapter. Support for the SDK 0.5
session API is planned.
:::

## SWE-bench example

Use your active ConTree profile, or set `NEBIUS_API_KEY` and `NEBIUS_PROJECT_ID`
for Token Factory. Use your default mini-swe-agent model or add
`--model provider/model`. The model needs tool calling and provider credentials.

Run the first task in SWE-bench Verified with mini-swe-agent's built-in preset.

```bash
uv tool run --python 3.12 \
  --from 'mini-swe-agent[contree]==3.1.0' --with 'contree-sdk==0.3.6' \
  mini-extra swebench --environment-class contree \
  --config swebench --config 'environment.contree_config={}' \
  --subset verified --split test --slice 0:1 \
  --output results/contree-swebench
```

Find the task trajectory in `results/contree-swebench/`. For startup errors,
check `minisweagent.log` in the same directory.
