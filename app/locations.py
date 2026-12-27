"""Rider positions live only in Redis: a GEO set plus a last-seen sorted set."""
import json
import math
import time

from . import config, db

GEO, SEEN = "riders:geo", "riders:seen"


async def ping(rider_id: str, lat: float, lng: float):
    now = time.time()
    async with db.redis.pipeline(transaction=True) as p:
        p.geoadd(GEO, (lng, lat, rider_id))
        p.zadd(SEEN, {rider_id: now})
        p.publish(f"rider:{rider_id}", json.dumps({"lat": lat, "lng": lng, "at": now}))
        await p.execute()


async def position(rider_id: str):
    """(lat, lng), or None if the rider is offline."""
    seen = await db.redis.zscore(SEEN, rider_id)
    if seen is None or seen < time.time() - config.OFFLINE_AFTER_S:
        return None
    pos = (await db.redis.geopos(GEO, rider_id))[0]
    return (pos[1], pos[0]) if pos else None


async def nearest(lat: float, lng: float) -> list[tuple[str, float]]:
    """Online riders within the radius, closest first, as (id, metres)."""
    hits = await db.redis.geosearch(GEO, longitude=lng, latitude=lat, radius=config.RADIUS_M,
                                    unit="m", sort="ASC", count=200, withdist=True)
    if not hits:
        return []
    seen = await db.redis.zmscore(SEEN, [h[0] for h in hits])
    cutoff = time.time() - config.OFFLINE_AFTER_S
    return [(h[0], h[1]) for h, s in zip(hits, seen) if s and s >= cutoff]


async def sweep_offline():
    cutoff = time.time() - config.OFFLINE_AFTER_S
    stale = await db.redis.zrangebyscore(SEEN, 0, f"({cutoff}")
    if stale:
        # Only remove riders that are still stale, so a concurrent ping is not lost.
        await db.redis.eval(
            "for i=2,#ARGV do local s=redis.call('zscore',KEYS[1],ARGV[i]) "
            "if s and tonumber(s)<tonumber(ARGV[1]) then redis.call('zrem',KEYS[1],ARGV[i]) "
            "redis.call('zrem',KEYS[2],ARGV[i]) end end",
            2, SEEN, GEO, cutoff, *stale)


def distance_m(a, b) -> float:
    la1, lo1, la2, lo2 = map(math.radians, (*a, *b))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 12_742_000 * math.asin(math.sqrt(h))
