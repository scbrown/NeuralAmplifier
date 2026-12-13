# Neural Amplifier: unreleased

Changes on `main` since v0.4.2.

## Changes

- Seats: `skills` and `policy` are playable seat reflexes, routed through the seat router. A
  `skills` seat needs `skill_dir` (a library with at least one verified skill, and Starlark
  installed); a `policy` seat needs a `preferences` table of offered action IDs per surface.
  Missing fields are refused when the configuration loads; an unusable library or a missing
  interpreter is refused when the service starts. A turn the seat cannot
  answer, or an answer with an unoffered action or a side effect, is recorded as degraded and
  takes the usual safe fallback. The seats guide's example loads, and a test keeps it loadable.
- README: the human copilot is described as built and available on the dashboard, with no full
  human game played yet.

## Not tested for this release

No release validation recorded yet.
