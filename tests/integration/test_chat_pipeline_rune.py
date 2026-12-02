"""
POST /chat with decision_engine=rune, offline: the same stubbed world as
test_chat_pipeline.py, plus a stubbed Fireworks System One call.
"""

import asyncio

import pytest

from querydesk.core.config import settings
from querydesk.services import catalog, pipeline
from querydesk.services.llm import fireworks
from querydesk.services.retrieval.query import QueryVectors
from tests.integration.test_chat_pipeline import _chat, world  # noqa: F401  (fixture)

RESTART = "it_application_restart"
assert RESTART in catalog.all_categories()


def _answers(intent: str, category: str) -> dict:
    def choice(c):
        return {"type": "choice", "choice": c, "probabilities": {c: 0.99}, "confidence": 0.99}

    return {"intent": choice(intent), "category": choice(category)}


@pytest.fixture
def rune(world, monkeypatch):  # noqa: F811
    """rune answers `rune.reply`; every call is recorded with its start/end."""
    monkeypatch.setattr(settings, "decision_engine", "rune")
    monkeypatch.setattr(settings, "rune_min_category_prob", 0.86)
    state = {"reply": _answers("action", RESTART), "events": [], "error": None}

    async def fake_systemone(state_, questions, model=None):
        state["events"].append("rune-start")
        await asyncio.sleep(0.05)
        state["events"].append("rune-end")
        if state["error"]:
            raise state["error"]
        return state["reply"]

    async def slow_embed(query):
        world.embed_calls.append(query)
        state["events"].append("embed-start")
        await asyncio.sleep(0.05)
        state["events"].append("embed-end")
        return QueryVectors(dense=[0.1], sparse=object())

    monkeypatch.setattr(fireworks, "systemone", fake_systemone)
    monkeypatch.setattr(pipeline, "embed_query_vectors", slow_embed)
    return state


@pytest.mark.anyio
async def test_rune_runs_alongside_embedding_not_after_it(rune):
    body = (await _chat("restart the claims app in UAT, it's hung")).json()

    assert body["decision"] == "CONFIRM_SR"
    assert body["category_id"] == RESTART
    events = rune["events"]
    # rune started before embedding finished: the two calls overlapped.
    assert events.index("rune-start") < events.index("embed-end")


@pytest.mark.anyio
async def test_rune_decides_status_after_a_full_search(rune, world):  # noqa: F811
    rune["reply"] = _answers("status", "none")

    body = (await _chat("any update on SR-1042?")).json()

    assert body["decision"] == "STATUS_LOOKUP"
    # With rune the rules' early status shortcut is skipped: rune saw it in full.
    assert world.embed_calls == ["any update on SR-1042?"]


@pytest.mark.anyio
async def test_rune_out_of_scope_escalates_without_an_answer(rune, world):  # noqa: F811
    rune["reply"] = _answers("out_of_scope", "none")

    body = (await _chat("what is the guest wifi password?")).json()

    assert body["decision"] == "ESCALATE"
    assert world.answer_calls == []


@pytest.mark.anyio
async def test_a_rune_outage_falls_back_to_the_rules(rune, world):  # noqa: F811
    rune["error"] = fireworks.FireworksError("down")

    resp = await _chat("does a rolling restart cause downtime?")

    assert resp.status_code == 200
    assert resp.json()["decision"] == "ANSWER"
    assert len(world.answer_calls) == 1
