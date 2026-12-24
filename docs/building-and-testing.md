# Building & Testing

How we build, test, and iterate — grounded in what the two engines actually allow (verified
against source; specifics in [glsmac-integration-notes.md](glsmac-integration-notes.md) and
[thinker-adapter-notes.md](thinker-adapter-notes.md)).

Guiding principle: **push testing down to where it's fast, free, and deterministic** — the
platform-agnostic orchestrator and the GLSMAC `--gse-tests` path — and reserve slow,
game-dependent runs for a gated integration lane.

The one lane that can't be pushed down — a real game, unattended — has its own design:
**[headless-harness.md](headless-harness.md)** covers making an owned SMAC copy available to
the harness (the *game fixture*) and driving it with no human at the keyboard.

## The pieces

| Component | Build | Test | In default CI? |
| ----------- | ------- | ------ | :--------------: |
| `orchestrator/` (Python) | `uv sync` | `pytest` + `ruff`/`mypy` on fixtures, fake Claude | ✅ |
| `orchestrator/datalinks` | none | parses a synthetic `alphax.txt`; Turtle round-trips through rdflib | ✅ |
| Quipu-backed retrieval | none | mocked by default; live tests skip unless `NA_QUIPU_URL` is set | ⚠️ live lane opt-in |
| `adapters/glsmac/mod` (`.gls.js`) | none (interpreted) | GLSMAC `--gse-tests` — **headless, no assets** | ⚠️ once mocks extended |
| `adapters/glsmac/builtin` (C++) | CMake vs. GLSMAC | build + `--gse-tests` smoke | ❌ (needs GLSMAC) |
| `adapters/thinker` (C++ DLL) | MinGW 32-bit — **cross-compiles on Linux** | run SMAC under Wine | ✅ build only (no game needed) |
| *full game* | — | end-to-end play | ❌ (nightly / local) |

## The test pyramid

```text
   ┌──────────────────────────────────────────────┐
   │  e2e: real Claude, real game (manual)         │  few · costs tokens
   ├──────────────────────────────────────────────┤
   │  integration: a real game drives the loop     │  GLSMAC (SMAC assets) /
   │  with a fake Claude                           │  Thinker (Wine)
   ├──────────────────────────────────────────────┤
   │  contract: world-view/orders JSON both        │  no game needed
   │  adapters must satisfy                         │
   ├──────────────────────────────────────────────┤
   │  unit: orchestrator logic + gls.js mod logic  │  most · fast · free
   │  (--gse-tests) on fixtures                     │
   └──────────────────────────────────────────────┘
```

## 1. Orchestrator (Python) — the fast, free core

The first thing we build (roadmap S1), and where most tests live — **no game required**.

- **Build:** `just orchestrator build` (`uv sync`). **Test:** `just orchestrator test`
  (`pytest`). **Lint:** `ruff` + `mypy`.
- **Fake Claude.** A stub SDK client returns scripted responses (including malformed/illegal
  ones); real API calls are opt-in behind an env flag. Deterministic and free.
- **Golden fixtures.** Recorded [contract](contract.md) world views → assert the orchestrator
  returns only `action_id`s present in `action_space` (the anti-hallucination guarantee),
  handles missing sections (thin GLSMAC world views), respects `fog:false`, keeps memory
  across turns, and degrades to the safe fallback on timeout/error/budget.
- Because the orchestrator is engine-agnostic, these tests cover **both** adapters at once.

### Run storage tests

`just --command uv run --directory orchestrator pytest tests/test_run_sink.py` exercises the
filesystem sink against temporary directories and the optional S3 sink against moto, without
a network service or credentials. Filesystem tests also cover absolute-path validation,
source overlap, destination symlinks, copy failures and corrupted archive read-back. The dev dependency
group includes moto and S3 type stubs; production needs the `storage` extra only when offload
is enabled. Tests cover read-back corruption, upload failure, source mutation, active locks,
age selection, retained dashboard inputs and service shutdown ordering.

## 2. GLSMAC adapter — headless logic tests, no Xvfb

The key finding: **GLSMAC runs `.gls.js` fully headless** via `--gse-tests` /
`--gse-tests-script` — `graphics::Null`/`audio::Null`, no window, no SMAC assets
(`main.cpp:206-242`). So the mod's logic (world-view building, order application) is
**unit-testable with no display and no game boot**:

```bash
GLSMAC --gse-tests --gse-tests-script GLSMAC_data/tests/na_worldview.gls.js
```

- **Enabling fork change:** the built-in test mocks stub only a limited API. **Extending them
  to the game bindings (`um`/`bm`/`tm`/`fm` + events)** makes the mod fully testable this way —
  a high-ROI change tracked in the integration notes' fork backlog.
- **Building the `http` builtin:** `just glsmac build` applies the builtin into a `GLSMAC_DIR`
  checkout and `cmake --build`s it. Deps and the exact seam are in the integration notes.
- **Xvfb is not needed for logic tests.** It only ever mattered for a *full rendered game*, and
  we're replacing that need with a real headless backend mode (fork backlog item 3).

## 3. GLSMAC full game — the one place assets are required

A complete GLSMAC game **requires a real SMAC install** (`ResourceManager` validates and
decodes SMAC assets; no synthetic fallback — `resource/ResourceManager.cpp`, `map/Map.cpp:99`).
Until the headless backend mode + asset/render decoupling land, full-game integration needs
SMAC data and a GL display, so it stays out of default CI. Determinism via
`--quickstart --quickstart-seed A:B:C:D`.

## 4. Thinker adapter — test by running the real game

Thinker is a closed-binary patch, so there's no in-isolation unit test of game logic:

- **Build:** `just thinker build` (32-bit MinGW). This **cross-compiles on Linux with no game
  present** and is verified in CI on every push — `apt install build-essential ninja-build
  g++-mingw-w64-i686-posix`, then `cmake --preset ninja-develop && cmake --build --preset
  ninja-develop`, producing a `PE32 executable (DLL) … Intel 80386`. Two gotchas: the fork's
  `CMakePresets.json` requires **CMake ≥ 3.31** (newer than several distro and runner images),
  and the Ninja presets share a `binaryDir` with the Makefiles ones, so switching generators in
  place fails on the stale cache — delete `build/` first.
- **Test:** run SMAC + the DLL under **Wine** with a virtual display and assert the loop
  (state → `/decide` → applied choice) completes. Deterministic where SMAC allows; fake Claude
  for free/repeatable runs.
- Keep the DLL **thin** — all reusable logic belongs in the orchestrator, which *is* unit-
  testable. The DLL just serializes state to the contract and applies the returned choice.

## 5. The contract is the shared test seam

Both adapters must satisfy [contract.md](contract.md). A **contract test suite** validates
that a captured world view is well-formed and that orders reference real `action_id`s — run
against fixtures from either engine, with no game. Recording a real GLSMAC `--gse-tests` world
view produces an orchestrator fixture *and* a contract fixture from one run.

## 5a. Configuring a run

Everything is in [`na.toml`](https://github.com/scbrown/NeuralAmplifier/blob/main/na.toml) at
the repo root, or wherever `NA_CONFIG` points. The `NA_*` variables all still work and **take
precedence over the file** — the file is what a run *is*, and a variable is how you override one
thing for one run without editing the tree, which is what CI and the cloud setup script do.

| Variable | `na.toml` |
| --- | --- |
| `NA_BRAIN`, `NA_BRAIN_MODEL`, `NA_BRAIN_EFFORT` | `[brain] kind`, `model`, `effort` |
| `NA_QUIPU_URL`, `NA_ENGINE`, `NA_TOKEN_BUDGET`, `NA_HANK_GUARD` | `[knowledge]` |
| `NA_DECISION_LOG`, `NA_WORLD_VIEW_STORE`, `NA_PLAN`, `NA_PLAN_STATE`, `NA_OTEL` | `[run]` |
| `NA_BUDGET_USD` (LLM spend ceiling per game, unseated runs; unset = no ceiling) | `[run] budget_usd` |
| `NA_SKILL_REGISTRY` (private HTTP skill-store registry; see [seat stores](seats-and-policy.md)) | `[run] skill_registry` |
| `NA_GAME_ID` (game the spend meter is keyed by; unset = resume the decision log's newest `game_id`) | `[run] game_id` |
| `NA_BRAIN_PRICE` (`<input>,<output>` USD per million tokens for the `claude` API lane; unset = built-in table) | — |
| — | `[surfaces]` + `surface_default` — which surfaces the LLM tier decides |

A malformed file refuses to start the service rather than failing one turn at a time in a
running game, and an unknown surface id is an error rather than a toggle that appears set and
does nothing.

## 5b. Evals — the layer the pyramid has no room for

Every level above asserts a value. A whole class of question about this system is not a value:
whether grounding is read, whether a standing plan is followed, whether the same world view
decides the same way twice. Those are distributions over a model's outputs, and a test that
asserted one would either be flaky or be asserting something weaker than the question.

So they live in [`evals/`](https://github.com/scbrown/NeuralAmplifier/blob/main/evals/README.md)
and run on demand rather than in CI — they need a model, and CI never makes a paid call. What
makes them more than anecdote is that the prompts *and* the answers are committed:
`just eval score <id>` re-derives any published number on a fresh clone with no model, no game
and no sibling checkout.

The rule that follows: **do not quote a measurement that is not in `evals/runs/`.**

## 6. CI

Default CI (`.github/workflows/ci.yml`) runs only the fast, self-contained lanes: the docs
lane (markdown lint plus `mdbook build`), the pre-commit gate, the orchestrator (`ruff`, `ruff format`, `mypy`, `pytest`), and the
**Thinker DLL cross-compile**, which uploads `thinker.dll` as a build artifact. None of these
need a game, an adapter checkout of SMAC, or an API key — the scripted brain is the default, so
CI never makes a paid call. Game-dependent lanes — the GLSMAC builtin build, GLSMAC full-game
integration (SMAC assets), and Thinker/Wine e2e — run locally via `just` and, later, on a
nightly runner.
GLSMAC upstream CI compiles but runs no tests; adding a Debug `--gse-tests` step (no display,
no assets) is the cleanest check to build on.

**The docs lane builds the book, it does not merely lint it.** A chapter renamed or deleted
without updating `docs/SUMMARY.md` satisfies every markdown rule and still breaks the site, so
lint alone would pass a broken tree. `just docs check` is the same pair locally.

markdownlint's version is pinned in three places that must agree —
`.pre-commit-config.yaml`, the justfile's `markdownlint` variable, and the CI step. They are
separate because the three runners install it differently, not because they may differ: an
unpinned `npx` once floated onto a newer rule set and left `just docs check` red against a green
`just check`, on a tree nobody had touched.

## What's testable when (maps to VISION §Roadmap)

- **S1:** full orchestrator + contract suite on fixtures — the bulk of tests, no game. **Landed:**
  contract types, `POST /decide`, action-space validation, safe degradation, the decision record
  and JSONL log, the coverage report (`just coverage`), the derived fairness ledger with drift
  detection against an adapter's stamp, the OTel exporter (spans, ops metrics, and W3C context
  continuation, all asserted against an in-memory tracer with no collector), and the
  world-view store plus `neural-amplifier replay`, the Quipu/Hank knowledge seam, the SMAC
  datalinks ingester (`just ingest`), Quipu-backed grounding, and retrieval token budgeting.
- **A0–A2 (Thinker):** DLL builds; loop runs under Wine with fake Claude; a faction plays.
- **B0 (GLSMAC):** `http` builtin smoke via `--gse-tests`; mod logic tested headless once mocks
  are extended.
- **B1–B2:** integration as the action space, then fog and depth, come online.

Once a real run exists, `NA_WORLD_VIEW_STORE` turns it into regression material: the stored
world views replay through a changed orchestrator with no game (`just replay`), and they are
the fixture source for the layers below.

Game-free practice integration checks can be run with `just practice-check`. This focused
lane covers candidate startup, HTTP decisions, direct engine-command fixture metric sampling and game-host
trial judging with a stubbed process; it starts neither Wine nor a model.

Practice decision logs retain the existing summary line and add bounded action views
(surface plus at most 12 actions, strings clipped to 60 characters). The fixture harness
emits these as optional `decision` JSON lines. Game-host trial reports retain up to three
control views per surface and seed, and candidate action labels. The author sees deduplicated
control examples under a 2,500-character cap, plus counted candidate choices and metric deltas
against control. Older logs produce no examples and still parse. The game-free orchestrator
suite tests this feedback path, including the bounds and legacy report serialization.

Each decision row also records the engine's own answer: `native_choice` (the id the engine
would apply), `native_label` (its offered label) and `agreed_with_native` (whether the
answered action matches it). These are null when the adapter withholds the answer, as it does
on `base.production`, or names an id outside the offered actions. Game-host trial reports
count native answers per surface (`native_choices`). A policy that only repeats the engine's
answer cannot change a trajectory, and these fields let a trial show that instead of reading
identical outcomes as "no effect".

## Offline practice preregistration

`just practice-prereg test` runs synthetic endpoint and invalid-arm checks without
a game or model. `just practice-prereg historical` reproduces the published
negative headroom result. `just practice-prereg score path/to/results.json` scores
the fixed 16-sample never-hurry trial; the
[preregistration](https://github.com/scbrown/NeuralAmplifier/blob/main/evals/prereg/2026-12-02-practice-never-hurry.md)
defines the inputs, operational validity checks and strict per-fixture margin.

## Automated releases

`.github/workflows/release-prepare.yml` runs after pushes to `main`. When `main`
is ahead of its newest stable version tag, it maintains one PR from
`release/prepare`, titled `release: prepare vX.Y.Z`. The default increment is a
patch release. It updates `orchestrator/pyproject.toml` and `orchestrator/uv.lock`,
archives the authored sections of `release-notes/unreleased.md` under the new
version, and starts a fresh unreleased file. Subsequent main pushes refresh the
same candidate; make release-note edits on main so the refresh preserves them.
For a minor or major release, prepare the desired version and matching versioned
notes in a reviewed PR instead.

Merging the candidate publishes the release. No workflow in this repository merges
it, but maintainer release automation outside the repository may do so once every
required check is green on its head. Add the `hold` label to keep a candidate open.
Once the version and its notes reach
main, automation creates an annotated tag and calls the reusable `release.yml`
workflow, which publishes the wheel, source archive and `SHA256SUMS.txt`. A
version bump without matching notes fails rather than publishing. Both preparation
and publication require an authored `## Changes` section: missing, empty or
placeholder changes (`No changes recorded yet.`) are refused before writing files
or publishing. A push to `main` that leaves the unreleased `## Changes` section
unauthored (for example a docs-only change) plans `idle`: no candidate is prepared
and the run succeeds; record a change note on `main` to start the next candidate.

Only `GITHUB_TOKEN` is used. Enable **Allow GitHub Actions to create and approve
pull requests** in the repository's Actions settings (approval is not performed
by this workflow). The workflow explicitly dispatches `ci.yml` on the candidate
branch and calls `release.yml`, because token-created pushes do not trigger
other push workflows. See [GitHub's workflow trigger rules](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/trigger-a-workflow).

The dispatched CI run is early evidence on the candidate commit. It does not satisfy
the required checks on `main`:
[GitHub does not evaluate `workflow_dispatch` jobs for a pull request](https://docs.github.com/en/pull-requests/how-tos/merge-and-close-pull-requests/troubleshooting-required-status-checks).
The required checks come from the candidate's `pull_request` run. Because
`GITHUB_TOKEN` created or updated the PR,
[GitHub holds that run](https://docs.github.com/en/actions/concepts/security/github_token)
as `action_required` until an account with write access approves it. Until then the
PR shows no checks and stays blocked, even when the dispatched run is green. Each
refresh of the candidate creates a new head and a new held run.

Run `just release test` for offline Git/uv transition tests and `just release plan`
to inspect the current checkout's next action. CI runs those tests too. For the
live acceptance check, merge an ordinary change after installing the workflow,
observe one prepare PR and its dispatched checks, approve its held `pull_request`
run if automation has not, then merge the PR once its required checks are green.
Verify the annotated tag points to the merged main commit and the Release run
publishes all three assets with matching checksums. Local tests do not establish
that repository settings permit PR creation or that a hosted release succeeded.

If publication fails after tagging, rerun the failed workflow jobs or dispatch
`release.yml` with the existing tag. Re-dispatching Prepare release while main is
still at that tag also retries publication; an existing tag is never moved. The
manual tag and release-dispatch paths remain available. Roll back preparation
by deleting `release-prepare.yml`; this does not delete tags or releases.
