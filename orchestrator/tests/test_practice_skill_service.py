"""Game-free coverage of the candidate and fixture sampling paths."""

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from neural_amplifier.brain import ScriptedBrain
from neural_amplifier.config import Seat
from neural_amplifier.contract import Action, WorldView
from neural_amplifier.practice_game import parse_arms
from neural_amplifier.seats import SEAT_HEADER, SeatRouter
from neural_amplifier.service import create_app
from neural_amplifier.skills import SkillBrain, SkillStore, _skill_to_json


@pytest.fixture
def candidate(tmp_path, monkeypatch):
    monkeypatch.setenv("NA_ALLOW_BLIND", "1")
    monkeypatch.setenv("NA_RUN_DIR", str(tmp_path))
    monkeypatch.setenv("NA_CONFIG", str(tmp_path / "absent.toml"))
    skill = SkillStore().save(
        "trial_candidate",
        "unrelated prose",
        'def on_decision(view):\n    return choose(view["action_space"][-1]["id"], "candidate ran")\n',
    )
    path = tmp_path / "candidate.json"
    path.write_text(json.dumps(_skill_to_json(skill)))
    return path, skill


def view(turn=42, faction=3):
    return WorldView(
        engine="thinker",
        scope="turn",
        faction="Gaians",
        faction_id=faction,
        surface_id="faction.research",
        turn=turn,
        metrics={"energy_reserves": 81, "energy_income": 7, "base_count": 3},
        action_space=[Action(id="tech:1", action="first"), Action(id="tech:2", action="last")],
    ).model_dump(mode="json", exclude_none=True)


@pytest.mark.parametrize("seated", [False, True])
def test_candidate_answers_through_http_after_library_wiring(candidate, monkeypatch, seated):
    path, skill = candidate
    monkeypatch.setenv("NA_PRACTICE_SKILL", str(path))
    brain = (
        SeatRouter({3: Seat(3, "player", "scripted"), 4: Seat(4, "other", "scripted")})
        if seated
        else ScriptedBrain()
    )
    app = create_app(brain=brain)
    client = TestClient(app)
    for fid in [3, 4] if seated else [3]:
        response = client.post("/decide", json=view(faction=fid))
        assert response.status_code == 200, response.text
        assert "candidate ran" in response.text
        driver = brain.drivers[fid] if seated else app.state.orchestrator.brain
        assert isinstance(driver, SkillBrain)
        assert driver.last_skill.hash == skill.hash
        assert driver.last_skill.status == "candidate"
    if seated:
        headers = {SEAT_HEADER: app.state.seat_tokens.tokens[3]}
        assert (
            client.get("/practice/metrics?turn=42&faction_id=4", headers=headers).status_code == 403
        )
        assert client.get("/practice/metrics?turn=42", headers=headers).json()["faction_id"] == 3
        # Seat mode: an anonymous read is refused, even for a faction that exists.
        assert client.get("/practice/metrics?turn=42&faction_id=3").status_code == 401
        assert client.get("/practice/metrics?turn=42").status_code == 401


@pytest.mark.parametrize("bad", ["missing", "directory", "json", "hash"])
def test_bad_candidate_refuses_startup(candidate, monkeypatch, bad):
    path, _ = candidate
    if bad == "missing":
        path.unlink()
    elif bad == "directory":
        path = path.parent
    elif bad == "json":
        path.write_text("{")
    else:
        raw = json.loads(path.read_text())
        raw["code"] += "\n# changed"
        path.write_text(json.dumps(raw))
    monkeypatch.setenv("NA_PRACTICE_SKILL", str(path))
    with pytest.raises(ValueError, match="NA_PRACTICE_SKILL"):
        create_app(brain=ScriptedBrain())


def test_unset_preserves_brain_and_exposes_no_metrics(candidate, monkeypatch):
    monkeypatch.delenv("NA_PRACTICE_SKILL", raising=False)
    brain = ScriptedBrain()
    app = create_app(brain=brain)
    assert app.state.orchestrator.brain is brain
    client = TestClient(app)
    assert client.post("/decide", json=view()).status_code == 200
    # Not a practice run: the route does not exist, so no faction's metrics are readable here.
    assert client.get("/practice/metrics?turn=42&faction_id=3").status_code == 404
    assert client.get("/practice/metrics?turn=42").status_code == 404


def test_practice_metrics_are_exact_and_turn_scoped(candidate, monkeypatch):
    path, _ = candidate
    monkeypatch.setenv("NA_PRACTICE_SKILL", str(path))
    client = TestClient(create_app(brain=ScriptedBrain()))
    body = view()
    assert client.post("/decide", json=body).status_code == 200
    snapshot = client.get("/practice/metrics?turn=42&faction_id=3").json()
    assert snapshot == {"turn": 42, "faction_id": 3, "metrics": body["metrics"]}
    assert client.get("/practice/metrics?turn=43&faction_id=3").status_code == 409
    assert client.get("/practice/metrics?turn=42&faction_id=4").status_code == 409
    client.post("/decide", json=view(faction=4))
    assert client.get("/practice/metrics?turn=42").status_code == 409


def test_shell_stats_emits_vocabulary_values_without_rederiving(tmp_path):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            assert self.path == "/practice/metrics?turn=42&faction_id=3"
            self.send_response(200)
            self.end_headers()
            self.wfile.write(
                json.dumps(
                    {
                        "turn": 42,
                        "faction_id": 3,
                        "metrics": {
                            "energy_reserves": 81,
                            "energy_income": -2,
                            "labs_output": 17,
                            "base_count": 3,
                        },
                    }
                ).encode()
            )

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    result = tmp_path / "na-command-result"
    result.write_text(
        json.dumps({"turn": 42, "faction_id": 3, "detail": "pod=1 energy_reserves=999"})
    )
    script = Path(__file__).resolve().parents[2] / "scripts" / "fixture-stats.py"
    try:
        done = subprocess.run(
            [sys.executable, str(script), str(result)],
            env={
                **os.environ,
                "NA_PRACTICE_ENDPOINT": f"http://127.0.0.1:{server.server_port}",
            },
            capture_output=True,
            text=True,
            check=True,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
    assert parse_arms("=== ARM test\n" + done.stdout)["test"] == [
        {
            "energy_reserves": 81,
            "energy_income": -2,
            "labs_output": 17,
            "base_count": 3,
        }
    ]
