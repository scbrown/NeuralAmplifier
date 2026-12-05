"""Seat-scoped live graph reads, including idle, failure and recovery."""

from __future__ import annotations

import asyncio
import json
import logging
import subprocess

import pytest
from fastapi.testclient import TestClient

import quipu_servers
from neural_amplifier.config import Seat
from neural_amplifier.graph_stream import GraphFeeds
from neural_amplifier.seats import SEAT_HEADER, SeatRouter
from neural_amplifier.service import create_app
from neural_amplifier.skill_http import StoreRegistry


def body(frame):
    return json.loads(frame.split("data: ", 1)[1])


@pytest.fixture
def stores(tmp_path):
    if not quipu_servers.HAVE_SERVER:
        pytest.skip("no quipu-server")
    servers = {}
    try:
        for name in ("alpha", "beta", "commons"):
            servers[name] = quipu_servers.start(tmp_path / name)
        yield servers
    finally:
        for server in servers.values():
            server.stop()


@pytest.fixture
def registry(stores, tmp_path):
    entries = {name: {"url": s.url, "token_file": str(s.token_file)} for name, s in stores.items()}
    path = tmp_path / "registry.json"
    path.write_text(
        json.dumps(
            {"seats": {n: entries[n] for n in ("alpha", "beta")}, "commons": entries["commons"]}
        )
    )
    return path


def app_for(monkeypatch, tmp_path, registry=None):
    monkeypatch.setenv("NA_ALLOW_BLIND", "1")
    monkeypatch.setenv("NA_RUN_DIR", str(tmp_path / "run"))
    if registry:
        monkeypatch.setenv("NA_SKILL_REGISTRY", str(registry))
    else:
        monkeypatch.delenv("NA_SKILL_REGISTRY", raising=False)
    return create_app(
        brain=SeatRouter({1: Seat(1, "alpha", "scripted"), 2: Seat(2, "beta", "scripted")})
    )


def test_auth_and_unconfigured(monkeypatch, tmp_path):
    app = app_for(monkeypatch, tmp_path)
    with TestClient(app) as client:
        route = "/dashboard/api/graph/stream"
        for params in ({}, {"token": "unknown"}):
            assert client.get(route, params=params).status_code == 403
        response = client.get(
            route, params={"limit": 1}, headers={SEAT_HEADER: app.state.seat_tokens.tokens[1]}
        )
        assert response.headers["content-type"].startswith("text/event-stream")
        assert body(response.text) == {"state": "not_configured", "seats": []}
        assert app.state.run_record.observer_spoiled_at is None
        assert (
            client.get(route, params={"limit": 1, "token": app.state.viewers.spectator}).status_code
            == 200
        )
        assert app.state.run_record.observer_spoiled_at is not None


def test_route_scopes_seats(registry, monkeypatch, tmp_path):
    app = app_for(monkeypatch, tmp_path, registry)
    with TestClient(app) as client:
        for faction in (1, 2):
            response = client.get(
                "/dashboard/api/graph/stream",
                params={"limit": 1, "token": app.state.seat_tokens.tokens[faction]},
            )
            assert [s["seat"] for s in body(response.text)["seats"]] == [faction]
        response = client.get(
            "/dashboard/api/graph/stream", params={"limit": 1, "token": app.state.viewers.spectator}
        )
        assert {s["seat"] for s in body(response.text)["seats"]} == {1, 2}


def test_real_feed_isolation_idle_death_recovery_and_redaction(registry, stores, caplog):
    reg = StoreRegistry.load(registry)
    # Changes are disposable test data, including hostile markup and an echoed bearer.
    for name in ("alpha", "beta"):
        reg.open_book(name).knot(
            f'<urn:{name}> <urn:summary> "{name}-only <script> {stores[name].token}" .'
        )
    caplog.set_level(logging.DEBUG)

    async def exercise():
        hub = GraphFeeds(reg, {1: "alpha", 2: "beta"})
        hub.heartbeat, hub.backoff = 0.05, 0.05
        one, another, spectator = hub.stream(1), hub.stream(1), hub.stream(None)
        captured = []

        async def until(stream, predicate):
            async with asyncio.timeout(15):
                while True:
                    frame = await anext(stream)
                    captured.append(frame)
                    data = body(frame)
                    if predicate(data):
                        return data

        try:
            await anext(one)
            task = hub.feeds["alpha"].task
            await anext(another)
            assert hub.feeds["alpha"].task is task
            row = await until(one, lambda x: x["seats"][0]["sequence"] > 0)
            assert "alpha-only" in json.dumps(row) and "beta-only" not in json.dumps(row)
            assert row["seats"][0]["state"] == "connected"
            assert row["seats"][0]["last_change_age_s"] is not None
            all_seats = await until(spectator, lambda x: all(s["sequence"] > 0 for s in x["seats"]))
            assert "alpha-only" in json.dumps(all_seats) and "beta-only" in json.dumps(all_seats)
            idle = await until(one, lambda x: x["seats"][0]["state"] == "connected")
            assert idle["seats"][0]["sequence"] == row["seats"][0]["sequence"]
            await asyncio.to_thread(stores["alpha"].stop)
            dead = await until(one, lambda x: x["seats"][0]["state"] == "error")
            assert dead["seats"][0]["reason"]
            server = stores["alpha"]
            server.process = subprocess.Popen(
                server.process.args,
                cwd=server.token_file.parent,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            await until(one, lambda x: x["seats"][0]["state"] == "connected")
            await asyncio.to_thread(
                reg.open_book("alpha").knot, '<urn:recovered> <urn:summary> "after-recovery" .'
            )
            recovered = await until(one, lambda x: "after-recovery" in json.dumps(x))
            assert recovered["seats"][0]["sequence"] > row["seats"][0]["sequence"]
            for server in stores.values():
                assert server.token not in "".join(captured)
                assert server.url not in "".join(captured)
        finally:
            await one.aclose()
            assert hub.feeds["alpha"].task is not None and not hub.feeds["alpha"].task.done()
            await another.aclose()
            await spectator.aclose()
            await hub.close()
            assert all(f.task.done() for f in hub.feeds.values())

    asyncio.run(exercise())
    for server in stores.values():
        assert server.token not in caplog.text
        assert server.url not in caplog.text


def test_graph_pane_uses_text_and_reports_disconnected():
    from neural_amplifier.dashboard import DASHBOARD_HTML

    assert "<h2>GRAPH</h2>" in DASHBOARD_HTML
    graph = DASHBOARD_HTML.split("function startGraph()", 1)[1].split("let copilotKey", 1)[0]
    assert "/dashboard/api/graph/stream" in graph
    assert "textContent" in graph and "innerHTML" not in graph
    assert "heartbeat overdue" in graph and "src.onerror" in graph


def test_incomplete_frames_do_not_advance_cursor_and_heartbeats_continue():
    class Source:
        def __init__(self):
            self.calls = []

        async def change_lines(self, identity, since):
            self.calls.append(since)
            yield ": connected"
            yield "event: quipu.changes"
            yield "id: 7"
            yield 'data: {"summary":"complete"}'
            yield ""
            yield "event: quipu.changes"
            yield "id: 8"
            yield 'data: {"summary":"incomplete"}'
            raise ConnectionError("upstream_closed")

    async def exercise():
        source = Source()
        hub = GraphFeeds(source, {1: "alpha"})
        hub.heartbeat, hub.backoff = 0.01, 0.03
        stream = hub.stream(1)
        try:
            async with asyncio.timeout(2):
                while len(source.calls) < 2:
                    frame = body(await anext(stream))
                assert source.calls[:2] == ["0", "7"]
                row = frame["seats"][0]
                assert row["state"] == "error"
                assert row["reason"] == "upstream_closed"
                assert all(c["cursor"] == "7" for c in row["changes"])
                assert "incomplete" not in json.dumps(row)
        finally:
            await stream.aclose()
            await hub.close()

    asyncio.run(exercise())
