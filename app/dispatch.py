"""Dispatch worker. The queue is the orders table itself (dispatch_at), claimed with
FOR UPDATE SKIP LOCKED, so enqueueing is atomic with the READY transition.
Lock order everywhere: order row first, then rider row."""
import asyncio
import logging

from . import config, db, locations, orders
from .errors import APIError
from .security import new_id

log = logging.getLogger("dispatch")


async def claim_and_expire() -> str | None:
    """Claim one due order and expire its stale offer. Returns an id that needs a new offer."""
    async with db.pool.acquire() as conn, conn.transaction():
        order_id = await conn.fetchval(
            """SELECT id FROM orders WHERE status='READY' AND rider_id IS NULL
               AND dispatch_at <= clock_timestamp()
               ORDER BY dispatch_at LIMIT 1 FOR UPDATE SKIP LOCKED""")
        if not order_id:
            return None
        expired = await conn.fetchval(
            """UPDATE offers SET status='expired' WHERE order_id=$1 AND status='pending'
               AND expires_at <= clock_timestamp() RETURNING rider_id""", order_id)
        if expired:
            await conn.execute("UPDATE users SET load=load-1 WHERE id=$1", expired)
            await db.log(conn, order_id, "OFFER_EXPIRED")
        # short lease: if this process dies now, the order becomes due again
        await conn.execute("UPDATE orders SET dispatch_at=clock_timestamp()+interval '3 seconds' WHERE id=$1",
                           order_id)
    return order_id


async def make_offer(order_id: str):
    async with db.pool.acquire() as conn, conn.transaction():
        order = await orders.fetch(order_id, conn, lock=True)
        if order["status"] != "READY" or order["rider_id"]:
            return
        pending = await conn.fetchval(
            "SELECT expires_at FROM offers WHERE order_id=$1 AND status='pending'", order_id)
        if pending:
            await conn.execute("UPDATE orders SET dispatch_at=$2 WHERE id=$1", order_id, pending)
            return
        near = await locations.nearest(order["pickup_lat"], order["pickup_lng"])
        tried = {r["rider_id"] for r in await conn.fetch(
            "SELECT rider_id FROM offers WHERE order_id=$1", order_id)}
        # riders not yet tried go first; earlier ones get another turn only after them
        candidates = sorted(near, key=lambda c: c[0] in tried)
        if config.BATCHING and candidates:
            candidates = await prefer_batch(conn, order, candidates)
        for rider_id, _ in candidates:
            # atomic capacity reservation: no row is updated if the rider is full
            if await conn.fetchval(
                    "UPDATE users SET load=load+1 WHERE id=$1 AND role='rider' AND load<capacity RETURNING id",
                    rider_id):
                expires = await conn.fetchval(
                    """INSERT INTO offers(id, order_id, rider_id, expires_at)
                       VALUES($1,$2,$3, clock_timestamp() + make_interval(secs => $4))
                       RETURNING expires_at""", new_id("off"), order_id, rider_id, config.OFFER_TTL_S)
                await conn.execute("UPDATE orders SET dispatch_at=$2 WHERE id=$1", order_id, expires)
                await db.log(conn, order_id, "OFFERED")
                return
        await conn.execute("UPDATE orders SET dispatch_at=clock_timestamp()+interval '2 seconds' WHERE id=$1",
                           order_id)


async def prefer_batch(conn, order, candidates):
    """Put first a rider already collecting from this restaurant for a nearby drop."""
    limit = candidates[0][1] + config.BATCH_SLACK_M
    rows = await conn.fetch(
        """SELECT rider_id, drop_lat, drop_lng FROM orders
           WHERE restaurant_id=$1 AND status='READY' AND rider_id IS NOT NULL""",
        order["restaurant_id"])
    drop = (order["drop_lat"], order["drop_lng"])
    batchable = {r["rider_id"] for r in rows
                 if locations.distance_m(drop, (r["drop_lat"], r["drop_lng"])) <= 2000}
    return sorted(candidates, key=lambda c: not (c[0] in batchable and c[1] <= limit))


async def accept(offer_id: str, rider_id: str) -> str:
    async with db.pool.acquire() as conn, conn.transaction():
        offer = await conn.fetchrow("SELECT * FROM offers WHERE id=$1 AND rider_id=$2", offer_id, rider_id)
        if not offer:
            raise APIError(404, "NOT_FOUND", "Offer not found")
        order = await orders.fetch(offer["order_id"], conn, lock=True)
        status = await conn.fetchval("SELECT status FROM offers WHERE id=$1", offer_id)
        if status == "accepted":
            return order["id"]  # retried request
        won = order["status"] == "READY" and await conn.fetchval(
            """UPDATE offers SET status='accepted' WHERE id=$1 AND status='pending'
               AND expires_at > clock_timestamp() RETURNING id""", offer_id)
        if not won:
            raise APIError(409, "OFFER_EXPIRED", "Offer expired or is no longer available")
        await conn.execute("UPDATE orders SET rider_id=$2, dispatch_at=NULL WHERE id=$1", order["id"], rider_id)
        await db.log(conn, order["id"], "ASSIGNED")
    await orders.publish(order["id"])
    return order["id"]


async def worker():
    while True:
        try:
            order_id = await claim_and_expire()
            if order_id:
                await make_offer(order_id)
            else:
                await asyncio.sleep(0.2)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("dispatch failed")
            await asyncio.sleep(1)


async def sweeper():
    while True:
        try:
            await locations.sweep_offline()
        except Exception:
            log.exception("sweep failed")
        await asyncio.sleep(5)


def start() -> list[asyncio.Task]:
    return [asyncio.create_task(worker()) for _ in range(config.WORKERS)] + [asyncio.create_task(sweeper())]
