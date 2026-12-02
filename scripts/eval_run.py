"""
Run the labelled eval set against live retrieval, the router and the decision
layer.

For every row: embed the query once, run hybrid search (top dense score +
cited sources), route it, classify it and run the configured decision engine —
including the real LLM field extraction on the SR path. Timings are recorded
per stage. No answers are generated and no SRs are created, so a run costs one
embedding per row (none on the local embed_backend) plus one short LLM call
per SR-bound row.

With --tie-break it also asks the LLM tie-break to pick between the top two
categories for every in-scope row, so eval_report.py can simulate any tie
margin offline.

Needs FIREWORKS_API_KEY and QDRANT_* (this is why it's a script, not a test).

Usage:
    uv run scripts/eval_run.py
    uv run scripts/eval_run.py --tie-break      # also record LLM tie-break picks
    uv run scripts/eval_run.py --set eval/independent/eval_set.jsonl --engine rune
"""

import argparse
import asyncio
import json
import sys
import time
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

# Allow running as a plain script without an editable install (src/ layout).
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from querydesk.core.config import BASE_DIR, settings  # noqa: E402
from querydesk.core.errors import UpstreamError  # noqa: E402
from querydesk.eval.schema import EVAL_SET_PATH, Kind, load_eval_set  # noqa: E402
from querydesk.services.decision.engine import DecisionInput, get_engine  # noqa: E402
from querydesk.services.decision.signals import classify  # noqa: E402
from querydesk.services.llm import local_embed  # noqa: E402
from querydesk.services.retrieval import qdrant_store  # noqa: E402
from querydesk.services.retrieval.query import embed_query_vectors  # noqa: E402
from querydesk.services.routing.router import route, tie_break  # noqa: E402

RESULTS_DIR = BASE_DIR / "eval" / "results"


def _ms(start: float) -> float:
    return round((time.perf_counter() - start) * 1000, 1)


async def _timed(coro) -> tuple[object, float]:
    t = time.perf_counter()
    result = await coro
    return result, _ms(t)


async def run_row(row, engine, with_tie_break: bool) -> dict:
    """
    One message, timed the way /chat runs it (pipeline._decide_fresh): the
    engine's prefetch (rune) starts first and runs alongside embedding, and
    search and routing run concurrently. `total` is the wall clock from message
    in to decision out, so overlapped work is counted once.
    """
    start = time.perf_counter()
    prefetch = asyncio.get_running_loop().create_task(engine.prefetch(row.query))
    try:
        vectors, embed_ms = await _timed(embed_query_vectors(row.query))
        (search, search_ms), (router, route_ms) = await asyncio.gather(
            _timed(qdrant_store.hybrid_search(vectors.dense, vectors.sparse)),
            _timed(route(row.query, vectors.dense)),
        )
        hits, top_dense = search
        t = time.perf_counter()
        prefetched = await prefetch
        classifier_wait_ms = _ms(t)
    finally:
        if not prefetch.done():
            prefetch.cancel()

    intent = classify(row.query)
    t = time.perf_counter()
    out = await engine.decide(
        DecisionInput(
            query=row.query,
            top_dense_score=top_dense,
            has_hits=bool(hits),
            router=router,
            intent=intent,
            prefetched=prefetched,
        )
    )
    decide_total_ms = _ms(t)
    total_ms = _ms(start)

    # The tie-break is off on /chat; when asked for, it runs after the clock.
    llm_choice, tie_break_ms = None, None
    tie_break_ran = (
        with_tie_break and row.kind is not Kind.OUT_OF_SCOPE and len(router.top_two) == 2
    )
    if tie_break_ran:
        llm_choice, tie_break_ms = await _timed(tie_break(row.query, router.top_two))

    return {
        **row.model_dump(mode="json"),
        "embed_model": settings.embed_model_id,
        "top_dense_score": top_dense,
        "sources": [h.source_path for h in hits],
        "top_two": [[c.category_id, c.score] for c in router.top_two],
        "llm_choice": llm_choice,
        # False when the run skipped the tie-break: llm_choice None is then "not
        # asked", not "the LLM had no answer".
        "tie_break_ran": tie_break_ran,
        "intent": asdict(intent),
        "decision": out.decision.value,
        "rule": out.rule,
        "engine": out.engine,
        "decided_category": out.category_id,
        "fields": out.fields,
        "missing_fields": out.missing_fields,
        "requires_approval": out.requires_approval,
        "overrides": out.overrides,
        "extraction_ok": out.extraction_ok,
        "classifier": out.classifier,
        "latency_ms": {
            "embed": embed_ms,
            "search": search_ms,
            "route": route_ms,
            "tie_break": tie_break_ms,
            # The decision layer's own cost, without the extraction call.
            "decide": round(decide_total_ms - (out.extraction_ms or 0), 1),
            "extraction": out.extraction_ms,
            # The classifier's whole call, and how much of it was not hidden
            # behind embedding + search.
            "classifier": out.classifier_ms,
            "classifier_wait": classifier_wait_ms,
            # Wall clock, message in -> decision out (overlaps counted once).
            "total": total_ms,
        },
    }


async def _run_row_retrying(row, engine, with_tie_break: bool) -> dict:
    """One retry after a transient upstream failure (a Qdrant or Fireworks blip),
    so one bad second doesn't end a 20-minute run. A second failure is raised."""
    try:
        return await run_row(row, engine, with_tie_break)
    except UpstreamError as e:
        print(f"  {row.id}: {type(e).__name__}, retrying once: {e}")
        await asyncio.sleep(3)
        return await run_row(row, engine, with_tie_break)


async def main(with_tie_break: bool, eval_set: Path, engine_name: str | None) -> Path:
    # Measure real embedding latency: a warm query cache would hide it.
    settings.query_cache_enabled = False
    if settings.embed_backend == "local":
        # Load the model before timing: the first call reads ~440 MB of weights,
        # a one-off per process that would otherwise land on row 1's embed.
        await local_embed.embed_query("warm up")
    rows = load_eval_set(eval_set)
    engine = get_engine(engine_name)
    # Results of a different set or engine are named so, and never mixed up
    # with the default run that eval_report.py picks by default.
    suffix = "" if eval_set.resolve() == EVAL_SET_PATH.resolve() else f"-{eval_set.parent.name}"
    suffix += "" if engine.name == "rules" else f"-{engine.name}"
    out_dir = RESULTS_DIR if not suffix else RESULTS_DIR / suffix.lstrip("-")
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"{datetime.now():%Y%m%d-%H%M%S}.jsonl"
    print(f"Eval set {eval_set} ({len(rows)} rows), engine {engine.name}")

    with out.open("w", encoding="utf-8") as f:
        for i, row in enumerate(rows, start=1):
            result = await _run_row_retrying(row, engine, with_tie_break)
            f.write(json.dumps(result) + "\n")
            mark = "ok " if result["decision"] == row.expected_decision.value else "XX "
            print(
                f"[{i:2}/{len(rows)}] {mark}{row.id:7} {result['decision']:22} "
                f"(want {row.expected_decision.value}) dense={result['top_dense_score']:.3f}"
            )

    print(f"\nWrote {out}")
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--tie-break", action="store_true", help="also record LLM tie-break picks")
    parser.add_argument("--set", type=Path, default=EVAL_SET_PATH, help="eval set .jsonl")
    parser.add_argument(
        "--engine", choices=["rules", "rune"], default=None, help="default: decision_engine"
    )
    args = parser.parse_args()
    asyncio.run(main(args.tie_break, args.set, args.engine))
