"""
Compare two eval runs of the same eval set side by side, e.g. the rule engine
against rune.

Metrics are eval.report's own (lenient routing accuracy, per-kind accuracy,
action requests answered with an article), so they match eval_report.py.
Rows are paired by id: the report lists every row where exactly one engine
was right, with an exact two-sided sign test (McNemar) on those counts, so a
difference of a few rows isn't read as an improvement.

Usage:
    uv run scripts/eval_compare.py A.jsonl B.jsonl [--out docs/x.md] [--title "..."]
"""

import argparse
import json
import sys
from math import comb
from pathlib import Path
from statistics import quantiles

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from querydesk.eval.report import ANSWERS, _decisions, _lenient_match  # noqa: E402

KINDS = ("action", "informational", "out_of_scope", "status")
INTENT_OF_KIND = {
    "action": "action",
    "informational": "information",
    "out_of_scope": "out_of_scope",
    "status": "status",
}


def load(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def sign_test_p(only_a: int, only_b: int) -> float:
    """Exact two-sided binomial p for the discordant pairs (McNemar's exact test)."""
    n = only_a + only_b
    if n == 0:
        return 1.0
    k = min(only_a, only_b)
    return min(1.0, 2 * sum(comb(n, i) for i in range(k + 1)) / 2**n)


def _pct(x: float | None) -> str:
    return "n/a" if x is None else f"{x * 100:.0f}%"


def _p(values: list[float], q: int) -> float | None:
    if not values:
        return None
    if len(values) == 1:
        return values[0]
    return quantiles(values, n=100, method="inclusive")[q - 1]


# Every stage eval_run.py times, in the order a message goes through them.
# Summed per row: the time from message in to decision out. Answer generation
# and SR creation are not run by the eval, so they are not in it.
STAGES = ("embed", "search", "route", "tie_break", "decide", "extraction", "classifier")
SR_PATH = ("RAISE_SR", "COLLECT_DETAILS")


def end_to_end_ms(row: dict) -> float:
    """Wall clock when the run recorded it (concurrent, as on /chat), else the stage sum."""
    lat = row["latency_ms"]
    if lat.get("total") is not None:
        return lat["total"]
    return sum(lat.get(s) or 0.0 for s in STAGES)


def metrics(rows: list[dict]) -> dict:
    d = _decisions(rows)
    sr = [r for r in rows if r["expected_decision"] in ("RAISE_SR", "COLLECT_DETAILS")]
    routed = [r for r in sr if r["decision"] in ("RAISE_SR", "COLLECT_DETAILS")]
    oos = [r for r in rows if r["kind"] == "out_of_scope"]
    classifier_ms = [
        r["latency_ms"]["classifier"] for r in rows if r["latency_ms"].get("classifier")
    ]
    rune_intent = [r for r in rows if r.get("classifier")]
    extraction = [r for r in rows if r.get("extraction_ok") is not None]
    return {
        "n": d["n"],
        "lenient": d["lenient"],
        "strict": d["strict"],
        "by_kind": d["by_kind"],
        "action_answered": d["action_answered"],
        "oos_answered": (sum(r["decision"] in ANSWERS for r in oos) / len(oos) if oos else None),
        "category_when_routed": (
            sum(r["decided_category"] == r["category_id"] for r in routed) / len(routed)
            if routed
            else None
        ),
        "rune_intent_accuracy": (
            sum(r["classifier"]["intent"] == INTENT_OF_KIND[r["kind"]] for r in rune_intent)
            / len(rune_intent)
            if rune_intent
            else None
        ),
        "rune_fallbacks": sum(
            any(o.startswith("rune_unavailable") for o in r.get("overrides") or []) for r in rows
        ),
        "extraction_failed": (
            sum(not r["extraction_ok"] for r in extraction) / len(extraction)
            if extraction
            else None
        ),
        "classifier_p50": _p(classifier_ms, 50),
        "classifier_p95": _p(classifier_ms, 95),
        # A replayed engine (Jev) carries the recorded run's timings, not its own.
        "replayed": rows[0]["engine"] == "jev",
        "e2e_p50": _p([end_to_end_ms(r) for r in rows], 50),
        "e2e_p95": _p([end_to_end_ms(r) for r in rows], 95),
        "e2e_sr_p50": _p([end_to_end_ms(r) for r in rows if r["decision"] in SR_PATH], 50),
        "e2e_sr_p95": _p([end_to_end_ms(r) for r in rows if r["decision"] in SR_PATH], 95),
        "e2e_other_p50": _p([end_to_end_ms(r) for r in rows if r["decision"] not in SR_PATH], 50),
    }


def render(a_path: Path, a: list[dict], b_path: Path, b: list[dict], title: str) -> str:
    shared = {r["id"] for r in a} & {r["id"] for r in b}
    if not shared:
        sys.exit("The two runs share no row ids: they are not of the same eval set.")
    # A subset run (e.g. Jev on its cached rows) is compared on the shared rows only.
    note = (
        "" if len(shared) == len(a) == len(b) else f" (shared by both runs of {len(a)} / {len(b)})"
    )
    a = [r for r in a if r["id"] in shared]
    b = [r for r in b if r["id"] in shared]
    a_by, b_by = {r["id"]: r for r in a}, {r["id"]: r for r in b}
    ma, mb = metrics(a), metrics(b)
    ea, eb = a[0]["engine"], b[0]["engine"]

    def ms(x):
        return "—" if x is None else f"{x:.0f} ms"

    def e2e(m, *keys):
        if m["replayed"]:
            return "n/a (replay)"
        return " / ".join(ms(m[k]) for k in keys)

    lines = [
        f"# {title}",
        "",
        f"A: `{a_path.name}` (engine `{ea}`) · B: `{b_path.name}` (engine `{eb}`) · "
        f"{ma['n']} rows{note}. Generated by `scripts/eval_compare.py`.",
        "",
        f"| Metric | A: {ea} | B: {eb} |",
        "| --- | --- | --- |",
        f"| Routing accuracy (lenient) | {_pct(ma['lenient'])} | {_pct(mb['lenient'])} |",
        f"| Routing accuracy (strict) | {_pct(ma['strict'])} | {_pct(mb['strict'])} |",
    ]
    for k in KINDS:
        if k in ma["by_kind"]:
            lines.append(
                f"| … {k} rows | {_pct(ma['by_kind'][k])} | {_pct(mb['by_kind'].get(k))} |"
            )
    lines += [
        f"| Action requests answered with an article (≤ 5%) | {_pct(ma['action_answered'])} "
        f"| {_pct(mb['action_answered'])} |",
        f"| Out-of-scope messages answered | {_pct(ma['oos_answered'])} "
        f"| {_pct(mb['oos_answered'])} |",
        f"| Right category, when an SR row took the SR path | "
        f"{_pct(ma['category_when_routed'])} | {_pct(mb['category_when_routed'])} |",
        f"| Model intent = row kind | {_pct(ma['rune_intent_accuracy'])} "
        f"| {_pct(mb['rune_intent_accuracy'])} |",
        f"| rune failures (fell back to rules) | {ma['rune_fallbacks']} | {mb['rune_fallbacks']} |",
        f"| Field extraction failed (SR path) | {_pct(ma['extraction_failed'])} "
        f"| {_pct(mb['extraction_failed'])} |",
        f"| Classifier latency p50 / p95 | {ms(ma['classifier_p50'])} / "
        f"{ms(ma['classifier_p95'])} | {ms(mb['classifier_p50'])} / {ms(mb['classifier_p95'])} |",
        f"| **End to end, message → decision, p50 / p95** | {e2e(ma, 'e2e_p50', 'e2e_p95')} "
        f"| {e2e(mb, 'e2e_p50', 'e2e_p95')} |",
        f"| … rows decided onto the SR path (with extraction), p50 / p95 | "
        f"{e2e(ma, 'e2e_sr_p50', 'e2e_sr_p95')} | {e2e(mb, 'e2e_sr_p50', 'e2e_sr_p95')} |",
        f"| … all other rows, p50 | {e2e(ma, 'e2e_other_p50')} | {e2e(mb, 'e2e_other_p50')} |",
        "",
        "End to end = wall clock from message in to decision out, run as `/chat` runs it "
        "(rune alongside embedding, search and routing concurrently); runs made before that "
        "existed show the sum of their stages instead. It excludes answer generation and SR "
        "creation, which the eval does not run. Jev's numbers can't be measured from a "
        "batched replay; Day 5 measured 3.5–7 s per live call.",
        "",
    ]

    only_a, only_b = [], []
    for rid, ra in a_by.items():
        rb = b_by[rid]
        ok_a = _lenient_match(ra["expected_decision"], ra["decision"])
        ok_b = _lenient_match(rb["expected_decision"], rb["decision"])
        if ok_a and not ok_b:
            only_a.append((ra, rb))
        elif ok_b and not ok_a:
            only_b.append((ra, rb))
    p = sign_test_p(len(only_a), len(only_b))
    lines += [
        "## Paired rows",
        "",
        f"Only A right: **{len(only_a)}** · only B right: **{len(only_b)}** · "
        f"exact sign test p = **{p:.3f}**"
        + (" (not significant at 0.05)" if p >= 0.05 else " (significant at 0.05)"),
        "",
        "| Row | Query | Expected | A | B | rune verdict |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for ra, rb in only_a + only_b:
        verdict = rb.get("classifier") or ra.get("classifier") or {}
        rv = f"{verdict.get('intent')} / {verdict.get('category')}" if verdict else "—"
        q = ra["query"].replace("|", "/").replace("\n", " ")
        q = q if len(q) <= 90 else q[:87] + "…"
        lines.append(
            f"| {ra['id']} | {q} | {ra['expected_decision']} | {ra['decision']} | "
            f"{rb['decision']} | {rv} |"
        )
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("a", type=Path)
    parser.add_argument("b", type=Path)
    parser.add_argument("--out", type=Path, default=None, help="write markdown here")
    parser.add_argument("--title", default="Engine comparison")
    args = parser.parse_args()
    text = render(args.a, load(args.a), args.b, load(args.b), args.title)
    if args.out:
        args.out.write_text(text, encoding="utf-8")
        print(f"Wrote {args.out}")
    else:
        print(text)


if __name__ == "__main__":
    main()
