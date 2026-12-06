# Neural Amplifier: unreleased

Changes on `main` since v0.4.1.

## Changes

- Stream seat graph changes to the console with upstream connection status (#74).
- Archive finished run artifacts in verified S3 storage or a filesystem sink,
  preserving service behavior when no sink is configured (#72, #73).
- Support separate HTTP-backed Quipu stores for seat books and the commons,
  with an orchestrator-only registry that refuses unregistered identities (#66, #70).
- Require bearer authentication for reads from seat and commons servers (#69).
- Reconcile uncertain skill-store writes from durable facts and report held
  writes at caller boundaries (#71).
- Defer harness statistics sampling while a seat decision is held (#68).
- Record closed strategist seat reviews in decision logs (#67).
- Record the engine's native answer beside each practice decision, including
  whether the selected action agrees with it (#65).
- Correct the never-hurry trial driver pin before running any arm, and publish
  the first trial as policy-inert rather than evidence of policy effect (#59, #61).
- Add a never-hurry v2 preregistration and driver with a positive control and
  per-arm exposure checks; publish its negative result with replayable evidence
  (#62, #64).
- Pin uv to 0.13.12 across workflows and migrate the lockfile to revision 5
  (#63, #75).
- Refuse release preparation and publication when the Changes section is
  missing, empty or still contains the release-note placeholder.

## Not tested for this release

No release validation recorded yet.
