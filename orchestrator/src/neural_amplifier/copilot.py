"""Seat-owned review of a proposed reflex answer before the normal decision loop applies it."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass

from .agent_brain import AgentBrain
from .brain import Brain, BrainError, ScriptedBrain
from .contract import Choice, Orders, WorldView
from .pending import DecisionQueue, NotClaimable, Pending, QueueFull, Unanswered


class CopilotError(BrainError):
    """An unapproved proposal still carries any provider-reported bill."""

    def __init__(self, message: str, proposal: Orders) -> None:
        super().__init__(message)
        self.cost_usd = proposal.cost_usd
        self.usage = proposal.usage
        self.served_model = proposal.served_model


@dataclass(frozen=True)
class Review:
    pending: Pending
    proposal: Orders
    deadline: float


class CopilotBrain:
    """Propose, then wait at most 30 seconds (and less than the engine's deadline).

    A dedicated queue keeps agent submit routes from bypassing the console review.
    The default proposer is free; paid proposers are explicit seat configuration.
    """

    name = "copilot"

    def __init__(self, proposer: Brain | None = None, timeout: float = 30.0) -> None:
        if not 0 < timeout <= 300:
            raise ValueError("copilot timeout must be greater than 0 and at most 300 seconds")
        self.proposer = proposer or ScriptedBrain()
        self.model = getattr(self.proposer, "model", self.proposer.name)
        self.paid = bool(getattr(self.proposer, "paid", False))
        self.queue = DecisionQueue()
        self._waiter = AgentBrain(queue=self.queue, timeout=timeout)
        self._reviews: dict[str, Review] = {}
        self._lock = threading.Lock()
        self._current = threading.local()

    def decide(self, world_view: WorldView) -> Orders:
        self.publish_outcome({"status": "NOT applied; a repair decision follows", "applied": []})
        started = time.monotonic()
        proposal = self.proposer.decide(world_view)
        if any(c.action_id not in world_view.action_ids() for c in proposal.choices):
            raise CopilotError(
                "copilot proposer named an action the engine did not offer", proposal
            )
        allowance, _ = self._waiter._deadline(world_view)
        assert allowance is not None
        remaining = allowance - (time.monotonic() - started)
        if remaining <= 0:
            raise CopilotError(
                "copilot proposal exhausted the review deadline; native fallback", proposal
            )
        try:
            pending = self.queue.post(world_view)
        except QueueFull as exc:
            raise CopilotError(f"copilot review queue full: {exc}", proposal) from exc
        review = Review(pending, proposal, started + allowance)
        with self._lock:
            self._reviews[pending.id] = review
        self._current.pending = pending
        try:
            return self.queue.await_answer(
                pending,
                max(0.0, review.deadline - time.monotonic()),
                reason="copilot review timed out; native fallback, no proposal applied",
            )
        except Unanswered as exc:
            raise CopilotError(str(exc), proposal) from exc
        finally:
            with self._lock:
                self._reviews.pop(pending.id, None)

    def reviews(self) -> list[dict[str, object]]:
        with self._lock:
            return [
                {
                    "id": review.pending.id,
                    "faction_id": review.pending.world_view.faction_id,
                    "turn": review.pending.world_view.turn,
                    "surface_id": review.pending.world_view.surface_id,
                    "proposal": review.proposal.model_dump(),
                    "actions": [a.model_dump() for a in review.pending.world_view.action_space],
                    "remaining_s": max(0.0, review.deadline - time.monotonic()),
                    "on_timeout": "native fallback; the proposal is not applied",
                }
                for review in self._reviews.values()
                if self.queue.peek(review.pending.id) is not None
                and time.monotonic() < review.deadline
            ]

    def review(
        self, decision_id: str, seat: int, action: str, action_id: str = "", reason: str = ""
    ) -> Pending:
        with self._lock:
            review = self._reviews.get(decision_id)
            pending = self.queue.peek_for(decision_id, seat)
            if review is None or pending is None:
                raise NotClaimable("no open copilot proposal with that id")
            if time.monotonic() >= review.deadline:
                self.queue.abandon(decision_id, "copilot review deadline passed", seat=seat)
                raise NotClaimable("copilot review deadline passed")
            if action == "refuse":
                self.queue.abandon(
                    decision_id, "copilot proposal refused; native fallback", seat=seat
                )
                return pending
            if action == "approve":
                orders = review.proposal.model_copy(deep=True)
                orders.notes = "Copilot approved. " + (orders.notes or "")
            elif action == "override":
                if action_id not in pending.world_view.action_ids():
                    raise ValueError("override action is not in this decision's action space")
                orders = Orders(
                    choices=[
                        Choice(action_id=action_id, reason=reason or "Copilot operator override")
                    ],
                    notes="Copilot operator override.",
                    cost_usd=review.proposal.cost_usd,
                    usage=review.proposal.usage,
                    served_model=review.proposal.served_model,
                )
            else:
                raise ValueError("action must be approve, override or refuse")
            return self.queue.answer(decision_id, orders, seat=seat)

    def publish_outcome(self, outcome: dict[str, object]) -> None:
        pending = getattr(self._current, "pending", None)
        if pending is not None:
            self.queue.publish(pending, outcome)
            self._current.pending = None
