"""Integration tests: only run against disposable services, never against a real deployment.

Requires PAPER_TEST_URL, PAPER_TEST_REDIS, PAPER_TEST_POSTGRES_DSN and PAPER_TEST_ADMIN_PASSWORD.
Set PAPER_TEST_FAKE_AGENT=1 when the backend points to the documented local fake agent.
The poison-stream test additionally requires PAPER_TEST_ALLOW_DESTRUCTIVE=1.
"""
import concurrent.futures
import os
import time
import uuid

import httpx
import psycopg
import pytest
import redis

URL = os.getenv("PAPER_TEST_URL")
REDIS = os.getenv("PAPER_TEST_REDIS")
DSN = os.getenv("PAPER_TEST_POSTGRES_DSN")
ADMIN_PASSWORD = os.getenv("PAPER_TEST_ADMIN_PASSWORD")
pytestmark = pytest.mark.skipif(not all((URL, REDIS, DSN, ADMIN_PASSWORD)), reason="disposable integration services required")
STREAM = "account-events:{events}:stream"


def request(method, path, **kwargs):
    with httpx.Client(base_url=URL, trust_env=False, timeout=15) as client:
        return client.request(method, path, **kwargs)


def query(sql, params=()):
    with psycopg.connect(DSN) as db:
        return db.execute(sql, params).fetchall()


def wait_until(check, seconds=15):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        result = check()
        if result:
            return result
        time.sleep(.1)
    pytest.fail("operation did not reach expected state")


@pytest.fixture(scope="module")
def admin():
    response = request("POST", "/api/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD})
    assert response.status_code == 200, response.text
    return {"Authorization": "Bearer " + response.json()["accessToken"]}


def create_user():
    response = request("POST", "/api/auth/register", json={"username": "test_" + uuid.uuid4().hex[:12], "password": "testing123"})
    assert response.status_code == 201, response.text
    return response.json()["id"]


def test_registration_idempotency_concurrent_replay_and_conflict():
    username = "test_" + uuid.uuid4().hex[:12]
    key = "register-" + uuid.uuid4().hex
    payload = {"username": username, "password": "testing123"}
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        responses = list(pool.map(lambda _: request("POST", "/api/auth/register", headers={"Idempotency-Key": key}, json=payload), range(4)))
    assert all(r.status_code == 201 for r in responses)
    assert len({r.json()["id"] for r in responses}) == 1
    assert request("POST", "/api/auth/register", headers={"Idempotency-Key": key},
                   json={"username": username, "password": "different123"}).status_code == 409
    assert query("SELECT count(*) FROM app_user WHERE username=%s", (username,)) == [(1,)]


def test_password_change_idempotency_after_reauthentication():
    username = "test_" + uuid.uuid4().hex[:12]
    assert request("POST", "/api/auth/register", json={"username": username, "password": "testing123"}).status_code == 201
    def token(password):
        response = request("POST", "/api/auth/login", json={"username": username, "password": password})
        assert response.status_code == 200
        return response.json()["accessToken"]
    key = "password-" + uuid.uuid4().hex
    payload = {"currentPassword": "testing123", "newPassword": "changed123"}
    first = request("PUT", "/api/auth/password", headers={"Authorization": "Bearer " + token("testing123"), "Idempotency-Key": key}, json=payload)
    assert first.status_code == 204
    headers = {"Authorization": "Bearer " + token("changed123"), "Idempotency-Key": key}
    assert request("PUT", "/api/auth/password", headers=headers, json=payload).status_code == 204
    assert request("PUT", "/api/auth/password", headers=headers, json={**payload, "newPassword": "different123"}).status_code == 409
    assert query("SELECT auth_version FROM app_user WHERE username=%s", (username,)) == [(1,)]


def test_account_idempotency_outbox_consumption_trace_and_reconciliation(admin):
    user = create_user()
    trace = "a" * 32
    headers = {**admin, "Idempotency-Key": "account-" + uuid.uuid4().hex, "X-Trace-Id": trace}
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(lambda _: request("PATCH", "/api/admin/users/" + user,
                                                  headers=headers, json={"enabled": False}), range(5)))
    assert all(r.status_code == 204 and r.headers.get("X-Trace-Id") == trace for r in results)
    assert request("PATCH", "/api/admin/users/" + user, headers=headers, json={"enabled": True}).status_code == 409
    rows = query("SELECT id,trace_id FROM account_events WHERE user_id=%s", (user,))
    assert len(rows) == 1 and rows[0][1] == trace
    event = rows[0][0]
    wait_until(lambda: query("SELECT 1 FROM account_events WHERE id=%s AND state='PUBLISHED'", (event,)))
    wait_until(lambda: query("SELECT 1 FROM account_event_consumed WHERE event_id=%s", (event,)))
    assert query("SELECT enabled FROM account_event_projection WHERE user_id=%s", (user,)) == [(False,)]
    with psycopg.connect(DSN) as db:
        db.execute("UPDATE account_event_projection SET enabled=TRUE WHERE user_id=%s", (user,))
    wait_until(lambda: query("SELECT 1 FROM account_reconciliation_issues WHERE issue_type='PROJECTION_MISMATCH' AND target_id=%s AND state='OPEN'", (user,)))
    assert request("GET", "/api/admin/reconciliation-issues", headers=admin).status_code == 200
    with psycopg.connect(DSN) as db:
        db.execute("UPDATE account_event_projection SET enabled=FALSE WHERE user_id=%s", (user,))
    wait_until(lambda: query("SELECT 1 FROM account_reconciliation_issues WHERE issue_type='PROJECTION_MISMATCH' AND target_id=%s AND state='RESOLVED'", (user,)))
    assert request("GET", "/actuator/health/liveness").status_code == 200
    assert request("GET", "/actuator/health/readiness").status_code == 200
    assert request("GET", "/actuator/metrics/paperagent.outbox.pending", headers=admin).status_code == 200
    assert request("GET", "/actuator/metrics/paperagent.outbox.pending").status_code in (401, 403)


@pytest.mark.skipif(os.getenv("PAPER_TEST_FAKE_AGENT") != "1", reason="requires fake agent configured as backend upstream")
def test_proxy_idempotency_replay_conflict_and_unknown(admin):
    trace = "b" * 32
    headers = {**admin, "Idempotency-Key": "proxy-" + uuid.uuid4().hex, "X-Trace-Id": trace}
    first = request("POST", "/api/sessions", headers=headers, json={"test": "same"})
    retry = request("POST", "/api/sessions", headers=headers, json={"test": "same"})
    conflict = request("POST", "/api/sessions", headers=headers, json={"test": "different"})
    assert first.status_code == retry.status_code == 200
    assert first.json() == retry.json() and retry.headers.get("Idempotency-Replayed") == "true"
    assert first.json()["trace_id"] == trace and conflict.status_code == 409
    fail_headers = {**admin, "Idempotency-Key": "failure-" + uuid.uuid4().hex}
    assert request("POST", "/api/sessions/failure", headers=fail_headers, json={"test": 1}).status_code == 503
    assert request("POST", "/api/sessions/failure", headers=fail_headers, json={"test": 1}).status_code == 409


@pytest.mark.skipif(os.getenv("PAPER_TEST_FAKE_AGENT") != "1" or os.getenv("PAPER_TEST_READ_TIMEOUT") != "1",
                    reason="requires fake agent and one-second read timeout")
def test_proxy_read_timeout_does_not_retry_uncertain_write(admin):
    headers = {**admin, "Idempotency-Key": "slow-" + uuid.uuid4().hex}
    first = request("POST", "/api/sessions/slow", headers=headers, json={"test": 1})
    retry = request("POST", "/api/sessions/slow", headers=headers, json={"test": 1})
    assert first.status_code == 504 and retry.status_code == 409


@pytest.mark.skipif(os.getenv("PAPER_TEST_ALLOW_DESTRUCTIVE") != "1", reason="replaces dedicated Redis stream")
def test_outbox_dead_letter_order_and_redrive(admin):
    user = create_user()
    cache = redis.Redis.from_url(REDIS, decode_responses=True)
    cache.delete(STREAM)
    cache.set(STREAM, "wrong-type")
    try:
        for enabled in (False, True):
            assert request("PATCH", "/api/admin/users/" + user, headers=admin, json={"enabled": enabled}).status_code == 204
        if os.getenv("PAPER_TEST_MAX_OUTSTANDING") == "2":
            rejected = request("PATCH", "/api/admin/users/" + user, headers=admin, json={"enabled": False})
            assert rejected.status_code == 503
            assert query("SELECT enabled FROM app_user WHERE id=%s", (user,)) == [(True,)]
        rows = wait_until(lambda: query("SELECT id FROM account_events WHERE user_id=%s AND state='DEAD'", (user,)))
        first = rows[0][0]
        assert query("SELECT state FROM account_events WHERE user_id=%s ORDER BY event_sequence", (user,)) == [("DEAD",), ("PENDING",)]
    finally:
        cache.delete(STREAM)
    assert request("POST", f"/api/admin/account-events/{first}/redrive", headers=admin).status_code == 204
    wait_until(lambda: len(query("SELECT id FROM account_events WHERE user_id=%s AND state='PUBLISHED'", (user,))) == 2)
    wait_until(lambda: query("SELECT enabled FROM account_event_projection WHERE user_id=%s", (user,)) == [(True,)])
    if os.getenv("PAPER_TEST_MAX_OUTSTANDING") == "2":
        assert query("SELECT outstanding FROM account_outbox_capacity WHERE singleton=TRUE") == [(0,)]
    assert query("SELECT count(*) FROM account_event_redrives WHERE event_id=%s", (first,)) == [(1,)]
    duplicate = cache.xadd(STREAM, {"event_id": str(first)})
    def delivered():
        group = next((g for g in cache.xinfo_groups(STREAM) if g["name"] == "account-projection-v1"), None)
        return group and tuple(map(int, group["last-delivered-id"].split("-"))) >= tuple(map(int, duplicate.split("-")))
    wait_until(delivered)
    wait_until(lambda: not cache.xpending_range(STREAM, "account-projection-v1", duplicate, duplicate, 1))
    assert query("SELECT enabled FROM account_event_projection WHERE user_id=%s", (user,)) == [(True,)]


def test_consumer_dead_letter_and_redrive(admin):
    cache = redis.Redis.from_url(REDIS, decode_responses=True)
    stream_id = cache.xadd(STREAM, {"event_id": "not-a-uuid"})
    rows = wait_until(lambda: query("SELECT id FROM account_consumer_dead_letters WHERE stream_id=%s AND state='DEAD'", (stream_id,)))
    dead = rows[0][0]
    assert request("POST", f"/api/admin/consumer-dead-letters/{dead}/redrive", headers=admin).status_code == 202
    wait_until(lambda: query("SELECT 1 FROM account_consumer_dead_letters WHERE id=%s AND state='REDRIVEN'", (dead,)))
    assert query("SELECT count(*) FROM account_consumer_redrives WHERE dead_letter_id=%s", (dead,)) == [(1,)]


@pytest.mark.skipif(os.getenv("PAPER_TEST_ALLOW_DESTRUCTIVE") != "1", reason="requires disposable database")
def test_expired_final_claims_become_dead(admin):
    user = create_user()
    event, dead = uuid.uuid4(), uuid.uuid4()
    actor = query("SELECT id FROM app_user WHERE username='admin'")[0][0]
    with psycopg.connect(DSN) as db:
        db.execute("UPDATE account_outbox_capacity SET outstanding=outstanding+1 WHERE singleton=TRUE")
        db.execute("""INSERT INTO account_events(id,actor_id,user_id,enabled,state,attempts,claim_token,lease_until)
                      VALUES (%s,%s,%s,FALSE,'IN_FLIGHT',2,%s,CURRENT_TIMESTAMP-INTERVAL '1 second')""",
                   (event, actor, user, uuid.uuid4()))
        db.execute("""INSERT INTO account_consumer_dead_letters(id,stream_id,payload,error,deliveries,state,
                      redrive_id,redrive_attempts,redrive_next_at)
                      VALUES (%s,%s,'{}','test',2,'REDRIVE',%s,2,CURRENT_TIMESTAMP-INTERVAL '1 second')""",
                   (dead, 'test-' + uuid.uuid4().hex, uuid.uuid4()))
    wait_until(lambda: query("SELECT 1 FROM account_events WHERE id=%s AND state='DEAD' AND attempts=2", (event,)))
    wait_until(lambda: query("SELECT 1 FROM account_consumer_dead_letters WHERE id=%s AND state='DEAD' AND redrive_attempts=2", (dead,)))
    assert request("POST", f"/api/admin/account-events/{event}/redrive", headers=admin).status_code == 204
    wait_until(lambda: query("SELECT 1 FROM account_event_consumed WHERE event_id=%s", (event,)))


@pytest.mark.skipif(os.getenv("PAPER_TEST_ALLOW_DESTRUCTIVE") != "1", reason="requires disposable database")
def test_recover_published_event_lost_from_redis(admin):
    user = create_user()
    event = uuid.uuid4()
    actor = query("SELECT id FROM app_user WHERE username='admin'")[0][0]
    with psycopg.connect(DSN) as db:
        db.execute("UPDATE account_outbox_capacity SET outstanding=outstanding+1 WHERE singleton=TRUE")
        db.execute("""INSERT INTO account_events(id,actor_id,user_id,enabled,state,published_at)
                      VALUES (%s,%s,%s,FALSE,'PUBLISHED',CURRENT_TIMESTAMP-INTERVAL '6 minutes')""",
                   (event, actor, user))
    cache = redis.Redis.from_url(REDIS, decode_responses=True)
    cache.set('account-events:{events}:published:' + str(event), '1')
    wait_until(lambda: query("SELECT 1 FROM account_event_consumed WHERE event_id=%s", (event,)))
    assert query("SELECT enabled FROM account_event_projection WHERE user_id=%s", (user,)) == [(False,)]
    assert query("SELECT capacity_held FROM account_events WHERE id=%s", (event,)) == [(False,)]


@pytest.mark.skipif(os.getenv("PAPER_TEST_ALLOW_DESTRUCTIVE") != "1" or os.getenv("PAPER_TEST_MAX_OUTSTANDING") != "2",
                    reason="requires disposable database and outbox capacity 2")
def test_consumer_failure_keeps_capacity_until_redrive(admin):
    user = create_user()
    # This trigger is installed only on the dedicated test database and removed even on failure.
    with psycopg.connect(DSN) as db:
        db.execute(f"""CREATE FUNCTION test_reject_projection() RETURNS trigger LANGUAGE plpgsql AS $$
          BEGIN IF NEW.user_id='{uuid.UUID(user)}'::uuid THEN RAISE EXCEPTION 'test failure'; END IF;
          RETURN NEW; END $$""")
        db.execute("CREATE TRIGGER test_reject_projection BEFORE INSERT OR UPDATE ON account_event_projection FOR EACH ROW EXECUTE FUNCTION test_reject_projection()")
    try:
        assert request("PATCH", "/api/admin/users/" + user, headers=admin, json={"enabled": False}).status_code == 204
        event = query("SELECT id FROM account_events WHERE user_id=%s", (user,))[0][0]
        dead = wait_until(lambda: query("SELECT id FROM account_consumer_dead_letters WHERE event_id=%s AND state='DEAD'", (event,)))[0][0]
        assert query("SELECT state,capacity_held FROM account_events WHERE id=%s", (event,)) == [("PUBLISHED", True)]
        assert request("PATCH", "/api/admin/users/" + user, headers=admin, json={"enabled": True}).status_code == 204
        assert request("PATCH", "/api/admin/users/" + user, headers=admin, json={"enabled": False}).status_code == 503
        assert query("SELECT outstanding FROM account_outbox_capacity WHERE singleton=TRUE") == [(2,)]
    finally:
        with psycopg.connect(DSN) as db:
            db.execute("DROP TRIGGER IF EXISTS test_reject_projection ON account_event_projection")
            db.execute("DROP FUNCTION IF EXISTS test_reject_projection()")
    assert request("POST", f"/api/admin/consumer-dead-letters/{dead}/redrive", headers=admin).status_code == 202
    def redrive_and_check():
        later_dead = query("""SELECT d.id FROM account_consumer_dead_letters d JOIN account_events e ON e.id=d.event_id
                              WHERE e.user_id=%s AND d.state='DEAD'""", (user,))
        for row in later_dead:
            assert request("POST", f"/api/admin/consumer-dead-letters/{row[0]}/redrive", headers=admin).status_code == 202
        return query("SELECT outstanding FROM account_outbox_capacity WHERE singleton=TRUE") == [(0,)]
    wait_until(redrive_and_check)
    assert query("SELECT enabled FROM account_event_projection WHERE user_id=%s", (user,)) == [(True,)]


@pytest.mark.skipif(os.getenv("PAPER_TEST_FAKE_AGENT") != "1" or os.getenv("PAPER_TEST_BREAKER_COOLDOWN") != "1",
                    reason="requires fake agent and one-second breaker cooldown")
def test_agent_circuit_breaker_opens_and_recovers_without_retrying_writes(admin):
    def upstream_count():
        with httpx.Client(trust_env=False, timeout=5) as client:
            return client.get("http://127.0.0.1:18105/").json()["count"]

    before = upstream_count()
    keys = ["breaker-" + uuid.uuid4().hex for _ in range(6)]
    for key in keys:
        assert request("POST", "/api/sessions/failure", headers={**admin, "Idempotency-Key": key}, json={}).status_code == 503
    after = upstream_count()
    assert 0 < after - before <= 3
    assert query("SELECT count(*) FROM agent_request_idempotency WHERE idempotency_key=%s", (keys[-1],)) == [(0,)]
    time.sleep(1.2)
    assert request("GET", "/api/sessions", headers=admin).status_code == 200
    assert request("POST", "/api/sessions", headers={**admin, "Idempotency-Key": "recovered-" + uuid.uuid4().hex}, json={}).status_code == 200
