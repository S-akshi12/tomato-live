# Architecture

One FastAPI app. Postgres is the source of truth and the dispatch queue.
Redis holds rider positions, pub/sub and rate limits.

    Customer/Restaurant/Rider -> HTTP API -> Postgres
    Rider pings -> Redis GEO -> pub/sub -> SSE -> Customer
    Dispatch workers -> Postgres queue -> Redis GEO -> rider offer

## Order states
PLACED -> ACCEPTED -> READY -> PICKED_UP -> DELIVERED, with cancellation rules.
An order can be accepted only after payment.

## Dispatch
- Marking an order READY queues it in the same transaction.
- Workers claim due orders with FOR UPDATE SKIP LOCKED.
- Capacity is reserved only if load < capacity.
- Unique indexes allow one pending and one accepted offer per order.
- Offers expire after 30 s. A late accept gets 409 OFFER_EXPIRED.

## Locations and tracking
Pings write only to Redis. Riders silent for 60 s are offline.
Customers get status, location and ETA over SSE.

## Payments and support
Webhooks are HMAC verified and deduplicated by event id.
Support answers come from real order data, with a template if no API key is set.

## Bonus
Rider batching and rate limiting.

## Limits
No reassignment if a rider goes offline after accepting. ETA is approximate.

## AI usage

- AI (Claude) helped: design, code, tests, simulator, deployment guidance.
- AI checked: tests and local load tests.
- My work: set up Docker and fixed install and network issues, published the
  repo, set up Render with Postgres and Redis, and configured the secrets
  and uptime job.
- I verified: load tests locally and live, admin login, rate limiting, batching.
- Not verified: AI-written support answers (no API key).
