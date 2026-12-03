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
import math
import os
import re
import subprocess
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal, cast

from .metrics import VOCABULARY
from .practice import (
    CheckVerdict,
    OrderOutcome,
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


def parse_decisions(stdout: str, label: str) -> tuple[tuple[OrderOutcome, ...], int]:
    """Read the arm's required decision evidence; malformed evidence is a host failure."""
    current = None
    summaries = []
    for line in stdout.splitlines():
        arm = _ARM.match(line)
        if arm:
            current = arm.group(1)
        elif current == label and line.strip().startswith("decisions "):
            summaries.append(line.strip())
    if len(summaries) != 1:
        raise ValueError("practice arm requires exactly one decisions line")
    match = re.fullmatch(
        r"decisions answered=(\d+) fell_through=(\d+) chosen=(\S*) outcomes=(\S*)",
        summaries[0],
    )
    if match is None:
        raise ValueError("malformed practice decisions line")
    answered, fell_through = int(match[1]), int(match[2])
    chosen = match[3].split(",") if match[3] else []
    outcomes = match[4].split(",") if match[4] else []
    if len(chosen) != answered or len(outcomes) != answered:
        raise ValueError("practice decision counts do not match choices")
    if any(outcome not in {"accepted", "refused"} for outcome in outcomes):
        raise ValueError("invalid practice decision outcome")
    return tuple(
        OrderOutcome("choose", action, cast(Literal["accepted", "refused"], outcome))
        for action, outcome in zip(chosen, outcomes, strict=True)
    ), fell_through


def parse_decision_views(stdout: str, label: str) -> list[dict[str, Any]]:
    """Optional JSONL detail emitted alongside the unchanged arm summary.

    Old harness output has no detail lines and therefore supplies no examples.
    """
    current = None
    rows = []
    for line in stdout.splitlines():
        arm = _ARM.match(line)
        if arm:
            current = arm.group(1)
        elif current == label and line.strip().startswith("decision "):
            row = json.loads(line.strip()[len("decision ") :])
            if not isinstance(row, dict):
                raise ValueError("malformed practice decision view")
            rows.append(row)
    return rows


def native_counts(rows: list[dict[str, Any]]) -> dict[str, dict[str, int]]:
    """Per surface, how often each action id was the engine's own answer.

    Rows without ``native_choice`` (older logs, or a withheld answer) are not counted.
    """
    counts: dict[str, dict[str, int]] = {}
    for row in rows:
        native = row.get("native_choice")
        if native is None:
            continue
        surface = counts.setdefault(str(row.get("surface") or ""), {})
        surface[str(native)] = surface.get(str(native), 0) + 1
    return counts


def parse_rng_seed(stdout: str, label: str) -> int:
    """Read exactly one acknowledged uint32 reseed for this practice arm."""
    current = None
    seeds = []
    for line in stdout.splitlines():
        arm = _ARM.match(line)
        if arm:
            current = arm.group(1)
        elif current == label and line.strip().startswith("reseed="):
            seeds.append(line.strip())
    if len(seeds) != 1:
        raise ValueError("practice arm requires exactly one reseed line")
    match = re.fullmatch(r"reseed=([0-9]+)", seeds[0])
    if match is None or int(match[1]) > 4294967295:
        raise ValueError("malformed practice reseed line")
    return int(match[1])


class GameHostTrialRunner:
    """Runs one arm of ``fixture_arms.sh`` per trial and judges the skill's check on its stats."""

    def __init__(
        self,
        play_dir: str | Path,
        turns: int = 8,
        arms: Mapping[str, str] | None = None,
        *,
        enabled: bool = False,
        controls: int = 2,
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
        if isinstance(controls, bool) or not isinstance(controls, int) or controls not in (1, 2):
            raise ValueError("controls must be 1 or 2")
        if isinstance(timeout, bool) or not math.isfinite(timeout) or timeout < 61:
            raise ValueError("timeout must be finite and at least 61 seconds for cleanup")
        self.control_count = controls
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
        self.controls: dict[Seed, list[tuple[list[dict[str, float]], dict[str, str] | None]]] = {}
        self.evidence: dict[Seed, tuple[tuple[OrderOutcome, ...], int]] = {}
        self.rng_seeds: dict[Seed, int] = {}
        self.control_examples: dict[Seed, list[dict[str, Any]]] = {}
        self.chosen_actions: dict[Seed, tuple[tuple[str, str], ...]] = {}
        self.native_choices: dict[Seed, dict[str, dict[str, int]]] = {}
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
        self.chosen_actions[seed] = ()
        self.native_choices[seed] = {}
        with tempfile.TemporaryDirectory(prefix="na-practice-") as tmp:
            path = Path(tmp) / f"{skill.name}-v{skill.version}.json"
            path.write_text(json.dumps(_skill_to_json(skill), sort_keys=True), encoding="utf-8")
            env = {
                **self.env,
                "NA_PRACTICE_SKILL": str(path),
                # Leave time for owned-process cleanup before the outer timeout.
                "FIXTURE_ARM_TIMEOUT_SECONDS": str(math.floor(self.timeout) - 60),
            }
            try:
                done = self.run_process(self.argv(seed), env, self.timeout)
            except (OSError, subprocess.TimeoutExpired) as exc:
                return [], {"failure": "host", "detail": str(exc)}
        rows, error = self._rows(seed, done.returncode, done.stdout or "", done.stderr or "")
        if error is None and skill.name == "practice_control" and self.evidence[seed][0]:
            error = {"failure": "host", "detail": "passthrough control answered decisions"}
        if error is None and skill.name == "practice_control":
            examples = self.control_examples.setdefault(seed, [])
            for row in parse_decision_views(done.stdout or "", seed.label):
                view = row.get("view")
                if isinstance(view, dict):
                    surface = view.get("surface")
                    if sum(v.get("surface") == surface for v in examples) < 3:
                        examples.append(view)
        return rows, error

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
        if detail is None:
            try:
                self.evidence[seed] = parse_decisions(stdout, seed.label)
                self.rng_seeds[seed] = parse_rng_seed(stdout, seed.label)
                views = parse_decision_views(stdout, seed.label)
                self.chosen_actions[seed] = tuple(
                    (
                        str(row.get("surface") or ""),
                        str(row.get("action_label") or row.get("action_id") or ""),
                    )
                    for row in views
                    if not row.get("fell_through", True)
                )
                self.native_choices[seed] = native_counts(views)
            except ValueError as exc:
                detail = str(exc)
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
            self.controls[seed] = [
                self._collect(passthrough, seed) for _ in range(self.control_count)
            ]
        for _, error in self.controls[seed]:
            if error is not None:
                return TrialReport(seed, "fail", script_error={**error, "arm": "control"})
        control = [rows for rows, _ in self.controls[seed]]
        rows, error = self._collect(skill, seed)
        if error is not None:
            return TrialReport(seed, "fail", script_error=error)
        report = self._judge(skill, seed, rows, control)
        return self._with_evidence(report, seed)

    def judge(
        self, skill: Skill, seed: Seed, returncode: int, stdout: str, stderr: str = ""
    ) -> TrialReport:
        """The trial report for one finished arm."""
        rows, error = self._rows(seed, returncode, stdout, stderr)
        if error is not None:
            return TrialReport(seed, "fail", script_error=error)
        cached = self.controls.get(seed)
        if not cached:
            return TrialReport(
                seed, "fail", script_error={"failure": "host", "detail": "no control arm"}
            )
        for _, error in cached:
            if error is not None:
                return TrialReport(seed, "fail", script_error=error)
        control = [rows for rows, _ in cached]
        report = self._judge(skill, seed, rows, control)
        return self._with_evidence(report, seed)

    def _with_evidence(self, report: TrialReport, seed: Seed) -> TrialReport:
        orders, fallen = self.evidence[seed]
        refusals = report.refusals
        if not orders:
            refusals = (
                *refusals,
                Refusal(
                    "no_effect",
                    f"the skill answered no decision in {self.turns} turns ({fallen} fell through); "
                    "a change it did not cause is not its effect",
                ),
            )
        return replace(
            report,
            verdict="fail" if not orders else report.verdict,
            refusals=refusals,
            orders=orders,
            rng_seed=self.rng_seeds[seed],
            control_examples=tuple(self.control_examples.get(seed, [])),
            chosen_actions=self.chosen_actions.get(seed, ()),
            native_choices=self.native_choices.get(seed, {}),
            fell_through=not orders,
        )

    def _judge(
        self,
        skill: Skill,
        seed: Seed,
        rows: list[dict[str, float]],
        controls: list[list[dict[str, float]]],
    ) -> TrialReport:
        turns = [r.get("turn") for r in rows]
        if not controls or any([c.get("turn") for c in control] != turns for control in controls):
            return TrialReport(
                seed,
                "fail",
                script_error={
                    "failure": "host",
                    "detail": "candidate and controls sampled different turns",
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
        control_values = []
        for control in controls:
            control_first, control_last = control[0], control[-1]
            values = (
                control_last
                if not skill.check.relative
                else {
                    k: control_last[k] - control_first[k]
                    for k in control_last
                    if k in control_first
                }
            )
            _, value, _ = skill.check.judge(values)
            if value is None:
                return TrialReport(
                    seed,
                    "fail",
                    script_error={"failure": "host", "detail": "check metric missing from control"},
                )
            control_values.append(value)
        control_observed = (max if skill.check.comparator == "at_least" else min)(control_values)
        control_spread = max(control_values) - min(control_values)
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
            if margin > control_spread
            else (
                Refusal(
                    "control",
                    json.dumps(
                        {
                            "metric": skill.check.metric,
                            "relative": skill.check.relative,
                            "candidate": observed,
                            "control": control_observed,
                            "control_values": control_values,
                            "control_spread": control_spread,
                            "margin": margin,
                            "sample_index": len(rows) - 1,
                            "reason": (
                                f"margin {margin} does not exceed the control spread "
                                f"{control_spread}"
                            ),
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
            "pass" if ok and margin > control_spread else "fail",
            refusals=refusals,
            control_observed=control_observed,
            control_margin=margin,
            control_values=tuple(control_values),
            control_spread=control_spread,
            check=verdict,
            baseline=baseline,
            deltas=deltas,
        )
