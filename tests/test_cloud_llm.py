import asyncio
import json
import unittest
from unittest import mock

import httpx
from fastapi.testclient import TestClient

from app.core.dependencies import db_manager
from app.core.security import create_access_token
from app.main import app
from app.services import cloud_llm, llm

ADMIN = {"Authorization": f"Bearer {create_access_token(subject='admin', role='admin')}"}
USER = {"Authorization": f"Bearer {create_access_token(subject='user', role='user')}"}


def _reset(conn):
    conn.execute("DELETE FROM cloud_providers")
    conn.execute("DELETE FROM system_settings WHERE setting_key IN ('cloud_enabled', 'cloud_provider', 'cloud_consent_at')")
    cloud_llm._clients.clear()


class CloudRoutesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        db_manager.init_db()
        cls.client = TestClient(app)

    def setUp(self):
        self.conn = db_manager.get_connection()
        _reset(self.conn)

    def tearDown(self):
        _reset(self.conn)

    def _provider(self, data, pid):
        return next(p for p in data["providers"] if p["id"] == pid)

    def test_key_is_never_returned(self):
        r = self.client.put("/api/v1/ai/cloud/providers/openai",
                            json={"api_key": "sk-secret-1234567890", "model": "m1"}, headers=ADMIN)
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("sk-secret", r.text)
        p = self._provider(r.json(), "openai")
        self.assertTrue(p["has_key"])
        self.assertEqual(p["key_hint"], "…7890")
        # Ни через раздел облака, ни через общий config ключ не виден обычному пользователю
        self.assertNotIn("sk-secret", self.client.get("/api/v1/ai/cloud", headers=USER).text)
        self.assertNotIn("sk-secret", self.client.get("/api/v1/settings/config", headers=USER).text)

    def test_overview_lists_models_to_choose_from(self):
        data = self.client.get("/api/v1/ai/cloud", headers=USER).json()
        self.assertEqual(self._provider(data, "claude_code")["models"], ["sonnet", "opus", "haiku"])
        self.assertEqual(self._provider(data, "openai")["models"], [])

    def test_enable_requires_admin_consent_and_config(self):
        self.client.put("/api/v1/ai/cloud/providers/openai", json={"api_key": "sk-secret-1234567890", "model": "m1"}, headers=ADMIN)
        self.assertEqual(self.client.post("/api/v1/ai/cloud/enable", json={"provider": "openai", "consent": True},
                                          headers=USER).status_code, 403)
        self.assertEqual(self.client.post("/api/v1/ai/cloud/enable", json={"provider": "openai"},
                                          headers=ADMIN).status_code, 400)
        r = self.client.post("/api/v1/ai/cloud/enable", json={"provider": "deepseek", "consent": True}, headers=ADMIN)
        self.assertEqual(r.status_code, 400)
        self.assertIn("ключ", r.json()["detail"])
        r = self.client.post("/api/v1/ai/cloud/enable", json={"provider": "openai", "consent": True}, headers=ADMIN)
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["enabled"])
        self.assertEqual(r.json()["active_provider"], "openai")

    def test_generic_config_cannot_enable_cloud(self):
        r = self.client.post("/api/v1/settings/config", json={"key": "cloud_enabled", "value": "1"}, headers=ADMIN)
        self.assertEqual(r.status_code, 403)
        self.assertFalse(cloud_llm.is_enabled(self.conn))

    def test_removing_active_key_turns_cloud_off(self):
        self.client.put("/api/v1/ai/cloud/providers/openai", json={"api_key": "sk-secret-1234567890", "model": "m1"}, headers=ADMIN)
        self.client.post("/api/v1/ai/cloud/enable", json={"provider": "openai", "consent": True}, headers=ADMIN)
        r = self.client.put("/api/v1/ai/cloud/providers/openai", json={"api_key": ""}, headers=ADMIN)
        self.assertFalse(r.json()["enabled"])

    def test_status_reports_cloud_mode(self):
        self.client.put("/api/v1/ai/cloud/providers/openai", json={"api_key": "sk-secret-1234567890", "model": "gpt-x"}, headers=ADMIN)
        self.client.post("/api/v1/ai/cloud/enable", json={"provider": "openai", "consent": True}, headers=ADMIN)
        data = self.client.get("/api/v1/ai/ollama-status", headers=USER).json()
        self.assertEqual(data["mode"], "cloud")
        self.assertEqual(data["model"], "gpt-x")
        self.assertEqual(data["provider"], "OpenAI")


class GetLlmTest(unittest.TestCase):
    def setUp(self):
        db_manager.init_db()
        self.conn = db_manager.get_connection()
        _reset(self.conn)

    def tearDown(self):
        _reset(self.conn)

    def test_local_model_by_default(self):
        self.assertIs(llm.get_llm(self.conn), llm.ollama_client)

    def test_configured_but_disabled_stays_local(self):
        cloud_llm.save_config(self.conn, "openai", api_key="sk-secret-1234567890", model="m1")
        self.assertIs(llm.get_llm(self.conn), llm.ollama_client)

    def test_enabled_provider_is_used_and_changes_cache_signature(self):
        local_sig = llm.cache_signature(self.conn, False)
        cloud_llm.save_config(self.conn, "openai", api_key="sk-secret-1234567890", model="m1")
        cloud_llm.set_enabled(self.conn, True, "openai")
        backend = llm.get_llm(self.conn)
        self.assertTrue(backend.is_cloud)
        self.assertEqual(backend.identity, "openai:m1")
        self.assertNotEqual(llm.cache_signature(self.conn, False), local_sig)

    def test_cloud_error_text_is_shown_to_user(self):
        answer = llm.error_answer(cloud_llm.CloudError("OpenAI: ключ не принят"))
        self.assertIn("ключ не принят", answer)
        self.assertNotIn("Ollama", answer)


def _openai_client(handler) -> cloud_llm.OpenAICompatClient:
    cfg = cloud_llm.ProviderConfig("openai", api_key="sk-test", base_url="https://api.example/v1", model="m1")
    client = cloud_llm.OpenAICompatClient(cloud_llm.get_provider("openai"), cfg)
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return client


class OpenAICompatClientTest(unittest.TestCase):
    def test_generate_sends_system_and_reads_answer(self):
        seen = {}

        def handler(req):
            seen["auth"] = req.headers["authorization"]
            seen["body"] = json.loads(req.content)
            return httpx.Response(200, json={"choices": [{"message": {"content": " SELECT 1 "}}]})

        out = asyncio.run(_openai_client(handler).generate("вопрос", system="схема", num_predict=200))
        self.assertEqual(out, "SELECT 1")
        self.assertEqual(seen["auth"], "Bearer sk-test")
        self.assertEqual(seen["body"]["messages"][0], {"role": "system", "content": "схема"})
        self.assertGreaterEqual(seen["body"]["max_tokens"], cloud_llm.CLOUD_MIN_TOKENS)

    def test_reasoning_models_retry_with_max_completion_tokens(self):
        bodies = []

        def handler(req):
            body = json.loads(req.content)
            bodies.append(body)
            if "max_tokens" in body:
                return httpx.Response(400, json={"error": {"message": "Use 'max_completion_tokens' instead"}})
            return httpx.Response(200, json={"choices": [{"message": {"content": "ок"}}]})

        self.assertEqual(asyncio.run(_openai_client(handler).generate("q")), "ок")
        self.assertNotIn("temperature", bodies[-1])
        self.assertIn("max_completion_tokens", bodies[-1])

    def test_bad_key_becomes_readable_cloud_error(self):
        client = _openai_client(lambda req: httpx.Response(401, json={"error": "nope"}))
        with self.assertRaises(cloud_llm.CloudError) as ctx:
            asyncio.run(client.generate("q"))
        self.assertIn("ключ не принят", str(ctx.exception))

    def test_stream_reads_sse_deltas(self):
        chunks = [{"choices": [{"delta": {"content": w}}]} for w in ["Выручка ", "выросла"]]
        sse = "".join(f"data: {json.dumps(c, ensure_ascii=False)}\n\n" for c in chunks) + "data: [DONE]\n\n"
        client = _openai_client(lambda req: httpx.Response(200, content=sse.encode()))

        async def go():
            return [t async for t in client.generate_stream("q")]
        self.assertEqual("".join(asyncio.run(go())), "Выручка выросла")

    def test_models_list(self):
        client = _openai_client(lambda req: httpx.Response(200, json={"data": [{"id": "b"}, {"id": "a"}]}))
        self.assertEqual(asyncio.run(client.list_models()), ["a", "b"])


def _anthropic_client(handler, model="claude-opus-5-5") -> cloud_llm.AnthropicClient:
    import anthropic
    import httpx2

    cfg = cloud_llm.ProviderConfig("anthropic", api_key="sk-ant-test", base_url="https://api.anthropic.com", model=model)
    client = cloud_llm.AnthropicClient(cloud_llm.get_provider("anthropic"), cfg)
    client._client = anthropic.AsyncAnthropic(
        api_key="sk-ant-test", max_retries=0,
        http_client=anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler)),
    )
    return client


def _message(text, stop_reason="end_turn"):
    return {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
            "content": [{"type": "text", "text": text}], "stop_reason": stop_reason, "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1}}


class AnthropicClientTest(unittest.TestCase):
    def test_generate_sends_system_and_refusal_fallback(self):
        import httpx2
        seen = {}

        def handler(req):
            seen["body"] = json.loads(req.content)
            seen["beta"] = req.headers.get("anthropic-beta", "")
            return httpx2.Response(200, json=_message(" SELECT 1 "))

        self.assertEqual(asyncio.run(_anthropic_client(handler).generate("вопрос", system="схема")), "SELECT 1")
        self.assertEqual(seen["body"]["system"], "схема")
        self.assertEqual(seen["body"]["fallbacks"], "default")
        self.assertIn("server-side-fallback", seen["beta"])
        self.assertNotIn("temperature", seen["body"])

    def test_older_models_go_without_fallbacks(self):
        import httpx2
        seen = {}

        def handler(req):
            seen["body"] = json.loads(req.content)
            return httpx2.Response(200, json=_message("ок"))

        asyncio.run(_anthropic_client(handler, model="claude-haiku-5-5").generate("q"))
        self.assertNotIn("fallbacks", seen["body"])

    def test_refusal_and_bad_key_become_cloud_errors(self):
        import httpx2

        refused = _anthropic_client(lambda req: httpx2.Response(200, json=_message("", stop_reason="refusal")))
        with self.assertRaises(cloud_llm.CloudError):
            asyncio.run(refused.generate("q"))
        bad_key = _anthropic_client(lambda req: httpx2.Response(
            401, json={"type": "error", "error": {"type": "authentication_error", "message": "invalid x-api-key"}}))
        with self.assertRaises(cloud_llm.CloudError) as ctx:
            asyncio.run(bad_key.generate("q"))
        self.assertIn("ключ не принят", str(ctx.exception))

    def test_stream_yields_text(self):
        import httpx2

        events = [
            ("message_start", {"type": "message_start", "message": {**_message(""), "content": [], "stop_reason": None}}),
            ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
            ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Выручка "}}),
            ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "выросла"}}),
            ("content_block_stop", {"type": "content_block_stop", "index": 0}),
            ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 2}}),
            ("message_stop", {"type": "message_stop"}),
        ]
        sse = "".join(f"event: {e}\ndata: {json.dumps(d, ensure_ascii=False)}\n\n" for e, d in events)
        client = _anthropic_client(lambda req: httpx2.Response(200, content=sse.encode(), headers={"content-type": "text/event-stream"}))

        async def go():
            return [t async for t in client.generate_stream("q")]
        self.assertEqual("".join(asyncio.run(go())), "Выручка выросла")


class CliClientTest(unittest.TestCase):
    def _client(self, pid="claude_code", model="sonnet"):
        cfg = cloud_llm.ProviderConfig(pid, model=model)
        return cloud_llm.CliClient(cloud_llm.get_provider(pid), cfg)

    def test_claude_code_runs_without_tools_mcp_or_settings(self):
        args, stdin = self._client()._command("/bin/claude", "схема", "вопрос", "/tmp/x")
        self.assertEqual(stdin, "вопрос")
        self.assertEqual(args[args.index("--tools") + 1], "")
        self.assertEqual(args[args.index("--setting-sources") + 1], "")
        self.assertIn("--strict-mcp-config", args)
        self.assertIn("--no-session-persistence", args)
        self.assertEqual(args[args.index("--system-prompt") + 1], "схема")

    def test_claude_code_offers_model_aliases(self):
        self.assertEqual(asyncio.run(self._client().list_models()), ["sonnet", "opus", "haiku"])
        self.assertEqual(asyncio.run(self._client("codex", "").list_models()), [])

    def test_cursor_never_forces_file_edits(self):
        args, _ = self._client("cursor", "")._command("/bin/agent", "s", "q", "/tmp/x")
        self.assertNotIn("--force", args)
        self.assertNotIn("-f", args)

    def test_codex_is_read_only(self):
        args, stdin = self._client("codex", "")._command("/bin/codex", "s", "q", "/tmp/x")
        self.assertEqual(args[args.index("--sandbox") + 1], "read-only")
        self.assertIn("q", stdin)

    def test_claude_code_json_result_and_error(self):
        client = self._client()
        self.assertEqual(client._parse(0, json.dumps({"subtype": "success", "result": " SELECT 1 "}), ""), "SELECT 1")
        with self.assertRaises(cloud_llm.CloudError):
            client._parse(1, json.dumps({"subtype": "success", "is_error": True, "result": "Not logged in"}), "")

    def test_unrelated_agent_binary_is_not_cursor(self):
        cursor = cloud_llm.get_provider("cursor")
        with mock.patch.object(cloud_llm.shutil, "which", side_effect=lambda n: "/usr/local/bin/agent" if n == "agent" else None), \
             mock.patch.object(cloud_llm.os.path, "realpath", return_value="/opt/other-tool/bin/agent"):
            self.assertIsNone(cloud_llm.find_binary(cursor))
        with mock.patch.object(cloud_llm.shutil, "which", side_effect=lambda n: "/Users/u/.local/bin/agent" if n == "agent" else None), \
             mock.patch.object(cloud_llm.os.path, "realpath", return_value="/Users/u/.local/share/cursor-agent/versions/1/cursor-agent"):
            self.assertEqual(cloud_llm.find_binary(cursor), "/Users/u/.local/bin/agent")

    def test_anthropic_without_sdk_cannot_be_enabled(self):
        cfg = cloud_llm.ProviderConfig("anthropic", api_key="sk-ant-test-1234", base_url="https://api.anthropic.com", model="claude-opus-5-5")
        with mock.patch.object(cloud_llm, "_anthropic_installed", return_value=False):
            self.assertIn("anthropic", cloud_llm.config_problem(cfg))

    def test_missing_program_is_reported(self):
        with mock.patch.object(cloud_llm, "find_binary", return_value=None):
            cfg = cloud_llm.ProviderConfig("cursor")
            self.assertIn("не установлена", cloud_llm.config_problem(cfg))


if __name__ == "__main__":
    unittest.main()
