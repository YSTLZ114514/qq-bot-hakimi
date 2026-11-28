#!/usr/bin/env python3
"""Unit tests for Gemini API client, ACP backend, fallback logic, and consolidate integration."""
from __future__ import annotations

import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import gemini_api_client  # noqa: E402
from memory_engine import consolidate  # noqa: E402


class _MockGeminiHandler(http.server.BaseHTTPRequestHandler):
    fail_primary = False
    requests_seen: list[tuple[str, dict]] = []

    def log_message(self, fmt, *args):
        return

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        self.__class__.requests_seen.append((self.path, body))

        if self.__class__.fail_primary and "gemini-4-hydrogen" in self.path:
            self.send_response(503)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"error":{"message":"overloaded"}}')
            return

        gen_cfg = body.get("generationConfig") or {}
        if gen_cfg.get("responseMimeType") == "application/json":
            reply_text = json.dumps({"ok": True, "items": ["test"]})
        else:
            reply_text = "在的主人~想干什么呢喵"

        resp = {
            "candidates": [
                {
                    "finishReason": "STOP",
                    "content": {
                        "role": "model",
                        "parts": [
                            {"text": "internal thinking...", "thought": True},
                            {"text": reply_text},
                        ],
                    },
                }
            ],
            "usageMetadata": {
                "promptTokenCount": 120,
                "candidatesTokenCount": 18,
                "thoughtsTokenCount": 30,
                "cachedContentTokenCount": 20,
                "totalTokenCount": 168,
            },
        }
        raw = json.dumps(resp).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class TestGeminiApiBackend(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockGeminiHandler)
        cls.port = cls.srv.server_address[1]
        cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.thread.join(timeout=2)

    def setUp(self):
        _MockGeminiHandler.fail_primary = False
        _MockGeminiHandler.requests_seen.clear()
        self._old_env = {
            k: os.environ.get(k)
            for k in (
                "LLM_BACKEND",
                "GEMINI_API_MODE",
                "GEMINI_API_KEY",
                "GEMINI_API_BASE_URL",
                "GEMINI_MODEL",
                "GEMINI_FALLBACK_MODEL",
                "MEMORY_MODEL",
            )
        }
        os.environ["LLM_BACKEND"] = "gemini_api"
        os.environ["GEMINI_API_MODE"] = "aistudio"
        os.environ["GEMINI_API_KEY"] = "AIzaSyTestMockKey123456789"
        os.environ["GEMINI_API_BASE_URL"] = f"http://127.0.0.1:{self.port}"
        os.environ["GEMINI_MODEL"] = "gemini-4-hydrogen"
        os.environ["GEMINI_FALLBACK_MODEL"] = "gemini-3.8-flash"
        os.environ["MEMORY_MODEL"] = "gemini-3.8-flash"

    def tearDown(self):
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_thinking_config_mapping(self):
        self.assertEqual(
            gemini_api_client.build_thinking_config("gemini-4-hydrogen", "xhigh"),
            {"thinkingLevel": "xhigh"},
        )
        self.assertEqual(
            gemini_api_client.build_thinking_config("gemini-3.8-flash", "xhigh"),
            {"thinkingLevel": "high"},
        )
        self.assertEqual(
            gemini_api_client.build_thinking_config("gemini-2.5-flash", "low"),
            {"thinkingBudget": 1024},
        )

    def test_primary_and_fallback_and_thought_filtering(self):
        # 1. Primary succeeds & skips thought part
        res = gemini_api_client.generate_content(
            [{"role": "user", "parts": [{"text": "在吗"}]}],
            system_instruction="你是Dekozako",
            thought_level="medium",
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["model"], "gemini-4-hydrogen")
        self.assertEqual(res["text"], "在的主人~想干什么呢喵")
        self.assertEqual(res["usage"]["outputTokens"], 18)
        self.assertEqual(res["usage"]["thoughtTokens"], 30)

        # 2. Primary returns 503 -> automatic fallback to gemini-3.8-flash
        _MockGeminiHandler.fail_primary = True
        res2 = gemini_api_client.generate_content(
            [{"role": "user", "parts": [{"text": "在吗"}]}],
            thought_level="xhigh",
        )
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["model"], "gemini-3.8-flash")

    def test_consolidate_call_agy_json_uses_gemini_api(self):
        parsed = consolidate.call_agy_json(
            prompt="提取记忆",
            json_schema={"type": "object", "properties": {"ok": {"type": "boolean"}}},
        )
        self.assertIsInstance(parsed, dict)
        self.assertTrue(parsed.get("ok"))

    def test_acp_stdio_protocol_roundtrip(self):
        env = os.environ.copy()
        proc = subprocess.Popen(
            [sys.executable, os.path.join(PROJECT_DIR, "gemini_acp_backend.py")],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=env,
        )
        try:
            def rpc(obj):
                proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
                proc.stdin.flush()

            rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1}})
            r1 = json.loads(proc.stdout.readline())
            self.assertEqual(r1["id"], 1)
            self.assertTrue(r1["result"]["agentCapabilities"]["promptCapabilities"]["image"])

            with tempfile.TemporaryDirectory() as td:
                with open(os.path.join(td, "GEMINI.md"), "w", encoding="utf-8") as fh:
                    fh.write("# Dekozako test")
                rpc({"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": td}})
                r2 = json.loads(proc.stdout.readline())
                sid = r2["result"]["sessionId"]
                self.assertTrue(sid)

                rpc({
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "session/set_config_option",
                    "params": {"sessionId": sid, "configId": "thought_level", "value": "low"},
                })
                # Notification + result
                msgs3 = [json.loads(proc.stdout.readline()), json.loads(proc.stdout.readline())]
                self.assertTrue(any(m.get("id") == 3 and "result" in m for m in msgs3))

                rpc({
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "session/prompt",
                    "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "在吗"}]},
                })
                chunks = []
                final_res = None
                for _ in range(5):
                    m = json.loads(proc.stdout.readline())
                    if m.get("method") == "session/update":
                        upd = m["params"]["update"]
                        if upd.get("sessionUpdate") == "agent_message_chunk":
                            chunks.append(upd["content"]["text"])
                    elif m.get("id") == 4:
                        final_res = m
                        break
                self.assertIsNotNone(final_res)
                self.assertEqual(final_res["result"]["stopReason"], "end_turn")
                self.assertEqual("".join(chunks), "在的主人~想干什么呢喵")
                # Cleanup test session file
                sfile = os.path.join(PROJECT_DIR, "data", "gemini_sessions", f"{sid}.json")
                if os.path.isfile(sfile):
                    os.unlink(sfile)
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass
            proc.terminate()
            proc.wait(timeout=3)


if __name__ == "__main__":
    unittest.main()
