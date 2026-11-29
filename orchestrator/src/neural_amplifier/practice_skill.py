"""An explicitly pinned candidate for game-host practice, independent of seat libraries."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from pathlib import Path

from .skills import Skill, SkillStore, _skill_from_json, hash_matches

_ORDER_CALL = re.compile(r"\border\s*\(")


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
            if skill.has_on_turn:
                # The live service does not run on_turn yet (/turn carries no world view), so
                # a candidate's turn logic would never run and the trial would judge a skill
                # that was not exercised. Refuse it until on_turn is wired into play.
                raise ValueError("on_turn is not run by game-host practice yet")
            if _ORDER_CALL.search(skill.code):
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
