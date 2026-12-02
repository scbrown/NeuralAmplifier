"""Known-answer endpoint and invalid-arm checks; no game or model."""

import copy
import json
import unittest

from score_practice import SPEC, score, score_slice9


class ScoringTests(unittest.TestCase):
    def setUp(self):
        self.spec = json.loads(SPEC.read_text())
        self.old = json.loads(
            (SPEC.parent.parent / "runs/practice-headroom-20261130/results.json").read_text()
        )
        self.data = copy.deepcopy(self.old)
        self.data["preregistration"] = self.spec["id"]
        self.data["policy_code"] = self.spec["policy_code"]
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

    def test_boundary_positive(self):
        result = score(self.data, self.spec)
        self.assertEqual(result["verdict"], "POSITIVE")
        self.assertEqual(result["policy_minus_control"]["energy_reserves"], [1, 1, 1])

    def test_one_fixture_zero_is_negative(self):
        self.data["pairs"][1]["policy"]["samples"][-1]["energy_reserves"] -= 1
        self.assertEqual(score(self.data, self.spec)["verdict"], "NEGATIVE")

    def test_invalid_arms_cannot_be_excluded(self):
        mutations = [
            lambda d: d.update(policy_code="different"),
            lambda d: d.update(preregistration="different"),
            lambda d: d["pairs"].pop(),
            lambda d: d["pairs"][0]["policy"].update(status="timeout"),
            lambda d: d["pairs"][0]["policy"].pop("status"),
            lambda d: d["pairs"][0]["policy"]["samples"].pop(),
            lambda d: d["pairs"][0]["policy"]["samples"][1].update(turn=99),
            lambda d: d["pairs"][0]["policy"]["samples"][0].update(energy_reserves=0),
            lambda d: d["pairs"][0]["policy"]["samples"][-1].update(energy_reserves=float("nan")),
            lambda d: d["pairs"][0].update(rng_reseed=2),
            lambda d: d["pairs"][0].update(fixture_sha256="wrong"),
            lambda d: d["source"].update(neural_amplifier_commit="wrong"),
            lambda d: d["source"].update(driver_sha256=self.spec["slice9_driver_sha256"]),
            lambda d: d["configuration"].update(model_calls=1),
        ]
        for mutate in mutations:
            with self.subTest(mutate=mutate):
                data = copy.deepcopy(self.data)
                mutate(data)
                self.assertEqual(score(data, self.spec)["verdict"], "INVALID")

    def test_slice9_negative_without_changing_published_data(self):
        result = score_slice9(self.old, self.spec)
        self.assertEqual(result["verdict"], "NEGATIVE")
        self.assertEqual(result["policy_minus_control"]["military_units"], [0, 5, 7])
        self.assertEqual(result["policy_minus_control"]["energy_reserves"], [15, 0, -1])
        self.assertFalse(any(result["strict_improvement_on_every_fixture"].values()))
        self.assertEqual(score(self.old, self.spec)["verdict"], "INVALID")


if __name__ == "__main__":
    unittest.main()
