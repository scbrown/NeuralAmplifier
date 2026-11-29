"""Summarize an owned practice arm's decision evidence (missing evidence fails loudly)."""

import json
import sys
from pathlib import Path


def summarize(path: Path) -> str:
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    answered = [row for row in rows if not row["fell_through"]]
    chosen = ",".join(row["action_id"] for row in answered)
    outcomes = ",".join("accepted" if row["kept"] else "refused" for row in answered)
    return (
        f"    decisions answered={len(answered)} "
        f"fell_through={len(rows) - len(answered)} chosen={chosen} outcomes={outcomes}"
    )


if __name__ == "__main__":
    path = Path(sys.argv[1])
    print(summarize(path))
    if "--views" in sys.argv[2:]:
        for line in path.read_text(encoding="utf-8").splitlines():
            print("    decision " + json.dumps(json.loads(line), separators=(",", ":")))
