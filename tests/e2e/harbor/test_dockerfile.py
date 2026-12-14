import pytest


pytest.importorskip("harbor")


async def test_dockerfile_oracle_trial(tmp_path, monkeypatch, run_oracle_trial):
    files = {
        "task.toml": """
            [environment]
            build_timeout_sec = 180.0
            cpus = 1
            memory_mb = 512

            [agent]
            timeout_sec = 60.0

            [verifier]
            timeout_sec = 60.0
        """,
        "instruction.md": "Sort /app/input.txt alphabetically and save the lines to /app/result.txt.\n",
        "environment/Dockerfile": """
            FROM ubuntu:24.04
            COPY input.txt /app/input.txt
            RUN LC_ALL=C sort /app/input.txt > /app/built.txt
        """,
        "environment/input.txt": "pear\napple\nbanana\n",
        "solution/solve.sh": """
            #!/bin/bash
            set -eu
            LC_ALL=C sort /app/input.txt > /app/result.txt
        """,
        "tests/test.sh": """
            #!/bin/bash
            set -eu
            reward=0
            if printf 'apple\\nbanana\\npear\\n' | cmp -s - /app/built.txt \
                && cmp -s /app/built.txt /app/result.txt; then
                reward=1
            fi
            printf '%s\\n' "$reward" > /logs/verifier/reward.txt
        """,
    }
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    await run_oracle_trial("dockerfile", files)
