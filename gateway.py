#!/usr/bin/env python3
"""Personal Claude Code gateway.

Starts LiteLLM (which talks to Anthropic, Gemini, Ollama, OpenRouter, ...) and runs a
small front in front of it that:

  * answers GET /v1/models in the format Claude Code's /model picker reads
    (non-Claude models get the "claude-gateway:" prefix, 1M models the "[1m]" suffix), and
  * maps those picker IDs back to the config.yaml model_name before forwarding
    every other request to LiteLLM unchanged.

    Claude Code --> this gateway (:4000) --> LiteLLM (:4001) --> providers

Usage:
    python gateway.py                       # start LiteLLM + gateway
    python gateway.py --port 4000 --litellm-port 4001 --config config.yaml
    python gateway.py --no-litellm --litellm-url http://127.0.0.1:4001   # LiteLLM already running
"""
from __future__ import annotations

import argparse
import hmac
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import yaml

from envfile import load_env_file

KIT = Path(__file__).resolve().parent
GATEWAY_PREFIX = "claude-gateway:"
ONE_M_SUFFIX = "[1m]"
CREATED_AT = "2026-01-01T00:00:00Z"
UPSTREAM_TIMEOUT_S = 600
HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te",
    "trailer", "trailers", "transfer-encoding", "upgrade", "host", "content-length",
}
# Talk to LiteLLM directly even if HTTP(S)_PROXY is set in the environment.
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


# ---------------------------------------------------------------- config

def load_config(path: Path) -> dict:
    with open(path, encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    if not isinstance(cfg.get("model_list"), list) or not cfg["model_list"]:
        raise SystemExit(f"{path}: model_list is missing or empty")
    for entry in cfg["model_list"]:
        if not isinstance(entry, dict) or not entry.get("model_name"):
            raise SystemExit(f"{path}: every model_list entry needs a model_name")
    return cfg


def picker_models(cfg: dict) -> list[dict]:
    """Models to list in /model, in config order, one per model_name."""
    seen: set[str] = set()
    models = []
    for entry in cfg["model_list"]:
        name = str(entry["model_name"])
        if name in seen:  # LiteLLM allows several deployments per name (load balancing)
            continue
        seen.add(name)
        picker = entry.get("picker") or {}
        if not picker.get("show", True):
            continue
        models.append({
            "name": name,
            "display_name": str(picker.get("display_name") or name),
            "description": str(picker.get("description") or ""),
            "context_1m": bool(picker.get("context_1m", False)),
        })
    return models


def picker_id(model: dict) -> str:
    pid = model["name"] if model["name"].startswith("claude-") else GATEWAY_PREFIX + model["name"]
    return pid + ONE_M_SUFFIX if model["context_1m"] else pid


def models_payload(models: list[dict]) -> dict:
    data = [
        {
            "type": "model",
            "id": picker_id(m),
            "display_name": m["display_name"],
            "created_at": CREATED_AT,
            "description": m["description"],
        }
        for m in models
    ]
    return {
        "data": data,
        "has_more": False,
        "first_id": data[0]["id"] if data else None,
        "last_id": data[-1]["id"] if data else None,
    }


def litellm_config(cfg: dict) -> dict:
    """config.yaml without the gateway-only `picker` blocks."""
    out = {k: v for k, v in cfg.items() if k != "model_list"}
    out["model_list"] = [{k: v for k, v in e.items() if k != "picker"} for e in cfg["model_list"]]
    return out


def upstream_model(requested: str) -> str:
    """'claude-gateway:gemini-2.5-pro[1m]' -> 'gemini-2.5-pro'; 'claude-opus-5-5[1m]' -> 'claude-opus-5-5'."""
    model = requested.strip()
    if model.startswith(GATEWAY_PREFIX):
        model = model[len(GATEWAY_PREFIX):]
    if model.lower().endswith(ONE_M_SUFFIX):
        model = model[: -len(ONE_M_SUFFIX)]
    return model


def model_targets(cfg: dict) -> dict[str, str]:
    """model_name -> litellm_params.model (the provider route), first deployment wins."""
    targets: dict[str, str] = {}
    for entry in cfg["model_list"]:
        targets.setdefault(str(entry["model_name"]), str((entry.get("litellm_params") or {}).get("model", "")))
    return targets


def supports_prompt_caching(target: str) -> bool:
    """Claude Code's cache_control markers only make sense for Claude models
    (anthropic/claude-*, openrouter/anthropic/claude-*, bedrock/...claude..., vertex_ai/claude-*).
    For other providers LiteLLM turns them into the provider's own caching (for Gemini:
    stored "context caching", which free-tier keys can't use)."""
    return "claude" in target.lower()


def strip_cache_control(payload: dict) -> int:
    """Remove Anthropic prompt-caching markers from a Messages request; returns how many.
    Only the places the Messages API allows them are touched, so a tool parameter that
    happens to be named cache_control (inside input_schema) is left alone."""
    removed = 0

    def drop(block) -> None:
        nonlocal removed
        if isinstance(block, dict) and "cache_control" in block:
            del block["cache_control"]
            removed += 1

    drop(payload)
    if isinstance(payload.get("system"), list):
        for block in payload["system"]:
            drop(block)
    if isinstance(payload.get("tools"), list):
        for tool in payload["tools"]:
            drop(tool)
    if isinstance(payload.get("messages"), list):
        for message in payload["messages"]:
            content = message.get("content") if isinstance(message, dict) else None
            if not isinstance(content, list):
                continue
            for block in content:
                drop(block)
                inner = block.get("content") if isinstance(block, dict) else None
                if isinstance(inner, list):  # tool_result blocks carry their own content list
                    for sub in inner:
                        drop(sub)
    return removed


def rewrite_body(body: bytes, content_type: str, targets: dict[str, str] | None = None) -> bytes:
    """Map the picker ID back to the config.yaml model_name and, for models that aren't
    Claude, remove the prompt-caching markers. Returns the body untouched if nothing changed."""
    if not body or "json" not in (content_type or "").lower():
        return body
    try:
        payload = json.loads(body)
    except ValueError:
        return body
    if not isinstance(payload, dict) or not isinstance(payload.get("model"), str):
        return body
    changed = False
    name = upstream_model(payload["model"])
    if name != payload["model"]:
        payload["model"] = name
        changed = True
    if targets is not None and name in targets and not supports_prompt_caching(targets[name]):
        changed = strip_cache_control(payload) > 0 or changed
    if not changed:
        return body
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def error_body(error_type: str, message: str) -> bytes:
    return json.dumps({"type": "error", "error": {"type": error_type, "message": message}}).encode()


def body_model(body: bytes) -> str | None:
    """The "model" field of a JSON request body, if there is one."""
    try:
        payload = json.loads(body) if body else None
    except ValueError:
        return None
    model = payload.get("model") if isinstance(payload, dict) else None
    return model if isinstance(model, str) else None


def error_summary(data: bytes, limit: int = 600) -> str:
    """The human-readable message out of an Anthropic-, OpenAI- or LiteLLM-style error body."""
    text = data.decode("utf-8", "replace").strip()
    try:
        payload = json.loads(text)
    except ValueError:
        return text[:limit]
    message = None
    if isinstance(payload, dict):
        err = payload.get("error", payload)
        if isinstance(err, dict):
            message = err.get("message") or err.get("detail")
        elif isinstance(err, str):
            message = err
        message = message or payload.get("detail") or payload.get("message")
    return str(message or text)[:limit]


# Shown under an upstream error in the gateway terminal.
ERROR_HINTS = {
    400: "the provider rejected the request; the message above says why",
    401: "check the provider's API key in .env",
    403: "your provider key has no access to this model",
    404: "the provider doesn't know this model ID: fix litellm_params.model in config.yaml "
         "(run doctor.py to see the IDs your keys can use)",
    429: "rate limit or quota reached at the provider. Free-tier keys have low limits and Claude Code "
         "sends large, frequent requests; enabling billing on the key usually fixes it",
}


# ---------------------------------------------------------------- HTTP front

class GatewayHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "claude-personal-gateway"
    upstream = "http://127.0.0.1:4001"
    models: list[dict] = []
    targets: dict[str, str] = {}     # model_name -> provider route, from config.yaml
    caching_noted: set[str] = set()  # models we already logged the caching note for
    master_key = ""
    picked_model: str | None = None  # what Claude Code asked for, per request
    sent_model: str | None = None    # what was forwarded to LiteLLM

    def log_message(self, fmt, *args):
        sys.stderr.write("[gateway] " + (fmt % args) + "\n")

    def _log_upstream_error(self, status: int, data: bytes) -> None:
        model = ""
        if self.sent_model:
            model = f" for model {self.sent_model!r}"
            if self.picked_model and self.picked_model != self.sent_model:
                model += f" (picked as {self.picked_model!r})"
        self.log_message("%s", f"LiteLLM answered {status}{model}: {error_summary(data)}")
        hint = ERROR_HINTS.get(status)
        if hint:
            self.log_message("%s", f"  -> {hint}")

    # -- helpers
    def _authorized(self) -> bool:
        if not self.master_key:
            return True
        auth = self.headers.get("Authorization", "")
        candidates = [auth[7:].strip() if auth.lower().startswith("bearer ") else "",
                      self.headers.get("x-api-key", "")]
        key = self.master_key.encode()
        return any(c and hmac.compare_digest(c.encode(), key) for c in candidates)

    def _send_json(self, status: int, payload: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _route(self) -> str:
        return urllib.parse.urlsplit(self.path).path.rstrip("/")

    # -- /v1/models
    def _serve_models(self, route: str) -> None:
        if not self._authorized():
            return self._send_json(401, error_body("authentication_error", "wrong gateway key (LITELLM_MASTER_KEY)"))
        if route == "/v1/models":
            ids = [picker_id(m) for m in self.models]
            self.log_message("%s", f"sent the model list to Claude Code ({len(ids)}): {', '.join(ids)}")
            return self._send_json(200, json.dumps(models_payload(self.models)).encode())
        wanted = urllib.parse.unquote(route[len("/v1/models/"):])
        for m in self.models:
            if wanted in (picker_id(m), m["name"]) or upstream_model(wanted) == m["name"]:
                return self._send_json(200, json.dumps(models_payload([m])["data"][0]).encode())
        self.log_message("%s", f"Claude Code looked up {wanted!r}, which config.yaml doesn't list (answered 404)")
        self._send_json(404, error_body("not_found_error", f"model {wanted!r} is not listed in config.yaml"))

    # -- everything else goes to LiteLLM
    def _forward(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        body = rewrite_body(raw, self.headers.get("Content-Type", ""), self.targets)
        self.picked_model, self.sent_model = body_model(raw), body_model(body)
        target = self.targets.get(self.sent_model or "")
        if target and not supports_prompt_caching(target) and self.sent_model not in self.caching_noted:
            self.caching_noted.add(self.sent_model)
            self.log_message("%s", f"{self.sent_model} ({target}): leaving out Claude prompt-caching markers "
                                   "(not a Claude model; e.g. Gemini would turn them into paid context caching)")
        headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP_BY_HOP}
        has_body = bool(body) or self.command in ("POST", "PUT", "PATCH")
        request = urllib.request.Request(
            self.upstream + self.path, data=body if has_body else None, headers=headers, method=self.command)
        try:
            response = OPENER.open(request, timeout=UPSTREAM_TIMEOUT_S)
        except urllib.error.HTTPError as err:  # 4xx/5xx from LiteLLM: pass it through as-is
            response = err
        except (urllib.error.URLError, OSError) as err:
            return self._send_json(502, error_body("api_error", f"LiteLLM at {self.upstream} is not reachable: {err}"))
        try:
            with response:
                self._relay(response)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True  # Claude Code hung up (e.g. Esc); nothing to do

    def _relay(self, response) -> None:
        status = getattr(response, "status", None) or response.code
        self.send_response(status)
        for key, value in response.headers.items():
            if key.lower() not in HOP_BY_HOP:
                self.send_header(key, value)
        if status >= 400:
            # Errors are small. Read them whole so the real reason reaches this terminal;
            # Claude Code only shows a generic message for some of them (e.g. 404).
            data = response.read()
            self._log_upstream_error(status, data)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        length = response.headers.get("Content-Length")
        if length is not None:
            self.send_header("Content-Length", length)
            self.end_headers()
            shutil.copyfileobj(response, self.wfile)
            return
        # Streaming (SSE) or unknown length: re-chunk as it arrives.
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        read = getattr(response, "read1", response.read)
        while True:
            chunk = read(65536)
            if not chunk:
                break
            self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
            self.wfile.flush()
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()

    # -- verbs
    def do_GET(self):
        route = self._route()
        if route == "/v1/models" or route.startswith("/v1/models/"):
            return self._serve_models(route)
        self._forward()

    def do_HEAD(self):  # connectivity probes
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self):
        self._forward()

    do_PUT = do_PATCH = do_DELETE = do_POST


# ---------------------------------------------------------------- LiteLLM child

def find_litellm() -> str:
    name = "litellm.exe" if os.name == "nt" else "litellm"
    beside_python = Path(sys.executable).parent / name  # .venv/bin or .venv\Scripts
    if beside_python.exists():
        return str(beside_python)
    found = shutil.which("litellm")
    if found:
        return found
    raise SystemExit("litellm not found. Run setup.sh / setup.ps1 first, or use --no-litellm.")


def wait_until_up(url: str, child: subprocess.Popen, timeout_s: int = 180) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if child.poll() is not None:
            raise SystemExit(f"LiteLLM exited with code {child.returncode}; its error is printed above.")
        try:
            OPENER.open(url + "/health/liveliness", timeout=3).close()
            return
        except urllib.error.HTTPError:
            return  # it answered, so it is up
        except (urllib.error.URLError, OSError):
            time.sleep(1)
    raise SystemExit(f"LiteLLM did not start within {timeout_s}s.")


def stop(child: subprocess.Popen | None) -> None:
    if child is None or child.poll() is not None:
        return
    child.terminate()
    try:
        child.wait(timeout=10)
    except subprocess.TimeoutExpired:
        child.kill()


# ---------------------------------------------------------------- main

def main() -> None:
    parser = argparse.ArgumentParser(description="Personal Claude Code gateway (LiteLLM + model picker).")
    parser.add_argument("--config", default=str(KIT / "config.yaml"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("GATEWAY_PORT", "4000")))
    parser.add_argument("--litellm-port", type=int, default=4001)
    parser.add_argument("--no-litellm", action="store_true", help="don't start LiteLLM; forward to --litellm-url")
    parser.add_argument("--litellm-url", help="LiteLLM base URL (default http://127.0.0.1:<litellm-port>)")
    args = parser.parse_args()

    load_env_file(KIT / ".env")
    cfg = load_config(Path(args.config))
    models = picker_models(cfg)
    master_key = os.environ.get("LITELLM_MASTER_KEY", "")
    if not master_key:
        print("warning: LITELLM_MASTER_KEY is empty, so the gateway accepts any key.", file=sys.stderr)
    upstream = (args.litellm_url or f"http://127.0.0.1:{args.litellm_port}").rstrip("/")

    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))

    child = None
    try:
        if not args.no_litellm:
            generated = KIT / ".litellm.generated.yaml"
            generated.write_text(yaml.safe_dump(litellm_config(cfg), sort_keys=False), encoding="utf-8")
            print(f"Starting LiteLLM on {upstream} ...", flush=True)
            child = subprocess.Popen(
                [find_litellm(), "--config", str(generated), "--host", "127.0.0.1", "--port", str(args.litellm_port)])
            wait_until_up(upstream, child)

        GatewayHandler.upstream = upstream
        GatewayHandler.models = models
        GatewayHandler.targets = model_targets(cfg)
        GatewayHandler.master_key = master_key
        server = ThreadingHTTPServer(("127.0.0.1", args.port), GatewayHandler)
        server.daemon_threads = True

        print(f"\nGateway ready on http://localhost:{args.port}  ->  LiteLLM {upstream}")
        print("Extra models in the Claude Code /model picker:")
        for m in models:
            print(f"  {m['display_name']:<24} {picker_id(m)}")
        print("Press Ctrl+C to stop.\n", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
    finally:
        stop(child)


if __name__ == "__main__":
    main()