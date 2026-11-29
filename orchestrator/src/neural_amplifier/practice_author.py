"""A practice :class:`~.practice.Author` that asks a model for each draft, under a hard spend cap.

``seats-and-policy.md`` §5.2: the practice loop's author is a model. This one reaches it through
the same isolated ``claude -p`` command line the measurement lane uses
(:func:`~.claude_code_brain.claude_print`). The model comes from ``NA_BRAIN_MODEL``, else Haiku.

**The cap.** Every call's billed cost is charged to a :class:`~.spend.SpendLedger` under one key
per practice loop, and the ledger's ceiling check runs before every call. Once a loop's spend
reaches its ``budget_usd`` no further call is made: the author raises
:class:`~.practice.AuthorHalted` with a reason starting ``spend-ceiling``, and the loop shelves
the run with that reason. As with every use of the ledger the check precedes the call, so the
last permitted call can carry the spend past the cap by at most its own cost; no call ever
starts at or over it.

Nothing in the test suite reaches a model: tests pass ``call``.
"""

from __future__ import annotations

import json
import math
import os
import re
from collections import Counter
from collections.abc import Callable, Sequence
from typing import Any

from .brain import BrainError
from .metrics import VOCABULARY
from .practice import AuthorHalted, Draft, Goal, RoundFeedback
from .queued import COMPARATORS
from .spend import SPEND_CEILING, SpendLedger

#: The default practice author model when ``NA_BRAIN_MODEL`` is unset: the cheap one.
DEFAULT_AUTHOR_MODEL = "claude-haiku-4-5"

#: ``(system, prompt, model) -> (reply text, billed USD)``.
ModelCall = Callable[[str, str, str], tuple[str, float]]

SYSTEM = """You write Starlark skills for a turn-based strategy game's decision engine.

A skill defines `on_decision(view)` and returns `choose(action_id, reason)` or None. `view` is the
world view: `view["action_space"]` (a list of actions with "id", "action", "role", "cost") and
`view["metrics"]`. Never hard-code an action id: find actions by role or name.

Every skill declares a success check the game can settle: a metric, a comparator, a target and a
horizon in turns. The check must be UNMET on the board before the skill acts and MET after; a
check the board already meets is refused. Prefer relative checks (relative: true): they judge
the change from the first to last sample. Game-host trials must also strictly beat a cached
passthrough scripted-brain control on the same metric, direction and sample index.

Reply with ONE JSON object and nothing else:
{"code": "<starlark source>", "check": {"metric": "...", "comparator": "...", "target": <number>,
"horizon_turns": <int>, "relative": true}, "params": {}, "requires": []}"""


def _default_call(system: str, prompt: str, model: str) -> tuple[str, float]:
    from .claude_code_brain import claude_print  # imported late: tests never reach it

    return claude_print(system, prompt, model)


class ModelAuthor:
    """Writes each draft with one model call; refuses to call once its loop's spend is spent."""

    def __init__(
        self,
        budget_usd: float,
        model: str | None = None,
        call: ModelCall | None = None,
        ledger: SpendLedger | None = None,
    ) -> None:
        if (
            isinstance(budget_usd, bool)
            or not isinstance(budget_usd, int | float)
            or not math.isfinite(budget_usd)
            or budget_usd <= 0
        ):
            raise ValueError(f"budget_usd must be a positive number of dollars, not {budget_usd!r}")
        self.budget_usd = float(budget_usd)
        self.model = model or os.environ.get("NA_BRAIN_MODEL") or DEFAULT_AUTHOR_MODEL
        self.call: ModelCall = call or _default_call
        self.ledger = ledger if ledger is not None else SpendLedger()
        self.ledger.default_budget = self.budget_usd
        self.calls = 0
        self._loops = 0
        self._key = ""

    def spent(self) -> float:
        """What the current loop has been billed so far."""
        return self.ledger.spent(self._key) if self._key else 0.0

    def write(self, goal: Goal, history: Sequence[RoundFeedback]) -> Draft:
        if not history or not self._key:
            # Round one: a new loop, metered on its own.
            self._loops += 1
            self._key = f"practice:{goal.name}:{self._loops}"
        if self.ledger.refusal(self._key) is not None:
            raise AuthorHalted(
                f"{SPEND_CEILING}: practice loop spent ${self.spent():.4f} of its "
                f"${self.budget_usd:.4f} cap; no further author calls"
            )
        self.calls += 1
        try:
            text, cost = self.call(SYSTEM, prompt(goal, history), self.model)
        except BrainError as exc:
            self.ledger.charge(self._key, float(getattr(exc, "cost_usd", 0.0) or 0.0))
            raise AuthorHalted(f"author-error: {exc}") from exc
        self.ledger.charge(self._key, float(cost or 0.0))
        return parse_draft(text)


OBSERVED_DECISIONS_CAP = 2500


def observed_decisions(history: Sequence[RoundFeedback]) -> str:
    """One block per surface, with stable ordering and an exact character ceiling."""
    surfaces: dict[str, set[str]] = {}
    for feedback in history:
        for trial in feedback.trials:
            for view in trial.control_examples:
                surface = str(view.get("surface") or "")[:60]
                surfaces.setdefault(surface, set()).add(
                    json.dumps(view.get("action_space", []), sort_keys=True, separators=(",", ":"))
                )
    blocks = [
        surface + ":\n" + "\n".join(sorted(views)) for surface, views in sorted(surfaces.items())
    ]
    return "\n".join(blocks)[:OBSERVED_DECISIONS_CAP]


def prompt(goal: Goal, history: Sequence[RoundFeedback]) -> str:
    """The author's user message: the goal, the measurable vocabulary, every earlier round."""
    rounds = []
    for feedback in history:
        data = feedback.as_dict()
        for trial, report in zip(feedback.trials, data["trials"], strict=True):
            # Examples belong only in the bounded section, never duplicated in history.
            report.pop("control_examples", None)
            report.pop("chosen_actions", None)
            counts = Counter(trial.chosen_actions)
            report["chosen_action_counts"] = [
                f"{surface}: {label} x{count}" for (surface, label), count in sorted(counts.items())
            ]
            report["metric_delta_vs_control"] = (
                trial.check.observed - trial.control_observed
                if trial.check is not None
                and trial.check.observed is not None
                and trial.control_observed is not None
                else None
            )
        rounds.append(data)
    return json.dumps(
        {
            "goal": {
                "name": goal.name,
                "description": goal.description,
                "surfaces": list(goal.surfaces),
            },
            "metrics": sorted(VOCABULARY),
            "comparators": list(COMPARATORS),
            "Observed decisions": observed_decisions(history),
            "earlier_rounds": rounds,
        },
        indent=1,
    )


_FENCE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)


def parse_draft(text: str) -> Draft:
    """The draft in a model reply. A reply with no usable JSON becomes a draft the store refuses.

    The refusal is then the round's feedback, as for any other bad draft.
    """
    data = _json_object(text)
    if data is None or not isinstance(data.get("code"), str):
        return Draft(code=f"# the reply held no draft JSON: {text[:200]!r}\n", check=None)
    check = data.get("check")
    params = data.get("params")
    requires = data.get("requires")
    return Draft(
        code=data["code"],
        check=check if isinstance(check, dict) else None,
        params=params if isinstance(params, dict) else {},
        requires=tuple(r for r in requires if isinstance(r, str))
        if isinstance(requires, list)
        else (),
    )


def _json_object(text: str) -> dict[str, Any] | None:
    candidates = [m.group(1) for m in _FENCE.finditer(text)]
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        candidates.append(text[start : end + 1])
    for raw in candidates:
        try:
            value = json.loads(raw)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return None
