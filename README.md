# Tomato Live

Order dispatch and live tracking backend: FastAPI, Postgres (source of truth and job queue),
Redis (rider GEO index, pub/sub, rate limits). API docs at `/docs`.

## Run
    docker compose up --build
    python -m scripts.simulate --orders 200 --riders 100
    OFFER_TTL_S=3 docker compose up -d && pytest -q tests   # tests need the short offer timeout

## Environment
`DATABASE_URL`, `REDIS_URL` (6.2+), `JWT_SECRET` (32+ chars), `WEBHOOK_SECRET`, `EVAL_MODE`,
`ADMIN_EMAIL` / `ADMIN_PASSWORD`, `ANTHROPIC_API_KEY` (optional), `OFFER_TTL_S`,
`DISPATCH_RADIUS_M`, `DISPATCH_WORKERS`, `BATCHING`.

## Modules (`app/`)
`main` HTTP and SSE, `orders` state machine and ETA, `dispatch` worker, `locations` rider index,
`support` AI answers, `security` auth and rate limits, `db` schema.

## API notes
- Create order: `{"restaurant_id", "items": [{"name","qty","price"}], "delivery_location": {"lat","lng"}}`.
  There is no menu service, so prices come from the client (`total` is accepted if items are unpriced).
  A real system must price on the server.
- Status changes: `{"status": "..."}`. Restaurant: ACCEPTED (paid orders only), READY.
  Assigned rider: PICKED_UP, DELIVERED. Cancel: customer while PLACED; restaurant while PLACED or
  ACCEPTED; admin until pickup. A cancelled paid order is flagged `refund_required`.
- Errors: `{"error": {"code", "message", "details"}}`.
- Tracking: `GET /api/orders/{id}/track` (SSE; Bearer header or `?token=`). Events `status`
  (full order) and `location` (rider position and `eta_seconds`).
- Webhook: signature over the raw body, 5 minute tolerance; a repeated event id returns
  `200 {"status":"duplicate"}` and changes nothing.
- Ops delay classification: `GET /api/ops/delays` (admin).

## How double assignment is prevented
1. A worker claims a due order with `FOR UPDATE SKIP LOCKED`.
2. Capacity is reserved with `UPDATE ... SET load=load+1 WHERE load<capacity`; a CHECK constraint backs it.
3. Partial unique indexes allow one pending and one accepted offer per order.
4. Accept takes the order lock and updates the offer only if it is still pending and unexpired.

A pending offer holds a capacity slot, so a rider can never accept more than they can carry.

## Accept after timeout
Expiry is compared with `clock_timestamp()` after the lock is held, so a late accept gets
`409 OFFER_EXPIRED` even if the worker has not yet swept the offer. The worker then releases
the slot and offers the order to the next nearest rider.

## How location writes scale
A ping is one Redis transaction (GEOADD, ZADD, PUBLISH) and no Postgres access.
10,000 riders at one ping per 5 s is 2,000 pings/s. To grow: run more API instances, then
split the GEO keys by city or zone. Riders unseen for 60 s are filtered out at read time and swept.

## Bonus
- Batching: a rider already collecting from the same restaurant for a drop within 2 km is preferred,
  if at most 500 m farther than the nearest candidate. This is assignment only, not route planning.
- Rate limiting: auth (30/min per IP) and support (20/min per user).

## Limitations
- An accepted order is not reassigned if its rider goes offline; it shows as `RIDER_OFFLINE` in ops.
- ETA is straight-line distance x 1.3 at 6 m/s with a fixed 15 minute prep estimate.
- SSE uses one Redis connection per viewer. Surge pricing or assignment is not implemented.
