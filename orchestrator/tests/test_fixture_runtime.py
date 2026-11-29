"""fixture-runtime.py `loaded`: an arm is ready only when the fixture itself is in.

The payloads are the three `game-state` answers recorded while frozen-pod-seed1 loaded under
`play-thinker.sh headless` (no auto-turn): the menu, the autoload's placeholder world, then the
save. A baseline read in either of the first two measures the wrong board (the placeholder
world reports faction 1 with energy 10 and no bases), so only the last may count as ready.
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "fixture-runtime.py"

MENU = {
    "command": "game-state",
    "detail": "state=0x0 done=0 halted=1 turn=0 player=0 map_seed=24262 victory=none "
    "bases=1:0,2:0,3:0,4:0,5:0,6:0,7:0",
    "ok": True,
    "turn": 0,
    "halted": 1,
}
PLACEHOLDER = {**MENU, "detail": MENU["detail"].replace("player=0", "player=7")}
LOADED = {
    "command": "game-state",
    "detail": "state=0x0 done=0 halted=0 turn=32 player=7 map_seed=2 victory=none "
    "bases=1:3,2:6,3:5,4:4,5:4,6:4,7:1",
    "ok": True,
    "turn": 32,
    "halted": 0,
}


def _loaded(tmp_path: Path, payload: object, start: int = 32) -> int:
    result = tmp_path / "na-command-result"
    result.write_text(payload if isinstance(payload, str) else json.dumps(payload))
    return subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "loaded", str(result), str(start)],
        capture_output=True,
        text=True,
        timeout=30,
    ).returncode


def test_the_loaded_fixture_at_its_start_turn_is_ready(tmp_path):
    assert _loaded(tmp_path, LOADED) == 0


@pytest.mark.parametrize(
    "payload",
    [
        MENU,
        PLACEHOLDER,
        {**LOADED, "turn": 33},  # already a turn past the fixture: the skill may have acted
        {**LOADED, "halted": 1, "detail": LOADED["detail"].replace("halted=0", "halted=1")},
        {**LOADED, "ok": False},
        {**LOADED, "command": "move-stats"},
        "",  # half-written or absent result
        "{not json",
    ],
    ids=["menu", "placeholder", "past-start", "halted", "not-ok", "other-command", "empty", "bad"],
)
def test_anything_else_is_not_ready(tmp_path, payload):
    assert _loaded(tmp_path, payload) == 1
