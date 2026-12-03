"""Seat books and the commons on their own ``quipu-server`` processes, over HTTP.

One independent store per seat identity, plus one commons store, each served by its own
``quipu-server`` with its own bearer (docs/seats-and-policy.md §3.2.1). This module is the
orchestrator's side of that arrangement:

* :class:`HttpStoreBackend` implements :class:`~neural_amplifier.skill_quipu.SkillBackend`
  against one server: ``POST /validate``, ``POST /knot`` (shape-checked, one transaction),
  ``POST /query`` (optionally pinned with ``tx``) and ``GET /watermark``.
* :class:`StoreRegistry` maps each seat identity to its store from a file only the
  orchestrator reads. A seat never sees a URL or a credential, and an identity the registry
  does not name is refused; there is no fallback to a local store.

What the server does and does not enforce matters here. A seat server refuses a write without
its own bearer. Reads are open by default on a writable ``quipu-server``, so isolation of one
seat's book from another's reads is enforced HERE, by never routing a seat to another seat's
store, until the server can require the store's credential for reads as well.
``tests/test_skill_http.py`` carries a leak probe that records the server-side state.

Writes are never retried blindly. Each ``knot`` carries a fresh ``X-Quipu-Write-Id``; when the
answer is lost (a timeout, a dropped connection, a 5xx), the outcome is read back through
``POST /knot/status`` before anything else happens. A write the server finished returns its
transaction; one it never started raises :class:`WriteNotStarted` (safe to send again as a new
write); anything else raises :class:`WriteOutcomeUnknown` and is left for :meth:`reconcile`.

Errors name the store by its registry label, never by URL, and never include a credential.
"""

from __future__ import annotations

import json
import os
import secrets
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeGuard

import httpx

from .skill_quipu import (
    BASE,
    CommonsReadOnly,
    SkillBackend,
    SkillLibrary,
    SkillWriteRefused,
    Triple,
)
from .skill_shapes import SHAPES_PATH, shapes_bytes

__all__ = [
    "HttpStoreBackend",
    "StoreCredentialRefused",
    "StoreRegistry",
    "TruncatedRead",
    "WriteNotStarted",
    "WriteOutcomeUnknown",
    "http_library",
]


class StoreCredentialRefused(PermissionError):
    """The store refused the request's credential (HTTP 401 or 403)."""


class WriteNotStarted(RuntimeError):
    """The server proved the write never started; it may be sent again as a new write."""


class WriteOutcomeUnknown(RuntimeError):
    """The write's outcome could not be read back. Do not resend it; :meth:`reconcile` it."""

    def __init__(self, label: str, write_id: str, state: str) -> None:
        super().__init__(f"{label}: write outcome {state}; reconcile write {write_id} first")
        self.write_id = write_id
        self.state = state


class TruncatedRead(RuntimeError):
    """The server capped a read; a partial book must never be taken for the whole book."""


_SELECT = (
    "SELECT ?s ?p (STR(?o) AS ?v) (isIRI(?o) AS ?i) "
    f'WHERE {{ ?s ?p ?o . FILTER(STRSTARTS(STR(?s), "{BASE}")) }}'
)


class HttpStoreBackend:
    """A seat or commons store served by one ``quipu-server``.

    ``token_file`` holds the store's bearer and is read at each request, so a rotated
    credential takes effect without a restart. ``read_only`` refuses every write before any
    request is made (a seat's view of the commons, or any store opened only to read).
    """

    def __init__(
        self,
        url: str,
        *,
        token_file: Path | None,
        label: str = "store",
        shapes: Path = SHAPES_PATH,
        pin: Callable[[Path], bytes] = shapes_bytes,
        read_only: bool = False,
        timeout: float = 60.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        pin(shapes)  # the pin is checked before the store is touched
        self._shapes = shapes.read_text(encoding="utf-8")
        self._client = httpx.Client(
            base_url=url, timeout=timeout, transport=transport, follow_redirects=False
        )
        self._token_file = token_file
        self.label = label
        self.read_only = read_only

    def __repr__(self) -> str:  # never the URL or the credential
        return f"HttpStoreBackend({self.label!r}, read_only={self.read_only})"

    # --- transport ------------------------------------------------------------------------------

    def _headers(self) -> dict[str, str]:
        if self._token_file is None:
            return {}
        token = self._token_file.read_text(encoding="utf-8").strip()
        if not token:
            raise StoreCredentialRefused(f"{self.label}: the credential file is empty")
        return {"Authorization": f"Bearer {token}"}

    def _send(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        headers = {**self._headers(), **kwargs.pop("headers", {})}
        try:
            return self._client.request(method, path, headers=headers, **kwargs)
        except httpx.HTTPError as exc:
            # httpx errors carry the URL; keep only the kind.
            raise ConnectionError(f"{self.label}: {path} failed ({type(exc).__name__})") from None

    def _body(self, response: httpx.Response, verb: str) -> dict[str, Any]:
        if response.status_code in (401, 403):
            raise StoreCredentialRefused(
                f"{self.label}: {verb} refused the credential ({_reason(response)})"
            )
        if response.status_code != 200:
            raise RuntimeError(f"{self.label}: {verb} answered HTTP {response.status_code}")
        try:
            body = response.json()
        except json.JSONDecodeError:
            raise RuntimeError(f"{self.label}: {verb} answered non-JSON") from None
        if not isinstance(body, dict):
            raise RuntimeError(f"{self.label}: {verb} answered an unexpected shape")
        return body

    # --- SkillBackend ---------------------------------------------------------------------------

    def validate(self, turtle: str) -> None:
        body = self._body(
            self._send("POST", "/validate", json={"data": turtle, "shapes": self._shapes}),
            "validate",
        )
        if body.get("conforms") is not True:
            raise SkillWriteRefused(_violations(self.label, "validate", body))

    def knot(self, turtle: str) -> int:
        if self.read_only:
            raise CommonsReadOnly(f"{self.label} is read-only here")
        request = {"turtle": turtle, "shapes": self._shapes}
        write_id = secrets.token_hex(32)
        try:
            response = self._client.post(
                "/knot",
                json=request,
                headers={**self._headers(), "X-Quipu-Write-Id": write_id},
            )
        except httpx.TimeoutException:
            return self._settle(write_id, request)
        except httpx.TransportError:
            # The request may have reached the server before the connection failed.
            return self._settle(write_id, request)
        code = response.status_code
        if code == 200:
            body = _json_or_none(response)
            if body is not None and body.get("conforms") is True and _is_tx(body.get("tx_id")):
                return int(body["tx_id"])
            if body is not None and body.get("conforms") is False:
                raise SkillWriteRefused(_violations(self.label, "knot", body))
            return self._settle(write_id, request)
        if code in (401, 403):
            raise StoreCredentialRefused(
                f"{self.label}: knot refused the credential ({_reason(response)})"
            )
        if code in (400, 409, 422):
            body = _json_or_none(response) or {}
            raise SkillWriteRefused(_violations(self.label, "knot", body, code))
        if code == 503 and (_json_or_none(response) or {}).get("write_started") is False:
            raise WriteNotStarted(f"{self.label}: the server did not admit the write")
        return self._settle(write_id, request)

    def triples(self, tx: int | None = None) -> list[Triple]:
        if tx == 0:
            return []
        query: dict[str, Any] = {"query": _SELECT, "verbose": True}
        if tx is not None:
            query["tx"] = tx
        body = self._body(self._send("POST", "/query", json=query), "query")
        if body.get("truncated"):
            raise TruncatedRead(f"{self.label}: the read was truncated by the server")
        out: list[Triple] = []
        for row in body.get("rows") or []:
            try:
                s, p, v, i = row["s"], row["p"], row["v"], row["i"]
            except (KeyError, TypeError):
                raise RuntimeError(f"{self.label}: query returned an unexpected row") from None
            out.append((str(s), str(p), str(v), i is True or i == "true"))
        return out

    def head(self) -> int:
        body = self._body(self._send("GET", "/watermark"), "watermark")
        tx = body.get("watermark_tx")
        if not _is_tx(tx, allow_zero=True):
            raise RuntimeError(f"{self.label}: watermark answered no transaction")
        return int(tx)

    # --- uncertain writes -----------------------------------------------------------------------

    def reconcile(self, write_id: str, turtle: str) -> int | None:
        """Read back an earlier write: its transaction, ``None`` if it never started.

        Raises :class:`WriteOutcomeUnknown` while the server cannot say. The request body must
        be the one originally sent, so the server can match it to the write id.
        """
        try:
            return self._settle(write_id, {"turtle": turtle, "shapes": self._shapes})
        except WriteNotStarted:
            return None

    def _settle(self, write_id: str, request: dict[str, Any]) -> int:
        try:
            response = self._send(
                "POST", "/knot/status", json={"write_id": write_id, "request": request}
            )
            body = self._body(response, "knot status")
        except (ConnectionError, RuntimeError):
            raise WriteOutcomeUnknown(self.label, write_id, "unreadable") from None
        state = str(body.get("state") or "unknown")
        receipt = body.get("receipt") or {}
        if state in ("finished", "committed") and isinstance(receipt, dict):
            if receipt.get("conforms") is False:
                raise SkillWriteRefused(_violations(self.label, "knot", receipt))
            tx = receipt.get("tx_id") or (body.get("commit") or {}).get("tx_id")
            if _is_tx(tx):
                return int(tx)
        if state == "not_started":
            raise WriteNotStarted(f"{self.label}: the write never started")
        raise WriteOutcomeUnknown(self.label, write_id, state)


# --- the registry the orchestrator holds ---------------------------------------------------------


@dataclass(frozen=True)
class _Store:
    url: str
    token_file: Path


class StoreRegistry:
    """Seat identity → its own store, and the commons, from an orchestrator-only file.

    The file is JSON::

        {"seats": {"<identity>": {"url": "http://...", "token_file": "/path"}},
         "commons": {"url": "http://...", "token_file": "/path"}}

    ``token_file`` paths must exist and must not be readable by group or others. The commons
    entry's credential is the promotion step's, used only to publish at game end.
    """

    def __init__(self, seats: dict[str, _Store], commons: _Store) -> None:
        self._seats = seats
        self._commons = commons

    @classmethod
    def load(cls, path: Path) -> StoreRegistry:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or not isinstance(raw.get("seats"), dict):
            raise ValueError("store registry: expected an object with a 'seats' object")
        seats = {str(k): _entry(f"seat {k}", v) for k, v in raw["seats"].items()}
        commons = _entry("commons", raw.get("commons"))
        urls = [s.url for s in seats.values()] + [commons.url]
        files = [s.token_file for s in seats.values()] + [commons.token_file]
        if len(set(urls)) != len(urls) or len(set(files)) != len(files):
            raise ValueError("store registry: every store needs its own URL and credential")
        return cls(seats, commons)

    @property
    def identities(self) -> tuple[str, ...]:
        return tuple(sorted(self._seats))

    def open_book(self, identity: str) -> HttpStoreBackend:
        """The identity's own store. An identity the registry does not name is refused."""
        store = self._seats.get(identity)
        if store is None:
            raise PermissionError(f"no store is registered for seat identity {identity!r}")
        return HttpStoreBackend(store.url, token_file=store.token_file, label=f"seat {identity}")

    def commons(self) -> HttpStoreBackend:
        return HttpStoreBackend(
            self._commons.url, token_file=self._commons.token_file, label="commons"
        )


def http_library(registry: Path | StoreRegistry, **kwargs: Any) -> SkillLibrary:
    """A :class:`SkillLibrary` whose books and commons live on their own servers."""
    reg = registry if isinstance(registry, StoreRegistry) else StoreRegistry.load(registry)
    open_book: Callable[[str], SkillBackend] = reg.open_book
    return SkillLibrary(open_book, reg.commons(), **kwargs)


# --- helpers ------------------------------------------------------------------------------------


def _entry(name: str, value: Any) -> _Store:
    if not isinstance(value, dict):
        raise ValueError(f"store registry: {name} needs 'url' and 'token_file'")
    url, token = value.get("url"), value.get("token_file")
    if not isinstance(url, str) or not url.startswith(("http://", "https://")):
        raise ValueError(f"store registry: {name} url must be http(s)")
    if not isinstance(token, str) or not token:
        raise ValueError(f"store registry: {name} needs a token_file")
    path = Path(token)
    try:
        mode = os.stat(path).st_mode
    except OSError:
        raise ValueError(f"store registry: {name} token_file is missing") from None
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise ValueError(f"store registry: {name} token_file must not be group/other readable")
    return _Store(url, path)


def _is_tx(value: Any, *, allow_zero: bool = False) -> TypeGuard[int]:
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and (value >= 0 if allow_zero else value > 0)
    )


def _json_or_none(response: httpx.Response) -> dict[str, Any] | None:
    try:
        body = response.json()
    except json.JSONDecodeError:
        return None
    return body if isinstance(body, dict) else None


def _reason(response: httpx.Response) -> str:
    body = _json_or_none(response) or {}
    return str(body.get("reason") or body.get("reason_code") or f"HTTP {response.status_code}")


def _violations(label: str, verb: str, body: dict[str, Any], code: int | None = None) -> str:
    issues = body.get("issues") or body.get("violations") or []
    lines: list[str] = []
    if isinstance(issues, list):
        for issue in issues[:8]:
            if isinstance(issue, dict):
                lines.append(str(issue.get("message") or issue.get("component") or issue))
            else:
                lines.append(str(issue))
    detail = "; ".join(lines) or str(body.get("reason_code") or body.get("error") or "")
    status = f" (HTTP {code})" if code else ""
    return f"{label}: {verb} refused{status}: {detail or 'no detail'}"
