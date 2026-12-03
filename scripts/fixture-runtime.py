#!/usr/bin/env python3
"""Read fixture start turns and detect a live game in an owned Wine prefix."""

import configparser
import datetime
import json
import os
import re
import sys
import time
from pathlib import Path
from urllib import error, request


def practice_routing(path: Path, faction: int) -> None:
    """Refuse an arm whose engine cannot reach its owned practice brain."""
    text = path.read_text(encoding="utf-8")
    config = configparser.ConfigParser(
        interpolation=None, inline_comment_prefixes=(";", "#"), strict=False
    )
    config.read_string(text)
    # Thinker legitimately repeats other keys (e.g. skip_faction). Routing must
    # still be unambiguous rather than depending on parser-specific precedence.
    section = ""
    seen = set()
    for line in text.splitlines():
        header = re.match(r"\s*\[([^]]+)\]", line)
        if header:
            section = header[1]
        key = re.match(r"\s*(llm_factions|llm_endpoint)\s*=", line)
        if section == "thinker" and key:
            name = key[1].lower()
            if name in seen:
                raise ValueError(f"duplicate {name}")
            seen.add(name)
    if seen != {"llm_factions", "llm_endpoint"}:
        raise ValueError("set llm_factions and llm_endpoint explicitly in [thinker]")
    expected = 1 << faction
    if config.getint("thinker", "llm_factions") != expected:
        raise ValueError(f"practice requires llm_factions={expected} for faction {faction}")
    endpoint = config.get("thinker", "llm_endpoint").strip().rstrip("/")
    if endpoint != "http://127.0.0.1:8000":
        raise ValueError("practice requires llm_endpoint=http://127.0.0.1:8000")


def start_turn(path: Path) -> int:
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data.get("turn"), int):
        return data["turn"]
    match = re.search(r"\bturn=(\d+)\b", data.get("readings", {}).get("game-state", ""))
    if match is None:
        raise ValueError("fixture metadata has no start turn")
    return int(match.group(1))


def rng_seed(path: Path) -> int:
    """Resolve the practice RNG seed; an explicit invalid value never falls back."""
    data = json.loads(path.read_text(encoding="utf-8"))
    value = data["rng_seed"] if "rng_seed" in data else os.environ.get("NA_FIXTURE_RNG_SEED", "1")
    if type(value) not in (int, str) or re.fullmatch(r"[0-9]+", str(value)) is None:
        raise ValueError("rng_seed must be a decimal uint32")
    number = int(value)
    if not 0 <= number <= 4294967295:
        raise ValueError("rng_seed must be a decimal uint32")
    return number


def reseeded(path: Path, seed: str) -> bool:
    """Require an affirmative acknowledgement of exactly the requested reseed."""
    try:
        result = json.loads(path.read_text(encoding="utf-8"))
        if (
            result.get("command") == "reseed"
            and result.get("ok") is True
            and result.get("detail") == f"reseed={seed}"
        ):
            return True
        print(result.get("detail") or "invalid reseed acknowledgement")
    except (OSError, ValueError, AttributeError) as exc:
        print(str(exc))
    return False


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


def wait_stats(play: Path) -> int:
    """Extend a stats wait only when the serving queue confirms a held decision.

    Never reissue the command: the engine will consume it after the seat answers.
    The deadline is fixed at the first deferral, even if decisions change.
    """
    config = configparser.ConfigParser(
        interpolation=None, inline_comment_prefixes=(";", "#"), strict=False
    )
    config.read(play / "thinker.ini")
    endpoint = config.get("thinker", "llm_endpoint", fallback="http://127.0.0.1:8000")
    timeout_ms = config.getint("thinker", "llm_timeout_ms", fallback=2500)
    bound = float(os.environ.get("FIXTURE_HELD_DECISION_WAIT_SECONDS", timeout_ms / 1000 + 30))
    if not 0 < bound < float("inf"):
        raise ValueError("FIXTURE_HELD_DECISION_WAIT_SECONDS must be positive and finite")
    delay = float(os.environ.get("FIXTURE_COMMAND_WAIT_DELAY", "1"))
    headers = {"Content-Type": "application/json"}
    if os.environ.get("NA_SEAT_TOKEN"):
        headers["X-NA-Seat"] = os.environ["NA_SEAT_TOKEN"]
    req = request.Request(
        endpoint.rstrip("/") + "/agent/waiting", data=b"{}", headers=headers, method="POST"
    )
    started = time.monotonic()
    try:
        with request.urlopen(req, timeout=min(2, bound)) as response:
            waiting = json.load(response)["waiting"]
        held = next(row for row in waiting if row["status"] in ("pending", "claimed"))
        surface = held["surface_id"]
        age = float(held["age_seconds"])
        if not isinstance(surface, str) or not 0 <= age < float("inf"):
            return 1
    except (OSError, error.URLError, ValueError, KeyError, TypeError, StopIteration):
        return 1
    since = datetime.datetime.fromtimestamp(time.time() - age, datetime.UTC).isoformat(
        timespec="seconds"
    )
    detail = f"seat decision {surface} pending since {since}"
    print(f"stats deferred: {detail}", file=sys.stderr, flush=True)
    while True:
        if (play / "na-command-result").is_file():
            return 0
        remaining = bound - (time.monotonic() - started)
        if remaining <= 0:
            print(
                f"fixture stats timed out: {detail} (held wait bound {bound:g}s)", file=sys.stderr
            )
            return 2
        time.sleep(min(max(delay, 0.01), remaining))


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
    if sys.argv[1] == "practice-routing":
        try:
            practice_routing(Path(sys.argv[2]), int(sys.argv[3]))
        except (OSError, ValueError, configparser.Error) as exc:
            raise SystemExit(f"practice routing refused: {exc}") from None
    elif sys.argv[1] == "start-turn":
        print(start_turn(Path(sys.argv[2])))
    elif sys.argv[1] == "rng-seed":
        print(rng_seed(Path(sys.argv[2])))
    elif sys.argv[1] == "reseeded":
        sys.exit(0 if reseeded(Path(sys.argv[2]), sys.argv[3]) else 1)
    elif sys.argv[1] == "result-turn":
        print(json.loads(Path(sys.argv[2]).read_text())["turn"])
    elif sys.argv[1] == "loaded":
        sys.exit(0 if loaded(Path(sys.argv[2]), int(sys.argv[3])) else 1)
    elif sys.argv[1] == "wait-stats":
        sys.exit(wait_stats(Path(sys.argv[2])))
    elif sys.argv[1] == "live":
        sys.exit(0 if live_game(sys.argv[2]) else 1)
    else:
        raise SystemExit("unknown fixture runtime command")
