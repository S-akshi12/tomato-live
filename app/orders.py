"""Order state machine, views, ETA and event publishing."""
import json
from datetime import datetime, timezone

from . import config, db, locations
from .errors import APIError

# target -> {allowed current state -> roles allowed to make that move}
TRANSITIONS = {
    "ACCEPTED": {"PLACED": {"restaurant", "admin"}},
    "READY": {"ACCEPTED": {"restaurant", "admin"}},
    "PICKED_UP": {"READY": {"rider", "admin"}},
    "DELIVERED": {"PICKED_UP": {"rider", "admin"}},
    "CANCELLED": {"PLACED": {"customer", "restaurant", "admin"},
                  "ACCEPTED": {"restaurant", "admin"},
                  "READY": {"admin"}},
}


def check_access(order, user):
    owner = {"customer": order["customer_id"], "restaurant": order["restaurant_id"],
             "rider": order["rider_id"]}.get(user["role"])
    if user["role"] != "admin" and owner != user["sub"]:
        raise APIError(404, "NOT_FOUND", "Order not found")


async def fetch(order_id: str, conn=None, lock=False):
    row = await (conn or db.pool).fetchrow(
        "SELECT * FROM orders WHERE id=$1" + (" FOR UPDATE" if lock else ""), order_id)
    if not row:
        raise APIError(404, "NOT_FOUND", "Order not found")
    return row


async def release_rider(conn, order):
    """Free the capacity slot held by this order (assigned rider or pending offer)."""
    pending = await conn.fetchval(
        "UPDATE offers SET status='cancelled' WHERE order_id=$1 AND status='pending' RETURNING rider_id",
        order["id"])
    rider = order["rider_id"] or pending
    if rider:
        await conn.execute("UPDATE users SET load=load-1 WHERE id=$1", rider)


async def transition(order_id: str, target: str, user: dict):
    async with db.pool.acquire() as conn, conn.transaction():
        order = await fetch(order_id, conn, lock=True)
        check_access(order, user)
        allowed = TRANSITIONS.get(target, {}).get(order["status"])
        if allowed is None:
            raise APIError(409, "ILLEGAL_TRANSITION", f"Cannot move from {order['status']} to {target}")
        if user["role"] not in allowed:
            raise APIError(403, "FORBIDDEN", f"Role {user['role']} cannot move this order to {target}")
        if target == "ACCEPTED" and not order["paid_at"]:
            raise APIError(409, "PAYMENT_REQUIRED", "Order is not paid yet")
        if target == "PICKED_UP" and not order["rider_id"]:
            raise APIError(409, "NO_RIDER", "No rider is assigned yet")
        if target in ("DELIVERED", "CANCELLED"):
            await release_rider(conn, order)
        await conn.execute(
            """UPDATE orders SET status=$2,
                 dispatch_at = CASE WHEN $2='READY' THEN now() END,
                 refund_required = refund_required OR ($2='CANCELLED' AND paid_at IS NOT NULL)
               WHERE id=$1""", order_id, target)
        await db.log(conn, order_id, target)
    await publish(order_id)


async def publish(order_id: str):
    await db.redis.publish(f"order:{order_id}", "changed")


async def eta_seconds(order, rider_pos=None) -> int | None:
    if order["status"] in ("DELIVERED", "CANCELLED"):
        return None
    pickup = (order["pickup_lat"], order["pickup_lng"])
    drop = (order["drop_lat"], order["drop_lng"])
    travel = lambda a, b: locations.distance_m(a, b) * 1.3 / config.RIDER_SPEED_MPS  # road factor
    if rider_pos is None and order["rider_id"]:
        rider_pos = await locations.position(order["rider_id"])
    if order["status"] == "PICKED_UP":
        return round(travel(rider_pos or pickup, drop))
    ready = await db.pool.fetchval("SELECT 1 FROM history WHERE order_id=$1 AND event='READY'", order["id"])
    elapsed = (datetime.now(timezone.utc) - order["created_at"]).total_seconds()
    prep_left = 0 if ready else max(config.PREP_S - elapsed, 60)
    to_restaurant = travel(rider_pos, pickup) if rider_pos else 300
    return round(max(prep_left, to_restaurant) + travel(pickup, drop))


async def view(order) -> dict:
    pos = await locations.position(order["rider_id"]) if order["rider_id"] else None
    return {
        "id": order["id"], "status": order["status"], "total": float(order["total"]),
        "items": json.loads(order["items"]), "customer_id": order["customer_id"],
        "restaurant_id": order["restaurant_id"], "rider_id": order["rider_id"],
        "payment_status": "paid" if order["paid_at"] else "pending",
        "refund_required": order["refund_required"],
        "delivery_location": {"lat": order["drop_lat"], "lng": order["drop_lng"]},
        "rider_location": {"lat": pos[0], "lng": pos[1]} if pos else None,
        "eta_seconds": await eta_seconds(order, pos),
        "created_at": order["created_at"].isoformat(),
    }
