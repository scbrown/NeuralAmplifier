"""Offline endpoint scorer for the fixed never-hurry preregistration."""

import argparse
import copy
import json
import math
from pathlib import Path

SPEC = Path(__file__).with_name("2026-12-02-practice-never-hurry.json")
METRICS = ("energy_reserves", "military_units", "pop_total", "base_count")


def score(data, spec):
    """Return INVALID for incomplete/mismatched arms; never drop an adverse pair."""
    try:
        if spec["samples_per_arm"] == 16:
            if data["preregistration"] != spec["id"] or data["policy_code"] != spec["policy_code"]:
                raise ValueError("preregistration or policy bytes differ")
        config = data["configuration"]
        for key in ("samples_per_arm", "measured_faction", "llm_factions", "model_calls"):
            if config[key] != spec[key]:
                raise ValueError(f"configuration mismatch: {key}")
        if data["source"] != spec["source"]:
            raise ValueError("source pins differ")
        if len(data["pairs"]) != len(spec["fixtures"]):
            raise ValueError("missing or extra pairs")
        gains = {m: [] for m in METRICS}
        for pair, fixture, expected_start in zip(
            data["pairs"], spec["fixtures"], spec["start_turns"], strict=True
        ):
            for key, value in fixture.items():
                if pair[key] != value:
                    raise ValueError(f"fixture mismatch: {key}")
            samples = []
            for arm in spec["arm_order"]:
                if pair[arm]["status"] != spec["required_arm_status"]:
                    raise ValueError("arm did not complete")
                rows = pair[arm]["samples"]
                if len(rows) != spec["samples_per_arm"]:
                    raise ValueError("wrong sample count")
                for row in rows:
                    for key in ("turn", *METRICS):
                        value = row[key]
                        if (
                            isinstance(value, bool)
                            or not isinstance(value, (int, float))
                            or not math.isfinite(value)
                        ):
                            raise ValueError("non-finite or nonnumeric sample")
                start = rows[0]["turn"]
                if (
                    start != expected_start
                    or start != int(start)
                    or [r["turn"] for r in rows] != list(range(int(start), int(start) + len(rows)))
                ):
                    raise ValueError("nonconsecutive turns")
                samples.append(rows)
            control, policy = samples
            if control[0] != policy[0]:
                raise ValueError("unmatched baseline")
            for metric in METRICS:
                gains[metric].append(
                    (policy[-1][metric] - policy[0][metric])
                    - (control[-1][metric] - control[0][metric])
                )
        strict = {m: all(v >= spec["margin"] for v in values) for m, values in gains.items()}
        return {
            "verdict": "POSITIVE" if strict[spec["metric"]] else "NEGATIVE",
            "policy_minus_control": gains,
            "strict_improvement_on_every_fixture": strict,
        }
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        return {"verdict": "INVALID", "reason": str(exc)}


def score_slice9(data, spec):
    """Explicit retrospective profile; never treats 14 advances as the next trial."""
    historical = copy.deepcopy(data)
    # Slice 9 ran under its own driver; the amended spec pins the never-hurry driver.
    source = dict(spec["source"], driver_sha256=spec["slice9_driver_sha256"])
    profile = dict(spec, samples_per_arm=15, source=source)
    for pair in historical.get("pairs", []):
        for arm in ("control", "policy"):
            pair[arm]["status"] = "complete"
    result = score(historical, profile)
    result["profile"] = "slice9-retrospective-14-advances"
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", type=Path)
    parser.add_argument(
        "--slice9", action="store_true", help="Historical 15-sample regression only"
    )
    parser.add_argument(
        "--spec", type=Path, default=SPEC, help="Preregistration spec (default: the first one)"
    )
    args = parser.parse_args()
    scorer = score_slice9 if args.slice9 else score
    print(
        json.dumps(
            scorer(json.loads(args.results.read_text()), json.loads(args.spec.read_text())),
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
