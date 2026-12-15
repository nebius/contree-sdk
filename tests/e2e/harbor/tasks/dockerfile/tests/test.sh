#!/bin/bash
set -eu
reward=0
if printf 'apple\nbanana\npear\n' | cmp -s - /app/built.txt \
    && cmp -s /app/built.txt /app/result.txt; then
    reward=1
fi
printf '%s\n' "$reward" > /logs/verifier/reward.txt
