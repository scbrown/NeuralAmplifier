#!/usr/bin/env python3
"""Print move diagnostics plus exact world-view metrics for the same faction and turn."""

import json
import os
import sys
import urllib.parse
import urllib.request


def main() -> None:
    with open(sys.argv[1], encoding="utf-8") as stream:
        result = json.load(stream)
    query = {"turn": result["turn"]}
    faction = os.environ.get("NA_PRACTICE_FACTION", result.get("faction_id"))
    if faction is not None:
        query["faction_id"] = faction
    endpoint = os.environ.get("NA_PRACTICE_ENDPOINT", "http://127.0.0.1:8000")
    with urllib.request.urlopen(
        endpoint + "/practice/metrics?" + urllib.parse.urlencode(query), timeout=5
    ) as response:
        snapshot = json.load(response)
    if snapshot["turn"] != result["turn"] or not snapshot["metrics"]:
        raise ValueError("no world-view metrics for this fixture turn")
    diagnostics = dict(
        part.split("=", 1) for part in result.get("detail", "").split() if "=" in part
    )
    # Engine metric values take precedence over diagnostic fields with the same name.
    values = {**diagnostics, **snapshot["metrics"]}
    print("    turn=" + str(result["turn"]) + " " + " ".join(
        f"{key}={value}" for key, value in sorted(values.items())
    ))


if __name__ == "__main__":
    main()
