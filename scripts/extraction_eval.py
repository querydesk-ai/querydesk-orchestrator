"""
Measure first-message field extraction on its own: every action row of the
eval sets, with its labelled category (no retrieval, no routing), so a change
to the extraction model settings is measured without anything else moving.

Per row: did extraction succeed, and does "all required fields found" agree
with the row's `fields_present` label (RAISE_SR vs COLLECT_DETAILS)?

Usage:
    uv run scripts/extraction_eval.py                                  # current settings
    uv run scripts/extraction_eval.py --max-tokens 4096
    uv run scripts/extraction_eval.py --reasoning-effort none
"""

import argparse
import asyncio
import json
import sys
import time
from datetime import datetime
from pathlib import Path
from statistics import quantiles

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from querydesk.core.config import BASE_DIR, settings  # noqa: E402
from querydesk.eval.schema import EVAL_SET_PATH, Kind, load_eval_set  # noqa: E402
from querydesk.services import catalog  # noqa: E402
from querydesk.services.decision.extraction import extract_fields  # noqa: E402

SETS = {
    "original": EVAL_SET_PATH,
    "independent": BASE_DIR / "eval" / "independent" / "eval_set.jsonl",
}
OUT_DIR = BASE_DIR / "eval" / "results" / "extraction"


async def run_row(name: str, row, sem: asyncio.Semaphore) -> dict:
    async with sem:
        t = time.perf_counter()
        ext = await extract_fields(row.query, catalog.get(row.category_id))
        ms = round((time.perf_counter() - t) * 1000, 1)
    return {
        "set": name,
        "id": row.id,
        "fields_present": row.fields_present,
        "complete": ext.complete,
        "ok": ext.ok,
        "fields": ext.fields,
        "missing": ext.missing,
        "ms": ms,
    }


def summarise(rows: list[dict]) -> str:
    ms = [r["ms"] for r in rows]
    p50, p95 = (quantiles(ms, n=100, method="inclusive")[i] for i in (49, 94))
    agree = sum(r["complete"] == r["fields_present"] for r in rows)
    failed = sum(not r["ok"] for r in rows)
    false_complete = sum(r["complete"] and not r["fields_present"] for r in rows)
    return (
        f"{len(rows):3} rows  agree {agree / len(rows):.0%}  failed {failed}  "
        f"said complete but a field was missing {false_complete}  "
        f"p50 {p50:.0f} ms  p95 {p95:.0f} ms"
    )


async def main(max_tokens: int, effort: str | None, concurrency: int) -> None:
    settings.extraction_max_tokens = max_tokens
    settings.extraction_reasoning_effort = effort
    # A long reasoning call must not be cut off by the /chat timeout here.
    settings.chat_timeout_s = 120.0
    sem = asyncio.Semaphore(concurrency)
    jobs = [
        run_row(name, row, sem)
        for name, path in SETS.items()
        for row in load_eval_set(path)
        if row.kind is Kind.ACTION
    ]
    rows = await asyncio.gather(*jobs)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    label = f"tok{max_tokens}-{effort or 'default'}"
    out = OUT_DIR / f"{datetime.now():%Y%m%d-%H%M%S}-{label}.jsonl"
    out.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

    print(f"{settings.fireworks_chat_model}, max_tokens {max_tokens}, reasoning_effort {effort}")
    for name in SETS:
        print(f"  {name:12} {summarise([r for r in rows if r['set'] == name])}")
    print(f"  {'all':12} {summarise(rows)}")
    print(f"Wrote {out}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--max-tokens", type=int, default=settings.extraction_max_tokens)
    parser.add_argument(
        "--reasoning-effort", default=settings.extraction_reasoning_effort, help="none/low/..."
    )
    parser.add_argument("--concurrency", type=int, default=4)
    args = parser.parse_args()
    asyncio.run(main(args.max_tokens, args.reasoning_effort, args.concurrency))
