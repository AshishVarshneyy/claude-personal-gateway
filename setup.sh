#!/usr/bin/env bash
# macOS / Linux setup: venv + LiteLLM, .env with a random gateway key, Claude Code settings.
set -euo pipefail
cd "$(dirname "$0")"

PY="${PYTHON:-python3}"
if ! "$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
  echo "Python 3.10+ is required (3.12 recommended). Install it, or run: PYTHON=/path/to/python3 ./setup.sh" >&2
  exit 1
fi

[ -d .venv ] || "$PY" -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python configure.py "$@"

echo
echo "Done. Add your API keys to .env, then run ./start.sh"
