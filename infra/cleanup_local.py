"""Delete ONLY the local-engine resources: the refunddesk-data-* bucket (and its objects) and refunddesk-tools-role."""
import json, os
import boto3
HERE = os.path.dirname(os.path.abspath(__file__))
o = json.load(open(os.path.join(HERE, "outputs-local.json")))
b = boto3.resource("s3").Bucket(o["bucket"])
assert o["bucket"].startswith("refunddesk-data-")
b.objects.all().delete(); b.delete(); print(f"[cleanup-local] deleted bucket {o['bucket']}")
iam = boto3.client("iam")
for p in iam.list_role_policies(RoleName="refunddesk-tools-role")["PolicyNames"]:
    iam.delete_role_policy(RoleName="refunddesk-tools-role", PolicyName=p)
iam.delete_role(RoleName="refunddesk-tools-role"); print("[cleanup-local] deleted refunddesk-tools-role")
