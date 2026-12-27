"""Integration tests against a running server with EVAL_MODE=true and OFFER_TTL_S=3."""
import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from scripts.simulate import auth, signed

URL = os.environ.get("BASE_URL", "http://localhost:8000")
SECRET = os.environ.get("WEBHOOK_SECRET", "whsec_aiopen_r2_test")
c = httpx.Client(base_url=URL, timeout=20)


def world(riders=1, capacity=2):
    # each test gets its own patch of the map so riders never leak between tests
    near = {"lat": 10 + (uuid.uuid4().int % 5000) / 100, "lng": 70.0}
    a = c.post("/api/eval/actors", json={"riders": riders, "restaurants": 1, "customers": 1,
                                         "near": near, "rider_capacity": capacity}).json()
    for r in a["riders"]:
        c.post(f"/api/riders/{r['id']}/location", json=near, headers=auth(r))
    return a, a["customers"][0], a["restaurants"][0], near


def place(cust, rest, key=None, price=100):
    return c.post("/api/orders", headers={**auth(cust), "Idempotency-Key": key or uuid.uuid4().hex},
                  json={"restaurant_id": rest["id"], "items": [{"name": "x", "price": price}]})


def status(order, actor, s):
    return c.post(f"/api/orders/{order}/status", json={"status": s}, headers=auth(actor))


def pay(o, secret=SECRET):
    raw, h = signed(o["id"], o["total"], secret)
    return raw, h, c.post("/api/payments/webhook", content=raw, headers=h)


def ready(cust, rest):
    o = place(cust, rest).json()
    pay(o)
    status(o["id"], rest, "ACCEPTED")
    assert status(o["id"], rest, "READY").status_code == 200
    return o["id"]


def offers(r):
    return c.get(f"/api/riders/{r['id']}/offers", headers=auth(r)).json()["offers"]


def accept(r, offer):
    return c.post(f"/api/riders/{r['id']}/offers/{offer['offer_id']}/accept", headers=auth(r))


def test_idempotent_create_under_concurrency():
    _, cust, rest, _ = world()
    with ThreadPoolExecutor(8) as ex:
        res = list(ex.map(lambda _: place(cust, rest, "same"), range(8)))
    assert {r.status_code for r in res} == {201} and len({r.json()["id"] for r in res}) == 1
    assert place(cust, rest, "same", price=5).status_code == 409


def test_state_machine_and_payment():
    _, cust, rest, _ = world()
    o = place(cust, rest).json()
    assert status(o["id"], rest, "ACCEPTED").json()["error"]["code"] == "PAYMENT_REQUIRED"
    assert status(o["id"], rest, "READY").json()["error"]["code"] == "ILLEGAL_TRANSITION"
    assert pay(o, "wrong")[2].status_code == 401
    raw, h, first = pay(o)
    assert first.json()["status"] == "processed"
    assert c.post("/api/payments/webhook", content=raw, headers=h).json()["status"] == "duplicate"
    assert status(o["id"], cust, "ACCEPTED").status_code == 403
    assert status(o["id"], rest, "ACCEPTED").status_code == 200
    assert status(o["id"], cust, "CANCELLED").status_code == 403


def test_capacity_under_parallel_dispatch():
    a, cust, rest, _ = world(riders=1, capacity=2)
    for _ in range(6):
        ready(cust, rest)
    time.sleep(1.5)
    held = offers(a["riders"][0])
    assert len(held) == 2
    with ThreadPoolExecutor(8) as ex:
        res = list(ex.map(lambda o: accept(a["riders"][0], o), held * 4))
    assert {r.status_code for r in res} == {200}  # retries are idempotent
    time.sleep(3.5)
    assert offers(a["riders"][0]) == []


def test_late_accept_and_next_rider():
    a, cust, rest, _ = world(riders=2, capacity=1)
    order = ready(cust, rest)
    time.sleep(1)
    first = next(r for r in a["riders"] if offers(r))
    other = next(r for r in a["riders"] if r != first)
    stale = offers(first)[0]
    time.sleep(3.2)
    assert accept(first, stale).json()["error"]["code"] == "OFFER_EXPIRED"
    fresh = offers(other)[0]
    assert accept(other, fresh).status_code == 200
    assert c.get(f"/api/orders/{order}", headers=auth(cust)).json()["rider_id"] == other["id"]


def test_tracking_and_support():
    a, cust, rest, near = world()
    order, r = ready(cust, rest), a["riders"][0]
    time.sleep(1)
    accept(r, offers(r)[0])
    with c.stream("GET", f"/api/orders/{order}/track", headers=auth(cust)) as s:
        lines = s.iter_lines()
        assert next(lines) == "event: status"
        time.sleep(0.3)
        c.post(f"/api/riders/{r['id']}/location", json=near, headers=auth(r))
        assert any(line == "event: location" for line in lines if line.startswith("event"))
    ans = c.post("/api/support/ask", json={"question": "where is my order?"}, headers=auth(cust)).json()
    assert ans["facts"]["status"] == "READY" and "READY" in ans["answer"]
