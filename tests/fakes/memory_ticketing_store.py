"""
An in-memory `Store` for the ticketing service (src/querydesk_ticketing), so
its API, state machine and outbox can be tested offline. It follows the same
rules as PgStore through querydesk_ticketing.states; only the SQL differs, and
that is checked live (scripts/ticketing_smoke.py).
"""

from datetime import UTC, datetime, timedelta
from itertools import count

from querydesk_ticketing.states import (
    NotFound,
    Status,
    check_transition,
    event_body,
    iso,
)
from querydesk_ticketing.store import NewSR, OutboxRow

FAR_FUTURE = datetime(9000, 1, 1, tzinfo=UTC)


class MemoryStore:
    def __init__(self, first_id: int = 1001):
        self.srs: dict[int, dict] = {}
        self.keys: dict[str, int] = {}
        self.history_rows: list[dict] = []
        self.outbox: list[dict] = []
        self._ids = count(first_id)
        self._outbox_ids = count(1)
        self._times: dict[int, datetime] = {}  # updated_at as datetimes, for filtering
        self.closed = False

    def _public(self, sr_id: int) -> dict:
        record = dict(self.srs[sr_id])
        record["metadata"] = dict(record["metadata"])
        return record

    async def create(self, sr: NewSR, now: datetime) -> tuple[dict, bool]:
        if sr.idempotency_key in self.keys:
            return self._public(self.keys[sr.idempotency_key]), False
        sr_id = next(self._ids)
        self.srs[sr_id] = {
            "id": sr_id,
            "user_id": sr.user_id,
            "category_id": sr.category_id,
            "description": sr.description,
            "metadata": dict(sr.metadata),
            "requires_approval": sr.requires_approval,
            "status": str(Status.PENDING),
            "revert_at": iso(sr.revert_at),
            "created_at": iso(now),
            "updated_at": iso(now),
        }
        self._times[sr_id] = now
        self.keys[sr.idempotency_key] = sr_id
        self.history_rows.append(
            {
                "sr_id": sr_id,
                "from_status": None,
                "to_status": "PENDING",
                "note": None,
                "changed_by": None,
                "changed_at": iso(now),
            }
        )
        return self._public(sr_id), True

    async def get(self, sr_id: int) -> dict | None:
        return self._public(sr_id) if sr_id in self.srs else None

    async def list_srs(self, user_id, statuses, updated_since, page, size):
        matches = sorted(
            (
                sr_id
                for sr_id, r in self.srs.items()
                if (user_id is None or r["user_id"] == user_id)
                and (not statuses or r["status"] in {str(s) for s in statuses})
                and (updated_since is None or self._times[sr_id] >= updated_since)
            ),
            key=lambda i: (self._times[i], i),
        )
        return [self._public(i) for i in matches[page * size : (page + 1) * size]], len(matches)

    async def change_status(self, sr_id, target, note, changed_by, now, scheduled=False):
        if sr_id not in self.srs:
            raise NotFound(f"SR {sr_id} not found")
        record = self.srs[sr_id]
        current = Status(record["status"])
        check_transition(current, target, record["requires_approval"], note, scheduled)
        record["status"] = str(target)
        record["updated_at"] = iso(now)
        self._times[sr_id] = now
        self.history_rows.append(
            {
                "sr_id": sr_id,
                "from_status": str(current),
                "to_status": str(target),
                "note": note,
                "changed_by": changed_by,
                "changed_at": iso(now),
            }
        )
        self.outbox.append(
            {
                "id": next(self._outbox_ids),
                "sr_id": sr_id,
                "body": event_body(sr_id, record["user_id"], current, target, note, now),
                "attempts": 0,
                "next_attempt_at": now,
                "delivered_at": None,
                "last_error": None,
            }
        )
        return self._public(sr_id)

    async def history(self, sr_id: int) -> list[dict]:
        return [
            {k: v for k, v in h.items() if k != "sr_id"}
            for h in self.history_rows
            if h["sr_id"] == sr_id
        ]

    async def due_reverts(self, now: datetime, limit: int) -> list[int]:
        due = [
            i
            for i, r in self.srs.items()
            if r["status"] == "RESOLVED"
            and r["revert_at"] is not None
            and datetime.fromisoformat(r["revert_at"]) <= now
        ]
        return due[:limit]

    async def claim_outbox(self, max_attempts: int, limit: int, lease_s: float) -> list[OutboxRow]:
        # The tests run one worker pass at a time, so "now" is any time: every
        # undelivered row with attempts left whose retry time has come is due.
        claimed = []
        for row in self.outbox:
            if len(claimed) == limit:
                break
            if row["delivered_at"] is None and row["attempts"] < max_attempts:
                if row["next_attempt_at"] <= self.clock:
                    claimed.append(OutboxRow(row["id"], row["sr_id"], row["body"], row["attempts"]))
                    row["next_attempt_at"] = self.clock + timedelta(seconds=lease_s)
        return claimed

    async def mark_delivered(self, row_id: int, now: datetime) -> None:
        row = self._row(row_id)
        row["delivered_at"], row["attempts"], row["last_error"] = now, row["attempts"] + 1, None

    async def mark_failed(self, row_id: int, error: str, retry_at: datetime) -> None:
        row = self._row(row_id)
        row["attempts"] += 1
        row["last_error"] = error
        row["next_attempt_at"] = retry_at

    def _row(self, row_id: int) -> dict:
        return next(r for r in self.outbox if r["id"] == row_id)

    async def close(self) -> None:
        self.closed = True

    # The outbox's notion of "now": tests move it forward to make retries due.
    clock: datetime = FAR_FUTURE
