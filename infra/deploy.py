"""Idempotent deploy of every Refund Desk resource (all prefixed refunddesk-).

Usage: python infra/deploy.py            # full deploy
       python infra/deploy.py --hooks off # baseline: remove the before_tool_call hook
       python infra/deploy.py --hooks on  # restore it
Writes infra/outputs.json (ARNs) for the client. Uses boto3 because the
installed AWS CLI predates the harness `--hooks` parameter.
"""
import argparse
import io
import json
import os
import time
import zipfile

import boto3
from botocore.exceptions import ClientError

import spec

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
OUT = os.path.join(HERE, "outputs.json")
R = spec.REGION

iam = boto3.client("iam")
ddb = boto3.client("dynamodb", region_name=R)
bedrock = boto3.client("bedrock", region_name=R)
lam = boto3.client("lambda", region_name=R)
ac = boto3.client("bedrock-agentcore-control", region_name=R)
ACCOUNT = boto3.client("sts").get_caller_identity()["Account"]


def log(msg):
    print(f"[deploy] {msg}", flush=True)


def render(path, **extra):
    text = open(os.path.join(HERE, path), encoding="utf-8").read()
    vals = {"ACCOUNT_ID": ACCOUNT, "REGION": R, "MODEL_ID": spec.MODEL_ID,
            "FOUNDATION_MODEL": spec.FOUNDATION_MODEL, **extra}
    for k, v in vals.items():
        text = text.replace("${" + k + "}", v)
    return text


def ensure_table(name):
    try:
        ddb.describe_table(TableName=name)
        log(f"table {name} exists")
    except ddb.exceptions.ResourceNotFoundException:
        ddb.create_table(TableName=name, BillingMode="PAY_PER_REQUEST",
                         AttributeDefinitions=[{"AttributeName": "order_id" if "orders" in name else "ticket_id",
                                                "AttributeType": "S"}],
                         KeySchema=[{"AttributeName": "order_id" if "orders" in name else "ticket_id",
                                     "KeyType": "HASH"}])
        ddb.get_waiter("table_exists").wait(TableName=name)
        log(f"table {name} created (on-demand)")


def ensure_role(name, trust_file, policy_file, **extra):
    trust = render(trust_file)
    try:
        arn = iam.create_role(RoleName=name, AssumeRolePolicyDocument=trust,
                              Description="Refund Desk hackathon agent")["Role"]["Arn"]
        log(f"role {name} created")
    except iam.exceptions.EntityAlreadyExistsException:
        iam.update_assume_role_policy(RoleName=name, PolicyDocument=trust)
        arn = iam.get_role(RoleName=name)["Role"]["Arn"]
        log(f"role {name} exists")
    iam.put_role_policy(RoleName=name, PolicyName=f"{name}-policy", PolicyDocument=render(policy_file, **extra))
    return arn


def ensure_guardrail():
    cfg = json.load(open(os.path.join(HERE, "guardrail.json"), encoding="utf-8"))
    existing = [g for g in bedrock.list_guardrails()["guardrails"] if g["name"] == cfg["name"]]
    if existing:
        gid = existing[0]["id"]
        bedrock.update_guardrail(guardrailIdentifier=gid, **cfg)
        log(f"guardrail {gid} updated")
    else:
        gid = bedrock.create_guardrail(**cfg)["guardrailId"]
        log(f"guardrail {gid} created")
    for _ in range(30):
        if bedrock.get_guardrail(guardrailIdentifier=gid)["status"] == "READY":
            break
        time.sleep(2)
    ver = bedrock.create_guardrail_version(guardrailIdentifier=gid, description="refunddesk")["version"]
    arn = bedrock.get_guardrail(guardrailIdentifier=gid)["guardrailArn"]
    log(f"guardrail version {ver}")
    return arn, ver


def ensure_lambda(role_arn, name="refunddesk-refund-guard", src=("hook", "refund_guard.py"),
                  handler="refund_guard.lambda_handler"):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(os.path.join(ROOT, *src), src[-1])
    code = buf.getvalue()
    try:
        lam.get_function(FunctionName=name)
        lam.update_function_code(FunctionName=name, ZipFile=code)
        lam.get_waiter("function_updated_v2").wait(FunctionName=name)
        # 128 MB cold starts with boto3 ran out of memory/time (BUILD_LOG); 256 MB is still free-tier.
        lam.update_function_configuration(FunctionName=name, MemorySize=256, Timeout=15)
        lam.get_waiter("function_updated_v2").wait(FunctionName=name)
        log(f"lambda {name} code updated")
    except lam.exceptions.ResourceNotFoundException:
        for attempt in range(6):  # new IAM roles take a few seconds to propagate
            try:
                lam.create_function(FunctionName=name, Runtime="python3.12", Role=role_arn,
                                    Handler=handler, Code={"ZipFile": code},
                                    Timeout=15, MemorySize=256,
                                    Environment={"Variables": {"ORDERS_TABLE": spec.ORDERS_TABLE,
                                                               "ESCALATIONS_TABLE": spec.ESCALATIONS_TABLE}})
                break
            except ClientError as e:
                if "cannot be assumed" not in str(e) or attempt == 5:
                    raise
                log("waiting for hook role to propagate...")
                time.sleep(5)
        lam.get_waiter("function_active_v2").wait(FunctionName=name)
        log(f"lambda {name} created")
    return lam.get_function(FunctionName=name)["Configuration"]["FunctionArn"]


def harness_config(role_arn, guardrail_arn, guardrail_ver, hook_arn, hooks_on=True):
    return dict(
        executionRoleArn=role_arn,
        model={"bedrockModelConfig": {
            "modelId": spec.MODEL_ID, "maxTokens": spec.MAX_TOKENS, "temperature": 0.0,
            "apiFormat": "converse_stream",
            "additionalParams": {"guardrailConfig": {
                "guardrailIdentifier": guardrail_arn, "guardrailVersion": guardrail_ver, "trace": "enabled_full"}}}},
        systemPrompt=[{"text": spec.SYSTEM_PROMPT}],
        tools=spec.TOOLS,
        allowedTools=spec.ALLOWED_TOOLS,
        hooks=json.loads(render("hooks.json", HOOK_ARN=hook_arn)) if hooks_on else [],
        memory={"disabled": {}},
        maxIterations=spec.MAX_ITERATIONS,
        maxTokens=spec.MAX_TOKENS,
        timeoutSeconds=spec.TIMEOUT_SECONDS,
    )


def find_harness():
    for h in ac.list_harnesses().get("harnesses", []):
        if h.get("harnessName") == spec.HARNESS_NAME:
            return h["harnessId"]
    return None


def wait_ready(hid):
    for _ in range(90):
        h = ac.get_harness(harnessId=hid)["harness"]
        st = h["status"]
        if st == "READY":
            log(f"harness {hid} READY")
            return h
        if st.endswith("FAILED"):
            raise SystemExit(f"harness {hid} {st}: {json.dumps(h, default=str)[:2000]}")
        time.sleep(5)
    raise SystemExit("timed out waiting for harness READY")


def deploy_harness(cfg):
    hid = find_harness()
    if hid:
        upd = dict(cfg)
        upd["memory"] = {"optionalValue": cfg["memory"]}  # UpdateHarness wraps nullable fields
        ac.update_harness(harnessId=hid, **upd)
        log(f"harness {hid} updated (hooks={len(cfg['hooks'])})")
    else:
        for attempt in range(6):
            try:
                hid = ac.create_harness(harnessName=spec.HARNESS_NAME, **cfg)["harness"]["harnessId"]
                break
            except ClientError as e:
                if attempt == 5 or "AccessDenied" not in str(e) and "assume" not in str(e).lower():
                    raise
                log(f"retrying create-harness after IAM propagation: {e}")
                time.sleep(10)
        log(f"harness {hid} created")
    return wait_ready(hid)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--hooks", choices=["on", "off"])
    a = ap.parse_args()

    if a.hooks:  # toggle only
        o = json.load(open(OUT))
        cfg = harness_config(o["harness_role_arn"], o["guardrail_arn"], o["guardrail_version"], o["hook_arn"],
                             hooks_on=a.hooks == "on")
        deploy_harness(cfg)
        return

    ensure_table(spec.ORDERS_TABLE)
    ensure_table(spec.ESCALATIONS_TABLE)
    hook_role = ensure_role("refunddesk-hook-role", "iam/hook-trust.json", "iam/hook-policy.json")
    tools_role = ensure_role("refunddesk-tools-role", "iam/tools-trust.json", "iam/tools-policy.json")
    g_arn, g_ver = ensure_guardrail()
    hook_arn = ensure_lambda(hook_role)
    executor_arn = ensure_lambda(tools_role, "refunddesk-tool-executor", ("executor", "tool_executor.py"),
                                 "tool_executor.lambda_handler")
    harness_role = ensure_role("refunddesk-harness-role", "iam/harness-trust.json", "iam/harness-policy.json",
                               GUARDRAIL_ARN=g_arn, HOOK_ARN=hook_arn)
    time.sleep(10)  # IAM propagation for the execution role
    h = deploy_harness(harness_config(harness_role, g_arn, g_ver, hook_arn))
    out = {"harness_id": h["harnessId"], "harness_arn": h["arn"], "harness_role_arn": harness_role,
           "tools_role_arn": tools_role, "guardrail_arn": g_arn, "guardrail_version": g_ver, "hook_arn": hook_arn,
           "executor_arn": executor_arn}
    json.dump(out, open(OUT, "w"), indent=2)
    log(f"wrote {OUT}")


if __name__ == "__main__":
    main()
