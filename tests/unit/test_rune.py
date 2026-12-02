"""
rune (Fireworks System One) classifier and RuneEngine. Offline: respx stands
in for Fireworks, and the engine tests use a stub classifier.
"""

import json

import httpx
import pytest
import respx

from querydesk.core.config import settings
from querydesk.core.errors import UpstreamError
from querydesk.models.schemas import Decision
from querydesk.services import catalog
from querydesk.services.decision import rune
from querydesk.services.decision.engine import DecisionInput, RuneEngine, get_engine
from querydesk.services.decision.extraction import Extraction
from querydesk.services.decision.signals import Intent
from querydesk.services.llm import fireworks as fw
from querydesk.services.routing.router import RouterResult

URL = f"{fw.FIREWORKS_BASE_URL}/systemone"
A_CATEGORY = next(iter(catalog.all_categories()))


@pytest.fixture(autouse=True)
def config(monkeypatch):
    monkeypatch.setattr(settings, "fireworks_api_key", "test-key")
    monkeypatch.setattr(settings, "confidence_high", 0.56)
    monkeypatch.setattr(settings, "confidence_mid", 0.49)
    monkeypatch.setattr(settings, "rune_min_category_prob", 0.0)


def _answer(choice: str, prob: float = 0.9) -> dict:
    return {"type": "choice", "choice": choice, "probabilities": {choice: prob}, "confidence": prob}


def _answers(intent="action", category=A_CATEGORY, prob=0.9) -> dict:
    return {"intent": _answer(intent), "category": _answer(category, prob)}


# --- the classifier ---------------------------------------------------------


def test_questions_offer_every_catalog_category_and_none():
    questions = rune.build_questions()
    assert set(questions) == {"intent", "category"}
    assert set(questions["category"]["criteria"]) == {*catalog.all_categories(), rune.NONE}
    assert set(questions["intent"]["criteria"]) == {
        "action",
        "status",
        "information",
        "out_of_scope",
    }


@pytest.mark.anyio
@respx.mock
async def test_classify_sends_one_systemone_request_with_the_message():
    route = respx.post(URL).mock(return_value=httpx.Response(200, json={"answers": _answers()}))

    verdict = await rune.classify("pls bounce the claims app")

    body = json.loads(route.calls.last.request.content)
    assert body["model"] == settings.rune_model
    assert body["state"]["message"] == "pls bounce the claims app"
    assert verdict.intent == "action" and verdict.category_id == A_CATEGORY
    assert verdict.as_intent() == Intent(is_action=True, is_status=False)


def test_none_or_a_low_probability_category_is_unrouted(monkeypatch):
    assert rune.parse(_answers(category=rune.NONE)).category_id is None
    monkeypatch.setattr(settings, "rune_min_category_prob", 0.5)
    assert rune.parse(_answers(prob=0.4)).category_id is None
    assert rune.parse(_answers(prob=0.6)).category_id == A_CATEGORY


@pytest.mark.parametrize(
    "answers",
    [
        {},
        {"intent": _answer("action")},
        {"intent": _answer("dance"), "category": _answer(A_CATEGORY)},
        {"intent": _answer("action"), "category": _answer("no_such_category")},
    ],
)
def test_an_unusable_answer_raises(answers):
    with pytest.raises(rune.RuneError):
        rune.parse(answers)


@pytest.mark.anyio
@respx.mock
@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(400, json={"error": {"message": "nope"}}),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json={"no": "answers"}),
    ],
)
async def test_fireworks_failures_are_upstream_errors(response):
    respx.post(URL).mock(return_value=response)
    with pytest.raises(UpstreamError):
        await rune.classify("hi")


# --- the engine -------------------------------------------------------------


class StubClassifier:
    def __init__(self, verdict=None, error=None):
        self.verdict, self.error, self.calls = verdict, error, []

    async def __call__(self, text):
        self.calls.append(text)
        if self.error:
            raise self.error
        return self.verdict


async def _extract_all(query, category):
    return Extraction(fields={f: "x" for f in category.required_fields}, missing=[])


def _engine(verdict=None, error=None) -> RuneEngine:
    return RuneEngine(extractor=_extract_all, classifier=StubClassifier(verdict, error))


def _input(*, action=False, status=False, score=0.7, router=None) -> DecisionInput:
    """The rules' own signals; RuneEngine replaces them unless rune fails."""
    return DecisionInput(
        query="q",
        top_dense_score=score,
        has_hits=True,
        router=router or RouterResult(),
        intent=Intent(is_action=action, is_status=status),
    )


@pytest.mark.anyio
async def test_rune_action_and_category_take_the_sr_path_even_when_rules_disagree():
    out = await _engine(rune.parse(_answers("action"))).decide(_input(action=False))
    assert out.decision is Decision.RAISE_SR
    assert out.category_id == A_CATEGORY
    assert out.classifier["intent"] == "action"
    assert out.classifier_ms is not None


@pytest.mark.anyio
async def test_a_rune_question_with_a_good_score_is_answered():
    out = await _engine(rune.parse(_answers("information"))).decide(_input(action=True))
    assert out.decision is Decision.ANSWER


@pytest.mark.anyio
async def test_rune_status_is_a_status_lookup():
    out = await _engine(rune.parse(_answers("status"))).decide(_input())
    assert out.decision is Decision.STATUS_LOOKUP


@pytest.mark.anyio
async def test_rune_out_of_scope_escalates_whatever_retrieval_scored():
    out = await _engine(rune.parse(_answers("out_of_scope"))).decide(_input(score=0.9))
    assert out.decision is Decision.ESCALATE
    assert "rune: out_of_scope" in out.overrides


@pytest.mark.anyio
async def test_an_action_rune_cannot_route_escalates():
    out = await _engine(rune.parse(_answers("action", rune.NONE))).decide(_input())
    assert out.decision is Decision.ESCALATE


@pytest.mark.anyio
async def test_rune_failure_falls_back_to_the_rules_signals():
    engine = _engine(error=fw.FireworksError("down"))
    out = await engine.decide(_input(action=False, score=0.7))
    assert out.decision is Decision.ANSWER
    assert "rune_unavailable: decided by rules" in out.overrides
    assert out.classifier is None


def test_get_engine_by_name():
    assert get_engine("rune").name == "rune"
    assert get_engine("rules").name == "rules"
    with pytest.raises(ValueError):
        get_engine("nope")


def test_out_of_scope_is_defined_by_the_catalog_and_status_by_the_desk():
    criteria = rune.intent_criteria()
    assert set(criteria) == set(rune.INTENTS)
    for c in catalog.all_categories().values():
        assert c.name in criteria["out_of_scope"]
    assert "WITH THIS SERVICE DESK" in criteria["status"]
