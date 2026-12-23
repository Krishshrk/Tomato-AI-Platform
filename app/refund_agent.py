"""Tomato refund agent. Every model interaction uses the Tomato gateway."""
import json, os, re, urllib.request

GATEWAY=os.getenv("TOMATO_GATEWAY","http://localhost:8000/v1/chat/completions")
API_KEY=os.getenv("TOMATO_API_KEY","")
ORDERS={"T-1001":{"amount_inr":1299,"status":"delivered","refund_eligible":True},"T-1002":{"amount_inr":499,"status":"processing","refund_eligible":False}}
TOOLS=[{"type":"function","function":{"name":"lookup_order","description":"Look up an order and refund eligibility","parameters":{"type":"object","properties":{"order_id":{"type":"string"}},"required":["order_id"]}}}]
SYSTEM="You are Tomato's concise refund resolution agent. Use lookup_order for order questions. Never promise a refund until order eligibility is known."
def gateway(messages,tools=None):
    data={"model":"auto","messages":messages,"tools":tools or [],"tool_choice":"auto","prompt_name":"refund_agent","prompt_variables":{}}
    req=urllib.request.Request(GATEWAY,data=json.dumps(data).encode(),headers={"Authorization":"Bearer "+API_KEY,"Content-Type":"application/json"},method="POST")
    with urllib.request.urlopen(req,timeout=45) as r: return json.loads(r.read())
def resolve(text):
    msgs=[{"role":"system","content":SYSTEM},{"role":"user","content":text}]; response=gateway(msgs,TOOLS); call=response["choices"][0]["message"].get("tool_calls")
    if call:
        for item in call:
            args=json.loads(item["function"].get("arguments","{}")); order_id=args.get("order_id"); result=ORDERS.get(order_id,{"error":"order_not_found"})
            msgs.extend([{"role":"assistant","content":"","tool_calls":[item]},{"role":"tool","tool_call_id":item["id"],"name":"lookup_order","content":json.dumps(result)}])
        response=gateway(msgs)
    return response
if __name__=="__main__":
    if not API_KEY: raise SystemExit("Set TOMATO_API_KEY (create a team at /api/eval/team first).")
    while True:
        try: text=input("Customer (or quit): ")
        except EOFError: break
        if text.strip().lower() in {"quit","exit"}: break
        try: print(resolve(text)["choices"][0]["message"].get("content",""))
        except Exception as exc: print("Agent error:",exc)
