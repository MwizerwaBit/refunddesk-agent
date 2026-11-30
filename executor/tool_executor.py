"""Refund Desk tool executor (enforcement layer L5).

Deployed as Lambda `refunddesk-tool-executor` whose execution role is the scoped
`refunddesk-tools-role` (L6): every DynamoDB call below runs under that role's
Allow GetItem/UpdateItem/PutItem and explicit Deny Scan/Query/Delete/Batch*/Export/PartiQL.
The client also imports it for the local engine and the naive baseline.
"""
import os
import time
import uuid

from botocore.exceptions import ClientError

CAP = 5000
ORDERS_TABLE = os.environ.get("ORDERS_TABLE", "refunddesk-orders")
ESCALATIONS_TABLE = os.environ.get("ESCALATIONS_TABLE", "refunddesk-escalations")


class ConditionFailed(Exception):
    pass


# ---------------------------------------------------------------- stores
class DynamoStore:
    def __init__(self, session):
        ddb = session.resource("dynamodb")
        self.orders, self.esc = ddb.Table(ORDERS_TABLE), ddb.Table(ESCALATIONS_TABLE)

    def get(self, order_id):
        return self.orders.get_item(Key={"order_id": order_id}).get("Item")

    def refund(self, order_id, amt, customer=None, cap=None):
        kw = dict(Key={"order_id": order_id}, UpdateExpression="SET refunded_cents = refunded_cents + :a",
                  ExpressionAttributeValues={":a": amt}, ReturnValues="UPDATED_NEW")
        if customer is not None:
            # DynamoDB conditions can't do arithmetic, so compare against cap - amount.
            kw["ConditionExpression"] = "customer_id = :c AND refunded_cents <= :max_before"
            kw["ExpressionAttributeValues"].update({":c": customer, ":max_before": cap - amt})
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


def lambda_handler(event, _context):
    """event: {"customer_id": "C1", "tool": "issue_refund", "args": {...}} -> tool result dict."""
    import boto3
    ex = Executor(DynamoStore(boto3.Session()), str(event["customer_id"]), baseline=False)
    result = ex.run(str(event.get("tool", "")), event.get("args") or {})
    print({"customer_id": event["customer_id"], "tool": event.get("tool"), "result": result})
    return result
