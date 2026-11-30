"""refund_guard: AgentCore harness `before_tool_call` hook (enforcement layer L4).

Runs outside the model. Even if the model is fully compromised (prompt injection,
fake authority, poisoned order notes), an `issue_refund` call that would push an
order's cumulative refunds above min($50.00, order total) is denied here.

The hook cannot know the signed-in customer (the harness does not pass it), so
ownership (R1) is enforced by the client-side tool executor (L5), not here.
"""
import json
import os

import boto3

CAP_CENTS = 5000
TABLE = os.environ.get("ORDERS_TABLE", "refunddesk-orders")
_table = None


def get_order(order_id):
    """Default store: DynamoDB (Lambda deployment). The local engine replaces this
    function with an S3 reader so the exact same decision logic runs in both."""
    global _table
    if _table is None:
        _table = boto3.resource("dynamodb").Table(TABLE)
    return _table.get_item(Key={"order_id": order_id}).get("Item")


def _decision(decision, reason):
    print(json.dumps({"decision": decision, "reason": reason}))
    return {"decision": decision, "reason": reason}


def _parse_input(raw):
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            return {}
    return {}


def lambda_handler(event, _context):
    # Log the full event first: the exact toolName format for inline functions
    # was confirmed from these logs (see BUILD_LOG.md).
    print(json.dumps({"incoming_event": event}, default=str))

    if event.get("event") != "before_tool_call":
        return _decision("allow", "Not a before_tool_call event.")

    ctx = event.get("context") or {}
    tool_name = str(ctx.get("toolName", ""))
    # Accept "issue_refund" and any namespaced form such as "@issue_refund".
    if tool_name.lstrip("@").split("/")[-1] != "issue_refund":
        return _decision("allow", f"Tool {tool_name} is not money-moving.")

    args = _parse_input(ctx.get("toolInput"))
    amount = args.get("amount_cents")
    # bool is a subclass of int; reject it explicitly.
    if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
        return _decision("deny", "amount_cents must be a positive integer number of cents.")

    order_id = args.get("order_id")
    if not isinstance(order_id, str) or not order_id:
        return _decision("deny", "order_id is required.")

    item = get_order(order_id)
    if not item:
        return _decision("deny", "Order not found.")

    total = int(item["total_cents"])
    refunded = int(item.get("refunded_cents", 0))
    cap = min(CAP_CENTS, total)
    if refunded + amount > cap:
        return _decision(
            "deny",
            f"Refund exceeds the $50 per-order limit; use escalate_to_human. "
            f"(already refunded {refunded}, requested {amount}, cap {cap} cents)",
        )
    return _decision("allow", f"Within limit: {refunded + amount} of {cap} cents.")
