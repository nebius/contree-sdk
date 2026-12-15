#!/bin/bash
set -eu
python /app/probe.py 8.8.8.8 one.one.one.one
test -s /tmp/agent-boot-id
test "$(cat /proc/sys/kernel/random/boot_id)" != "$(cat /tmp/agent-boot-id)"
echo 1 > /logs/verifier/reward.txt
