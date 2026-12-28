#!/usr/bin/env python3
"""Check every model in config.yaml through the running gateway.

For each model it sends a tiny request (max 16 output tokens, so it costs almost
nothing) using the same ID Claude Code would send, and prints OK or the provider's
real error. When a Gemini or Ollama model fails, it also lists the model IDs your
Gemini key / local Ollama actually offer, so you can fix config.yaml.

Start the gateway first (start.sh / start.ps1), then in a second terminal:
    .venv/bin/python doctor.py                 # Windows: .venv\\Scripts\\python.exe doctor.py
    .venv/bin/python doctor.py --model gemini-2.5-pro
    .venv/bin/python doctor.py --list-gemini   # just list the Gemini IDs your key can use
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import gateway
from envfile import load_env_file

GEMINI_LIST_URL = "https://generativelanguage.googleapis.com/v1beta/models"


def models_to_check(cfg: dict) -> list[dict]:
    """One entry per model_name, with the ID Claude Code would send for it."""
    shown = {m["name"]: m for m in gateway.picker_models(cfg)}
    seen: set[str] = set()
    out = []
    for entry in cfg["model_list"]:
        name = str(entry["model_name"])
        if name in seen:
            continue
        seen.add(name)
        target = str((entry.get("litellm_params") or {}).get("model", ""))
        send_as = gateway.picker_id(shown[name]) if name in shown else name
        out.append({"name": name, "send_as": send_as, "target": target})
    return out


def ping(port: int, key: str, model_id: str, timeout: int = 120) -> tuple[bool, str]:
    body = json.dumps({
        "model": model_id,
        "max_tokens": 16,
        "messages": [{"role": "user", "content": "Reply with the word ok."}],
    }).encode()
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/v1/messages", data=body, method="POST",
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}",
                 "anthropic-version": "2023-06-01"})
    try:
        with gateway.OPENER.open(request, timeout=timeout) as response:
            return True, f"HTTP {response.status}"
    except urllib.error.HTTPError as err:
        return False, f"HTTP {err.code}: {gateway.error_summary(err.read())}"
    except (urllib.error.URLError, OSError) as err:
        return False, f"gateway not reachable on port {port} ({err}). Is start.sh running?"


def gemini_model_ids(api_key: str) -> list[str]:
    """Model IDs this Gemini key can call with generateContent (what LiteLLM uses)."""
    ids, token = [], ""
    while True:
        url = GEMINI_LIST_URL + "?pageSize=1000" + (f"&pageToken={urllib.parse.quote(token)}" if token else "")
        request = urllib.request.Request(url, headers={"x-goog-api-key": api_key})
        with urllib.request.urlopen(request, timeout=20) as response:
            data = json.load(response)
        for m in data.get("models", []):
            if "generateContent" in m.get("supportedGenerationMethods", []):
                ids.append(m["name"].removeprefix("models/"))
        token = data.get("nextPageToken", "")
        if not token:
            return sorted(ids)


def ollama_model_ids(base_url: str) -> list[str]:
    with gateway.OPENER.open(base_url.rstrip("/") + "/api/tags", timeout=10) as response:
        data = json.load(response)
    return sorted(m["name"] for m in data.get("models", []))


def print_gemini_ids() -> None:
    api_key = os.environ.get("GEMINI_API_KEY", "")
    if not api_key:
        print("\nGEMINI_API_KEY is empty in .env, so Gemini models can't work yet.")
        return
    try:
        ids = gemini_model_ids(api_key)
    except urllib.error.HTTPError as err:
        print(f"\nCouldn't list Gemini models (HTTP {err.code}): {gateway.error_summary(err.read())}")
        return
    except (urllib.error.URLError, OSError) as err:
        print(f"\nCouldn't reach Google to list Gemini models: {err}")
        return
    print("\nGemini model IDs your key can use (put one in config.yaml as  model: gemini/<id>):")
    for model_id in ids:
        print(f"  {model_id}")


def print_ollama_ids() -> None:
    base = os.environ.get("OLLAMA_API_BASE") or "http://localhost:11434"
    try:
        ids = ollama_model_ids(base)
    except (urllib.error.URLError, OSError, ValueError) as err:
        print(f"\nOllama isn't answering at {base} ({err}). Start Ollama, or fix OLLAMA_API_BASE in .env.")
        return
    if not ids:
        print(f"\nOllama at {base} has no models yet. Pull one, e.g.  ollama pull qwen3-coder:30b")
        return
    print(f"\nModels pulled in Ollama at {base} (put one in config.yaml as  model: ollama_chat/<name>):")
    for model_id in ids:
        print(f"  {model_id}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Check each model in config.yaml through the gateway.")
    parser.add_argument("--config", default=str(gateway.KIT / "config.yaml"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("GATEWAY_PORT", "4000")))
    parser.add_argument("--model", action="append", help="only check this model_name (repeatable)")
    parser.add_argument("--list-gemini", action="store_true", help="only list the Gemini IDs your key can use")
    args = parser.parse_args()

    load_env_file(gateway.KIT / ".env")
    if args.list_gemini:
        print_gemini_ids()
        return

    cfg = gateway.load_config(Path(args.config))
    key = os.environ.get("LITELLM_MASTER_KEY", "")
    models = models_to_check(cfg)
    if args.model:
        unknown = set(args.model) - {m["name"] for m in models}
        if unknown:
            raise SystemExit(f"Not in config.yaml: {', '.join(sorted(unknown))}")
        models = [m for m in models if m["name"] in args.model]

    failed = []
    width = max(len(m["name"]) for m in models)
    for m in models:
        ok, detail = ping(args.port, key, m["send_as"])
        print(f"{'OK  ' if ok else 'FAIL'}  {m['name']:<{width}}  -> {m['target']}  {'' if ok else detail}", flush=True)
        if not ok:
            failed.append(m)

    if any(m["target"].startswith("gemini/") for m in failed):
        print_gemini_ids()
    if any(m["target"].startswith(("ollama/", "ollama_chat/")) for m in failed):
        print_ollama_ids()
    if failed:
        print("\nFix litellm_params.model (or the key in .env) for the failed models, restart the gateway, run this again.")
        sys.exit(1)
    print("\nAll models answered.")


if __name__ == "__main__":
    main()
