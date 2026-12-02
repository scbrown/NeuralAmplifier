# Preregistration: never hurry, 2026-12-02

Status: **RUN 2026-12-02; not a test of the hypothesis.** The policy never ran: it reads `surface`, but
on_decision receives `surface_id` (see [the run](../runs/practice-never-hurry-20261202/README.md)).
Superseded by [v2](2026-12-02-practice-never-hurry-v2.md). Amended once before any arm; see Amendment 1. The adjacent
[specification](2026-12-02-practice-never-hurry.json) fixes the single hypothesis,
inputs and decision rule. This is a handwritten policy trial with zero model
calls; it does not start the authored practice loop.

## Hypothesis and observed basis

Choosing the offered **Do not hurry** action on `base.hurry`, with all other
surfaces passing through, increases terminal `energy_reserves` relative to
passthrough by **at least one on every fixture after 15 elapsed turns**.

The published [arm02 decision log](../runs/practice-headroom-20261130/decisions/arm02.txt)
line 19 records `base.production` choosing `unit:64`, Synthmetal Garrison, cost 33,
role `defends a base or position`; the same menu offers `facility:69`, Stockpile
Energy, cost 0. Line 20 offers `base.hurry` actions `hurry:none` (Do not hurry,
cost 0) and `hurry:now` (Hurry production, cost 120), with the policy falling
through. The first hurry views in
[arm04](../runs/practice-headroom-20261130/decisions/arm04.txt) and
[arm06](../runs/practice-headroom-20261130/decisions/arm06.txt) also offer these
hurry actions. These are observed IDs, not invented production keywords.

The previous defensive-production intervention selected `unit:64` and produced
military differences `0, +5, +7` and energy differences `+15, 0, -1` in
[the scored results](../runs/practice-headroom-20261130/results.json).
These are whole-arm effects: the record does **not** attribute an energy change
to an individual hurry decision or show the native hurry choice. The alternative
hypothesis is motivated by the explicit energy-spending menu, not a claim that
hurry avoidance already worked. It can fail if the engine never hurries, or if
lost production offsets the saved energy.

The citations above use the per-arm decision views. The service decision log is
published beside them as `decision-views.jsonl` (the first evidence commit
named it `decisions.jsonl`, which `.gitignore` excludes). Stockpile Energy appears in the earliest fixture's menus only;
we do not choose a policy that depends on its availability across all fixtures.
No alternative hypothesis will be tried and selected after seeing outcomes.

## Fixed design

Run six serial arms, in this order: seed1 control, seed1 policy, t37 control,
t37 policy, t40 control, t40 policy. Restore each fixture before each arm;
reseed to **1 immediately after the baseline sample**. The three fixture names
and SHA-256 hashes are pinned in the specification, copied from slice 9. They
start on turns 32, 37 and 40. They are states of one map, not independent maps.
No new fixture is required; no saves or game assets belong in the repository.

- Control: return `None` on every decision (native engine passthrough).
- Policy: on `base.hurry`, select the first offered action whose `action` label
  equals `Do not hurry`; return its offered ID. If absent, return `None`.
  All other surfaces return `None`. IDs above are evidence citations; the policy
  must not hard-code them. A legal-set rejection invalidates the arm.
- Measured faction: 1; adapter routing `llm_factions=2`, as in the prior trial.
- Each arm: **16 consecutive samples**, baseline included, giving **15 elapsed
  turns** (32–47, 37–52, 40–55). Total: 96 samples. Neither 15 samples nor a
  partially completed horizon counts as this trial.
- Keep the source commits, DLL hash and driver hash in the specification fixed.
  Load the handwritten policy as configuration, with no model calls. Archive
  actual policy bytes, configuration, decision logs and sample data alongside
  results. If any source pin must change, amend and commit this preregistration
  before launching any arm; do not silently substitute a binary or driver.

## Endpoints and stopping

For each fixture compute `(policy_final - policy_baseline) -
(control_final - control_baseline)` for energy reserves. The primary verdict is
POSITIVE iff **all three differences are >= 1**, otherwise NEGATIVE. The null
is that at least one fixture fails this margin. There is no averaging away a
failure and no statistical significance or transfer claim from these three
related states. The slice 9 strict margin is unchanged.

Report all per-fixture differences for military units, population and bases,
including their strict >=1-on-every-fixture gates as secondary outcomes. Also
report the primary energy gate. Secondary outcomes cannot rescue a failed
primary endpoint; base loss remains visible even if energy passes.

No interim efficacy scoring, early success stop, extra seed, horizon extension,
retry, arm replacement or post-hoc policy change. Finish the six fixed arms or
stop on an invalid arm and report INVALID. Outer timeout is 2400 seconds per arm;
inner timeout is 2340 seconds. A timeout is not a negative outcome to discard.

An arm is invalid for a crash, timeout, manual game intervention, incomplete or
nonconsecutive samples, non-finite metrics, wrong fixture/hash/reseed/source,
mismatched baseline, wrong faction routing, model calls, wrong policy bytes,
illegal or unapplied choices, or missing decision evidence. The runner must
record `status: "complete"` only after checking those operational conditions;
otherwise record the reason and a non-complete status. The offline scorer
checks recorded status and numeric/provenance consistency; it cannot establish
that a DLL really ran or a choice was applied. Exclude **no valid adverse arm**.
Any invalid arm invalidates the entire trial, rather than reducing the denominator.

## Scoring and regression

Use the previous `results.json` shape: ordered `pairs` with `fixture`,
`fixture_sha256`, `rng_reseed`, and control/policy `samples`. Add explicit
`status` to both arms; retain the four pinned source fields and configuration
fields listed in the spec. Set `preregistration` to the spec ID and `policy_code`
to the exact code in the spec; the scorer checks both. Derived deltas stored in results are ignored:
the scorer recomputes them from samples.

```bash
just practice-prereg test
just practice-prereg score path/to/results.json
just practice-prereg historical
```

`score` returns INVALID for the old 15-sample run. `historical` explicitly uses
its 14-advance retrospective profile and reproduces NEGATIVE, with military
`0, +5, +7`, energy `+15, 0, -1`, population `+1, +1, 0` and bases `0, -1, -1`.
It supplies completion status only for that archived run, whose published README
records completion. It is not evidence for the next policy. Synthetic tests
cover exact-margin success, a single-fixture failure and invalid-arm handling.

## Amendment 1, 2026-12-02, before any arm

The specification's `driver_sha256` was copied from slice 9, so it named the slice 9
driver. That driver fixes 15 samples and the defensive-unit policy, so it cannot run
this trial, and the scorer requires the recorded source to equal the specification.
Following the rule above, the pin is amended **before launching any arm**. It now
names this trial's driver, which runs the specification's exact policy bytes with 16
samples. The driver refuses to start unless the landed specification's policy
bytes, timeouts and fixture hashes match, along with the thinker commit, the DLL
hash, the pinned source tree and the driver's own hash. It records an arm as
`complete` only after the operational checks listed above. It stops at the first
invalid arm.

No other field changed: hypothesis, arms, fixtures, samples, metric, margin, stopping
and exclusion rules are as originally fixed. The slice 9 driver hash is kept as
`slice9_driver_sha256`. The retrospective `historical` profile uses it, so the
archived run still reproduces NEGATIVE, while scoring that run under this trial's
profile stays INVALID.
