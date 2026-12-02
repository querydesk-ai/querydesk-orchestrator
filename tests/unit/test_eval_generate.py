"""
The blind eval-set writer's plan and parsing. Offline: no LLM is called.
"""

import importlib.util
from pathlib import Path

import pytest

from querydesk.eval.schema import EvalRow
from querydesk.services import catalog

_spec = importlib.util.spec_from_file_location(
    "eval_generate", Path(__file__).resolve().parents[2] / "scripts" / "eval_generate.py"
)
gen = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gen)


def test_the_writer_never_sees_router_descriptions():
    for batch in gen.plan():
        prompt = gen.SYSTEM + gen.prompt_for(batch, 0)
        for c in catalog.all_categories().values():
            assert c.description not in prompt


def test_every_category_gets_actions_questions_and_missing_field_cases():
    keys = {b.key for b in gen.plan()}
    for c in catalog.all_categories().values():
        assert f"act-full-{c.id}" in keys and f"inf-{c.id}" in keys
        assert (f"act-missing-{c.id}" in keys) == bool(c.required_fields)


def test_parse_reply_takes_the_json_array_out_of_the_text():
    assert gen.parse_reply('Sure:\n```json\n["a", " b "]\n```', 2) == ["a", "b"]
    with pytest.raises(ValueError):
        gen.parse_reply('["a"]', 2)
    with pytest.raises(ValueError):
        gen.parse_reply("no array here", 1)
    with pytest.raises(ValueError):
        gen.parse_reply("[1, 2]", 2)


def test_rows_are_labelled_by_construction_and_valid():
    sources = gen.source_by_category()
    for batch in gen.plan():
        rows = gen.to_rows(batch, [f"m{i}" for i in range(batch.n)], sources)
        for row in rows:
            EvalRow.model_validate(row)
        assert len({r["id"] for r in rows}) == batch.n


_cmp_spec = importlib.util.spec_from_file_location(
    "eval_compare", Path(__file__).resolve().parents[2] / "scripts" / "eval_compare.py"
)
cmp = importlib.util.module_from_spec(_cmp_spec)
_cmp_spec.loader.exec_module(cmp)


def test_sign_test_matches_the_exact_binomial():
    assert cmp.sign_test_p(0, 0) == 1.0
    assert cmp.sign_test_p(5, 5) == 1.0
    # 0 vs 6 discordant pairs: 2 * (1/2)^6
    assert cmp.sign_test_p(0, 6) == pytest.approx(2 / 64)
    assert cmp.sign_test_p(1, 9) == pytest.approx(2 * 11 / 1024)
