"""200 orders, 100 moving riders. Needs EVAL_MODE=true on the server.
   python scripts/simulate.py --url http://localhost:8000 --orders 200 --riders 100"""
import argparse
import asyncio
import collections
import hashlib
import hmac
import json
import os
import random
import time
import uuid

import httpx

CENTER = (26.4499, 80.3319)


def auth(actor):
    return {"Authorization": f"Bearer {actor['token']}"}


def point(spread=0.015):
    return {"lat": CENTER[0] + random.uniform(-spread, spread), "lng": CENTER[1] + random.uniform(-spread, spread)}


def signed(order_id, amount, secret):
    raw = json.dumps({"id": "evt_" + uuid.uuid4().hex, "type": "payment.succeeded",
                      "data": {"order_id": order_id, "amount": amount}}).encode()
    t = str(int(time.time()))
    sig = hmac.new(secret.encode(), t.encode() + b"." + raw, hashlib.sha256).hexdigest()
    return raw, {"X-Signature": f"t={t},v1={sig}", "Content-Type": "application/json"}


async def main(a):
    secret = os.environ.get("WEBHOOK_SECRET", "whsec_aiopen_r2_test")
    async with httpx.AsyncClient(base_url=a.url, timeout=30, limits=httpx.Limits(max_connections=100)) as c:
        async def post(path, ok=True, **kw):
            r = await c.post(path, **kw)
            if ok:
                r.raise_for_status()
            return r

        act = (await post("/api/eval/actors", json={"riders": a.riders, "restaurants": 10, "customers": 50,
                                                    "near": point(0), "rider_capacity": 2})).json()
        owner, done = {}, set()  # order_id -> set of riders who successfully accepted
        winners = collections.defaultdict(set)
        peak = collections.Counter()

        async def rider(r):
            pos, carrying = point(), []
            while len(done) < a.orders:
                pos = {k: v + random.uniform(-.0003, .0003) for k, v in pos.items()}
                await post(f"/api/riders/{r['id']}/location", json=pos, headers=auth(r))
                for o in (await c.get(f"/api/riders/{r['id']}/offers", headers=auth(r))).json()["offers"]:
                    if int(hashlib.sha256(o['offer_id'].encode()).hexdigest(), 16) % 100 < a.ignore * 100:
                        continue
                    res = await post(f"/api/riders/{r['id']}/offers/{o['offer_id']}/accept", False, headers=auth(r))
                    if res.status_code == 200:
                        winners[o["order_id"]].add(r["id"])
                        carrying.append((o["order_id"], time.time()))
                        peak[r["id"]] = max(peak[r["id"]], len(carrying))
                for item in list(carrying):
                    if time.time() - item[1] > 5:
                        for s in ("PICKED_UP", "DELIVERED"):
                            await post(f"/api/orders/{item[0]}/status", json={"status": s}, headers=auth(r))
                        carrying.remove(item)
                        done.add(item[0])
                await asyncio.sleep(1)

        async def order(i):
            await asyncio.sleep(i * a.seconds / a.orders)
            cust, rest = random.choice(act["customers"]), random.choice(act["restaurants"])
            o = (await post("/api/orders", headers={**auth(cust), "Idempotency-Key": uuid.uuid4().hex},
                            json={"restaurant_id": rest["id"], "items": [{"name": "meal", "price": 199}],
                                  "delivery_location": point()})).json()
            raw, h = signed(o["id"], o["total"], secret)
            await post("/api/payments/webhook", content=raw, headers=h)
            for s in ("ACCEPTED", "READY"):
                await post(f"/api/orders/{o['id']}/status", json={"status": s}, headers=auth(rest))

        start = time.time()
        tasks = [asyncio.create_task(rider(r)) for r in act["riders"]]
        tasks += [asyncio.create_task(order(i)) for i in range(a.orders)]
        _, pending = await asyncio.wait(tasks, timeout=a.seconds + 180, return_when=asyncio.FIRST_EXCEPTION)
        errs = [t.exception() for t in tasks if t.done() and t.exception()]
        for t in pending:
            t.cancel()
        double = sum(len(v) > 1 for v in winners.values())
        over = sum(v > 2 for v in peak.values())
        print(f"delivered={len(done)}/{a.orders} double_assigned={double} over_capacity={over} "
              f"errors={errs[:3]} seconds={time.time() - start:.0f}")
        raise SystemExit(0 if len(done) == a.orders and not double and not over and not errs else 1)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--url", default="http://localhost:8000")
    p.add_argument("--orders", type=int, default=200)
    p.add_argument("--riders", type=int, default=100)
    p.add_argument("--seconds", type=int, default=60)
    p.add_argument("--ignore", type=float, default=0.0, help="share of offers riders ignore")
    asyncio.run(main(p.parse_args()))
