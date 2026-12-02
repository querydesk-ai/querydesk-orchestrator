"""
rune (Fireworks' System One router) as the decision layer's classifier.

One evaluation per message, two typed questions about it:

  intent    action / status / information / out_of_scope. Started from the
            criteria Jev was asked; tightened after the independent eval
            (docs/eval-independent.md): "status" is a ticket raised with this
            desk, not a delayed policy, and "out_of_scope" is defined by the
            catalog's own categories.
  category  one of the categories in categories.json, or "none".

It replaces signals.classify() and the embedding router; retrieval's dense
score still decides whether a question can be answered (invariant #1), and
the SR path, extraction and rule 6 are unchanged (RuneEngine in engine.py).
"""

from dataclasses import dataclass, field

from querydesk.core.config import settings
from querydesk.core.errors import LLMError
from querydesk.services import catalog
from querydesk.services.decision.signals import Intent
from querydesk.services.llm import fireworks

NONE = "none"

_STATE_CONTEXT = (
    "A message sent to the internal IT and operations service desk of an insurance company."
)


class RuneError(LLMError):
    """rune answered, but not with a usable choice."""


@dataclass
class RuneVerdict:
    intent: str
    intent_probs: dict[str, float]
    category_id: str | None
    category_prob: float
    category_probs: dict[str, float] = field(default_factory=dict)

    def as_intent(self) -> Intent:
        return Intent(is_action=self.intent == "action", is_status=self.intent == "status")

    def summary(self) -> dict:
        """Compact record for logs and eval results."""
        top = sorted(self.category_probs.items(), key=lambda kv: kv[1], reverse=True)[:2]
        return {
            "intent": self.intent,
            "intent_prob": round(self.intent_probs.get(self.intent, 0.0), 4),
            "category": self.category_id,
            "category_prob": round(self.category_prob, 4),
            "category_top_two": [[c, round(p, 4)] for c, p in top],
        }


INTENTS = ("action", "status", "information", "out_of_scope")


def intent_criteria() -> dict[str, str]:
    topics = "; ".join(c.name for c in catalog.all_categories().values())
    return {
        "action": (
            "The user asks the service desk to DO something for them: reset, unlock, restart, "
            "extend, grant access, change, onboard, process, fix, push through or expedite."
        ),
        "status": (
            "The user asks about the progress of a service request or ticket THEY ALREADY RAISED "
            "WITH THIS SERVICE DESK (an SR or ticket number, 'my request', 'the ticket I "
            "logged'). Asking why a policy, proposal, claim or payment is delayed, or asking the "
            "desk to chase it, is not a status question unless it refers to such a ticket."
        ),
        "information": (
            "The user asks a question to learn how something works, a policy, a timeline or "
            "the steps to follow — no action is requested."
        ),
        "out_of_scope": (
            f"The message is not about any of this desk's topics ({topics}), or is too vague "
            "to tell what is needed."
        ),
    }


def category_criteria() -> dict[str, str]:
    criteria = {c.id: f"{c.name}. {c.description}" for c in catalog.all_categories().values()}
    criteria[NONE] = "None of the above: the message is about something else, or too vague to tell."
    return criteria


def build_questions() -> dict:
    return {
        "intent": {
            "type": "choice",
            "instructions": "What kind of message is state.message?",
            "criteria": intent_criteria(),
        },
        "category": {
            "type": "choice",
            "instructions": "Which service desk category is state.message about?",
            "criteria": category_criteria(),
        },
    }


def _choice(answers: dict, key: str, allowed: set[str]) -> tuple[str, dict[str, float]]:
    answer = answers.get(key)
    if not isinstance(answer, dict) or answer.get("choice") not in allowed:
        raise RuneError(f"rune gave no usable {key!r} answer: {answer!r}")
    probs = answer.get("probabilities") or {}
    return answer["choice"], {k: float(v) for k, v in probs.items()}


def parse(answers: dict) -> RuneVerdict:
    intent, intent_probs = _choice(answers, "intent", set(INTENTS))
    category, category_probs = _choice(answers, "category", set(category_criteria()))
    prob = category_probs.get(category, 0.0)
    chosen = None if category == NONE or prob < settings.rune_min_category_prob else category
    return RuneVerdict(intent, intent_probs, chosen, prob, category_probs)


async def classify(text: str) -> RuneVerdict:
    """Raises an LLMError (FireworksError or RuneError) on any failure."""
    answers = await fireworks.systemone(
        {"context": _STATE_CONTEXT, "message": text}, build_questions()
    )
    return parse(answers)
