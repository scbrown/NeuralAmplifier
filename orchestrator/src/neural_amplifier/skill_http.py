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

Each server must require its own bearer for reads as well as writes: Quipu >= 0.19.11,
with ``read_auth = "bearer"`` under ``[quipu.server]``. The orchestrator also routes each
seat only to its own store; seats never receive store credentials.
``tests/test_skill_http.py`` requires the server-side read boundary in its leak probe.

Writes are never retried blindly. Each ``knot`` carries a fresh ``X-Quipu-Write-Id``; when the
answer is lost (a timeout, a dropped connection, a 5xx), the outcome is read back through
``POST /knot/status`` before anything else happens. A write the server finished returns its
transaction; one it never started raises :class:`WriteNotStarted` (safe to send again as a new
write); anything else raises :class:`WriteOutcomeUnknown` and is left for :meth:`reconcile`.

Errors name the store by its registry label, never by URL, and never include a credential.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import stat
import threading
from collections.abc import AsyncIterator, Callable
from contextvars import ContextVar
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
    _parse_turtle,
)
from .skill_shapes import SHAPES_PATH, shapes_bytes

__all__ = [
    "COMMITTED_TX_UNKNOWN",
    "HttpStoreBackend",
    "StoreCredentialRefused",
    "StoreRegistry",
    "TruncatedRead",
    "WriteNotStarted",
    "WriteOutcomeUnknown",
    "http_library",
]

# Fact read-back proves commitment but cannot recover the original transaction id.
COMMITTED_TX_UNKNOWN = 0
_log = logging.getLogger(__name__)


class StoreCredentialRefused(PermissionError):
    """The store refused the request's credential (HTTP 401 or 403)."""


class WriteNotStarted(RuntimeError):
    """The server proved the write never started; it may be sent again as a new write."""


class WriteOutcomeUnknown(RuntimeError):
    """The write's outcome could not be read back. Do not resend it; :meth:`reconcile` it."""

    def __init__(self, label: str, write_id: str, state: str, turtle: str) -> None:
        self.report = {
            "store": label,
            "content_hash": hashlib.sha256(turtle.encode("utf-8")).hexdigest(),
            "write_id": write_id,
            "status": "held for reconcile",
        }
        super().__init__(json.dumps(self.report, sort_keys=True))
        self.write_id = write_id
        self.state = state


class TruncatedRead(RuntimeError):
    """The server capped a read; a partial book must never be taken for the whole book."""


_SELECT = (
    "SELECT ?s ?p (STR(?o) AS ?v) (isIRI(?o) AS ?i) "
    f'WHERE {{ ?s ?p ?o . FILTER(STRSTARTS(STR(?s), "{BASE}")) }}'
)


_private_request: ContextVar[bool] = ContextVar("skill_store_request", default=False)


class _PrivateRequestFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return not _private_request.get()


# httpx logs full request URLs at INFO. Other clients keep their normal logging.
for _logger_name in (
    "httpx",
    "httpcore.connection",
    "httpcore.http11",
    "httpcore.http2",
    "httpcore.proxy",
    "httpcore.socks",
):
    logging.getLogger(_logger_name).addFilter(_PrivateRequestFilter())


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
        self._write_lock = threading.RLock()
        self._held: tuple[str, str, WriteOutcomeUnknown] | None = None

    def __repr__(self) -> str:  # never the URL or the credential
        return f"HttpStoreBackend({self.label!r}, read_only={self.read_only})"

    # --- transport ------------------------------------------------------------------------------

    def _headers(self) -> dict[str, str]:
        if self._token_file is None:
            return {}
        try:
            token = self._token_file.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            raise StoreCredentialRefused(f"{self.label}: credential file is unreadable") from None
        if not token:
            raise StoreCredentialRefused(f"{self.label}: the credential file is empty")
        return {"Authorization": f"Bearer {token}"}

    def _send(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        headers = {**self._headers(), **kwargs.pop("headers", {})}
        private = _private_request.set(True)
        try:
            return self._client.request(method, path, headers=headers, **kwargs)
        except httpx.HTTPError as exc:
            # httpx errors carry the URL; keep only the kind.
            raise ConnectionError(f"{self.label}: {path} failed ({type(exc).__name__})") from None
        finally:
            _private_request.reset(private)

    def _body(self, response: httpx.Response, verb: str) -> dict[str, Any]:
        if response.status_code in (401, 403):
            raise StoreCredentialRefused(
                f"{self.label}: {verb} refused the credential (HTTP {response.status_code})"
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
        with self._write_lock:
            if self._held is not None:
                raise self._held[2]
            try:
                return self._knot_once(turtle)
            except WriteOutcomeUnknown as exc:
                self._held = (exc.write_id, turtle, exc)
                _log.warning(
                    "%s: holding uncertain write %s for reconcile", self.label, exc.write_id
                )
                raise

    def _knot_once(self, turtle: str) -> int:
        if self.read_only:
            raise CommonsReadOnly(f"{self.label} is read-only here")
        request = {"turtle": turtle, "shapes": self._shapes}
        write_id = secrets.token_hex(32)
        try:
            response = self._send(
                "POST",
                "/knot",
                json=request,
                headers={**self._headers(), "X-Quipu-Write-Id": write_id},
            )
        except ConnectionError:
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
            raise StoreCredentialRefused(f"{self.label}: knot refused the credential (HTTP {code})")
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

        An unknown receipt is checked against every original fact at head. A complete match
        returns :data:`COMMITTED_TX_UNKNOWN`; absence is still unknown, never permission to
        resend. The body must be the one originally sent. Reload a book at head after settling.
        """
        with self._write_lock:
            if self._held is not None and (write_id, turtle) != self._held[:2]:
                raise ValueError(f"{self.label}: reconcile must match the held write")
            try:
                result = self._settle(write_id, {"turtle": turtle, "shapes": self._shapes})
            except WriteNotStarted:
                result = None
            except WriteOutcomeUnknown as exc:
                self._held = (write_id, turtle, exc)
                if exc.state != "unknown" or not self._facts_present(turtle):
                    raise
                result = COMMITTED_TX_UNKNOWN
                _log.info(
                    "%s: write %s committed by fact read-back; transaction unknown",
                    self.label,
                    write_id,
                )
            self._held = None
            return result

    @property
    def held_write(self) -> tuple[str, str] | None:
        """Original id and Turtle for operator reconciliation; never resend this write.

        This is process-local. Retain it privately before restarting the orchestrator.
        """
        with self._write_lock:
            return self._held[:2] if self._held is not None else None

    def _facts_present(self, turtle: str) -> bool:
        """Prove every original fact at head, including exact version/hash and state.

        A version alone cannot prove a later state update or publication committed.
        Absence, truncation or an unreadable response cannot prove non-commitment.
        """
        try:
            facts = _parse_turtle(turtle)
            if not facts:
                return False
            lines = []
            datatypes = {"int": "integer", "dec": "decimal", "bool": "boolean"}
            for s, p, value, kind in facts:
                obj = f"<{value}>" if kind == "iri" else json.dumps(value)
                if kind in datatypes:
                    obj += f"^^<http://www.w3.org/2001/XMLSchema#{datatypes[kind]}>"
                lines.append(f"<{s}> <{p}> {obj} .")
            body = self._body(
                self._send(
                    "POST",
                    "/query",
                    json={
                        "query": "ASK { " + " ".join(lines) + " }",
                        "verbose": True,
                    },
                ),
                "fact read-back",
            )
            return body.get("result") is True and not body.get("truncated")
        except StoreCredentialRefused:
            raise
        except (ConnectionError, RuntimeError, ValueError):
            return False

    def _settle(self, write_id: str, request: dict[str, Any]) -> int:
        try:
            response = self._send(
                "POST", "/knot/status", json={"write_id": write_id, "request": request}
            )
            body = self._body(response, "knot status")
        except (ConnectionError, RuntimeError):
            raise WriteOutcomeUnknown(
                self.label, write_id, "unreadable", request["turtle"]
            ) from None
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
        raise WriteOutcomeUnknown(self.label, write_id, state, request["turtle"])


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
        try:
            raw = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, UnicodeError):
            raise ValueError("store registry: file is unreadable") from None
        except json.JSONDecodeError:
            raise ValueError("store registry: invalid JSON") from None
        if not isinstance(raw, dict) or not isinstance(raw.get("seats"), dict):
            raise ValueError("store registry: expected an object with a 'seats' object")
        if any("#" in k for k in raw["seats"]):
            raise ValueError("store registry: one seat per principal is required; aliases refused")
        seats = {str(k): _entry("seat", v) for k, v in raw["seats"].items()}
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
        if "#" in identity:
            raise PermissionError(
                "store registry: one seat per principal is required; aliases refused"
            )
        store = self._seats.get(identity)
        if store is None:
            raise PermissionError(f"no store is registered for seat identity {identity!r}")
        return HttpStoreBackend(store.url, token_file=store.token_file, label=f"seat {identity}")

    async def change_lines(self, identity: str, since: str) -> AsyncIterator[str]:
        """Read the change feed without exposing credentials or upstream error bodies."""
        store = self._seats[identity]
        private = _private_request.set(True)
        try:
            token = store.token_file.read_text(encoding="utf-8").strip()
            if not token:
                raise StoreCredentialRefused("credential_unavailable")
            async with (
                httpx.AsyncClient(timeout=httpx.Timeout(40, connect=5)) as client,
                client.stream(
                    "GET",
                    store.url + "/changes/stream",
                    params={"since": since},
                    headers={"Authorization": f"Bearer {token}"},
                ) as response,
            ):
                if response.status_code != 200:
                    raise ConnectionError("upstream_http_" + str(response.status_code))
                if "text/event-stream" not in response.headers.get("content-type", ""):
                    raise ConnectionError("invalid_content_type")
                yield ": connected"
                async for line in response.aiter_lines():
                    for secret in (token, json.dumps(token, ensure_ascii=True)[1:-1], store.url):
                        line = line.replace(secret, "[redacted]")
                    yield line
        except (OSError, UnicodeError):
            raise StoreCredentialRefused("credential_unavailable") from None
        finally:
            _private_request.reset(private)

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
    try:
        parsed_url = httpx.URL(url)
        if not parsed_url.host or parsed_url.userinfo or parsed_url.query or parsed_url.fragment:
            raise ValueError
    except (httpx.InvalidURL, ValueError):
        raise ValueError(f"store registry: {name} url must be a plain http(s) endpoint") from None
    path = Path(token)
    try:
        mode = os.stat(path).st_mode
    except OSError:
        raise ValueError(f"store registry: {name} token_file is missing") from None
    if not stat.S_ISREG(mode):
        raise ValueError(f"store registry: {name} token_file must be a regular file")
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise ValueError(f"store registry: {name} token_file must not be group/other readable")
    try:
        token_text = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        raise ValueError(f"store registry: {name} token_file is unreadable") from None
    if not token_text:
        raise ValueError(f"store registry: {name} token_file is empty")
    return _Store(str(parsed_url).rstrip("/"), path.resolve())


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
