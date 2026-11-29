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


def loaded(result_path: Path, start: int) -> bool:
    """Whether a ``game-state`` result shows the fixture itself, loaded and running.

    The command channel answers long before the save is in: first at the menu (turn 0, no
    living faction), then on a placeholder world the autoload passes through (turn 0, halted,
    another map seed), and only then on the fixture. Reading a baseline in either earlier phase
    measures the wrong board, so readiness is the fixture's own start turn with the game not
    halted, never merely an answer.
    """
    try:
        result = json.loads(result_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    detail = result.get("detail") or ""
    return (
        result.get("command") == "game-state"
        and result.get("ok") is True
        and result.get("turn") == start
        and result.get("halted") == 0
        and re.search(r"\bhalted=0\b", detail) is not None
    )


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
    elif sys.argv[1] == "loaded":
        sys.exit(0 if loaded(Path(sys.argv[2]), int(sys.argv[3])) else 1)
    elif sys.argv[1] == "live":
        sys.exit(0 if live_game(sys.argv[2]) else 1)
    else:
        raise SystemExit("unknown fixture runtime command")
