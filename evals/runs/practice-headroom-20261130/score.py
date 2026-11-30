# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Recompute matched headroom deltas using only the committed numeric samples."""

import json
from pathlib import Path

METRICS = ("military_units", "energy_reserves", "pop_total", "base_count")


def main() -> None:
    data = json.loads(Path(__file__).with_name("results.json").read_text())
    assert len(data["pairs"]) == 3
    gains = {metric: [] for metric in METRICS}
    for pair in data["pairs"]:
        control = pair["control"]["samples"]
        policy = pair["policy"]["samples"]
        assert len(control) == len(policy) == 15
        assert control[0] == policy[0]
        turns = list(range(int(control[0]["turn"]), int(control[0]["turn"]) + 15))
        assert [row["turn"] for row in control] == turns
        assert [row["turn"] for row in policy] == turns
        print(pair["fixture"])
        for metric in METRICS:
            before = control[-1][metric] - control[0][metric]
            after = policy[-1][metric] - policy[0][metric]
            difference = after - before
            assert before == pair["control_delta"][metric]
            assert after == pair["policy_delta"][metric]
            assert difference == pair["policy_minus_control"][metric]
            gains[metric].append(difference)
            print(f"  {metric}: control={before:+g} policy={after:+g} difference={difference:+g}")
    gates = {metric: all(value >= 1 for value in values) for metric, values in gains.items()}
    assert gates == data["strict_improvement_on_every_fixture"]
    print("Strict improvement on every fixture:", json.dumps(gates, sort_keys=True))
    print("Three states from one map; 15 samples / 14 advances; no verified-skill claim.")


if __name__ == "__main__":
    main()
