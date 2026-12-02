# Preregistration: never hurry v2, 2026-12-02

Status: **fixed before running; NOT RUN.** The adjacent
[specification](2026-12-02-practice-never-hurry-v2.json) fixes the hypothesis, inputs, decision
rule and treatment-exposure rule. This trial has a handwritten policy and zero model calls.

## Why there is a v2

The [v1 preregistration](2026-12-02-practice-never-hurry.md) ran in full, and its scorer returned
NEGATIVE with every difference 0. But [the run](../runs/practice-never-hurry-20261202/README.md)
never tested the hypothesis. The v1 policy reads `view.get("surface")`. `on_decision` receives
`WorldView.model_dump()`, where the field is `surface_id`. So the policy returned `None` on all
221 offers of `Do not hurry`, and control and policy were byte-identical.

The v1 policy bytes are fixed, and that run is not retried. This is a new preregistration under a
new id. It changes three things and nothing else:

1. **Policy key.** The policy reads `surface_id`. This is the only change to the policy bytes, and a
   test asserts that.
2. **Positive control before any arm.** The driver replays the pinned source's captured
   `base.hurry` WorldView (`orchestrator/tests/fixtures/captured/base_hurry_turn42.json`, hash in
   the specification) through `PracticeBrain`, built the way the service builds it. The policy
   must answer `hurry:none` and passthrough must fall through, or the driver refuses to start.
   On the pinned source, this check passes for the v2 bytes and refuses the v1 bytes.
3. **Treatment-exposure rule after each arm.** A policy arm is complete only if `base.hurry`
   offered `Do not hurry` at least once, and the policy answered **every** such offer with that
   action and it was kept. The arm is INVALID if the policy gives zero answers on offered target
   decisions ("treatment not exercised"), misses any offer, or answers outside the target. A
   control arm that answers any decision is INVALID.

The driver is now checked in as [`never_hurry_driver.py`](never_hurry_driver.py), with host
locations passed as arguments. Its hash is pinned as `source.driver_sha256`, and
`test_never_hurry_driver.py` covers both checks without a game.

## Hypothesis, arms and endpoints (unchanged from v1)

Choosing the offered **Do not hurry** action on `base.hurry`, with all other surfaces passing
through, increases terminal `energy_reserves` relative to passthrough by **at least one on every
fixture after 15 elapsed turns**. The observed basis is the one v1 cites. The v1 run adds one
fact: the engine offered `Do not hurry` at every `base.hurry` decision in these windows (442 offers
across six arms).

Six serial arms, in this order: seed1 control, seed1 policy, t37 control, t37 policy, t40 control,
t40 policy. The fixtures, hashes, reseed 1, measured faction 1, `llm_factions=2`, 16 samples per
arm (15 elapsed turns) and 2400/2340-second timeouts are as pinned in the specification. They are
the same values as v1, on the same source commit, thinker commit, DLL and source archive.

- Control: return `None` on every decision.
- Policy: on `base.hurry` (field `surface_id`), select the first offered action whose `action`
  label is exactly `Do not hurry` and return its offered ID. Otherwise return `None`. All other
  surfaces return `None`. Never hard-code or synthesize an ID.

For each fixture, compute `(policy_final - policy_baseline) - (control_final - control_baseline)`
on energy reserves. The verdict is POSITIVE iff **all three differences are >= 1**; otherwise it
is NEGATIVE. Report military units, population and bases as strict secondary gates. They cannot
rescue a failed primary.

No interim efficacy scoring, early stop, extra seed, horizon extension, retry, arm replacement or
post-hoc policy change. An arm is invalid for any condition listed in v1's fixed design, or under
the treatment-exposure rule above. Any invalid arm makes the whole trial INVALID, and the run
stops there. If any pin must change, amend and commit this preregistration before launching any
arm.

## Running and scoring

```bash
# from the pinned source's orchestrator, after this specification has landed:
uv run --extra skills python <checkout>/evals/prereg/never_hurry_driver.py \
  --spec-ref origin/main:evals/prereg/2026-12-02-practice-never-hurry-v2.json \
  --na-repo <checkout> --base <run dir> --thinker <thinker checkout> --out <dir>/results.json \
  [--preflight-only]

just practice-prereg test
just practice-prereg score <dir>/results.json evals/prereg/2026-12-02-practice-never-hurry-v2.json
```

The scorer rejects v1 policy bytes, the v1 id and the v1 driver pin under this specification.
