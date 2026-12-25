#!/bin/sh
# Run from the demo checkout root with the decision service's Python on PATH.
set -eu
status=$(git status --porcelain)
if [ -n "$status" ]; then
    echo "dirty_demo_source" >&2
    exit 1
fi
head=$(git rev-parse HEAD)
schedule=$(crontab -l)
printf '%s\n' "$schedule" | PYTHONPATH=prism-btc:. python -B -m analysis.scenario_twin "$head"
