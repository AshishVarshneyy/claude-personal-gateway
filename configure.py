#!/usr/bin/env python3
"""Point Claude Code (CLI and VS Code extension) at the personal gateway.

  * creates .env from .env.example with a random gateway key, if .env is missing
  * merges the work-style model picker and defaults into ~/.claude/settings.json
    (backing the file up first); only the keys listed below are touched

Usage:
    python configure.py              # install / update
    python configure.py --dry-run    # show what would change
    python configure.py --uninstall  # remove the gateway keys again
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import shutil
import sys
import time
from pathlib import Path

from envfile import read_env_file

KIT = Path(__file__).resolve().parent
ENV_FILE = KIT / ".env"
ENV_EXAMPLE = KIT / ".env.example"
KEY_VAR = "LITELLM_MASTER_KEY"
KEY_PLACEHOLDER = "sk-local-CHANGE-ME"

# Same picker as the work setup: three named families with 1M context, Sonnet to start.
FAMILIES = {
    "OPUS": ("claude-opus-5-5[1m]", "Opus", "Opus 5.5 with 1M context · For advanced, complex work"),
    "SONNET": ("claude-sonnet-5-5[1m]", "Sonnet", "Sonnet 5.5 with 1M context · Recommended for most tasks"),
    "HAIKU": ("claude-haiku-5-5[1m]", "Haiku", "Haiku 5.5 with 1M context · Fastest for quick answers"),
}
START_MODEL = "sonnet"
EFFORT_LEVEL = "xhigh"
MODEL_SETTINGS = {
    "claude-opus-5-5": {"effortLevel": "xhigh", "autoCompactWindow": 1000000},
    "claude-sonnet-5-5": {"autoCompactWindow": 1000000},
    "claude-haiku-5-5": {"autoCompactWindow": 1000000},
    "claude-sonnet-5-6": {"autoCompactWindow": 1000000},
}


def settings_path() -> Path:
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(base) if base else Path.home() / ".claude") / "settings.json"


def desired_env(key: str, port: int) -> dict[str, str]:
    env = {
        "ANTHROPIC_BASE_URL": f"http://localhost:{port}",
        "ANTHROPIC_AUTH_TOKEN": key,
        "CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY": "1",
        "ANTHROPIC_DEFAULT_MODEL": START_MODEL,
    }
    for family, (model, name, description) in FAMILIES.items():
        env[f"ANTHROPIC_DEFAULT_{family}_MODEL"] = model
        env[f"ANTHROPIC_DEFAULT_{family}_MODEL_NAME"] = name
        env[f"ANTHROPIC_DEFAULT_{family}_MODEL_DESCRIPTION"] = description
    return env


OWNED_ENV_KEYS = tuple(desired_env("x", 0))


def ensure_env_file() -> str:
    if not ENV_FILE.exists():
        text = ENV_EXAMPLE.read_text(encoding="utf-8")
        text = text.replace(KEY_PLACEHOLDER, "sk-local-" + secrets.token_urlsafe(24))
        ENV_FILE.write_text(text, encoding="utf-8")
        print(f"Created {ENV_FILE} with a random gateway key. Add your API keys there.")
    key = read_env_file(ENV_FILE).get(KEY_VAR, "")
    if not key or key == KEY_PLACEHOLDER:
        raise SystemExit(f"Set {KEY_VAR} in {ENV_FILE} (any long random string).")
    return key


def load_settings(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
    except json.JSONDecodeError as err:
        raise SystemExit(f"{path} is not valid JSON ({err}); fix it first, nothing was changed.")
    if not isinstance(data, dict):
        raise SystemExit(f"{path} does not contain a JSON object; nothing was changed.")
    return data


def apply(data: dict, key: str, port: int) -> dict:
    env = data.get("env") if isinstance(data.get("env"), dict) else {}
    env.update(desired_env(key, port))
    data["env"] = env
    data["effortLevel"] = EFFORT_LEVEL
    per_model = data.get("modelSettings") if isinstance(data.get("modelSettings"), dict) else {}
    for model, values in MODEL_SETTINGS.items():
        current = per_model.get(model) if isinstance(per_model.get(model), dict) else {}
        per_model[model] = {**current, **values}
    data["modelSettings"] = per_model
    return data


def remove(data: dict) -> dict:
    env = data.get("env")
    if isinstance(env, dict):
        for k in OWNED_ENV_KEYS:
            env.pop(k, None)
        if not env:
            data.pop("env")
    return data


def warnings_for(data: dict) -> list[str]:
    found = []
    if "apiKeyHelper" in data:
        found.append("settings.json has apiKeyHelper; it overrides the gateway key. Remove it on this machine.")
    env = data.get("env") if isinstance(data.get("env"), dict) else {}
    if env.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_API_KEY"):
        found.append("ANTHROPIC_API_KEY is set for Claude Code; keep it only in .env so Claude Code "
                     "sends the gateway key instead.")
    return found


def write_settings(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        backup = path.with_name(f"settings.json.bak-{time.strftime('%Y%m%d-%H%M%S')}")
        shutil.copy2(path, backup)
        print(f"Backed up {path} -> {backup.name}")
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", type=int, default=4000, help="gateway port (default 4000)")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--uninstall", action="store_true")
    args = parser.parse_args()

    path = settings_path()
    data = load_settings(path)
    if args.uninstall:
        data = remove(data)
    else:
        data = apply(data, ensure_env_file(), args.port)

    if args.dry_run:
        print(json.dumps(data, indent=2, ensure_ascii=False))
        return
    write_settings(path, data)
    if args.uninstall:
        print(f"Removed gateway settings from {path} (effortLevel and modelSettings were left as they are).")
        return
    print(f"Updated {path}")
    for line in warnings_for(data):
        print("warning: " + line, file=sys.stderr)
    print("Next: start the gateway (start.sh / start.ps1), then restart Claude Code and run /model.")


if __name__ == "__main__":
    main()
