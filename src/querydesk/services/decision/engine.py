"""
The decision layer: one decision per message (PRD F2).

A `DecisionEngine` is an interface so TypeSafe Jev can replace the rule engine
on Day 5 without touching the pipeline. `RuleEngine` implements the PRD's six
rules, first match wins:

  1. asks about an existing request            -> STATUS_LOOKUP
  2. not an action, has hits, score >= high    -> ANSWER                 (RAG)
  3. not an action, has hits, score >= mid     -> ANSWER_WITH_DISCLAIMER (RAG)
  4. action, router confident                  -> RAISE_SR / COLLECT_DETAILS (AUTO_SR)
  5. anything else                             -> ESCALATE               (MANUAL_ESCALATION)

Rule 4 is narrower than the PRD's wording ("an action, or a score below
mid"): a question we can't answer goes to a person, never to an SR the user
didn't ask for (docs/plan-days-4-5.md).
  6. config rules, applied last, tighten only  -> force approval / force escalation

Scores are the top *dense* similarity, never a fused RRF score (invariant #1).
"""

import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Protocol

from querydesk.core.config import settings
from querydesk.core.errors import LLMError
from querydesk.models.schemas import Decision, ResolutionType
from querydesk.services import catalog
from querydesk.services.catalog import Approval, Category
from querydesk.services.decision import rune
from querydesk.services.decision.extraction import Extraction, extract_fields
from querydesk.services.decision.rules import DecisionRules, load_rules
from querydesk.services.decision.signals import Intent
from querydesk.services.routing.router import RouterResult

log = logging.getLogger(__name__)

Extractor = Callable[[str, Category], Awaitable[Extraction]]
Classifier = Callable[[str], Awaitable[rune.RuneVerdict]]


@dataclass
class DecisionInput:
    query: str
    top_dense_score: float
    has_hits: bool
    router: RouterResult
    intent: Intent
    # What engine.prefetch() returned for this query, started before embedding
    # so a model classifier runs alongside search instead of after it.
    prefetched: "Prefetched | None" = None


@dataclass
class Prefetched:
    """A classifier call made ahead of decide(): its verdict or its error, and its time."""

    verdict: rune.RuneVerdict | None
    error: LLMError | None
    ms: float


@dataclass
class DecisionOutput:
    decision: Decision
    resolution_type: ResolutionType
    rule: int
    engine: str
    category_id: str | None = None
    fields: dict[str, str] = field(default_factory=dict)
    missing_fields: list[str] = field(default_factory=list)
    requires_approval: bool | None = None
    # Why approval was switched on, or an escalation forced (rule 6).
    overrides: list[str] = field(default_factory=list)
    extraction_ok: bool | None = None
    extraction_ms: float | None = None
    # A model classifier's verdict (RuneEngine), and how long it took.
    classifier: dict | None = None
    classifier_ms: float | None = None


class DecisionEngine(Protocol):
    name: str
    # True when the engine's own classifier decides status questions, so the
    # pipeline must not short-circuit them with the rule signals first.
    decides_status: bool

    async def prefetch(self, query: str) -> Prefetched | None:
        """Work that needs only the query, started before embedding. Never raises."""
        ...

    async def decide(self, inp: DecisionInput) -> DecisionOutput: ...

    async def complete_sr(self, category_id: str, fields: dict[str, str]) -> DecisionOutput:
        """
        The SR-path decision for fields collected over several turns: RAISE_SR
        when complete, else COLLECT_DETAILS, with rule 6 applied to the merged
        fields (a prod environment given in a follow-up still needs approval).
        """
        ...


_SR_PATH = {Decision.RAISE_SR, Decision.COLLECT_DETAILS}


class RuleEngine:
    name = "rules"
    decides_status = False

    def __init__(self, extractor: Extractor = extract_fields, rules: DecisionRules | None = None):
        self._extract = extractor
        self._rules = rules if rules is not None else load_rules()

    async def prefetch(self, query: str) -> Prefetched | None:
        return None  # the rule signals are microseconds; nothing to start early

    async def decide(self, inp: DecisionInput) -> DecisionOutput:
        out = await self._first_match(inp)
        return self._tighten(out)

    async def _first_match(self, inp: DecisionInput) -> DecisionOutput:
        router_category = inp.router.category_id if inp.router.confident else None

        # 1. A question about an existing request beats everything else.
        if inp.intent.is_status:
            return DecisionOutput(
                Decision.STATUS_LOOKUP, ResolutionType.MANUAL_ESCALATION, 1, self.name
            )

        if not inp.intent.is_action and inp.has_hits:
            # 2. Confident enough to answer outright.
            if inp.top_dense_score >= settings.confidence_high:
                return DecisionOutput(
                    Decision.ANSWER, ResolutionType.RAG, 2, self.name, router_category
                )
            # 3. Probably covered: answer, but say so and offer an SR.
            if inp.top_dense_score >= settings.confidence_mid:
                return DecisionOutput(
                    Decision.ANSWER_WITH_DISCLAIMER,
                    ResolutionType.RAG,
                    3,
                    self.name,
                    router_category,
                )

        # 4. Heading for an SR — only for an action, and only into a category
        # we're sure of. A question that fell through rules 2-3 escalates.
        if inp.intent.is_action and router_category is not None:
            return await self._sr_path(inp.query, router_category)

        # 5. Not answerable, not routable: a person takes it.
        return DecisionOutput(Decision.ESCALATE, ResolutionType.MANUAL_ESCALATION, 5, self.name)

    async def complete_sr(self, category_id: str, fields: dict[str, str]) -> DecisionOutput:
        required = catalog.get(category_id).required_fields
        extraction = Extraction(
            fields=dict(fields), missing=[name for name in required if name not in fields]
        )
        return self._tighten(self._sr_output(category_id, extraction))

    async def _sr_path(self, query: str, category_id: str) -> DecisionOutput:
        category = catalog.get(category_id)
        start = time.perf_counter()
        extraction = await self._extract(query, category)
        extraction_ms = round((time.perf_counter() - start) * 1000, 1)
        return self._sr_output(category_id, extraction, extraction_ms)

    def _sr_output(
        self, category_id: str, extraction: Extraction, extraction_ms: float | None = None
    ) -> DecisionOutput:
        category = catalog.get(category_id)
        return DecisionOutput(
            decision=Decision.RAISE_SR if extraction.complete else Decision.COLLECT_DETAILS,
            resolution_type=ResolutionType.AUTO_SR,
            rule=4,
            engine=self.name,
            category_id=category_id,
            fields=extraction.fields,
            missing_fields=extraction.missing,
            requires_approval=category.approval is Approval.ALWAYS,
            extraction_ok=extraction.ok,
            extraction_ms=extraction_ms,
        )

    def _tighten(self, out: DecisionOutput) -> DecisionOutput:
        """
        Rule 6. Only ever adds approval or forces an escalation — and only on
        the SR path: forcing a category to a person means its *requests* need
        one, not that its KB articles stop answering questions.
        """
        if out.decision in _SR_PATH and out.category_id in self._rules.force_escalation:
            out.overrides.append(f"force_escalation: {out.category_id}")
            out.decision = Decision.ESCALATE
            out.resolution_type = ResolutionType.MANUAL_ESCALATION
            return out

        if out.decision in _SR_PATH:
            notes = self._rules.approval_notes(out.category_id, out.fields)
            if notes and not out.requires_approval:
                out.requires_approval = True
                out.overrides.extend(notes)
        return out


class RuneEngine(RuleEngine):
    """
    The same rules, with rune (Fireworks' System One router) deciding intent
    and category in place of signals.classify() and the embedding router:

      rune says status       -> STATUS_LOOKUP (rule 1)
      rune says out_of_scope -> ESCALATE (rule 5), whatever retrieval scored
      otherwise              -> rules 2-5 with rune's intent and category,
                                then rule 6

    Retrieval's dense score still gates answers (invariant #1). If rune fails,
    the message is decided by the rule engine's own signals, with an override
    saying so: a classifier outage never fails a message.
    """

    name = "rune"
    decides_status = True

    def __init__(
        self,
        extractor: Extractor = extract_fields,
        rules: DecisionRules | None = None,
        classifier: Classifier = rune.classify,
    ):
        super().__init__(extractor, rules)
        self._classify = classifier

    async def prefetch(self, query: str) -> Prefetched:
        start = time.perf_counter()
        try:
            verdict, error = await self._classify(query), None
        except LLMError as e:
            verdict, error = None, e
        return Prefetched(verdict, error, round((time.perf_counter() - start) * 1000, 1))

    async def decide(self, inp: DecisionInput) -> DecisionOutput:
        pre = inp.prefetched or await self.prefetch(inp.query)
        verdict, classifier_ms = pre.verdict, pre.ms
        if verdict is None:
            log.warning("rune unavailable, deciding with rules: %s", pre.error)
            out = await RuleEngine.decide(self, inp)
            out.overrides.append("rune_unavailable: decided by rules")
            out.classifier_ms = classifier_ms
            return out

        if verdict.intent == "out_of_scope":
            out = DecisionOutput(Decision.ESCALATE, ResolutionType.MANUAL_ESCALATION, 5, self.name)
            out.overrides.append("rune: out_of_scope")
        else:
            routed = RouterResult(
                top_two=inp.router.top_two,
                category_id=verdict.category_id,
                confident=verdict.category_id is not None,
            )
            ruled = DecisionInput(
                query=inp.query,
                top_dense_score=inp.top_dense_score,
                has_hits=inp.has_hits,
                router=routed,
                intent=verdict.as_intent(),
            )
            out = self._tighten(await self._first_match(ruled))
        out.classifier = verdict.summary()
        out.classifier_ms = classifier_ms
        return out


def get_engine(name: str | None = None) -> DecisionEngine:
    name = name or settings.decision_engine
    if name == "rules":
        return RuleEngine()
    if name == "rune":
        return RuneEngine()
    raise ValueError(f"Unknown decision_engine {name!r} (expected 'rules' or 'rune')")
