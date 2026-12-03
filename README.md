# QueryDesk — Orchestrator

The Python/FastAPI half of **QueryDesk**, an internal AI service desk for an insurance company.
It answers questions the knowledge base covers (citing the source article), turns action requests
into correctly categorised Service Requests (SRs), and notifies the user as each SR moves through
its lifecycle.

## Ownership

QueryDesk is two services behind one API contract. Both now live in this repo:

| Repo | What it does | Owner |
| --- | --- | --- |
| **querydesk-orchestrator** (this repo, `src/querydesk`) | Chat API, hybrid retrieval and cited answers, category router, decision layer, slot filling, small talk, SR confirmation, chat history, ticketing client, signed-webhook receiver, Celery notifications, decision logs, chat page, WhatsApp chat, Docker stack, eval tooling | Orchestrator team |
| **ticketing service** (this repo, `src/querydesk_ticketing`) | Python/FastAPI SR service: its own Postgres database, status state machine and history, idempotent creation, approver page, webhook outbox with retries, UAT auto-revert | Orchestrator team |
| [querydesk-ticketing](https://github.com/querydesk-ai/querydesk-ticketing) | The planned Spring Boot service. Not used: the Python service above implements the same contract | Ticketing team |
| [querydesk-docs](https://github.com/querydesk-ai/querydesk-docs) | PRD, the OpenAPI contract (`openapi.yaml`), `categories.json`, the eval set | Both teams |

The services share nothing but the contract and `categories.json`. Neither reads the other's
database.

## Results

Re-measured on 2026-11-15, 3 runs each, on `main` with every feature in this README
([docs/verification-2026-11-15.md](docs/verification-2026-11-15.md)). The eval set has 94
labelled messages:

| Metric | Result | PRD target |
| --- | --- | --- |
| Routing accuracy (right decision for the message) | **96%**, identical in all 3 runs | ≥ 90% |
| Category accuracy on SR-bound queries | **100%** | ≥ 90% |
| Action requests wrongly answered with an article | **0%** | ≤ 5% |
| Answers supported by the cited article | **18 of 20** (v3) | 18 of 20 |
| Status changes notified within 1 minute | **10 of 10** (v3, median 3.1 s) | 10 of 10 |
| Latency, answer path end to end | **3.6 s p50, 4.4 s p95** ❌ | p95 < 3 s |

The two rows marked v3 are hand-measured and come from
[docs/eval-report-v3.md](docs/eval-report-v3.md). They were not repeated.

**Known limitation: latency.**
- A first-time question spends ~1.5 s embedding (Fireworks qwen3) and ~1.7 s generating
  (p50), which puts the answer path above the 3 s target.
- The figure moves with the network and the providers. v3 measured 7.9 s p95 on 2026-10-17 with
  the same code and models.
- A repeated message hits the Redis query cache and embeds in 30–60 ms.
- A faster local embedding model was trialled and rejected, because it routed worse
  ([docs/embedding-trial.md](docs/embedding-trial.md)). For this product, routing quality comes
  first.

**The 96% is in-sample.** The 94-message set was written by the people who tuned the rules. On
blind messages written by an LLM that never saw the KB or the rules, the rule engine scores 61%:
it calls almost every polite or long question an action and opens an SR for it. A second
decision engine, **rune** (Fireworks' System One router), scores **95%** on a held-out set of 123
such messages, with 0% of actions answered with an article and the same end-to-end latency
(3.6 s vs 3.7 s p50). **rune is the default since 2026-12-03** (`decision_engine=rune`;
[docs/eval-independent.md](docs/eval-independent.md)). If a rune call fails, that message is
decided by the rules, so an outage degrades accuracy but never fails a message.

| Held-out set (123 blind messages) | rules | rune (default) |
| --- | --- | --- |
| Routing accuracy | 61% | **95%** |
| … informational / status / out of scope | 0% / 53% / 68% | 93% / 100% / 96% |
| Action requests answered with an article | 2% | **0%** |
| Message → decision, p50 / p95 | 3.7 / 4.6 s | 3.6 / 4.9 s |

**Without Redis, a complete request goes to the desk.** The confirm step keeps the pending SR in
Redis. If it can't be saved, the bot doesn't ask for a "yes" it couldn't act on. An SR is never
raised unconfirmed, so the request escalates instead: it's recorded in `sr_requests` with its
category and fields, and the reply says so.

## Architecture

```mermaid
flowchart LR
    U[User / chat page] -->|POST /chat| API[FastAPI<br/>pipeline.handle_message]
    API -->|conversation, history, query cache| R[(Upstash Redis)]
    API -->|embed query, generate answer| FW[Fireworks<br/>qwen3-embedding-8b · minimax-m3]
    API -->|hybrid search, router| Q[(Qdrant Cloud<br/>kb_chunks · categories)]
    API -->|POST /sr + Idempotency-Key<br/>GET /sr| T[Ticketing service<br/>querydesk_ticketing]
    API -->|sr_requests, decision_logs| PG[(Neon Postgres<br/>sr_orchestrator)]
    WA[WhatsApp user] -->|Meta Cloud API<br/>signed POST /webhooks/whatsapp| WWH[WhatsApp receiver]
    WWH -->|enqueue| R
    W -->|reply, SR updates| META[Meta Graph API] --> WA
    T -->|signed webhook<br/>POST /webhooks/sr-status| WH[Webhook receiver]
    WH -->|enqueue| R
    R -->|task| W[Celery worker]
    W -->|notifications| PG
    B[Celery beat<br/>every 10 min] -->|reconcile: GET /sr?updated_since| T
    U -->|GET /notifications every 10 s| API
```

**One message, start to finish:**

1. **Small talk is answered first.** A message that is only a greeting, thanks, goodbye, "what
   can you do?" or a bare "ok" gets a fixed reply. It triggers no search, no LLM call and no
   SR record.
2. **Slot filling next.** If a slot-filling conversation is open, the reply fills the missing
   fields. There's no search.
3. **Then status questions.** A status question ("status of my requests") is answered from the
   ticketing service, also without a search.
4. **Otherwise, a fresh message:**
   - It's embedded once.
   - Hybrid search (dense + BM25) and the category router run at the same time.
   - A rule engine picks exactly one decision:
     - **answer**, from the retrieved chunks with citations;
     - **raise an SR**, with an idempotency key;
     - **ask for the missing fields**;
     - **escalate** to the service desk.
5. **An SR is never raised on the message that completes it.** The user sees the category and
   details and confirms with a "yes". A "no" or "cancel" drops it, and a correction shows the
   details again.
6. **Status changes come back asynchronously.** Each one arrives as a signed webhook, a Celery
   worker writes it once, and the chat page shows it. A WhatsApp user also gets it in their chat.
7. **Every decision is recorded.** It goes to one `querydesk.decision` log line and to a
   `decision_logs` row in Postgres (PRD F10). The write runs in the background and never slows
   the reply.

The last few exchanges per user are kept in Redis (`history:{user_id}`, 24 h), so the chat page
can show the conversation again after a reload. An optional rewrite turns follow-ups like "and
for prod?" into a standalone question before searching. It is off by default
(`history_rewrite_enabled`) until the eval shows routing unchanged.

WhatsApp messages take the same path: the worker runs the same `handle_message()` as `/chat`,
under a `wa-` id derived from the number. The number itself never leaves `whatsapp_users`.

The decision layer is an engine behind an interface (`decision_engine`). `rune`, the default,
asks Fireworks' rune router for the intent and category in one call. The call starts
before embedding, so it runs alongside search, and the dense retrieval score still decides whether
to answer. If rune fails, that message is decided by the rules.

Design details and the invariants that are easy to break are in [CLAUDE.md](CLAUDE.md). The
reasoning behind each change is in the [eval reports](docs/) and the day plans.

## Setup

```bash
# Requires uv: https://docs.astral.sh/uv/
uv sync                          # creates .venv (Python 3.11) from uv.lock, dev tools included

cp .env.example .env
# Fill in FIREWORKS_API_KEY and QDRANT_* at minimum; REDIS_URL, POSTGRES_DSN and WEBHOOK_SECRET
# for slot filling, SR records and notifications. TYPESAFE_API_KEY is only for scripts/jev_compare.py.
```

`.env` must sit in this directory (next to `.env.example`), not inside `src/`.

```bash
uv run scripts/check_services.py    # Qdrant / Redis / Postgres reachability
uv run scripts/migrate.py           # apply migrations/*.sql to Neon (sr_requests, notifications, decision_logs, whatsapp_users)
uv run scripts/ingest.py            # chunk, embed (dense + BM25) and index data/kb into Qdrant
uv run scripts/ingest.py --recreate # only when the collection schema or embedding model changes
```

Re-running ingestion is safe: point ids are deterministic, so chunks update in place.

## Run

The SR path needs the ticketing service (`src/querydesk_ticketing`, contract v1.1). It has its
own Postgres database: set `TICKETING_POSTGRES_DSN`, `TICKETING_WEBHOOK_URL` and
`TICKETING_APPROVER_PASSWORD` in `.env` (see `.env.example`), and `WEBHOOK_SECRET` (the
same value for both services). Then migrate its database once:

```bash
uv run scripts/migrate.py --service ticketing   # once: the ticketing service's tables

# 1. the ticketing service: SRs, approver page, signed status webhooks to the app
uv run uvicorn querydesk_ticketing.main:app --port 8081

# 2. the orchestrator: chat page at http://127.0.0.1:8000/
TICKETING_BASE_URL=http://127.0.0.1:8081 uv run uvicorn querydesk.main:app --reload

# 3. the notification worker (Windows needs --pool=solo; the flags save Upstash commands)
TICKETING_BASE_URL=http://127.0.0.1:8081 uv run celery -A querydesk.worker worker \
  --pool=solo -l info --without-gossip --without-mingle --without-heartbeat

# optional: reconcile lost webhooks every 10 minutes
TICKETING_BASE_URL=http://127.0.0.1:8081 uv run celery -A querydesk.worker beat -l info
```

**Approve SRs** at `http://127.0.0.1:8081/approve` (any user name, the
`TICKETING_APPROVER_PASSWORD`). Approve or reject, start work, resolve or revert, and see
each SR's history. The requester's notification shows up in the chat page within ~10 s.

The ticketing service records every change in a status history and sends each one through
a webhook outbox: 5 attempts with backoff (1, 2, 4, 8 s). A change it couldn't deliver is
caught by the orchestrator's reconcile poll. The in-memory stand-in
(`tests/fakes/fake_ticketing.py`) is still there for tests and for quick runs without a
database.

```bash
curl -X POST http://127.0.0.1:8000/chat -H "Content-Type: application/json" \
  -d '{"user_id":"test","query":"when is my commission credited?"}'
```

Each message gets exactly one `decision` (first match wins):

| Decision | `resolution_type` | When |
| --- | --- | --- |
| `SMALLTALK` | `CONVERSATION` | the whole message is a greeting, thanks, bye, "what can you do?" or a bare ack; fixed reply |
| `STATUS_LOOKUP` | `MANUAL_ESCALATION` | asks about an existing request; answered from the ticketing service |
| `ANSWER` | `RAG` | not an action, top dense score ≥ `confidence_high` |
| `ANSWER_WITH_DISCLAIMER` | `RAG` | not an action, score ≥ `confidence_mid` |
| `CONFIRM_SR` | `AUTO_SR` | an action, router confident, all required fields present → shows the SR and waits for a "yes" |
| `RAISE_SR` | `AUTO_SR` | the user confirmed → `sr_id` (also returned for an SR already open in that category) |
| `COLLECT_DETAILS` | `AUTO_SR` | as above, but fields are missing → asks for them, opens a conversation |
| `ESCALATE` | `MANUAL_ESCALATION` | anything else; recorded in `sr_requests` for the desk |
| `CANCELLED` | `AUTO_SR` | "cancel" ends an open conversation |

The rules behind the decisions:

- **An action request is never answered with an article.**
- **A question the knowledge base doesn't cover escalates** with no sources and no LLM call.
- **Resending a request returns the same SR** (idempotency key), and a user with an open SR in a
  category gets that SR back instead of a second one.
- **Config rules in `data/decision_rules.json` apply last**, and they can only tighten a decision
  (force approval or escalation).

Other endpoints: `GET /health`, `GET /health/ready` (also pings Qdrant), `GET /notifications`,
`POST /notifications/read`, `GET /history` (a user's recent chat; there's no login in v1, so
anyone with the `user_id` can read it), `POST /webhooks/sr-status` (HMAC-signed, for the ticketing service),
`GET`/`POST /webhooks/whatsapp` (Meta's verify check and signed messages).

## Run with Docker

`compose.yaml` runs the orchestrator stack:
- `api` on port 8000;
- `worker`, the notification worker;
- `beat`, which reconciles every 10 minutes;
- a local `redis`;
- `ticketing`, the ticketing service on 8081 (approver page at `/approve`);
- with the `stand-in` profile, the in-memory stand-in on 8082.

Qdrant, Neon and Fireworks stay in the cloud and are read from `.env`. Redis is the local
container, not Upstash, so the demo doesn't spend the free-tier quota.

```bash
cp .env.example .env                                  # then fill it in, as in Setup
docker compose run --rm api python scripts/migrate.py                            # once
docker compose run --rm ticketing python scripts/migrate.py --service ticketing  # once
docker compose up --build          # chat page at http://localhost:8000/
```

- **Approve SRs** at `http://localhost:8081/approve`.
- **Without a ticketing database:** `DOCKER_TICKETING_BASE_URL=http://stand-in:8081 docker
  compose --profile stand-in up --build` uses the in-memory stand-in instead.
- **The BM25 model is baked into the image**, so containers start without downloading it.

The ticketing team's deployment notes are in [docs/docker.md](docs/docker.md): which port to
proxy, and the env vars.

## Deploy to AWS

`compose.prod.yaml` and the `Caddyfile` run the same stack on one EC2 box with automatic HTTPS
from Caddy and a free DuckDNS name, using AWS credits only. The runbook, with the credit and
budget checks and the teardown checklist, is [docs/aws-deploy.md](docs/aws-deploy.md).

**Status:** the box has been torn down and its Elastic IP released, which cannot be undone. To
redeploy, allocate a new Elastic IP, point the DuckDNS A record at it **before** starting Caddy,
and update any Neon or Qdrant IP allowlist; see "Redeploy after teardown" in the runbook.

## WhatsApp

Users can also chat with the bot on WhatsApp, through Meta's WhatsApp Cloud API (its free test
number) or Twilio. Each user has a private one-to-one chat with the same answers, SRs and status
questions as the chat page, and gets SR updates in the same chat. It is off unless the WhatsApp
variables in `.env.example` are set.

For a local test, `docker compose --profile tunnel up -d` adds an ngrok tunnel
for Meta's webhook. Setup, the Meta account checklist (a permanent token, a card on the account)
and troubleshooting are in [docs/whatsapp.md](docs/whatsapp.md).

**Status:** live-tested end to end up to Meta. Messages arrive, are verified and answered, and Meta
accepts the reply. Delivery to the phone is blocked on Meta's side: the WhatsApp Business Account
is restricted ("Before you can begin messaging, you will need to verify your business"), and
Meta then reports `131031 Business Account locked` for each reply. Verification needs business
documents (GST number, legal documents), which this learning project doesn't have, so the lock
won't clear on its own. The Twilio sandbox was tried and did not work for custom replies. The chat
page runs the same pipeline and is not affected.

## Roadmap

- **v1.0:** deploy ([docs/task.md](docs/task.md), Day 10). The orchestrator-only AWS box with
  Caddy and DuckDNS is built and documented ([docs/aws-deploy.md](docs/aws-deploy.md)) but is
  currently torn down. Putting it behind the ticketing team's Nginx instead is still open.
  `v0.9.0` is the pre-deploy baseline; `v0.10.0` adds the independent eval and the rune trial.
- **Before switching to rune:** review both independent sets' labels, re-run on real
  `decision_logs` messages, and decide what a Fireworks outage should do.
- **After v1:** a universal ticketing connector, so QueryDesk can front ServiceNow or Jira Service
  Management through one engine plus a YAML spec per platform
  ([docs/plan-connectors.md](docs/plan-connectors.md)).

## Tests

The suite is fully offline: Fireworks and Jev are mocked with `respx`, Qdrant is monkeypatched,
Redis is `fakeredis`, and the ticketing stand-in runs in-process. It needs no API key and no
running services.

```bash
uv run pytest -q
uv run ruff check . && uv run ruff format --check .
```

CI runs lint, format check, the tests and a gitleaks secrets scan on every push.

The last full live check was on 2026-11-15. The app, the stand-in and the Celery worker ran
against the real cloud services, and every chat flow was driven over HTTP and in the chat page:
small talk, answers, confirm → raise, duplicates, slot filling, corrections, cancel, status,
history, notifications, and webhook replay and bad signatures. All 31 checks passed. The run
also found a gap when Redis is down, which is now fixed. The checklist and results are in
[docs/verification-2026-11-15.md](docs/verification-2026-11-15.md).

## Eval

The eval set (`eval/eval_set.jsonl`, 94 labelled messages; its source of truth is
`querydesk-docs`) calibrates the thresholds and measures the decision layer against live
services:

```bash
uv run scripts/eval_run.py                  # writes eval/results/<timestamp>.jsonl
uv run scripts/eval_report.py               # docs/eval-report-latest.md + threshold proposals
uv run scripts/eval_report.py --out docs/eval-report-vN.md --title "Eval report vN"
```

The 94-message set is in-sample (see [Results](#results)). Two independent sets test the
decision layer on messages its authors never saw. A blind LLM writes them and the labels are
checked by hand against the KB. `eval/independent/` (122 rows) is now a dev set.
`eval/independent-v2/` (123 rows) is held out: don't tune on it.

```bash
uv run scripts/eval_generate.py --out eval/independent-v2 --id-prefix ind2 --style-offset 5
uv run scripts/eval_run.py --set eval/independent-v2/eval_set.jsonl --engine rune
uv run scripts/eval_compare.py A.jsonl B.jsonl --out docs/x.md   # paired, with a sign test
```

The report proposes thresholds but never edits config. Change them deliberately, and record the
decision in the published report.

## Layout

```
src/querydesk/
  main.py                       # FastAPI app + lifespan (Qdrant check, BM25 warm-up)
  worker.py                     # Celery app: notify, reconcile, WhatsApp message + send tasks
  core/config.py                # all settings — nothing else reads the environment
  core/errors.py                # UpstreamError family → HTTP 502
  api/routes/                   # chat, health, history, notifications, webhooks, whatsapp
  static/index.html             # the one-file chat page
  models/schemas.py             # request/response shapes, Decision, ResolutionType
  eval/                         # eval-set schema, calibration, report rendering
  services/
    pipeline.py                 # the whole /chat flow
    conversation.py             # slot-filling state in Redis
    history.py                  # recent chat per user in Redis
    query_rewrite.py            # follow-up → standalone question (off by default)
    status.py                   # status answers
    rag.py                      # retrieve() + generate() a grounded answer
    catalog.py                  # the only app-code reader of categories.json
    llm/fireworks.py            # Fireworks (LLM + embeddings)
    llm/local_embed.py          # local fastembed dense model (trialled, off by default)
    llm/jev.py                  # Jev via JevStation (offline comparison only)
    retrieval/                  # embedding entry point, query embedding + cache, Qdrant, BM25, chunking
    routing/router.py           # top-two categories + whether it's confident
    decision/                   # small talk, signals, field extraction, rule 6, rule + rune engines
    ticketing/client.py         # the only module that talks to the ticketing service
    notifications/              # HMAC signing, the idempotent status-change handler
    messaging/                  # WhatsApp: identity, formatting, inbound, Meta and Twilio clients
    state/                      # Redis and Postgres access
src/querydesk_ticketing/        # the ticketing service: API, state machine, Postgres store,
                                #   outbox + revert worker, approver page (static/approve.html)
tests/                          # unit/, integration/, fakes/ (stand-in, in-memory ticketing store)
migrations/                     # plain SQL (001–004), applied in order by scripts/migrate.py
migrations/ticketing/           # the ticketing service's own database (migrate.py --service ticketing)
Dockerfile, compose.yaml        # runtime + stand-in images; api, worker, beat, ticketing, redis, tunnel
compose.prod.yaml, Caddyfile    # AWS single-box overlay: Caddy HTTPS in front of the api
data/                           # categories.json, decision_rules.json, kb/ (11 articles)
eval/eval_set.jsonl             # 94 labelled messages
eval/independent*/              # blind-LLM sets: dev (122) and held-out (123), with generation logs
docs/                           # task board, day plans, eval reports, design notes
scripts/                        # ingest, eval, migrate, service checks, Jev and latency comparisons
```
