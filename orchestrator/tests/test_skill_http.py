"""Seat books and the commons on their own quipu-server processes: isolation and failure modes.

Two seat stores and a commons, each on its own loopback server with its own bearer. The
``http`` lane of test_skill_quipu.py runs the whole skill-store suite against one such server;
this file covers what only several servers, or a misbehaving one, can show.
"""

from __future__ import annotations

import hashlib
import json
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import httpx
import pytest

from neural_amplifier.skill_http import (
    COMMITTED_TX_UNKNOWN,
    HttpStoreBackend,
    StoreCredentialRefused,
    StoreRegistry,
    TruncatedRead,
    WriteNotStarted,
    WriteOutcomeUnknown,
    http_library,
)
from neural_amplifier.skill_quipu import (
    CommonsReadOnly,
    FakeBackend,
    QuipuSkillStore,
    SkillLibrary,
    SkillWriteRefused,
    _parse_turtle,
)

sys.path.insert(0, str(Path(__file__).parent))
import quipu_servers  # noqa: E402

CODE = 'def on_decision(view):\n    return choose(view["action_space"][0]["id"], "first")\n'
TRIPLE = '<http://neuralamplifier.local/t/a> <http://neuralamplifier.local/t/p> "x" .'

needs_server = pytest.mark.skipif(not quipu_servers.HAVE_SERVER, reason="no quipu-server")


# --- a two-seat + commons fixture on real servers ------------------------------------------------


@pytest.fixture
def stores(tmp_path: Path) -> Iterator[dict[str, quipu_servers.Server]]:
    if not quipu_servers.HAVE_SERVER:
        pytest.skip("no quipu-server")
    started = {
        name: quipu_servers.start(tmp_path / name) for name in ("alpha", "beta", "gamma", "commons")
    }
    yield started
    for server in started.values():
        server.stop()


@pytest.fixture
def registry(stores: dict[str, quipu_servers.Server], tmp_path: Path) -> Path:
    path = tmp_path / "stores.json"
    entry: Callable[[str], dict[str, str]] = lambda n: {  # noqa: E731
        "url": stores[n].url,
        "token_file": str(stores[n].token_file),
    }
    path.write_text(
        json.dumps(
            {
                "seats": {"alpha": entry("alpha"), "beta": entry("beta"), "gamma": entry("gamma")},
                "commons": entry("commons"),
            }
        )
    )
    return path


def cross(stores: dict[str, quipu_servers.Server], target: str, holder: str) -> HttpStoreBackend:
    """``target``'s server, carrying ``holder``'s credential."""
    return HttpStoreBackend(stores[target].url, token_file=stores[holder].token_file, label=target)


@needs_server
def test_each_seat_reads_and_writes_its_own_book(registry: Path) -> None:
    library = http_library(registry)
    for seat in ("alpha", "beta"):
        library.book(seat).save(f"{seat}_skill", f"{seat}'s skill", CODE)
    fresh = http_library(registry)  # a later game: a new orchestrator, the same identities
    assert [s.name for s in fresh.book("alpha").eligible(("candidate",))] == ["alpha_skill"]
    assert [s.name for s in fresh.book("beta").eligible(("candidate",))] == ["beta_skill"]


@needs_server
@pytest.mark.parametrize(("target", "holder"), [("alpha", "beta"), ("beta", "alpha")])
def test_a_seat_credential_cannot_write_a_sibling_book(
    stores: dict[str, quipu_servers.Server], target: str, holder: str
) -> None:
    backend = cross(stores, target, holder)
    owner = cross(stores, target, target)
    before = owner.head()
    with pytest.raises(StoreCredentialRefused):
        backend.knot(TRIPLE)
    assert owner.head() == before


@needs_server
@pytest.mark.parametrize("seat", ["alpha", "beta"])
def test_a_seat_credential_cannot_write_the_commons(
    stores: dict[str, quipu_servers.Server], seat: str
) -> None:
    backend = cross(stores, "commons", seat)
    with pytest.raises(StoreCredentialRefused):
        backend.knot(TRIPLE)
    assert cross(stores, "commons", "commons").head() == 0


@needs_server
def test_no_credential_writes_nothing(stores: dict[str, quipu_servers.Server]) -> None:
    for name in stores:
        anonymous = HttpStoreBackend(stores[name].url, token_file=None, label=name)
        with pytest.raises(StoreCredentialRefused):
            anonymous.knot(TRIPLE)
        assert cross(stores, name, name).head() == 0


@needs_server
def test_the_commons_is_read_only_to_seats_and_written_only_by_publication(registry: Path) -> None:
    library = http_library(registry)
    library.start_game("g1", ["alpha"])
    library.seat("alpha", "g1").save("shared", "a skill to publish", CODE)
    with pytest.raises(CommonsReadOnly):
        library.commons("g1").save("x", "y", CODE)
    library.close_game("g1")
    assert [s.name for s in library.publish_at_game_end("alpha", "g1")] == ["shared"]
    library.start_game("g2", ["beta"])
    assert "shared" in {e.skill.name for e in library.commons("g2").entries()}


@needs_server
def test_an_unregistered_identity_is_refused_without_a_fallback(registry: Path) -> None:
    library = http_library(registry)
    with pytest.raises(PermissionError, match="no store is registered"):
        library.book("unregistered")


@needs_server
def test_a_read_only_view_refuses_before_any_request(
    stores: dict[str, quipu_servers.Server],
) -> None:
    view = HttpStoreBackend(stores["commons"].url, token_file=None, read_only=True, label="commons")
    with pytest.raises(CommonsReadOnly):
        view.knot(TRIPLE)


# --- the leak probe ------------------------------------------------------------------------------


@needs_server
@pytest.mark.parametrize(
    ("target", "sibling"),
    [("alpha", "beta"), ("beta", "alpha"), ("commons", "alpha"), ("commons", "beta")],
)
@pytest.mark.parametrize("holder", [None, "sibling"])
def test_leak_probe_a_seat_book_refuses_reads_without_its_own_credential(
    stores: dict[str, quipu_servers.Server], target: str, sibling: str, holder: str | None
) -> None:
    owner = cross(stores, target, target)
    tx = owner.knot(TRIPLE)
    token = None if holder is None else stores[sibling].token_file
    reader = HttpStoreBackend(stores[target].url, token_file=token, label=target)
    with pytest.raises(StoreCredentialRefused):
        reader.triples()
    with pytest.raises(StoreCredentialRefused):
        reader.triples(tx=tx)
    with pytest.raises(StoreCredentialRefused):
        reader.head()


# --- the registry --------------------------------------------------------------------------------


def _token(tmp_path: Path, name: str, mode: int = 0o600) -> str:
    path = tmp_path / name
    path.write_text("t\n")
    path.chmod(mode)
    return str(path)


def test_registry_refuses_a_credential_others_can_read(tmp_path: Path) -> None:
    raw = {
        "seats": {
            "alpha": {"url": "http://127.0.0.1:1", "token_file": _token(tmp_path, "a", 0o644)}
        },
        "commons": {"url": "http://127.0.0.1:2", "token_file": _token(tmp_path, "c")},
    }
    (tmp_path / "r.json").write_text(json.dumps(raw))
    with pytest.raises(ValueError, match="group/other readable"):
        StoreRegistry.load(tmp_path / "r.json")


def test_registry_refuses_two_identities_on_one_store(tmp_path: Path) -> None:
    raw = {
        "seats": {
            "alpha": {"url": "http://127.0.0.1:1", "token_file": _token(tmp_path, "a")},
            "beta": {"url": "http://127.0.0.1:1", "token_file": _token(tmp_path, "b")},
        },
        "commons": {"url": "http://127.0.0.1:2", "token_file": _token(tmp_path, "c")},
    }
    (tmp_path / "r.json").write_text(json.dumps(raw))
    with pytest.raises(ValueError, match="its own URL and credential"):
        StoreRegistry.load(tmp_path / "r.json")


# --- uncertain and refused writes, against a scripted server ------------------------------------


def scripted(
    tmp_path: Path, answers: dict[str, list[httpx.Response | Exception]]
) -> tuple[HttpStoreBackend, list[str]]:
    calls: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        answer = answers[request.url.path].pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    token = tmp_path / "tok"
    token.write_text("secret-token-value\n")
    backend = HttpStoreBackend(
        "http://seat-store.invalid:4242",
        token_file=token,
        label="seat alpha",
        transport=httpx.MockTransport(handle),
    )
    return backend, calls


def test_a_lost_answer_is_read_back_and_never_resent(tmp_path: Path) -> None:
    finished = {"state": "finished", "receipt": {"conforms": True, "tx_id": 7}}
    backend, calls = scripted(
        tmp_path,
        {
            "/knot": [httpx.ReadTimeout("lost")],
            "/knot/status": [httpx.Response(200, json=finished)],
        },
    )
    assert backend.knot(TRIPLE) == 7
    assert calls == ["/knot", "/knot/status"]


def test_a_write_that_never_started_says_so(tmp_path: Path) -> None:
    backend, calls = scripted(
        tmp_path,
        {
            "/knot": [httpx.Response(502)],
            "/knot/status": [httpx.Response(200, json={"state": "not_started"})],
        },
    )
    with pytest.raises(WriteNotStarted):
        backend.knot(TRIPLE)
    assert calls.count("/knot") == 1


@pytest.mark.parametrize("state", ["running", "unknown"])
def test_an_unknown_outcome_is_left_for_reconcile(tmp_path: Path, state: str) -> None:
    backend, calls = scripted(
        tmp_path,
        {
            "/knot": [httpx.ConnectError("reset")],
            "/knot/status": [
                httpx.Response(200, json={"state": state}),
                httpx.Response(
                    200, json={"state": "finished", "receipt": {"conforms": True, "tx_id": 9}}
                ),
            ],
        },
    )
    with pytest.raises(WriteOutcomeUnknown) as unknown:
        backend.knot(TRIPLE)
    assert calls.count("/knot") == 1
    assert backend.reconcile(unknown.value.write_id, TRIPLE) == 9
    assert calls.count("/knot") == 1


@pytest.mark.parametrize("present", [True, False])
def test_unknown_receipt_reads_facts_without_resending(
    tmp_path: Path,
    present: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO")
    backend, calls = scripted(
        tmp_path,
        {
            "/knot": [httpx.ReadError("reset")],
            "/knot/status": [httpx.Response(200, json={"state": "unknown"}) for _ in range(2)],
            "/query": [httpx.Response(200, json={"result": present})],
        },
    )
    with pytest.raises(WriteOutcomeUnknown) as unknown:
        backend.knot(TRIPLE)
    with pytest.raises(WriteOutcomeUnknown):
        backend.knot(TRIPLE)
    assert backend.held_write == (unknown.value.write_id, TRIPLE)
    if present:
        assert backend.reconcile(unknown.value.write_id, TRIPLE) == COMMITTED_TX_UNKNOWN
        assert backend.held_write is None
        assert "committed by fact read-back" in caplog.text
    else:
        with pytest.raises(WriteOutcomeUnknown):
            backend.reconcile(unknown.value.write_id, TRIPLE)
        assert backend.held_write is not None
    assert calls.count("/knot") == 1


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(200, json={"result": False}),
        httpx.Response(200, json={"result": True, "truncated": True}),
        httpx.Response(200, json={"error": "unsupported query"}),
        httpx.Response(500),
        httpx.ReadError("unreadable"),
    ],
)
def test_fact_read_failure_or_absence_keeps_the_write_held(
    tmp_path: Path,
    answer: httpx.Response | Exception,
) -> None:
    backend, calls = scripted(
        tmp_path,
        {
            "/knot/status": [httpx.Response(200, json={"state": "unknown"})],
            "/query": [answer],
        },
    )
    with pytest.raises(WriteOutcomeUnknown):
        backend.reconcile("retained-id", TRIPLE)
    with pytest.raises(WriteOutcomeUnknown):
        backend.knot(TRIPLE)
    assert backend.held_write == ("retained-id", TRIPLE)
    assert "/knot" not in calls


def test_not_started_releases_hold_but_only_a_new_call_writes(tmp_path: Path) -> None:
    backend, calls = scripted(
        tmp_path,
        {
            "/knot": [
                httpx.ReadError("reset"),
                httpx.Response(200, json={"conforms": True, "tx_id": 2}),
            ],
            "/knot/status": [
                httpx.Response(200, json={"state": s}) for s in ("unknown", "not_started")
            ],
        },
    )
    with pytest.raises(WriteOutcomeUnknown) as unknown:
        backend.knot(TRIPLE)
    with pytest.raises(ValueError, match="match the held write"):
        backend.reconcile(unknown.value.write_id, TRIPLE + TRIPLE)
    assert backend.reconcile(unknown.value.write_id, TRIPLE) is None
    assert calls.count("/knot") == 1
    assert backend.held_write is None
    assert backend.knot(TRIPLE) == 2


@needs_server
@pytest.mark.parametrize("caller", ["book", "publication"])
def test_caller_holds_write_across_real_server_restart(
    tmp_path: Path,
    caller: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Commit, restart before delivering the answer, then reconcile durable facts."""
    root = tmp_path / "restart"
    server = quipu_servers.start(root)
    writes = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal server, writes
        response = httpx.request(
            request.method,
            server.url + request.url.path,
            content=request.content,
            headers=dict(request.headers),
        )
        if request.url.path == "/knot":
            writes += 1
            assert response.status_code == 200, response.text
            server.stop()
            server = quipu_servers.start(root)
            raise httpx.ReadError("answer lost across restart")
        return response

    backend = HttpStoreBackend(
        "http://disposable.invalid",
        token_file=server.token_file,
        transport=httpx.MockTransport(handle),
    )
    try:
        if caller == "book":
            book = QuipuSkillStore(backend)
            write = lambda: book.save("kept", "durable version", CODE)  # noqa: E731
        else:
            library = SkillLibrary(lambda _: FakeBackend(), backend)
            library.start_game("g", ["alpha"])
            library.book("alpha").save("kept", "durable publication", CODE)
            library.close_game("g")
            write = lambda: library.publish_at_game_end("alpha", "g")  # noqa: E731
        with pytest.raises(WriteOutcomeUnknown) as unknown:
            write()
        assert unknown.value.state == "unknown"
        assert backend.held_write is not None
        write_id, turtle = backend.held_write
        assert "contentHash" in turtle
        if caller == "book":
            with pytest.raises(WriteOutcomeUnknown):
                write()
        else:
            # Even a different publication cannot bypass the held commons write.
            library.start_game("next", ["alpha"])
            library.book("alpha").save("another", "new content", CODE)
            library.close_game("next")
            with pytest.raises(WriteOutcomeUnknown):
                library.publish_at_game_end("alpha", "next")
        caplog.set_level("INFO")
        assert backend.reconcile(write_id, turtle) == COMMITTED_TX_UNKNOWN
        assert "committed by fact read-back" in caplog.text
        assert writes == 1
        digest = next(v for _, p, v, _ in _parse_turtle(turtle) if p.endswith("contentHash"))
        assert not backend._facts_present(turtle.replace(digest, "0" * 64))
        assert not backend._facts_present(turtle.replace('"candidate"', '"verified"'))
        # An existing version/hash cannot prove that an additional state committed.
        incomplete = turtle + TRIPLE
        with pytest.raises(WriteOutcomeUnknown):
            backend.reconcile("other-retained-id", incomplete)
        assert backend.held_write == ("other-retained-id", incomplete)
        if caller == "book":
            assert QuipuSkillStore(backend).get("kept") is not None
        else:
            assert library.publish_at_game_end("alpha", "g") == []
            assert writes == 1
    finally:
        server.stop()


def test_a_shape_refusal_reported_with_http_200_is_still_a_refusal(tmp_path: Path) -> None:
    refused = {"conforms": False, "issues": [{"message": "na:hash must match the code"}]}
    backend, _ = scripted(tmp_path, {"/knot": [httpx.Response(200, json=refused)]})
    with pytest.raises(SkillWriteRefused, match="na:hash"):
        backend.knot(TRIPLE)


def test_a_truncated_read_is_refused(tmp_path: Path) -> None:
    capped = {"variables": ["s", "p", "v", "i"], "rows": [], "truncated": True}
    backend, _ = scripted(tmp_path, {"/query": [httpx.Response(200, json=capped)]})
    with pytest.raises(TruncatedRead):
        backend.triples()


def test_errors_name_the_store_never_its_url_or_credential(tmp_path: Path) -> None:
    denied = httpx.Response(401, json={"reason": "missing_or_invalid_bearer_token"})
    backend, _ = scripted(
        tmp_path,
        {"/knot": [denied], "/watermark": [httpx.ConnectError("refused by seat-store.invalid")]},
    )
    messages = []
    for call in (lambda: backend.knot(TRIPLE), backend.head):
        with pytest.raises(Exception) as err:  # noqa: PT011
            call()
        messages.append(f"{err.value} {err.value!r} {err.value.__cause__!r}")
    messages.append(repr(backend))
    for message in messages:
        assert "seat-store.invalid" not in message and "4242" not in message
        assert "secret-token-value" not in message
    assert "seat alpha" in messages[0]


def test_book_store_survives_a_new_backend_instance(tmp_path: Path) -> None:
    if not quipu_servers.HAVE_SERVER:
        pytest.skip("no quipu-server")
    server = quipu_servers.start(tmp_path / "s")
    try:
        first = QuipuSkillStore(HttpStoreBackend(server.url, token_file=server.token_file))
        first.save("kept", "kept across instances", CODE)
        again = QuipuSkillStore(HttpStoreBackend(server.url, token_file=server.token_file))
        assert again.get("kept") is not None
    finally:
        server.stop()


@needs_server
def test_owner_reads_head_and_pinned_transaction(stores: dict[str, quipu_servers.Server]) -> None:
    for name in stores:
        owner = cross(stores, name, name)
        first = owner.knot(TRIPLE)
        second = owner.knot(TRIPLE.replace('"x"', '"y"'))
        print(f"{name}: owner head tx={second}; pinned tx={first}")
        assert owner.head() == second > first
        assert {t[2] for t in owner.triples(first)} == {"x"}
        assert {t[2] for t in owner.triples()} == {"x", "y"}


@needs_server
@pytest.mark.parametrize("name", ["alpha", "beta", "commons"])
def test_all_backend_read_routes_refuse_anonymous_access(
    stores: dict[str, quipu_servers.Server], name: str
) -> None:
    server = stores[name]
    owner = cross(stores, name, name)
    tx = owner.knot(TRIPLE)
    routes = [
        ("GET", "/watermark", None),
        ("POST", "/query", {"query": "SELECT ?s ?p ?o WHERE { ?s ?p ?o }"}),
        ("POST", "/query", {"query": "SELECT ?s ?p ?o WHERE { ?s ?p ?o }", "tx": tx}),
        ("POST", "/knot/status", {"write_id": "probe", "request": {"turtle": TRIPLE}}),
    ]
    for method, path, body in routes:
        response = httpx.request(method, server.url + path, json=body)
        assert response.status_code in (401, 403), path


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("route", ["/query", "/watermark", "/knot/status"])
def test_read_refusals_are_typed_and_redacted(tmp_path: Path, status: int, route: str) -> None:
    backend, _ = scripted(
        tmp_path,
        {
            route: [
                httpx.Response(
                    status, json={"reason": "secret-token-value at http://seat-store.invalid:4242"}
                )
            ]
        },
    )
    call = {
        "/query": backend.triples,
        "/watermark": backend.head,
        "/knot/status": lambda: backend.reconcile("probe", TRIPLE),
    }[route]
    with pytest.raises(StoreCredentialRefused) as err:
        call()
    message = f"{err.value} {err.value!r} {err.value.__cause__!r}"
    assert "seat alpha" in message
    assert "secret-token-value" not in message
    assert "seat-store.invalid" not in message


@pytest.mark.parametrize("version", ["quipu-server 0.19.10", "unknown"])
def test_server_helper_refuses_unsupported_versions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: str
) -> None:
    monkeypatch.setattr(
        quipu_servers.subprocess, "run", lambda *a, **kw: type("Result", (), {"stdout": version})()
    )
    with pytest.raises(RuntimeError, match=">= 0.19.11"):
        quipu_servers.start(tmp_path / "old")
    assert not (tmp_path / "old").exists()


@needs_server
def test_owner_write_and_readback_unchanged_with_bearer_reads(tmp_path: Path) -> None:
    results = []
    for enabled in (False, True):
        server = quipu_servers.start(tmp_path / str(enabled), bearer_reads=enabled)
        try:
            owner = HttpStoreBackend(server.url, token_file=server.token_file)
            tx = owner.knot(TRIPLE)
            rows = owner.triples(tx)
            assert tx > 0
            assert rows == [
                ("http://neuralamplifier.local/t/a", "http://neuralamplifier.local/t/p", "x", False)
            ]
            results.append(rows)
            print(f"bearer_reads={enabled}: owner write tx={tx}, read-back PASS")
        finally:
            server.stop()
    assert results[0] == results[1]


@needs_server
def test_seated_service_http_registry_acceptance(
    registry: Path,
    stores: dict[str, quipu_servers.Server],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from fastapi.testclient import TestClient

    from neural_amplifier.brain import ScriptedBrain
    from neural_amplifier.config import Seat
    from neural_amplifier.seats import SEAT_HEADER, SeatRouter
    from neural_amplifier.service import create_app
    from neural_amplifier.skills import SkillBrain, SkillStore

    monkeypatch.setenv("NA_SKILL_REGISTRY", str(registry))
    monkeypatch.setenv("NA_RUN_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("NA_ALLOW_BLIND", "1")
    caplog.set_level("DEBUG")

    def app_for(game: str):
        monkeypatch.setenv("NA_GAME_ID", game)
        router = SeatRouter(
            {
                fid: Seat(fid, name, "scripted")
                for fid, name in enumerate(("alpha", "beta", "gamma"), 1)
            },
            lambda _: SkillBrain(SkillStore(), ScriptedBrain(), practice=True),
        )
        return create_app(brain=router)

    # Publish before startup so the game's pinned read exercises a nonzero server tx.
    seed = http_library(registry)
    seed.start_game("seed", ["gamma"])
    seed.seat("gamma", "seed").save("before", "published before start", CODE)
    seed.close_game("seed")
    assert seed.publish_at_game_end("gamma", "seed")
    app = app_for("first")
    client = TestClient(app)
    responses = []
    for fid, name in enumerate(("alpha", "beta", "gamma"), 1):
        seat = app.state.seat_skills[fid]
        seat.save(name + "_own", "own book", CODE)
        assert seat.get(name + "_own") is not None
        assert "before" in {e.skill.name for e in seat.commons.entries()}
        with pytest.raises(CommonsReadOnly):
            seat.commons.save("forbidden", "seat cannot publish", CODE)
        for sibling in set(stores) - {name, "commons"}:
            assert seat.get(sibling + "_own") is None
            with pytest.raises(StoreCredentialRefused):
                cross(stores, sibling, name).triples()
            with pytest.raises(StoreCredentialRefused):
                cross(stores, sibling, name).knot(TRIPLE)
        with pytest.raises(StoreCredentialRefused):
            cross(stores, "commons", name).knot(TRIPLE)
        response = client.post(
            "/game/end", headers={SEAT_HEADER: app.state.seat_tokens.tokens[fid]}
        )
        assert response.status_code == 403
        responses.append(response.text)

    seed.start_game("concurrent", ["gamma"])
    seed.seat("gamma", "concurrent").save("after", "published after start", CODE)
    seed.close_game("concurrent")
    assert seed.publish_at_game_end("gamma", "concurrent")
    assert "after" not in {e.skill.name for e in app.state.skills.commons("first").entries()}
    ended = client.post("/game/end", json={"outcome": "closed"})
    assert ended.status_code == 200, ended.text
    assert all(ended.json()["published"][n] for n in ("alpha", "beta", "gamma"))
    responses.append(ended.text)
    second = app_for("second")
    assert second.state.seat_skills[1].get("alpha_own") is not None
    assert "after" in {e.skill.name for e in second.state.skills.commons("second").entries()}
    for name, server in stores.items():
        anonymous = HttpStoreBackend(server.url, token_file=None, label=name)
        with pytest.raises(StoreCredentialRefused):
            anonymous.head()
        with pytest.raises(StoreCredentialRefused):
            anonymous.triples()
        with pytest.raises(StoreCredentialRefused):
            anonymous.knot(TRIPLE)
    visible = " ".join(responses) + caplog.text
    for server in stores.values():
        assert server.url not in visible
        assert server.token not in visible
        assert str(server.token_file) not in visible
    assert str(registry) not in visible


def test_store_request_log_filter_leaves_other_http_clients_unchanged(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO", logger="httpx")
    backend, _ = scripted(tmp_path, {"/watermark": [httpx.Response(200, json={"watermark_tx": 0})]})
    assert backend.head() == 0
    assert "seat-store.invalid" not in caplog.text
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200))) as client:
        client.get("http://unrelated.example/health")
    assert "http://unrelated.example/health" in caplog.text


@pytest.mark.parametrize("caller", ["book", "publication"])
def test_callers_report_and_hold_original_unknown_batch(caller, caplog) -> None:
    calls = []

    def handle(request):
        calls.append(request.url.path)
        if request.url.path == "/knot":
            raise httpx.ReadError("answer lost")
        return httpx.Response(
            200,
            json={
                "/query": {"rows": []},
                "/watermark": {"watermark_tx": 0},
                "/validate": {"conforms": True},
                "/knot/status": {"state": "unknown"},
            }[request.url.path],
        )

    backend = HttpStoreBackend(
        "http://store.invalid", token_file=None, label=caller, transport=httpx.MockTransport(handle)
    )
    if caller == "book":
        book = QuipuSkillStore(backend)

        def write():
            return book.save("kept", "original content", CODE)
    else:
        library = SkillLibrary(lambda _: FakeBackend(), backend)
        library.start_game("g", ["alpha"])
        library.book("alpha").save("kept", "original content", CODE)
        library.close_game("g")

        def write():
            return library.publish_at_game_end("alpha", "g")

    for _ in range(2):
        with pytest.raises(WriteOutcomeUnknown) as unknown:
            write()
        write_id, turtle = backend.held_write
        report = json.loads(str(unknown.value))
        assert report == {
            "store": caller,
            "content_hash": hashlib.sha256(turtle.encode()).hexdigest(),
            "write_id": write_id,
            "status": "held for reconcile",
        }
    rows = [
        json.loads(r.message) for r in caplog.records if r.name == "neural_amplifier.skill_quipu"
    ]
    assert rows == [report, report]
    assert calls.count("/knot") == 1
    assert calls.count("/knot/status") == 1
