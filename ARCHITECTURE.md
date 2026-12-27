# Architecture

One FastAPI deployable. Postgres is the source of truth and the dispatch queue.
Redis holds rider positions, pub/sub and rate limits.

    Client -> HTTP API -> Postgres (orders, offers, history)
    Riders -> location ping -> Redis GEO -> pub/sub -> SSE -> Customer
    Dispatch workers -> claim due orders in Postgres -> query Redis GEO -> offer

## Dispatch
- Marking an order READY sets dispatch_at in the same transaction.
- Workers claim due orders with FOR UPDATE SKIP LOCKED.
- Capacity is reserved with a conditional update (load < capacity).
- Unique indexes allow one pending and one accepted offer per order.
- Offers expire after 30 s. A late accept gets 409 OFFER_EXPIRED.

## Locations
Pings write only to Redis. Riders silent for 60 s are treated as offline.

## Payments and support
Webhooks are HMAC verified and deduplicated by event id.
Support answers use real order data; without an API key a template is used.

## Limits
No reassignment if a rider goes offline after accepting. ETA is a rough estimate.
One SSE viewer uses one Redis connection.

Built with AI assistance (Claude).
