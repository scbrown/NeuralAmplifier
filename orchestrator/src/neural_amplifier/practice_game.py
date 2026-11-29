"""A practice :class:`~.practice.TrialRunner` whose seeds are real saves, played by the game.

The offline runner judges a check on one captured board. This one replays a save fixture
through ``scripts/fixture_arms.sh``, which starts the game from a byte-identical save for each
arm and prints the board's stats every turn. A seed is a save fixture crossed with an arm label;
``arms`` maps each label to the setup command that arm sends before play (empty for none).

**Behind an explicit flag.** It launches wine and the game, so constructing it without
``enabled=True`` is refused. Nothing in the test suite enables it with the real script: tests
pass ``run``.

**What it judges.** The first stats line of the arm is the baseline (the check must be unmet
there) and the last is the outcome (the check must be met). Only ``key=value`` pairs named by ``metrics.VOCABULARY`` are
judged as metrics; a check naming a metric the lines never report fails, because an unread instrument
is not a met target. The skill under test is written to a JSON file named by
``NA_PRACTICE_SKILL`` in the arm's environment.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from .metrics import VOCABULARY
from .practice import (
    CheckVerdict,
    Refusal,
    Seed,
    TrialReport,
    judge_baseline,
)
from .skills import Skill, _skill_to_json

#: The fixture script at the repository root.
FIXTURE_ARMS = Path(__file__).resolve().parents[3] / "scripts" / "fixture_arms.sh"

#: ``(argv, env, timeout) -> CompletedProcess``; ``subprocess.run`` by default.
Run = Callable[[Sequence[str], Mapping[str, str], float], "subprocess.CompletedProcess[str]"]

_ARM = re.compile(r"^=== ARM (\S+)")
_PAIR = re.compile(r"([a-z_]+)=(\S+)")


def _run(argv: Sequence[str], env: Mapping[str, str], timeout: float) -> Any:
    return subprocess.run(
        list(argv), env=dict(env), capture_output=True, text=True, timeout=timeout, check=False
    )


def parse_arms(stdout: str) -> dict[str, list[dict[str, float]]]:
    """Per arm label, its per-turn stats lines as numeric metrics, in order.

    Only vocabulary names with numeric values are admitted. Move diagnostics and turn
    numbers are not success metrics.
    """
    arms: dict[str, list[dict[str, float]]] = {}
    current: str | None = None
    for line in stdout.splitlines():
        arm = _ARM.match(line)
        if arm:
            current = arm.group(1)
            arms.setdefault(current, [])
            continue
        if current is None or not line.lstrip().startswith("turn="):
            continue
        row: dict[str, float] = {}
        for key, raw in _PAIR.findall(line):
            if key not in VOCABULARY:
                continue
            try:
                row[key] = float(raw)
            except ValueError:
                continue
        arms[current].append(row)
    return arms


class GameHostTrialRunner:
    """Runs one arm of ``fixture_arms.sh`` per trial and judges the skill's check on its stats."""

    def __init__(
        self,
        play_dir: str | Path,
        turns: int = 8,
        arms: Mapping[str, str] | None = None,
        *,
        enabled: bool = False,
        script: str | Path = FIXTURE_ARMS,
        env: Mapping[str, str] | None = None,
        timeout: float = 3600.0,
        run: Run | None = None,
    ) -> None:
        if not enabled:
            raise RuntimeError(
                "the game-host trial runner launches wine and the game; pass enabled=True "
                "to opt in (the default practice runner is the offline one)"
            )
        if isinstance(turns, bool) or not isinstance(turns, int) or turns < 1:
            raise ValueError(f"turns must be a whole number >= 1, not {turns!r}")
        self.play_dir = Path(play_dir)
        self.turns = turns
        self.arms = dict(arms or {})
        self.script = Path(script)
        self.env = dict(os.environ if env is None else env)
        self.timeout = timeout
        self.run_process: Run = run or _run

    def argv(self, seed: Seed) -> list[str]:
        """``fixture_arms.sh <fixture> <play-dir> <turns> "<label>:<setup>"`` for one seed."""
        setup = self.arms.get(seed.label, "")
        return [
            str(self.script),
            seed.fixture,
            str(self.play_dir),
            str(self.turns),
            f"{seed.label}:{setup}",
        ]

    def run(self, skill: Skill, seed: Seed) -> TrialReport:
        with tempfile.TemporaryDirectory(prefix="na-practice-") as tmp:
            path = Path(tmp) / f"{skill.name}-v{skill.version}.json"
            path.write_text(json.dumps(_skill_to_json(skill), sort_keys=True), encoding="utf-8")
            env = {**self.env, "NA_PRACTICE_SKILL": str(path)}
            try:
                done = self.run_process(self.argv(seed), env, self.timeout)
            except (OSError, subprocess.TimeoutExpired) as exc:
                return TrialReport(
                    seed, "fail", script_error={"failure": "host", "detail": str(exc)}
                )
        return self.judge(skill, seed, done.returncode, done.stdout or "", done.stderr or "")

    def judge(
        self, skill: Skill, seed: Seed, returncode: int, stdout: str, stderr: str = ""
    ) -> TrialReport:
        """The trial report for one finished arm."""
        if returncode != 0:
            detail = f"fixture_arms.sh exited {returncode}: {stderr.strip()[:300]}"
            return TrialReport(seed, "fail", script_error={"failure": "host", "detail": detail})
        rows = parse_arms(stdout).get(seed.label) or []
        if not rows:
            return TrialReport(
                seed,
                "fail",
                script_error={"failure": "host", "detail": f"arm {seed.label!r} reported no turns"},
            )
        if skill.check is None:
            return TrialReport(seed, "fail", refusals=(Refusal("save", "no success check"),))
        first, last = rows[0], rows[-1]
        baseline, refused = judge_baseline(skill.check, first)
        if refused is not None:
            return TrialReport(seed, "fail", refusals=(refused,), baseline=baseline)
        ok, observed, detail = skill.check.judge(last)
        verdict = CheckVerdict(skill.check.describe(), ok, observed, detail)
        deltas = {k: last[k] - first[k] for k in sorted(last) if k in first and last[k] != first[k]}
        return TrialReport(
            seed,
            "pass" if ok else "fail",
            check=verdict,
            baseline=baseline,
            deltas=deltas,
        )
