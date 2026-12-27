"""Shows batching: order 2 goes to the rider already carrying order 1, although another is nearer."""
import os
import time
import uuid

import httpx

from scripts.simulate import auth, signed

URL = os.environ.get("BASE_URL", "https://tomato-live-dlxx.onrender.com")
c = httpx.Client(base_url=URL, timeout=90)
here = {"lat": 12 + (uuid.uuid4().int % 5000) / 1000, "lng": 75.0}  # empty patch of map
a = c.post("/api/eval/actors", json={"riders": 2, "restaurants": 1, "customers": 1,
                                     "near": here, "rider_capacity": 2}).json()
first, second = a["riders"]
rest, cust = a["restaurants"][0], a["customers"][0]


def ping(rider, metres):
    c.post(f"/api/riders/{rider['id']}/location", headers=auth(rider),
           json={"lat": here["lat"] + metres / 111_000, "lng": here["lng"]}).raise_for_status()


def ready():
    o = c.post("/api/orders", headers={**auth(cust), "Idempotency-Key": uuid.uuid4().hex},
               json={"restaurant_id": rest["id"], "items": [{"name": "meal", "price": 100}]}).json()
    raw, h = signed(o["id"], o["total"], "whsec_aiopen_r2_test")
    c.post("/api/payments/webhook", content=raw, headers=h).raise_for_status()
    for s in ("ACCEPTED", "READY"):
        c.post(f"/api/orders/{o['id']}/status", json={"status": s}, headers=auth(rest)).raise_for_status()
    return o["id"]


def offer(rider, order_id):
    for _ in range(20):
        for f in c.get(f"/api/riders/{rider['id']}/offers", headers=auth(rider)).json()["offers"]:
            if f["order_id"] == order_id:
                return f
        time.sleep(0.5)


ping(first, 50)
ping(second, 2000)
one = ready()
f = offer(first, one)
assert f, "rider 1 got no offer for order 1"
c.post(f"/api/riders/{first['id']}/offers/{f['offer_id']}/accept", headers=auth(first)).raise_for_status()
ping(first, 300)
ping(second, 20)  # rider 2 is now the nearest
two = ready()
print("BATCHING WORKS" if offer(first, two) else "BATCHING NOT SEEN")
