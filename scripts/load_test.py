"""In-process mock-provider streaming smoke benchmark; not a deployed SLO test."""
import asyncio
import os
import statistics
import tempfile
import time
import sys
from pathlib import Path

os.environ["TOMATO_EVAL_HOOKS"] = "1"
_tmp = tempfile.TemporaryDirectory()
os.environ["TOMATO_DATA"] = str(Path(_tmp.name) / "load.json")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx
from app.main import app


async def main():
    rounds = int(os.getenv("LOAD_ROUNDS", "1"))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        created = await client.post("/api/eval/team", json={"name":"load-test", "rpm":100000})
        key = created.json()["api_key"]
        async def request(i):
            start = time.perf_counter()
            async with client.stream("POST", "/v1/chat/completions", headers={"Authorization":f"Bearer {key}"}, json={
                "model":"auto", "stream":True,
                "messages":[{"role":"user", "content":f"Streaming load prompt {i}"}]
            }) as response:
                body = await response.aread()
                assert response.status_code == 200, (response.status_code, body[:300])
                assert b"data: [DONE]" in body
            return (time.perf_counter()-start)*1000
        samples=[]
        for _ in range(rounds):
            samples.extend(await asyncio.gather(*(request(i) for i in range(50))))
        ordered=sorted(samples)
        p50=statistics.median(ordered)
        p95=ordered[min(len(ordered)-1, int(.95*(len(ordered)-1)))]
        print(f"requests={len(samples)} concurrency=50 provider=mock transport=ASGI-in-process p50_ms={p50:.2f} p95_ms={p95:.2f}")


if __name__ == "__main__":
    asyncio.run(main())
