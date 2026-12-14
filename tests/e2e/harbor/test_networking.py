import pytest


pytest.importorskip("harbor")


async def test_agent_allowlist_and_restored_environment(run_oracle_trial):
    files = {
        "task.toml": """
            [environment]
            docker_image = "python:3.12-slim"
            workdir = "/app"
            network_mode = "allowlist"
            allowed_hosts = ["8.8.8.8"]

            [environment.healthcheck]
            command = "python /app/probe.py 8.8.8.8 one.one.one.one"
            retries = 1

            [agent]
            network_mode = "allowlist"
            allowed_hosts = ["*.one.one.one"]
        """,
        "instruction.md": "Check the network policy during agent execution.",
        "environment/probe.py": """
            import socket
            import sys

            allowed, blocked = sys.argv[1:]
            with socket.create_connection((allowed, 443), timeout=3):
                pass
            try:
                connection = socket.create_connection((blocked, 443), timeout=3)
            except OSError:
                pass
            else:
                connection.close()
                raise SystemExit(f"Unexpected access to {blocked}")
        """,
        "solution/solve.sh": """
            #!/bin/bash
            set -eu
            python /app/probe.py one.one.one.one 8.8.8.8
            cat /proc/sys/kernel/random/boot_id > /tmp/agent-boot-id
        """,
        "tests/test.sh": """
            #!/bin/bash
            set -eu
            python /app/probe.py 8.8.8.8 one.one.one.one
            test -s /tmp/agent-boot-id
            test "$(cat /proc/sys/kernel/random/boot_id)" != "$(cat /tmp/agent-boot-id)"
            echo 1 > /logs/verifier/reward.txt
        """,
    }
    await run_oracle_trial("networking", files)
