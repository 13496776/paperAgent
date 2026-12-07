"""Run only against dedicated disposable backend, PostgreSQL and Redis instances.

Start the backend with window-millis=3000, user-per-window=8,
auth-ip-per-window=6, global-per-window=10000 and account-events.poll-millis=500.
Set PAPER_TEST_URL and PAPER_TEST_REDIS, then run this file with pytest.
The test replaces the account-events stream on the selected Redis.
"""
import concurrent.futures
import os
import time
import uuid

import httpx
import pytest
import redis


URL = os.getenv("PAPER_TEST_URL")
REDIS_URL = os.getenv("PAPER_TEST_REDIS")
pytestmark = pytest.mark.skipif(not URL or not REDIS_URL, reason="dedicated integration services required")
PASSWORD = "integration-password-123"
STREAM = "account-events:{events}:stream"


def request(method, path, **kwargs):
    with httpx.Client(base_url=URL, trust_env=False, timeout=15) as client:
        return client.request(method, path, **kwargs)


def login(username, password=PASSWORD):
    response = request("POST", "/api/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text
    return {"Authorization": "Bearer " + response.json()["accessToken"]}


def wait_until(predicate, seconds=10):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.2)
    pytest.fail("condition did not become true")


def test_limits_account_event_retry_and_revocation():
    cache = redis.Redis.from_url(REDIS_URL, decode_responses=True)
    assert not cache.exists(STREAM), "use an empty, dedicated Redis instance"
    admin = login("admin", "admin-testing-123")
    username = "test_" + uuid.uuid4().hex[:12]
    created = request("POST", "/api/auth/register", json={"username": username, "password": PASSWORD})
    assert created.status_code == 201, created.text
    user_id = created.json()["id"]
    user = login(username)

    # A Lua script admits exactly the per-user allowance under concurrent requests.
    time.sleep(3.2)
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        responses = list(pool.map(lambda _: request("GET", "/api/auth/me", headers=user), range(12)))
    assert sum(item.status_code == 200 for item in responses) == 8
    rejected = [item for item in responses if item.status_code == 429]
    assert len(rejected) == 4
    assert all(int(item.headers["Retry-After"]) >= 1 for item in rejected)
    assert request("GET", "/api/auth/me", headers=admin).status_code == 200

    time.sleep(3.2)
    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
        attempts = list(pool.map(lambda _: request("POST", "/api/auth/login",
                json={"username": "unknown", "password": PASSWORD}), range(10)))
    assert sum(item.status_code == 401 for item in attempts) == 6
    assert sum(item.status_code == 429 for item in attempts) == 4

    # Make XADD fail, then restore Redis and check the committed outbox is retried.
    time.sleep(3.2)
    cache.set(STREAM, "force-wrong-type")
    try:
        invalid = request("PATCH", f"/api/admin/users/{user_id}", headers=admin, json={})
        assert invalid.status_code == 400
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            changed = list(pool.map(lambda _: request("PATCH", f"/api/admin/users/{user_id}",
                    headers=admin, json={"enabled": False}), range(2)))
        assert all(item.status_code == 204 for item in changed)
        events = request("GET", "/api/admin/account-events", headers=admin).json()
        matching = [event for event in events if event["user_id"] == user_id]
        assert len(matching) == 1
        assert matching[0]["published_at"] is None
        assert request("GET", "/api/auth/me", headers=user).status_code == 401
    finally:
        cache.delete(STREAM)

    event_id = matching[0]["id"]
    wait_until(lambda: any(fields.get("event_id") == event_id
                           for _, fields in cache.xrange(STREAM)))
    events = request("GET", "/api/admin/account-events", headers=admin).json()
    assert next(event for event in events if event["id"] == event_id)["published_at"] is not None
    assert sum(fields.get("event_id") == event_id for _, fields in cache.xrange(STREAM)) == 1
