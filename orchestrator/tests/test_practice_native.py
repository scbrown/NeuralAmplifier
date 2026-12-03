"""The engine's own answer is recorded beside each practice decision; no game or model."""

import json
from pathlib import Path

from neural_amplifier.contract import Action, WorldView
from neural_amplifier.practice import Seed, TrialReport
from neural_amplifier.practice_game import native_counts, parse_decision_views
from neural_amplifier.practice_skill import PracticeBrain

CAPTURED = Path(__file__).parent / "fixtures" / "captured" / "base_hurry_turn42.json"


def recorded(tmp_path: Path, view: WorldView, proposals: list[tuple[str, bool]]) -> list[dict]:
    brain = object.__new__(PracticeBrain)  # record needs only the final proposals
    brain.proposals = proposals
    tmp_path.mkdir(parents=True, exist_ok=True)
    path = tmp_path / "log"
    brain.record(str(path), view)
    return [json.loads(line) for line in path.read_text().splitlines()]


def hurry() -> WorldView:
    return WorldView.model_validate(json.loads(CAPTURED.read_text()))


def test_fallthrough_row_carries_the_native_answer(tmp_path):
    [row] = recorded(tmp_path, hurry(), [])
    assert row["fell_through"] is True
    assert row["native_choice"] == "hurry:none"
    assert row["native_label"] == "Do not hurry"
    assert row["agreed_with_native"] is None  # nothing chosen, so nothing to agree with


def test_answered_rows_say_whether_they_matched_the_engine(tmp_path):
    [same] = recorded(tmp_path / "a", hurry(), [("hurry:none", True)])
    [other] = recorded(tmp_path / "b", hurry(), [("hurry:now", True)])
    assert same["agreed_with_native"] is True
    assert other["agreed_with_native"] is False
    assert other["native_choice"] == "hurry:none"


def test_withheld_or_foreign_native_answer_is_null(tmp_path):
    view = WorldView(
        engine="thinker",
        scope="base",
        faction="Gaians",
        turn=42,
        surface_id="base.production",
        action_space=[Action(id="unit:1", action="Scout")],
    )
    [row] = recorded(tmp_path / "a", view, [("unit:1", True)])
    assert row["native_choice"] is None and row["agreed_with_native"] is None
    foreign = view.model_copy(update={"native_choice": 7})  # an item id, not an offered id
    [row] = recorded(tmp_path / "b", foreign, [("unit:1", True)])
    assert row["native_choice"] == "7"
    assert row["native_label"] is None and row["agreed_with_native"] is None


def test_native_counts_per_surface_and_old_logs():
    rows = [
        {"surface": "base.hurry", "native_choice": "hurry:none"},
        {"surface": "base.hurry", "native_choice": "hurry:none"},
        {"surface": "faction.se", "native_choice": "se:none"},
        {"surface": "base.production", "native_choice": None},
        {"surface": "base.hurry"},  # written before the field existed
    ]
    assert native_counts(rows) == {"base.hurry": {"hurry:none": 2}, "faction.se": {"se:none": 1}}
    assert native_counts([]) == {}


def test_counts_come_through_the_arm_output_parser(tmp_path):
    rows = recorded(tmp_path, hurry(), [])
    stdout = "=== ARM as_captured start_turn=42   setup: none\n" + "".join(
        "    decision " + json.dumps(r) + "\n" for r in rows
    )
    assert native_counts(parse_decision_views(stdout, "as_captured")) == {
        "base.hurry": {"hurry:none": 1}
    }


def test_report_serializes_counts_only_when_present():
    assert "native_choices" not in TrialReport(Seed("old"), "fail").as_dict()
    report = TrialReport(Seed("s"), "pass", native_choices={"base.hurry": {"hurry:none": 3}})
    assert report.as_dict()["native_choices"] == {"base.hurry": {"hurry:none": 3}}
