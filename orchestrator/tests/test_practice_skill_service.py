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
                "NA_PRACTICE_SKILL": "candidate.json",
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


SAMPLER = Path(__file__).resolve().parents[2] / "scripts" / "fixture-stats.py"


def _sample(result: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    base = {k: v for k, v in os.environ.items() if not k.startswith("NA_")}
    return subprocess.run(
        [sys.executable, str(SAMPLER), str(result)],
        env={**base, **env},
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_sampler_outside_practice_prints_the_diagnostic_line_and_fetches_nothing(tmp_path):
    result = tmp_path / "na-command-result"
    result.write_text(json.dumps({"turn": 7, "detail": "pod=2 wp=1 spent=3 mode=A"}))
    # An endpoint nobody listens on: a fetch would fail the run, so success proves no fetch.
    done = _sample(result, {"NA_PRACTICE_ENDPOINT": "http://127.0.0.1:9"})
    assert done.returncode == 0, done.stderr
    assert done.stdout.startswith("    turn=7")
    assert "pod=2" in done.stdout and "wp=1" in done.stdout
    assert parse_arms("=== ARM plain\n" + done.stdout)["plain"] == [{}]


@pytest.fixture
def seated_practice_server(candidate, monkeypatch):
    """A real seated practice service on a local port, as the arm's orchestrator would be."""
    import socket

    import uvicorn

    path, _ = candidate
    monkeypatch.setenv("NA_PRACTICE_SKILL", str(path))
    brain = SeatRouter({3: Seat(3, "player", "scripted"), 4: Seat(4, "other", "scripted")})
    app = create_app(brain=brain)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(200):
        if server.started:
            break
        threading.Event().wait(0.05)
    assert server.started
    client = TestClient(app)
    for fid in (3, 4):
        assert client.post("/decide", json=view(faction=fid)).status_code == 200
    try:
        yield app, f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def test_seated_sampler_authenticates_from_the_seat_token_file(seated_practice_server, tmp_path):
    app, endpoint = seated_practice_server
    run_dir = tmp_path / "run"
    app.state.seat_tokens.write(run_dir)
    result = tmp_path / "na-command-result"
    result.write_text(json.dumps({"turn": 42, "faction_id": 3, "detail": "pod=1"}))
    env = {
        "NA_PRACTICE_SKILL": "candidate.json",
        "NA_PRACTICE_ENDPOINT": endpoint,
        "NA_PRACTICE_FACTION": "3",
    }
    # No token: the seated service refuses the sample, and the arm stops rather than guess.
    refused = _sample(result, env)
    assert refused.returncode != 0 and "401" in refused.stderr
    done = _sample(result, {**env, "NA_RUN_DIR": str(run_dir)})
    assert done.returncode == 0, done.stderr
    assert parse_arms("=== ARM seat\n" + done.stdout)["seat"] == [
        {"energy_reserves": 81, "energy_income": 7, "base_count": 3}
    ]
    # The token decides the seat: asking for another faction with seat 3's token is refused.
    token3 = (run_dir / "seat-3" / "token").read_text(encoding="utf-8")
    other = _sample(result, {**env, "NA_PRACTICE_FACTION": "4", "NA_SEAT_TOKEN": token3})
    assert other.returncode != 0 and "403" in other.stderr


def _candidate_file(tmp_path: Path, name: str, code: str) -> Path:
    skill = SkillStore().save(name, "practice candidate", code)
    path = tmp_path / f"{name}.json"
    path.write_text(json.dumps(_skill_to_json(skill)))
    return path


ORDERING = (
    "def on_decision(view):\n"
    '    order("skip", view["faction_id"])\n'
    '    return choose(view["action_space"][-1]["id"], "ordered")\n'
)


def test_an_on_turn_candidate_is_refused_because_practice_would_not_run_it(
    candidate, tmp_path, monkeypatch
):
    code = (
        "def on_turn(view):\n    return None\n\n"
        'def on_decision(view):\n    return choose(view["action_space"][-1]["id"], "x")\n'
    )
    monkeypatch.setenv("NA_PRACTICE_SKILL", str(_candidate_file(tmp_path, "turn_logic", code)))
    with pytest.raises(ValueError, match="on_turn is not run by game-host practice"):
        create_app(brain=ScriptedBrain())


def test_an_ordering_candidate_without_a_command_channel_refuses_startup(
    candidate, tmp_path, monkeypatch
):
    monkeypatch.delenv("NA_GAME_DIR", raising=False)
    monkeypatch.setenv("NA_PRACTICE_SKILL", str(_candidate_file(tmp_path, "orderer", ORDERING)))
    with pytest.raises(ValueError, match="command channel is unavailable"):
        create_app(brain=ScriptedBrain())


@pytest.mark.parametrize("seated", [False, True])
def test_an_ordering_candidate_issues_its_order_to_the_game(
    candidate, tmp_path, monkeypatch, seated
):
    game = tmp_path / "game"
    game.mkdir()
    monkeypatch.setenv("NA_GAME_DIR", str(game))
    monkeypatch.setenv("NA_PRACTICE_SKILL", str(_candidate_file(tmp_path, "orderer", ORDERING)))
    seen: list[str] = []
    stop = threading.Event()

    def adapter() -> None:  # stands in for the game's command channel
        while not stop.is_set():
            cmd = game / "na-command"
            if cmd.exists():
                seen.append(cmd.read_text(encoding="utf-8").strip())
                cmd.unlink()
                (game / "na-command-result").write_text(json.dumps({"ok": True}))
            stop.wait(0.02)

    thread = threading.Thread(target=adapter, daemon=True)
    thread.start()
    brain = (
        SeatRouter({3: Seat(3, "player", "scripted"), 4: Seat(4, "other", "scripted")})
        if seated
        else ScriptedBrain()
    )
    try:
        client = TestClient(create_app(brain=brain))
        response = client.post("/decide", json=view())
        assert response.status_code == 200, response.text
        assert "ordered" in response.text
    finally:
        stop.set()
        thread.join(timeout=5)
    assert seen == ["skip 3"]
