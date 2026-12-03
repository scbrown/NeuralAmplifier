"""fixture-runtime.py `loaded`: an arm is ready only when the fixture itself is in.

The payloads are the three `game-state` answers recorded while frozen-pod-seed1 loaded under
`play-thinker.sh headless` (no auto-turn): the menu, the autoload's placeholder world, then the
save. A baseline read in either of the first two measures the wrong board (the placeholder
world reports faction 1 with energy 10 and no bases), so only the last may count as ready.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "fixture-runtime.py"


def _practice_routing(tmp_path, text, faction=1):
    path = tmp_path / "thinker.ini"
    path.write_text(text)
    return subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "practice-routing", str(path), str(faction)],
        capture_output=True,
        text=True,
        timeout=30,
    )


@pytest.mark.parametrize("faction", [0, 1, 7])
def test_practice_routes_only_the_measured_faction(tmp_path, faction):
    text = (
        "[thinker]\nskip_faction=0\nskip_faction=1\n"
        f"llm_factions={1 << faction} ; measured faction\n"
        "llm_endpoint=http://127.0.0.1:8000/\n"
    )
    assert _practice_routing(tmp_path, text, faction).returncode == 0


@pytest.mark.parametrize(
    "text",
    [
        "[DEFAULT]\nllm_factions=2\nllm_endpoint=http://127.0.0.1:8000\n[thinker]\n",
        "[thinker]\nLLM_FACTIONS=2\nllm_endpoint=http://127.0.0.1:8000\n",
        "[thinker]\nllm_factions=2\nllm_endpoint=http://127.0.0.1:8000/decide\n",
    ],
)
def test_practice_refuses_routing_the_engine_will_not_use(tmp_path, text):
    result = _practice_routing(tmp_path, text)
    assert result.returncode != 0
    assert "practice routing refused" in result.stderr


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


@pytest.mark.parametrize(
    "metadata,env,expected",
    [
        ({"rng_seed": 0}, "9", 0),
        ({"rng_seed": "4294967295"}, "bad", 4294967295),
        ({}, "42", 42),
        ({}, None, 1),
    ],
)
def test_rng_seed_precedence(tmp_path, metadata, env, expected):
    result = _rng_seed(tmp_path, metadata, env)
    assert result.returncode == 0
    assert result.stdout.strip() == str(expected)


def _rng_seed(tmp_path, metadata, value):
    path = tmp_path / "fixture.json"
    path.write_text(json.dumps(metadata))
    env = dict(os.environ)
    env.pop("NA_FIXTURE_RNG_SEED", None)
    if value is not None:
        env["NA_FIXTURE_RNG_SEED"] = value
    return subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "rng-seed", str(path)],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


@pytest.mark.parametrize(
    "value",
    [None, True, False, -1, 4294967296, 1.0, "", "-1", "+1", "1.0", "0x10", " 1", "1\n", [], {}],
)
def test_invalid_fixture_seed_never_falls_back(tmp_path, value):
    assert _rng_seed(tmp_path, {"rng_seed": value}, "1").returncode != 0


@pytest.mark.parametrize("value", ["", "-1", "4294967296", "1.5", "true"])
def test_invalid_environment_seed(tmp_path, value):
    assert _rng_seed(tmp_path, {}, value).returncode != 0


@pytest.mark.parametrize(
    "payload",
    [
        {"command": "reseed", "ok": False, "detail": "unknown command"},
        {"command": "sample", "ok": True, "detail": "reseed=1"},
        {"command": "reseed", "ok": True, "detail": "reseed=2"},
        {"command": "reseed", "ok": 1, "detail": "reseed=1"},
        "bad json",
    ],
)
def test_reseed_acknowledgement_must_match(tmp_path, payload):
    path = tmp_path / "result"
    path.write_text(payload if isinstance(payload, str) else json.dumps(payload))
    result = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "reseeded", str(path), "1"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 1


@pytest.mark.parametrize("state", ["pending", "claimed", "empty", "expired", "unavailable"])
def test_stats_wait_distinguishes_a_held_seat(tmp_path, state):
    """Exercise the real shell command wait and sample against a fake game/queue."""
    import http.server
    import threading
    import time

    result = tmp_path / "na-command-result"

    class Queue(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            assert self.path == "/agent/waiting"
            assert self.headers["X-NA-Seat"] == "test-seat"
            if state == "unavailable":
                self.send_error(403)
                return
            rows = (
                []
                if state == "empty"
                else [
                    {
                        "surface_id": "base.production",
                        "status": "claimed" if state == "expired" else state,
                        "age_seconds": 12,
                    }
                ]
            )
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({"waiting": rows}).encode())
            if state in ("pending", "claimed"):
                # A seat answers; the engine can now consume the original stats command.
                time.sleep(0.03)
                result.write_text('{"turn":48,"detail":""}')

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Queue)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    (tmp_path / "thinker.ini").write_text(
        f"[thinker]\nllm_endpoint=http://127.0.0.1:{server.server_port}\nllm_timeout_ms=10\n"
    )
    source = (SCRIPT.parent / "fixture_arms.sh").read_text()
    functions = source[source.index("command_result() {") : source.index('for arm in "$@"; do')]
    env = {
        **os.environ,
        "NA_SEAT_TOKEN": "test-seat",
        "FIXTURE_COMMAND_WAIT_ATTEMPTS": "1",
        "FIXTURE_COMMAND_WAIT_DELAY": "0.01",
        "FIXTURE_HELD_DECISION_WAIT_SECONDS": "0.15",
    }
    try:
        run = subprocess.run(
            [
                "bash",
                "-c",
                'set -euo pipefail\nNA="$1"; G="$2"; stats_command=move-stats\n'
                + functions
                + "\nsample",
                "test",
                str(SCRIPT.parent.parent),
                str(tmp_path),
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
    assert (tmp_path / "na-command").read_text() == "move-stats"
    if state in ("pending", "claimed"):
        assert run.returncode == 0, run.stderr
        assert "stats deferred: seat decision base.production pending since" in run.stderr
        assert "unanswered" not in run.stderr
    elif state == "expired":
        assert run.returncode == 1
        assert "fixture stats timed out: seat decision base.production pending since" in run.stderr
        assert "unanswered" not in run.stderr
    else:
        assert run.returncode == 1
        assert run.stderr.strip() == "fixture stats command unanswered"
