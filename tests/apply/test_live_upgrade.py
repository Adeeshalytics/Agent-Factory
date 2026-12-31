"""Twelve cases wait for an analyst while the agent is upgraded, in Docker, with the real bank."""

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx

from runtime.signin import ClientSignIn
from tests.agents.test_through_the_bank import BANK_URL
from tests.apply.live import TOKEN_URL, Demo, bank_count, demo, docker, forge, sanctions

__all__ = ["demo", "sanctions"]


def check_the_doors(demo: Demo) -> None:
    """Sign-in, repeated requests, cancelling and callbacks, with nothing played by the test."""
    assert httpx.post(f"{demo.url}/v1/cases", json={"alert_id": demo.alert}).status_code == 401
    refused = demo.analyst.post("/v1/cases", {"alert_id": demo.alert})
    assert (refused.status_code, refused.json()["code"]) == (403, "scope_missing")
    assert demo.bank.get("/admin/cases").status_code == 403

    admin = {"Authorization": f"Bearer {ClientSignIn(TOKEN_URL, 'forge', 'local-forge').token()}"}
    address = {
        "url": "http://mock-bank:8080/callbacks",
        "secret": "local-callback-secret-0123456789",
    }
    registered = httpx.put(f"{demo.url}/admin/callbacks/bank", json=address, headers=admin)
    assert registered.status_code == 204, registered.text

    first, again = (demo.bank.post("/v1/cases", {"alert_id": demo.alert}, "k-1") for _ in "ab")
    assert (first.status_code, first.text) == (202, again.text)
    case = first.json()["id"]
    assert demo.settled(case)["status"] == "paused"
    assert demo.bank.post(f"/v1/cases/{case}/cancel").json()["status"] == "cancelled"

    end = time.monotonic() + 20
    heard: list[str] = []
    while len(heard) < 2 and time.monotonic() < end:
        time.sleep(0.2)
        events = httpx.get(f"{BANK_URL}/callbacks").json()
        heard = [event["type"] for event in events if event["case"] == case]
    assert heard == ["case.paused", "case.cancelled"]
    forged = {"Agent-Signature": f"t={int(time.time())},v1={'0' * 64}"}
    body = {"id": "x", "case": case, "type": "case.finished"}
    assert httpx.post(f"{BANK_URL}/callbacks", json=body, headers=forged).status_code == 401


def test_twelve_paused_cases_survive_an_upgrade(demo: Demo) -> None:
    demo.alert = "alert-3"
    # The first release
    demo.release()
    assert "is the first release" in demo.plan().stdout
    first = demo.apply()
    assert first.exit_code == 0, first.output
    check_the_doors(demo)
    with ThreadPoolExecutor(6) as many:
        waiting = list(many.map(demo.start, range(12)))
    opened_before = bank_count(demo)

    # A rename that nobody declared
    demo.edit("analyst_check", "human_review")
    demo.edit("version: 1.0.0", "version: 2.0.0")
    bad = demo.plan()
    assert bad.exit_code == 2
    assert "12 of 12 paused cases wait there and cannot resume" in bad.stdout

    # Declared, but built for a tool that the server does not offer: found by the smoke test
    demo.edit("\nguardrails", "\nmoves: [{from: analyst_check, to: human_review}]\n\nguardrails")
    demo.edit("The customer an alert is about.", "Another tool.", "tools/bank.json")
    demo.release()
    tested = demo.plan()
    assert "SAFE       300 of 300 scenario runs pass (was 300)" in tested.stdout, tested.output
    assert tested.exit_code == 0
    failed = demo.apply()
    assert failed.exit_code == 1, failed.output
    assert 'tool "get_customer" is not the one this release was built for' in failed.stderr
    assert "closing" not in failed.stdout
    assert demo.answer(waiting[0], "escalate")["status"] == "finished"

    # A worse prompt, next to the release that is running
    prompt = demo.spec.parent / "prompts" / "assess.md"
    good_prompt = prompt.read_text(encoding="utf-8")
    prompt.write_text("Rate the fraud risk of this alert.", encoding="utf-8")
    worse = demo.plan()
    assert worse.exit_code == 2, worse.output
    assert 'BLOCKED    prompt changed in "assess"' in worse.stdout
    prompt.write_text(good_prompt, encoding="utf-8")

    # The good upgrade
    demo.edit("Another tool.", "The customer an alert is about.", "tools/bank.json")
    demo.edit("version: 2.0.0", "version: 2.0.1")
    demo.release()
    good = demo.plan()
    assert good.exit_code == 0, good.output
    assert 'Waiting cases: 11 at "analyst_check"' in good.stdout
    done = demo.apply()
    assert done.exit_code == 0, done.output

    late = demo.start()
    assert demo.analyst.get(f"/v1/cases/{late}").json()["step"] == "human_review"
    answers = ["escalate"] * 7 + ["clear"] * 4
    named = (f"--filter=label=agent.name={demo.name}", "--filter=label=agent.version=2.0.1")
    workers = docker("ps", "-q", *named).split()
    assert len(workers) == 2
    with ThreadPoolExecutor(6) as many:
        going_on = many.map(demo.answer, waiting[1:], answers)
        docker("kill", workers[0])
        finished = list(going_on)
    assert docker("ps", "-q", *named).split() == workers[1:]
    assert {(case["status"], case["release"]) for case in finished} == {("finished", "2.0.1")}
    assert bank_count(demo) == opened_before + 8

    # Every write was approved, and the log of both releases is one unbroken chain.
    log = forge("audit", demo.url, "--case", waiting[1], env=demo.environment)
    assert log.exit_code == 0, log.output
    assert "release 2.0.1, step analyst_check, answer escalate, client analyst" in log.stdout
    assert "case.started      release 1.0.0" in log.stdout and "write.approved" in log.stdout

    # An answer that somebody disagrees with becomes a scenario.
    asked = [str(demo.spec), waiting[1], "--url", demo.url, "--name", "lunch-was-fraud"]
    added = forge("add-scenario", *asked, input="high\n\ny\ny\n")
    assert added.exit_code == 0, added.output
    assert "it fails now: risk is low, not high" in added.stdout
    written = (demo.spec.parent / "scenarios" / "lunch-was-fraud.yaml").read_text()
    assert "Lunch" not in written
    assert "amount: 12.5" in written


def test_a_change_that_cannot_be_declared_runs_beside_the_old_release(demo: Demo) -> None:
    demo.release()
    demo.plan()
    first = demo.apply()
    assert first.exit_code == 0, first.output
    with ThreadPoolExecutor(6) as many:
        waiting = list(many.map(demo.start, range(6)))
    opened_before = bank_count(demo)

    # Every waiting case holds a risk that the new release refuses to read.
    demo.edit("[low, medium, high]", "[low, high]")
    extension = next(demo.spec.parent.glob("*/extensions/fake_model.py"))
    demo.edit('"medium"', '"high"', str(extension.relative_to(demo.spec.parent)))
    demo.edit("version: 1.0.0", "version: 2.0.0")
    blocked = demo.plan()
    assert blocked.exit_code == 2
    assert 'state field "risk" no longer allows medium' in blocked.stdout
    assert "add --side-by-side" in blocked.stdout

    demo.release()
    assert demo.plan("--side-by-side", "--no-scenarios").exit_code == 3
    # Callers go on all the while.
    done, late = threading.Event(), []

    def keep_calling() -> None:
        while not done.is_set():
            late.append(demo.start())

    with ThreadPoolExecutor(1) as caller:
        calling = caller.submit(keep_calling)
        try:
            switched = demo.apply("--accept-warnings")
        finally:
            done.set()
        calling.result()
    assert switched.exit_code == 0, switched.output
    late.append(demo.start())

    started_by = {case: demo.analyst.get(f"/v1/cases/{case}").json()["release"] for case in late}
    assert set(started_by.values()) == {"1.0.0", "2.0.0"}
    assert "1.0.0     draining" in forge("status", demo.url).stdout
    everything = [*waiting, *late]
    with ThreadPoolExecutor(6) as many:
        finished = list(many.map(demo.answer, everything, ["escalate"] * len(everything)))
    assert {case["status"] for case in finished} == {"finished"}
    owners = {case["id"]: case["release"] for case in finished}
    assert owners == {**dict.fromkeys(waiting, "1.0.0"), **started_by}
    assert bank_count(demo) == opened_before + len(everything)

    # Nobody told the old release to stop.
    end = time.monotonic() + 30
    old = (
        "ps",
        "-q",
        "--filter=label=agent.version=1.0.0",
        f"--filter=label=agent.name={demo.name}",
    )
    while docker(*old) and time.monotonic() < end:
        time.sleep(0.5)
    assert docker(*old) == ""
    assert "1.0.0" not in forge("status", demo.url).stdout
    assert demo.analyst.get(f"/v1/cases/{waiting[0]}").json()["status"] == "finished"
