# Roadmap

Last updated: 24 December 2026. Dates here are targets, and they will move.

Neural Amplifier puts a language model in a seat at *Sid Meier's Alpha Centauri*. It should be able
to run a faction on its own or advise you while you run yours, and show you everything it saw and
why it chose what it chose. Playing legally is the easy half. Whether it can play *well* is the
real experiment, and the [vision](VISION.md) calls it a bet worth testing.

<p align="center">
  <img src="assets/roadmap/timeline.svg" width="480" alt="Six months at a glance, December 2026 to May 2027. An amber signal leaves a satellite, grows stronger as it falls and lights each plan on its way to a base on a red planet. Now, December 2026: A first game with a person; A free copilot; Keep up with Thinker. Next, January, February 2027: Units that move; Rivals with a stance; Skills from practice; Plans that last. Later, March, April, May 2027: A stance for your faction; Fronts, not single fights; One whole game; First contact with GLSMAC."/>
</p>

The design documents give an order of work, not a calendar. The months are our targets for that
order.

## Already here

The brain can decide 5 of the game's 77 kinds of decision and watches 9 more
([the list](README.md#-coverage--plan)). It has played live turns. It has not finished a full game.

### Every decision comes with its reason

The model picks from the moves the game offers, and the dashboard keeps what it chose and why. This
is one of 723 decisions from a [recorded run](evals/runs/na-mmp/README.md), turns 101 to 140. The
rules lookup had failed for this decision, and the record says that too.

<p align="center">
  <img src="assets/roadmap/decision.png" width="400" alt="Dashboard page for one decision. Turn 110, Peacekeepers, whether to hurry production at a base. Chosen: hurry now. Why: Synthmetal Garrison finishes in 6 turns at normal pace, but we need the defensive garrison now; we are at war with 1 faction. The 31-credit cost reduces reserves to 623, still safely above the 600-credit floor that directive holds. The speed gain justifies the modest reserve dip."/>
</p>

### A copilot you can overrule

Give a faction a [copilot seat](docs/seats-and-policy.md#7-the-console) and its moves wait for you:
approve one, pick another legal one, or refuse. Say nothing and the engine plays its own move. The
picture is the real page with a recorded board and the built-in script making the proposal. No one
has played a full game this way yet.

<p align="center">
  <img src="assets/roadmap/copilot.png" width="400" alt="Copilot panel for seat 4, base production, turn 42. The proposal is unit 0, the scripted default, with 27 seconds left to review. Recycling Tanks is selected instead, with the reason: Tanks first, then expand. Three buttons: Approve proposal, Override, and Refuse and use native fallback."/>
</p>

### Standing orders that hold

Left alone, the brain spent its treasury and ended far behind the game's own AI. One written order,
"keep at least 600 credits", stopped the slide, though the engine still banked more. This is
[one saved game](evals/runs/na-6db/README.md), so it is a clue and not a verdict.

<p align="center">
  <img src="assets/roadmap/reserves.svg" width="400" alt="Line chart of energy in the bank from turn 101 to 140, for one saved game played on three ways. The engine alone climbs steadily to 2,579. The brain with one order stays at 600 or just above, then rises to 1,237. The brain alone falls below 100 by turn 106 and ends at 226."/>
</p>

## Now: December 2026

| Area | What you will notice | Where |
| --- | --- | --- |
| Playing | A first game with a person at the table and the brain across from them: ten turns, with the wait between turns written down. That number sizes the work after it. | [Build order, step 2](docs/seats-and-policy.md#10-build-order) |
| Copilot | Suggestions from a free model you run yourself. It is built and waiting for the next release, and has not been tried in a live game. | [Release notes](release-notes/unreleased.md), [release pull request](https://github.com/scbrown/NeuralAmplifier/pull/86) |
| Engine | Our fork of Thinker is on version 5.6. Upstream has since released [5.6.2](https://github.com/induktio/thinker/releases/tag/v5.6.2), with combat fixes and rewritten pathfinding to bring in. | [Fork](https://github.com/scbrown/thinker), [notes](docs/seats-and-policy.md#41-what-can-be-steered) |

## Next: January and February 2027

| Area | What you will notice | Where |
| --- | --- | --- |
| Units | The brain's own units stop standing still. The code that lets the engine move them exists, but is off until it has been measured. | [Long-horizon play, §7](docs/long-horizon-play.md#7-combat-as-its-own-reasoned-sub-problem) |
| Opponents | A rival that thinks about its stance every few turns and leaves the details to Thinker, so you wait less. The wiring is in; the test is a twenty-turn game with few model calls. | [Policy](docs/seats-and-policy.md#4-policy--strategy-from-the-model-tactics-from-thinker) |
| Skills | Small scripts the model writes, tries on saved games and brings to its next game. None has been proven yet, and [the latest trial](evals/runs/practice-never-hurry-v2-20261203/README.md), of a handwritten one, changed nothing. | [Skills](docs/seats-and-policy.md#5-skills--saved-scripts-that-outlive-the-game) |
| Planning | A plan made on one turn and checked against the board ten turns later. Reviews are built; a live game has yet to show a plan carrying through. | [Long-horizon play, §5](docs/long-horizon-play.md#5-the-strategic-review-a-second-reason-to-wake) |

## Later: March to May 2027

| Area | What you will notice | Where |
| --- | --- | --- |
| Your faction | Set the stance for your own side and let Thinker carry it out, with more than one model-driven rival in the same game. | [Build order, step 8](docs/seats-and-policy.md#10-build-order) |
| Combat | War aims and fronts, so an attack serves a plan. This waits for units that move. | [Long-horizon play, §7](docs/long-horizon-play.md#7-combat-as-its-own-reasoned-sub-problem) |
| Full game | A complete game with a faction run by the model. After that, the goal is to win two of three against six computer players. | [Vision, Track A](VISION.md#7-roadmap), [win ladder](scripts/win_ladder.py) |
| GLSMAC | A first move sent from the open-source engine to the brain and back. That adapter is still only a design. | [Adapter](adapters/glsmac/README.md), [notes](docs/glsmac-integration-notes.md) |

## Open questions

- **Does it play well?** Nobody knows yet. Legal moves are not always good moves, and only watching
  it play will tell ([vision, §9](VISION.md#9-open-questions--risks)).
- **How long will you wait?** A strategist can think during your turn only if it starts early
  enough. That has not been measured ([seats, §11](docs/seats-and-policy.md#11-open-questions)).
- **Will rivals start to play alike?** Skills are shared after each game, which may make opponents
  converge ([seats, §11](docs/seats-and-policy.md#11-open-questions)).

## Keeping this page honest

A pull request that finishes something listed here updates this page too. The timeline and the chart
are drawn by [`scripts/roadmap_art.py`](scripts/roadmap_art.py).
