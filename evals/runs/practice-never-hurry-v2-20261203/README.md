# Never-hurry v2 trial, 2026-12-03: NEGATIVE

This is the run of the [never-hurry v2 preregistration](../../prereg/2026-12-02-practice-never-hurry-v2.md),
done as written: six serial arms, 16 samples each (15 turn advances), RNG reseed 1, zero model
calls, on the pinned source, DLL and driver. The policy reads the corrected `surface_id` key.
Before any arm, the driver's positive control replayed the pinned captured `base.hurry` view: the
policy answered `hurry:none` and passthrough fell through.

**Verdict: NEGATIVE.** The trial is valid, and the treatment was applied. In each policy arm,
the policy answered every offered `Do not hurry` decision with that action, and the engine
accepted every choice. Yet the terminal metrics, and every one of the 96 samples, are identical
between control and policy on all three fixtures.

```text
$ just practice-prereg score evals/runs/practice-never-hurry-v2-20261203/results.json \
    evals/prereg/2026-12-02-practice-never-hurry-v2.json
verdict NEGATIVE; policy_minus_control = 0, 0, 0 on all four metrics
```

| Fixture | Target offers | Policy answers (accepted) | Control answers | Energy: control / policy | Military | Bases | Population |
| --- | --- | --- | --- | --- | --- | --- | --- |
| frozen-pod-seed1 | 60 | 60 (60) | 0 | +117 / +117 | +4 / +4 | +2 / +2 | +4 / +4 |
| frozen-pod-t37 | 76 | 76 (76) | 0 | +125 / +125 | -1 / -1 | +3 / +3 | +6 / +6 |
| frozen-pod-t40 | 85 | 85 (85) | 0 | +129 / +129 | 0 / 0 | +3 / +3 | +5 / +5 |

Unlike v1, the control and policy stdout digests differ: the policy arms record the chosen
`hurry:none` decisions. The game trajectory does not change.

## Reading

Choosing `Do not hurry` at every offer changes no recorded metric across 15 turns on these three
states. The simplest account is that the engine's own (passthrough) answer at these offers was
also not to hurry, so the policy replaced a choice with the same choice. The decision log does not
record the engine's native answer for a fallthrough, so that account is an inference from the
identical trajectories, not a measured fact.

The failure mode was named in advance: the [v1 preregistration](../../prereg/2026-12-02-practice-never-hurry.md),
whose hypothesis v2 carries unchanged, says it "can fail if the engine never hurries". Under its rules, this run is not retried, and no other policy is substituted.

## Limits

These are three states of one map, with a handwritten policy and no model calls. The result says
nothing about states where the engine does hurry, and nothing about a policy that hurries.

## Files

- [results.json](results.json): the scored record in the preregistered shape, with each arm's
  `exposure` (offers, treated, missed, other answers) and the driver's event log. Host locations
  are replaced by `<play-dir>` / `<run-dir>`.
- `decisions/arm01.txt` .. `arm06.txt`: per-arm turn statistics as printed by the arm driver.
- `decisions/decision-views.jsonl`: the 738 decision rows from all six arms, each tagged with its
  `arm`, including the policy's `hurry:none` answers.

No save files or game assets are included.
