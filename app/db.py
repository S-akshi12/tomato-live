import asyncpg
import redis.asyncio as aioredis

from . import config

pool: asyncpg.Pool = None
redis: aioredis.Redis = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id text PRIMARY KEY, role text NOT NULL, email text UNIQUE, password text,
  lat double precision, lng double precision,
  capacity int NOT NULL DEFAULT 0, load int NOT NULL DEFAULT 0,
  CHECK (load >= 0 AND load <= capacity));
CREATE TABLE IF NOT EXISTS orders(
  id text PRIMARY KEY, customer_id text NOT NULL REFERENCES users,
  restaurant_id text NOT NULL REFERENCES users, rider_id text REFERENCES users,
  status text NOT NULL DEFAULT 'PLACED', total numeric(12,2) NOT NULL, items jsonb NOT NULL,
  pickup_lat double precision, pickup_lng double precision,
  drop_lat double precision, drop_lng double precision,
  idem_key text NOT NULL, request_hash text NOT NULL,
  paid_at timestamptz, refund_required boolean NOT NULL DEFAULT false,
  dispatch_at timestamptz, created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (customer_id, idem_key));
CREATE INDEX IF NOT EXISTS orders_due ON orders(dispatch_at)
  WHERE status='READY' AND rider_id IS NULL;
CREATE INDEX IF NOT EXISTS orders_rider ON orders(rider_id);
CREATE TABLE IF NOT EXISTS offers(
  id text PRIMARY KEY, order_id text NOT NULL REFERENCES orders,
  rider_id text NOT NULL REFERENCES users, status text NOT NULL DEFAULT 'pending',
  expires_at timestamptz NOT NULL, created_at timestamptz NOT NULL DEFAULT now());
-- database-level guarantees against double assignment
CREATE UNIQUE INDEX IF NOT EXISTS one_pending ON offers(order_id) WHERE status='pending';
CREATE UNIQUE INDEX IF NOT EXISTS one_accepted ON offers(order_id) WHERE status='accepted';
CREATE INDEX IF NOT EXISTS offers_rider ON offers(rider_id) WHERE status='pending';
CREATE TABLE IF NOT EXISTS history(
  seq bigserial PRIMARY KEY, order_id text NOT NULL REFERENCES orders,
  event text NOT NULL, at timestamptz NOT NULL DEFAULT clock_timestamp());
CREATE INDEX IF NOT EXISTS history_order ON history(order_id);
CREATE TABLE IF NOT EXISTS webhook_events(id text PRIMARY KEY, at timestamptz DEFAULT now());
"""


async def connect():
    global pool, redis
    pool = await asyncpg.create_pool(config.DATABASE_URL, min_size=2, max_size=20)
    redis = aioredis.from_url(config.REDIS_URL, decode_responses=True)
    async with pool.acquire() as c, c.transaction():
        await c.execute("SELECT pg_advisory_xact_lock(7)")
        await c.execute(SCHEMA)


async def close():
    await pool.close()
    await redis.aclose()


async def log(conn, order_id: str, event: str):
    await conn.execute("INSERT INTO history(order_id, event) VALUES($1,$2)", order_id, event)
