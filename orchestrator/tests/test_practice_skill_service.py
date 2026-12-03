"""Game-free coverage of the candidate and fixture sampling paths."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from neural_amplifier.brain import ScriptedBrain
from neural_amplifier.config import Seat
from neural_amplifier.contract import Action, WorldView
from neural_amplifier.practice_game import parse_arms
from neural_amplifier.seats import SeatRouter
from neural_amplifier.service import create_app
from neural_amplifier.skills import SkillBrain, SkillStore, _skill_to_json

# Bounded detail beside each row (view, labels, the engine's own answer); tested elsewhere.
DETAIL = {"view", "action_label", "native_choice", "native_label", "agreed_with_native"}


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


@pytest.mark.parametrize("seated", [False, True])
def test_practice_has_no_metrics_endpoint(candidate, monkeypatch, seated):
    path, _ = candidate
    monkeypatch.setenv("NA_PRACTICE_SKILL", str(path))
    brain = SeatRouter({3: Seat(3, "player", "scripted")}) if seated else ScriptedBrain()
    client = TestClient(create_app(brain=brain))
    assert client.post("/decide", json=view()).status_code == 200
    assert client.get("/practice/metrics?turn=42&faction_id=3").status_code == 404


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


def test_shell_stats_emits_recorded_faction_metrics_without_rederiving(tmp_path):
    result = tmp_path / "na-command-result"
    result.write_text(
        json.dumps(
            {
                "ok": True,
                "turn": 42,
                "halted": False,
                "detail": "faction=3 energy_reserves=81 energy_income=-2 labs_output=17 base_count=3 "
                "pop_total=7 military_units=4 drone_total=1 factions_at_war=0 "
                "units_in_foreign_territory=0",
            }
        )
    )
    done = _sample(result, {"NA_PRACTICE_SKILL": "candidate.json", "NA_PRACTICE_FACTION": "3"})
    assert done.returncode == 0, done.stderr
    assert "turn=42" in done.stdout and "faction=" not in done.stdout
    assert parse_arms("=== ARM test\n" + done.stdout)["test"] == [
        {
            "energy_reserves": 81,
            "energy_income": -2,
            "labs_output": 17,
            "base_count": 3,
            "pop_total": 7,
            "military_units": 4,
            "drone_total": 1,
            "factions_at_war": 0,
            "units_in_foreign_territory": 0,
        }
    ]


def test_sampler_keeps_accumulating_totals_absent(tmp_path):
    result = tmp_path / "na-command-result"
    result.write_text(
        json.dumps(
            {
                "ok": True,
                "turn": 42,
                "detail": "faction=3 energy_reserves=81 base_count=3",
            }
        )
    )
    done = _sample(result, {"NA_PRACTICE_SKILL": "candidate.json", "NA_PRACTICE_FACTION": "3"})
    assert done.returncode == 0, done.stderr
    assert "energy_income" not in done.stdout and "labs_output" not in done.stdout


def test_failed_faction_metrics_is_a_host_error(tmp_path):
    result = tmp_path / "na-command-result"
    result.write_text(json.dumps({"ok": False, "turn": 42, "detail": "faction is dead"}))
    done = _sample(result, {"NA_PRACTICE_SKILL": "candidate.json", "NA_PRACTICE_FACTION": "3"})
    assert done.returncode != 0
    assert "host error: faction is dead" in done.stderr
    assert not done.stdout


def test_sampler_refuses_another_faction(tmp_path):
    result = tmp_path / "na-command-result"
    result.write_text(json.dumps({"ok": True, "turn": 42, "detail": "faction=4 base_count=3"}))
    done = _sample(result, {"NA_PRACTICE_SKILL": "candidate.json", "NA_PRACTICE_FACTION": "3"})
    assert done.returncode != 0 and "another faction" in done.stderr


@pytest.mark.parametrize("faction", [None, "", "8", "no", "-1"])
def test_practice_arm_refuses_missing_or_invalid_faction_before_launch(tmp_path, faction):
    env = {k: v for k, v in os.environ.items() if not k.startswith("NA_PRACTICE_")}
    env.update(THINKER_DIR=str(tmp_path), NA_PRACTICE_SKILL="candidate.json")
    if faction is not None:
        env["NA_PRACTICE_FACTION"] = faction
    done = subprocess.run(
        ["bash", str(SAMPLER.with_name("fixture_arms.sh")), "absent", str(tmp_path), "1", "test:"],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert done.returncode == 2
    assert "NA_PRACTICE_FACTION is required" in done.stderr
    assert not done.stdout
    assert not (tmp_path / "na-command").exists()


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


def test_a_string_naming_order_is_not_an_order(candidate, tmp_path, monkeypatch):
    code = 'def on_decision(view):\n    return choose(view["action_space"][-1]["id"], "order")\n'
    monkeypatch.setenv("NA_PRACTICE_SKILL", str(_candidate_file(tmp_path, "words", code)))
    assert (
        TestClient(create_app(brain=ScriptedBrain())).post("/decide", json=view()).status_code
        == 200
    )


ALIASED_ORDER = (
    "def on_decision(view):\n"
    "    send = order\n"
    '    send("skip", view["faction_id"])\n'
    '    return choose(view["action_space"][-1]["id"], "ordered")\n'
)


@pytest.mark.parametrize("code", [ORDERING, ALIASED_ORDER], ids=["direct", "aliased"])
def test_an_ordering_candidate_is_refused_because_its_orders_cannot_reach_play(
    candidate, tmp_path, monkeypatch, code
):
    game = tmp_path / "game"
    game.mkdir()
    monkeypatch.setenv("NA_GAME_DIR", str(game))  # refused even with a channel configured
    monkeypatch.setenv("NA_PRACTICE_SKILL", str(_candidate_file(tmp_path, "orderer", code)))
    with pytest.raises(ValueError, match="no commands while a decision is outstanding"):
        create_app(brain=ScriptedBrain())
    assert not (game / "na-command").exists()


@pytest.mark.parametrize("seated", [False, True])
def test_practice_records_only_its_faction(candidate, monkeypatch, tmp_path, seated):
    path, _ = candidate
    evidence = tmp_path / "decisions.jsonl"
    monkeypatch.setenv("NA_PRACTICE_SKILL", str(path))
    monkeypatch.setenv("NA_PRACTICE_FACTION", "3")
    monkeypatch.setenv("NA_PRACTICE_DECISIONS", str(evidence))
    brain = (
        SeatRouter({3: Seat(3, "player", "scripted"), 4: Seat(4, "other", "scripted")})
        if seated
        else ScriptedBrain()
    )
    client = TestClient(create_app(brain=brain))
    for faction in [3, 4]:
        assert client.post("/decide", json=view(faction=faction)).status_code == 200
    rows = [json.loads(line) for line in evidence.read_text().splitlines()]
    assert [{k: v for k, v in row.items() if k not in DETAIL} for row in rows] == [
        {"surface": "faction.research", "action_id": "tech:2", "kept": True, "fell_through": False}
    ]


def test_passthrough_records_zero_answers(candidate, monkeypatch, tmp_path):
    path = _candidate_file(tmp_path, "control", "def on_decision(view):\n    return None\n")
    evidence = tmp_path / "decisions.jsonl"
    monkeypatch.setenv("NA_PRACTICE_SKILL", str(path))
    monkeypatch.setenv("NA_PRACTICE_FACTION", "3")
    monkeypatch.setenv("NA_PRACTICE_DECISIONS", str(evidence))
    client = TestClient(create_app(brain=ScriptedBrain()))
    assert client.post("/decide", json=view()).status_code == 200
    done = subprocess.run(
        [sys.executable, str(SAMPLER.with_name("practice-decisions.py")), str(evidence)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert done.stdout.strip() == "decisions answered=0 fell_through=1 chosen= outcomes="


def test_guard_refusals_survive_repairs_and_fallback(candidate, monkeypatch, tmp_path):
    from neural_amplifier.knowledge import Ruling

    class Deny:
        def rule(self, orders, world_view):
            return Ruling(verdict="deny", stripped=tuple(c.action_id for c in orders.choices))

    path, _ = candidate
    evidence = tmp_path / "decisions.jsonl"
    monkeypatch.setenv("NA_PRACTICE_SKILL", str(path))
    monkeypatch.setenv("NA_PRACTICE_FACTION", "3")
    monkeypatch.setenv("NA_PRACTICE_DECISIONS", str(evidence))
    app = create_app(brain=ScriptedBrain())
    app.state.orchestrator.guard = Deny()
    response = TestClient(app).post("/decide", json=view())
    assert response.status_code == 200
    rows = [json.loads(line) for line in evidence.read_text().splitlines()]
    # One decision, however many repairs: the final attempt's refused answer, recorded once.
    assert [{k: v for k, v in row.items() if k not in DETAIL} for row in rows] == [
        {"surface": "faction.research", "action_id": "tech:2", "kept": False, "fell_through": False}
    ]


def test_a_refused_answer_then_a_fallthrough_is_recorded_as_a_fallthrough(
    candidate, monkeypatch, tmp_path
):
    """First attempt: the skill answers and is refused. Repair: the skill returns None and the
    scripted brain plays. The decision fell through; the refused attempt must not count."""
    from neural_amplifier.contract import Choice, Orders, WorldView
    from neural_amplifier.practice_skill import PracticeBrain, PracticeSkillStore

    path, _ = candidate
    brain = PracticeBrain(PracticeSkillStore(str(path)), ScriptedBrain(), practice=True)
    world_view = WorldView.model_validate(view())
    asked = Orders(choices=[Choice(action_id="tech:2")])
    brain.answered = True
    brain.observe_validation(asked, Orders(choices=[]))
    brain.answered = False
    brain.observe_validation(Orders(choices=[Choice(action_id="tech:1")]), Orders(choices=[]))
    evidence = tmp_path / "decisions.jsonl"
    brain.record(str(evidence), world_view)
    done = subprocess.run(
        [sys.executable, str(SAMPLER.with_name("practice-decisions.py")), str(evidence)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert done.stdout.strip() == "decisions answered=0 fell_through=1 chosen= outcomes="


def test_nonpractice_never_writes_practice_evidence(candidate, monkeypatch, tmp_path):
    evidence = tmp_path / "absent.jsonl"
    monkeypatch.delenv("NA_PRACTICE_SKILL", raising=False)
    monkeypatch.setenv("NA_PRACTICE_DECISIONS", str(evidence))
    monkeypatch.setenv("NA_PRACTICE_FACTION", "3")
    assert (
        TestClient(create_app(brain=ScriptedBrain())).post("/decide", json=view()).status_code
        == 200
    )
    assert not evidence.exists()
