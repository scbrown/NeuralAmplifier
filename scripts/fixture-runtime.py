#!/usr/bin/env python3
"""Read fixture start turns and detect a live game in an owned Wine prefix."""

import json
import os
import re
import sys
from pathlib import Path


def start_turn(path: Path) -> int:
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data.get("turn"), int):
        return data["turn"]
    match = re.search(r"\bturn=(\d+)\b", data.get("readings", {}).get("game-state", ""))
    if match is None:
        raise ValueError("fixture metadata has no start turn")
    return int(match.group(1))


def live_game(prefix: str) -> bool:
    expected = os.path.realpath(prefix)
    for process in Path("/proc").iterdir():
        if not process.name.isdigit():
            continue
        try:
            command = (process / "cmdline").read_bytes().lower()
            if b"terranx" not in command and b"thinker.exe" not in command:
                continue
            env = (process / "environ").read_bytes().split(b"\0")
            for field in env:
                if field.startswith(b"WINEPREFIX="):
                    if os.path.realpath(os.fsdecode(field.split(b"=", 1)[1])) == expected:
                        return True
        except (FileNotFoundError, ProcessLookupError):
            continue
        except PermissionError:
            # Other users' processes cannot belong to this user's Wine server.
            if process.stat().st_uid == os.getuid():
                raise
    return False


if __name__ == "__main__":
    if sys.argv[1] == "start-turn":
        print(start_turn(Path(sys.argv[2])))
    elif sys.argv[1] == "result-turn":
        print(json.loads(Path(sys.argv[2]).read_text())["turn"])
    elif sys.argv[1] == "live":
        sys.exit(0 if live_game(sys.argv[2]) else 1)
    else:
        raise SystemExit("unknown fixture runtime command")
