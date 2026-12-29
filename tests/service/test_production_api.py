"""What a caller from outside can and cannot do, through the router."""

import hashlib
import hmac
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from uuid import uuid4

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from runtime.service.limits import RedisLimiter
from runtime.service.problems import Refused
from runtime.service.store import Pool
from tests.service.test_service import Running, agent, expire, pool
from tests.service.test_side_by_side import World, world

__all__ = ["agent", "pool", "world"]

ALERT = {"alert_id": "alert-1"}
REDIS_URL = "redis://127.0.0.1:56379"


def count(world: World, table: str) -> int:
    with world.pool.connection() as db:
        row = db.execute(
            f"SELECT count(*) AS n FROM {table} WHERE agent = %s",
            [world.agent],
        ).fetchone()
    assert row is not None
    return int(row["n"])


# Jobs


def test_a_request_is_answered_before_the_work_is_done(world: World) -> None:
    accepted = world.http.post("/v1/cases", json=ALERT)

    assert (accepted.status_code, accepted.json()["status"]) == (202, "running")
    case = accepted.json()["id"]
    assert world.get(case)["status"] == "running"
    assert world.done(accepted).json()["step"] == "analyst_check"
    assert count(world, "jobs") == 0


def test_a_restart_does_not_lose_an_accepted_answer(world: World) -> None:
    case = world.start().json()["id"]
    started = world.http.post("/v1/cases", json=ALERT).json()["id"]
    world.http.post(f"/v1/cases/{case}/decision", json={"answer": "escalate"})

    # The process dies before anybody has worked on the two jobs.
    after = world.add("1.0.0")
    after.work()

    assert world.get(case)["status"] == "finished"
    assert world.get(started)["status"] == "paused"
    assert len(after.bank.keys) == 1


def test_a_job_that_was_done_but_not_written_down_is_not_done_twice(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = world.start().json()["id"]
    world.http.post(f"/v1/cases/{case}/decision", json={"answer": "escalate"})
    old = world.up["1.0.0"]

    def die(*_: Any) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(old.cases, "_settle", die)
    with pytest.raises(KeyboardInterrupt):
        old.cases.work()
    assert world.get(case)["status"] == "running"

    after = world.add("1.0.0")
    after.work()
    assert world.get(case)["status"] == "running"  # The old process might still be alive.
    expire(world.pool, world.agent)
    after.work()

    assert world.get(case)["status"] == "finished"
    assert (len(old.bank.keys), len(after.bank.keys)) == (1, 0)


def test_several_workers_never_share_a_job(world: World) -> None:
    cases = [world.http.post("/v1/cases", json=ALERT).json()["id"] for _ in range(12)]
    release, stopping = world.up["1.0.0"], threading.Event()

    with ThreadPoolExecutor(4) as workers:
        for _ in range(4):
            workers.submit(release.cases.work_until, stopping)
        try:
            end = time.monotonic() + 20
            while count(world, "jobs") and time.monotonic() < end:
                time.sleep(0.05)
            for case in cases:
                world.http.post(f"/v1/cases/{case}/decision", json={"answer": "escalate"})
            while count(world, "jobs") and time.monotonic() < end:
                time.sleep(0.05)
        finally:
            stopping.set()

    assert {world.get(case)["status"] for case in cases} == {"finished"}
    assert len(release.bank.keys) == len(set(release.bank.keys)) == 12


# Cancelling


def test_a_waiting_case_is_cancelled_at_once(world: World) -> None:
    case = world.start().json()["id"]

    done = world.http.post(f"/v1/cases/{case}/cancel")

    assert (done.status_code, done.json()["status"]) == (202, "cancelled")
    assert world.get(case)["status"] == "cancelled"
    assert world.answer(case).status_code == 409
    assert world.http.post(f"/v1/cases/{case}/cancel").status_code == 202
    assert world.up["1.0.0"].bank.keys == []
    # It no longer keeps an old release alive.
    assert world.up["1.0.0"].cases.unfinished() == []


def test_a_running_case_stops_before_its_next_step(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    accepted = world.http.post("/v1/cases", json=ALERT)
    case = accepted.json()["id"]
    bank, seen = world.up["1.0.0"].bank, []
    read = bank.get_transactions

    def cancel_meanwhile(*, alert_id: str) -> Any:
        seen.append(world.http.post(f"/v1/cases/{case}/cancel").json())
        assert world.get(case)["cancelling"] is True
        return read(alert_id=alert_id)

    monkeypatch.setattr(bank, "get_transactions", cancel_meanwhile)

    assert world.done(accepted).json()["status"] == "cancelled"

    assert seen[0]["cancelling"] is True
    record = world.http.get(f"/admin/cases/{case}/record").json()
    ran = [each["step"] for each in record["steps"] if each["wrote"]]
    assert ran == ["__start__", "gather_context"]


def test_a_case_that_is_over_cannot_be_cancelled(world: World) -> None:
    case = world.start().json()["id"]
    world.answer(case)

    refused = world.http.post(f"/v1/cases/{case}/cancel")

    assert (refused.status_code, refused.json()["code"]) == (409, "wrong_state")


# The same request again


def test_a_repeated_request_starts_one_case(world: World) -> None:
    key = {"Idempotency-Key": "k-1"}
    first = world.http.post("/v1/cases", json=ALERT, headers=key)
    world.done(first)

    with ThreadPoolExecutor(6) as many:
        again = list(
            many.map(lambda _: world.http.post("/v1/cases", json=ALERT, headers=key), range(6))
        )

    assert {(each.status_code, each.text) for each in again} == {(202, first.text)}
    assert count(world, "cases") == 1


def test_requests_with_one_key_at_the_same_time_start_one_case(world: World) -> None:
    key = {"Idempotency-Key": "k-1"}
    with ThreadPoolExecutor(8) as many:
        found = list(
            many.map(lambda _: world.http.post("/v1/cases", json=ALERT, headers=key), range(8))
        )

    assert len({each.json()["id"] for each in found}) == 1
    assert (count(world, "cases"), count(world, "jobs")) == (1, 1)


def test_a_repeated_answer_gives_the_first_result_even_after_an_upgrade(world: World) -> None:
    case = world.start().json()["id"]
    url, key = f"/v1/cases/{case}/decision", {"Idempotency-Key": "k-1"}
    first = world.http.post(url, json={"answer": "escalate"}, headers=key)
    world.done(first)
    world.add("1.0.1").cases.open(after="1.0.0")

    again = world.http.post(url, json={"answer": "escalate"}, headers=key)

    assert (again.status_code, again.json()) == (202, first.json())
    assert len(world.up["1.0.0"].bank.keys) == 1


def test_a_key_belongs_to_one_request_of_one_client(world: World) -> None:
    key = {"Idempotency-Key": "k-1"}
    first = world.http.post("/v1/cases", json=ALERT, headers=key)

    other = world.http.post("/v1/cases", json={"alert_id": "alert-2"}, headers=key)
    somebody = world.client("other-bank").post("/v1/cases", json=ALERT, headers=key)

    assert (other.status_code, other.json()["code"]) == (409, "key_reused")
    assert somebody.status_code == 202
    assert somebody.json()["id"] != first.json()["id"]


def test_a_refused_request_does_not_use_up_its_key(world: World) -> None:
    key = {"Idempotency-Key": "k-1"}
    release = world.up["1.0.0"]
    release.cases.close()
    assert world.http.post("/v1/cases", json=ALERT, headers=key).status_code == 503
    release.cases.open()

    assert world.http.post("/v1/cases", json=ALERT, headers=key).status_code == 202


@pytest.mark.parametrize("key", ["", "x" * 256])
def test_a_post_needs_a_key(world: World, key: str) -> None:
    refused = world.http.post("/v1/cases", json=ALERT, headers={"Idempotency-Key": key})
    assert (refused.status_code, refused.json()["code"]) == (400, "key_missing")


# Sign-in


def test_each_scope_opens_only_its_own_doors(world: World) -> None:
    case = world.start().json()["id"]
    calls: dict[str, list[tuple[str, str, Any]]] = {
        "cases.write": [("POST", "/v1/cases", ALERT), ("POST", f"/v1/cases/{case}/cancel", None)],
        "cases.approve": [("POST", f"/v1/cases/{case}/decision", {"answer": "clear"})],
        "agents.admin": [
            ("GET", "/admin/cases", None),
            ("GET", "/admin/dead-letters", None),
            ("POST", "/admin/releases/1.0.0/close", None),
            ("PUT", "/admin/callbacks/bank", {"url": "http://bank", "secret": "s" * 32}),
        ],
    }
    for scope in calls:
        others = " ".join(name for name in calls if name != scope)
        client = world.client("bank", others)
        for method, url, body in calls[scope]:
            refused = client.request(method, url, json=body)
            assert (refused.status_code, refused.json()["code"]) == (403, "scope_missing"), url
    assert world.get(case)["status"] == "paused"

    for scope in ("agents.admin", "cases.approve", "cases.write"):
        for method, url, body in reversed(calls[scope]):
            if "close" not in url:
                assert world.client("bank", scope).request(method, url, json=body).is_success, url


def test_the_scopes_come_from_the_release_of_the_case(world: World) -> None:
    case = world.start().json()["id"]
    new = world.add("2.0.0")
    new.cases._api = {
        "scopes": {"start": "alerts.write", "approve": "alerts.approve"},
        "rate_limit": "5/second",
    }
    new.cases.prepare()
    new.cases.open(after="1.0.0")

    assert world.http.post("/v1/cases", json=ALERT).status_code == 403
    assert world.client("bank", "alerts.write").post("/v1/cases", json=ALERT).status_code == 202
    assert world.answer(case).json()["status"] == "finished"
    assert world.limits[-1] == ("bank", "5/second")


def test_whoever_starts_cases_sees_only_its_own(world: World) -> None:
    case = world.start().json()["id"]
    owner, other = world.client("bank", "cases.write"), world.client("other", "cases.write")

    assert owner.get(f"/v1/cases/{case}").status_code == 200
    hidden = other.get(f"/v1/cases/{case}")
    unknown = other.get("/v1/cases/nothing")
    assert hidden.status_code == unknown.status_code == 404
    assert hidden.json()["detail"] == unknown.json()["detail"]
    assert other.post(f"/v1/cases/{case}/cancel").status_code == 404
    assert world.client("desk", "cases.approve").get(f"/v1/cases/{case}").status_code == 200
    assert world.client("desk", "").get(f"/v1/cases/{case}").status_code == 403


def test_bad_tokens_are_refused(world: World) -> None:
    identity = world.identity
    good = identity.token()
    stranger = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    claims = jwt.decode(good, options={"verify_signature": False})
    public = json.dumps(identity.keys["k1"].public_key().public_numbers().n)
    bad = {
        "nothing": "",
        "not a token": "Bearer abc",
        "another scheme": f"Basic {good}",
        "expired": f"Bearer {identity.token(exp=int(time.time()) - 60)}",
        "without an end": f"Bearer {identity.token(exp=None)}",
        "for another service": f"Bearer {identity.token(aud='account')}",
        "from another server": f"Bearer {identity.token(iss='http://elsewhere')}",
        "of nobody": f"Bearer {identity.token(azp=None)}",
        "changed": f"Bearer {good[:-10]}{'A' * 10}",
        "signed by a stranger": "Bearer "
        + jwt.encode(claims, stranger, algorithm="RS256", headers={"kid": "k1"}),
        "not signed": "Bearer " + jwt.encode(claims, "", algorithm="none"),
        "signed with the public key": "Bearer "
        + jwt.encode(claims, public, algorithm="HS256", headers={"kid": "k1"}),
        "the token between router and release": "Bearer secret",
    }
    for name, header in bad.items():
        for url in ("/v1/cases/x", "/admin/cases"):
            refused = world.http.get(url, headers={"Authorization": header})
            assert refused.status_code == 401, name
            assert refused.headers["WWW-Authenticate"] == "Bearer"


def test_a_caller_cannot_pretend_to_be_somebody_else(world: World) -> None:
    mine = world.client("other", "cases.write")
    started = mine.post("/v1/cases", json=ALERT, headers={"Agent-Client": "bank"}).json()

    assert mine.get(f"/v1/cases/{started['id']}").status_code == 200
    assert world.client("bank", "cases.write").get(f"/v1/cases/{started['id']}").status_code == 404


def test_keys_can_change_and_made_up_ones_cause_no_flood(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    identity = world.identity
    now = [1000.0]
    monkeypatch.setattr("runtime.service.signin.time.monotonic", lambda: now[0])
    sign_in = identity.sign_in()
    identity.keys["k2"] = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    old, new = f"Bearer {identity.token()}", f"Bearer {identity.token(kid='k2')}"
    del identity.keys["k2"]
    sign_in.caller(old)
    asked = identity.asked

    for _ in range(5):
        with pytest.raises(Refused, match="not valid here"):
            sign_in.caller(new)
    assert identity.asked == asked

    # The known key goes on working while the sign-in server is away.
    identity.is_up = False
    now[0] += 60
    with pytest.raises(Refused, match="not valid here"):
        sign_in.caller(new)
    assert sign_in.caller(old).client == "bank"

    down = identity.sign_in()
    with pytest.raises(Refused, match="sign-in is not available") as refused:
        down.caller(old)
    assert refused.value.status == 503


# Limits


def test_a_client_that_asks_too_often_has_to_wait() -> None:
    limiter, client = RedisLimiter(REDIS_URL, "test"), uuid4().hex
    for _ in range(3):
        limiter.take(client, "3/minute")

    with pytest.raises(Refused) as refused:
        limiter.take(client, "3/minute")

    assert refused.value.status == 429
    assert refused.value.retry_after in (19, 20)
    limiter.take(uuid4().hex, "3/minute")


def test_the_bucket_fills_up_again() -> None:
    limiter, client = RedisLimiter(REDIS_URL, "test"), uuid4().hex
    limiter.take(client, "1/second")
    with pytest.raises(Refused):
        limiter.take(client, "1/second")

    # The clock of a virtual machine may jump back, and then it takes a little longer.
    end = time.monotonic() + 8
    while True:
        time.sleep(1.05)
        try:
            return limiter.take(client, "1/second")
        except Refused:
            assert time.monotonic() < end, "it never fills up"


def test_without_redis_requests_still_pass() -> None:
    RedisLimiter("redis://127.0.0.1:1", "test").take("bank", "1/hour")


# Errors


def test_every_error_has_the_same_format(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_: Any) -> None:
        raise RuntimeError("password of the database")

    found = [
        world.http.get("/v1/cases/nothing"),
        world.http.get("/nowhere"),
        world.http.post("/v1/cases", json={"alert_id": 5}),
        world.http.post("/v1/cases", json=[1]),
        world.http.post("/v1/cases", content=b"x" * 1_000_001),
        world.http.put("/admin/callbacks/bank", json={"url": "http://x", "secret": "hunter2"}),
    ]
    monkeypatch.setattr(world.callbacks, "dead", broken)
    found.append(world.http.get("/admin/dead-letters"))

    assert [each.status_code for each in found] == [404, 404, 422, 422, 413, 422, 500]
    for each in found:
        assert each.headers["Content-Type"] == "application/problem+json"
        said = each.json()
        assert said.keys() == {"type", "title", "status", "detail", "code", "trace_id"}
        assert (said["status"], len(said["trace_id"])) == (each.status_code, 32)
        assert "hunter2" not in each.text and "password" not in each.text


# Callbacks

SECRET = "0123456789" * 4


def register(world: World) -> None:
    address = {"url": "http://bank/callbacks", "secret": SECRET}
    assert world.http.put("/admin/callbacks/bank", json=address).status_code == 204


def deliver(world: World) -> list[dict[str, Any]]:
    while world.callbacks.deliver():
        pass
    return [json.loads(request.content) for request in world.received]


def test_a_client_is_told_about_every_change_of_its_cases(world: World) -> None:
    register(world)
    case = world.start().json()["id"]
    world.answer(case)
    cancelled = world.start().json()["id"]
    world.http.post(f"/v1/cases/{cancelled}/cancel")
    world.client("nobody-registered").post("/v1/cases", json=ALERT)
    world.up["1.0.0"].work()

    events = deliver(world)

    assert [(each["case"], each["type"]) for each in events] == [
        (case, "case.paused"),
        (case, "case.finished"),
        (cancelled, "case.paused"),
        (cancelled, "case.cancelled"),
    ]
    assert len({each["id"] for each in events}) == 4
    assert events[0].keys() == {"id", "type", "case", "status", "step", "release", "at"}
    [sent, *_] = world.received
    at, signed = (part.split("=")[1] for part in sent.headers["Agent-Signature"].split(","))
    assert abs(int(at) - time.time()) < 10
    wanted = hmac.new(SECRET.encode(), f"{at}.".encode() + sent.content, hashlib.sha256)
    assert signed == wanted.hexdigest()
    assert count(world, "callback_outbox") == 0


def test_a_callback_that_fails_is_tried_again_and_then_kept(world: World) -> None:
    register(world)
    case = world.start().json()["id"]
    world.receiver_says = 302

    assert len(deliver(world)) == 3  # Once, and again after each of the two delays.

    [letter] = world.http.get("/admin/dead-letters").json()["dead_letters"]
    assert (letter["kind"], letter["case"], letter["reason"]) == ("callback", case, "HTTP 302")
    world.receiver_says = 204
    replay = f"/admin/dead-letters/{letter['id']}/replay"
    assert world.http.post(replay).status_code == 202
    assert len({each["id"] for each in deliver(world)}) == 1
    assert world.http.get("/admin/dead-letters").json()["dead_letters"] == []
    assert world.http.post(replay).status_code == 404


def test_a_failed_case_is_a_dead_letter_until_it_goes_on(world: World) -> None:
    case = world.start().json()["id"]
    bank = world.up["1.0.0"].bank
    bank.fail = True
    failed = world.answer(case).json()
    assert (failed["status"], failed["reason"]) == ("failed", "RuntimeError")

    [letter] = world.http.get("/admin/dead-letters").json()["dead_letters"]
    bank.fail = False
    replayed = world.http.post(f"/admin/dead-letters/{letter['id']}/replay")

    assert world.done(replayed).json()["status"] == "finished"
    assert world.http.get("/admin/dead-letters").json()["dead_letters"] == []
    assert len(set(bank.keys)) == 1


@pytest.mark.parametrize("url", ["file:///etc/passwd", "bank", "http://", "http://a:b@bank/"])
def test_a_callback_address_must_be_a_plain_web_address(world: World, url: str) -> None:
    address = {"url": url, "secret": SECRET}
    assert world.http.put("/admin/callbacks/bank", json=address).status_code == 422


def test_the_event_is_saved_with_the_change_or_not_at_all(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    register(world)
    accepted = world.http.post("/v1/cases", json=ALERT)
    release: Running = world.up["1.0.0"]

    def broken(*_: Any) -> None:
        raise RuntimeError

    with monkeypatch.context() as patch:
        patch.setattr(release.cases, "_tell", broken)
        with pytest.raises(RuntimeError):
            release.cases.work()
    assert world.get(accepted.json()["id"])["status"] == "running"
    assert count(world, "callback_outbox") == 0

    expire(world.pool, world.agent)
    release.work()
    assert world.get(accepted.json()["id"])["status"] == "paused"
    assert count(world, "callback_outbox") == 1


def test_old_keys_are_forgotten(world: World, pool: Pool) -> None:
    world.http.post("/v1/cases", json=ALERT)
    world.http.post("/v1/cases", json=ALERT)
    with pool.connection() as db:
        db.execute(
            "UPDATE idempotency_keys SET created_at = now() - interval '2 days'"
            " WHERE ctid = (SELECT min(ctid) FROM idempotency_keys WHERE agent = %s)",
            [world.agent],
        )
    world.callbacks._forget_keys()
    assert count(world, "idempotency_keys") == 1
