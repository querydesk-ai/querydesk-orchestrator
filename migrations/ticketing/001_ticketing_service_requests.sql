-- The ticketing service's own database (TICKETING_POSTGRES_DSN), contract v1.1.
-- Applied by: uv run scripts/migrate.py --service ticketing
-- Table names don't overlap the orchestrator's, but the two services should
-- still use separate databases: neither reads the other's tables.

-- SR ids start at 1001 and are never reused (an identity column never hands
-- out a value twice, even after a rollback or a delete).
CREATE TABLE service_requests (
    id                bigint      GENERATED ALWAYS AS IDENTITY (START WITH 1001) PRIMARY KEY,
    user_id           text        NOT NULL,
    category_id       text        NOT NULL,
    description       text        NOT NULL,
    metadata          jsonb       NOT NULL DEFAULT '{}'::jsonb,
    -- Stored as received; never recomputed (the orchestrator applies rule 6).
    requires_approval boolean     NOT NULL,
    status            text        NOT NULL DEFAULT 'PENDING'
        CHECK (status IN ('PENDING', 'APPROVED', 'REJECTED', 'IN_PROGRESS', 'RESOLVED', 'REVERTED')),
    idempotency_key   text        NOT NULL UNIQUE,
    revert_at         timestamptz,
    created_at        timestamptz NOT NULL DEFAULT now(),
    updated_at        timestamptz NOT NULL DEFAULT now()
);

-- Duplicate check (user + open statuses) and the reconcile poll (updated_since, paged).
CREATE INDEX service_requests_user_status ON service_requests (user_id, status);
CREATE INDEX service_requests_updated ON service_requests (updated_at, id);
-- The UAT revert scheduler's only query.
CREATE INDEX service_requests_revert_due ON service_requests (revert_at)
    WHERE status = 'RESOLVED' AND revert_at IS NOT NULL;

-- One row per status change, including creation (from_status NULL -> PENDING).
CREATE TABLE sr_status_history (
    id          bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    sr_id       bigint      NOT NULL REFERENCES service_requests (id),
    from_status text,
    to_status   text        NOT NULL,
    note        text,
    changed_by  text,
    changed_at  timestamptz NOT NULL
);
CREATE INDEX sr_status_history_sr ON sr_status_history (sr_id, id);

-- One row per status webhook, written in the same transaction as the change.
-- `body` is the exact JSON that is signed and sent: never re-serialised.
CREATE TABLE webhook_outbox (
    id              bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    sr_id           bigint      NOT NULL REFERENCES service_requests (id),
    body            text        NOT NULL,
    attempts        integer     NOT NULL DEFAULT 0,
    next_attempt_at timestamptz NOT NULL DEFAULT now(),
    delivered_at    timestamptz,
    last_error      text,
    created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX webhook_outbox_due ON webhook_outbox (next_attempt_at) WHERE delivered_at IS NULL;
