"""Tomato AI platform: small, self-contained reference implementation."""
from __future__ import annotations
import asyncio, base64, binascii, hmac, json, os, re, secrets, time, uuid, math
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
import httpx
import psycopg
from psycopg.types.json import Jsonb
import redis
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, StreamingResponse

DATA = Path(os.getenv("TOMATO_DATA", "data.json")); LOCK = asyncio.Lock(); TRACE_Q: asyncio.Queue = asyncio.Queue()
PG_URL=os.getenv("DATABASE_URL"); REDIS_URL=os.getenv("REDIS_URL"); RDB=redis.Redis.from_url(REDIS_URL,decode_responses=True) if REDIS_URL else None
LOCAL_DB=None; LOCAL_FLUSH=None; LOCAL_REV=0
TELEMETRY = defaultdict(lambda: {"hits":0,"misses":0}); WINDOWS=defaultdict(deque); BREAKERS={}; CACHE={}
# INR per million tokens. Gemini/Groq defaults remain zero; configurable rates
# can be used for internal estimates or demos (these are not provider invoices).
PRICES={"openai":{"in":12.45,"out":49.80},"anthropic":{"in":66.40,"out":332.00},"groq":{"in":float(os.getenv("GROQ_INPUT_RATE_INR_PER_MILLION", "0")),"out":float(os.getenv("GROQ_OUTPUT_RATE_INR_PER_MILLION", "0"))}}
PRICES["gemini"]={"in":float(os.getenv("GEMINI_INPUT_RATE_INR_PER_MILLION", "0")),"out":float(os.getenv("GEMINI_OUTPUT_RATE_INR_PER_MILLION", "0"))}
PHONE=re.compile(r"(?<!\d)(?:\+?91[\s-]?)?[6-9]\d{9}(?!\d)"); EMAIL=re.compile(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}"); AADHAAR=re.compile(r"(?<!\d)\d{4}[ -]?\d{4}[ -]?\d{4}(?!\d)"); PAN=re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b",re.I)

def scrub(s):
    s=PHONE.sub("[REDACTED_PHONE]",s); s=EMAIL.sub("[REDACTED_EMAIL]",s); s=AADHAAR.sub("[REDACTED_AADHAAR]",s); return PAN.sub("[REDACTED_PAN]",s)
def read():
    global LOCAL_DB
    if PG_URL:
        with psycopg.connect(PG_URL) as conn:
            row=conn.execute("SELECT payload FROM tomato_control WHERE id=1").fetchone()
            if row: return row[0]
            default={"teams":{},"keys":{},"prompts":{"refund_agent":[{"version":1,"template":"You are Tomato's concise refund resolution agent. Use lookup_order for order questions. Never promise a refund until order eligibility is known.","variables":[]}]},"active_prompts":{"refund_agent":1},"traces":[],"evals":[],"orders":{"T-1001":{"customer":"Asha Rao","amount_inr":1299,"status":"delivered","refund_eligible":True},"T-1002":{"customer":"Ravi Shah","amount_inr":499,"status":"processing","refund_eligible":False}}}
            conn.execute("INSERT INTO tomato_control(id,payload) VALUES(1,%s)",(Jsonb(default),)); return default
    if LOCAL_DB is not None: return LOCAL_DB
    try: LOCAL_DB=json.loads(DATA.read_text(encoding="utf-8"))
    except Exception: LOCAL_DB={"teams":{},"keys":{},"prompts":{"refund_agent":[{"version":1,"template":"You are Tomato's concise refund resolution agent. Use lookup_order for order questions. Never promise a refund until order eligibility is known.","variables":[]}]},"active_prompts":{"refund_agent":1},"traces":[],"evals":[],"orders":{}}
    return LOCAL_DB
async def write(db):
    global LOCAL_DB, LOCAL_FLUSH, LOCAL_REV
    async with LOCK:
        if PG_URL:
            with psycopg.connect(PG_URL) as conn: conn.execute("INSERT INTO tomato_control(id,payload) VALUES(1,%s) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload",(Jsonb(db),))
        else:
            LOCAL_DB=db
            LOCAL_REV+=1
            if LOCAL_FLUSH is None or LOCAL_FLUSH.done(): LOCAL_FLUSH=asyncio.create_task(flush_local())
async def flush_local():
    # Coalesce rapid local writes so request handling doesn't block on repeated disk snapshots.
    await asyncio.sleep(.05)
    while True:
        revision=LOCAL_REV; snapshot=json.dumps(LOCAL_DB,ensure_ascii=False)
        await asyncio.to_thread(DATA.write_text,snapshot,encoding="utf-8")
        if revision==LOCAL_REV: break
def providers():
    out=[]
    if os.getenv("OPENAI_API_KEY"): out.append("openai")
    if os.getenv("ANTHROPIC_API_KEY"): out.append("anthropic")
    if os.getenv("GROQ_API_KEY"): out.append("groq")
    if os.getenv("GEMINI_API_KEY"): out.append("gemini")
    # Mock provider is useful for local walkthroughs and guarantees deterministic demos.
    out.append("mock"); return out
def policy_order(policy):
    names=providers(); real=[p for p in names if p!="mock"]
    if policy=="cheapest": real.sort(key=lambda p:PRICES.get(p,{}).get("in",99))
    elif policy=="fastest": real.sort(key=lambda p:{"groq":0,"openai":1,"anthropic":2}.get(p,3))
    else: real.sort(key=lambda p:{"gemini":0,"anthropic":1,"openai":2,"groq":3}.get(p,4))
    return real or ["mock"]
def embed(s):
    # Local deterministic feature embedding (word and character n-grams), no text leaves the process.
    vec=[0.0]*256; words=re.findall(r"[a-z0-9]+",s.lower())
    for w in words:
        for feat in [w]+[w[i:i+3] for i in range(max(0,len(w)-2))]:
            import hashlib
            h=int.from_bytes(hashlib.sha256(feat.encode()).digest()[:4],"little")%256; vec[h]+=1
    n=math.sqrt(sum(x*x for x in vec)) or 1; return [x/n for x in vec]
def similarity(a,b): return sum(x*y for x,y in zip(a,b))
def prompt_text(messages): return "\n".join(str(m.get("content","")) for m in messages if isinstance(m,dict))
async def persist_trace(trace):
    if PG_URL:
        with psycopg.connect(PG_URL) as conn: conn.execute("INSERT INTO traces(trace_id,team_id,provider,route,prompt_tokens,completion_tokens,cost_inr,latency_ms,cache_hit,fallback,error,created_at,payload) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,to_timestamp(%s),%s) ON CONFLICT(trace_id) DO NOTHING",(trace["id"],trace["team_id"],trace["provider"],trace["route"],trace["prompt_tokens"],trace["completion_tokens"],trace["cost_inr"],trace["latency_ms"],trace["cache_hit"],trace["fallback"],trace["error"],trace["created_at"],Jsonb(trace)))
    db=read()
    if not any(item.get("id")==trace.get("id") for item in db["traces"]): db["traces"].append(trace)
    db["traces"]=db["traces"][-5000:]; await write(db)
async def enqueue_trace(trace):
    if RDB: await asyncio.to_thread(RDB.xadd,"tomato:traces",{"payload":json.dumps(trace)},maxlen=100000,approximate=True)
    else: TRACE_Q.put_nowait(trace)
async def trace_worker():
    if not RDB:
        while True:
            item=await TRACE_Q.get()
            try: await persist_trace(item)
            except Exception as exc: print(f"trace persistence failed: {type(exc).__name__}")
            finally: TRACE_Q.task_done()
        return
    stream="tomato:traces"; group="trace-workers"; consumer=f"trace-worker-{os.getenv('HOSTNAME','local')}-{os.getpid()}"
    try: await asyncio.to_thread(RDB.xgroup_create,stream,group,id="0",mkstream=True)
    except redis.exceptions.ResponseError as exc:
        if "BUSYGROUP" not in str(exc): raise
    async def consume(messages):
        for msgid,fields in messages:
            try:
                await persist_trace(json.loads(fields["payload"]))
                await asyncio.to_thread(RDB.xack,stream,group,msgid)
            except Exception as exc:
                # Leave failures pending; XAUTOCLAIM retries them after a worker restart.
                print(f"trace persistence failed: {type(exc).__name__}")
    while True:
        try:
            claimed=await asyncio.to_thread(RDB.xautoclaim,stream,group,consumer,1000,"0-0",count=100)
            await consume(claimed[1])
            rows=await asyncio.to_thread(RDB.xreadgroup,group,consumer,{stream:">"},count=100)
            for _name,items in rows: await consume(items)
            if not claimed[1] and not rows: await asyncio.sleep(.5)
        except asyncio.CancelledError: raise
        except Exception as exc:
            print(f"trace queue read failed: {type(exc).__name__}")
            await asyncio.sleep(1)
@asynccontextmanager
async def lifespan(app):
    global TRACE_Q
    if PG_URL:
        with psycopg.connect(PG_URL) as conn:
            conn.execute("CREATE EXTENSION IF NOT EXISTS vector"); conn.execute("CREATE TABLE IF NOT EXISTS tomato_control(id integer PRIMARY KEY,payload jsonb NOT NULL)"); conn.execute("CREATE TABLE IF NOT EXISTS traces(trace_id text PRIMARY KEY,team_id text,provider text,route text,prompt_tokens int,completion_tokens int,cost_inr double precision,latency_ms double precision,cache_hit bool,fallback bool,error bool,created_at timestamptz,payload jsonb)"); conn.execute("CREATE TABLE IF NOT EXISTS semantic_cache(team_id text,model text,embedding vector(256),answer jsonb,provider text,expires timestamptz)"); conn.execute("CREATE INDEX IF NOT EXISTS semantic_cache_embedding_idx ON semantic_cache USING hnsw(embedding vector_cosine_ops)")
    if not RDB: TRACE_Q=asyncio.Queue()
    task=asyncio.create_task(trace_worker()) if os.getenv("TOMATO_TRACE_WORKER","1")=="1" else None
    yield
    if task:
        task.cancel()
        try: await task
        except asyncio.CancelledError: pass
app=FastAPI(title="Tomato AI Platform",version="1.0",lifespan=lifespan)

@app.middleware("http")
async def protect_admin(request:Request,call_next):
    if request.url.path=="/" or request.url.path.startswith("/api/"):
        if os.getenv("TOMATO_EVAL_HOOKS")=="1" and request.url.path in {"/api/eval/team","/api/eval/providers"}:
            return await call_next(request)
        expected=os.getenv("TOMATO_ADMIN_PASSWORD","")
        if not expected:
            from fastapi.responses import JSONResponse
            return JSONResponse({"detail":"Admin password is not configured"},status_code=503)
        auth=request.headers.get("authorization","")
        valid=False
        if auth.startswith("Basic "):
            try:
                raw=base64.b64decode(auth[6:],validate=True).decode("utf-8")
                username,password=raw.split(":",1)
                expected_user=os.getenv("TOMATO_ADMIN_USERNAME","admin")
                valid=hmac.compare_digest(username,expected_user) and hmac.compare_digest(password,expected)
            except (ValueError,UnicodeDecodeError,binascii.Error): pass
        if not valid:
            from fastapi.responses import Response
            return Response("Admin authentication required",status_code=401,headers={"WWW-Authenticate":'Basic realm="Tomato Admin", charset="UTF-8"'})
    return await call_next(request)

def team_for(auth):
    if not auth or not auth.startswith("Bearer "): raise HTTPException(401,"Missing bearer API key")
    db=read(); info=db["keys"].get(auth[7:]);
    if not info: raise HTTPException(401,"Invalid API key")
    return db,info,db["teams"][info["team_id"]]
def messages_for(data):
    msgs=data.get("messages") or []
    if not isinstance(msgs,list): raise HTTPException(400,"messages must be an array")
    for m in msgs:
        if isinstance(m,dict) and isinstance(m.get("content"),str): m["content"]=scrub(m["content"])
    return msgs
def apply_registered_prompt(data,messages):
    name=data.get("prompt_name")
    if not name: return messages
    db=read(); versions=db.get("prompts",{}).get(name,[]); active=db.get("active_prompts",{}).get(name,len(versions))
    if not versions or active<1 or active>len(versions): raise HTTPException(404,"Active prompt not found")
    values=data.get("prompt_variables",{}); template=versions[active-1]["template"]
    try: rendered=template.format(**values)
    except KeyError as e: raise HTTPException(400,{"error":"missing_prompt_variable","variable":str(e)})
    return [{"role":"system","content":rendered}]+messages
def mock_reply(messages, tools):
    text=prompt_text(messages)
    # Reference agent gets a predictable tool-call signal from its system instructions.
    if tools and "lookup_order" in text.lower() and not any(m.get("role")=="tool" for m in messages if isinstance(m,dict)):
        match=re.search(r"T-\d+",text)
        if match: return {"tool_calls":[{"id":"call_"+uuid.uuid4().hex[:8],"type":"function","function":{"name":"lookup_order","arguments":json.dumps({"order_id":match.group(0)})}}]}
    return {"content":"I can help with that. I checked the available information and will explain the next step clearly."}
async def call_provider(provider,model,messages,data,stream=False):
    if provider=="mock":
        result=mock_reply(messages,data.get("tools")); usage={"prompt_tokens":max(1,len(prompt_text(messages).split())),"completion_tokens":20}
        return result,usage
    if provider in ("openai","groq","gemini"):
        key=os.getenv(provider.upper()+"_API_KEY")
        defaults={"openai":"https://api.openai.com/v1","groq":"https://api.groq.com/openai/v1","gemini":"https://generativelanguage.googleapis.com/v1beta/openai"}
        default_models={"openai":"gpt-4o-mini","groq":"openai/gpt-oss-20b","gemini":"gemini-3.5-flash-lite"}
        base=os.getenv(provider.upper()+"_BASE_URL",defaults[provider])
        payload={k:v for k,v in data.items() if k in {"messages","temperature","top_p","max_tokens","tools","tool_choice","response_format"}}; payload.update(model=model if model!="auto" else os.getenv(provider.upper()+"_MODEL","gpt-4o-mini"),stream=False)
        if model=="auto": payload["model"]=os.getenv(provider.upper()+"_MODEL",default_models[provider])
        async with httpx.AsyncClient(timeout=httpx.Timeout(25)) as client:
            r=await client.post(base.rstrip("/")+"/chat/completions",json=payload,headers={"Authorization":"Bearer "+key}); r.raise_for_status(); obj=r.json(); c=obj["choices"][0]["message"]
            return {"content":c.get("content"),"tool_calls":c.get("tool_calls")},obj.get("usage",{})
    key=os.getenv("ANTHROPIC_API_KEY"); base=os.getenv("ANTHROPIC_BASE_URL","https://api.anthropic.com/v1"); system="\n".join(m.get("content","") for m in messages if m.get("role")=="system"); source=[m for m in messages if m.get("role")!="system"]; msgs=[]
    for m in source:
        if m.get("role")=="tool": msgs.append({"role":"user","content":[{"type":"tool_result","tool_use_id":m.get("tool_call_id"),"content":m.get("content","")}]})
        elif m.get("role")=="assistant" and m.get("tool_calls"):
            blocks=[{"type":"tool_use","id":tc["id"],"name":tc["function"]["name"],"input":json.loads(tc["function"].get("arguments","{}"))} for tc in m["tool_calls"]]; msgs.append({"role":"assistant","content":blocks})
        else: msgs.append({"role":m.get("role","user"),"content":m.get("content","")})
    tools=[{"name":t["function"]["name"],"description":t["function"].get("description",""),"input_schema":t["function"].get("parameters",{"type":"object","properties":{}})} for t in data.get("tools",[]) if t.get("type")=="function"]
    payload={"model":model if model!="auto" else os.getenv("ANTHROPIC_MODEL","claude-3-5-haiku-latest"),"max_tokens":data.get("max_tokens",512),"messages":msgs,"system":system}
    if tools: payload["tools"]=tools
    async with httpx.AsyncClient(timeout=httpx.Timeout(25)) as client:
        r=await client.post(base.rstrip("/")+"/messages",json=payload,headers={"x-api-key":key,"anthropic-version":"2023-06-01"}); r.raise_for_status(); obj=r.json(); blocks=obj.get("content",[]); calls=[{"id":x["id"],"type":"function","function":{"name":x["name"],"arguments":json.dumps(x.get("input",{}))}} for x in blocks if x.get("type")=="tool_use"]; out={"content":"".join(x.get("text","") for x in blocks if x.get("type")=="text")}
        if calls: out["tool_calls"]=calls
        return out,obj.get("usage",{})

@app.get("/health")
def health(): return {"status":"ok","providers":providers()}
@app.post("/api/eval/team")
async def create_team(body:dict):
    db=read(); tid="team_"+uuid.uuid4().hex[:8]; key="tomato_"+secrets.token_urlsafe(24); team={"id":tid,"name":body.get("name",tid),"rpm":int(body.get("rpm",60)),"budget_inr":float(body.get("budget_inr",1000)),"token_budget":int(body.get("token_budget",1000000)),"spent_inr":0.0,"tokens":0,"blocked_topics":body.get("blocked_topics",[]),"policy":body.get("policy","cheapest"),"cache_threshold":float(body.get("cache_threshold",0.92)),"cache_ttl":int(body.get("cache_ttl",300)),"cache_enabled":True,"created_at":time.time()}; db["teams"][tid]=team; db["keys"][key]={"team_id":tid}; await write(db); return {"api_key":key,"team_id":tid}
@app.get("/api/eval/providers")
def get_providers():
    if os.getenv("TOMATO_EVAL_HOOKS")!="1": raise HTTPException(404,"Evaluation hooks disabled")
    return {"providers":providers()}
@app.get("/api/teams")
def teams(): return {"teams":list(read()["teams"].values())}
@app.patch("/api/teams/{team_id}")
async def update_team(team_id:str,body:dict):
    db=read(); team=db["teams"].get(team_id)
    if not team: raise HTTPException(404,"Team not found")
    for field in ("name","rpm","budget_inr","token_budget","blocked_topics","policy","cache_threshold","cache_ttl","cache_enabled"):
        if field in body: team[field]=body[field]
    if team.get("policy") not in {"cheapest","fastest","best_quality"}: raise HTTPException(400,"policy must be cheapest, fastest or best_quality")
    db["teams"][team_id]=team; await write(db); return team
@app.post("/api/teams/{team_id}/keys")
async def create_key(team_id:str):
    db=read()
    if team_id not in db["teams"]: raise HTTPException(404,"Team not found")
    key="tomato_"+secrets.token_urlsafe(24); db["keys"][key]={"team_id":team_id}; await write(db); return {"api_key":key}
@app.get("/api/traces")
def traces(limit:int=100): return {"traces":read()["traces"][-max(1,min(500,limit)): ]}
@app.post("/api/prompts/{name}/versions")
async def save_prompt(name:str,body:dict):
    db=read(); versions=db["prompts"].setdefault(name,[]); version={"version":len(versions)+1,"template":body.get("template",""),"variables":body.get("variables",[]),"created_at":time.time()}; versions.append(version); db["prompts"][name]=versions; await write(db); return version
@app.get("/api/prompts/{name}")
def get_prompt(name:str):
    db=read(); return {"versions":db["prompts"].get(name,[]),"active":db.get("active_prompts",{}).get(name,1)}
@app.post("/api/prompts/{name}/promote/{version}")
async def promote_prompt(name:str,version:int):
    db=read(); versions=db["prompts"].get(name,[])
    if version<1 or version>len(versions): raise HTTPException(404,"Prompt version not found")
    db.setdefault("active_prompts",{})[name]=version; await write(db); return {"name":name,"active":version}
@app.post("/api/evals/run")
async def run_eval(body:dict):
    """Queue a reproducible prompt/model comparison. The worker persists results asynchronously."""
    db=read(); name=body.get("prompt","refund"); versions=db["prompts"].get(name,[])
    if len(versions)<2: raise HTTPException(400,"Create prompt versions 1 and 2 first")
    job={"id":"eval_"+uuid.uuid4().hex[:10],"status":"queued","prompt":name,"versions":[1,2],"models":body.get("models",["gpt-4o-mini","claude-3-5-haiku-latest"]),"created_at":time.time()}; db["evals"].append(job); await write(db); asyncio.create_task(eval_job(job)); return job
async def eval_job(job):
    db=read(); versions=db["prompts"][job["prompt"]]; cases=db.get("datasets",{}).get("default",[]) or [{"input":"Is order T-1001 eligible for a refund?","expected":"refund"}]; results=[]
    for version in (1,2):
        template=versions[version-1]["template"]
        for model in job["models"][:2]:
            provider="anthropic" if "claude" in model.lower() else "groq" if "llama" in model.lower() else "openai"
            if provider not in providers(): provider="mock"
            scores=[]; latencies=[]; costs=[]
            for case in cases:
                try: prompt=template.format(**{**case.get("variables",{}),"input":case.get("input","")})
                except Exception: prompt=template+"\n"+str(case.get("input",""))
                started=time.perf_counter()
                try: res,use=await call_provider(provider,model,[{"role":"user","content":scrub(prompt)}],{}); answer=res.get("content","") or ""
                except Exception: answer=""; use={}
                latencies.append((time.perf_counter()-started)*1000); expected=str(case.get("expected","")).lower(); scores.append(float(expected in answer.lower()) if expected else 0.0)
                pin=int(use.get("prompt_tokens",use.get("input_tokens",0)) or 0); pout=int(use.get("completion_tokens",use.get("output_tokens",0)) or 0); costs.append((pin*PRICES.get(provider,{}).get("in",0)+pout*PRICES.get(provider,{}).get("out",0))/1_000_000)
            results.append({"version":version,"model":model,"provider":provider,"accuracy":sum(scores)/len(scores),"latency_ms":round(sum(latencies)/len(latencies),2),"cost_inr":round(sum(costs),8),"cases":len(cases)})
    db=read(); item=next((x for x in db["evals"] if x["id"]==job["id"]),None)
    if item: item.update(status="complete",results=results); await write(db)
@app.post("/api/evals/datasets")
async def add_dataset(body:dict):
    db=read(); db.setdefault("datasets",{})[body.get("name","default")]=body.get("cases",[]); await write(db); return {"name":body.get("name","default"),"cases":len(body.get("cases",[]))}
@app.get("/api/evals")
def evals(): return {"evals":read().get("evals",[])}
@app.get("/api/dashboard")
def dashboard():
    db=read(); grouped=defaultdict(list)
    for t in db["traces"]: grouped[t["team_id"]].append(t)
    cards=[]
    for tid,team in db["teams"].items():
        ts=grouped[tid]; lats=sorted(t["latency_ms"] for t in ts); pct=lambda p: lats[min(len(lats)-1,int((len(lats)-1)*p))] if lats else 0
        cards.append({"team":team["name"],"requests":len(ts),"spend_inr":round(team["spent_inr"],4),"p50_ms":pct(.5),"p95_ms":pct(.95),"error_rate":sum(t["error"] for t in ts)/len(ts) if ts else 0,"cache_hits":sum(t["cache_hit"] for t in ts)})
    return {"teams":cards,"cache":dict(TELEMETRY)}

@app.post("/v1/chat/completions")
async def chat(request:Request,authorization:str|None=Header(default=None),x_tomato_chaos:str|None=Header(default=None)):
    start=time.perf_counter(); db,key,team=team_for(authorization); data=await request.json(); msgs=apply_registered_prompt(data,messages_for(data)); trace_id="tr_"+uuid.uuid4().hex[:12]; tid=team["id"]
    now=time.time(); window=WINDOWS[authorization[7:]]
    if RDB:
        minute=int(now//60); rate_key=f"rpm:{authorization[7:]}:{minute}"; count=await asyncio.to_thread(RDB.incr,rate_key)
        if count==1: await asyncio.to_thread(RDB.expire,rate_key,70)
        if count>team["rpm"]: raise HTTPException(429,{"error":"requests_per_minute_exceeded","limit":team["rpm"]})
    else:
        while window and now-window[0]>=60: window.popleft()
        if len(window)>=team["rpm"]: raise HTTPException(429,{"error":"requests_per_minute_exceeded","limit":team["rpm"]})
        window.append(now)
    text=prompt_text(msgs).lower()
    if any(str(topic).lower() in text for topic in team.get("blocked_topics",[])): raise HTTPException(400,{"error":"blocked_topic","message":"Request blocked by team policy"})
    route=policy_order(team.get("policy","cheapest")); chaos=(x_tomato_chaos or "").replace("fail-provider=","").strip()
    # Chaos is deliberately request-scoped and does not poison the shared breaker state.
    route=[p for p in route if p!=chaos and BREAKERS.get((tid,p),{}).get("until",0)<=time.time()]
    if not route: route=["mock"]
    original=prompt_text(msgs); cache_signature=json.dumps({"model":data.get("model","auto"),"messages":msgs,"temperature":data.get("temperature"),"top_p":data.get("top_p"),"max_tokens":data.get("max_tokens"),"response_format":data.get("response_format")},sort_keys=True,ensure_ascii=False); cache_key=embed(cache_signature); ck=(tid,str(data.get("model","auto"))); cached=CACHE.get(ck); cache_hit=False
    errors=[]
    if PG_URL and team.get("cache_enabled"):
        with psycopg.connect(PG_URL) as conn:
            row=conn.execute("SELECT answer,provider,embedding::text FROM semantic_cache WHERE team_id=%s AND model=%s AND expires>now() ORDER BY embedding <=> %s::vector LIMIT 1",(tid,str(data.get("model","auto")),"["+",".join(map(str,cache_key))+"]")).fetchone()
            if row: cached={"result":row[0],"provider":row[1],"embedding":[float(x) for x in row[2].strip("[]").split(",")],"expires":now+1}
    elif RDB and team.get("cache_enabled"):
        raw=await asyncio.to_thread(RDB.get,"cache:"+tid+":"+str(data.get("model","auto"))); cached=json.loads(raw) if raw else None
    if cached and team.get("cache_enabled") and cached["expires"]>now and similarity(cache_key,cached["embedding"])>=team["cache_threshold"] and not data.get("tools") and not data.get("stream"):
        result=cached["result"]; usage={"prompt_tokens":0,"completion_tokens":0}; provider=cached["provider"]; cache_hit=True; TELEMETRY[tid]["hits"]+=1
    else:
        TELEMETRY[tid]["misses"]+=1; result=usage=None; provider=None; errors=[]
        for p in route:
            breaker=BREAKERS.get((tid,p),{}); 
            if breaker.get("until",0)>now: continue
            for attempt in range(2):
                try:
                    result,usage=await call_provider(p,data.get("model","auto"),msgs,data); provider=p; BREAKERS.pop((tid,p),None); break
                except Exception as e:
                    errors.append(f"{p}: {type(e).__name__}"); await asyncio.sleep(.12*(attempt+1))
            if provider: break
            old=BREAKERS.get((tid,p),{}); fails=old.get("fails",0)+1; BREAKERS[(tid,p)]={"fails":fails,"until":time.time()+15 if fails>=3 else 0}
        if not provider: provider="mock"; result=mock_reply(msgs,data.get("tools")); usage={"prompt_tokens":max(1,len(original.split())),"completion_tokens":20}
    schema=(data.get("response_format") or {}).get("json_schema",{}).get("schema")
    if schema and result.get("content"):
        import jsonschema
        try: jsonschema.validate(json.loads(result["content"]),schema)
        except Exception:
            repair_msgs=msgs+[{"role":"assistant","content":result["content"]},{"role":"user","content":"Repair the previous response to valid JSON matching this schema exactly. Return JSON only: "+json.dumps(schema)}]
            try:
                repaired,repair_usage=await call_provider(provider,data.get("model","auto"),repair_msgs,{})
                result["content"]=repaired.get("content",result["content"])
                usage={"prompt_tokens":int(usage.get("prompt_tokens",usage.get("input_tokens",0)))+int(repair_usage.get("prompt_tokens",repair_usage.get("input_tokens",0))),"completion_tokens":int(usage.get("completion_tokens",usage.get("output_tokens",0)))+int(repair_usage.get("completion_tokens",repair_usage.get("output_tokens",0)))}
                jsonschema.validate(json.loads(result["content"]),schema)
            except Exception: raise HTTPException(502,{"error":"json_schema_validation_failed"})
    prompt_tokens=int(usage.get("prompt_tokens",usage.get("input_tokens",0)) or 0); completion_tokens=int(usage.get("completion_tokens",usage.get("output_tokens",0)) or 0); tokens=prompt_tokens+completion_tokens; cost=(prompt_tokens*PRICES.get(provider,{}).get("in",0)+completion_tokens*PRICES.get(provider,{}).get("out",0))/1_000_000
    budget_error=None
    if team["spent_inr"]+cost>team["budget_inr"]: budget_error={"error":"budget_exceeded","budget_inr":team["budget_inr"],"spent_inr":team["spent_inr"]+cost}
    elif team["tokens"]+tokens>team.get("token_budget",1000000): budget_error={"error":"token_budget_exceeded","token_budget":team.get("token_budget"),"tokens_used":team["tokens"]+tokens}
    # Account provider-reported usage even if the final response is rejected by a budget.
    team["spent_inr"]+=cost; team["tokens"]+=tokens; db["teams"][tid]=team; await write(db)
    if budget_error:
        latency=(time.perf_counter()-start)*1000
        await enqueue_trace({"id":trace_id,"team_id":tid,"provider":provider,"route":team.get("policy"),"model":data.get("model","auto"),"prompt_tokens":prompt_tokens,"completion_tokens":completion_tokens,"cost_inr":round(cost,8),"latency_ms":round(latency,2),"cache_hit":cache_hit,"fallback":bool(errors),"error":True,"created_at":time.time()})
        raise HTTPException(429,budget_error)
    if not cache_hit and not data.get("tools"):
        record={"embedding":cache_key,"result":result,"provider":provider,"expires":now+team["cache_ttl"]}; CACHE[ck]=record
        if PG_URL:
            with psycopg.connect(PG_URL) as conn: conn.execute("INSERT INTO semantic_cache(team_id,model,embedding,answer,provider,expires) VALUES(%s,%s,%s::vector,%s,%s,now()+(%s * interval '1 second'))",(tid,str(data.get("model","auto")),"["+",".join(map(str,cache_key))+"]",Jsonb(result),provider,team["cache_ttl"]))
        elif RDB: await asyncio.to_thread(RDB.setex,"cache:"+tid+":"+str(data.get("model","auto")),team["cache_ttl"],json.dumps(record))
    latency=(time.perf_counter()-start)*1000; trace={"id":trace_id,"team_id":tid,"provider":provider,"route":team.get("policy"),"model":data.get("model","auto"),"prompt_tokens":prompt_tokens,"completion_tokens":completion_tokens,"cost_inr":round(cost,8),"latency_ms":round(latency,2),"cache_hit":cache_hit,"fallback":bool(errors),"error":False,"created_at":time.time()}
    await enqueue_trace(trace)
    if data.get("stream"):
        delta={"role":"assistant"}
        if result.get("tool_calls"): delta["tool_calls"]=result["tool_calls"]
        else: delta["content"]=result.get("content") or ""
        chunk={"id":trace_id,"object":"chat.completion.chunk","created":int(time.time()),"model":data.get("model","auto"),"choices":[{"index":0,"delta":delta,"finish_reason":None}]}
        async def events():
            yield "data: "+json.dumps(chunk)+"\n\n"; tail={**chunk,"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}; yield "data: "+json.dumps(tail)+"\n\n"; yield "data: [DONE]\n\n"
        return StreamingResponse(events(),media_type="text/event-stream",headers={"X-Tomato-Trace-ID":trace_id,"Cache-Control":"no-cache"})
    choice={"index":0,"message":{"role":"assistant"},"finish_reason":"tool_calls" if result.get("tool_calls") else "stop"}
    if result.get("tool_calls"): choice["message"]["tool_calls"]=result["tool_calls"]
    else: choice["message"]["content"]=result.get("content","")
    return {"id":trace_id,"object":"chat.completion","created":int(time.time()),"model":data.get("model","auto"),"choices":[choice],"usage":{"prompt_tokens":prompt_tokens,"completion_tokens":completion_tokens,"total_tokens":tokens},"tomato":{"provider":provider,"cache_hit":cache_hit}}

@app.get("/",response_class=HTMLResponse)
def home():
    return HTMLResponse((Path(__file__).resolve().parents[1]/"static"/"index.html").read_text(encoding="utf-8"))

