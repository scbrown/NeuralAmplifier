"""A free proposer: a model you run yourself, behind an OpenAI-compatible endpoint.

Never billed, and kept that way by construction rather than by trust: no credential is ever sent,
and neither proxy settings nor ``.netrc`` are read from the environment. An endpoint that charges
for calls therefore refuses this client instead of quietly spending past the ceiling, which only
guards brains that declare ``paid``.
"""

from __future__ import annotations

from typing import Any

import httpx

from .brain import _SYSTEM, BrainError
from .contract import Orders, WorldView
from .response import model_for, to_orders

DEFAULT_URL = "http://127.0.0.1:11434/v1"

#: The proposer may use at most this share of the engine's deadline. The rest belongs to the
#: person reviewing: a proposal that arrives as the window closes can only be missed.
DEADLINE_SHARE = 0.5


def valid_url(url: object) -> bool:
    """A plain http(s) base URL: no credentials, query or fragment."""
    if not isinstance(url, str):
        return False
    try:
        parsed = httpx.URL(url)
    except httpx.InvalidURL:
        return False
    return (
        parsed.scheme in {"http", "https"}
        and bool(parsed.host)
        and not parsed.userinfo
        and not parsed.query
        and not parsed.fragment
    )


class LocalBrain:
    """One chat completion per decision, constrained to the actions the engine offered."""

    name = "local"
    paid = False

    def __init__(
        self,
        model: str,
        url: str = DEFAULT_URL,
        timeout: float = 15.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        if not model.strip():
            raise ValueError("local proposer requires a model")
        if not valid_url(url):
            raise ValueError("local proposer needs a plain http(s) url without credentials")
        self.model = model
        self.url = url.rstrip("/")
        self.timeout = timeout
        self._transport = transport

    def _timeout(self, world_view: WorldView) -> float:
        deadline_ms = world_view.decision_deadline_ms
        if not deadline_ms:
            return self.timeout
        return min(self.timeout, deadline_ms / 1000 * DEADLINE_SHARE)

    def _request(self, world_view: WorldView) -> dict[str, Any]:
        schema = model_for(world_view.scope).model_json_schema()
        # Small models invent ids. Naming the legal ones in the grammar costs nothing here, and
        # validation still checks the answer for servers that ignore response_format.
        schema["$defs"]["ChoiceOut"]["properties"]["action_id"]["enum"] = sorted(
            world_view.action_ids()
        )
        return {
            "model": self.model,
            "stream": False,
            "temperature": 0,
            "max_tokens": 1024,
            # A reasoning model otherwise spends the review window thinking.
            "reasoning_effort": "none",
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": "orders", "strict": True, "schema": schema},
            },
            "messages": [
                {"role": "system", "content": _SYSTEM},
                {"role": "user", "content": world_view.model_dump_json()},
            ],
        }

    def decide(self, world_view: WorldView) -> Orders:
        timeout = self._timeout(world_view)
        try:
            with httpx.Client(
                timeout=timeout,
                transport=self._transport,
                trust_env=False,
                follow_redirects=False,
            ) as client:
                response = client.post(
                    f"{self.url}/chat/completions", json=self._request(world_view)
                )
        except httpx.TimeoutException as exc:
            raise BrainError(f"local model {self.model} timed out after {timeout:g}s") from exc
        except httpx.HTTPError as exc:
            raise BrainError(f"local model unreachable: {type(exc).__name__}: {exc}") from exc
        if response.status_code != 200:
            raise BrainError(
                f"local model returned HTTP {response.status_code}: {response.text[:200]}"
            )
        try:
            body = response.json()
            parsed = model_for(world_view.scope).model_validate_json(
                body["choices"][0]["message"]["content"]
            )
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise BrainError(f"local model returned no usable orders: {exc}"[:300]) from exc
        if not parsed.choices:
            raise BrainError("local model proposed no action")
        orders = to_orders(parsed)
        orders.usage = _usage(body.get("usage"))
        return orders


def _usage(usage: object) -> dict[str, int] | None:
    if not isinstance(usage, dict):
        return None
    pairs = (("input", usage.get("prompt_tokens")), ("output", usage.get("completion_tokens")))
    return {key: value for key, value in pairs if isinstance(value, int)} or None
