"""Real action vocabulary reaches practice feedback without a game or a model."""

import json
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

import pytest

from neural_amplifier.contract import Action, WorldView
from neural_amplifier.practice import CheckVerdict, Goal, RoundFeedback, Seed, TrialReport
from neural_amplifier.practice_author import OBSERVED_DECISIONS_CAP, SYSTEM, prompt
from neural_amplifier.practice_game import (
    GameHostTrialRunner,
    parse_decision_views,
    parse_decisions,
)
from neural_amplifier.practice_skill import PracticeBrain

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "practice-decisions.py"
VIEW = {
    "surface": "base.production",
    "action_space": [{"id": "unit:2", "action": "Recycling Tanks", "role": "facility", "cost": 40}],
}


@pytest.mark.parametrize("with_view", [False, True])
def test_log_round_trip(tmp_path, with_view):
    row = {"surface": "base.production", "action_id": "unit:2", "kept": True, "fell_through": False}
    if with_view:
        row.update(view=VIEW, action_label="Recycling Tanks")
    path = tmp_path / "decisions.jsonl"
    path.write_text(json.dumps(row) + "\n")
    done = subprocess.run(
        [sys.executable, str(SCRIPT), str(path), "--views"],
        capture_output=True,
        text=True,
        check=True,
    )
    stdout = "=== ARM test\n" + done.stdout
    orders, fallen = parse_decisions(stdout, "test")
    assert orders[0].what == "unit:2" and fallen == 0
    assert parse_decision_views(stdout, "test") == [row]
    assert parse_decision_views("=== ARM test\n" + done.stdout.splitlines()[0], "test") == []


def test_record_bounds_the_view_and_labels_choice_beyond_sample(tmp_path):
    view = WorldView(
        engine="thinker",
        scope="turn",
        faction="Gaians",
        turn=42,
        surface_id="base.production",
        action_space=[
            Action(id=f"unit:{i}", action="a" * 100, role="r" * 100, cost=40) for i in range(14)
        ],
    )
    # record only needs the final proposals, no running skill interpreter.
    brain = object.__new__(PracticeBrain)
    brain.proposals = [("unit:13", True)]
    path = tmp_path / "log"
    brain.record(str(path), view)
    row = json.loads(path.read_text())
    assert len(row["view"]["action_space"]) == 12
    assert row["view"]["action_space"][0] == {
        "id": "unit:0",
        "action": "a" * 60,
        "role": "r" * 60,
        "cost": 40,
    }
    assert row["action_label"] == "a" * 60


def test_prompt_examples_deduplicate_and_choices_show_delta():
    trial = TrialReport(
        Seed("one"),
        "fail",
        control_examples=(VIEW,),
        chosen_actions=(("base.production", "Recycling Tanks"),) * 5,
        check=CheckVerdict("energy", False, 10, ""),
        control_observed=15,
    )
    history = [RoundFeedback(1, "skill", trials=(trial, trial))]
    data = json.loads(prompt(Goal("goal", "desc"), history))
    assert data["Observed decisions"].count("Recycling Tanks") == 1
    report = data["earlier_rounds"][0]["trials"][0]
    assert report["chosen_action_counts"] == ["base.production: Recycling Tanks x5"]
    assert report["metric_delta_vs_control"] == -5
    assert "control_examples" not in report
    assert "Never hard-code an action id: find actions by role or name." in SYSTEM
    many = tuple(
        {"surface": f"surface:{i:03}", "action_space": VIEW["action_space"]} for i in range(100)
    )
    long_history = [
        RoundFeedback(1, "s", trials=(TrialReport(Seed("a"), "pass", control_examples=many),))
    ]
    text = prompt(Goal("g", "d"), long_history)
    assert len(json.loads(text)["Observed decisions"]) <= OBSERVED_DECISIONS_CAP
    assert text == prompt(Goal("g", "d"), long_history)


def test_old_report_dictionary_is_unchanged_and_examples_empty():
    trial = TrialReport(Seed("old"), "fail")
    old = asdict(trial)
    del old["control_examples"], old["chosen_actions"], old["native_choices"]
    assert trial.as_dict() == old
    assert (
        json.loads(prompt(Goal("g", "d"), [RoundFeedback(1, "s", trials=(trial,))]))[
            "Observed decisions"
        ]
        == ""
    )


def test_runner_retains_control_examples_only(tmp_path):
    from test_practice_author_game import ARMS_OUT, StubProcess, _skill

    class ObservedProcess(StubProcess):
        def __call__(self, argv, env, timeout):
            done = super().__call__(argv, env, timeout)
            control = self.seen[-1][1]["skill"] == "practice_control"
            view = VIEW if control else {**VIEW, "surface": "candidate_only"}
            row = {
                "surface": "base.production",
                "view": view,
                "action_label": "Recycling Tanks",
                "fell_through": control,
            }
            return subprocess.CompletedProcess(
                argv,
                0,
                done.stdout.replace(
                    "=== done", ("    decision " + json.dumps(row) + "\n") * 5 + "=== done"
                ),
                "",
            )

    runner = GameHostTrialRunner(tmp_path, turns=2, enabled=True, run=ObservedProcess(ARMS_OUT))
    report = runner.run(
        _skill({"metric": "base_count", "comparator": "at_least", "target": 3, "horizon_turns": 2}),
        Seed("fixture", "paid"),
    )
    assert report.control_examples == (VIEW,) * 3
    assert report.chosen_actions == (("base.production", "Recycling Tanks"),) * 5
    assert report.verdict == "pass"
