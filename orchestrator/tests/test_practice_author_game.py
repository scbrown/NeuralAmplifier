"""The model practice author and the game-host trial runner, with no model and no game.

The author's model call is a stub; the game-host runner's process is a stub. Nothing here runs
``claude``, wine or the game.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path

import pytest

from neural_amplifier.brain import BrainError
from neural_amplifier.practice import Goal, Seed, loop
from neural_amplifier.practice_author import DEFAULT_AUTHOR_MODEL, ModelAuthor, parse_draft
from neural_amplifier.practice_game import FIXTURE_ARMS, GameHostTrialRunner, parse_arms
from neural_amplifier.skills import SkillStore, SuccessCheck, content_hash

BROKEN = 'def on_decision(view):\n    return choose(view["colony_pods"][0], "expand")\n'
CHECK = {"metric": "base_count", "comparator": "at_least", "target": 6, "horizon_turns": 25}
GOAL = Goal("expand_when_paid", "build a colony pod while the base has surplus")


class _Trials:
    """Every trial fails: the loop keeps asking the author until the cap or the round limit."""

    def run(self, skill, seed):  # noqa: ANN001, ANN201
        from neural_amplifier.practice import TrialReport

        return TrialReport(seed, "fail", fell_through=True)


SEEDS = [Seed("a"), Seed("b"), Seed("c")]


class StubModel:
    def __init__(self, cost: float = 0.04, reply: str | None = None) -> None:
        self.cost = cost
        self.reply = reply or json.dumps({"code": BROKEN, "check": CHECK})
        self.calls: list[tuple[str, str, str]] = []

    def __call__(self, system: str, prompt: str, model: str) -> tuple[str, float]:
        self.calls.append((system, prompt, model))
        return self.reply, self.cost


def test_the_model_comes_from_na_brain_model_else_haiku(monkeypatch) -> None:
    monkeypatch.delenv("NA_BRAIN_MODEL", raising=False)
    assert ModelAuthor(1.0, call=StubModel()).model == DEFAULT_AUTHOR_MODEL
    assert "haiku" in DEFAULT_AUTHOR_MODEL
    monkeypatch.setenv("NA_BRAIN_MODEL", "claude-sonnet-5-5")
    stub = StubModel()
    author = ModelAuthor(1.0, call=stub)
    loop(GOAL, author, _Trials(), SEEDS, store=SkillStore(), max_rounds=1)
    assert stub.calls[0][2] == "claude-sonnet-5-5"


def test_the_spend_cap_shelves_with_spend_ceiling() -> None:
    stub = StubModel(cost=0.04)
    author = ModelAuthor(0.10, call=stub)
    store = SkillStore()
    result = loop(GOAL, author, _Trials(), SEEDS, store=store)
    # 0.04, 0.08 are under the cap; the third call takes it to 0.12, so no fourth call is made.
    assert len(stub.calls) == 3 and author.calls == 3
    assert result.outcome == "shelved"
    assert result.reason.startswith("spend-ceiling")
    assert len(result.rounds) == 3
    assert author.spent() == pytest.approx(0.12)
    assert all(s.status == "retired" for s in store.history(GOAL.name))
    assert all(s.retired_reason == result.reason for s in store.history(GOAL.name))


def test_a_spent_ledger_refuses_the_very_first_call() -> None:
    stub = StubModel()
    author = ModelAuthor(0.05, call=stub)
    author._key = ""  # a fresh loop
    author.ledger.charge("practice:expand_when_paid:1", 0.05)
    result = loop(GOAL, author, _Trials(), SEEDS, store=SkillStore())
    assert stub.calls == [] and result.rounds == ()
    assert result.outcome == "shelved" and result.reason.startswith("spend-ceiling")


def test_each_loop_is_metered_on_its_own() -> None:
    stub = StubModel(cost=0.04)
    author = ModelAuthor(0.10, call=stub)
    loop(GOAL, author, _Trials(), SEEDS, store=SkillStore(), max_rounds=2)
    second = loop(GOAL, author, _Trials(), SEEDS, store=SkillStore(), max_rounds=2)
    assert len(stub.calls) == 4 and second.reason.startswith("shelved after 2")


def test_the_prompt_carries_the_feedback() -> None:
    stub = StubModel()
    loop(GOAL, ModelAuthor(1.0, call=stub), _Trials(), SEEDS, store=SkillStore(), max_rounds=2)
    first, second = (json.loads(p) for _, p, _ in stub.calls)
    assert first["earlier_rounds"] == [] and "base_count" in first["metrics"]
    assert second["earlier_rounds"][0]["trials"][0]["fell_through"] is True


def test_a_billed_model_failure_is_charged_and_halts() -> None:
    def failing(system: str, prompt: str, model: str) -> tuple[str, float]:
        error = BrainError("claude -p reported an error: overloaded")
        error.cost_usd = 0.02  # type: ignore[attr-defined]
        raise error

    author = ModelAuthor(1.0, call=failing)
    result = loop(GOAL, author, _Trials(), SEEDS, store=SkillStore())
    assert result.outcome == "shelved" and result.reason.startswith("author-error")
    assert author.spent() == pytest.approx(0.02)


@pytest.mark.parametrize("bad", [0, -1, float("nan"), float("inf"), True])
def test_the_cap_must_be_a_positive_amount(bad: float) -> None:
    with pytest.raises(ValueError, match="budget_usd"):
        ModelAuthor(bad, call=StubModel())


def test_parse_draft_reads_fenced_or_bare_json_and_refuses_prose() -> None:
    fenced = parse_draft(
        "here:\n```json\n" + json.dumps({"code": BROKEN, "check": CHECK}) + "\n```"
    )
    assert fenced.code == BROKEN and fenced.check == CHECK
    bare = parse_draft(json.dumps({"code": BROKEN, "check": CHECK, "requires": ["focus.fight"]}))
    assert bare.requires == ("focus.fight",)
    prose = parse_draft("I would build a colony pod.")
    assert prose.check is None and "no draft JSON" in prose.code


# --------------------------------------------------------------------------------------------
# The game-host runner
# --------------------------------------------------------------------------------------------

ARMS_OUT = """=== ARM paid start_turn=42   setup: none
    turn=42   pod=1         wp=0         spent=0   built=0   enroute=1    mode=a  ut=3 energy_reserves=42 base_count=2
    turn=43   pod=None      wp=2         spent=33  built=1   enroute=0    mode=b  ut=4 energy_reserves=43 base_count=3
    reseed=1
    decisions answered=1 fell_through=0 chosen=tech:2 outcomes=accepted
=== done
"""


class StubProcess:
    def __init__(self, stdout: str = ARMS_OUT, returncode: int = 0) -> None:
        self.stdout = stdout
        self.returncode = returncode
        self.seen: list[tuple[list[str], dict[str, str]]] = []

    def __call__(
        self, argv: Sequence[str], env: Mapping[str, str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        skill = json.loads(Path(env["NA_PRACTICE_SKILL"]).read_text(encoding="utf-8"))
        self.seen.append((list(argv), {"skill": skill["name"]}))
        stdout = self.stdout
        if skill["name"] == "practice_control":
            stdout = stdout.replace("energy_reserves=43", "energy_reserves=42").replace(
                "base_count=3", "base_count=2"
            )
            stdout = stdout.replace(
                "decisions answered=1 fell_through=0 chosen=tech:2 outcomes=accepted",
                "decisions answered=0 fell_through=2 chosen= outcomes=",
            )
        return subprocess.CompletedProcess(list(argv), self.returncode, stdout, "boom")


def _skill(check: dict):  # noqa: ANN202
    # Keep the chosen check independent of the shared author-loop fixture.
    saved = SkillStore().save("expand_when_paid", "expand", BROKEN, check=CHECK)
    return replace(saved, check=SuccessCheck(**check))


def test_the_game_host_runner_needs_the_explicit_flag(tmp_path) -> None:
    with pytest.raises(RuntimeError, match="enabled=True"):
        GameHostTrialRunner(tmp_path)


@pytest.mark.parametrize("bad", [0, -1, 60, 60.75, float("nan"), float("inf"), True])
def test_game_host_timeout_reserves_finite_cleanup_time(tmp_path, bad) -> None:
    with pytest.raises(ValueError, match="timeout must be finite"):
        GameHostTrialRunner(tmp_path, enabled=True, timeout=bad)


@pytest.mark.parametrize("timeout, inner", [(61, "1"), (2400.75, "2340")])
def test_long_arm_budget_reaches_controls_and_candidate(tmp_path, timeout, inner) -> None:
    seen = []
    stub = StubProcess()

    def run(argv, env, timeout):
        seen.append((env["FIXTURE_ARM_TIMEOUT_SECONDS"], timeout))
        return stub(argv, env, timeout)

    runner = GameHostTrialRunner(
        tmp_path,
        turns=2,
        enabled=True,
        timeout=timeout,
        run=run,
        env={"FIXTURE_ARM_TIMEOUT_SECONDS": "900"},
    )
    runner.run(_skill(CHECK), Seed("m1_turn40", "paid"))
    assert seen == [(inner, timeout)] * 3  # two controls, then the candidate


def test_the_argv_is_one_fixture_arms_invocation(tmp_path) -> None:
    stub = StubProcess()
    runner = GameHostTrialRunner(
        tmp_path, turns=2, arms={"paid": "set focus.fight=1"}, enabled=True, run=stub
    )
    assert FIXTURE_ARMS.name == "fixture_arms.sh" and FIXTURE_ARMS.is_file()
    assert runner.argv(Seed("m1_turn40", "paid")) == [
        str(FIXTURE_ARMS),
        "m1_turn40",
        str(tmp_path),
        "2",
        "paid:set focus.fight=1",
    ]
    assert runner.argv(Seed("m1_turn40"))[-1] == "as_captured:"
    built = {"metric": "base_count", "comparator": "at_least", "target": 3, "horizon_turns": 2}
    report = runner.run(_skill(built), Seed("m1_turn40", "paid"))
    assert report.verdict == "pass" and report.deltas["base_count"] == 1
    assert stub.seen[0][0][-1] == "paid:set focus.fight=1"
    assert stub.seen[2][1]["skill"] == "expand_when_paid"


def test_parse_arms_reads_numeric_pairs_per_arm() -> None:
    arms = parse_arms(ARMS_OUT)
    assert list(arms) == ["paid"]
    first, last = arms["paid"]
    assert first == {"energy_reserves": 42, "base_count": 2}
    assert last == {"energy_reserves": 43, "base_count": 3}


def test_judge_applies_the_baseline_and_reads_the_last_turn(tmp_path) -> None:
    runner = GameHostTrialRunner(tmp_path, turns=2, enabled=True, run=StubProcess())
    seed = Seed("m1_turn40", "paid")
    runner.controls[seed] = [
        (
            parse_arms(
                ARMS_OUT.replace("energy_reserves=43", "energy_reserves=42"), include_turn=True
            )[seed.label],
            None,
        )
    ]
    # Engine-reported reserves rise from 42 to 43.
    met_after = _skill(
        {"metric": "energy_reserves", "comparator": "at_least", "target": 43, "horizon_turns": 2}
    )
    report = runner.judge(met_after, seed, 0, ARMS_OUT)
    assert report.verdict == "pass" and report.baseline is not None
    assert not report.baseline.passed and report.check is not None and report.check.observed == 43
    assert report.deltas["energy_reserves"] == 1
    already = _skill(
        {"metric": "energy_reserves", "comparator": "at_least", "target": 1, "horizon_turns": 2}
    )
    refused = runner.judge(already, seed, 0, ARMS_OUT)
    assert refused.verdict == "fail" and refused.refusals[0].stage == "baseline"
    crashed = runner.judge(met_after, seed, 3, "", "wine: not found")
    assert crashed.script_error is not None and "exited 3" in crashed.script_error["detail"]
    silent = runner.judge(met_after, Seed("m1_turn40", "other"), 0, ARMS_OUT)
    assert silent.script_error is not None and "no turns" in silent.script_error["detail"]


@pytest.mark.parametrize(
    ("comparator", "candidate", "control", "passed", "margin"),
    [
        ("at_least", 45, 44, True, 1),
        ("at_least", 44, 44, False, 0),
        ("at_least", 43, 44, False, -1),
        ("at_most", 39, 40, True, 1),
        ("at_most", 40, 40, False, 0),
        ("at_most", 41, 40, False, -1),
    ],
)
def test_control_requires_strict_improvement(
    tmp_path, comparator, candidate, control, passed, margin
):
    runner = GameHostTrialRunner(tmp_path, turns=2, enabled=True, run=StubProcess())
    seed = Seed("fixture", "paid")
    skill = _skill(
        {
            "metric": "energy_reserves",
            "comparator": comparator,
            "target": 43 if comparator == "at_least" else 41,
            "horizon_turns": 2,
        }
    )
    control_out = ARMS_OUT.replace("energy_reserves=43", f"energy_reserves={control}")
    runner.controls[seed] = [(parse_arms(control_out, include_turn=True)["paid"], None)]
    report = runner.judge(
        skill, seed, 0, ARMS_OUT.replace("energy_reserves=43", f"energy_reserves={candidate}")
    )
    assert (report.verdict == "pass") is passed
    assert report.control_observed == control and report.control_margin == margin
    if not passed:
        assert report.refusals[0].stage == "control"
        assert json.loads(report.refusals[0].detail)["margin"] == margin


def test_relative_game_check_uses_deltas_and_caches_control(tmp_path):
    stub = StubProcess()
    runner = GameHostTrialRunner(tmp_path, turns=2, enabled=True, run=stub)
    skill = _skill(
        {
            "metric": "energy_reserves",
            "comparator": "at_least",
            "target": 1,
            "horizon_turns": 2,
            "relative": True,
        }
    )
    seed = Seed("fixture", "paid")
    for _ in range(2):
        report = runner.run(skill, seed)
        assert report.verdict == "pass"
        assert report.check.observed == 1 and report.control_observed == 0
        assert report.baseline.observed == 0 and not report.baseline.passed
    assert [env["skill"] for _, env in stub.seen] == [
        "practice_control",
        "practice_control",
        "expand_when_paid",
        "expand_when_paid",
    ]


@pytest.mark.parametrize(
    "stdout",
    ["", ARMS_OUT.replace("start_turn=42", "start_turn=40"), ARMS_OUT.split("    turn=43")[0]],
)
def test_bad_control_is_a_host_error(tmp_path, stdout):
    runner = GameHostTrialRunner(tmp_path, turns=4, enabled=True, run=StubProcess(stdout))
    report = runner.run(_skill(CHECK), Seed("fixture", "paid"))
    assert report.verdict == "fail" and report.script_error["failure"] == "host"


def test_baseline_turn_mismatch_is_a_host_error(tmp_path):
    runner = GameHostTrialRunner(tmp_path, turns=2, enabled=True, run=StubProcess())
    report = runner.judge(
        _skill(CHECK),
        Seed("fixture", "paid"),
        0,
        ARMS_OUT.replace("start_turn=42", "start_turn=40"),
    )
    assert report.script_error["failure"] == "host"
    assert "baseline turn" in report.script_error["detail"]


def test_game_environment_removes_virtualenv_bins(tmp_path):
    venv = tmp_path / "custom"
    venv.mkdir()
    (venv / "pyvenv.cfg").touch()
    runner = GameHostTrialRunner(
        tmp_path,
        enabled=True,
        env={"VIRTUAL_ENV": "/env", "PATH": f"/env/bin:{venv}/bin:/other/.venv/bin:/usr/bin:/bin"},
    )
    assert "VIRTUAL_ENV" not in runner.env
    assert runner.env["PATH"] == "/usr/bin:/bin"


THREE_TURNS = """=== ARM paid start_turn=42   setup: none
    turn=42 energy_reserves=40
    turn=43 energy_reserves=41
    turn=44 energy_reserves=42
    reseed=1
    decisions answered=1 fell_through=0 chosen=tech:2 outcomes=accepted
=== done
"""


def test_a_candidate_that_skipped_a_turn_is_not_compared_with_the_control(tmp_path):
    # Identical natural growth per turn: +1 a turn. The candidate's samples skip turn 43 and so
    # reach turn 45; compared by index it would "beat" the control by a turn of free growth.
    runner = GameHostTrialRunner(tmp_path, turns=3, enabled=True, run=StubProcess())
    seed = Seed("fixture", "paid")
    runner.controls[seed] = [(parse_arms(THREE_TURNS, include_turn=True)["paid"], None)]
    skipped = THREE_TURNS.replace(
        "turn=44 energy_reserves=42", "turn=45 energy_reserves=43"
    ).replace("turn=43 energy_reserves=41", "turn=44 energy_reserves=42")
    check = {
        "metric": "energy_reserves",
        "comparator": "at_least",
        "target": 43,
        "horizon_turns": 3,
    }
    report = runner.judge(_skill(check), seed, 0, skipped)
    assert report.verdict == "fail"
    assert report.script_error["failure"] == "host"
    assert "different turns" in report.script_error["detail"]


@pytest.mark.parametrize("turns", [3, 4])
def test_an_arm_must_report_every_requested_sample(tmp_path, turns):
    # The harness emits the baseline plus TURNS-1 advanced samples: exactly TURNS rows.
    runner = GameHostTrialRunner(tmp_path, turns=turns, enabled=True, run=StubProcess(THREE_TURNS))
    rows, error = runner._rows(Seed("fixture", "paid"), 0, THREE_TURNS, "")
    if turns == 3:
        assert error is None and len(rows) == 3
    else:
        assert error is not None and "a complete arm has 4" in error["detail"]


def test_an_absolute_check_keeps_the_hash_it_had_before_relative_existed():
    import hashlib

    check = SuccessCheck("labs_output", "at_least", 11, 6)
    code = "def on_decision(view):\n    return None\n"
    legacy = hashlib.sha256(f'{code}\0check:["labs_output","at_least",11.0,6]'.encode()).hexdigest()
    assert content_hash(code, check) == legacy
    relative = SuccessCheck("labs_output", "at_least", 1, 6, relative=True)
    assert content_hash(code, relative) != content_hash(
        code, SuccessCheck("labs_output", "at_least", 1, 6)
    )


def test_decision_evidence_and_missing_line(tmp_path):
    from neural_amplifier.practice_game import parse_decisions

    output = ARMS_OUT.replace(
        "answered=1 fell_through=0 chosen=tech:2 outcomes=accepted",
        "answered=2 fell_through=3 chosen=tech:2,tech:1 outcomes=accepted,refused",
    )
    orders, fallen = parse_decisions(output, "paid")
    assert fallen == 3
    assert [(o.kind, o.what, o.outcome) for o in orders] == [
        ("choose", "tech:2", "accepted"),
        ("choose", "tech:1", "refused"),
    ]
    runner = GameHostTrialRunner(tmp_path, turns=2, enabled=True)
    _, error = runner._rows(Seed("fixture", "paid"), 0, ARMS_OUT.split("    decisions")[0], "")
    assert error["failure"] == "host" and "decisions line" in error["detail"]


@pytest.mark.parametrize(
    "comparator,values,candidate,expected",
    [
        ("at_least", [43, 45], 44, 45),
        ("at_most", [41, 39], 40, 39),
    ],
)
def test_candidate_must_beat_both_controls(tmp_path, comparator, values, candidate, expected):
    runner = GameHostTrialRunner(tmp_path, turns=2, enabled=True)
    seed = Seed("fixture", "paid")
    runner.controls[seed] = [
        (
            parse_arms(
                ARMS_OUT.replace("energy_reserves=43", f"energy_reserves={v}"), include_turn=True
            )["paid"],
            None,
        )
        for v in values
    ]
    skill = _skill(
        {
            "metric": "energy_reserves",
            "comparator": comparator,
            "target": candidate,
            "horizon_turns": 2,
        }
    )
    report = runner.judge(
        skill, seed, 0, ARMS_OUT.replace("energy_reserves=43", f"energy_reserves={candidate}")
    )
    assert report.verdict == "fail" and report.control_margin == -1
    assert report.control_observed == expected
    assert report.control_values == tuple(values) and report.control_spread == 2
    detail = json.loads(report.refusals[0].detail)
    assert detail["control_values"] == values and detail["control_spread"] == 2
    assert report.orders[0].what == "tech:2"


def test_two_controls_must_sample_the_same_turns(tmp_path):
    runner = GameHostTrialRunner(tmp_path, turns=2, enabled=True)
    seed = Seed("fixture", "paid")
    runner.controls[seed] = [
        (parse_arms(out, include_turn=True)["paid"], None)
        for out in [ARMS_OUT, ARMS_OUT.replace("turn=43", "turn=44")]
    ]
    report = runner.judge(_skill(CHECK), seed, 0, ARMS_OUT)
    assert report.script_error["failure"] == "host"
    assert "different turns" in report.script_error["detail"]


def test_one_control_can_be_requested(tmp_path):
    stub = StubProcess()
    runner = GameHostTrialRunner(tmp_path, turns=2, enabled=True, controls=1, run=stub)
    runner.run(_skill(CHECK), Seed("fixture", "paid"))
    assert len(stub.seen) == 2


@pytest.mark.parametrize(
    "comparator,values,candidate,answered,stage",
    [
        ("at_least", [43, 43], 44, False, "no_effect"),
        ("at_least", [43, 45], 48, True, None),
        ("at_least", [43, 45], 47, True, "control"),
        ("at_least", [43, 45], 46, True, "control"),
        ("at_least", [43, 43], 44, True, None),
        ("at_most", [41, 39], 36, True, None),
        ("at_most", [41, 39], 37, True, "control"),
    ],
)
def test_candidate_effect_and_margin_over_noise(
    tmp_path, comparator, values, candidate, answered, stage
):
    runner = GameHostTrialRunner(tmp_path, turns=2, enabled=True)
    seed = Seed("fixture", "paid")
    runner.controls[seed] = [
        (
            parse_arms(
                ARMS_OUT.replace("energy_reserves=43", f"energy_reserves={value}"),
                include_turn=True,
            )["paid"],
            None,
        )
        for value in values
    ]
    output = ARMS_OUT.replace("energy_reserves=43", f"energy_reserves={candidate}")
    if not answered:
        output = output.replace(
            "answered=1 fell_through=0 chosen=tech:2 outcomes=accepted",
            "answered=0 fell_through=3 chosen= outcomes=",
        )
    check = {
        "metric": "energy_reserves",
        "comparator": comparator,
        "target": 43 if comparator == "at_least" else 41,
        "horizon_turns": 2,
    }
    report = runner.judge(_skill(check), seed, 0, output)
    assert (report.verdict == "pass") is (stage is None)
    assert report.control_values == tuple(values)
    assert report.check.observed == candidate
    if stage is not None:
        refusal = next(r for r in report.refusals if r.stage == stage)
        if stage == "no_effect":
            assert refusal.detail == (
                "the skill answered no decision in 2 turns (3 fell through); "
                "a change it did not cause is not its effect"
            )
            assert report.fell_through and report.control_margin == 1
        else:
            detail = json.loads(refusal.detail)
            assert detail["reason"] == (
                f"margin {report.control_margin} does not exceed the control spread "
                f"{report.control_spread}"
            )
            assert detail["margin"] == report.control_margin
            assert detail["control_spread"] == report.control_spread


@pytest.mark.parametrize(
    "line", ["", "    reseed=4294967296\n", "    reseed=-1\n", "    reseed=1\n    reseed=1\n"]
)
def test_missing_or_invalid_reseed_is_a_host_error(tmp_path, line):
    runner = GameHostTrialRunner(tmp_path, turns=2, enabled=True)
    _, error = runner._rows(
        Seed("fixture", "paid"), 0, ARMS_OUT.replace("    reseed=1\n", line), ""
    )
    assert error["failure"] == "host" and "reseed line" in error["detail"]


def test_rng_seed_is_recorded_on_trial(tmp_path):
    runner = GameHostTrialRunner(
        tmp_path, turns=2, enabled=True, run=StubProcess(ARMS_OUT.replace("reseed=1", "reseed=42"))
    )
    report = runner.run(_skill(CHECK), Seed("fixture", "paid"))
    assert report.rng_seed == 42
    assert report.as_dict()["rng_seed"] == 42
