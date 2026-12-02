"""Preregistered never-hurry v2 trial driver (prereg 2026-12-02-practice-never-hurry-v2).

Six serial arms on the pinned stack: for each fixture, passthrough control then the
never-hurry policy, 16 samples (15 elapsed turns), reseed 1. Stops on the first invalid arm.
Writes results.json in the scorer's shape; the scorer, not this driver, computes the verdict.

Two checks exist because the v1 run recorded an inert policy as complete:

* Before any arm, ``positive_control`` replays the pinned source's captured ``base.hurry``
  WorldView through the same PracticeBrain path the service uses. Unless the policy answers
  with the treatment action (and the passthrough control does not answer), the driver refuses
  to start.
* After each arm, ``arm_reasons`` requires the policy to answer every offered target decision
  with the treatment action. Zero answers on offered target decisions is INVALID ("treatment
  not exercised"), as is a missed offer, an answer outside the target or no offer at all.

The pure checks need no game and no ``neural_amplifier``; the game-side imports are local to
the functions that need them. Run from the pinned source's orchestrator:

    uv run --extra skills python <this> --spec-ref origin/main:<spec> --base <dir> ...
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

TARGET_SURFACE = "base.hurry"
TREATMENT_ACTION = "Do not hurry"
METRICS = ("military_units", "energy_reserves", "pop_total", "base_count")
CONTROL_CODE = "def on_decision(view):\n    return None\n"


# ------------------------------------------------------------------ pure checks (unit tested)


def treatment_id(action_space: Iterable[dict[str, Any]]) -> str | None:
    """The offered id whose action label is exactly the treatment, or ``None``."""
    for action in action_space:
        if action.get("action") == TREATMENT_ACTION:
            return action.get("id")
    return None


def exposure(rows: Iterable[dict[str, Any]]) -> dict[str, int]:
    """Count target offers and how the arm answered them, from the per-decision log rows.

    A row is one decision: ``surface``, ``action_id``, ``kept``, ``fell_through`` and a
    bounded ``view`` with the offered ``action_space``.
    """
    counts = {"offers": 0, "treated": 0, "missed": 0, "other_answers": 0}
    for row in rows:
        answered = not row.get("fell_through", True)
        target = None
        if row.get("surface") == TARGET_SURFACE:
            target = treatment_id((row.get("view") or {}).get("action_space", []))
        if target is None:
            counts["other_answers"] += answered
            continue
        counts["offers"] += 1
        if answered and row.get("action_id") == target and row.get("kept"):
            counts["treated"] += 1
        else:
            counts["missed"] += 1
    return counts


def arm_reasons(kind: str, rows: list[dict[str, Any]]) -> list[str]:
    """Invalid reasons for one arm's decision rows; empty means the treatment rule holds."""
    if any(not isinstance(row, dict) for row in rows):
        return ["malformed decision rows"]
    seen = exposure(rows)
    if kind == "control":
        answered = sum(1 for row in rows if not row.get("fell_through", True))
        return [f"control answered {answered} decisions"] if answered else []
    reasons = []
    if seen["offers"] == 0:
        reasons.append("target decision never offered: the treatment could not be exercised")
    elif seen["treated"] == 0:
        reasons.append(f"treatment not exercised: 0 of {seen['offers']} offered target decisions")
    elif seen["missed"]:
        reasons.append(f"treatment missed {seen['missed']} of {seen['offers']} offers")
    if seen["other_answers"]:
        reasons.append(f"policy answered {seen['other_answers']} decisions outside the target")
    return reasons


def positive_control(decide: Callable[[str], str | None], policy_code: str, expected: str) -> None:
    """Refuse unless the policy answers the replayed offer with ``expected`` and control abstains.

    ``decide(code)`` runs one skill's code on the replayed view and returns the chosen action id,
    or ``None`` when the skill fell through.
    """
    from_control = decide(CONTROL_CODE)
    if from_control is not None:
        raise SystemExit(f"positive control: passthrough answered {from_control!r}")
    from_policy = decide(policy_code)
    if from_policy != expected:
        raise SystemExit(
            f"positive control: policy answered {from_policy!r} on the replayed offer, "
            f"expected {expected!r}; an inert policy must not reach game time"
        )


# ------------------------------------------------------------------ host side


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class Trial:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.base = args.base
        self.play = self.base / "run/play"
        self.source = self.base / "source"
        self.thinker = args.thinker
        self.out = args.out
        self.prefix = str(args.wine_prefix or self.base / "lad1/wine")
        self.tag = self.base.name.encode()
        self.log_rows: list[dict[str, Any]] = []
        self.arm_out: dict[int, dict[str, Any]] = {}

    def log(self, event: str, **kw: object) -> None:
        row = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "event": event, **kw}
        self.log_rows.append(row)
        print(json.dumps(row, default=str), flush=True)

    # -------------------------------------------------------------- preflight

    def preflight(self) -> dict[str, Any]:
        """Refuse to start unless every pin in the landed preregistration holds on this host."""
        spec = json.loads(subprocess.run(
            ["git", "-C", str(self.args.na_repo), "show", self.args.spec_ref],
            check=True, capture_output=True, text=True).stdout)
        assert spec["id"] == "2026-12-02-practice-never-hurry-v2", "wrong preregistration"
        assert spec["samples_per_arm"] == 16 and spec["outer_timeout_seconds"] == 2400
        assert spec["inner_timeout_seconds"] == 2340, "inner timeout differs"
        src = spec["source"]
        assert sha256(Path(__file__)) == src["driver_sha256"], "driver bytes differ from the pin"
        head = subprocess.run(["git", "-C", str(self.thinker), "rev-parse", "HEAD"],
                              check=True, capture_output=True, text=True).stdout.strip()
        assert head == src["thinker_commit"], "thinker commit differs"
        assert not subprocess.run(["git", "-C", str(self.thinker), "status", "--porcelain", "-uno"],
                                  check=True, capture_output=True, text=True).stdout.strip()
        for dll in (self.thinker / "build/release/thinker.dll", self.play / "thinker.dll"):
            assert sha256(dll) == src["thinker_dll_sha256"], f"dll differs: {dll}"
        archive = self.base / "source.tar"
        assert sha256(archive) == spec["source_archive_sha256"], "source archive differs"
        # Content, size and type must match; ownership, mode and mtime drift is not code.
        diff = subprocess.run(["tar", "-df", str(archive), "-C", str(self.source)],
                              capture_output=True, text=True)
        content = [line for line in (diff.stdout + diff.stderr).splitlines()
                   if not line.endswith((": Uid differs", ": Gid differs", ": Mod time differs",
                                         ": Mode differs"))]
        assert not content, f"source tree differs from archive: {content[:3]}"
        for fx in spec["fixtures"]:
            assert fx["rng_reseed"] == 1
            save = self.source / f"evals/fixtures/{fx['fixture']}.sav"
            assert sha256(save) == fx["fixture_sha256"], fx["fixture"]
        ini = (self.play / "thinker.ini").read_text()
        assert f"llm_factions={spec['llm_factions']}\n" in ini, "practice routing mismatch"
        self.replay(spec)
        return spec

    def replay(self, spec: dict[str, Any]) -> None:
        """The positive control: the captured offer through the service's PracticeBrain path."""
        from neural_amplifier.brain import ScriptedBrain
        from neural_amplifier.contract import WorldView
        from neural_amplifier.practice_skill import PracticeBrain, PracticeSkillStore
        from neural_amplifier.skills import SkillStore, _skill_to_json

        pc = spec["positive_control"]
        view_path = self.source / pc["world_view"]
        assert sha256(view_path) == pc["world_view_sha256"], "positive-control view differs"
        world_view = WorldView.model_validate(json.loads(view_path.read_text()))
        assert world_view.surface_id == TARGET_SURFACE
        offered = treatment_id(a.model_dump() for a in world_view.action_space)
        assert offered == pc["expected_action_id"], "positive-control view lacks the treatment"

        def decide(code: str) -> str | None:
            skill = SkillStore().save("positive_control", "replay", code)
            with tempfile.TemporaryDirectory(prefix="na-prereg-") as tmp:
                path = Path(tmp) / "skill.json"
                path.write_text(json.dumps(_skill_to_json(skill), sort_keys=True))
                brain = PracticeBrain(PracticeSkillStore(str(path)), ScriptedBrain(), practice=True)
                orders = brain.decide(world_view)
            if brain.last_skill is None:
                return None
            return orders.choices[0].action_id if orders.choices else ""

        positive_control(decide, spec["policy_code"], pc["expected_action_id"])
        self.log("positive-control-ok", view=pc["world_view"], expected=pc["expected_action_id"])

    # -------------------------------------------------------------- arms

    def busy(self) -> str | None:
        if not self.args.wait_cmd:
            return None
        done = subprocess.run(self.args.wait_cmd, shell=True, capture_output=True, text=True)
        return None if done.returncode == 0 else (done.stdout.strip() or "wait command busy")[:120]

    def reap(self) -> int:
        killed = 0
        for pid_dir in Path("/proc").iterdir():
            if not pid_dir.name.isdigit() or int(pid_dir.name) == os.getpid():
                continue
            try:
                env = (pid_dir / "environ").read_bytes().split(b"\0")
            except OSError:
                continue
            if any(e.startswith(b"WINEPREFIX=") and self.tag in e for e in env):
                try:
                    os.kill(int(pid_dir.name), 9)
                    killed += 1
                except OSError:
                    pass
        subprocess.run([self.args.wineserver, "-k"], env={**os.environ, "WINEPREFIX": self.prefix},
                       capture_output=True)
        time.sleep(3)
        return killed

    def guarded_run(self, argv, env, timeout):
        from neural_amplifier.practice_game import _run, parse_arms, parse_decision_views

        while (why := self.busy()) is not None:
            self.log("wait", reason=why)
            time.sleep(120)
        leftover = self.reap()
        if leftover:
            self.log("reaped-before", processes=leftover)
        skill = json.loads(Path(env["NA_PRACTICE_SKILL"]).read_text(encoding="utf-8"))
        n = len(self.arm_out) + 1
        self.log("arm-start", arm=n, skill=f"{skill['name']}@v{skill['version']}")
        try:
            done = _run(argv, env, timeout)
        finally:
            reaped = self.reap()
        stdout = done.stdout or ""
        arms = self.out.parent / "arms"
        arms.mkdir(exist_ok=True)
        (arms / f"arm{n:02d}.out").write_text(stdout + "\n--- stderr ---\n" + (done.stderr or ""))
        label = argv[-1].split(":", 1)[0]
        self.arm_out[n] = {"stdout_sha256": hashlib.sha256(stdout.encode()).hexdigest(),
                           "rc": done.returncode, "reaped_after": reaped,
                           "decision_rows": parse_decision_views(stdout, label)}
        rows = parse_arms(stdout, include_turn=True)
        self.log("arm-end", arm=n, rc=done.returncode, reaped_after=reaped,
                 samples=sum(len(v) for v in rows.values()))
        return done

    def arm(self, runner, skill, seed, kind) -> dict[str, Any]:
        """One arm; status is complete only after every operational condition checks out."""
        rows, err = runner._collect(skill, seed)
        n = len(self.arm_out)
        info = dict(self.arm_out.get(n, {}))
        decision_rows = info.pop("decision_rows", [])
        record = {"samples": rows, "arm_file": f"arms/arm{n:02d}.out", **info}
        reasons = []
        if err is not None:
            reasons.append(err.get("detail", str(err)))
        if info.get("rc") != 0:
            reasons.append(f"rc={info.get('rc')}")
        if len(rows) != 16:
            reasons.append(f"{len(rows)} samples, need 16")
        if not reasons:
            orders, fell = runner.evidence[seed]
            record["decisions"] = {"answered": len(orders), "fell_through": fell,
                                   "chosen": [o.what for o in orders],
                                   "outcomes": [o.outcome for o in orders]}
            record["chosen_actions"] = [list(c) for c in runner.chosen_actions.get(seed, ())]
            record["exposure"] = exposure(decision_rows)
            if runner.rng_seeds.get(seed) != 1:
                reasons.append(f"reseed {runner.rng_seeds.get(seed)} != 1")
            if any(o.outcome != "accepted" for o in orders):
                reasons.append("illegal or unapplied choice")
            reasons.extend(arm_reasons(kind, decision_rows))
            for r in rows:
                if any(not isinstance(r.get(m), (int, float)) for m in ("turn", *METRICS)):
                    reasons.append("missing metric")
                    break
        record["status"] = "complete" if not reasons else "invalid"
        if reasons:
            record["invalid_reasons"] = reasons
        self.log("arm", seed=seed.source, kind=kind, status=record["status"], reasons=reasons,
                 exposure=record.get("exposure"))
        return record

    def main(self) -> None:
        from neural_amplifier.practice import Seed
        from neural_amplifier.practice_game import GameHostTrialRunner
        from neural_amplifier.skills import SkillStore, SuccessCheck

        self.out.parent.mkdir(parents=True, exist_ok=True)
        spec = self.preflight()
        self.log("preflight-ok", spec=spec["id"], source=spec["source"])
        env = {**os.environ, "THINKER_DIR": str(self.thinker),
               "NA_PRACTICE_FACTION": str(spec["measured_faction"]), "WINEDEBUG": "-all"}
        runner = GameHostTrialRunner(self.play, turns=16, arms={"as_captured": ""}, enabled=True,
                                     env=env, timeout=2400.0, run=self.guarded_run)
        check = SuccessCheck("energy_reserves", "at_least", spec["margin"], 16, relative=True)
        control = SkillStore().save("practice_control", "passthrough", CONTROL_CODE, check=check)
        policy = SkillStore().save("prereg_never_hurry_v2", "never hurry when offered",
                                   spec["policy_code"], check=check)
        result = {
            "schema_version": 1, "kind": "preregistered_game_trial",
            "date": time.strftime("%Y-%m-%d", time.gmtime()),
            "preregistration": spec["id"], "source": spec["source"],
            "configuration": {"measured_faction": spec["measured_faction"],
                              "llm_factions": spec["llm_factions"], "samples_per_arm": 16,
                              "turn_advances_per_arm": 15, "outer_timeout_seconds": 2400,
                              "inner_timeout_seconds": 2340, "model_calls": spec["model_calls"]},
            "policy_code": spec["policy_code"], "pairs": [], "status": "running",
        }
        stopped = None
        for fx in spec["fixtures"]:
            seed = Seed(fx["fixture"])
            pair = dict(fx)
            for kind, skill in (("control", control), ("policy", policy)):
                pair[kind] = self.arm(runner, skill, seed, kind)
                if pair[kind]["status"] != "complete":
                    stopped = f"{fx['fixture']} {kind}: {pair[kind]['invalid_reasons']}"
                    break
            result["pairs"].append(pair)
            self.out.write_text(json.dumps({**result, "log": self.log_rows}, indent=1, default=str))
            if stopped:
                break
        result["status"] = "invalid" if stopped else "complete"
        if stopped:
            result["stopped"] = stopped
        result["log"] = self.log_rows
        self.out.write_text(json.dumps(result, indent=1, default=str))
        self.log("done", status=result["status"], stopped=stopped)


def parse(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--spec-ref", required=True, help="git object of the landed spec")
    p.add_argument("--na-repo", type=Path, required=True, help="checkout holding --spec-ref")
    p.add_argument("--base", type=Path, required=True,
                   help="run directory: run/play, source, source.tar")
    p.add_argument("--thinker", type=Path, required=True, help="thinker checkout")
    p.add_argument("--out", type=Path, required=True, help="results.json to write")
    p.add_argument("--wine-prefix", type=Path, help="default: <base>/lad1/wine")
    p.add_argument("--wineserver", default="wineserver")
    p.add_argument("--wait-cmd", help="shell command; nonzero exit waits 120 s before an arm")
    p.add_argument("--preflight-only", action="store_true",
                   help="check pins and the positive control, then exit")
    return p.parse_args(argv)


if __name__ == "__main__":
    trial = Trial(parse(sys.argv[1:]))
    if trial.args.preflight_only:
        trial.preflight()
        trial.log("preflight-ok", preflight_only=True)
    else:
        trial.main()
