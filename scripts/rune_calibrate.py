"""
Propose rune_min_category_prob from rune eval runs (invariant #4: calibrated,
not guessed). Never edits config.

Rule: the highest threshold that still keeps KEEP_RATE of the action rows rune
routed to the *right* category, calibrated on the first run given (the
original set, like the other thresholds). Every run is then shown what that
threshold would do: correct routes lost, and wrong routes / out-of-scope
messages it would stop.

Usage:
    uv run scripts/rune_calibrate.py eval/results/rune/<run>.jsonl \
        eval/results/independent-rune/<run>.jsonl
"""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from querydesk.eval import calibration as cal  # noqa: E402

KEEP_RATE = 0.98


def load(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def routed(rows: list[dict]) -> tuple[list[float], list[float]]:
    """(probabilities of correct action routes, of wrong routes incl. out of scope)."""
    right, wrong = [], []
    for r in rows:
        c = r.get("classifier") or {}
        if c.get("intent") != "action" or not c.get("category"):
            continue
        if r["kind"] == "action" and c["category"] == r["category_id"]:
            right.append(c["category_prob"])
        elif c["category"] != r.get("category_id"):
            wrong.append(c["category_prob"])
    return right, wrong


def main(paths: list[Path]) -> None:
    runs = [(p, load(p)) for p in paths]
    right, _ = routed(runs[0][1])
    threshold = cal.highest_threshold_keeping(right, KEEP_RATE)
    print(f"Calibrated on {paths[0].name}: keep {KEEP_RATE:.0%} of correct action routes")
    print(f"  proposed rune_min_category_prob = {threshold:.2f}\n")
    for path, rows in runs:
        right, wrong = routed(rows)
        lost = sum(p < threshold for p in right)
        stopped = sum(p < threshold for p in wrong)
        print(
            f"  {path.parent.name}/{path.name}: correct routes lost {lost}/{len(right)}, "
            f"wrong routes stopped {stopped}/{len(wrong)} "
            f"(wrong-route probs: {sorted(round(p, 2) for p in wrong)})"
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("runs", nargs="+", type=Path, help="calibration run first")
    main(parser.parse_args().runs)
