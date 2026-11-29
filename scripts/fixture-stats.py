#!/usr/bin/env python3
"""Print one fixture-arm stats line for the turn in ``na-command-result``.

Outside practice (``NA_PRACTICE_SKILL`` unset) this is the move diagnostic line fixture arms
have always printed, and nothing is fetched. In a practice arm it adds the exact world-view
metrics the arm's own orchestrator saw for that faction and turn (``/practice/metrics``), so
the line carries ``metrics.VOCABULARY`` names that a success check can judge, with no value
re-derived here.

Seat mode: the request carries that seat's token as ``X-NA-Seat``, taken from
``NA_SEAT_TOKEN`` or else read from ``$NA_RUN_DIR/seat-<faction>/token`` (the 0600 file the
service writes at start). The token never goes on a command line.
"""

import json
import os
import sys
import urllib.parse
import urllib.request
from pathlib import Path

#: The service's seat header (``neural_amplifier.seats.SEAT_HEADER``); this script runs under
#: the system Python, outside the orchestrator's environment, so it does not import it.
SEAT_HEADER = "X-NA-Seat"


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


def seat_token(faction: object) -> str | None:
    token = os.environ.get("NA_SEAT_TOKEN")
    if token:
        return token.strip()
    run_dir = os.environ.get("NA_RUN_DIR")
    if run_dir and faction is not None:
        path = Path(run_dir) / f"seat-{faction}" / "token"
        if path.is_file():
            return path.read_text(encoding="utf-8").strip() or None
    return None


def practice_line(result: dict) -> str:
    query: dict[str, object] = {"turn": result["turn"]}
    faction = os.environ.get("NA_PRACTICE_FACTION", result.get("faction_id"))
    if faction is not None:
        query["faction_id"] = faction
    endpoint = os.environ.get("NA_PRACTICE_ENDPOINT", "http://127.0.0.1:8000")
    request = urllib.request.Request(
        endpoint + "/practice/metrics?" + urllib.parse.urlencode(query)
    )
    token = seat_token(faction)
    if token:
        request.add_header(SEAT_HEADER, token)
    with urllib.request.urlopen(request, timeout=5) as response:
        snapshot = json.load(response)
    if snapshot["turn"] != result["turn"] or not snapshot["metrics"]:
        raise ValueError("no world-view metrics for this fixture turn")
    # Engine metric values take precedence over diagnostic fields with the same name.
    values = {**diagnostics(result), **snapshot["metrics"]}
    return (
        "    turn="
        + str(result["turn"])
        + " "
        + " ".join(f"{key}={value}" for key, value in sorted(values.items()))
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
