#!/usr/bin/env bash
# Start LiteLLM + the gateway in this terminal. Ctrl+C stops both.
set -euo pipefail
cd "$(dirname "$0")"
[ -x .venv/bin/python ] || { echo "Run ./setup.sh first." >&2; exit 1; }
exec .venv/bin/python gateway.py "$@"
