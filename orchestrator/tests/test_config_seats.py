"""`[seats]` — the seat table and the `llm_factions` bitmask derived from it.

Strict at load: a seat that names something nobody built must refuse to start rather than route
nothing while looking configured. And absent means legacy: no table, nothing changes.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

from neural_amplifier.brain import BrainError
from neural_amplifier.config import ConfigError, Seat, llm_factions, load, main
from neural_amplifier.contract import WorldView
from neural_amplifier.orchestrator import Orchestrator
from neural_amplifier.seats import SeatRouter
from neural_amplifier.service import create_app
from neural_amplifier.skills import SkillStore


def write(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "na.toml"
    path.write_text(body)
    return path


TWO_SEATS = """
[seats.1]
principal = "steve"
strategist = "agent"
reflex = "claude"
model = "claude-haiku-4-5"
budget_usd = 2.5

[seats.3]
principal = "steve"
reflex = "scripted"
"""


def test_a_valid_two_seat_table_parses(tmp_path: Path) -> None:
    cfg = load(write(tmp_path, TWO_SEATS))

    assert cfg.seats == {
        1: Seat(1, "steve", "claude", "agent", "claude-haiku-4-5", 2.5),
        3: Seat(3, "steve", "scripted"),
    }
    assert cfg.seats[3].strategist == "none"
    assert cfg.seats[3].model is None and cfg.seats[3].budget_usd is None


def test_seats_1_and_3_derive_llm_factions_10(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = write(tmp_path, TWO_SEATS)
    assert llm_factions(load(path).seats) == 10

    monkeypatch.setenv("NA_CONFIG", str(path))
    assert main(["llm-factions"]) == 0
    assert capsys.readouterr().out == "10\n"


def test_no_seats_table_is_legacy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Empty table means legacy: Config.seats == {} and the CLI prints nothing, which is what
    tells play-thinker.sh to leave thinker.ini alone."""
    assert load(write(tmp_path, '[brain]\nkind = "scripted"\n')).seats == {}
    assert load(write(tmp_path, "[seats]\n")).seats == {}
    assert load(tmp_path / "absent.toml").seats == {}

    monkeypatch.setenv("NA_CONFIG", str(write(tmp_path, "[seats]\n")))
    assert main(["llm-factions"]) == 0
    assert capsys.readouterr().out == ""


def test_a_config_that_does_not_load_exits_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("NA_CONFIG", str(write(tmp_path, "[seats.9]\nprincipal='x'\n")))
    assert main(["llm-factions"]) == 2
    captured = capsys.readouterr()
    assert captured.out == "" and "1..7" in captured.err


def test_an_unknown_key_refuses(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="unknown key.*colour"):
        load(write(tmp_path, '[seats.1]\nprincipal = "p"\nreflex = "claude"\ncolour = "red"\n'))


@pytest.mark.parametrize("fid", ["0", "8", "x", "-1"])
def test_a_bad_faction_id_refuses(tmp_path: Path, fid: str) -> None:
    with pytest.raises(ConfigError, match=r"1\.\.7"):
        load(write(tmp_path, f'[seats."{fid}"]\nprincipal = "p"\nreflex = "claude"\n'))


def test_a_duplicate_seat_refuses(tmp_path: Path) -> None:
    """TOML itself rejects a repeated table header; the duplicate that reaches us is two
    spellings of one faction id."""
    body = '[seats.1]\nprincipal = "p"\nreflex = "claude"\n[seats."01"]\nprincipal = "q"\nreflex = "agent"\n'
    with pytest.raises(ConfigError, match="seated twice"):
        load(write(tmp_path, body))


@pytest.mark.parametrize(
    ("body", "error"),
    [
        ('reflex = "skills"', "skill_dir"),
        ('reflex = "policy"', "preferences"),
        ('reflex = "policy"\npreferences = { bogus = ["a1"] }', "unknown policy surface"),
        ('reflex = "policy"\npreferences = { "base.production" = [] }', "action IDs"),
        ('reflex = "scripted"\nskill_dir = "books"', "skill_dir requires"),
        ('reflex = "skills"\nskill_dir = "books"\npreferences = {}', "preferences requires"),
    ],
)
def test_reflex_inputs(tmp_path: Path, body: str, error: str) -> None:
    with pytest.raises(ConfigError, match=error):
        load(write(tmp_path, f'[seats.2]\nprincipal = "p"\n{body}\n'))


def _verified(root: Path, answer: str) -> None:
    store = SkillStore(root)
    store.save("build", "base production", f"def on_decision(view):\n    return {answer}\n")
    for seed in range(store.min_verified_seeds):
        store.record_trial("build", 1, "fixture", seed, "pass")
    store.promote("build", 1)


def test_skills_and_policy_fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, thinker_base: WorldView
) -> None:
    guide = Path(__file__).resolve().parents[2] / "docs" / "seats-and-policy.md"
    blocks = re.findall(r"^```toml\n(.*?)^```$", guide.read_text(), re.MULTILINE | re.DOTALL)
    example = next(block for block in blocks if 'reflex = "skills"' in block)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("NA_CONFIG", str(write(tmp_path, example)))
    monkeypatch.setenv("NA_RUN_DIR", str(tmp_path))
    monkeypatch.setenv("NA_ALLOW_BLIND", "1")
    _verified(tmp_path / "verified-skills", 'choose(view["action_space"][1]["id"])')
    orch = create_app().state.orchestrator
    assert isinstance(orch.brain, SeatRouter)
    for fid, expected in [(1, "a3"), (2, "a2")]:
        view = thinker_base.model_copy(update={"faction_id": fid})
        result = orch.decide(view)
        assert not result.record.degraded, result.record.degrade_reason
        assert [c.action_id for c in result.orders.choices] == [expected]
        assert expected in view.action_ids()
        missing = view.model_copy(update={"surface_id": "faction.research", "scope": "turn"})
        with pytest.raises(BrainError, match="no offered preference|no verified skill"):
            orch.brain.decide(missing)
    monkeypatch.setenv("NA_PRACTICE_SKILL", "candidate.json")
    with pytest.raises(ConfigError, match="would override"):
        create_app()


def test_policy_rechecks_the_menu(thinker_base: WorldView) -> None:
    seat = Seat(1, "player", "policy", preferences={"base.production": ("a3", "a1")})
    router = SeatRouter({1: seat})
    view = thinker_base.model_copy(
        update={"faction_id": 1, "action_space": thinker_base.action_space[:2]}
    )
    assert [c.action_id for c in router.decide(view).choices] == ["a1"]
    unavailable = view.model_copy(update={"action_space": view.action_space[1:]})
    result = Orchestrator(router).decide(unavailable)
    assert result.record.degraded and result.orders.degraded
    assert "no offered preference" in result.record.degrade_reason
    assert [c.action_id for c in result.orders.choices] == ["a2"]


def test_skills_require_verified_library_and_interpreter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "book"
    seats = {1: Seat(1, "player", "skills", skill_dir=str(root))}
    with pytest.raises(ConfigError, match="existing skill_dir"):
        SeatRouter(seats)
    SkillStore(root).save("trial", "base production", "def on_decision(view):\n    return None\n")
    with pytest.raises(ConfigError, match="verified"):
        SeatRouter(seats)
    _verified(root, "None")
    monkeypatch.setitem(sys.modules, "starlark", None)
    with pytest.raises(ConfigError, match="skills extra"):
        SeatRouter(seats)


def test_illegal_skill_answer_refused(tmp_path: Path, thinker_base: WorldView) -> None:
    _verified(tmp_path, 'choose("unavailable")')
    router = SeatRouter({1: Seat(1, "player", "skills", skill_dir=str(tmp_path))})
    view = thinker_base.model_copy(update={"faction_id": 1})
    with pytest.raises(BrainError, match="unoffered"):
        router.decide(view)
    result = Orchestrator(router).decide(view)
    assert result.record.degraded and "unoffered" in result.record.degrade_reason
    assert all(c.action_id in view.action_ids() for c in result.orders.choices)


def test_skill_side_effect_refused(tmp_path: Path, thinker_base: WorldView) -> None:
    view = thinker_base.model_copy(update={"faction_id": 1})
    legal = sorted(view.action_ids())[0]
    store = SkillStore(tmp_path)
    code = f'def on_decision(view):\n    order("skip", view["faction_id"])\n    return choose("{legal}")\n'
    store.save("build", "base production", code)
    for seed in range(store.min_verified_seeds):
        store.record_trial("build", 1, "fixture", seed, "pass")
    store.promote("build", 1)
    router = SeatRouter({1: Seat(1, "player", "skills", skill_dir=str(tmp_path))})
    with pytest.raises(BrainError, match="choices only"):
        router.decide(view)
    result = Orchestrator(router).decide(view)
    assert result.record.degraded and "choices only" in result.record.degrade_reason


def test_documented_seat_example_loads(tmp_path: Path) -> None:
    guide = Path(__file__).resolve().parents[2] / "docs" / "seats-and-policy.md"
    blocks = re.findall(r"^```toml\n(.*?)^```$", guide.read_text(), re.MULTILINE | re.DOTALL)
    example = next(block for block in blocks if "[seats." in block)
    assert load(write(tmp_path, example)).seats


@pytest.mark.parametrize(
    ("body", "match"),
    [
        ('reflex = "claude"\n', "principal is required"),
        ('principal = "p"\n', "reflex is required"),
        ('principal = "p"\nreflex = "gpt"\n', "reflex must be one of"),
        ('principal = "p"\nreflex = "claude"\nstrategist = "bot"\n', "strategist must be"),
        ('principal = "p"\nreflex = "claude"\nbudget_usd = -1\n', "budget_usd"),
        ('principal = "p"\nreflex = "claude"\nmodel = 3\n', "model must be"),
    ],
)
def test_a_malformed_seat_refuses(tmp_path: Path, body: str, match: str) -> None:
    with pytest.raises(ConfigError, match=match):
        load(write(tmp_path, "[seats.4]\n" + body))
