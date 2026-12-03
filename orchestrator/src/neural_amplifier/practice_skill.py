"""An explicitly pinned candidate for game-host practice, independent of seat libraries."""

from __future__ import annotations

import io
import json
import tokenize
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from .contract import Orders, WorldView
from .orchestrator import _native_choice
from .skills import Skill, SkillBrain, SkillStore, _skill_from_json, hash_matches


def _names(code: str) -> set[str]:
    """Every identifier token in ``code``. Starlark has no reflection (no getattr, no
    globals()), so a builtin or an entry point is reachable only through a token naming it:
    an alias such as ``send = order`` still names it once. Strings are not names."""
    try:
        return {
            t.string
            for t in tokenize.generate_tokens(io.StringIO(code).readline)
            if t.type == tokenize.NAME
        }
    except (tokenize.TokenError, SyntaxError) as exc:
        raise ValueError(f"cannot read the candidate's code: {exc}") from exc


class PracticeSkillStore(SkillStore):
    """A single imported version; retrieval ignores prose ranking, but keeps applicability."""

    def __init__(self, path: str) -> None:
        super().__init__()
        try:
            skill = _skill_from_json(json.loads(Path(path).read_text(encoding="utf-8")))
            if not hash_matches(skill):
                raise ValueError("stored hash does not match its content")
            if skill.status == "retired":
                raise ValueError("retired skills cannot practice")
            names = _names(skill.code)
            if skill.has_on_turn or "on_turn" in names:
                # The live service does not run on_turn yet (/turn carries no world view), so
                # a candidate's turn logic would never run and the trial would judge a skill
                # that was not exercised. Refuse it until on_turn is wired into play.
                raise ValueError("on_turn is not run by game-host practice yet")
            if "order" in names:
                # on_decision runs while the engine holds the decision, and the adapter runs no
                # commands until it is answered (turn-scoped-play.md s4), so an order() there
                # cannot complete. Refuse it rather than judge effects that never reached play.
                raise ValueError(
                    "order() cannot reach the game from a practice decision yet: the adapter "
                    "runs no commands while a decision is outstanding"
                )
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise ValueError(f"NA_PRACTICE_SKILL={path}: {exc}") from exc
        self._versions[skill.name] = [skill]

    def retrieve(
        self,
        description: str,
        surface_id: str | None = None,
        k: int = 5,
        statuses: Iterable[str] = ("verified",),
        knobs: Iterable[str] | None = None,
    ) -> list[Skill]:
        return [s for s in self.eligible(statuses, knobs) if s.applies_to(surface_id)][:k]


class PracticeBrain(SkillBrain):
    """Keep the pinned skill's proposals until the HTTP decision has been validated."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.proposals: list[tuple[str, bool]] = []
        self.answered = False

    def decide(self, world_view: WorldView) -> Orders:
        self.answered = False
        answer = super().decide(world_view)
        self.answered = self.last_skill is not None
        return answer

    def observe_validation(self, proposed: Orders, allowed: Orders) -> None:
        """Called after each attempt is validated; only the decision's FINAL attempt counts.

        Each repair replaces the previous attempt, so a skill denied on every repair is one
        refused answer, not one per repair. An attempt the skill did not answer (it returned
        None and the scripted brain played) clears the proposals, so the decision is recorded
        as a fallthrough even when an earlier attempt of the skill was refused.
        """
        if not self.answered:
            self.proposals = []
            return
        kept = {choice.action_id for choice in allowed.choices}
        self.proposals = [
            (choice.action_id, choice.action_id in kept) for choice in proposed.choices
        ]

    def record(self, path: str, view: WorldView) -> None:
        rows: list[dict[str, Any]] = [
            {"surface": view.surface_id, "action_id": action, "kept": kept, "fell_through": False}
            for action, kept in self.proposals
        ] or [{"surface": view.surface_id, "action_id": None, "kept": False, "fell_through": True}]
        summary = {
            "surface": (view.surface_id or "")[:60],
            "action_space": [
                {
                    k: v[:60] if isinstance(v, str) else v
                    for k, v in action.model_dump(include={"id", "action", "role", "cost"}).items()
                }
                for action in view.action_space[:12]
            ],
        }
        labels = {action.id: action.action[:60] for action in view.action_space}
        # The engine's own answer, so a trial can tell "the policy chose what the engine would
        # have chosen" from "the choice had no effect". None where the adapter withholds it
        # (base.production, na-glk) or names something outside the offered ids.
        native = _native_choice(view)
        for row in rows:
            row["view"] = summary
            row["action_label"] = labels.get(row["action_id"])
            row["native_choice"] = native
            row["native_label"] = labels.get(native) if native is not None else None
            row["agreed_with_native"] = (
                None
                if native is None or native not in labels or row["action_id"] is None
                else row["action_id"] == native
            )
        with Path(path).open("a", encoding="utf-8") as stream:
            for row in rows:
                stream.write(json.dumps(row) + "\n")
