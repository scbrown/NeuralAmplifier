# Never-hurry trial, 2026-12-02: the policy never ran

This is the run of [the never-hurry preregistration](../../prereg/2026-12-02-practice-never-hurry.md),
done as written: six serial arms, 16 samples each (15 turn advances), RNG reseed 1, zero model calls,
on the pinned source, DLL and driver.

**The scorer reports NEGATIVE, but this run is not a test of the hypothesis.** The preregistered
policy never chose anything. Control and policy are identical on every fixture: the stdout
digests are byte-identical, and every metric difference is 0.

```text
$ just practice-prereg score evals/runs/practice-never-hurry-20261202/results.json
verdict NEGATIVE; policy_minus_control = 0, 0, 0 on all four metrics
```

| Fixture | Energy: control / policy | `base.hurry` offers with `Do not hurry` (policy arm) | Policy answers |
| --- | --- | --- | --- |
| frozen-pod-seed1 | +117 / +117 | 60 | 0 |
| frozen-pod-t37 | +125 / +125 | 76 | 0 |
| frozen-pod-t40 | +129 / +129 | 85 | 0 |

## Why the policy was inert

The preregistered `policy_code` tests `view.get("surface")`. A skill's `on_decision` receives
`WorldView.model_dump()`, and the field there is `surface_id`. No `surface` key exists, so the first
test returns `None` on every decision. The `surface` name comes from the bounded summary in the
decision log (`decision-views.jsonl`), which the preregistration cited when it was written.

Running the exact preregistered bytes in the pinned source's `SkillRunner` shows the same thing:

| View passed to `on_decision` | Answer |
| --- | --- |
| `{"surface_id": "base.hurry", "action_space": [...]}` (the real shape) | `None` |
| `{"surface": "base.hurry", "action_space": [...]}` (the log-summary shape) | `choose("hurry:none")` |

The trial driver's policy check passed without anything to check. It required every *chosen*
action to be `Do not hurry`, and the policy chose none. Treat this as a driver gap: a policy arm
that answers 0 of N offered target decisions should be recorded as invalid ("treatment not
exercised"), not complete. The scorer cannot see this either, because it only checks the recorded
status and the sample provenance.

## What this does and does not establish

- It does **not** show that refusing to hurry fails to raise energy. The intervention was never
  applied.
- It does show the engine offered `Do not hurry` at every `base.hurry` decision in these windows:
  442 offers across six arms, all of which fell through to the engine.
- Under the preregistration, the policy bytes are fixed and no alternative may be chosen after
  seeing outcomes. Correcting the key means a **new** preregistration with a new id, not a rerun
  of this one.

## Files

- [results.json](results.json): the scored record, in the preregistered shape, with the driver's
  event log. The host play-directory argument is replaced by `<play-dir>`.
- `decisions/arm01.txt` .. `arm06.txt`: per-arm turn statistics as printed by the arm driver.
- `decisions/decision-views.jsonl`: the 738 decision rows from all six arms, each tagged with its
  `arm`. Each row has the surface, the action taken, whether the decision fell through, and the
  bounded offered `action_space`.

No save files or game assets are included.
