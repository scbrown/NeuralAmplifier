"""A proposal is not an order: only its own seat can approve, override or refuse it."""

from __future__ import annotations

import threading
import time

import pytest
from fastapi.testclient import TestClient

from neural_amplifier.brain import ScriptedBrain
from neural_amplifier.config import ConfigError, Seat, load
from neural_amplifier.contract import Choice, Orders
from neural_amplifier.copilot import CopilotBrain
from neural_amplifier.orchestrator import Orchestrator
from neural_amplifier.pending import NotClaimable
from neural_amplifier.seats import SEAT_HEADER, SeatRouter, build_reflex
from neural_amplifier.service import create_app
from neural_amplifier.spend import SpendLedger


def proposal():
    return ScriptedBrain(
        chooser=lambda _view: Orders(
            choices=[Choice(action_id="a1", reason="A proposed action, not yet applied")],
            notes="<script>untrusted proposal</script>",
            cost_usd=0.03,
        )
    )


def wait_review(driver):
    until = time.monotonic() + 3
    while time.monotonic() < until:
        rows = driver.reviews()
        if rows:
            return rows[0]
        time.sleep(0.005)
    raise AssertionError("copilot did not publish its proposal")


@pytest.fixture
def seated(tmp_path, monkeypatch, thinker_base):
    monkeypatch.setenv("NA_ALLOW_BLIND", "1")
    monkeypatch.setenv("NA_RUN_DIR", str(tmp_path))
    drivers = {fid: CopilotBrain(proposal(), timeout=3) for fid in (3, 5)}
    router = SeatRouter(
        {fid: Seat(fid, f"seat-{fid}", "copilot") for fid in drivers},
        build=lambda seat: drivers[seat.faction_id],
    )
    app = create_app(brain=router)
    client = TestClient(app)
    responses = {}
    view = thinker_base.model_copy(update={"faction_id": 3})
    worker = threading.Thread(
        target=lambda: responses.update(response=client.post("/decide", json=view.model_dump())),
        daemon=True,
    )
    worker.start()
    row = wait_review(drivers[3])
    yield app, client, drivers, responses, row
    drivers[3].queue.abandon(row["id"], "test cleanup")
    worker.join(timeout=4)
    assert not worker.is_alive()


def headers(app, faction=3):
    return {SEAT_HEADER: app.state.seat_tokens.tokens[faction]}


@pytest.mark.parametrize(
    ("action", "expected"), [("approve", "a1"), ("override", "a2"), ("refuse", None)]
)
def test_owner_review_passes_through_real_decision_loop(seated, action, expected):
    app, client, _, responses, row = seated
    read = client.get("/dashboard/api/copilot", headers=headers(app)).json()
    assert (
        read["can_review"] and read["proposals"][0]["proposal"]["choices"][0]["action_id"] == "a1"
    )
    result = client.post(
        "/dashboard/api/copilot/review",
        headers=headers(app),
        json={
            "decision_id": row["id"],
            "action": action,
            "action_id": "a2",
            "reason": "Human choice",
        },
    )
    assert result.status_code == 200 and result.json()["outcome"] is not None
    until = time.monotonic() + 2
    while "response" not in responses and time.monotonic() < until:
        time.sleep(0.005)
    answer = responses["response"].json()
    assert [c["action_id"] for c in answer["choices"]] == (
        ["a4"] if expected is None else [expected]
    )
    if expected is None:
        assert answer["degraded"]
    else:
        assert "Copilot" in answer["notes"]
    assert client.get("/dashboard/api/copilot", headers=headers(app)).json()["proposals"] == []
    assert (
        client.post(
            "/dashboard/api/copilot/review",
            headers=headers(app),
            json={
                "decision_id": row["id"],
                "action": "approve",
            },
        ).status_code
        == 409
    )


def test_no_token_wrong_seat_and_spectator_cannot_answer(seated):
    app, client, drivers, _, row = seated
    body = {"decision_id": row["id"], "action": "approve", "faction_id": 3}
    assert client.get("/dashboard/api/copilot").status_code == 401
    assert client.get("/dashboard/api/copilot", headers={SEAT_HEADER: "forged"}).status_code == 401
    assert client.get("/dashboard/api/copilot", headers=headers(app, 5)).json()["proposals"] == []
    assert (
        client.post("/dashboard/api/copilot/review", headers=headers(app, 5), json=body).status_code
        == 409
    )
    spectator = app.state.viewers.spectator
    observed = client.get("/dashboard/api/copilot", headers={SEAT_HEADER: spectator}).json()
    assert not observed["can_review"] and len(observed["proposals"]) == 1
    assert app.state.run_record.observer_spoiled_at is not None
    assert (
        client.post(
            "/dashboard/api/copilot/review", headers={SEAT_HEADER: spectator}, json=body
        ).status_code
        == 403
    )
    assert client.post("/dashboard/api/copilot/review", json=body).status_code == 403
    assert drivers[3].reviews()  # failed attempts left the proposal pending
    assert client.post("/agent/submit", headers=headers(app), json=body).status_code == 404


def test_illegal_override_is_refused_without_consuming_review(seated):
    app, client, drivers, _, row = seated
    result = client.post(
        "/dashboard/api/copilot/review",
        headers=headers(app),
        json={
            "decision_id": row["id"],
            "action": "override",
            "action_id": "not-offered",
        },
    )
    assert result.status_code == 422 and drivers[3].reviews()


def test_timeout_and_refused_proposal_keep_billing_and_native_fallback(thinker_base):
    proposer = proposal()
    proposer.paid = True
    brain = CopilotBrain(proposer, timeout=0.01)
    assert brain.paid
    result = Orchestrator(brain, repair_attempts=0).decide(thinker_base)
    assert result.orders.degraded and [c.action_id for c in result.orders.choices] == ["a4"]
    assert "copilot review timed out" in result.record.degrade_reason
    assert result.record.cost_usd == 0.03 and brain.reviews() == []


def test_proposal_generation_uses_the_same_engine_deadline(thinker_base):
    def slow(_view):
        time.sleep(0.03)
        return Orders(choices=[Choice(action_id="a1")], cost_usd=0.02)

    brain = CopilotBrain(ScriptedBrain(chooser=slow))
    view = thinker_base.model_copy(update={"decision_deadline_ms": 10})
    result = Orchestrator(brain, repair_attempts=0).decide(view)
    assert result.orders.degraded and brain.reviews() == []
    assert "exhausted the review deadline" in result.record.degrade_reason
    assert result.record.cost_usd == 0.02


def test_copilot_config_defaults_to_free_proposals_and_requires_explicit_paid_driver(tmp_path):
    path = tmp_path / "na.toml"
    path.write_text('[seats.3]\nprincipal="human"\nreflex="copilot"\n')
    seat = load(path).seats[3]
    driver = build_reflex(seat)
    assert isinstance(driver, CopilotBrain) and not driver.paid
    for value in ('"unknown"', "[]"):
        path.write_text('[seats.3]\nprincipal="human"\nreflex="copilot"\ncopilot_proposer=' + value)
        with pytest.raises(ConfigError, match="copilot_proposer"):
            load(path)


def test_paid_copilot_respects_the_existing_spend_ceiling(thinker_base):
    proposer = proposal()
    proposer.paid = True
    brain = CopilotBrain(proposer)
    result = Orchestrator(brain, spend=SpendLedger(default_budget=0)).decide(thinker_base)
    assert result.orders.degraded and "spend-ceiling" in result.record.degrade_reason
    assert proposer.calls == [] and brain.reviews() == []


def test_engine_deadline_expires_the_review_and_late_approval_is_refused(thinker_base):
    brain = CopilotBrain(proposal())
    view = thinker_base.model_copy(update={"faction_id": 3, "decision_deadline_ms": 500})
    result = {}
    worker = threading.Thread(target=lambda: result.update(value=Orchestrator(brain).decide(view)))
    worker.start()
    row = wait_review(brain)
    worker.join(timeout=1)
    assert not worker.is_alive() and result["value"].orders.degraded
    with pytest.raises(NotClaimable, match="no open copilot proposal"):
        brain.review(row["id"], 3, "approve")
