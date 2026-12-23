"""Smoke checks against a running `docker compose up` deployment."""
import json
import subprocess
import time
from urllib.request import Request, urlopen

BASE = "http://127.0.0.1:8000"

def request(path, body=None, key=None, headers=None, method=None):
    hdr = {"Content-Type": "application/json", **(headers or {})}
    if key: hdr["Authorization"] = f"Bearer {key}"
    raw = json.dumps(body).encode() if body is not None else None
    req = Request(BASE + path, data=raw, headers=hdr, method=method)
    with urlopen(req, timeout=30) as response:
        data = response.read()
        return response.status, data, response.headers

def main():
    _, health_raw, _ = request("/health")
    health = json.loads(health_raw)
    _, ui_raw, _ = request("/")
    ui = ui_raw.decode()
    _, created_raw, _ = request("/api/eval/team", {"name":"compose-smoke","rpm":200,"budget_inr":100,"token_budget":10000})
    key = json.loads(created_raw)["api_key"]
    team_id = json.loads(created_raw)["team_id"]
    _, updated_raw, _ = request(f"/api/teams/{team_id}",{"policy":"fastest","cache_threshold":0.95},method="PATCH")
    updated = json.loads(updated_raw)
    messages = [{"role":"user","content":"hello from compose"}]
    _, normal_raw, _ = request("/v1/chat/completions", {"model":"auto","messages":messages}, key)
    normal = json.loads(normal_raw)
    _, cached_raw, _ = request("/v1/chat/completions", {"model":"auto","messages":messages}, key)
    cached = json.loads(cached_raw)
    _, stream_raw, stream_headers = request("/v1/chat/completions", {"model":"auto","stream":True,"messages":[{"role":"user","content":"stream smoke"}]}, key)
    stream = stream_raw.decode()
    _, chaos_raw, _ = request("/v1/chat/completions", {"model":"auto","messages":messages}, key, {"X-Tomato-Chaos":"fail-provider=mock"})
    chaos = json.loads(chaos_raw)
    tools = [{"type":"function","function":{"name":"lookup_order","description":"lookup","parameters":{"type":"object","properties":{"order_id":{"type":"string"}}}}}]
    _, tool_raw, _ = request("/v1/chat/completions", {"model":"auto","messages":[{"role":"user","content":"Use lookup_order for order T-1001"}],"tools":tools}, key)
    tool = json.loads(tool_raw)
    agent = subprocess.run([
        r"C:\Program Files\Docker\Docker\resources\bin\docker.exe", "compose", "run", "--rm", "-T", "--no-deps",
        "-e", f"TOMATO_API_KEY={key}", "refund-agent"
    ], input="Can I get a refund for order T-1001?\nquit\n", text=True, capture_output=True, timeout=90)
    if agent.returncode: raise RuntimeError(agent.stderr or agent.stdout)
    time.sleep(1)
    _, traces_raw, _ = request("/api/traces?limit=100")
    traces = json.loads(traces_raw)["traces"]
    checks = {
        "health": health["status"] == "ok",
        "admin_ui": "Create a team and API key" in ui and "Save settings" in ui,
        "team_policy_update": updated["policy"] == "fastest" and updated["cache_threshold"] == 0.95,
        "normal_chat": normal["choices"][0]["finish_reason"] == "stop",
        "semantic_cache_hit": cached.get("tomato",{}).get("cache_hit") is True,
        "sse_done": b"data: [DONE]" in stream_raw,
        "sse_content_type": stream_headers.get_content_type() == "text/event-stream",
        "chaos_survives": chaos["choices"][0]["finish_reason"] == "stop",
        "tool_call": tool["choices"][0]["finish_reason"] == "tool_calls",
        "refund_agent": "I can help" in agent.stdout,
        "traces_visible": len(traces) >= 5,
    }
    print(json.dumps({"providers":health["providers"],"checks":checks,"trace_count":len(traces)}, sort_keys=True))
    if not all(checks.values()): raise SystemExit(1)

if __name__ == "__main__": main()
