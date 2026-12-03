# Independent eval set and the rune trial (2026-12-02)

## Why a second eval set

`eval/eval_set.jsonl` (94 rows) was written by the people who wrote the KB, the router descriptions
and `signals.py`, and every threshold and regex was tuned on it. Scores on it are **in-sample**:

- one author's phrasing, ~9 words per message, reusing KB vocabulary (`UAT-2`, `PWD-1403`, `pas-web`);
- no held-out split: thresholds were calibrated on the same rows the rules were fixed against;
- few hard cases: 18 out-of-scope, 6 status, no Hinglish, long, polite-question-that-is-an-action or
  near-miss messages.

## How the independent set was made

`scripts/eval_generate.py` asks a **blind writer** (`minimax-m3` on Fireworks, which is not one of
the engines under test) for messages. Per message it sees only a category's *name*, domain and
required field *names*, what kind of message to write, which fields to state or omit, and a writing
style (typos, Hinglish, formal, long and rambling, jargon, phone-style, frustrated, question-phrased
action, problem-only). It never sees the KB, the router descriptions, `signals.py` or the old rows.
Prompts and raw replies are in `eval/independent/generation/`.

Labels are known by construction (we asked for an action in category X with every field stated),
then checked by hand against the KB:

- **5 relabelled** (kept with `writer_label` + `label_note`): the writer stated a field it was told to
  omit (a proposal number, a policy number), or omitted one it was told to state ("the UAT
  environment" when the KB has six). Labelling rule: an environment that is part of a cluster or
  host name (`claims-uat`, `claims-prod.…`) counts as stated.
- **10 set aside** in `eval/independent/ambiguous.jsonl`, not scored: two reasonable labellers would
  disagree (an app outage with no ask: restart or escalate?).

Result: `eval/independent/eval_set.jsonl`, **122 rows**: 32 RAISE_SR, 21 COLLECT_DETAILS,
29 ANSWER, 15 STATUS_LOOKUP, 25 ESCALATE. **Its labels still need the team's review** before it is
treated as frozen.

## The engines

| Engine | Intent from | Category from | Everything else |
| --- | --- | --- | --- |
| `rules` | `signals.py` regexes | embedding router | rules 2–6, extraction |
| `jev` (Day 5) | Jev via JevStation | embedding router | same (replayed by `jev_compare.py`) |
| `rune` (new) | rune, Fireworks System One | rune (10 categories + none) | same; `out_of_scope` escalates |

`RuneEngine` (`services/decision/engine.py`) asks rune two choice questions in one
`/v1/systemone` call (`services/decision/rune.py`). The dense retrieval score still gates answers
(invariant #1). If rune fails, the message is decided by the rule signals with a
`rune_unavailable` override. A message never fails because of rune.

## Round 1: the engines as they were

Same rows, run before any change below: rules **60%**, rune **85%** on the independent set
(38 vs 7 paired rows, p < 0.001); on the original set rules 96%, rune 95%, Jev 91%. rune's 18
misses were 7 field extraction (shared, incl. 3 empty replies when minimax-m3 spent its 1024-token
budget on reasoning), 4 "policy not issued" read as status, 5 out-of-scope routed, and 2
out-of-scope questions answered.

## Changes after round 1

The independent set's errors were looked at to make these, so **from here on it is a dev set, not a
held-out one**. Each change is a definition or a measured setting, not a fix aimed at one row, and
the original set (untouched by them) is the check.

1. **rune's intent criteria** (`services/decision/rune.py`): "status" is a ticket the user already
   raised *with this desk* (a delayed policy, proposal, claim or payment is not); "out_of_scope" is
   defined by the catalog's own category names. rune no longer uses Jev's criteria.
2. **`rune_min_category_prob = 0.86`**, calibrated by `scripts/rune_calibrate.py` on the
   **original** set: the highest value keeping 98% of correct action routes.
3. **Extraction runs with `reasoning_effort="none"`** (`extraction_reasoning_effort`, own
   `extraction_max_tokens`). `scripts/extraction_eval.py` on all 89 action rows of both sets:

   | Extraction setting | Agrees with label | Empty reply | p50 / p95 |
   | --- | --- | --- | --- |
   | 1024 tokens, default reasoning (before) | 91% | 2 | 2.8 / 5.2 s |
   | 4096 tokens, default reasoning | 93% | 0 | 2.6 / 4.1 s |
   | **1024 tokens, reasoning `none`** | **94%** | **0** | **2.2 / 3.5 s** |
   | 2048 tokens, reasoning `low` | 93% | 1 | 2.9 / 5.3 s |

   All four agree 100% on the original set. Values were spot-checked: as good or more specific;
   free-text `reason`/`issue` fields are longer. Applies to both engines.

## Final results (2026-12-02, identical settings for every run)

| Metric | rules · orig. 94 | Jev · orig. 87 | rune · orig. 94 | rules · indep. 122 | rune · indep. 122 |
| --- | --- | --- | --- | --- | --- |
| **Routing accuracy (PRD ≥ 90%)** | 96% | 91% | 96% | **61%** | **92%** |
| … action | 100% | 89% | 97% | 87% | 89% |
| … informational | 97% | 94% | 94% | 3% | 100% |
| … out of scope | 83% | 88% | 94% | 88% | 84% |
| … status | 100% | — | 100% | 40% | 100% |
| Action answered with an article (≤ 5%) | 0% | 3% | 0% | 2% | 0% |
| Out-of-scope answered | 11% | 12% | 6% | 0% | 4% |
| Right category on the SR path | 100% | 100% | 100% | 96% | 100% |
| Field extraction failed | 0% | 0% | 0% | 0% | 0% |
| **End to end, message → decision, p50 / p95** | 2.6 / 4.5 s | 3.5–7 s per call ¹ | 4.3 / 7.1 s | 3.7 / 5.0 s | 4.5 / 7.8 s |
| … SR-path rows (with extraction), p50 | 3.7 s | — | 5.2 s | 3.8 s | 5.4 s |
| … other rows, p50 | 2.4 s | — | 3.7 s | 2.2 s | 3.7 s |

¹ Jev is a batched cache replay, so it has no per-message timing; Day 5 measured 3.5–7 s per live
JevStation call, on top of embedding.

**End to end** = embed + search + route + decide + extraction + classifier, summed as the eval runs
them one after another. It **excludes answer generation and SR creation**, which the eval does not
run. Median stages on the independent set: embed 1.7 s, search 0.26 s, route 0.2 s, extraction
1.5 s, rune 1.3 s, rule decision ~0 ms.

Paired (exact sign test on rows only one engine got right):

- **Independent, rules vs rune: 2 vs 39, p < 0.001.**
- Original, rules vs rune: 2 vs 2, p = 1.0: a tie, so the round-2 changes cost nothing on the set
  they were not made from.
- Original, Jev vs rune: 2 vs 6, p = 0.29: rune ≥ Jev, not significant.

Full tables: `docs/eval-compare-*.md`.

### rune's 10 remaining misses (independent set)

- **5 field judgments** in extraction: "the UAT environment" (no number) or an omitted field
  accepted as complete (4); an environment only in a cluster name not taken (1). Shared by both
  engines; partly a labelling-rule question.
- **1 cost of the threshold**: "prod env 503, get it back up" routed to restart at p = 0.56 → escalated
  instead of asking for the application.
- **3 out of scope**: reimbursement / claim-settlement status read as SR status (2), VPN failure
  routed to password reset (1).
- **1 out-of-scope question** (`information / none`) answered with a disclaimer from a mid-band
  retrieval score.

### What the rules get wrong

On real-world phrasing the regexes call almost every question an action: 28 of 29 informational
questions and 9 of 15 status chases went to the SR path ("Dear Sir, I would like to understand…",
Hinglish, "pls explain", "I need to know…"). They stay safe on the costly failure, but by opening
SRs nobody asked for.

## Caveats

- **92% is a dev-set score.** Only a fresh blind set (`scripts/eval_generate.py`, new labels) can
  confirm it held-out. The original set did not move (96% → 96%).
- The independent set is one LLM's idea of users: long, formal, "my manager is waiting". Real
  messages from `decision_logs` are the real test.
- 122 rows: one row is 0.8 points.
- The latencies in this table were measured with rune running after search. Round 3 below runs it
  alongside embedding and measures the wall clock.

## Round 3: a fresh held-out set and rune running concurrently

### rune runs alongside embedding

Engines now have `prefetch(query)`. `pipeline._decide_fresh()` starts it before embedding and
collects it after search, so rune's ~1.3–1.8 s call is hidden behind embedding (~1.8–2.2 s) and
search. With `decision_engine=rune` the rules' early status shortcut is skipped and rune decides
status itself (`decides_status`). A rune failure still falls back to the rule signals.
`eval_run.py` now runs messages the same way (prefetch, then search and routing concurrently) and
records the wall clock as `latency_ms.total`.

Same rows (dev set), same verdicts, before and after:

| rune, dev set (122) | sequential | **concurrent** |
| --- | --- | --- |
| Routing accuracy | 92% | 92% |
| End to end p50 / p95 | 4.5 / 7.8 s | **3.5 / 6.1 s** |
| … SR-path rows p50 | 5.4 s | 4.9 s |
| … other rows p50 | 3.7 s | 3.1 s |

Median time the message waited for rune after search: **0 ms**.

### Held-out set v2

`eval/independent-v2/eval_set.jsonl`: 132 new messages from the same blind writer with the
styles shifted (`--style-offset 5`), 0 near-duplicates of round 1. **Labelled before either engine
ran on it**, with the same rules as round 1: 3 relabelled, 9 set aside as ambiguous
(`ambiguous.jsonl`), **123 scored rows** (31 RAISE_SR, 22 COLLECT_DETAILS, 30 ANSWER,
15 STATUS_LOOKUP, 25 ESCALATE). Nothing was tuned on it.

| Held-out v2 (123 rows) | rules | **rune** |
| --- | --- | --- |
| **Routing accuracy (PRD ≥ 90%)** | 61% | **95%** |
| … action | 94% | 94% |
| … informational | 0% | 93% |
| … out of scope | 68% | 96% |
| … status | 53% | 100% |
| Action answered with an article (≤ 5%) | 2% | 0% |
| Out-of-scope answered | 0% | 0% |
| Right category on the SR path | 98% | 100% |
| **End to end p50 / p95 (wall clock)** | 3.7 / 4.6 s | **3.6 / 4.9 s** |
| … SR-path rows p50 | 3.9 s | 4.3 s |
| … other rows p50 | 2.4 s | 2.9 s |

Paired: **only rules right 1, only rune right 43, p < 0.001.** rune's held-out score (95%) is at
least its dev-set score (92%), so the round-2 changes generalised rather than fitted the dev set.
End to end, rune is now about as fast as the rules: it adds ~0.5 s on rows it decides without
extraction, and the rules spend extraction calls on questions they wrongly send to the SR path.

rune's 6 held-out misses: 2 urgent "please explain…" questions read as actions; 2 extraction
judgments ("past 9 PM" accepted as an end time; a phone number accepted without its field);
1 issuance delay with a policy number read as status; 1 underwriting case routed to issuance.

Full tables: `docs/eval-compare-heldout-v2.md`, `docs/eval-compare-rune-concurrency.md`.

### Reproduce round 3

```bash
uv run scripts/eval_generate.py --out eval/independent-v2 --id-prefix ind2 --style-offset 5
uv run scripts/eval_run.py --set eval/independent-v2/eval_set.jsonl --engine rules
uv run scripts/eval_run.py --set eval/independent-v2/eval_set.jsonl --engine rune
uv run scripts/eval_run.py --set eval/independent/eval_set.jsonl --engine rune
uv run scripts/eval_compare.py A.jsonl B.jsonl --out docs/x.md --title "..."
```

The generator draws new messages on every run: the scored set is the committed
`eval/independent-v2/eval_set.jsonl` (git blob `9107cbc5`), not a regenerated draft. Prompts and
raw replies: `eval/independent-v2/generation/20261202-140739/`.

Runs (2026-12-02; `eval/results/` is gitignored, so these stay on the machine that made them):

| Run | File |
| --- | --- |
| held-out v2, rules | `eval/results/independent-v2/20261202-141136.jsonl` |
| held-out v2, rune | `eval/results/independent-v2-rune/20261202-141902.jsonl` |
| dev, rune sequential | `eval/results/independent-rune/20261202-113645.jsonl` |
| dev, rune concurrent | `eval/results/independent-rune/20261202-142638.jsonl` |

All four: 0 retries, 0 extraction failures, 0 rune failures.

## Decision (2026-12-03): rune is the default

`decision_engine` defaults to `rune`, on this evidence: **95% vs 61% on a held-out set**, 0%
actions answered with an article, and no added end-to-end latency. Set `DECISION_ENGINE=rules`
to go back.

Confirmed live the same day: a final end-to-end run with the default settings passed 46/46. It
covered all 10 categories (message → confirm → SR → approver → notifications), small talk, KB
and polite questions, out of scope, slot filling, cancel, status, duplicates, the prod-restart
approval rule and a manual revert. All 35 decisions were made by rune, with no fallbacks.

Still worth doing, not blocking:

1. Review the labels of both independent sets (and their `ambiguous.jsonl` rows).
2. Re-run on a sample of real `decision_logs` messages once there are some.
3. When Fireworks is down, rune falls back to the rule signals per message: safe, but back to
   the rules' 61% behaviour. Watch for `rune_unavailable` overrides in `decision_logs`.
