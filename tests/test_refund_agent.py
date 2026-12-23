import os
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path

os.environ["TOMATO_EVAL_HOOKS"] = "1"
os.environ["TOMATO_ADMIN_PASSWORD"] = "test-admin-password"
from app import main
import uvicorn


class RefundAgentEndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        main.DATA = Path(cls.temp.name) / "agent.json"
        main.LOCAL_DB = None
        main.CACHE.clear()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            cls.port = sock.getsockname()[1]
        config = uvicorn.Config(main.app, host="127.0.0.1", port=cls.port, log_level="error")
        cls.server = uvicorn.Server(config)
        cls.thread = threading.Thread(target=cls.server.run, daemon=True)
        cls.thread.start()
        for _ in range(100):
            if cls.server.started: break
            time.sleep(.05)
        if not cls.server.started:
            raise RuntimeError("Gateway did not start")
        os.environ["TOMATO_GATEWAY"] = f"http://127.0.0.1:{cls.port}/v1/chat/completions"
        import app.refund_agent as agent
        cls.agent = agent
        from urllib.request import Request, urlopen
        req = Request(f"http://127.0.0.1:{cls.port}/api/eval/team", data=b'{"name":"agent-test"}', headers={"content-type":"application/json"})
        import json
        with urlopen(req) as response: cls.api_key = json.loads(response.read())["api_key"]
        os.environ["TOMATO_API_KEY"] = cls.api_key
        cls.agent.API_KEY = cls.api_key
        cls.agent.GATEWAY = os.environ["TOMATO_GATEWAY"]

    @classmethod
    def tearDownClass(cls):
        cls.server.should_exit = True
        cls.thread.join(timeout=3)
        cls.temp.cleanup()

    def test_agent_completes_refund_tool_loop_via_gateway(self):
        result = self.agent.resolve("Can I get a refund for order T-1001?")
        message = result["choices"][0]["message"]
        self.assertIn("I can help", message["content"])
        from urllib.request import Request, urlopen
        import json
        traces=[]
        for _ in range(40):
            import base64
            token=base64.b64encode(f"admin:{os.environ['TOMATO_ADMIN_PASSWORD']}".encode()).decode()
            req=Request(f"http://127.0.0.1:{self.port}/api/traces",headers={"Authorization":f"Basic {token}"})
            with urlopen(req) as response:
                traces=json.loads(response.read())["traces"]
            if len(traces)>=2: break
            time.sleep(.025)
        self.assertGreaterEqual(len(traces), 1)


if __name__ == "__main__":
    unittest.main()
