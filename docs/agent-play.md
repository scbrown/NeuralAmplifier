# Agent play — the brain as an attached harness

How an agent in a terminal — Claude Code, or anything else that speaks MCP — becomes the LLM
tier, and why that turned out to be a smaller change than it sounds.

Companion to [contract.md](contract.md), which this does not alter: an agent sees the same
world view and returns the same orders. What changes is *who calls whom*.

---

## 1. Inversion of control

Before, the orchestrator called a model:

```text
adapter --HTTP--> orchestrator --Agent SDK--> Claude
```

Now it serves a decision surface and something else comes and takes the work:

```text
adapter --HTTP--> orchestrator --MCP--> Claude Code (or any client)
```

The orchestrator stops *driving* and starts *offering*. That is the whole pivot, and it is one
class: `AgentBrain` parks the decision on a queue and blocks until somebody answers it.

**Why it is small.** `Orchestrator.decide` reaches a model on exactly one line. Everything else
it does — fog gating, grounding retrieval, directive trade-offs, action-space validation, the
policy guard, the decision record, telemetry — happens *around* that line. Twelve of the
thirteen orchestrator modules are invariant enforcement, not LLM plumbing. So swapping the
model for an agent does not need a second pipeline; it needs a different `Brain`.

The consequence worth stating plainly: **an agent is not a privileged client.** What it
receives is the fully grounded world view, because grounding happens before the brain is
called. What it sends goes through `validate()` and the guard, because that is what the
decision loop does with any brain's answer. An agent cannot name an action the engine did not
offer, and the thing that stops it is not in the agent.

## 2. How a decision travels

```mermaid
sequenceDiagram
    participant G as game (Thinker DLL)
    participant O as orchestrator
    participant A as agent (MCP client)

    G->>O: POST /decide {world view}
    Note over O: fog · grounding · directives · trade-offs
    O->>O: AgentBrain.decide → queue.post
    O--)A: doorbell (optional nudge)
    A->>O: next_decision
    O-->>A: grounded world view + decision_id
    Note over A: reason
    A->>O: submit_orders(decision_id, action_id, reason)
    Note over O: validate · guard · decision record
    O-->>G: 200 {orders}
    Note over G: apply, or the deterministic tier on any failure
```

The game is blocked at the arrow that goes down the left-hand side, and that is intentional —
see §4.

## 3. Finding work: asking beats being told

There are two ways an agent learns a decision is open, and they are **not** equal.

| | How | Guarantee |
| --- | --- | --- |
| **Poll** — the mechanism | `next_decision(wait_seconds=60)` blocks server-side until one arrives | Always works. No configuration, nothing to misconfigure |
| **Doorbell** — a convenience | orchestrator runs `tmux send-keys` at a pane named by `NA_TMUX_TARGET` | Best-effort. May be absent, may be silently lost |

**A harness must always be able to call in for open decisions.** That is the contract. The
doorbell only saves an agent from waiting; nothing may depend on it, because `send-keys` has no
error reporting to give — it types into a pane and cannot tell you whether anything read what
it typed. A notification channel that other things depend on stops being a notification channel
and becomes a single point of failure with no diagnostics.

Two further properties of the doorbell, both deliberate:

- **It carries no game data.** Base names are editable in-game and faction nouns come from a
  text file, so every name in a world view is player-supplied. A base called `"; rm -rf ~` is a
  legal SMAC base name. The nudge is a fixed sentence plus a decision id the orchestrator
  generated — the world view is collected over MCP, where it is data rather than keystrokes.
- **Nothing is ever launched.** Neural Amplifier does not start tmux, a pane, or an agent. It
  rings a pane that already exists, if it was told about one. Setting up the session is the
  agent's own job — see the `play-alpha-centauri` skill — and that is exactly what keeps a
  harness swappable. A new harness needs no integration work here, because there is no
  integration point to write: it attaches, and it asks.

## 4. Blocking, and what it costs

The game waits at a decision point until the agent answers. That is a deliberate relaxation of
[invariant 9](../AGENTS.md) ("the game never stalls waiting on the brain"), taken because a
turn-based game pausing at a decision point is what it already does for a human player — and
this mode exists precisely for when a human or an agent *is* playing.

Two escape hatches keep it from being a trap:

- **`NA_AGENT_TIMEOUT`** (orchestrator, seconds). Unset means wait forever. Set it for an
  unattended run and a silent agent degrades to the deterministic tier with a recorded reason
  instead of hanging the game.
- **`llm_timeout_ms`** (thinker.ini). Same idea one layer down. `0` means wait forever, and
  `0` is **not** the default — the shipped default is **2500 ms**, and `thinker.ini` carries no
  override. An agent-driven run must set it explicitly. (This line claimed `0` was the default
  until na-t3h; the gap cost a whole measured run, and the correction is the point of the
  paragraph below.)

**These two numbers are not independent, and until na-t3h nothing connected them.** The adapter
gave up after 2500 ms and applied the deterministic tier's pick; the orchestrator waited forever
and accepted a late answer into a full decision loop, recording `tier=llm, degraded=false` for a
turn the game had resolved minutes earlier. Measured over one run: 66 adapter rows, **zero** with
`tier=llm`.

The adapter now states its deadline in every world view it posts (`decision_deadline_ms`), and
the orchestrator waits on the **tighter** of that and `NA_AGENT_TIMEOUT`, minus a small margin,
so it gives up *first* — the decision degrades honestly and a late `submit_orders` is refused
with 409 instead of being recorded as applied. Setting `llm_timeout_ms` generously is still the
right configuration for an agent-driven run; the coupling only makes the failure legible when it
is not.

**A deadline only binds a game that is still running.** Kill the game — crash, restart, or a
deliberate relaunch — and nothing counts down on the orchestrator side, because the expiry lives
in the adapter's socket read and there is no adapter any more. Measured 2026-08-02: after a game
was killed and relaunched, `decisions_waiting()` offered four decisions at turn 40 with ages of
600–1275 s, every one from a process dead for twenty minutes, and answering one returned the
ordinary success response. So the adapter also states a `run_id` (contract.md) — an opaque string
fixed per game process — and a decision arriving from a *different* run retires everything left
over from the one before. You will see it as a decision that vanishes from
`decisions_waiting()` and a `submit_orders` refused with "the game process that raised it is
gone". That refusal is terminal: do not retry it, collect a decision from the current run
instead. **You no longer need to restart the orchestrator when you restart the game** — that was
the standing workaround, and it cost real time twice in one run.

**On the adapter side the wait is sliced, and it deliberately does not pump.** The obvious way
to keep a window alive while blocking is `PeekMessage(PM_REMOVE)` + `DispatchMessage`, and that
is wrong here: the DLL is inside `mod_base_build`, inside the engine's own base-processing
loop. Dispatching re-enters the window procedure, which runs `mod_blink_timer`, which runs the
autoload and command-channel ticks, which touch game state. Re-entering the engine from inside
a decision hook corrupts turns in ways that are near-impossible to reproduce.

So the wait calls `PeekMessage(PM_NOREMOVE)` and dispatches nothing. That is enough for the
only property needed — the thread has *touched* its queue, so Windows stops considering it
hung. The window does not repaint while a decision is outstanding. A stale window for a few
seconds is the right price for not mutating the board re-entrantly.

## 5. The tool surface

Seven tools, on two axes: **answering** what the engine asks, and **acting** on your own
initiative.

Answering — the three moments of a decision, plus a plan that outlives the turn:

| Tool | For |
| --- | --- |
| `next_decision(wait_seconds)` | Collect the decision waiting for you, with its full world view (raw HTTP: `POST /agent/next {"wait": N}` — the wire field is `wait`, and an unknown one comes back in `ignored_fields` rather than blocking, na-c1d) |
| `submit_orders(decision_id, action_id, reason, cited, followed, overrode)` | Answer it, choosing from the action space |
| `decisions_waiting()` | What is outstanding — for re-orienting after a reconnect or compaction |
| `issue_directive(...)` | Set a standing plan later decisions will be shown. Call before submitting |
| `turn_forecast(turn?)` | Every decision the turn is expected to raise, scoped to your faction — step one of bulk-turn mode (raw HTTP: `POST /agent/turn`) |
| `submit_turn_plan(turn, entries)` | Bulk-turn mode: install a table of answers for exactly one turn. Covered decisions are answered in milliseconds at tier `plan`; you are woken only for what the table does not cover |
| `turn_plan_status()` | What your table answered and what it missed (raw HTTP: `GET /agent/plan`) |
| `deferred_decisions(full?)` | The decisions you parked with `defer` and have not swept yet (raw HTTP: `GET /agent/pending`) |
| `review_context()` | A strategist seat's review: the open review, the seat's open commitments and its last five reviews, from its own campaign ledger (raw HTTP: `GET /agent/review`; see §6.1) |

**No tool takes a `faction_id`** (aegis-8fye.3, slice C). Under a `[seats]` table the
orchestrator mints one token per seat at start and writes it to `<run>/seat-<n>/token` (mode
0600; `<run>` is `run.run_dir` / `NA_RUN_DIR`, else the directory above the decision log's
`orch/`). Start each seat's MCP server with `neural-amplifier mcp --seat-token <token>` (or
`NA_SEAT_TOKEN`); it sends the token as `X-NA-Seat` on every call, and the service derives the
faction from it. In seat mode a missing or unknown token is 401, a seat claims and answers only
its own decisions, and `issue_order(s)` refuses a unit or base id that is not in that seat's
latest world view. Without `[seats]` (legacy) the faction is the one LLM faction that has posted
a decision; if none or several have, the call is refused with 422 `configure [seats]`.

**Bulk-turn mode** (na-7bk) is the answer to per-decision latency: ~30–60 seconds of wake,
reason and submit per decision makes a six-faction AI round painfully slow, and door 1 blocks
synchronously so decision N+1 does not exist until N is answered. Read the turn forecast
(`turn_forecast`), decide the whole turn at your own pace, and install the table
(`submit_turn_plan`, keyed by faction, surface and base). The table is valid for exactly the
turn it names and replaces your previous one whole; a planned action the engine has stopped
offering wakes you with the miss named, and `turn_plan_status` reports what answered and what
missed. Records land at `tier="plan"` — distinct from `llm` and `queued` — so replay can tell
strategy-driven answers from agent-driven ones.

Measured end-to-end on a live orchestrator, driven with the 49 real `base.production` world
views recorded for turn 103 faction 3 in the 2026-08-21 session: **45 covered decisions answered
at a median of 0.9 ms**, the whole faction turn in 0.04 s, `45 tier=plan / 4 tier=llm` in the
decision log and no degradations among the covered ones. The four deliberately left uncovered
each blocked to the engine's deadline and degraded honestly, which is the control that keeps the
other 45 meaningful. At 30–60 s per decision the same round is 25–49 minutes.

**These three reads were HTTP-only until this landed, and that made the loop unreachable from
MCP.** `submit_turn_plan`'s own description told the model to "read the turn forecast first
(`POST /agent/turn`)" — an instruction an MCP client cannot follow, because it holds tools and
not HTTP verbs. Note the raw routes in the table above are still the truth for anything speaking
HTTP directly; an attached agent should call the tools.

**Each of the three requires `faction_id`, and that is the fog gate.** The turn store holds
every faction's decision slots in one keyspace — base ids are a single engine-wide sequence —
and each slot carries its base's NAME, so an unscoped read is the adapter's own "information
cheat" arriving by a second door. Measured before the gate landed: a read made for the Gaians
returned 49 University base names. `POST /agent/turn` now refuses a request with no faction
(422) rather than defaulting, because a default is the hole — every caller that forgot the
argument would read every faction and look exactly like one that meant to. `GET /turn` stays
unscoped as the observer's lane: the record of what happened, never an input to a decision.

Acting — command a unit or base without waiting to be asked ([turn-scoped-play.md](turn-scoped-play.md)):

| Tool | For |
| --- | --- |
| `issue_order(verb, args, intent?)` | `move` / `skip` / `build` one unit or base, now |
| `issue_orders([...])` | Several in one round trip — the channel costs ~250 ms each, so fifty units ordered singly is twelve seconds of a turn. Each entry may carry its own `intent` |
| `order_outcomes(cursor)` | What the ENGINE did with your orders, including divergences |

**An order may carry an `intent`** — why the order was given, a horizon (`until_turn`) and
review triggers from the measured metric vocabulary. The engine keeps the goto; the intent keeps
the reason, in the ordering faction's own graph, and recall puts it in front of any later
decision naming that unit. It is recorded only once the game confirms the order — in a batch,
only for the entries the adapter individually confirmed (the reply's `intents` list says which,
by position) — and an intent with no horizon or no trigger is refused up front, before anything
is issued: mid-batch is the worst possible moment for a 422, and an intent nothing can bring
back for review would read forever as a plan somebody is watching. A confirmed `build` in a
batch also resolves the deferral it answers, exactly as a single one does.

**The rule is no second source of board state, not a tool count.** This section said "four tools"
and "anything more would invite the model to go looking for game state"; the principle is right
and it is not a number. `issue_order` *acts* rather than reads, and `order_outcomes` reports what
happened after the fact — information the world view structurally cannot carry, because it did
not exist when the world view was built. A tool handing back tiles, units or bases is what the
rule forbids, and a test now asserts that directly rather than pinning the count.

**All four of those gaps are now closed** — see the whole turn, decide across it, learn whether
an order was applied, and command a unit directly instead of deferring. Built and exercised
against a live game; [turn-scoped-play.md](turn-scoped-play.md) has the design and the limits,
`na-8ja` and `na-1g7` the evidence. The turn view is `turn_forecast`; the rest are the acting
tools above.

**`cited`, `followed` and `overrode` are not optional decoration.** They are the measurement
channels: grounding utilisation, and directive attention. The agent pivot briefly zeroed all
three by accepting only an action id, which in a record is indistinguishable from a brain that
read twelve facts and a standing plan and ignored every one. The explanations live in the *tool
descriptions* rather than in a system prompt, because `Orders.cited` already records that
explaining it in a prompt left it empty on every run.

**Rejections are addressed to the model.** An id outside the action space comes back as a 422
carrying the legal set, so the agent can correct itself in the tool result it is already
reading. The orchestrator would strip an illegal choice anyway — but silently, and a model
cannot fix a mistake nobody reported. Answering twice is a 409; answering an abandoned decision
says so, rather than the indistinguishable "no such decision".

## 6. Running it

The orchestrator, with the agent brain:

```bash
NA_BRAIN=agent NA_DECISION_LOG=decisions.jsonl \
  uv run --directory orchestrator neural-amplifier serve
```

`GET /health` reports `"brain":"agent"`. The `/agent/*` endpoints exist **only** in this mode —
mounting them always would advertise a queue nothing fills, and an agent attached to a scripted
run would wait forever with no way to tell why.

The MCP server, attached to that service:

```bash
claude mcp add neural-amplifier -- \
  uv run --directory orchestrator neural-amplifier mcp --url http://127.0.0.1:8000
```

It talks to a *running* orchestrator over HTTP rather than importing it: one source of truth for
the queue, several agents able to attach at once, and an MCP process that can be restarted
without dropping a game.

Optional nudge — only if the agent already has a pane:

```bash
NA_TMUX_TARGET=smac:brain   # a pane the AGENT created, not one we create
```

Or, instead of a pane, a command template: a JSON argv with exactly one `{message}`, run with
no shell and a 5 s timeout. Setting both is refused at startup. The message is still a fixed
sentence and an id, never game data.

```bash
NA_DOORBELL_CMD='["st", "inbox", "-d", "AGENT", "{message}"]'
```

A seat with a `strategist` is also rung for a review every `NA_REVIEW_EVERY` turns (default
10), and early when `base_count` falls or `factions_at_war` rises. A review that sees no
directive, plan or policy write before the next one is due is recorded as `review_missed` on the
seat's own log; the standing policy holds (seats-and-policy.md §6).

### 6.1 Attaching an st crew member as a strategist seat

The seat table, a tested example, is `docs/examples/st-crew-strategist.toml`: one AI faction
with `principal = "st-crew"` and `strategist = "agent"`, and a sibling seat with none. Steps,
with `<run>` the run directory, `<agent>` the crew member's inbox name and `<n>` the seat's
faction id:

1. **Start the orchestrator** with the seat table, a run directory and the inbox doorbell.
   The example holds only `[seats]`; copy those tables into the run's `na.toml`, which keeps
   its `[knowledge]` and `[run]` sections:

   ```bash
   NA_RUN_DIR=<run> \
   NA_DOORBELL_CMD='["st", "inbox", "-d", "<agent>", "{message}"]' \
     uv run --directory orchestrator neural-amplifier serve
   ```

   `NA_REVIEW_EVERY` changes the cadence (default 10 turns). The doorbell is one per
   orchestrator, so this rings the one strategist the table seats. The message is the fixed
   review sentence and the review id, `review-<game>-s<n>-t<turn>`; nothing from the game.
2. **Write the seat's harness profile**, outside the run directory:

   ```bash
   uv run --directory orchestrator neural-amplifier seat-profile \
     --seat <n> --run-dir <run> --out <profile-dir>
   ```

   It prints the launch line. The session it starts has no file or shell tool and one MCP
   server, `neural-amplifier mcp`, with the seat's token in that server's environment.
3. **Launch the crew member's session with that line.** Its whole surface is the tool table
   above under its own seat's token; nothing else in the run is reachable.
4. **On each review** (the inbox message), the strategist:
   - calls `review_context()` for the open review id, its open commitments and recent reviews;
   - answers before the next review is due with `submit_turn_plan`, `issue_directive` or
     `set_policy`. Any of them may carry `commitment`, `{"key", "text", "from_turn",
     "until_turn" or "condition"}`, which opens a commitment in the seat's ledger or
     supersedes the one under that key. A plan or directive may carry `skill_selection`,
     `{"skill": "<name>", "commitment": "<key>"}`: the skill it selects and the open
     commitment it is selected because of.
5. **Read the carry back.** When the review closes, `review_context()` lists it `acted`, with
   the plan or directive id and a selection naming the skill and the cited key. The ledger
   holds the same: the commitment's `from_turn` and the route that opened it, and the review's
   `na:Selection`.

What is refused, before anything is written: a citation of a key that is not an open
commitment in this seat's ledger (another seat's key is not in it, so the refusal says nothing
about whose it is); a skill name the seat's book and the commons lack, when the seat has a book;
a commitment or selection without a seat token. A review with no answer before the next is
due is `review_missed`, and the standing policy holds. Each closed review also emits one
`tier="review"`, `surface_id="faction.strategy_review"` decision record in the run and seat
logs, stamped with the review id and the turn it rang. Answered reviews record the directive
ids actually issued and any refusals in `plan`; missed reviews are degraded with reason
`review_missed` and cannot count as a clean review. Records name the seat driver in `brain`
and retain the served provider label in `model`. Use `scripts/carry_report.py --require-carry
agent <log>` to check the review, directive and later explicit-follow evidence together.

## 7. Is the game still in the state the decision assumed?

Blocking made one staleness problem go away and created two others.

It went away *within* a decision: the engine is single-threaded and sitting in
`mod_base_build`, so while the agent thinks, nothing moves. The snapshot cannot drift.

The two that appeared:

1. **The adapter replays a cached decision.** `mod_base_build` fires roughly twice per base per
   turn and each call applies its own answer, so the adapter asks once (`call_seq == 1`) and
   replays. By the replay the engine has processed other bases, spent minerals, possibly
   finished a project. The item may no longer be buildable.
2. **The agent has a memory now.** A Claude Code session persists across a whole game, so it can
   carry a belief about a base from twenty turns ago and reason from that instead of the world
   view in front of it. A stateless model call could not do this — the failure mode is new,
   and it arrived with the inversion.

Two checks, at the two places the two problems live.

**In the adapter, before a replay.** `na_item_is_legal` re-runs the engine's own availability
tests. If the cached choice no longer passes, the deterministic tier's item runs — and a record
is written saying so, carrying `superseded_item` and a `fallback_reason`. A replay that applies
what was decided writes nothing (one decision, one record); a replay that *diverges* must,
because without it the log asserted "llm chose X, applied X" while the base quietly built
something else and nothing anywhere could tell you.

**In the orchestrator, at the guard seam.** `StateGuard` (`hank.py`) checks a chosen order
against the state it is about to be applied to:

- **Unaffordable is denied.** An action declaring `energy_reserves: -81` against a reported 82
  is fine; against 40 it is stripped. Still legal by the engine's list, no longer payable.
- **A violated directive is a warning, never a denial.** Priorities exist so a decision can
  *outrank* a plan; denying would make directives absolute, which the design explicitly rejects.
- **An unreported metric is uncheckable, never violated.** Inventing a baseline and denying a
  legal move on the strength of it turns a gap in the adapter into a wrong answer in the game.

### What this is not

It is not Hank. [policy-harness.md](policy-harness.md) describes roles (c), (d) and (e) — a hot
board graph, Quipu-governed gameplay policies evaluated against it, and speculative what-if — and
**none of it is built**. It is gated on Hank Phase 4 (Phase 3, multi-tenancy, has not started)
and on non-code fact ingestion that does not exist: every Hank node today anchors to a
`file:line` span, and a board node needs to anchor to a coordinate.

So `StateGuard` reasons only over numbers the world view already declares. That is less than
Hank will do and it is not nothing — every check is arithmetic on figures the adapter published,
so a denial is a fact rather than a guess. It sits behind the `Guard` protocol at the seam Hank
will occupy, composed by `GuardChain`, so the verdict shape and the record do not change when
the real thing lands.

## 8. When your order is refused: the repair loop

A denial used to cost the whole decision. The orders were stripped, nothing survived, and the
turn fell back to the deterministic tier — correct, but it gives up a turn one sentence of
feedback would have saved.

That cost nothing while the only guard was `CitationGuard`, which never denies. `StateGuard`
does, so it became real the moment §7 landed.

Now a decision whose every choice was thrown out is **re-asked once**, with the reason attached
in `world_view.advisories` — a contract field that existed for exactly this and had never been
set by anything.

```text
agent  submit_orders(hurry:now)
   ->  NOT applied — a repair decision follows; collect it and choose again
       advisories: hurry:now spends 81 energy_reserves but only 40 is available
agent  next_decision            -> the same surface, carrying that advisory
agent  submit_orders(hurry:none) -> accepted — returned to the engine to apply
game   degraded: false
```

Four properties worth keeping:

- **Bounded.** `NA_REPAIR_ATTEMPTS`, clamped to 0–2. `knowledge-architecture.md` allows two;
  the default is **one**, deliberately below that ceiling, because with an agent brain the game
  is *blocked* for each attempt — a repair is not a cheap retry, it is another round trip while
  a turn sits still. One catches the overwhelmingly common case, a single correctable mistake.
- **One decision, one record.** However many attempts it took. Two records would double-count
  the surface and make coverage read high while the game saw one build.
- **Violations still count.** `adherence_violations` accumulates across attempts. It is
  documented as structurally impossible, so any non-zero value is a broken invariant — a repair
  that quietly absorbed the first attempt's illegal ids would disable the one measurement
  designed to catch that. A corrected mistake is still a mistake; it just did not cost the turn.
- **A brain *error* is never repaired.** Repair is for a brain that answered badly. One that
  failed will fail again, and asking twice only doubles the delay before the fallback the game
  is waiting for.

## 9. What this does not change

- **The contract.** Same world view, same orders (`contract.md`).
- **Every invariant except 9.** The engine stays authoritative, the orchestrator still speaks
  only the contract, the adapter stays thin, surfaces still emit an id, handicaps are still
  declared.
- **The decision record.** An agent-answered decision is written to the same log with the same
  fields, so degrade rate, adherence and fair-play keep measuring the way the game is actually
  played. If that were not true, every measurement the project has would quietly stop covering
  the real thing.
- **Measurement.** `scripts/decision_stability.py` still drives the orchestrator directly, so
  N-run stability stays independent per sample. Agent play and measurement are separate lanes on
  purpose: an interactive session accumulates context, which is exactly what a stability sample
  must not do.

  `--brain claude-code` closes the gap between them. It runs the *same model the attached agent
  runs*, through `claude -p`, one fresh process per call — so the samples stay independent and
  it needs no API key, because it uses whatever credentials Claude Code already has. The
  `--brain claude` lane (Anthropic SDK, `NA_BRAIN=claude`) is still there and still the one with
  guaranteed-parseable structured output; `claude-code` asks for JSON and parses it, so it
  counts and reports its own malformed replies rather than hiding them.

  It also reports what it spent and how many directives were issued. A paid lane that does not
  report its cost invites a measurement nobody repeats, and an unreported zero is
  indistinguishable from a field nobody looked at — which is exactly how the first run of this
  measurement went wrong (see `na-43h`).
