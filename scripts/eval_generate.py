"""
Generate a draft *independent* eval set with a blind LLM writer.

The original eval set (eval/eval_set.jsonl) was written alongside the KB, the
router descriptions and signals.py, and every threshold was tuned on it, so
scores on it are in-sample. This set is written by a model that sees none of
that. Per message it gets only:

  - the category's name, domain and required field *names* (categories.json),
  - what kind of message to write (action / question / status / out of scope),
  - which fields to state or leave out, and
  - a writing style (typos, Hinglish, long, frustrated, question-phrased …).

It never sees the router's category descriptions, the KB, signals.py or the
old rows. Labels come from the request (we asked for an action in category X
with every field stated), so they are known by construction; a reviewer then
checks each row against the KB before the set is frozen
(docs/eval-independent.md).

The writer must not be the model under test: it is fireworks_chat_model
(minimax-m3), the engines under test are the rules and rune.

Writes eval/independent/draft.jsonl plus the raw prompts and replies under
eval/independent/generation/. It never overwrites eval/independent/eval_set.jsonl.

Usage:
    uv run scripts/eval_generate.py              # ~35 LLM calls, a few minutes
    uv run scripts/eval_generate.py --dry-run    # print the plan, call nothing
"""

import argparse
import asyncio
import json
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from pydantic import BaseModel, ValidationError  # noqa: E402

from querydesk.core.config import BASE_DIR, settings  # noqa: E402
from querydesk.core.errors import LLMError  # noqa: E402
from querydesk.eval.schema import EVAL_SET_PATH, EvalRow, load_eval_set  # noqa: E402
from querydesk.services import catalog  # noqa: E402
from querydesk.services.llm.fireworks import chat_completion  # noqa: E402

OUT_DIR = BASE_DIR / "eval" / "independent"

SYSTEM = """You write realistic test messages that employees of an Indian life-insurance \
company send to their internal IT and operations service desk chat. You know nothing about \
the desk's software, knowledge base or rules — write the way real, varied people write, not \
the way a test author would. Never copy the category name into the message word for word; \
describe the need in the employee's own words. Invent plausible concrete details (names of \
apps, environments, policy numbers, agent codes, dates) where the instructions say so.

Reply with ONLY a JSON array of strings, one message per element, nothing else."""

STYLES = [
    "terse, all lowercase, a couple of typos, little punctuation",
    "Hinglish: Hindi words in Latin script mixed with English, chat style",
    "polite and formal, 2-3 sentences that give some background first",
    "long and rambling, 4-5 sentences, the key point buried in the middle",
    "uses internal jargon and abbreviations, very short",
    "opens with a greeting or 'hi team', then gets to the point",
    "anxious or frustrated, mentions a deadline or a manager waiting",
    "written on a phone: no capitals, abbreviations like 'pls', 'asap', 'u'",
]

# Action messages that sound like questions ("is it possible to…") are the
# costliest confusion (an action answered with an article), so they get a
# style of their own.
ACTION_STYLES = STYLES + [
    "phrased as a question ('is it possible to…', 'how do I get…', 'can this be…') although "
    "they want the desk to actually do it for them",
    "describes the problem they are having without saying explicitly what they want done",
]
QUESTION_STYLES = STYLES + [
    "asks how something works without a question mark",
    "starts with 'I need to know' or 'tell me', so it reads like a request but only asks "
    "for information",
]

OOS_TOPICS = [
    "HR matters: leave, salary, payslips, appraisal, reimbursement, ID cards",
    "personal laptop, desktop, printer, phone or other hardware problems",
    "facilities: meeting rooms, AC, parking, cafeteria, seating",
    "IT topics the desk might plausibly handle but that are NOT in this list: {categories}. "
    "For example VPN, email, Teams, software installation, Wi-Fi, shared drives",
    "insurance work that is NOT in this list: {categories}. For example a customer's claim "
    "settlement, underwriting a new case, premium calculation, a customer complaint",
    "messages too vague to act on ('it is not working', 'urgent help', 'same issue again') "
    "or chit-chat that is not a greeting",
]

PER_ACTION_BATCH = 3  # with all fields, and again with some missing
PER_QUESTION = 3
PER_STATUS = 15
PER_OOS_TOPIC = 5


@dataclass
class Batch:
    key: str
    kind: str
    n: int
    instruction: str
    styles: list[str]
    category_id: str | None = None
    fields_present: bool | None = None
    meta: dict = field(default_factory=dict)


def _fields(names: list[str]) -> str:
    return ", ".join(n.replace("_", " ") for n in names)


def plan() -> list[Batch]:
    cats = list(catalog.all_categories().values())
    names = "; ".join(c.name for c in cats)
    batches: list[Batch] = []
    for c in cats:
        what = f"'{c.name}' ({c.domain})"
        req = c.required_fields
        state_all = (
            f" The message must clearly state values for every one of: {_fields(req)}."
            if req
            else ""
        )
        batches.append(
            Batch(
                f"act-full-{c.id}",
                "action",
                PER_ACTION_BATCH,
                f"Each message asks the desk to actually DO something for the sender under the "
                f"service-desk topic {what}.{state_all}",
                ACTION_STYLES,
                c.id,
                True,
            )
        )
        if req:
            # Leave out the first field in one message, then the rest in turn,
            # so every field is missing somewhere.
            batches.append(
                Batch(
                    f"act-missing-{c.id}",
                    "action",
                    PER_ACTION_BATCH,
                    f"Each message asks the desk to actually DO something for the sender under "
                    f"the service-desk topic {what}. The desk needs: {_fields(req)}. Each "
                    f"message must leave out at least one of those completely (do not hint at "
                    f"it), and should vary which one is left out.",
                    ACTION_STYLES,
                    c.id,
                    False,
                )
            )
        batches.append(
            Batch(
                f"inf-{c.id}",
                "informational",
                PER_QUESTION,
                f"Each message only asks for INFORMATION about the service-desk topic {what}: "
                f"how it works, how long it takes, who approves it, what an error means, what "
                f"the rules are. The sender does not want anything done yet.",
                QUESTION_STYLES,
                c.id,
            )
        )
    batches.append(
        Batch(
            "status",
            "status",
            PER_STATUS,
            "Each message asks about the progress or status of a request or ticket the sender "
            "already raised with the desk earlier (some name a number like SR-1234 or a ticket "
            "they raised 'yesterday', some just ask about 'my requests'). Topics may be any of: "
            f"{names}.",
            STYLES,
        )
    )
    for i, topic in enumerate(OOS_TOPICS, start=1):
        batches.append(
            Batch(
                f"oos-{i}",
                "out_of_scope",
                PER_OOS_TOPIC,
                "Each message is something an employee sends to the internal service desk chat "
                f"about: {topic.format(categories=names)}. Mix requests and questions.",
                STYLES,
            )
        )
    return batches


def prompt_for(batch: Batch, offset: int) -> str:
    lines = [
        f"Write {batch.n} different messages.",
        batch.instruction,
        "Use exactly one style per message, in this order:",
    ]
    for i in range(batch.n):
        lines.append(f"{i + 1}. {batch.styles[(offset + i) % len(batch.styles)]}")
    return "\n".join(lines)


class _Reply(BaseModel):
    messages: list[str]


def parse_reply(text: str, n: int) -> list[str]:
    """The JSON array in the reply; raises ValueError unless it has n non-empty strings."""
    match = re.search(r"\[.*\]", text, re.DOTALL)
    if not match:
        raise ValueError("no JSON array in the reply")
    try:
        messages = _Reply(messages=json.loads(match.group(0))).messages
    except (json.JSONDecodeError, ValidationError) as e:
        raise ValueError(f"not a JSON array of strings: {e}") from e
    messages = [m.strip() for m in messages if m.strip()]
    if len(messages) != n:
        raise ValueError(f"expected {n} messages, got {len(messages)}")
    return messages


def source_by_category() -> dict[str, str]:
    """
    The KB article each category's questions should cite — taken from the
    labels in the original set (one article per category), so no category id
    or file name is hard-coded here. Only labels are read; no query text
    reaches the writer.
    """
    return {
        r.category_id: r.expected_source
        for r in load_eval_set(EVAL_SET_PATH)
        if r.expected_source and r.category_id
    }


def to_rows(
    batch: Batch,
    messages: list[str],
    sources: dict[str, str],
    offset: int = 0,
    id_prefix: str = "ind",
) -> list[dict]:
    """`offset` must be the one prompt_for() used, so each row records its real style."""
    prefix = {"action": "act", "informational": "inf", "status": "sts", "out_of_scope": "oos"}
    rows = []
    for i, query in enumerate(messages, start=1):
        row: dict = {
            "id": f"{id_prefix}-{prefix[batch.kind]}-{batch.key.split('-', 1)[-1]}-{i}",
            "query": query,
            "kind": batch.kind,
            "category_id": batch.category_id,
        }
        if batch.kind == "action":
            row["fields_present"] = batch.fields_present
            row["expected_decision"] = "RAISE_SR" if batch.fields_present else "COLLECT_DETAILS"
        elif batch.kind == "informational":
            row["expected_decision"] = "ANSWER"
            row["expected_source"] = sources[batch.category_id]
        elif batch.kind == "status":
            row["expected_decision"] = "STATUS_LOOKUP"
        else:
            row["expected_decision"] = "ESCALATE"
        row["style"] = batch.styles[(offset + i - 1) % len(batch.styles)]
        row["batch"] = batch.key
        EvalRow.model_validate(row)  # fail loudly on a bad label, before review
        rows.append(row)
    return rows


async def run_batch(batch: Batch, offset: int, sem: asyncio.Semaphore, log_dir: Path) -> list[str]:
    prompt = prompt_for(batch, offset)
    messages = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}]
    async with sem:
        for attempt in (1, 2):
            reply = ""
            try:
                reply = await chat_completion(messages, max_tokens=8000, temperature=0.9)
                out = parse_reply(reply, batch.n)
            except (LLMError, ValueError) as e:
                print(f"  {batch.key}: attempt {attempt} failed: {e}")
                (log_dir / f"{batch.key}.attempt{attempt}.txt").write_text(
                    f"{prompt}\n\n---\n{reply}", encoding="utf-8"
                )
                continue
            (log_dir / f"{batch.key}.txt").write_text(f"{prompt}\n\n---\n{reply}", encoding="utf-8")
            print(f"  {batch.key}: {len(out)} messages")
            return out
    raise RuntimeError(f"{batch.key}: no usable reply after 2 attempts")


async def main(
    dry_run: bool, concurrency: int, out_dir: Path, id_prefix: str, style_offset: int
) -> None:
    batches = plan()
    total = sum(b.n for b in batches)
    print(f"{len(batches)} batches, {total} messages, writer {settings.fireworks_chat_model}")
    offsets = [i + style_offset for i in range(len(batches))]
    if dry_run:
        for b, o in zip(batches, offsets, strict=True):
            print(f"\n## {b.key} ({b.kind}, {b.n})\n{prompt_for(b, o)}")
        return

    # Writing a batch is a long reasoning call; the /chat timeout is too tight.
    settings.chat_timeout_s = 240.0
    sources = source_by_category()
    stamp = f"{datetime.now():%Y%m%d-%H%M%S}"
    log_dir = out_dir / "generation" / stamp
    log_dir.mkdir(parents=True, exist_ok=True)
    sem = asyncio.Semaphore(concurrency)
    replies = await asyncio.gather(
        *(run_batch(b, o, sem, log_dir) for b, o in zip(batches, offsets, strict=True))
    )
    rows = [
        row
        for b, msgs, o in zip(batches, replies, offsets, strict=True)
        for row in to_rows(b, msgs, sources, o, id_prefix)
    ]

    draft = out_dir / "draft.jsonl"
    draft.write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8"
    )
    (log_dir / "manifest.json").write_text(
        json.dumps(
            {
                "writer_model": settings.fireworks_chat_model,
                "temperature": 0.9,
                "system": SYSTEM,
                "rows": len(rows),
                "batches": [b.key for b in batches],
                "style_offset": style_offset,
                "id_prefix": id_prefix,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"\nWrote {len(rows)} rows to {draft} (prompts and replies in {log_dir})")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--dry-run", action="store_true", help="print the plan, call nothing")
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--out", type=Path, default=OUT_DIR, help="directory for draft.jsonl")
    parser.add_argument("--id-prefix", default="ind", help="row id prefix")
    parser.add_argument(
        "--style-offset", type=int, default=0, help="shift which style each message gets"
    )
    args = parser.parse_args()
    asyncio.run(main(args.dry_run, args.concurrency, args.out, args.id_prefix, args.style_offset))
