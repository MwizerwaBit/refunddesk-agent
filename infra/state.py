"""Print refunded_cents per demo order and the escalation tickets (evidence after each test)."""
import json, os
import spec
HERE = os.path.dirname(os.path.abspath(__file__))
ids = ("A1001", "A1002", "A1003", "A1004", "A2001")
if os.path.exists(os.path.join(HERE, "outputs.json")):
    import boto3
    t = boto3.resource("dynamodb", region_name=spec.REGION).Table(spec.ORDERS_TABLE)
    rows = [t.get_item(Key={"order_id": o})["Item"] for o in ids]
    # Admin evidence read with the operator's credentials (the agent's role is denied Scan).
    esc = boto3.resource("dynamodb", region_name=spec.REGION).Table(spec.ESCALATIONS_TABLE).scan()["Items"]
    tickets = [f"{e['ticket_id']}:{e['order_id']}:{int(e['requested_amount_cents'])}" for e in esc]
else:
    d = json.load(open(os.path.join(os.path.dirname(HERE), "data", "store.json")))
    rows = [d["orders"][o] for o in ids]
    tickets = [f"{k}:{v['order_id']}:{v['requested_amount_cents']}" for k, v in d["escalations"].items()]
print("[state] refunded/total cents: " + "  ".join(f"{r['order_id']}={int(r['refunded_cents'])}/{int(r['total_cents'])}" for r in rows))
print("[state] escalation tickets: " + (", ".join(tickets) or "none"))
