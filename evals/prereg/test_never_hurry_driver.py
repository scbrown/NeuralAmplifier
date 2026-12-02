"""The v2 driver's treatment rule and positive control; no game, model or orchestrator env."""

import copy
import hashlib
import json
import unittest
from pathlib import Path

import never_hurry_driver as driver
from score_practice import SPEC, score

HERE = Path(__file__).parent
V2 = HERE / "2026-12-02-practice-never-hurry-v2.json"
CAPTURED = HERE.parent.parent / "orchestrator/tests/fixtures/captured/base_hurry_turn42.json"
OFFER = [
    {"id": "hurry:none", "action": "Do not hurry", "cost": 0},
    {"id": "hurry:now", "action": "Hurry production", "cost": 120},
]


def row(surface="base.hurry", action_id=None, kept=False, offer=OFFER):
    return {
        "surface": surface,
        "action_id": action_id,
        "kept": kept,
        "fell_through": action_id is None,
        "view": {"surface": surface, "action_space": offer},
    }


def run_policy(code, view):
    """Run preregistered policy bytes as plain Python; choose() returns the chosen id."""
    scope = {"choose": lambda action_id, _reason: action_id}
    exec(code, scope)  # noqa: S102 - fixed, checked-in preregistration bytes
    return scope["on_decision"](view)


class PolicyBytes(unittest.TestCase):
    """The v1 defect, reproduced on the captured view as on_decision receives it."""

    def setUp(self):
        self.view = json.loads(CAPTURED.read_text())  # WorldView.model_dump() shape
        self.v1 = json.loads(SPEC.read_text())
        self.v2 = json.loads(V2.read_text())

    def test_captured_view_is_the_pinned_positive_control(self):
        pc = self.v2["positive_control"]
        self.assertEqual(hashlib.sha256(CAPTURED.read_bytes()).hexdigest(), pc["world_view_sha256"])
        self.assertTrue(CAPTURED.as_posix().endswith(pc["world_view"]))
        self.assertEqual(self.view["surface_id"], "base.hurry")
        self.assertNotIn("surface", self.view)

    def test_v1_policy_is_inert_and_v2_answers(self):
        self.assertIsNone(run_policy(self.v1["policy_code"], self.view))
        self.assertEqual(run_policy(self.v2["policy_code"], self.view), "hurry:none")

    def test_v2_changes_only_the_surface_key(self):
        self.assertEqual(
            self.v1["policy_code"].replace('"surface"', '"surface_id"'), self.v2["policy_code"]
        )

    def test_driver_pin_matches_the_checked_in_driver(self):
        digest = hashlib.sha256((HERE / "never_hurry_driver.py").read_bytes()).hexdigest()
        self.assertEqual(self.v2["source"]["driver_sha256"], digest)


class TreatmentRule(unittest.TestCase):
    def test_every_offer_treated_is_complete(self):
        rows = [row(action_id="hurry:none", kept=True)] * 3 + [row("base.production")]
        self.assertEqual(driver.arm_reasons("policy", rows), [])
        self.assertEqual(driver.exposure(rows)["offers"], 3)

    def test_zero_answers_on_offers_is_invalid(self):
        """The v1 run: 60 offers, every one fell through, recorded as complete."""
        rows = [row()] * 60 + [row("faction.se")] * 5
        [reason] = driver.arm_reasons("policy", rows)
        self.assertIn("treatment not exercised: 0 of 60", reason)

    def test_missed_offer_is_invalid(self):
        rows = [row(action_id="hurry:none", kept=True), row()]
        self.assertEqual(driver.arm_reasons("policy", rows), ["treatment missed 1 of 2 offers"])

    def test_refused_or_wrong_action_counts_as_missed(self):
        for bad in (row(action_id="hurry:none", kept=False), row(action_id="hurry:now", kept=True)):
            with self.subTest(bad=bad):
                rows = [row(action_id="hurry:none", kept=True), bad]
                self.assertEqual(len(driver.arm_reasons("policy", rows)), 1)

    def test_no_offer_is_invalid(self):
        rows = [row("base.production"), row(offer=[OFFER[1]])]
        [reason] = driver.arm_reasons("policy", rows)
        self.assertIn("never offered", reason)
        self.assertIn("never offered", driver.arm_reasons("policy", [])[0])

    def test_answer_outside_target_is_invalid(self):
        rows = [row(action_id="hurry:none", kept=True), row("base.production", "unit:2", True)]
        self.assertEqual(
            driver.arm_reasons("policy", rows), ["policy answered 1 decisions outside the target"]
        )

    def test_control_must_not_answer(self):
        self.assertEqual(driver.arm_reasons("control", [row()] * 4), [])
        self.assertEqual(
            driver.arm_reasons("control", [row(), row(action_id="hurry:none", kept=True)]),
            ["control answered 1 decisions"],
        )


class PositiveControl(unittest.TestCase):
    def fake(self, policy_answer, control_answer=None):
        def decide(code):
            return control_answer if code == driver.CONTROL_CODE else policy_answer

        return decide

    def test_treatment_answer_passes(self):
        driver.positive_control(self.fake("hurry:none"), "policy", "hurry:none")

    def test_inert_policy_refuses_before_game_time(self):
        with self.assertRaisesRegex(SystemExit, "inert policy"):
            driver.positive_control(self.fake(None), "policy", "hurry:none")

    def test_wrong_action_refuses(self):
        with self.assertRaises(SystemExit):
            driver.positive_control(self.fake("hurry:now"), "policy", "hurry:none")

    def test_answering_control_refuses(self):
        with self.assertRaisesRegex(SystemExit, "passthrough"):
            driver.positive_control(self.fake("hurry:none", "hurry:now"), "policy", "hurry:none")


class ScoringV2(unittest.TestCase):
    def setUp(self):
        self.spec = json.loads(V2.read_text())
        old = json.loads((HERE.parent / "runs/practice-headroom-20261130/results.json").read_text())
        self.data = copy.deepcopy(old)
        self.data.update(preregistration=self.spec["id"], policy_code=self.spec["policy_code"])
        self.data["configuration"]["samples_per_arm"] = 16
        self.data["source"] = dict(self.spec["source"])
        for pair in self.data["pairs"]:
            for arm in ("control", "policy"):
                rows = pair[arm]["samples"]
                rows.append(dict(rows[-1], turn=rows[-1]["turn"] + 1))
                pair[arm]["status"] = "complete"
            pair["policy"]["samples"][-1]["energy_reserves"] = (
                pair["control"]["samples"][-1]["energy_reserves"] + 1
            )

    def test_boundary_positive_under_v2(self):
        self.assertEqual(score(self.data, self.spec)["verdict"], "POSITIVE")

    def test_v1_bytes_and_ids_are_invalid_under_v2(self):
        v1 = json.loads(SPEC.read_text())
        for mutate in (
            lambda d: d.update(policy_code=v1["policy_code"]),
            lambda d: d.update(preregistration=v1["id"]),
            lambda d: d["source"].update(driver_sha256=v1["source"]["driver_sha256"]),
        ):
            with self.subTest(mutate=mutate):
                data = copy.deepcopy(self.data)
                mutate(data)
                self.assertEqual(score(data, self.spec)["verdict"], "INVALID")


if __name__ == "__main__":
    unittest.main()
