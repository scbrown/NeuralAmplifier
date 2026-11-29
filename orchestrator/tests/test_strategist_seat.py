"""The strategist seat, end to end and offline (aegis-8fye.8 slice 3; roadmap step 7's exit).

No game and no model: a scripted strategist on seat X's token opens a commitment at turn T with a
directive, the cadence rings a review at T+10, ``GET /agent/review`` shows the commitment open,
the strategist installs a plan selecting a skill because of it, and the review that closes reads
``acted`` with the plan's id and the cited key, from the review route and from the ledger alone.
Seat Y's token sees none of it and cannot cite it.

The seat table is the documented example, ``docs/examples/st-crew-strategist.toml``, so the
example cannot drift from what ``load`` accepts.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from neural_amplifier.agent_brain import AgentBrain
from neural_amplifier.config import Seat, load
from neural_amplifier.contract import Action, WorldView
from neural_amplifier.doorbell import Doorbell, parse_command, review_sentence
from neural_amplifier.pending import DecisionQueue
from neural_amplifier.seats import SEAT_HEADER, SeatRouter, build_reflex
from neural_amplifier.service import create_app

EXAMPLE = Path(__file__).resolve().parents[2] / "docs" / "examples" / "st-crew-strategist.toml"
X, Y = 3, 5
T = 1


class RecordingBell(Doorbell):
    """Records the review ids it is rung with; delivers nothing."""

    def __init__(self) -> None:
        super().__init__(target="", enabled=False)
        self.rung: list[str] = []

    def ring_review(self, review_id: str) -> bool:
        self.rung.append(review_id)
        return True


def view(turn: int, faction: int = X) -> WorldView:
    return WorldView(
        engine="thinker",
        scope="base",
        turn=turn,
        faction="Gaians",
        faction_id=faction,
        surface_id="base.production",
        action_space=[Action(id="facility:4", action="Recycling Tanks")],
        metrics={"energy_reserves": 120},
    )


def _body(turn: int, faction: int = X) -> dict[str, Any]:
    return view(turn, faction).model_dump(mode="json", exclude_none=True)


def test_the_documented_example_seats_an_st_crew_strategist() -> None:
    seats = load(EXAMPLE).seats
    assert seats[X] == Seat(X, "st-crew", "agent", strategist="agent")
    assert seats[Y].principal == "claude-code" and seats[Y].strategist == "none"
    # The documented doorbell template parses, and a review rings it with the fixed sentence
    # and the review id only.
    text = EXAMPLE.read_text()
    template = next(
        line.split("=", 1)[1].strip().strip("'")
        for line in text.splitlines()
        if "NA_DOORBELL_CMD=" in line
    )
    argv = parse_command(template)
    assert argv[:3] == ["st", "inbox", "-d"]
    message = review_sentence("review-g1-s3-t11")
    assert message.endswith("[review-g1-s3-t11]")
    # The example quotes the sentence the doorbell really sends.
    quoted = " ".join(
        line.removeprefix("#").strip()
        for line in text.splitlines()
        if line.startswith("#   ") and "NA_DOORBELL_CMD" not in line
    )
    assert message.replace("[review-g1-s3-t11]", "[review-<game>-s3-t<turn>]") in quoted


@pytest.fixture
def seated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("NA_ALLOW_BLIND", "1")
    monkeypatch.setenv("NA_RUN_DIR", str(tmp_path))
    monkeypatch.setenv("NA_REVIEW_EVERY", "10")
    monkeypatch.delenv("NA_TMUX_TARGET", raising=False)
    monkeypatch.delenv("NA_DOORBELL_CMD", raising=False)
    queue = DecisionQueue()
    seats = load(EXAMPLE).seats

    def build(seat: Seat):
        if seat.reflex == "agent":
            return AgentBrain(queue=queue, doorbell=Doorbell(target="", enabled=False), timeout=10)
        return build_reflex(seat)

    router = SeatRouter(seats, build=build)
    app = create_app(brain=router)
    bell = RecordingBell()
    app.state.reviews.doorbell = bell
    tokens = app.state.seat_tokens.tokens
    heads = {X: {SEAT_HEADER: tokens[X]}, Y: {SEAT_HEADER: tokens[Y]}}
    return app, TestClient(app), heads, queue, router, bell


def _hold(client: TestClient, queue: DecisionQueue, turn: int, h: dict[str, str]):
    """Post a decision for seat X on a thread and claim it, so a directive can attach to it."""
    results: dict[str, Any] = {}
    thread = threading.Thread(
        target=lambda: results.update(r=client.post("/decide", json=_body(turn))), daemon=True
    )
    thread.start()
    deadline = time.monotonic() + 5
    while not queue.waiting() and time.monotonic() < deadline:
        time.sleep(0.01)
    pending = queue.waiting()[0]
    claimed = client.post("/agent/next", json={"wait": 0}, headers=h).json()
    assert claimed["decision_id"] == pending.id
    return pending, thread, results


def _answer(client, h, pending, thread, results) -> None:
    r = client.post(
        "/agent/submit", headers=h, json={"decision_id": pending.id, "action_id": "facility:4"}
    )
    assert r.status_code == 200, r.text
    thread.join(5)
    assert results["r"].status_code == 200


def _play(client: TestClient, turns: range) -> None:
    for t in turns:
        assert client.post("/decide", json=_body(t)).status_code == 200


def _join(app) -> None:
    for t in app.state.reviews.threads:
        t.join(timeout=10)


def test_commitment_opened_at_t_reviewed_at_t_plus_10_and_a_skill_selected_because_of_it(
    seated,
) -> None:
    app, client, h, queue, router, bell = seated

    # Turn T: the strategist opens a commitment with a directive.
    held = _hold(client, queue, T, h[X])
    r = client.post(
        "/agent/directive",
        headers=h[X],
        json={
            "decision_id": held[0].id,
            "id": "d-hold",
            "intent": "keep energy up while holding the north",
            "metric": "energy_reserves",
            "comparator": "hold",
            "commitment": {
                "key": "hold.north",
                "text": "hold the northern bases",
                "from_turn": T,
                "until_turn": T + 40,
            },
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["commitment"]["via"] == "directive"
    assert r.json()["commitment"]["ref"] == "d-hold"
    _answer(client, h[X], *held)

    # Turns T+1 .. T+10: the reflex answers fast; the cadence rings at T+10.
    router.drivers[X].timeout = 0.01
    _play(client, range(T + 1, T + 11))
    review_id = f"review-{app.state.orchestrator.game_id}-s{X}-t{T + 10}"
    _join(app)
    assert bell.rung == [review_id]

    ctx = client.get("/agent/review", headers=h[X]).json()
    assert ctx["review"]["id"] == review_id and ctx["review"]["turn"] == T + 10
    [open_c] = ctx["open_commitments"]
    assert open_c["key"] == "hold.north" and open_c["from_turn"] == T

    # Seat Y sees none of it, and cannot cite X's commitment.
    y_ctx = client.get("/agent/review", headers=h[Y])
    assert y_ctx.status_code == 200
    assert y_ctx.json()["review"] is None
    assert y_ctx.json()["open_commitments"] == [] and y_ctx.json()["recent_reviews"] == []
    assert "hold.north" not in y_ctx.text and review_id not in y_ctx.text
    refused = client.post(
        "/agent/plan",
        headers=h[Y],
        json={
            "turn": T + 10,
            "entries": [],
            "skill_selection": {"skill": "defend_north", "commitment": "hold.north"},
        },
    )
    assert refused.status_code == 422 and "not an open commitment" in refused.text
    assert client.get("/agent/plan", headers=h[Y]).json()["count"] == 0  # nothing installed

    # Turn T+10: the strategist answers the review with a plan selecting a skill because of it.
    r = client.post(
        "/agent/plan",
        headers=h[X],
        json={
            "turn": T + 10,
            "entries": [],
            "skill_selection": {"skill": "defend_north", "commitment": "hold.north"},
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["skill_selection"] == {
        "skill": "defend_north",
        "commitment": "hold.north",
        "review_id": review_id,
    }

    # The review closes when the next falls due, at T+20, and is recorded acted.
    _play(client, range(T + 11, T + 21))
    _join(app)
    ctx = client.get("/agent/review", headers=h[X]).json()
    [done] = [rv for rv in ctx["recent_reviews"] if rv["review_id"] == review_id]
    assert done["outcome"] == "acted" and done["turn"] == T + 10
    assert done["plans"] == [f"plan:turn{T + 10}"]
    assert done["selections"] == [
        {
            "via": "plan",
            "ref": f"plan:turn{T + 10}",
            "skill": "defend_north",
            "commitment": "hold.north",
        }
    ]

    # And from the ledger alone: opened at T by d-hold, reviewed at T+10, skill selected for it.
    ledger = app.state.ledgers.ledger("st-crew")
    [c] = ledger.history("hold.north")
    assert (c.from_turn, c.via, c.ref, c.status) == (T, "directive", "d-hold", "open")
    [rec] = [rv for rv in ledger.reviews() if rv.review_id == review_id]
    assert rec.outcome == "acted" and rec.turn == T + 10
    [sel] = rec.selections
    assert (sel.via, sel.ref, sel.skill, sel.commitment) == (
        "plan",
        f"plan:turn{T + 10}",
        "defend_north",
        "hold.north",
    )
    # Seat Y's ledger is another identity's, and holds none of it.
    assert app.state.ledgers.ledger("claude-code").reviews() == []
    assert app.state.ledgers.ledger("claude-code").commitments() == []


def test_a_directive_carries_its_skill_selection_onto_the_open_review(seated) -> None:
    app, client, h, queue, router, _ = seated
    r = client.post(
        "/agent/plan",
        headers=h[X],
        json={
            "turn": T,
            "entries": [],
            "commitment": {"key": "hold.north", "text": "hold", "from_turn": T, "until_turn": 9},
            # A selection may cite the commitment its own write attaches.
            "skill_selection": {"skill": "defend_north", "commitment": "hold.north"},
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["skill_selection"]["review_id"] is None  # no review open at T
    router.drivers[X].timeout = 0.01
    _play(client, range(T, T + 11))  # rings at T+10
    router.drivers[X].timeout = 10
    held = _hold(client, queue, T + 11, h[X])
    r = client.post(
        "/agent/directive",
        headers=h[X],
        json={
            "decision_id": held[0].id,
            "id": "d-north",
            "intent": "keep energy up",
            "metric": "energy_reserves",
            "comparator": "hold",
            "skill_selection": {"skill": "defend_north", "commitment": "hold.north"},
        },
    )
    assert r.status_code == 200, r.text
    review_id = r.json()["skill_selection"]["review_id"]
    assert review_id is not None and review_id.endswith(f"-s{X}-t{T + 10}")
    _answer(client, h[X], *held)
    router.drivers[X].timeout = 0.01
    _play(client, range(T + 12, T + 21))
    _join(app)
    [rec] = [
        rv for rv in app.state.ledgers.ledger("st-crew").reviews() if rv.review_id == review_id
    ]
    assert rec.outcome == "acted" and rec.directives == ("d-north",)
    assert [(s.via, s.ref, s.commitment) for s in rec.selections] == [
        ("directive", "d-north", "hold.north")
    ]


@pytest.mark.parametrize(
    "selection, status, text",
    [
        ({"skill": "defend_north", "commitment": "no.such"}, 422, "not an open commitment"),
        ({"skill": "Bad Name"}, 422, "not a skill name"),
        ({"skill": "defend_north", "commitment": "Bad Key"}, 422, "is not a key"),
        ("defend_north", 422, "must be an object"),
    ],
)
def test_a_bad_skill_selection_is_refused_before_the_write(
    seated, selection: object, status: int, text: str
) -> None:
    _, client, h, *_ = seated
    r = client.post(
        "/agent/plan",
        headers=h[X],
        json={"turn": 4, "entries": [], "skill_selection": selection},
    )
    assert r.status_code == status and text in r.text, r.text
    assert client.get("/agent/plan", headers=h[X]).json()["count"] == 0


def test_a_selection_naming_a_skill_the_seats_book_lacks_is_refused(seated) -> None:
    app, client, h, *_ = seated
    app.state.seat_skills[X] = app.state.skills.seat("st-crew", app.state.skill_game)
    r = client.post(
        "/agent/plan",
        headers=h[X],
        json={"turn": 4, "entries": [], "skill_selection": {"skill": "defend_north"}},
    )
    assert r.status_code == 422 and "no skill 'defend_north'" in r.text, r.text


def test_a_selection_without_a_seat_token_is_refused(seated) -> None:
    _, client, *_ = seated
    r = client.post(
        "/agent/plan",
        json={"turn": 4, "entries": [], "skill_selection": {"skill": "defend_north"}},
    )
    assert r.status_code == 401
