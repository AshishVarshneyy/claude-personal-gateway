"""Offline tests: no sockets are opened and LiteLLM is not needed.

Run:  python tests/test_gateway.py        (from the kit folder, with the venv's python)
"""
from __future__ import annotations

import http.client
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(KIT))

import configure  # noqa: E402
import gateway  # noqa: E402
from envfile import parse_env  # noqa: E402


def headers_from(pairs: dict) -> http.client.HTTPMessage:
    raw = "".join(f"{k}: {v}\r\n" for k, v in pairs.items()) + "\r\n"
    return http.client.parse_headers(io.BytesIO(raw.encode()))


class FakeResponse:
    """Stands in for the http.client response LiteLLM would return."""

    def __init__(self, status=200, headers=None, chunks=(b"",)):
        self.status = status
        self.code = status
        self.headers = headers_from(headers or {})
        self._chunks = list(chunks)

    def read1(self, _n=-1):
        return self._chunks.pop(0) if self._chunks else b""

    def read(self, n=-1):
        if n is None or n < 0:
            out, self._chunks = b"".join(self._chunks), []
            return out
        return self.read1(n)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def make_handler(method="GET", path="/v1/models", headers=None, body=b""):
    h = object.__new__(gateway.GatewayHandler)
    h.command, h.path = method, path
    h.request_version = "HTTP/1.1"
    h.requestline = f"{method} {path} HTTP/1.1"
    h.client_address = ("127.0.0.1", 0)
    h.close_connection = False
    hdrs = dict(headers or {})
    if body:
        hdrs["Content-Length"] = str(len(body))
    h.headers = headers_from(hdrs)
    h.rfile = io.BytesIO(body)
    h.wfile = io.BytesIO()
    h.log_message = lambda *a: None
    return h


def parse_raw_response(raw: bytes):
    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.decode().split("\r\n")
    status = int(lines[0].split()[1])
    hdrs = {k.lower(): v for k, v in (l.split(": ", 1) for l in lines[1:])}
    return status, hdrs, body


SAMPLE = {
    "model_list": [
        {"model_name": "claude-opus-5-5", "litellm_params": {"model": "anthropic/claude-opus-5-5"},
         "picker": {"show": False}},
        {"model_name": "claude-sonnet-5-6", "litellm_params": {"model": "anthropic/claude-sonnet-5-6"},
         "picker": {"display_name": "Sonnet 5.6", "description": "d1", "context_1m": True}},
        {"model_name": "gemini-2.5-pro", "litellm_params": {"model": "gemini/gemini-2.5-pro"},
         "picker": {"display_name": "Gemini 2.5 Pro", "context_1m": True}},
        {"model_name": "gemini-2.5-pro", "litellm_params": {"model": "gemini/gemini-2.5-pro", "rpm": 5}},
        {"model_name": "qwen-local", "litellm_params": {"model": "ollama_chat/qwen"}},
    ],
    "general_settings": {"master_key": "os.environ/LITELLM_MASTER_KEY"},
}


class PickerTests(unittest.TestCase):
    def test_ids_match_work_gateway_convention(self):
        models = gateway.picker_models(SAMPLE)
        self.assertEqual([gateway.picker_id(m) for m in models], [
            "claude-sonnet-5-6[1m]",               # Claude: plain id
            "claude-gateway:gemini-2.5-pro[1m]",   # non-Claude: marker prefix
            "claude-gateway:qwen-local",           # no 1M window: no suffix
        ])

    def test_payload_shape(self):
        payload = gateway.models_payload(gateway.picker_models(SAMPLE))
        self.assertFalse(payload["has_more"])
        self.assertEqual(payload["first_id"], "claude-sonnet-5-6[1m]")
        self.assertEqual(payload["last_id"], "claude-gateway:qwen-local")
        first = payload["data"][0]
        self.assertEqual(set(first), {"type", "id", "display_name", "created_at", "description"})
        self.assertEqual(first["type"], "model")
        self.assertEqual(payload["data"][2]["display_name"], "qwen-local")  # falls back to model_name

    def test_upstream_model_mapping(self):
        cases = {
            "claude-gateway:gemini-2.5-pro[1m]": "gemini-2.5-pro",
            "claude-gateway:qwen-local": "qwen-local",
            "claude-opus-5-5[1m]": "claude-opus-5-5",
            "claude-opus-5-5[1M]": "claude-opus-5-5",
            "gemini-2.5-pro": "gemini-2.5-pro",
            " claude-haiku-5-5 ": "claude-haiku-5-5",
        }
        for given, expected in cases.items():
            self.assertEqual(gateway.upstream_model(given), expected, given)

    def test_litellm_config_drops_picker_only(self):
        out = gateway.litellm_config(SAMPLE)
        self.assertTrue(all("picker" not in e for e in out["model_list"]))
        self.assertEqual(len(out["model_list"]), len(SAMPLE["model_list"]))
        self.assertEqual(out["general_settings"], SAMPLE["general_settings"])
        self.assertIn("picker", SAMPLE["model_list"][0])  # original untouched

    def test_rewrite_body(self):
        body = json.dumps({"model": "claude-gateway:gemini-2.5-pro[1m]", "messages": [{"content": "héllo"}]}).encode()
        out = json.loads(gateway.rewrite_body(body, "application/json"))
        self.assertEqual(out["model"], "gemini-2.5-pro")
        self.assertEqual(out["messages"][0]["content"], "héllo")
        unchanged = json.dumps({"model": "claude-opus-5-5"}).encode()
        self.assertIs(gateway.rewrite_body(unchanged, "application/json"), unchanged)
        self.assertEqual(gateway.rewrite_body(b"not json", "application/json"), b"not json")
        self.assertEqual(gateway.rewrite_body(body, "text/plain"), body)


class ShippedConfigTests(unittest.TestCase):
    def test_config_yaml_is_valid(self):
        cfg = gateway.load_config(KIT / "config.yaml")
        for entry in cfg["model_list"]:
            self.assertIn("model", entry.get("litellm_params", {}), entry["model_name"])
        shown = {m["name"] for m in gateway.picker_models(cfg)}
        # The three family models are reached via Opus/Sonnet/Haiku, so not listed twice.
        for family_model, _, _ in configure.FAMILIES.values():
            self.assertNotIn(gateway.upstream_model(family_model), shown)
            self.assertIn(gateway.upstream_model(family_model), {e["model_name"] for e in cfg["model_list"]},
                          "family default must be routable")
        self.assertTrue(all("picker" not in e for e in gateway.litellm_config(cfg)["model_list"]))

    def test_env_example_has_placeholder(self):
        values = parse_env((KIT / ".env.example").read_text(encoding="utf-8"))
        self.assertEqual(values["LITELLM_MASTER_KEY"], configure.KEY_PLACEHOLDER)


class HandlerTests(unittest.TestCase):
    def setUp(self):
        gateway.GatewayHandler.models = gateway.picker_models(SAMPLE)
        gateway.GatewayHandler.master_key = "sk-test"
        gateway.GatewayHandler.upstream = "http://127.0.0.1:4001"
        self._opener = gateway.OPENER

    def tearDown(self):
        gateway.OPENER = self._opener

    def test_models_requires_key(self):
        h = make_handler(path="/v1/models?limit=1000")
        h.do_GET()
        self.assertEqual(parse_raw_response(h.wfile.getvalue())[0], 401)

    def test_models_with_bearer_and_x_api_key(self):
        for hdr in ({"Authorization": "Bearer sk-test"}, {"x-api-key": "sk-test"}):
            h = make_handler(path="/v1/models?limit=1000", headers=hdr)
            h.do_GET()
            status, hdrs, body = parse_raw_response(h.wfile.getvalue())
            self.assertEqual(status, 200)
            self.assertEqual(int(hdrs["content-length"]), len(body))
            self.assertEqual(len(json.loads(body)["data"]), 3)

    def test_single_model_lookup(self):
        h = make_handler(path="/v1/models/claude-gateway%3Agemini-2.5-pro%5B1m%5D",
                         headers={"Authorization": "Bearer sk-test"})
        h.do_GET()
        status, _, body = parse_raw_response(h.wfile.getvalue())
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["display_name"], "Gemini 2.5 Pro")
        h = make_handler(path="/v1/models/nope", headers={"Authorization": "Bearer sk-test"})
        h.do_GET()
        self.assertEqual(parse_raw_response(h.wfile.getvalue())[0], 404)

    def test_forward_rewrites_model_and_streams(self):
        seen = {}
        sse = [b"event: message_start\ndata: {}\n\n", b"event: message_stop\ndata: {}\n\n"]

        class FakeOpener:
            def open(self, request, timeout=None):
                seen["url"] = request.full_url
                seen["body"] = json.loads(request.data)
                seen["headers"] = {k.lower(): v for k, v in request.header_items()}
                return FakeResponse(200, {"Content-Type": "text/event-stream",
                                          "Transfer-Encoding": "chunked"}, sse)

        gateway.OPENER = FakeOpener()
        body = json.dumps({"model": "claude-gateway:gemini-2.5-pro[1m]", "stream": True}).encode()
        h = make_handler("POST", "/v1/messages?beta=true", body=body, headers={
            "Authorization": "Bearer sk-test", "Content-Type": "application/json",
            "anthropic-beta": "context-1m", "Connection": "keep-alive", "Host": "localhost:4000"})
        h.do_POST()

        self.assertEqual(seen["url"], "http://127.0.0.1:4001/v1/messages?beta=true")
        self.assertEqual(seen["body"]["model"], "gemini-2.5-pro")
        self.assertEqual(seen["headers"]["authorization"], "Bearer sk-test")
        self.assertEqual(seen["headers"]["anthropic-beta"], "context-1m")
        self.assertNotIn("connection", seen["headers"])
        self.assertNotIn("host", seen["headers"])

        status, hdrs, raw = parse_raw_response(h.wfile.getvalue())
        self.assertEqual(status, 200)
        self.assertEqual(hdrs["transfer-encoding"], "chunked")
        self.assertEqual(hdrs["content-type"], "text/event-stream")
        decoded, rest = b"", raw
        while True:
            size_line, _, rest = rest.partition(b"\r\n")
            size = int(size_line, 16)
            if size == 0:
                break
            decoded, rest = decoded + rest[:size], rest[size + 2:]
        self.assertEqual(decoded, b"".join(sse))

    def test_forward_passes_errors_through(self):
        err = json.dumps({"type": "error", "error": {"type": "invalid_request_error", "message": "x"}}).encode()

        class FakeOpener:
            def open(self, request, timeout=None):
                return FakeResponse(400, {"Content-Type": "application/json",
                                          "Content-Length": str(len(err))}, [err])

        gateway.OPENER = FakeOpener()
        h = make_handler("POST", "/v1/messages", body=b'{"model":"x"}',
                         headers={"Content-Type": "application/json"})
        h.do_POST()
        status, hdrs, body = parse_raw_response(h.wfile.getvalue())
        self.assertEqual((status, body), (400, err))

    def test_litellm_down_gives_502(self):
        class FakeOpener:
            def open(self, request, timeout=None):
                raise gateway.urllib.error.URLError("connection refused")

        gateway.OPENER = FakeOpener()
        h = make_handler("POST", "/v1/messages", body=b'{"model":"x"}',
                         headers={"Content-Type": "application/json"})
        h.do_POST()
        status, _, body = parse_raw_response(h.wfile.getvalue())
        self.assertEqual(status, 502)
        self.assertEqual(json.loads(body)["error"]["type"], "api_error")


class ConfigureTests(unittest.TestCase):
    def test_apply_keeps_unrelated_settings(self):
        data = {"permissions": {"allow": ["Bash(ls)"]}, "env": {"FOO": "1"},
                "modelSettings": {"claude-opus-5-5": {"other": True}}}
        out = configure.apply(data, "sk-local-abc", 4000)
        self.assertEqual(out["permissions"], {"allow": ["Bash(ls)"]})
        self.assertEqual(out["env"]["FOO"], "1")
        self.assertEqual(out["env"]["ANTHROPIC_BASE_URL"], "http://localhost:4000")
        self.assertEqual(out["env"]["ANTHROPIC_AUTH_TOKEN"], "sk-local-abc")
        self.assertEqual(out["env"]["CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY"], "1")
        self.assertEqual(out["env"]["ANTHROPIC_DEFAULT_OPUS_MODEL"], "claude-opus-5-5[1m]")
        self.assertEqual(out["effortLevel"], "xhigh")
        self.assertEqual(out["modelSettings"]["claude-opus-5-5"],
                         {"other": True, "effortLevel": "xhigh", "autoCompactWindow": 1000000})

    def test_uninstall_removes_only_owned_keys(self):
        data = configure.apply({"env": {"FOO": "1"}}, "k", 4000)
        out = configure.remove(data)
        self.assertEqual(out["env"], {"FOO": "1"})
        self.assertNotIn("env", configure.remove(configure.apply({}, "k", 4000)))

    def test_write_settings_backs_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            path.write_text('{"keep": 1}', encoding="utf-8")
            configure.write_settings(path, {"keep": 1, "new": "·"})
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"keep": 1, "new": "·"})
            self.assertEqual(len(list(Path(tmp).glob("settings.json.bak-*"))), 1)

    def test_settings_path_respects_config_dir(self):
        old = os.environ.get("CLAUDE_CONFIG_DIR")
        os.environ["CLAUDE_CONFIG_DIR"] = "/tmp/somewhere"
        try:
            self.assertEqual(configure.settings_path(), Path("/tmp/somewhere/settings.json"))
        finally:
            if old is None:
                os.environ.pop("CLAUDE_CONFIG_DIR")
            else:
                os.environ["CLAUDE_CONFIG_DIR"] = old


class EnvFileTests(unittest.TestCase):
    def test_parse(self):
        text = '# c\nexport A=1\nB = "two words"\nC=\'x\'\nD=\nbad line\nE=a=b\n'
        self.assertEqual(parse_env(text), {"A": "1", "B": "two words", "C": "x", "D": "", "E": "a=b"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
