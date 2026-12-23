"""Exercise the configured Gemini and Groq adapters through a running gateway."""
import json
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:8000"

def call(path, body=None, key=None, headers=None):
    h={"Content-Type":"application/json",**(headers or {})}
    if key: h["Authorization"]="Bearer "+key
    req=urllib.request.Request(BASE+path,data=json.dumps(body).encode() if body is not None else None,headers=h)
    try:
        with urllib.request.urlopen(req,timeout=60) as r:return r.status,json.load(r)
    except urllib.error.HTTPError as e:return e.code,{"error":e.read().decode()[:400]}

def main():
    _,available=call("/api/eval/providers")
    results={"configured":available["providers"]}
    for provider,policy,skip in (("gemini","best_quality","groq"),("groq","fastest","gemini")):
        _,team=call("/api/eval/team",{"name":"live-"+provider,"rpm":20,"budget_inr":1,"token_budget":1000,"policy":policy})
        status,response=call("/v1/chat/completions",{"model":"auto","max_tokens":128,"messages":[{"role":"user","content":"Reply briefly to confirm this model is reachable."}]},team["api_key"],{"X-Tomato-Chaos":"fail-provider="+skip})
        choice=(response.get("choices") or [{}])[0]
        used=response.get("tomato",{}).get("provider")
        results[provider]={"http_status":status,"provider_used":used,"finish_reason":choice.get("finish_reason"),"content_nonempty":bool((choice.get("message") or {}).get("content"))}
        if status!=200 or used!=provider or not results[provider]["content_nonempty"]:raise SystemExit(json.dumps(results))
    print(json.dumps(results,sort_keys=True))

if __name__=="__main__":main()
