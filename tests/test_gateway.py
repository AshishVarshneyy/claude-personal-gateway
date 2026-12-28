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
import doctor  # noqa: E402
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
        body = json.dumps({"model": "claude-gateway:gemini-2.5-pro[1m]", "messages": [{"content": "hÃ©llo"}]}).encode()
        out = json.loads(gateway.rewrite_body(body, "application/json"))
        self.assertEqual(out["model"], "gemini-2.5-pro")
        self.assertEqual(out["messages"][0]["content"], "hÃ©llo")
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

    def test_upstream_404_is_logged_with_reason_and_passed_through(self):
        # Shape of the error LiteLLM returns when Google doesn't know the model ID.
        err = json.dumps({"error": {"message": "litellm.NotFoundError: GeminiException - "
                                               "models/gemini-2.5-pro is not found for API version v1beta",
                                    "type": None, "param": None, "code": "404"}}).encode()

        class FakeOpener:
            def open(self, request, timeout=None):
                return FakeResponse(404, {"Content-Type": "application/json",
                                          "Transfer-Encoding": "chunked"}, [err[:40], err[40:]])

        gateway.OPENER = FakeOpener()
        logged = []
        body = json.dumps({"model": "claude-gateway:gemini-2.5-pro[1m]", "stream": True}).encode()
        h = make_handler("POST", "/v1/messages?beta=true", body=body,
                         headers={"Content-Type": "application/json", "Authorization": "Bearer sk-test"})
        h.log_message = lambda fmt, *a: logged.append(fmt % a)
        h.do_POST()

        status, hdrs, out = parse_raw_response(h.wfile.getvalue())
        self.assertEqual((status, out), (404, err))           # Claude Code still gets the real error
        self.assertEqual(int(hdrs["content-length"]), len(err))
        self.assertNotIn("transfer-encoding", hdrs)
        line = next(l for l in logged if l.startswith("LiteLLM answered 404"))
        self.assertIn("'gemini-2.5-pro'", line)
        self.assertIn("picked as 'claude-gateway:gemini-2.5-pro[1m]'", line)
        self.assertIn("models/gemini-2.5-pro is not found", line)
        self.assertTrue(any("doctor.py" in l for l in logged))

    def test_unknown_model_lookup_is_logged(self):
        logged = []
        h = make_handler(path="/v1/models/claude-gateway:nope", headers={"Authorization": "Bearer sk-test"})
        h.log_message = lambda fmt, *a: logged.append(fmt % a)
        h.do_GET()
        self.assertEqual(parse_raw_response(h.wfile.getvalue())[0], 404)
        self.assertTrue(any("claude-gateway:nope" in l for l in logged))


def claude_code_style_request(model: str) -> dict:
    """Where Claude Code puts cache_control markers in a Messages request."""
    eph = {"type": "ephemeral"}
    return {
        "model": model,
        "max_tokens": 32000,
        "stream": True,
        "system": [{"type": "text", "text": "You are Claude Code.", "cache_control": eph},
                   {"type": "text", "text": "env info"}],
        "tools": [
            {"name": "Bash", "description": "run", "cache_control": eph,
             "input_schema": {"type": "object", "properties": {
                 "cache_control": {"type": "string"},   # a parameter that happens to share the name
                 "command": {"type": "string"}}}},
            {"name": "Read", "description": "read", "input_schema": {"type": "object"}},
        ],
        "messages": [
            {"role": "user", "content": "plain string content"},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t1", "cache_control": eph,
                 "content": [{"type": "text", "text": "out", "cache_control": eph}]},
                {"type": "text", "text": "next", "cache_control": eph},
            ]},
        ],
    }


def cache_marker_count(payload) -> int:
    """cache_control keys anywhere, except as a tool parameter name."""
    if isinstance(payload, list):
        return sum(cache_marker_count(x) for x in payload)
    if not isinstance(payload, dict):
        return 0
    return sum((k == "cache_control") + (0 if k == "input_schema" else cache_marker_count(v))
               for k, v in payload.items())


class PromptCachingTests(unittest.TestCase):
    TARGETS = {
        "gemini-3.1-pro-preview": "gemini/gemini-3.1-pro-preview",
        "claude-sonnet-5-5": "anthropic/claude-sonnet-5-5",
        "claude-sonnet-alias": "gemini/gemini-2.5-pro",          # Claude-looking name routed to Gemini
        "or-claude": "openrouter/anthropic/claude-sonnet-5-5",
    }

    def rewrite(self, model):
        body = json.dumps(claude_code_style_request(model)).encode()
        return json.loads(gateway.rewrite_body(body, "application/json", self.TARGETS))

    def test_supports_prompt_caching(self):
        self.assertTrue(gateway.supports_prompt_caching("anthropic/claude-opus-5-5"))
        self.assertTrue(gateway.supports_prompt_caching("openrouter/anthropic/claude-sonnet-5-5"))
        self.assertTrue(gateway.supports_prompt_caching("bedrock/us.anthropic.claude-sonnet-5-5"))
        self.assertFalse(gateway.supports_prompt_caching("gemini/gemini-3.1-pro-preview"))
        self.assertFalse(gateway.supports_prompt_caching("ollama_chat/qwen3-coder:30b"))

    def test_markers_removed_for_gemini(self):
        self.assertEqual(cache_marker_count(claude_code_style_request("x")), 5)
        out = self.rewrite("claude-gateway:gemini-3.1-pro-preview[1m]")
        self.assertEqual(out["model"], "gemini-3.1-pro-preview")
        self.assertEqual(cache_marker_count(out), 0)
        # everything else is untouched
        self.assertIn("cache_control", out["tools"][0]["input_schema"]["properties"])
        self.assertEqual(out["system"][0]["text"], "You are Claude Code.")
        self.assertEqual(out["messages"][2]["content"][0]["content"][0]["text"], "out")
        self.assertEqual(out["messages"][0]["content"], "plain string content")
        self.assertEqual(out["max_tokens"], 32000)

    def test_routing_decides_not_the_name(self):
        self.assertEqual(cache_marker_count(self.rewrite("claude-sonnet-alias")), 0)

    def test_markers_kept_for_claude(self):
        self.assertEqual(cache_marker_count(self.rewrite("claude-sonnet-5-5[1m]")), 5)
        self.assertEqual(cache_marker_count(self.rewrite("or-claude")), 5)

    def test_unknown_model_left_alone(self):
        body = json.dumps(claude_code_style_request("not-in-config")).encode()
        self.assertIs(gateway.rewrite_body(body, "application/json", self.TARGETS), body)

    def test_top_level_marker_removed(self):
        req = {"model": "gemini-3.1-pro-preview", "cache_control": {"type": "ephemeral"}, "messages": []}
        self.assertEqual(gateway.strip_cache_control(req), 1)
        self.assertNotIn("cache_control", req)

    def test_model_targets(self):
        self.assertEqual(gateway.model_targets(SAMPLE)["gemini-2.5-pro"], "gemini/gemini-2.5-pro")  # first wins
        self.assertEqual(gateway.model_targets(SAMPLE)["claude-opus-5-5"], "anthropic/claude-opus-5-5")

    def test_handler_strips_and_notes_once(self):
        seen = []

        class FakeOpener:
            def open(self, request, timeout=None):
                seen.append(json.loads(request.data))
                return FakeResponse(200, {"Content-Type": "application/json", "Content-Length": "2"}, [b"{}"])

        old = (gateway.OPENER, gateway.GatewayHandler.targets, gateway.GatewayHandler.caching_noted)
        gateway.OPENER = FakeOpener()
        gateway.GatewayHandler.targets, gateway.GatewayHandler.caching_noted = dict(self.TARGETS), set()
        try:
            logged = []
            for _ in range(2):
                body = json.dumps(claude_code_style_request("claude-gateway:gemini-3.1-pro-preview[1m]")).encode()
                h = make_handler("POST", "/v1/messages", body=body, headers={"Content-Type": "application/json"})
                h.log_message = lambda fmt, *a: logged.append(fmt % a)
                h.do_POST()
        finally:
            gateway.OPENER, gateway.GatewayHandler.targets, gateway.GatewayHandler.caching_noted = old
        self.assertEqual([cache_marker_count(b) for b in seen], [0, 0])
        self.assertEqual(sum("prompt-caching" in l for l in logged), 1)


class ErrorParsingTests(unittest.TestCase):
    def test_error_summary_formats(self):
        cases = [
            (b'{"type":"error","error":{"type":"not_found_error","message":"model: x"}}', "model: x"),
            (b'{"error":{"message":"litellm.NotFoundError: gone","code":"404"}}', "litellm.NotFoundError: gone"),
            (b'{"error":"plain string"}', "plain string"),
            (b'{"detail":"Not Found"}', "Not Found"),
            (b"<html>Bad Gateway</html>", "<html>Bad Gateway</html>"),
            (b"", ""),
        ]
        for raw, expected in cases:
            self.assertEqual(gateway.error_summary(raw), expected, raw)

    def test_body_model(self):
        self.assertEqual(gateway.body_model(b'{"model":"m"}'), "m")
        self.assertIsNone(gateway.body_model(b'{"model":1}'))
        self.assertIsNone(gateway.body_model(b"nope"))
        self.assertIsNone(gateway.body_model(b""))
        self.assertIsNone(gateway.body_model(b"[1]"))


class DoctorTests(unittest.TestCase):
    def setUp(self):
        self._opener = gateway.OPENER

    def tearDown(self):
        gateway.OPENER = self._opener

    def test_models_to_check_uses_claude_code_ids(self):
        checks = {m["name"]: m for m in doctor.models_to_check(SAMPLE)}
        self.assertEqual(len(checks), 4)  # duplicate gemini deployment counted once
        self.assertEqual(checks["claude-opus-5-5"]["send_as"], "claude-opus-5-5")  # hidden: plain name
        self.assertEqual(checks["gemini-2.5-pro"]["send_as"], "claude-gateway:gemini-2.5-pro[1m]")
        self.assertEqual(checks["gemini-2.5-pro"]["target"], "gemini/gemini-2.5-pro")

    def test_ping_reports_provider_error(self):
        seen = {}

        class FakeOpener:
            def open(self, request, timeout=None):
                seen["body"] = json.loads(request.data)
                seen["auth"] = request.get_header("Authorization")
                raise gateway.urllib.error.HTTPError(
                    request.full_url, 404, "Not Found", headers_from({}),
                    io.BytesIO(b'{"error":{"message":"models/gemini-2.5-pro is not found"}}'))

        gateway.OPENER = FakeOpener()
        ok, detail = doctor.ping(4000, "sk-test", "claude-gateway:gemini-2.5-pro[1m]")
        self.assertFalse(ok)
        self.assertEqual(detail, "HTTP 404: models/gemini-2.5-pro is not found")
        self.assertEqual(seen["body"]["model"], "claude-gateway:gemini-2.5-pro[1m]")
        self.assertEqual(seen["body"]["max_tokens"], 16)
        self.assertEqual(seen["auth"], "Bearer sk-test")

    def test_ping_ok(self):
        class FakeOpener:
            def open(self, request, timeout=None):
                return FakeResponse(200, {"Content-Type": "application/json"}, [b"{}"])

        gateway.OPENER = FakeOpener()
        self.assertEqual(doctor.ping(4000, "k", "claude-opus-5-5"), (True, "HTTP 200"))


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
            configure.write_settings(path, {"keep": 1, "new": "Â·"})
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"keep": 1, "new": "Â·"})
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