"""A practice :class:`~.practice.TrialRunner` whose seeds are real saves, played by the game.

The offline runner judges a check on one captured board. This one replays a save fixture
through ``scripts/fixture_arms.sh``, which starts the game from a byte-identical save for each
arm and prints the board's stats every turn. A seed is a save fixture crossed with an arm label;
``arms`` maps each label to the setup command that arm sends before play (empty for none).

**Behind an explicit flag.** It launches wine and the game, so constructing it without
``enabled=True`` is refused. Nothing in the test suite enables it with the real script: tests
pass ``run``.

**What it judges.** The first stats line must match the fixture's start turn and the check must
be unmet there. The outcome must meet the check and strictly beat a cached passthrough control
at the same sample index. Relative checks compare changes from each arm's own baseline. Only ``key=value`` pairs named by ``metrics.VOCABULARY`` are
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
from dataclasses import replace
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
from .skills import Skill, _skill_to_json, content_hash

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


def parse_arms(stdout: str, *, include_turn: bool = False) -> dict[str, list[dict[str, float]]]:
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
            if key not in VOCABULARY and not (include_turn and key == "turn"):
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
        virtual_env = self.env.pop("VIRTUAL_ENV", None)
        self.env["PATH"] = os.pathsep.join(
            entry
            for entry in self.env.get("PATH", os.defpath).split(os.pathsep)
            if entry
            and not (virtual_env and Path(entry) == Path(virtual_env) / "bin")
            and not (Path(entry).parent / "pyvenv.cfg").is_file()
            and Path(entry).parent.name not in {".venv", "venv"}
        )
        self.controls: dict[Seed, tuple[list[dict[str, float]], dict[str, str] | None]] = {}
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

    def _collect(
        self, skill: Skill, seed: Seed
    ) -> tuple[list[dict[str, float]], dict[str, str] | None]:
        with tempfile.TemporaryDirectory(prefix="na-practice-") as tmp:
            path = Path(tmp) / f"{skill.name}-v{skill.version}.json"
            path.write_text(json.dumps(_skill_to_json(skill), sort_keys=True), encoding="utf-8")
            env = {**self.env, "NA_PRACTICE_SKILL": str(path)}
            try:
                done = self.run_process(self.argv(seed), env, self.timeout)
            except (OSError, subprocess.TimeoutExpired) as exc:
                return [], {"failure": "host", "detail": str(exc)}
        return self._rows(seed, done.returncode, done.stdout or "", done.stderr or "")

    def _rows(
        self, seed: Seed, returncode: int, stdout: str, stderr: str
    ) -> tuple[list[dict[str, float]], dict[str, str] | None]:
        rows = parse_arms(stdout, include_turn=True).get(seed.label) or []
        detail = None
        if returncode != 0:
            detail = f"fixture_arms.sh exited {returncode}: {stderr.strip()[:300]}"
        elif not rows:
            detail = f"arm {seed.label!r} reported no turns"
        elif len(rows) != self.turns:
            # The harness emits the baseline plus one sample per advanced turn: TURNS rows.
            detail = (
                f"arm {seed.label!r} reported {len(rows)} samples; a complete arm has "
                f"{self.turns} (the baseline plus {self.turns - 1} advanced turns)"
            )
        else:
            header = re.search(
                rf"^=== ARM {re.escape(seed.label)} +start_turn=(\d+)\b", stdout, re.MULTILINE
            )
            if header is None or rows[0].get("turn") != int(header.group(1)):
                detail = (
                    "baseline turn does not match the fixture start turn (or start turn missing)"
                )
            elif any(
                b.get("turn", -1) <= a.get("turn", -1) for a, b in zip(rows, rows[1:], strict=False)
            ):
                detail = "arm sample turns did not strictly advance"
        return rows, None if detail is None else {"failure": "host", "detail": detail}

    def run(self, skill: Skill, seed: Seed) -> TrialReport:
        if seed not in self.controls:
            code = "def on_decision(view):\n    return None\n"
            passthrough = replace(
                skill,
                name="practice_control",
                code=code,
                hash=content_hash(code, skill.check),
                requires=(),
                surfaces=(),
                params={},
            )
            self.controls[seed] = self._collect(passthrough, seed)
        control, error = self.controls[seed]
        if error is not None:
            return TrialReport(seed, "fail", script_error={**error, "arm": "control"})
        rows, error = self._collect(skill, seed)
        if error is not None:
            return TrialReport(seed, "fail", script_error=error)
        return self._judge(skill, seed, rows, control)

    def judge(
        self, skill: Skill, seed: Seed, returncode: int, stdout: str, stderr: str = ""
    ) -> TrialReport:
        """The trial report for one finished arm."""
        rows, error = self._rows(seed, returncode, stdout, stderr)
        if error is not None:
            return TrialReport(seed, "fail", script_error=error)
        control, error = self.controls.get(
            seed, ([], {"failure": "host", "detail": "no control arm"})
        )
        if error is not None:
            return TrialReport(seed, "fail", script_error=error)
        return self._judge(skill, seed, rows, control)

    def _judge(
        self,
        skill: Skill,
        seed: Seed,
        rows: list[dict[str, float]],
        control: list[dict[str, float]],
    ) -> TrialReport:
        turns = [r.get("turn") for r in rows]
        if not control or [c.get("turn") for c in control[: len(rows)]] != turns:
            # Compared turn for turn: a candidate whose samples skip a turn the control's do not
            # would count extra turns of natural growth as the skill's effect.
            return TrialReport(
                seed,
                "fail",
                script_error={
                    "failure": "host",
                    "detail": "candidate and control sampled different turns "
                    f"({turns} vs {[c.get('turn') for c in control[: len(rows)]]})",
                },
            )
        if skill.check is None:
            return TrialReport(seed, "fail", refusals=(Refusal("save", "no success check"),))
        first, last = rows[0], rows[-1]
        baseline, refused = judge_baseline(skill.check, first)
        if refused is not None:
            return TrialReport(seed, "fail", refusals=(refused,), baseline=baseline)
        measurements = (
            last
            if not skill.check.relative
            else {k: last[k] - first[k] for k in last if k in first}
        )
        control_first, control_last = control[0], control[len(rows) - 1]
        control_measurements = (
            control_last
            if not skill.check.relative
            else {k: control_last[k] - control_first[k] for k in control_last if k in control_first}
        )
        _, control_observed, _ = skill.check.judge(control_measurements)
        ok, observed, detail = skill.check.judge(measurements)
        if observed is None or control_observed is None:
            return TrialReport(
                seed,
                "fail",
                script_error={
                    "failure": "host",
                    "detail": "check metric missing from candidate or control",
                },
            )
        margin = (observed - control_observed) * (1 if skill.check.comparator == "at_least" else -1)
        refusals = (
            ()
            if margin > 0
            else (
                Refusal(
                    "control",
                    json.dumps(
                        {
                            "metric": skill.check.metric,
                            "relative": skill.check.relative,
                            "candidate": observed,
                            "control": control_observed,
                            "margin": margin,
                            "sample_index": len(rows) - 1,
                            "reason": "candidate must strictly beat the passthrough control",
                        },
                        sort_keys=True,
                    ),
                ),
            )
        )
        verdict = CheckVerdict(skill.check.describe(), ok, observed, detail)
        deltas = {
            k: last[k] - first[k]
            for k in sorted(last)
            if k in VOCABULARY and k in first and last[k] != first[k]
        }
        return TrialReport(
            seed,
            "pass" if ok and margin > 0 else "fail",
            refusals=refusals,
            control_observed=control_observed,
            control_margin=margin,
            check=verdict,
            baseline=baseline,
            deltas=deltas,
        )
