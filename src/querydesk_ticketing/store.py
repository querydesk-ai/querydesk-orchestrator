"""
Where the ticketing service keeps SRs. `Store` is the interface; `PgStore` is
the only implementation the service runs (its own Postgres database,
TICKETING_POSTGRES_DSN, migrations/ticketing/). Tests use an in-memory one.

Every status change writes the SR, one status-history row and one outbox row
in a single transaction (contract v1.1): a change is never recorded without
its webhook, nor a webhook sent for a change that rolled back.
"""

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol

import asyncpg

from querydesk_ticketing.states import (
    Conflict,
    NotFound,
    Status,
    check_transition,
    event_body,
    iso,
)


@dataclass
class NewSR:
    user_id: str
    category_id: str
    description: str
    requires_approval: bool
    metadata: dict[str, str]
    idempotency_key: str
    revert_at: datetime | None


@dataclass
class OutboxRow:
    id: int
    sr_id: int
    body: str
    attempts: int


class Store(Protocol):
    async def create(self, sr: NewSR, now: datetime) -> tuple[dict, bool]:
        """The SR and True, or the SR this idempotency key created before and False."""
        ...

    async def get(self, sr_id: int) -> dict | None: ...

    async def list_srs(
        self,
        user_id: str | None,
        statuses: set[Status] | None,
        updated_since: datetime | None,
        page: int,
        size: int,
    ) -> tuple[list[dict], int]:
        """One page ordered by (updated_at, id), and the total matching."""
        ...

    async def change_status(
        self,
        sr_id: int,
        target: Status,
        note: str | None,
        changed_by: str | None,
        now: datetime,
        scheduled: bool = False,
    ) -> dict:
        """Raises NotFound, Conflict or BadRequest; else the SR after the change."""
        ...

    async def history(self, sr_id: int) -> list[dict]: ...

    async def due_reverts(self, now: datetime, limit: int) -> list[int]:
        """RESOLVED SRs whose revert_at has passed."""
        ...

    async def claim_outbox(self, max_attempts: int, limit: int, lease_s: float) -> list[OutboxRow]:
        """
        Due, undelivered rows with attempts left, leased for `lease_s` so a
        second worker (or a crash mid-send) doesn't send the same row twice
        at once; a lease that runs out makes the row due again.
        """
        ...

    async def mark_delivered(self, row_id: int, now: datetime) -> None: ...

    async def mark_failed(self, row_id: int, error: str, retry_at: datetime) -> None: ...

    async def close(self) -> None: ...


def sr_dict(row: asyncpg.Record) -> dict:
    """An SR as the API returns it (contract `SR`)."""
    metadata = row["metadata"]
    return {
        "id": row["id"],
        "user_id": row["user_id"],
        "category_id": row["category_id"],
        "description": row["description"],
        "metadata": json.loads(metadata) if isinstance(metadata, str) else dict(metadata),
        "requires_approval": row["requires_approval"],
        "status": row["status"],
        "revert_at": iso(row["revert_at"]),
        "created_at": iso(row["created_at"]),
        "updated_at": iso(row["updated_at"]),
    }


_SR_COLUMNS = """
    id, user_id, category_id, description, metadata, requires_approval, status,
    revert_at, created_at, updated_at
"""

_INSERT_SR = f"""
INSERT INTO service_requests (
    user_id, category_id, description, metadata, requires_approval,
    idempotency_key, revert_at, created_at, updated_at
) VALUES ($1, $2, $3, $4::jsonb, $5, $6, $7, $8, $8)
ON CONFLICT (idempotency_key) DO NOTHING
RETURNING {_SR_COLUMNS}
"""

_INSERT_HISTORY = """
INSERT INTO sr_status_history (sr_id, from_status, to_status, note, changed_by, changed_at)
VALUES ($1, $2, $3, $4, $5, $6)
"""

_INSERT_OUTBOX = "INSERT INTO webhook_outbox (sr_id, body, next_attempt_at) VALUES ($1, $2, $3)"

_CLAIM = """
UPDATE webhook_outbox SET next_attempt_at = now() + make_interval(secs => $3)
WHERE id IN (
    SELECT id FROM webhook_outbox
    WHERE delivered_at IS NULL AND attempts < $1 AND next_attempt_at <= now()
    ORDER BY id
    LIMIT $2
    FOR UPDATE SKIP LOCKED
)
RETURNING id, sr_id, body, attempts
"""


class PgStore:
    def __init__(self, pool: asyncpg.Pool):
        self._pool = pool

    @classmethod
    async def connect(cls, dsn: str, max_size: int = 5) -> "PgStore":
        pool = await asyncpg.create_pool(dsn, min_size=1, max_size=max_size, command_timeout=10)
        return cls(pool)

    async def close(self) -> None:
        await self._pool.close()

    async def create(self, sr: NewSR, now: datetime) -> tuple[dict, bool]:
        async with self._pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(
                _INSERT_SR,
                sr.user_id,
                sr.category_id,
                sr.description,
                json.dumps(sr.metadata),
                sr.requires_approval,
                sr.idempotency_key,
                sr.revert_at,
                now,
            )
            if row is None:
                # The key exists: a replay, or a concurrent twin that won the insert.
                existing = await conn.fetchrow(
                    f"SELECT {_SR_COLUMNS} FROM service_requests WHERE idempotency_key = $1",
                    sr.idempotency_key,
                )
                return sr_dict(existing), False
            await conn.execute(
                _INSERT_HISTORY, row["id"], None, str(Status.PENDING), None, None, now
            )
            return sr_dict(row), True

    async def get(self, sr_id: int) -> dict | None:
        row = await self._pool.fetchrow(
            f"SELECT {_SR_COLUMNS} FROM service_requests WHERE id = $1", sr_id
        )
        return sr_dict(row) if row else None

    async def list_srs(
        self,
        user_id: str | None,
        statuses: set[Status] | None,
        updated_since: datetime | None,
        page: int,
        size: int,
    ) -> tuple[list[dict], int]:
        where, args = [], []
        if user_id is not None:
            args.append(user_id)
            where.append(f"user_id = ${len(args)}")
        if statuses:
            args.append(sorted(str(s) for s in statuses))
            where.append(f"status = ANY(${len(args)}::text[])")
        if updated_since is not None:
            args.append(updated_since)
            where.append(f"updated_at >= ${len(args)}")
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        total = await self._pool.fetchval(f"SELECT count(*) FROM service_requests {clause}", *args)
        rows = await self._pool.fetch(
            f"SELECT {_SR_COLUMNS} FROM service_requests {clause} "
            f"ORDER BY updated_at, id LIMIT ${len(args) + 1} OFFSET ${len(args) + 2}",
            *args,
            size,
            page * size,
        )
        return [sr_dict(r) for r in rows], total

    async def change_status(
        self,
        sr_id: int,
        target: Status,
        note: str | None,
        changed_by: str | None,
        now: datetime,
        scheduled: bool = False,
    ) -> dict:
        async with self._pool.acquire() as conn, conn.transaction():
            # FOR UPDATE: two approvers clicking at once can't both move it.
            row = await conn.fetchrow(
                "SELECT user_id, status, requires_approval FROM service_requests "
                "WHERE id = $1 FOR UPDATE",
                sr_id,
            )
            if row is None:
                raise NotFound(f"SR {sr_id} not found")
            current = Status(row["status"])
            check_transition(current, target, row["requires_approval"], note, scheduled)
            updated = await conn.fetchrow(
                f"UPDATE service_requests SET status = $2, updated_at = $3 WHERE id = $1 "
                f"RETURNING {_SR_COLUMNS}",
                sr_id,
                str(target),
                now,
            )
            await conn.execute(
                _INSERT_HISTORY, sr_id, str(current), str(target), note, changed_by, now
            )
            body = event_body(sr_id, row["user_id"], current, target, note, now)
            await conn.execute(_INSERT_OUTBOX, sr_id, body, now)
            return sr_dict(updated)

    async def history(self, sr_id: int) -> list[dict]:
        rows = await self._pool.fetch(
            "SELECT from_status, to_status, note, changed_by, changed_at "
            "FROM sr_status_history WHERE sr_id = $1 ORDER BY id",
            sr_id,
        )
        return [{**dict(r), "changed_at": iso(r["changed_at"])} for r in rows]

    async def due_reverts(self, now: datetime, limit: int) -> list[int]:
        rows = await self._pool.fetch(
            "SELECT id FROM service_requests WHERE status = 'RESOLVED' "
            "AND revert_at IS NOT NULL AND revert_at <= $1 ORDER BY revert_at LIMIT $2",
            now,
            limit,
        )
        return [r["id"] for r in rows]

    async def claim_outbox(self, max_attempts: int, limit: int, lease_s: float) -> list[OutboxRow]:
        rows = await self._pool.fetch(_CLAIM, max_attempts, limit, float(lease_s))
        return [OutboxRow(r["id"], r["sr_id"], r["body"], r["attempts"]) for r in rows]

    async def mark_delivered(self, row_id: int, now: datetime) -> None:
        await self._pool.execute(
            "UPDATE webhook_outbox SET delivered_at = $2, attempts = attempts + 1, "
            "last_error = NULL WHERE id = $1",
            row_id,
            now,
        )

    async def mark_failed(self, row_id: int, error: str, retry_at: datetime) -> None:
        await self._pool.execute(
            "UPDATE webhook_outbox SET attempts = attempts + 1, last_error = $2, "
            "next_attempt_at = $3 WHERE id = $1",
            row_id,
            error[:500],
            retry_at,
        )


def backoff(attempts_made: int) -> timedelta:
    """Wait before the next attempt: 1, 2, 4, 8 s after the 1st..4th failure."""
    return timedelta(seconds=2 ** max(attempts_made - 1, 0))


__all__ = ["Conflict", "NewSR", "NotFound", "OutboxRow", "PgStore", "Store", "backoff"]
