"""Grounded order support. Facts and delay reasons come from code; the model only words
them, through a tool call, and its answer is checked against the facts."""
import json
import re
from datetime import datetime, timezone

import httpx

from . import config, db, locations, orders


async def facts(order) -> dict:
    rows = await db.pool.fetch("SELECT event, at FROM history WHERE order_id=$1 ORDER BY seq", order["id"])
    first = {}
    for r in rows:
        first.setdefault(r["event"], r["at"])
    now = datetime.now(timezone.utc)

    def minutes(start, end):
        if start not in first:
            return 0
        return (first.get(end, now) - first[start]).total_seconds() / 60

    status, reasons = order["status"], []
    if status not in ("DELIVERED", "CANCELLED"):
        if not order["paid_at"] and minutes("PLACED", "PAID") > 5:
            reasons.append("AWAITING_PAYMENT")
        if minutes("PAID", "ACCEPTED") > 5:
            reasons.append("RESTAURANT_SLOW_TO_ACCEPT")
        if minutes("ACCEPTED", "READY") > 20:
            reasons.append("KITCHEN_DELAY")
        if status == "READY" and not order["rider_id"] and minutes("READY", "ASSIGNED") > 2:
            reasons.append("RIDERS_NOT_RESPONDING" if "OFFER_EXPIRED" in first else "NO_RIDER_AVAILABLE")
        if order["rider_id"] and not await locations.position(order["rider_id"]):
            reasons.append("RIDER_OFFLINE")
        if status == "READY" and order["rider_id"] and minutes("ASSIGNED", "PICKED_UP") > 15:
            reasons.append("PICKUP_DELAY")
        if minutes("PICKED_UP", "DELIVERED") > 30:
            reasons.append("DELIVERY_DELAY")
    return {"order_id": order["id"], "status": status, "paid": bool(order["paid_at"]),
            "rider_assigned": bool(order["rider_id"]), "eta_seconds": await orders.eta_seconds(order),
            "delay_reasons": reasons,
            "timeline": [{"event": r["event"], "at": r["at"].isoformat()} for r in rows]}


PHRASES = {
    "AWAITING_PAYMENT": "we have not received your payment yet",
    "RESTAURANT_SLOW_TO_ACCEPT": "the restaurant was slow to accept",
    "KITCHEN_DELAY": "the kitchen is taking longer than usual",
    "NO_RIDER_AVAILABLE": "no rider nearby is free yet",
    "RIDERS_NOT_RESPONDING": "nearby riders have not accepted yet",
    "RIDER_OFFLINE": "we have lost the rider's location signal",
    "PICKUP_DELAY": "pickup is taking longer than usual",
    "DELIVERY_DELAY": "the ride to you is taking longer than usual",
}


def template(f: dict) -> str:
    text = f"Order {f['order_id']} is currently {f['status']}."
    if f["delay_reasons"]:
        text += " It is delayed because " + " and ".join(PHRASES[r] for r in f["delay_reasons"]) + "."
    elif f["status"] not in ("DELIVERED", "CANCELLED"):
        text += " Our records show no specific delay."
    if f["eta_seconds"] is not None:
        text += f" Estimated arrival in about {max(1, round(f['eta_seconds'] / 60))} minutes."
    return text


def grounded(answer: str, f: dict) -> bool:
    """Strict on purpose: any doubt falls back to the template."""
    statuses = set(re.findall(r"\b(PLACED|ACCEPTED|READY|PICKED_UP|DELIVERED|CANCELLED)\b", answer))
    if statuses != {f["status"]}:
        return False
    rest = answer.replace(f["status"], "").lower()
    return not re.search(r"delivered|picked up|on (its|the) way|cancel|refund", rest)


async def answer(question: str, order) -> tuple[str, str, dict]:
    f = await facts(order)
    if not config.ANTHROPIC_API_KEY:
        return template(f), "template", f
    tool = {"name": "get_order_status", "description": "Read the real record of the customer's order.",
            "input_schema": {"type": "object", "properties": {}}}
    body = {"model": config.SUPPORT_MODEL, "max_tokens": 1000, "tools": [tool],
            "system": ("You are Tomato's support agent. Call get_order_status, then answer in 2-3 sentences "
                       "using only its result. Write the status exactly as given, in capitals, and name no "
                       "other status. Never guess causes that are not in delay_reasons."),
            "messages": [{"role": "user", "content": question}]}
    headers = {"x-api-key": config.ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01"}
    try:
        async with httpx.AsyncClient(timeout=15, headers=headers) as client:
            async def call(extra=None):
                r = await client.post("https://api.anthropic.com/v1/messages", json={**body, **(extra or {})})
                r.raise_for_status()
                return r.json()["content"]

            content = await call({"tool_choice": {"type": "tool", "name": "get_order_status"}})
            use = next(b for b in content if b["type"] == "tool_use")
            body["messages"] += [
                {"role": "assistant", "content": content},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": use["id"],
                                              "content": json.dumps(f)}]}]
            text = "".join(b.get("text", "") for b in await call()).strip()
        if grounded(text, f):
            return text, "model", f
    except (httpx.HTTPError, StopIteration, KeyError, ValueError):
        pass
    return template(f), "template", f
