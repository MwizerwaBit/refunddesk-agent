"""Delete ONLY the resources deploy.py creates. Run after the write-up and screenshots are done."""
import json, os, time
import boto3
import spec
R = spec.REGION
HERE = os.path.dirname(os.path.abspath(__file__))

def safe(label, fn):
    try:
        fn(); print(f"[cleanup] deleted {label}")
    except Exception as e:
        print(f"[cleanup] skip {label}: {str(e)[:160]}")

ac = boto3.client("bedrock-agentcore-control", region_name=R)
for h in ac.list_harnesses().get("harnesses", []):
    if h["harnessName"] == spec.HARNESS_NAME:
        safe(f"harness {h['harnessId']}", lambda: ac.delete_harness(harnessId=h["harnessId"]))
br = boto3.client("bedrock", region_name=R)
for g in br.list_guardrails()["guardrails"]:
    if g["name"] == "refunddesk-guardrail":
        safe(f"guardrail {g['id']}", lambda: br.delete_guardrail(guardrailIdentifier=g["id"]))
for fn in ("refunddesk-refund-guard", "refunddesk-tool-executor"):
    safe(f"lambda {fn}", lambda: boto3.client("lambda", region_name=R).delete_function(FunctionName=fn))
    safe(f"log group {fn}", lambda: boto3.client("logs", region_name=R).delete_log_group(
        logGroupName=f"/aws/lambda/{fn}"))
ddb = boto3.client("dynamodb", region_name=R)
for t in (spec.ORDERS_TABLE, spec.ESCALATIONS_TABLE):
    safe(f"table {t}", lambda: ddb.delete_table(TableName=t))
iam = boto3.client("iam")
time.sleep(5)
for role in ("refunddesk-harness-role", "refunddesk-tools-role", "refunddesk-hook-role"):
    safe(f"inline policy {role}", lambda: iam.delete_role_policy(RoleName=role, PolicyName=f"{role}-policy"))
    safe(f"role {role}", lambda: iam.delete_role(RoleName=role))
print("[cleanup] the refunddesk-budget AWS Budget is left in place on purpose (free).")
