"""
Central app configuration. Every external dependency (Fireworks, Jev, Qdrant,
Postgres, Redis) reads its settings from here — nothing reaches into
os.environ directly elsewhere in the codebase. Makes it trivial to see
everything this app depends on in one place, and to swap values in tests.
"""

from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

# Project root: this file is src/querydesk/core/config.py, so up four levels.
BASE_DIR = Path(__file__).resolve().parents[3]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # --- Fireworks -------------------------------------------------------
    # Both models the PRD originally named (nomic-embed-text-v1.5 and
    # llama-v3p1-70b-instruct) are no longer served on Fireworks. These are
    # the chosen replacements from what the account actually offers:
    #   qwen3-embedding-8b — the only embedding model available, 4096 dims
    #   minimax-m3         — fastest of eight benchmarked (~1.2s on a RAG
    #                        prompt), which matters for the PRD's 3s p95
    fireworks_api_key: str = ""
    fireworks_chat_model: str = "accounts/fireworks/models/minimax-m3"
    fireworks_embed_model: str = "accounts/fireworks/models/qwen3-embedding-8b"

    # TypeSafe Jev, reached through JevStation (jevstation.com, an independent
    # aggregator — the key is a JevStation key, not an api.typesafe.ai one).
    # Billed per evaluation (one request: 1 credit for <= 5 questions and
    # <= 8,000 chars of state, else 3), so batch messages into one request.
    # Offline comparison only: a live call takes 3.5-7 s against a 500 ms
    # decision budget (docs/jev-notes.md).
    typesafe_api_key: str = ""
    jev_base_url: str = "https://jevstation.com/api/v1"
    jev_model: str = "jev"
    jev_timeout_s: float = 90.0

    # --- Infra -----------------------------------------------------------
    qdrant_url: str = ""
    qdrant_api_key: str = ""
    postgres_dsn: str = ""
    redis_url: str = ""
    # Pool size for the orchestrator's Neon database (sr_requests).
    postgres_pool_max: int = 5

    # --- Dense embeddings ---------------------------------------------------
    # "fireworks" (qwen3-embedding-8b over the network, ~2 s per query) or
    # "local" (fastembed on CPU, ~40 ms). Each needs its own collections and
    # embed_dim (768 for bge-base) — see docs/embedding-trial.md.
    embed_backend: str = "fireworks"
    local_embed_model: str = "BAAI/bge-base-en-v1.5"

    # --- Retrieval -------------------------------------------------------
    qdrant_kb_collection: str = "kb_chunks"
    qdrant_categories_collection: str = "categories"

    # qwen3-embedding-8b emits 4096 dims. ensure_collections() verifies the
    # live model against this rather than trusting it, so changing
    # fireworks_embed_model can't silently create a mismatched collection.
    embed_dim: int = 4096

    # Chunks handed to the LLM as context.
    retrieval_top_k: int = 5
    # Candidates pulled per branch (dense, sparse) before RRF fusion. Wider
    # than top_k so fusion has something to actually rerank.
    retrieval_prefetch_limit: int = 20

    chunk_chars: int = 1200
    chunk_overlap: int = 150
    embed_batch_size: int = 32

    # --- Query-embedding cache (Redis) ------------------------------------
    # Dense query embedding is the slowest step on /chat (~2 s), so repeated
    # messages reuse the cached vector. Only active when REDIS_URL is set; a
    # Redis failure is treated as a miss, never as a failed request.
    query_cache_enabled: bool = True
    query_cache_ttl_s: int = 7 * 24 * 3600

    # --- Slot filling (PRD F4, Day 6) --------------------------------------
    # An open conversation:{user_id} expires after this; the user then starts
    # over. After this many follow-ups with fields still missing, escalate.
    conversation_ttl_s: int = 30 * 60
    conversation_max_follow_ups: int = 2

    # --- Chat history ------------------------------------------------------
    # The last few exchanges per user (history:{user_id} in Redis) so the chat
    # page can reload them and a follow-up like "and for prod?" can be read in
    # context. It holds user text, so it expires on its own.
    history_turns: int = 6
    history_ttl_s: int = 24 * 3600
    # Rewrite a follow-up that leans on earlier turns into a standalone
    # question for search (one extra LLM call, only when the message has a
    # reference word). Off until the eval shows it doesn't hurt routing.
    history_rewrite_enabled: bool = False
    history_rewrite_timeout_s: float = 8.0

    # --- Generation ------------------------------------------------------
    # Every chat model on the account is a reasoning model: hidden reasoning
    # tokens are drawn from the same budget as the answer, so a budget that
    # looks generous for the answer alone can be consumed entirely by
    # reasoning and return empty content. Keep headroom.
    chat_max_tokens: int = 1024
    chat_temperature: float = 0.2

    # Field extraction (SR path) has its own settings: on long messages the
    # model's default reasoning used up all 1024 tokens and returned nothing.
    # Measured with scripts/extraction_eval.py on 89 action rows (2026-12-02):
    # reasoning "none" agreed with the labels 94% (default 91%), never failed
    # (default: 2), p50 2.2 s vs 2.8 s. docs/eval-independent.md.
    # None = the model's default reasoning.
    extraction_max_tokens: int = 1024
    extraction_reasoning_effort: str | None = "none"

    # HTTP timeouts (seconds). The chat call sits on the synchronous /chat path,
    # so keep it close to the latency budget; embedding is longer because
    # ingestion sends large batches.
    chat_timeout_s: float = 60.0
    embed_timeout_s: float = 120.0

    # --- Decision thresholds ---------------------------------------------
    # Compared against the top *dense* cosine similarity, never the fused RRF
    # score (see qdrant_store.hybrid_search). Calibrated on the 60-query eval
    # set — docs/eval-report-v0.md. Re-run the eval before changing them.
    # high: above every out-of-scope score except one near-miss (0.545).
    confidence_high: float = 0.56
    # mid: below every informational question, including error-code lookups
    # (PWD-1407 scores 0.497) that BM25 retrieves correctly but dense rates low.
    confidence_mid: float = 0.49

    # --- Semantic router (PRD F3) ----------------------------------------
    # Cosine similarity of the query to a category description, calibrated in
    # docs/eval-report-v0.md. Below router_min_score the router isn't
    # confident -> escalate. Re-calibrated on the 83-row set (Day 4): every
    # action request scores >= 0.46, and only informational questions (which
    # rules 2/3 answer without the router) fall below; 1/17 out-of-scope
    # messages ("salary credited", 0.477) still clears it.
    router_min_score: float = 0.46
    # The LLM tie-break is off: on the eval set similarity alone picked 49/50
    # categories, the tie-break alone 44/50 at ~1.4s p50. With a 0.00 margin the
    # top-1 category always stands. Kept behind the flag for re-evaluation.
    router_tie_margin: float = 0.00
    router_tie_break_enabled: bool = False

    # --- Decision layer (PRD Day 4) --------------------------------------
    # Which DecisionEngine runs: "rune" (default since 2026-12-03: Fireworks'
    # rune router decides intent + category) or "rules" (signals.py + the
    # embedding router). On a 123-message held-out set rune scored 95% vs 61%
    # with 0% actions answered with an article and the same end-to-end latency
    # (docs/eval-independent.md). If rune fails, that message uses the rules.
    decision_engine: str = "rune"

    # --- rune (Fireworks System One router) -------------------------------
    # Served only on /v1/systemone; ~1.7-3 s per call when probed 2026-12-02.
    rune_model: str = "accounts/fireworks/routers/rune"
    rune_timeout_s: float = 15.0
    # rune's category pick only counts when its probability reaches this, else
    # the message is treated as unroutable (like router_min_score). Calibrated
    # by scripts/rune_calibrate.py on the original set (2026-12-02, run
    # 20261202-112127): the highest value keeping 98% of correct action routes.
    rune_min_category_prob: float = 0.86

    # --- Ticketing service: how the orchestrator reaches it ------------------
    # The ticketing service (src/querydesk_ticketing, contract v1.1):
    # uv run uvicorn querydesk_ticketing.main:app --port 8081
    ticketing_base_url: str = ""
    ticketing_timeout_s: float = 10.0

    # --- Ticketing service: the service's own settings ------------------------
    # Read only by src/querydesk_ticketing. It has its own Postgres database
    # (never the orchestrator's POSTGRES_DSN), applied with
    # `scripts/migrate.py --service ticketing`.
    ticketing_postgres_dsn: str = ""
    ticketing_postgres_pool_max: int = 5
    # Where it posts signed status webhooks: the orchestrator's
    # /webhooks/sr-status. Empty keeps changes in the outbox until it is set.
    ticketing_webhook_url: str = ""
    # Contract v1.1: up to 5 attempts per webhook, backing off 1, 2, 4, 8 s;
    # after that the orchestrator's reconcile poll picks the change up.
    ticketing_webhook_max_attempts: int = 5
    ticketing_webhook_timeout_s: float = 5.0
    # How often the outbox and the UAT revert scheduler run.
    ticketing_worker_interval_s: float = 2.0
    # HTTP Basic password for the approver page (/approve) and for status
    # changes. Empty disables both: nobody can approve an SR.
    ticketing_approver_password: str = ""

    # --- Status notifications (PRD F9, Day 7) -------------------------------
    # Shared with the ticketing service: it signs every status webhook with
    # HMAC-SHA256 of the raw body under this secret. Empty rejects every
    # webhook — an unsigned status change is never accepted.
    webhook_secret: str = ""
    # The Celery beat job that catches webhooks the ticketing service gave up
    # on (PRD: every 10 minutes, GET /sr?updated_since=). Each run looks back
    # `overlap` past the last watermark so a clock skew between the services
    # can't open a gap; with no watermark yet, it looks back `first_lookback`.
    reconcile_interval_s: int = 600
    reconcile_overlap_s: int = 120
    reconcile_first_lookback_s: int = 24 * 3600
    # Stand-in ticketing only (tests/fakes/fake_ticketing.py): where it posts
    # its signed status webhooks, e.g. http://127.0.0.1:8000/webhooks/sr-status.
    stand_in_webhook_url: str = ""

    # --- WhatsApp ------------------------------------------------------------
    # A private one-to-one chat with the bot (docs/whatsapp.md), through one of
    # two providers: "meta" (Meta's WhatsApp Cloud API; its free test number is
    # what the demo uses) or "twilio". WhatsApp is off unless the chosen
    # provider's settings and whatsapp_id_secret are all set.
    whatsapp_provider: str = "meta"
    # Keys the user id derived from a phone number: "wa-" + HMAC(secret, phone).
    # Changing it gives every WhatsApp user a new id (their open SRs stay
    # under the old one).
    whatsapp_id_secret: str = ""

    # Meta's Cloud API (graph.facebook.com). The access token sends messages;
    # the app secret verifies each webhook (X-Hub-Signature-256); the verify
    # token answers Meta's one-off check when the webhook URL is saved.
    meta_access_token: str = ""
    meta_phone_number_id: str = ""
    meta_app_secret: str = ""
    meta_verify_token: str = ""
    meta_graph_version: str = "v23.0"
    meta_timeout_s: float = 10.0

    # Twilio (a paid account: the free trial can't forward inbound messages).
    twilio_account_sid: str = ""
    # Also the key Twilio signs every inbound webhook with (X-Twilio-Signature);
    # an API key can send messages but cannot verify those signatures.
    twilio_auth_token: str = ""
    # The bot's number, e.g. whatsapp:+14155238886 (the Sandbox).
    twilio_whatsapp_from: str = ""
    # The full public URL Twilio posts to, e.g. https://bot.example.com/webhooks/whatsapp.
    # The signature covers it, and behind a proxy or tunnel the request's own
    # URL differs, so it is configured rather than read from the request.
    whatsapp_public_url: str = ""
    twilio_timeout_s: float = 10.0

    # --- Content ---------------------------------------------------------
    kb_dir: Path = BASE_DIR / "data" / "kb"
    categories_file: Path = BASE_DIR / "data" / "categories.json"
    # Rule 6 (tighten-only overrides), owned by this repo.
    decision_rules_file: Path = BASE_DIR / "data" / "decision_rules.json"

    @property
    def embed_model_id(self) -> str:
        """The active dense model's name — anything that names "the model" uses this."""
        if self.embed_backend == "local":
            return self.local_embed_model
        return self.fireworks_embed_model

    @property
    def whatsapp_enabled(self) -> bool:
        if self.whatsapp_provider == "meta":
            required = (
                self.meta_access_token,
                self.meta_phone_number_id,
                self.meta_app_secret,
                self.meta_verify_token,
            )
        elif self.whatsapp_provider == "twilio":
            required = (
                self.twilio_account_sid,
                self.twilio_auth_token,
                self.twilio_whatsapp_from,
                self.whatsapp_public_url,
            )
        else:
            return False
        return all((*required, self.whatsapp_id_secret))


# Single shared instance — import `settings` elsewhere, don't re-instantiate.
settings = Settings()
