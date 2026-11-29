#!/usr/bin/env python3
"""Print engine faction metrics in practice, or the ordinary move diagnostic line.

Practice reads the read-only ``faction-metrics`` command result directly, including at load
before any decision. Values omitted by the engine stay absent; nothing is re-derived here.
"""

import json
import os
import sys


def diagnostics(result: dict) -> dict[str, str]:
    return dict(part.split("=", 1) for part in result.get("detail", "").split() if "=" in part)


def diagnostic_line(result: dict) -> str:
    t = diagnostics(result)
    return "    turn=%-4s pod=%-9s wp=%-9s spent=%-3s built=%-3s enroute=%-4s mode=%-2s ut=%s" % (
        result.get("turn"),
        t.get("pod"),
        t.get("wp"),
        t.get("spent"),
        t.get("colony_built"),
        t.get("enroute"),
        t.get("mode"),
        t.get("unit_turn"),
    )


def practice_line(result: dict) -> str:
    faction = os.environ.get("NA_PRACTICE_FACTION")
    if not faction:
        raise ValueError("NA_PRACTICE_FACTION is required in a practice arm")
    if result.get("ok") is not True:
        raise ValueError(f"faction-metrics host error: {result.get('detail', 'no detail')}")
    values = diagnostics(result)
    if values.pop("faction", None) != faction:
        raise ValueError("faction-metrics result belongs to another faction")
    if not values:
        raise ValueError("faction-metrics result has no metrics")
    return (
        "    turn="
        + str(result["turn"])
        + " "
        + " ".join(f"{key}={value}" for key, value in values.items())
    )


def main() -> None:
    with open(sys.argv[1], encoding="utf-8") as stream:
        result = json.load(stream)
    if "NA_PRACTICE_SKILL" in os.environ:
        print(practice_line(result))
    else:
        print(diagnostic_line(result))


if __name__ == "__main__":
    main()
