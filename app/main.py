import asyncio
import hashlib
import hmac
import json
import time
from contextlib import asynccontextmanager
from decimal import Decimal

import asyncpg
from fastapi import Depends, FastAPI, Header, Request, Response
from fastapi.responses import StreamingResponse

from . import config, db, dispatch, errors, locations, orders, security, support
from .errors import APIError
from .schemas import Actors, Login, NewOrder, Point, Question, Register, StatusChange
from .security import new_id, require


@asynccontextmanager
async def lifespan(_):
    if len(config.JWT_SECRET) < 32 or not config.WEBHOOK_SECRET:
        raise RuntimeError("Set JWT_SECRET (32+ chars) and WEBHOOK_SECRET")
    await db.connect()
    if config.ADMIN_EMAIL and config.ADMIN_PASSWORD:
        await db.pool.execute(
            """INSERT INTO users(id, role, email, password) VALUES($1,'admin',$2,$3)
               ON CONFLICT (email) DO NOTHING""",
            new_id("adm"), config.ADMIN_EMAIL, security.hash_password(config.ADMIN_PASSWORD))
    tasks = dispatch.start()
    yield
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    await db.close()


app = FastAPI(title="Tomato Live", version="1.0", lifespan=lifespan)
errors.install(app)


@app.get("/health")
async def health():
    await db.pool.fetchval("SELECT 1")
    await db.redis.ping()
    return {"ok": True}


@app.post("/api/auth/register", status_code=201)
async def register(body: Register, request: Request):
    await security.rate_limit(f"auth:{request.client.host}", 30)
    user_id = new_id(body.role[:3])
    loc = body.location
    try:
        await db.pool.execute(
            "INSERT INTO users(id, role, email, password, lat, lng, capacity) VALUES($1,$2,$3,$4,$5,$6,$7)",
            user_id, body.role, body.email.lower(), security.hash_password(body.password),
            loc and loc.lat, loc and loc.lng, 2 if body.role == "rider" else 0)
    except asyncpg.UniqueViolationError:
        raise APIError(409, "EMAIL_TAKEN", "Email already registered")
    return {"id": user_id, "token": security.token(user_id, body.role)}


@app.post("/api/auth/login")
async def login(body: Login, request: Request):
    await security.rate_limit(f"auth:{request.client.host}", 30)
    u = await db.pool.fetchrow("SELECT * FROM users WHERE email=$1", body.email.lower())
    if not u or not security.check_password(body.password, u["password"]):
        raise APIError(401, "BAD_CREDENTIALS", "Wrong email or password")
    return {"id": u["id"], "token": security.token(u["id"], u["role"])}


if config.EVAL_MODE:
    @app.post("/api/eval/actors")
    async def actors(body: Actors):
        out = {}
        for role, count in (("rider", body.riders), ("restaurant", body.restaurants),
                            ("customer", body.customers)):
            cap = body.rider_capacity if role == "rider" else 0
            ids = [new_id(role[:3]) for _ in range(count)]
            await db.pool.executemany(
                "INSERT INTO users(id, role, lat, lng, capacity) VALUES($1,$2,$3,$4,$5)",
                [(i, role, body.near.lat, body.near.lng, cap) for i in ids])
            out[role + "s"] = [{"id": i, "token": security.token(i, role),
                                **({"capacity": cap} if role == "rider" else {})} for i in ids]
        return out


@app.post("/api/orders", status_code=201)
async def create_order(body: NewOrder, response: Response,
                       idempotency_key: str = Header(min_length=1, max_length=200),
                       user=Depends(require("customer"))):
    digest = hashlib.sha256(json.dumps(body.model_dump(), sort_keys=True).encode()).hexdigest()
    priced = sum(Decimal(str(i.price)) * i.qty for i in body.items)
    total = priced or Decimal(str(body.total or 0))
    if total <= 0:
        raise APIError(422, "VALIDATION_ERROR", "Provide priced items or a positive total")
    async with db.pool.acquire() as conn, conn.transaction():
        rest = await conn.fetchrow("SELECT * FROM users WHERE id=$1 AND role='restaurant'", body.restaurant_id)
        me = await conn.fetchrow("SELECT * FROM users WHERE id=$1", user["sub"])
        if not rest or rest["lat"] is None:
            raise APIError(422, "VALIDATION_ERROR", "Unknown restaurant or restaurant has no location")
        drop = body.delivery_location or (Point(lat=me["lat"], lng=me["lng"]) if me["lat"] is not None else None)
        if not drop:
            raise APIError(422, "VALIDATION_ERROR", "delivery_location is required")
        order_id = await conn.fetchval(
            """INSERT INTO orders(id, customer_id, restaurant_id, total, items, pickup_lat, pickup_lng,
                 drop_lat, drop_lng, idem_key, request_hash)
               VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)
               ON CONFLICT (customer_id, idem_key) DO NOTHING RETURNING id""",
            new_id("ord"), user["sub"], rest["id"], total,
            json.dumps([i.model_dump() for i in body.items]), rest["lat"], rest["lng"],
            drop.lat, drop.lng, idempotency_key, digest)
        if order_id:
            await db.log(conn, order_id, "PLACED")
            order = await orders.fetch(order_id, conn)
        else:
            order = await conn.fetchrow("SELECT * FROM orders WHERE customer_id=$1 AND idem_key=$2",
                                        user["sub"], idempotency_key)
            if order["request_hash"] != digest:
                raise APIError(409, "IDEMPOTENCY_CONFLICT", "Key already used with a different request")
            response.headers["Idempotent-Replay"] = "true"
    return await orders.view(order)


@app.get("/api/orders/{order_id}")
async def get_order(order_id: str, user=Depends(require())):
    order = await orders.fetch(order_id)
    orders.check_access(order, user)
    return await orders.view(order)


@app.post("/api/orders/{order_id}/status")
async def set_status(order_id: str, body: StatusChange, user=Depends(require())):
    await orders.transition(order_id, body.status, user)
    return await orders.view(await orders.fetch(order_id))


def own_rider(rider_id: str, user=Depends(require("rider"))):
    if user["sub"] != rider_id:
        raise APIError(403, "FORBIDDEN", "You can only act as yourself")
    return rider_id


@app.post("/api/riders/{rider_id}/location", status_code=202)
async def rider_location(body: Point, rider_id: str = Depends(own_rider)):
    await locations.ping(rider_id, body.lat, body.lng)
    return {"ok": True}


@app.get("/api/riders/{rider_id}/offers")
async def rider_offers(rider_id: str = Depends(own_rider)):
    rows = await db.pool.fetch(
        """SELECT id AS offer_id, order_id, expires_at FROM offers
           WHERE rider_id=$1 AND status='pending' AND expires_at > clock_timestamp()
           ORDER BY created_at""", rider_id)
    return {"offers": [{**dict(r), "expires_at": r["expires_at"].isoformat()} for r in rows]}


@app.post("/api/riders/{rider_id}/offers/{offer_id}/accept")
async def accept_offer(offer_id: str, rider_id: str = Depends(own_rider)):
    order_id = await dispatch.accept(offer_id, rider_id)
    return {"offer_id": offer_id, "order_id": order_id, "status": "accepted"}


def sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


@app.get("/api/orders/{order_id}/track")
async def track(order_id: str, user=Depends(security.stream_user)):
    orders.check_access(await orders.fetch(order_id), user)

    async def stream():
        pubsub = db.redis.pubsub()
        try:
            await pubsub.subscribe(f"order:{order_id}")  # subscribe before reading: no gap
            order = await orders.fetch(order_id)
            rider = None
            yield sse("status", await orders.view(order))
            last_beat = time.monotonic()
            while order["status"] not in ("DELIVERED", "CANCELLED"):
                if order["rider_id"] and rider != order["rider_id"]:
                    rider = order["rider_id"]
                    await pubsub.subscribe(f"rider:{rider}")
                msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                if msg and msg["channel"].startswith("order:"):
                    order = await orders.fetch(order_id)
                    yield sse("status", await orders.view(order))
                elif msg:
                    p = json.loads(msg["data"])
                    eta = await orders.eta_seconds(order, (p["lat"], p["lng"]))
                    yield sse("location", {"order_id": order_id, "rider_id": rider, "lat": p["lat"],
                                           "lng": p["lng"], "eta_seconds": eta, "at": p["at"]})
                if time.monotonic() - last_beat > 15:
                    last_beat = time.monotonic()
                    yield ": keep-alive\n\n"
        finally:
            await pubsub.aclose()

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


def verify_signature(raw: bytes, header: str):
    try:
        parts = dict(p.strip().split("=", 1) for p in header.split(","))
        ts, given = parts["t"], parts["v1"]
        age = abs(time.time() - int(ts))
    except (ValueError, KeyError):
        raise APIError(400, "BAD_SIGNATURE", "Malformed X-Signature")
    expected = hmac.new(config.WEBHOOK_SECRET.encode(), ts.encode() + b"." + raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected.encode(), given.encode()):
        raise APIError(401, "BAD_SIGNATURE", "Signature mismatch")
    if age > 300:
        raise APIError(401, "STALE_SIGNATURE", "Timestamp outside 5 minute tolerance")


@app.post("/api/payments/webhook")
async def webhook(request: Request, x_signature: str = Header("")):
    raw = await request.body()
    verify_signature(raw, x_signature)
    try:
        event = json.loads(raw)
        event_id, kind = str(event["id"]), event["type"]
        order_id = str(event["data"]["order_id"])
        amount = Decimal(str(event["data"]["amount"]))
    except (ValueError, KeyError, TypeError, ArithmeticError):
        raise APIError(422, "VALIDATION_ERROR", "Malformed event")
    if kind != "payment.succeeded":
        return {"status": "ignored"}
    async with db.pool.acquire() as conn, conn.transaction():
        # the insert and its effect commit together, so a failed attempt can be retried
        if not await conn.fetchval(
                "INSERT INTO webhook_events(id) VALUES($1) ON CONFLICT DO NOTHING RETURNING id", event_id):
            return {"status": "duplicate"}
        order = await orders.fetch(order_id, conn, lock=True)
        if amount != order["total"]:
            raise APIError(422, "AMOUNT_MISMATCH", "Amount does not match order total")
        if order["paid_at"]:
            return {"status": "duplicate"}
        await conn.execute(
            "UPDATE orders SET paid_at=now(), refund_required=(status='CANCELLED') WHERE id=$1", order_id)
        await db.log(conn, order_id, "PAID")
    await orders.publish(order_id)
    return {"status": "processed"}


@app.post("/api/support/ask")
async def ask(body: Question, user=Depends(require("customer", "admin"))):
    await security.rate_limit(f"support:{user['sub']}", 20)
    if body.order_id:
        order = await orders.fetch(body.order_id)
        orders.check_access(order, user)
    else:
        order = await db.pool.fetchrow(
            """SELECT * FROM orders WHERE customer_id=$1
               ORDER BY (status IN ('DELIVERED','CANCELLED')), created_at DESC LIMIT 1""", user["sub"])
        if not order:
            return {"answer": "I could not find any orders on your account.", "source": "template", "facts": None}
    text, source, f = await support.answer(body.question, order)
    return {"answer": text, "source": source, "facts": f}


@app.get("/api/ops/delays")
async def delays(user=Depends(require("admin"))):
    rows = await db.pool.fetch(
        "SELECT * FROM orders WHERE status NOT IN ('DELIVERED','CANCELLED') ORDER BY created_at LIMIT 200")
    late = [f for f in [await support.facts(o) for o in rows] if f["delay_reasons"]]
    counts = {}
    for f in late:
        for r in f["delay_reasons"]:
            counts[r] = counts.get(r, 0) + 1
    return {"counts": counts, "orders": [{k: f[k] for k in ("order_id", "status", "delay_reasons")} for f in late]}
