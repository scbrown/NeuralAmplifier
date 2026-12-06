# Quipu Integration

> **Status: partially implemented (pre-alpha).** `datalinks/quipu.py` implements graph-backed
> retrieval; `knowledge.py` wires retrieval and guards into the decision loop with degradation
> and provenance. `memory.py` implements learned-memory export and recall, and `skill_quipu.py`
> implements the seat skill library. Configured stores and upstream capabilities still determine
> availability; the details below distinguish shipped paths from design targets. See [knowledge-architecture.md](knowledge-architecture.md) for the
> umbrella design this refines.

Quipu is the **persisted, governed store** behind the knowledge layer: the static
datalinks plane (canonical SMAC rules) and the learned-memory plane
(bitemporal per-game and cross-game strategy) both live in
[Quipu](https://github.com/scbrown/quipu), a governed bitemporal knowledge graph.
Hank holds the *hot, ephemeral* board; Quipu holds what must survive the turn — see
the hot-vs-persisted split in [knowledge-architecture.md](knowledge-architecture.md).

The deployed tenancy boundary is the committed named graph
`urn:neuralamplifier:graph:knowledge`, exposed to agents through the named dataset
`urn:neuralamplifier:dataset:agent-grounding`. Set `NA_QUIPU_URL` to the server;
the shipped `na.toml` makes the turn-boundary `/query` activate that dataset through
Quipu's `graph` request parameter, then decisions filter the cached result locally.
Override it only with `NA_QUIPU_DATASET`. Capture belongs in the same plane: POST
episodes with `"graph":"urn:neuralamplifier:graph:knowledge"`. A graph that exists
but is absent from the decision request is not integration.

**An LLM run will not start blind.** For the `claude`, `claude-code` and `agent` brains, the
service runs the turn-boundary read once at start and refuses to serve if there is no retriever,
the read fails, or the read returns zero rows. Zero rows is the quiet failure: quipu answers a
query scoped to a dataset the server does not hold with an empty result, not an error, so
before this gate a store without the dataset decided every turn with no facts and no
`degraded` flag (aegis-09m measured 0 of 8,607 live decisions grounded). `/health` reports
`knowledge.state` as `grounded`, `blind-allowed` or `not-required`. `play-preflight` passes
`grounded`, warns and plays on an explicit `blind-allowed`, and blocks on anything else,
including an orchestrator too old to report the state. Set `NA_ALLOW_BLIND=1` only for a run
meant to be ungrounded. Every decision record carries `knowledge.quipu_reason` when retrieval
degraded or found nothing.

This doc covers only the orchestrator↔Quipu wire: interfaces, the retrieval calls at
`/decide`, budgeting, `group_id` conventions, and degradation.

## Interfaces: which to use

Quipu exposes four interfaces (Rust crate, `quipu` CLI, `quipu-server` REST, and 27
MCP tools). The orchestrator uses two of them:

- **MCP tools — the agent loop.** The per-turn retrieval calls (`quipu_context`,
  `quipu_query`, `quipu_hybrid_search`, `quipu_impact`) and the memory writes
  (`quipu_episode`, `quipu_set`, `quipu_retract`) are MCP tools. This is the primary
  path: the orchestrator is already an MCP client, and the agent-friendly feedback
  (structured validation errors, ranked context) is shaped for exactly this loop.
- **`quipu-server` REST — out-of-process.** When Quipu runs as a separate process
  (the expected deployment: one store per `player_identity`, mounted read-only
  datalinks alongside), the same operations are reachable over HTTP
  (`POST /query`, `/context`, `/impact`, `/episode`, …). Use REST when the store is
  not embedded in the orchestrator process.

### Build and backend requirements

- **`quipu-server` needs `--features shacl,onnx`.** A plain `cargo build --release`
  builds only the CLI and *skips* the server — `onnx` supplies the embedding runtime
  and `shacl` supplies the write-time guardrail that enforces the anti-masquerade
  tier predicates. Both are mandatory for our use: without `shacl` the tier tags are
  unenforced; without `onnx` there is no auto-embed, so `quipu_context` and
  `quipu_hybrid_search` degrade to SPARQL `CONTAINS`.
- **Vector search is SQLite brute-force by default.** The shipped CLI/server use the
  default SQLite backend (brute-force cosine similarity). The faster LanceDB ANN
  backend is a library primitive only — it is **not** selectable from config; an
  embedder installs it via `Store::set_local_vector_backend`, and `vector.backend`
  is not read by the binaries. Budget latency for brute-force similarity until an
  embedder wires LanceDB (planned).

## Retrieval primes at `/turn`; `/decide` reads the cache

These mirror step 3 of the retrieval flow in
[knowledge-architecture.md](knowledge-architecture.md) exactly. Two classes of call:
a **cached-once static briefing** paid at game start, and one **per-turn fetch** at the
adapter's turn boundary. The game thread may call `/decide` hundreds of times in a turn;
that path performs no Quipu I/O when a dataset is configured.

> **K1 landed as a local retriever.** `neural_amplifier.datalinks.DatalinksRetriever` serves
> both shapes below straight from a parsed `alphax.txt`, with no server, no embeddings, and
> no tokens. It satisfies the same `Retriever` protocol Quipu will, so K2 swaps the lookup
> for `quipu_context` without the orchestrator noticing — that substitutability is the point
> of the seam. Run `just ingest` to produce the graph and the briefing.

### Cached-once static briefing (paid at game start)

Assembled once and **prompt-cached** for the whole game:

- **Engine-filtered datalinks digest.** A SPARQL pull of the canonical rule facts for
  this engine, filtered `smac:appliesToEngine ∈ {smac, <current engine>}` so a
  GLSMAC-only or Thinker house-rule deviation can never surface as canonical SMAC.
- **Opponent dossiers.** Each opponent's `mem:OpponentPattern` set (edges
  `mem:aboutFaction`, `mem:counteredBy`) drawn from durable memory — "what I know
  about the Hive" from prior games (see [learned-memory.md](learned-memory.md)).

Because the engine and opponent set are fixed at game start, this whole block is
static: assemble once, mark it prompt-cached, and pay its tokens a single time.

### Per-turn fetch

Run each turn, kept small:

- **`quipu_context` on a situation string.** A natural-language digest of the current
  turn (`world_view` summary) → ranked facts. One call; NL→ranked entities with
  relevance scores.
- **Rulebook grounding — one engine-scoped SPARQL query.** `/turn` does not yet know the
  later decisions' action labels, so it fetches the engine's canonical rule rows once.
  `/decide` selects only its action labels from that in-process cache. The cache key is
  `(turn, faction_id)`; missing faction attribution or a cache miss degrades rather than
  issuing a graph query on the game thread or reusing another faction's result.
- **`quipu_hybrid_search` tactics, k≈3, confidence-gated.** SPARQL filters candidate
  `mem:Tactic` facts by trigger relevance, vector similarity ranks them; take the top
  ~3, and only above a confidence gate so a weakly-held tactic never crowds out a rule.
- **`quipu_impact remove=true` — drill-down only.** The counterfactual BFS
  ("if I skip Ecology, what do I lose?", `smac:requiresTech+`) is expensive; run it
  **only** when the model drills into a specific `unit`/`base` scope, never on the
  default per-turn pass.

```json
{
  "tool": "quipu_query",
  "input": {
    "query": "SELECT ?item ?cost ?req WHERE { ?item smac:cost ?cost . OPTIONAL { ?item smac:requiresTech ?req } . ?item smac:appliesToEngine ?e . FILTER((?item = smac:Former || ?item = smac:RecyclingTanks) && (?e = 'smac' || ?e = 'thinker')) }"
  }
}
```

> **`VALUES` and `FILTER(?x IN (…))` landed in quipu 0.3.13** — filed as
> [quipu#51](https://github.com/scbrown/quipu/issues/51) and
> [quipu#52](https://github.com/scbrown/quipu/issues/52), both closed. `datalinks/quipu.py` now
> emits two `VALUES` blocks (one per bound variable) instead of the `||` disjunction it built
> while quipu 0.3.11 answered `unsupported graph pattern` / `unsupported FILTER expression`. The
> disjunction above is kept as a record of what the earlier shape looked like.
>
> **This makes quipu >= 0.3.13 a requirement.** An older store rejects the query, which the
> knowledge seam turns into a degraded decision rather than a stalled turn — safe, but grounding
> lost on every decision, so it is worth stating rather than discovering. `FILTER NOT EXISTS` is
> still unimplemented; `OPTIONAL` and property paths do work.

## Semantic retrieval is blocked on an embedding model

`quipu_context` and `quipu_hybrid_search` need vectors, and **`quipu knot` does not generate
them** — only `/episode` auto-embeds. Backfilling is the documented route, but on a store loaded
from Turtle it fails:

```console
$ quipu-server --db .quipu/na.db --embed-backfill
Running embedding backfill for all entities...
Backfill error: No embedding provider configured
```

Building with `--features onnx` supplies the *runtime*, not a model. The provider also needs
`.bobbin/config.toml`:

```toml
[quipu.embedding]
auto_embed = true
model_path = "models/all-MiniLM-L6-v2/onnx/model.onnx"
tokenizer_path = "models/all-MiniLM-L6-v2/tokenizer.json"
dimension = 384
```

**Both halves are fetched by `scripts/fetch-embedding-model.sh`, and there are two of them.**

```console
$ scripts/fetch-embedding-model.sh          # weights, tokenizer, config AND libonnxruntime.so
$ just quipu-serve .quipu/na.db 127.0.0.1:3030 true      # `true` = embed on startup
ONNX embedding provider loaded (dim=384, auto_embed=true)
Backfill complete: 345 entities embedded
```

The second half is the one that is easy to miss. The model is data; **`libonnxruntime.so` is the
engine that reads it**, and Quipu's `ort` crate dlopens it at startup. With the weights present
and the library absent, `quipu-server` does not fall back to exact-match — it **panics**
(`Failed to load ONNX Runtime dylib`), which reads as a broken build rather than a missing
dependency. `just quipu-serve` puts `models/onnxruntime` on `LD_LIBRARY_PATH` so this is not
something to remember.

The config section is **`[quipu.embedding]`**, not `[embedding]`. The wrong one is not rejected;
it is simply never read, and the server reports `No embedding provider configured` — which is
the same message you get with no config at all.

**Reachability, measured 2026-08-22 on the homelab host:** `huggingface.co` 200,
`us.aws.cdn.hf.co` 200, `files.pythonhosted.org` 200 — all three fetch. The bead's original
diagnosis was about a *Claude Code cloud* session, where the xet CDN carrying the LFS weights is
refused on CONNECT; that is an allowlist property of that environment, not of the artefacts.
`scripts/fetch-embedding-model.sh --check` answers it in seconds for whatever host you are on.
Filed upstream as [quipu#53](https://github.com/scbrown/quipu/issues/53).

One behaviour worth knowing before you read too much into an empty result: `/context` matches
entity text fairly tightly. `"Recycling Tanks"` returns the facility; `"how does a Recycling
Tanks facility affect a base"` returns nothing at all, with vectors present and working.
`/search` handles the looser query — `"a facility that reduces waste"` scores Recycling Tanks
top at 0.587, with no lexical overlap. So an empty `/context` is not evidence the embeddings are
missing; ask `/search` before concluding anything.

What is *not* blocked: exact-match action-space grounding (`datalinks/quipu.py`), which uses
plain SPARQL and needs no vectors at all. That is what grounds decisions today.

## Token budget discipline

The live risk is latency and token cost (see the honesty section below). The rules:

- **Static briefing: cached and paid once.** Never re-fetch or re-inject it per turn.
- **Per-turn calls: exactly one rulebook fetch.** It is engine-scoped and selected from
  the dedicated NA dataset. Decisions then filter locally to their action space.
- **Under budget, drop tactics before rules.** Rules are correctness (a canonical cost
  or prerequisite the model must not get wrong); tactics are optimization. Shed the
  optimization first. This ordering also matches the retrieval **precedence** the
  prompt enforces — canonical datalinks outrank learned tactics
  ([knowledge-architecture.md](knowledge-architecture.md), *Precedence*).

### Ranking then truncating does not work — measured, and refuted (na-373)

Utilisation scales inversely with action-space width: `base.production` offered 7 facts for 8
options and got 1 cited; `base.hurry` offered 1 for 2 and got 1. The obvious fix is to rank
facts by usefulness and keep the top k. It was implemented, measured, and it fails.

The rule tried was **information value** — score a fact by what it adds beyond the option's own
name, blind to cost and affordability so that retrieval informs the choice rather than biasing
it. Twenty decisions per configuration, Haiku, one real `base.production` world view, eight real
facility options grounded from the Thinker datalinks:

| config | facts offered | mean cited | utilisation | choice |
| --- | --- | --- | --- | --- |
| all (action-space order) | 8 | 1.45 | 0.18 | Network Node **18/20** |
| ranked, top 4 | 4 | 1.00 | 0.25 | Research Hospital 17/20, two others 3/20 |

Utilisation rose 0.18 → 0.25, and the number is worthless: it rose because the denominator
shrank. What the same run shows is that **truncation changed the decision and destabilised it**
— the choice moved from Network Node to Research Hospital, and stability fell from 0.90 to 0.85.

The rule has no predictive power. Of 29 citations across the baseline runs, 9 fell in its top
four — **0.31, against the 0.50 that pure noise would give**. `fac:network-node` was cited in
20 of 20 decisions and the rule ranked it fifth of eight: the first fact it discards is the only
one every decision used.

Both arms were re-measured after the system prompt gained its `history` section, so the table is
current rather than merely once-true (`just eval check`). The first measurement, against the
earlier prompt, gave 0.22 → 0.28 and 0.43-against-chance — the same conclusion, slightly weaker.
Re-running moved every number a little and none of them qualitatively, which is roughly what a
finding this size should do.

**Why, and it generalises past this one rule.** Grounding is one fact per option. Dropping a
fact does not remove *information*, it removes the *explanation of a specific option* — and an
unexplained option loses. So any top-k truncation over a per-option grounding block biases the
choice, whatever it ranks by. This is the failure
[directives.md](directives.md) predicted for desirability ranking, arriving by a different road:
the bias is invisible, because the record shows which facts were offered and never which options
were left comparatively unargued.

What follows for anyone picking this up:

- **Cutting cost on a wide surface has to be neutral across options.** Shorten every fact, or
  drop facts only for options the engine has already excluded. Do not keep "the best k".
- **Utilisation is not an optimisation target.** It is a diagnostic. Maximising it rewards
  offering less, which is why the acceptance criterion pairs it with decision quality — and why
  this attempt fails despite moving the number the right way.
- The harness is `scripts/retrieval_utilisation.py` (`prompts`, `score`, `predict`), and the
  refuted rule lives in it rather than in the retriever, so a better rule can be measured the
  same way.

## `group_id` conventions

Quipu `group_id` **organizes facts within a store**; it is **not** a security
boundary (see below and [tenancy-and-isolation.md](tenancy-and-isolation.md)).

| `group_id` | Plane | Contents |
| --- | --- | --- |
| `datalinks:smac` | Datalinks | Canonical stock `alphax.txt` rules |
| `datalinks:thinker` | Datalinks | Thinker house-rule overrides |
| `datalinks:glsmac` | Datalinks | GLSMAC deviations (all `aspirational`) |
| `memory:game:<id>` | Memory | Per-game learned facts, valid-time = in-game turn |
| `memory:durable` | Memory | Cross-game learned strategy, wall-clock valid-time |

Per-engine datalinks groups allow clean bulk re-sync when an engine's rules change.
The memory groups carry the bitemporal split described in
[learned-memory.md](learned-memory.md).

### Isolation is per-database, not per-group

Each persistent `player_identity` gets its **own Quipu database** for durable memory
(true isolation — cheap given Quipu's "SQLite energy"), with a shared **read-only
datalinks db** mounted alongside. `group_id` organizes *within* a principal, never
across principals — a crafted SPARQL query can read across `group_id`s, so it must
never be presented as the isolation boundary. See
[tenancy-and-isolation.md](tenancy-and-isolation.md) for the full model.

## Degradation

If Quipu is unreachable, slow past budget, or errors, the orchestrator **falls back to
the cached static briefing only** and proceeds. The turn is never blocked on a Quipu
round-trip:

- Static briefing is already in the prompt cache → available with zero further calls.
- Skip the per-turn fetches (`quipu_context`, action-space grounding, tactics).
- The engine's `action_space` remains the hard legality gate regardless, so a
  briefing-only turn is still legal — just less informed.

This composes with the contract's own degradation ([contract.md](contract.md)): if the
orchestrator as a whole times out or exceeds budget, it returns the safe fallback
(`end_turn` where present). Knowledge-layer degradation is the softer inner ring — lose
annotation, keep playing.

## What's blocked or aspirational

- **`quipu-server` `onnx` feature is mandatory but off by default** — deployment must
  build `--features shacl,onnx`, or the server does not exist and semantic retrieval
  silently degrades to SPARQL `CONTAINS`.
- **Vector search is brute-force** until an embedder installs the LanceDB backend via
  `Store::set_local_vector_backend`; `vector.backend` config is inert in the binaries
  today. Latency must be **measured, not assumed**.
- **Latency and token cost remain live risks, but Quipu latency is paid at `/turn`.**
  A configured named dataset forbids decision-time fallback queries: a missing prime
  degrades visibly. Watch the `/turn` prime and keep prompt-size bounds at `/decide`.
