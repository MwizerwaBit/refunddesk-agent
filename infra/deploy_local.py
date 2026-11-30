"""Deploy the LOCAL-ENGINE fallback: one private S3 bucket + the scoped tools role.

Used because the project's managed SCP denies Lambda, DynamoDB, Bedrock Guardrails and
AgentCore (see BUILD_LOG.md). Same resource prefix; no always-on compute; ~$0 cost.
  python infra/deploy_local.py         # create bucket + role, seed orders
"""
import json, os, time
import boto3
import spec

HERE = os.path.dirname(os.path.abspath(__file__))
R = spec.REGION
ACCOUNT = boto3.client("sts").get_caller_identity()["Account"]
BUCKET = f"refunddesk-data-{ACCOUNT}-{R}"
OUT = os.path.join(HERE, "outputs-local.json")


def render(path, **v):
    t = open(os.path.join(HERE, path), encoding="utf-8").read()
    for k, val in {"ACCOUNT_ID": ACCOUNT, "REGION": R, **v}.items():
        t = t.replace("${" + k + "}", val)
    return t


def main():
    s3 = boto3.client("s3", region_name=R)
    try:
        s3.create_bucket(Bucket=BUCKET)  # us-east-1: no LocationConstraint
        print(f"[deploy-local] bucket {BUCKET} created")
    except s3.exceptions.BucketAlreadyOwnedByYou:
        print(f"[deploy-local] bucket {BUCKET} exists")
    s3.put_public_access_block(Bucket=BUCKET, PublicAccessBlockConfiguration={
        "BlockPublicAcls": True, "IgnorePublicAcls": True, "BlockPublicPolicy": True, "RestrictPublicBuckets": True})
    s3.put_bucket_encryption(Bucket=BUCKET, ServerSideEncryptionConfiguration={
        "Rules": [{"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]})

    iam = boto3.client("iam")
    name = "refunddesk-tools-role"
    try:
        arn = iam.create_role(RoleName=name, AssumeRolePolicyDocument=render("iam/tools-trust.json"),
                              Description="Refund Desk tool executor (L6)")["Role"]["Arn"]
        print(f"[deploy-local] role {name} created")
        time.sleep(10)
    except iam.exceptions.EntityAlreadyExistsException:
        arn = iam.get_role(RoleName=name)["Role"]["Arn"]
        print(f"[deploy-local] role {name} exists")
    iam.put_role_policy(RoleName=name, PolicyName=f"{name}-s3-policy",
                        PolicyDocument=render("iam/tools-policy-s3.json", BUCKET=BUCKET))
    json.dump({"engine": "local", "bucket": BUCKET, "tools_role_arn": arn, "model_id": spec.MODEL_ID},
              open(OUT, "w"), indent=2)
    print(f"[deploy-local] wrote {OUT}")


if __name__ == "__main__":
    main()
