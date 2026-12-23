"""The free proposer: a self-hosted model's answer is checked, bounded and never billed."""

from __future__ import annotations

import json
import threading

import httpx
import pytest

from neural_amplifier.brain import BrainError
from neural_amplifier.config import ConfigError, load
from neural_amplifier.copilot import CopilotBrain
from neural_amplifier.local_brain import DEFAULT_URL, LocalBrain
from neural_amplifier.orchestrator import Orchestrator
from neural_amplifier.seats import build_reflex
from test_copilot import wait_review

SEAT = '[seats.3]\nprincipal="human"\nreflex="copilot"\n'


def reply(content, status=200):
    return httpx.Response(
        status,
        json={
            "choices": [{"message": {"content": content}}],
            "usage": {"prompt_tokens": 90, "completion_tokens": 7},
        },
    )


def brain(handler):
    return LocalBrain("some-model", transport=httpx.MockTransport(handler))


def orders(action_id):
    return json.dumps({"choices": [{"action_id": action_id, "reason": "Local reason"}]})


def test_request_names_only_legal_actions_and_carries_no_credentials(thinker_base, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-be-sent")
    seen = []

    def handler(request):
        seen.append(request)
        return reply(orders("a1"))

    answer = brain(handler).decide(thinker_base)
    assert [c.action_id for c in answer.choices] == ["a1"]
    assert answer.usage == {"input": 90, "output": 7} and answer.cost_usd is None
    request, body = seen[0], json.loads(seen[0].content)
    assert str(request.url) == f"{DEFAULT_URL}/chat/completions"
    assert "authorization" not in request.headers and b"must-not-be-sent" not in request.content
    schema = body["response_format"]["json_schema"]["schema"]
    assert set(schema["$defs"]["ChoiceOut"]["properties"]["action_id"]["enum"]) == set(
        thinker_base.action_ids()
    )


@pytest.mark.parametrize(
    "response",
    [
        reply("not json"),
        reply('{"choices": []}'),
        reply(None),
        reply("{}", status=404),
        httpx.Response(200, json=[]),
        httpx.Response(200, text="<html>"),
        httpx.Response(302, headers={"location": "http://elsewhere.invalid/"}),
    ],
)
def test_an_unusable_answer_is_a_brain_error(thinker_base, response):
    with pytest.raises(BrainError, match="local model"):
        brain(lambda _request: response).decide(thinker_base)


def test_unreachable_model_uses_native_fallback_with_a_reason(thinker_base):
    def refuse(request):
        raise httpx.ConnectError("refused", request=request)

    result = Orchestrator(CopilotBrain(brain(refuse)), repair_attempts=0).decide(thinker_base)
    assert result.orders.degraded and [c.action_id for c in result.orders.choices] == ["a4"]
    assert "local model unreachable" in result.record.degrade_reason


def test_the_model_leaves_half_the_engine_deadline_for_the_reviewer(thinker_base):
    seen = []

    def slow(request):
        seen.append(request.extensions["timeout"]["read"])
        raise httpx.ReadTimeout("slow", request=request)

    for deadline_ms in (8000, 300000):
        view = thinker_base.model_copy(update={"decision_deadline_ms": deadline_ms})
        with pytest.raises(BrainError, match="timed out"):
            brain(slow).decide(view)
    assert seen == [4.0, 15.0]


def test_owner_approves_a_local_proposal_through_the_real_loop(thinker_base):
    copilot = CopilotBrain(brain(lambda _request: reply(orders("a1"))), timeout=3)
    assert not copilot.paid
    view = thinker_base.model_copy(update={"faction_id": 3})
    result = {}
    worker = threading.Thread(
        target=lambda: result.update(value=Orchestrator(copilot).decide(view)), daemon=True
    )
    worker.start()
    copilot.review(wait_review(copilot)["id"], 3, "approve")
    worker.join(timeout=3)
    assert not worker.is_alive()
    decided = result["value"]
    assert not decided.orders.degraded
    assert [c.action_id for c in decided.orders.choices] == ["a1"]
    assert decided.record.model == "some-model" and not decided.record.cost_usd


def test_seat_config_builds_the_local_proposer(tmp_path):
    path = tmp_path / "na.toml"
    path.write_text(SEAT + 'copilot_proposer="local"\nmodel="m"\n')
    proposer = build_reflex(load(path).seats[3]).proposer
    assert isinstance(proposer, LocalBrain)
    assert (proposer.model, proposer.url) == ("m", DEFAULT_URL)
    path.write_text(SEAT + 'copilot_proposer="local"\nmodel="m"\nlocal_url="http://[::1]:8080/v1/"')
    assert build_reflex(load(path).seats[3]).proposer.url == "http://[::1]:8080/v1"


@pytest.mark.parametrize(
    ("extra", "match"),
    [
        ('copilot_proposer="local"', "requires model"),
        ('copilot_proposer="local"\nmodel="m"\nlocal_url="ftp://host/v1"', "local_url"),
        ('copilot_proposer="local"\nmodel="m"\nlocal_url="http://u:p@host/v1"', "local_url"),
        ('copilot_proposer="local"\nmodel="m"\nlocal_url=7', "local_url"),
        ('local_url="http://127.0.0.1/v1"', "requires copilot_proposer"),
    ],
)
def test_bad_local_config_refuses_to_start(tmp_path, extra, match):
    path = tmp_path / "na.toml"
    path.write_text(SEAT + extra)
    with pytest.raises(ConfigError, match=match):
        load(path)
