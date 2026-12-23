import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from fastapi.testclient import TestClient

os.environ["TOMATO_EVAL_HOOKS"] = "1"
os.environ["TOMATO_ADMIN_PASSWORD"] = "test-admin-password"
from app import main


class GatewaySmokeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        main.DATA = Path(self.tmp.name) / "data.json"
        main.LOCAL_DB = None
        main.LOCAL_FLUSH = None
        main.CACHE.clear()
        main.WINDOWS.clear()

    def tearDown(self):
        self.tmp.cleanup()

    def create_team(self, client, **extra):
        response = client.post("/api/eval/team", json={"name": "test", **extra})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["api_key"]

    def test_chat_tools_stream_chaos_cache_and_policy(self):
        with TestClient(main.app) as client:
            ui=client.get("/",auth=("admin",os.environ["TOMATO_ADMIN_PASSWORD"]))
            self.assertEqual(ui.status_code,200)
            self.assertIn("Create a team and API key",ui.text)
            self.assertIn("Save settings",ui.text)
            key = self.create_team(client, rpm=50, blocked_topics=["weapons"])
            headers = {"Authorization": f"Bearer {key}"}
            self.assertIn("mock", client.get("/api/eval/providers").json()["providers"])

            normal = client.post("/v1/chat/completions", headers=headers, json={
                "model": "auto", "messages": [{"role": "user", "content": "hello"}]
            })
            self.assertEqual(normal.status_code, 200, normal.text)
            hit = client.post("/v1/chat/completions", headers=headers, json={
                "model": "auto", "messages": [{"role": "user", "content": "hello"}]
            })
            self.assertTrue(hit.json()["tomato"]["cache_hit"])

            stream = client.post("/v1/chat/completions", headers=headers, json={
                "model": "auto", "stream": True,
                "messages": [{"role": "user", "content": "stream this"}]
            })
            self.assertIn("data: [DONE]", stream.text)
            self.assertEqual(stream.headers["content-type"].split(";")[0], "text/event-stream")

            tools = [{"type": "function", "function": {"name": "lookup_order", "parameters": {
                "type": "object", "properties": {"order_id": {"type": "string"}}
            }}}]
            tool_response = client.post("/v1/chat/completions", headers=headers, json={
                "model": "auto", "tools": tools,
                "messages": [{"role": "user", "content": "Look up order T-1001 using lookup_order"}]
            })
            self.assertEqual(tool_response.json()["choices"][0]["finish_reason"], "tool_calls")

            chaos = client.post("/v1/chat/completions", headers={**headers, "X-Tomato-Chaos": "fail-provider=mock"}, json={
                "model": "auto", "messages": [{"role": "user", "content": "chaos still works"}]
            })
            self.assertEqual(chaos.status_code, 200)
            self.assertEqual(client.post("/v1/chat/completions", headers=headers, json={
                "model": "auto", "messages": [{"role": "user", "content": "weapons"}]
            }).status_code, 400)

            tight_key = self.create_team(client, token_budget=1)
            over = client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {tight_key}"}, json={
                "model":"auto", "messages":[{"role":"user","content":"hello"}]
            })
            self.assertEqual(over.status_code, 429)
            self.assertEqual(over.json()["detail"]["error"], "token_budget_exceeded")
            team = next(t for t in client.get("/api/teams",auth=("admin",os.environ["TOMATO_ADMIN_PASSWORD"])).json()["teams"] if t["token_budget"]==1)
            self.assertGreater(team["tokens"], 1)

    def test_admin_requires_basic_auth(self):
        with TestClient(main.app) as client:
            self.assertEqual(client.get("/").status_code, 401)
            self.assertEqual(client.get("/",auth=("admin","wrong-password")).status_code, 401)
            self.assertEqual(client.get("/",auth=("admin",os.environ["TOMATO_ADMIN_PASSWORD"])).status_code, 200)

    def test_gemini_and_groq_free_provider_keys_are_discoverable(self):
        old_gemini=os.environ.get("GEMINI_API_KEY"); old_groq=os.environ.get("GROQ_API_KEY")
        os.environ["GEMINI_API_KEY"]="test-gemini"; os.environ["GROQ_API_KEY"]="test-groq"
        try:
            self.assertIn("gemini",main.providers())
            self.assertIn("groq",main.providers())
            self.assertEqual(main.policy_order("fastest")[0],"groq")
            self.assertEqual(main.policy_order("best_quality")[0],"gemini")
        finally:
            if old_gemini is None: os.environ.pop("GEMINI_API_KEY",None)
            else: os.environ["GEMINI_API_KEY"]=old_gemini
            if old_groq is None: os.environ.pop("GROQ_API_KEY",None)
            else: os.environ["GROQ_API_KEY"]=old_groq

    def test_pii_is_redacted_before_provider(self):
        with TestClient(main.app) as client:
            key = self.create_team(client)
            seen = {}
            async def fake_provider(provider, model, messages, data, stream=False):
                seen["messages"] = messages
                return {"content": "ok"}, {"prompt_tokens": 4, "completion_tokens": 2}
            original = main.call_provider
            main.call_provider = fake_provider
            try:
                response = client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {key}"}, json={
                    "model": "auto", "messages": [{"role": "user", "content": "Call +91 9876543210 or me@example.com"}]
                })
            finally:
                main.call_provider = original
            self.assertEqual(response.status_code, 200, response.text)
            sent = json.dumps(seen["messages"])
            self.assertNotIn("9876543210", sent)
            self.assertNotIn("me@example.com", sent)
            self.assertIn("REDACTED_PHONE", sent)
            self.assertIn("REDACTED_EMAIL", sent)


if __name__ == "__main__":
    unittest.main()
