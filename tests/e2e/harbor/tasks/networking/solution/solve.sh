#!/bin/bash
set -eu
python /app/probe.py one.one.one.one 8.8.8.8
cat /proc/sys/kernel/random/boot_id > /tmp/agent-boot-id
