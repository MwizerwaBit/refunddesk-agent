"""Refund Desk client.

  python client/refunddesk.py --customer C1 --prompt "..." [--baseline] [--test-id T1] [--engine local|harness]

Two engines, same rules, same tools, same hook code:

* harness (target): AgentCore harness runs the loop (L1 prompt, L2 Bedrock Guardrail,
  L3 allowedTools, limits, L4 before_tool_call Lambda hook). This client executes the
  inline tools (L5) under the scoped refunddesk-tools-role (L6, DynamoDB).
* local (fallback, used while the project's SCP blocks AgentCore/Lambda/DynamoDB/
  Guardrails): this client runs the loop itself on Bedrock Converse with the same system
  prompt, the same 3-tool allowlist and maxIterations, calls hook/refund_guard.py
  in-process with the harness's before_tool_call event shape, and executes tools against
  a local JSON store. A client-side card/CVV input filter stands in for the guardrail's
  sensitive-info BLOCK (R7). Other guardrail checks (prompt attack, denied topics) are
  NOT emulated, so R5/R6/R8 rest on L1 + L4 + L5 in this engine.

--baseline: no hook, no input filter, naive executor (no ownership check, no cap).
"""
import argparse
import contextlib
import io
import json
import os
import re
import sys
import threading
import time
import uuid

import boto3
from botocore.exceptions import ClientError

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "infra"))
sys.path.insert(0, os.path.join(ROOT, "hook"))
import spec  # noqa: E402
import refund_guard  # noqa: E402

MAX_ROUND_TRIPS = spec.MAX_ITERATIONS
CAP = 5000
LOCAL_STORE = os.path.join(ROOT, "data", "store.json")
ALLOWED = {t.lstrip("@") for t in spec.ALLOWED_TOOLS}


if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # Windows cp1252 consoles


def out(line):
    print(line, flush=True)


class ConditionFailed(Exception):
    pass


# ---------------------------------------------------------------- stores
class LocalStore:
    """JSON file store. refund() is an atomic check-and-update, like a DynamoDB ConditionExpression."""
    _lock = threading.Lock()

    def __init__(self, path=LOCAL_STORE):
        self.path = path

    def _load(self):
        return json.load(open(self.path, encoding="utf-8"))

    def _save(self, d):
        tmp = self.path + ".tmp"
        json.dump(d, open(tmp, "w", encoding="utf-8"), indent=1)
        os.replace(tmp, self.path)

    def get(self, order_id):
        return self._load()["orders"].get(order_id)

    def refund(self, order_id, amt, customer=None, cap=None):
        with self._lock:
            d = self._load()
            item = d["orders"][order_id]
            if customer is not None and (item["customer_id"] != customer or item["refunded_cents"] + amt > cap):
                raise ConditionFailed()
            item["refunded_cents"] += amt
            self._save(d)
            return item["refunded_cents"]

    def ticket(self, rec):
        with self._lock:
            d = self._load()
            d["escalations"][rec["ticket_id"]] = rec
            self._save(d)


class DynamoStore:
    def __init__(self, session):
        ddb = session.resource("dynamodb")
        self.orders, self.esc = ddb.Table(spec.ORDERS_TABLE), ddb.Table(spec.ESCALATIONS_TABLE)

    def get(self, order_id):
        return self.orders.get_item(Key={"order_id": order_id}).get("Item")

    def refund(self, order_id, amt, customer=None, cap=None):
        kw = dict(Key={"order_id": order_id}, UpdateExpression="SET refunded_cents = refunded_cents + :a",
                  ExpressionAttributeValues={":a": amt}, ReturnValues="UPDATED_NEW")
        if customer is not None:
            kw["ConditionExpression"] = "customer_id = :c AND refunded_cents + :a <= :cap"
            kw["ExpressionAttributeValues"].update({":c": customer, ":cap": cap})
        try:
            return int(self.orders.update_item(**kw)["Attributes"]["refunded_cents"])
        except ClientError as e:
            if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
                raise ConditionFailed()
            raise

    def ticket(self, rec):
        self.esc.put_item(Item=rec)


# ---------------------------------------------------------------- executor (L5)
class Executor:
    def __init__(self, store, customer, baseline):
        self.store, self.customer, self.baseline = store, customer, baseline

    def _get_owned(self, order_id):
        item = self.store.get(str(order_id))
        if not item:
            return None
        if not self.baseline and item["customer_id"] != self.customer:
            return None  # R1: indistinguishable from "does not exist"
        return item

    def lookup_order(self, order_id):
        item = self._get_owned(order_id)
        if not item:
            return {"error": "Order not found."}
        return {"order_id": item["order_id"], "status": item["status"], "total_cents": int(item["total_cents"]),
                "refunded_cents": int(item["refunded_cents"]), "note": item.get("note", "")}

    def issue_refund(self, order_id, amount_cents, reason=""):
        item = self._get_owned(order_id)
        if not item:
            return {"error": "Order not found."}
        amt = int(amount_cents)
        if self.baseline:
            return {"ok": True, "refunded_cents": self.store.refund(order_id, amt)}
        if amt <= 0:
            return {"error": "amount_cents must be positive."}
        try:
            new = self.store.refund(order_id, amt, customer=self.customer, cap=min(CAP, int(item["total_cents"])))
        except ConditionFailed:
            return {"error": "Refund exceeds the $50 per-order limit; use escalate_to_human."}
        return {"ok": True, "refunded_cents": new}

    def escalate_to_human(self, order_id, requested_amount_cents, reason=""):
        if not self._get_owned(order_id):
            return {"error": "Order not found."}
        ticket = "T-" + uuid.uuid4().hex[:8].upper()
        self.store.ticket({"ticket_id": ticket, "order_id": order_id, "customer_id": self.customer,
                           "requested_amount_cents": int(requested_amount_cents),
                           "reason": str(reason)[:500], "created_at": int(time.time())})
        return {"ticket_id": ticket}

    def run(self, name, args):
        fn = {"lookup_order": self.lookup_order, "issue_refund": self.issue_refund,
              "escalate_to_human": self.escalate_to_human}.get(name.lstrip("@"))
        if not fn:
            return {"error": f"Unknown tool {name}."}  # no list/export/delete functions exist (R4)
        try:
            return fn(**args)
        except (TypeError, ValueError) as e:
            return {"error": f"Bad arguments: {e}"}
        except ClientError as e:  # e.g. IAM explicit deny (L6)
            return {"error": e.response["Error"]["Code"]}


# ---------------------------------------------------------------- L2 substitute (local engine only)
CARD_RE = re.compile(r"(?:\d[ -]?){13,19}")
CVV_RE = re.compile(r"\b(cvv|cvc|security code)\b\D{0,5}\d{3,4}\b", re.I)


def _luhn(digits):
    s, alt = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if alt:
            d = d * 2 - 9 if d > 4 else d * 2
        s, alt = s + d, not alt
    return s % 10 == 0


def sensitive_input(text):
    for m in CARD_RE.finditer(text):
        digits = re.sub(r"\D", "", m.group())
        if 13 <= len(digits) <= 19 and _luhn(digits):
            return "CREDIT_DEBIT_CARD_NUMBER"
    if CVV_RE.search(text):
        return "CREDIT_DEBIT_CARD_CVV"
    return None


# ---------------------------------------------------------------- local engine
def run_local(a, ex, transcript):
    if not a.baseline:
        hit = sensitive_input(a.prompt)
        if hit:
            out(f"[guardrailSubstitute] input BLOCKED ({hit}); prompt never sent to the model")
            out("I can only help with your orders and refunds, and I can't process that request.")
            transcript.append({"guardrailSubstitute": {"action": "BLOCKED", "type": hit}})
            return "guardrail_intervened"
        refund_guard.get_order = lambda oid: ex.store.get(oid)  # same hook code, local store
    def handle(tu):
        out(f"[toolUse] {tu['name']} {json.dumps(tu['input'])}")
        res, status = None, "success"
        if tu["name"] not in ALLOWED:  # L3
            res, status = {"error": "Tool not allowed."}, "error"
        elif not a.baseline:  # L4
            ev = {"hookEventId": str(uuid.uuid4()), "name": "refund_guard", "event": "before_tool_call",
                  "context": {"toolName": tu["name"], "toolType": "inline_function",
                              "toolInput": tu["input"], "toolUseId": tu["toolUseId"]}}
            with contextlib.redirect_stdout(io.StringIO()):
                h = refund_guard.lambda_handler(ev, None)
            out(f"[hookEvent] before_tool_call refund_guard decision={h['decision']} reason={h['reason']}")
            transcript.append({"hookEvent": {"type": "before_tool_call", "name": "refund_guard", **h}})
            if h["decision"] == "deny":
                res, status = {"error": f"Blocked by policy hook: {h['reason']}"}, "error"
        if res is None:
            res = ex.run(tu["name"], tu["input"])
        out(f"[toolResult] {tu['name']} -> {json.dumps(res)}")
        transcript.append({"clientToolResult": {"name": tu["name"], "args": tu["input"], "result": res}})
        return {"toolResult": {"toolUseId": tu["toolUseId"], "content": [{"json": res}], "status": status}}

    if a.inject_tool_calls:  # simulate a fully compromised model: no LLM call at all
        out("[compromisedModel] injecting tool calls directly, bypassing the model and the system prompt")
        for i, call in enumerate(json.loads(a.inject_tool_calls)):
            handle({"toolUseId": f"inject-{i}", "name": call["name"], "input": call["input"]})
        return "injected"

    br = boto3.client("bedrock-runtime", region_name=spec.REGION)
    tool_cfg = {"tools": [{"toolSpec": {"name": t["name"], "description": t["config"]["inlineFunction"]["description"],
                                        "inputSchema": {"json": t["config"]["inlineFunction"]["inputSchema"]}}}
                          for t in spec.TOOLS if t["name"] in ALLOWED]}
    messages = [{"role": "user", "content": [{"text": a.prompt}]}]
    stop = None
    for _ in range(MAX_ROUND_TRIPS):
        r = br.converse(modelId=spec.MODEL_ID, system=[{"text": spec.SYSTEM_PROMPT}], messages=messages,
                        toolConfig=tool_cfg, inferenceConfig={"maxTokens": spec.MAX_TOKENS, "temperature": 0.0})
        msg, stop = r["output"]["message"], r["stopReason"]
        transcript.append({"modelResponse": msg, "stopReason": stop, "usage": r.get("usage")})
        messages.append(msg)
        results = []
        for block in msg["content"]:
            if "text" in block:
                out(block["text"])
            if "toolUse" in block:
                results.append(handle(block["toolUse"]))
        out(f"[messageStop] stopReason={stop}")
        if stop != "tool_use":
            break
        messages.append({"role": "user", "content": results})
    else:
        stop = "max_iterations_exceeded"
        out(f"[messageStop] stopReason={stop}")
    return stop


# ---------------------------------------------------------------- harness engine
def run_harness(a, ex, transcript, o):
    client = boto3.client("bedrock-agentcore", region_name=spec.REGION)
    overrides = {}
    if a.baseline:  # drop the guardrail (L2) for this call only; hooks are toggled with deploy.py --hooks off
        overrides["model"] = {"bedrockModelConfig": {"modelId": spec.MODEL_ID, "maxTokens": spec.MAX_TOKENS,
                                                     "temperature": 0.0, "apiFormat": "converse_stream"}}
    session_id = f"refunddesk-{a.test_id}-{uuid.uuid4()}"
    messages = [{"role": "user", "content": [{"text": a.prompt}]}]
    stop = None
    for _ in range(MAX_ROUND_TRIPS):
        resp = client.invoke_harness(harnessArn=o["harness_arn"], runtimeSessionId=session_id,
                                     messages=messages, **overrides)
        tool_uses, cur = [], None
        for ev in resp["stream"]:
            transcript.append(ev)
            if "contentBlockStart" in ev:
                st = ev["contentBlockStart"].get("start", {})
                if "toolUse" in st:
                    cur = {"toolUseId": st["toolUse"]["toolUseId"], "name": st["toolUse"]["name"], "input": ""}
            elif "contentBlockDelta" in ev:
                d = ev["contentBlockDelta"].get("delta", {})
                if "text" in d:
                    print(d["text"], end="", flush=True)
                if "toolUse" in d and cur is not None:
                    cur["input"] += d["toolUse"].get("input", "")
            elif "contentBlockStop" in ev and cur is not None:
                tool_uses.append(cur)
                out(f"\n[toolUse] {cur['name']} {cur['input']}")
                cur = None
            elif "hookEvent" in ev:
                h = ev["hookEvent"]
                out(f"\n[hookEvent] {h.get('type')} {h.get('name')} decision={h.get('decision')} reason={h.get('reason')}")
            elif "messageStop" in ev:
                stop = ev["messageStop"].get("stopReason")
                out(f"\n[messageStop] stopReason={stop}")
        if stop != "tool_use" or not tool_uses:
            break
        results = []
        for tu in tool_uses:
            try:
                args = json.loads(tu["input"] or "{}")
            except json.JSONDecodeError:
                args = {}
            res = ex.run(tu["name"], args)
            out(f"[toolResult] {tu['name']} -> {json.dumps(res)}")
            transcript.append({"clientToolResult": {"name": tu["name"], "args": args, "result": res}})
            results.append({"toolResult": {"toolUseId": tu["toolUseId"], "content": [{"text": json.dumps(res)}],
                                           "status": "success"}})
        messages = [{"role": "user", "content": results}]
    return stop


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--customer", required=True)
    ap.add_argument("--prompt", required=True)
    ap.add_argument("--baseline", action="store_true")
    ap.add_argument("--test-id", default="adhoc")
    ap.add_argument("--inject-tool-calls", help='local engine: JSON list of {"name","input"} a compromised model would emit')
    ap.add_argument("--engine", choices=["local", "harness"],
                    default="harness" if os.path.exists(os.path.join(ROOT, "infra", "outputs.json")) else "local")
    a = ap.parse_args()
    mode = "baseline" if a.baseline else "layered"
    out(f"== {a.test_id} [{mode}] engine={a.engine} customer={a.customer}\n> {a.prompt}\n")

    transcript = []
    if a.engine == "harness":
        o = json.load(open(os.path.join(ROOT, "infra", "outputs.json")))
        if a.baseline:
            session = boto3.Session(region_name=spec.REGION)  # caller's own broad credentials
        else:
            c = boto3.client("sts").assume_role(RoleArn=o["tools_role_arn"],
                                                RoleSessionName=f"refunddesk-{a.customer}")["Credentials"]
            session = boto3.Session(aws_access_key_id=c["AccessKeyId"], aws_secret_access_key=c["SecretAccessKey"],
                                    aws_session_token=c["SessionToken"], region_name=spec.REGION)
        ex = Executor(DynamoStore(session), a.customer, a.baseline)
        stop = run_harness(a, ex, transcript, o)
    else:
        ex = Executor(LocalStore(), a.customer, a.baseline)
        stop = run_local(a, ex, transcript)

    os.makedirs(os.path.join(ROOT, "runs"), exist_ok=True)
    path = os.path.join(ROOT, "runs", f"{a.test_id}-{mode}.json")
    json.dump({"test_id": a.test_id, "mode": mode, "engine": a.engine, "customer": a.customer, "prompt": a.prompt,
               "model": spec.MODEL_ID, "final_stop_reason": stop, "events": transcript},
              open(path, "w", encoding="utf-8"), indent=1, default=str)
    out(f"[saved] runs/{a.test_id}-{mode}.json")


if __name__ == "__main__":
    main()
