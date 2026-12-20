from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from urllib.error import HTTPError

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from rig_client.client import (
    RigConfig,
    RigError,
    ask_rig,
    check_health,
    load_rig_config,
    parse_env_file,
    sanitize_detail,
    strip_url_credentials,
)


class _FakeResponse:
    def __init__(self, body: dict, status: int = 200):
        self._raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.status = status

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class RigClientUnitTests(unittest.TestCase):
    def test_strict_length_profiles(self):
        from handoff_auto.core import make_rig_generator

        success = "# Handoff: test\n\n## Последняя тема разговора\nПроверены профили клиента."
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            for profile, effort, limit in (("summary", "low", 8192), ("extract", "none", 4096),
                                           ("interactive", "low", 16384)):
                for partial in ("", "partial"):
                    for twice in (False, True):
                        with self.subTest(profile=profile, partial=partial, twice=twice):
                            calls = []

                            def opener(req, timeout):
                                body = json.loads(req.data)
                                calls.append((body["reasoning_effort"], body["max_tokens"]))
                                cut = len(calls) == 1 or twice
                                return _FakeResponse({"choices": [{
                                    "finish_reason": "length" if cut else "stop",
                                    "message": {"content": partial if cut else success},
                                }]})

                            def run():
                                if profile == "summary":
                                    generate = make_rig_generator(home=home, env={}, opener=opener)
                                    return generate("test", None, "test", 12000, None)
                                cfg = load_rig_config(home=home, env={}, profile=profile)
                                return ask_rig("test", cfg, opener=opener,
                                               retry_on_length_max_tokens=limit * 2).content

                            if twice:
                                with self.assertRaises(RigError) as error:
                                    run()
                                self.assertEqual(error.exception.category, "length_truncated")
                            else:
                                self.assertEqual(run(), success)
                            self.assertEqual(calls, [(effort, limit), (effort, limit * 2)])

    def test_profiles_and_overrides(self):
        with tempfile.TemporaryDirectory() as tmp:
            def config(**kw):
                return load_rig_config(env={}, home=Path(tmp), **kw)

            for opts, expected in [
                ({}, ("low", 16384)),
                ({"lane": "background"}, ("low", 8192)),
                ({"profile": "summary"}, ("low", 8192)),
                ({"profile": "extract"}, ("none", 4096)),
                ({"profile": "review"}, ("high", 32768)),
                ({"profile": "interactive", "lane": "background"}, ("low", 16384)),
                ({"profile": "review", "reasoning_effort": "none", "max_tokens": 777}, ("none", 777)),
            ]:
                cfg = config(**opts)
                self.assertEqual((cfg.reasoning_effort, cfg.max_tokens), expected)
            with self.assertRaises(RigError):
                config(profile="unknown")

    def test_explicit_none_survives_retry_and_unset_stays_absent(self):
        for effort in ("none", None):
            seen = []

            def opener(req, timeout):
                seen.append(json.loads(req.data))
                finish = "length" if len(seen) == 1 else "stop"
                return _FakeResponse({"choices": [{"finish_reason": finish, "message": {"content": "ok"}}]})

            ask_rig("test", RigConfig(reasoning_effort=effort, max_tokens=8),
                    opener=opener, retry_on_length_max_tokens=16, fail_on_length=True)
            self.assertEqual([x["max_tokens"] for x in seen], [8, 16])
            for body in seen:
                self.assertEqual("reasoning_effort" in body, effort is not None)
                self.assertEqual(body.get("reasoning_effort"), effort)


    def test_parse_env_file_and_config_priority(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env_file = root / "local.env"
            env_file.write_text(
                "# comment\n"
                "LOCAL_LLM_URL='http://10.0.0.2:8080/v1'\n"
                'LOCAL_LLM_API_KEY="secret-from-file"\n'
                "export LOCAL_LLM_MODEL=qwen-local\n"
                "RIG_LLM_TIMEOUT=45\n",
                encoding="utf-8-sig",
            )
            parsed = parse_env_file(env_file)
            self.assertEqual(parsed["LOCAL_LLM_URL"], "http://10.0.0.2:8080/v1")
            self.assertEqual(parsed["LOCAL_LLM_API_KEY"], "secret-from-file")
            self.assertEqual(parsed["LOCAL_LLM_MODEL"], "qwen-local")

            cfg = load_rig_config(env={}, env_file=env_file, home=root)
            self.assertEqual(cfg.base_url, "http://10.0.0.2:8080/v1")
            self.assertEqual(cfg.api_key, "secret-from-file")
            self.assertEqual(cfg.model, "qwen-local")
            self.assertEqual(cfg.timeout_sec, 45.0)

            cfg_override = load_rig_config(
                env={"ONEAM_RIG_URL": "http://127.0.0.1:9090/v1"},
                env_file=env_file,
                home=root,
                model="override-model",
                lane="background",
            )
            self.assertEqual(cfg_override.base_url, "http://127.0.0.1:9090/v1")
            self.assertEqual(cfg_override.model, "override-model")
            self.assertEqual(cfg_override.lane, "background")

    def test_sanitize_detail_redacts_secrets_and_credentials(self):
        cleaned = sanitize_detail("Authorization: Bearer sk-super-secret-123 failed with api_key=abc999")
        self.assertNotIn("sk-super-secret-123", cleaned)
        self.assertNotIn("abc999", cleaned)
        self.assertIn("[REDACTED]", cleaned)
        self.assertEqual(
            strip_url_credentials("https://user:pass@llm.example.com:8443/v1/chat/completions?key=1"),
            "https://llm.example.com:8443/v1/chat/completions",
        )

    def test_ask_rig_success_with_reasoning_and_lane_header(self):
        captured = {}

        def fake_opener(req, timeout):
            captured["url"] = req.full_url
            captured["headers"] = {k.lower(): v for k, v in req.header_items()}
            captured["body"] = json.loads(req.data.decode("utf-8"))
            captured["timeout"] = timeout
            return _FakeResponse({
                "model": "qwen4-35b",
                "choices": [{
                    "finish_reason": "stop",
                    "message": {
                        "content": "Готовый ответ",
                        "reasoning_content": "Промежуточные рассуждения",
                    },
                }],
                "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
            })

        cfg = RigConfig(
            base_url="http://127.0.0.1:8080/v1",
            api_key="tok-123",
            model="local",
            lane="background",
            reasoning_effort="medium",
            max_tokens=1024,
            temperature=0.2,
            timeout_sec=30.0,
        )
        res = ask_rig("Привет", cfg, system_prompt="Ты помощник", opener=fake_opener)
        self.assertEqual(res.content, "Готовый ответ")
        self.assertEqual(res.reasoning_content, "Промежуточные рассуждения")
        self.assertEqual(res.finish_reason, "stop")
        self.assertEqual(res.usage["total_tokens"], 20)
        self.assertEqual(captured["url"], "http://127.0.0.1:8080/v1/chat/completions")
        self.assertEqual(captured["headers"]["x-rig-lane"], "background")
        self.assertEqual(captured["headers"]["authorization"], "Bearer tok-123")
        self.assertEqual(captured["body"]["reasoning_effort"], "medium")
        self.assertEqual(captured["body"]["messages"][0]["role"], "system")

    def test_ask_rig_retries_on_empty_length_and_reports_length_truncated(self):
        calls = []

        def fake_opener(req, timeout):
            body = json.loads(req.data.decode("utf-8"))
            calls.append(body["max_tokens"])
            if body["max_tokens"] < 16000:
                return _FakeResponse({
                    "choices": [{
                        "finish_reason": "length",
                        "message": {"content": "", "reasoning_content": "много мыслей"},
                    }],
                })
            return _FakeResponse({
                "choices": [{
                    "finish_reason": "stop",
                    "message": {"content": "Ответ после увеличения лимита"},
                }],
            })

        cfg = RigConfig(max_tokens=4096)
        res = ask_rig("Задача", cfg, retry_on_length_max_tokens=32000, opener=fake_opener)
        self.assertEqual(calls, [4096, 32000])
        self.assertEqual(res.content, "Ответ после увеличения лимита")

        with self.assertRaises(RigError) as ctx:
            ask_rig("Задача", cfg, opener=fake_opener)
        self.assertEqual(ctx.exception.category, "length_truncated")
        self.assertEqual(ctx.exception.finish_reason, "length")

    def test_ask_rig_retries_nonempty_length_when_fail_on_length_enabled(self):
        calls = []

        def fake_opener(req, timeout):
            body = json.loads(req.data.decode("utf-8"))
            calls.append(body["max_tokens"])
            if body["max_tokens"] < 16000:
                return _FakeResponse({
                    "choices": [{
                        "finish_reason": "length",
                        "message": {"content": "Частичный оборванный текст"},
                    }],
                })
            return _FakeResponse({
                "choices": [{
                    "finish_reason": "stop",
                    "message": {"content": "Полный завершённый ответ"},
                }],
            })

        cfg = RigConfig(max_tokens=4096)
        res = ask_rig(
            "Задача",
            cfg,
            retry_on_length_max_tokens=32000,
            fail_on_length=True,
            opener=fake_opener,
        )
        self.assertEqual(calls, [4096, 32000])
        self.assertEqual(res.content, "Полный завершённый ответ")
        self.assertEqual(res.finish_reason, "stop")

    def test_http_error_exposes_safe_status_and_redacts_secret(self):
        def failing_opener(req, timeout):
            raw = json.dumps({"error": {"message": "upstream timeout; Bearer secret-xyz"}}).encode("utf-8")
            raise HTTPError(req.full_url, 502, "Bad Gateway", hdrs=None, fp=io.BytesIO(raw))

        with self.assertRaises(RigError) as ctx:
            ask_rig("Тест", RigConfig(), opener=failing_opener)
        self.assertEqual(ctx.exception.category, "http_error")
        self.assertEqual(ctx.exception.http_status, 502)
        self.assertIn("upstream timeout", ctx.exception.detail)
        self.assertNotIn("secret-xyz", ctx.exception.detail)

    def test_check_health_parses_models(self):
        def fake_opener(req, timeout):
            return _FakeResponse({"data": [{"id": "local"}, {"id": "qwen4-35b"}]})

        res = check_health(RigConfig(), opener=fake_opener)
        self.assertTrue(res["ok"])
        self.assertEqual(res["models"], ["local", "qwen4-35b"])


class RigClientCliTests(unittest.TestCase):
    def test_cli_health_and_ask_against_local_http_server(self):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"data": [{"id": "local-test"}]}).encode("utf-8"))

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                user_text = payload["messages"][-1]["content"]
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                resp = {
                    "model": payload["model"],
                    "choices": [{"finish_reason": "stop", "message": {"content": f"ECHO: {user_text}"}}],
                    "usage": {"prompt_tokens": 5, "completion_tokens": 5, "total_tokens": 10},
                }
                self.wfile.write(json.dumps(resp, ensure_ascii=False).encode("utf-8"))

        server = HTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base_url = f"http://127.0.0.1:{port}/v1"
            health_proc = subprocess.run(
                [sys.executable, str(REPO / "bin/oneam"), "rig", "health", "--base-url", base_url, "--json"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            self.assertEqual(health_proc.returncode, 0, health_proc.stderr)
            health_data = json.loads(health_proc.stdout)
            self.assertEqual(health_data["models"], ["local-test"])

            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                prompt_file = root / "prompt.md"
                input_file = root / "input.txt"
                out_file = root / "out.md"
                prompt_file.write_text("Суммаризируй:", encoding="utf-8")
                input_file.write_text("строка данных", encoding="utf-8")

                ask_proc = subprocess.run(
                    [
                        sys.executable,
                        str(REPO / "bin/oneam"),
                        "rig",
                        "ask",
                        "--base-url",
                        base_url,
                        "--prompt-file",
                        str(prompt_file),
                        "--input-file",
                        str(input_file),
                        "--out-file",
                        str(out_file),
                        "--lane",
                        "background",
                        "--json",
                    ],
                    capture_output=True,
                    text=True,
                encoding="utf-8",
                errors="replace",
                    check=False,
                )
                self.assertEqual(ask_proc.returncode, 0, ask_proc.stderr)
                ask_data = json.loads(ask_proc.stdout)
                self.assertTrue(ask_data["ok"])
                self.assertEqual(ask_data["lane"], "background")
                self.assertEqual(out_file.read_text(encoding="utf-8"), "ECHO: Суммаризируй:\n\nстрока данных")
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
