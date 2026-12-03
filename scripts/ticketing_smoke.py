"""
Live check of the ticketing service's SQL (src/querydesk_ticketing/store.py)
against its real database, TICKETING_POSTGRES_DSN. The offline tests use an
in-memory store; this is what proves the SQL. It writes a few SRs under the
user id `smoke-<timestamp>` and leaves them (SR ids are never reused, so
deleting them would gain nothing).

    uv run scripts/ticketing_smoke.py
"""

import asyncio
import json
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from querydesk.core.config import settings  # noqa: E402
from querydesk_ticketing.states import BadRequest, Conflict, NotFound, Status  # noqa: E402
from querydesk_ticketing.store import NewSR, PgStore  # noqa: E402

FAILURES: list[str] = []


def check(name: str, ok: bool) -> None:
    print(f"  {'PASS' if ok else 'FAIL'}  {name}")
    if not ok:
        FAILURES.append(name)


async def expect(name: str, exc: type[Exception], coro) -> None:
    try:
        await coro
    except exc:
        check(name, True)
        return
    check(name, False)


async def main() -> int:
    if not settings.ticketing_postgres_dsn:
        print("TICKETING_POSTGRES_DSN missing from .env")
        return 1
    store = await PgStore.connect(settings.ticketing_postgres_dsn)
    user = f"smoke-{int(time.time())}"
    stamp = f"{int(time.time() * 1000):x}"

    def new(n: int, approval: bool, revert: datetime | None = None) -> NewSR:
        return NewSR(
            user_id=user,
            category_id="it_uat_extension" if approval else "it_application_restart",
            description=f"smoke test {n}",
            requires_approval=approval,
            metadata={"environment": "UAT-2"},
            idempotency_key=f"{stamp}{n:x}".rjust(32, "0")[-32:],
            revert_at=revert,
        )

    try:
        t0 = datetime.now(UTC)
        print("create / replay")
        a, created = await store.create(new(1, False), datetime.now(UTC))
        check("create returns a new SR, PENDING, id >= 1001", created and a["id"] >= 1001)
        again, created_again = await store.create(new(1, False), datetime.now(UTC))
        check("same key replays the original", not created_again and again == a)
        twins = await asyncio.gather(
            *(store.create(new(2, True), datetime.now(UTC)) for _ in range(5))
        )
        check(
            "5 concurrent creates with one key make exactly one SR",
            sum(c for _, c in twins) == 1 and len({r["id"] for r, _ in twins}) == 1,
        )
        b = twins[0][0]
        check("metadata round-trips as a dict", b["metadata"] == {"environment": "UAT-2"})

        print("state machine")
        await expect(
            "approve a no-approval SR -> Conflict",
            Conflict,
            store.change_status(a["id"], Status.APPROVED, None, "smoke", datetime.now(UTC)),
        )
        await expect(
            "unknown SR -> NotFound",
            NotFound,
            store.change_status(999_999_999, Status.APPROVED, None, "smoke", datetime.now(UTC)),
        )
        for target in (Status.APPROVED, Status.IN_PROGRESS, Status.RESOLVED):
            b = await store.change_status(b["id"], target, None, "smoke", datetime.now(UTC))
        check("approval path reaches RESOLVED", b["status"] == "RESOLVED")
        await expect(
            "manual revert without a note -> BadRequest",
            BadRequest,
            store.change_status(b["id"], Status.REVERTED, None, "smoke", datetime.now(UTC)),
        )
        racers = await asyncio.gather(
            *(
                store.change_status(a["id"], Status.IN_PROGRESS, None, f"r{i}", datetime.now(UTC))
                for i in range(4)
            ),
            return_exceptions=True,
        )
        check(
            "4 concurrent identical moves: one wins, 3 get Conflict",
            sum(isinstance(r, dict) for r in racers) == 1
            and sum(isinstance(r, Conflict) for r in racers) == 3,
        )

        print("history")
        hist = await store.history(b["id"])
        check(
            "history has creation + 3 changes, in order",
            [h["to_status"] for h in hist] == ["PENDING", "APPROVED", "IN_PROGRESS", "RESOLVED"],
        )

        print("list")
        items, total = await store.list_srs(user, None, None, 0, 50)
        check(
            "lists both of this run's SRs",
            total == 2 and {r["id"] for r in items} == {a["id"], b["id"]},
        )
        items, total = await store.list_srs(user, {Status.IN_PROGRESS}, None, 0, 50)
        check("status filter", [r["id"] for r in items] == [a["id"]])
        page0, _ = await store.list_srs(user, None, None, 0, 1)
        page1, _ = await store.list_srs(user, None, None, 1, 1)
        check("paging by (updated_at, id) never repeats", page0[0]["id"] != page1[0]["id"])
        items, _ = await store.list_srs(None, None, t0 - timedelta(seconds=1), 0, 200)
        check("updated_since finds this run's SRs", {a["id"], b["id"]} <= {r["id"] for r in items})
        items, _ = await store.list_srs(user, None, datetime.now(UTC) + timedelta(hours=1), 0, 50)
        check("updated_since in the future finds nothing", items == [])

        print("UAT revert scheduler")
        past = datetime.now(UTC) - timedelta(minutes=1)
        c, _ = await store.create(new(3, True, past), datetime.now(UTC))
        for target in (Status.APPROVED, Status.IN_PROGRESS, Status.RESOLVED):
            await store.change_status(c["id"], target, None, "smoke", datetime.now(UTC))
        due = await store.due_reverts(datetime.now(UTC), 50)
        check("an ended window is due", c["id"] in due)
        reverted = await store.change_status(
            c["id"],
            Status.REVERTED,
            "window ended",
            "revert-scheduler",
            datetime.now(UTC),
            scheduled=True,
        )
        check("scheduled revert works", reverted["status"] == "REVERTED")
        check("and is no longer due", c["id"] not in await store.due_reverts(datetime.now(UTC), 50))

        print("outbox")
        claimed = await store.claim_outbox(5, 200, 30)
        mine = [r for r in claimed if r.sr_id in {a["id"], b["id"], c["id"]}]
        check("one outbox row per change (1 + 3 + 4)", len(mine) == 8)
        body = json.loads(mine[0].body)
        check(
            "outbox body is an SRStatusEvent",
            set(body) == {"sr_id", "user_id", "from_status", "to_status", "note", "changed_at"},
        )
        again = await store.claim_outbox(5, 200, 30)
        check(
            "claimed rows are leased (not claimed twice)",
            not {r.id for r in again} & {r.id for r in mine},
        )
        await store.mark_delivered(mine[0].id, datetime.now(UTC))
        await store.mark_failed(mine[1].id, "HTTP 500", datetime.now(UTC) - timedelta(seconds=1))
        retry = await store.claim_outbox(5, 200, 30)
        check("a failed row is due again after its backoff", mine[1].id in {r.id for r in retry})
        check("its attempt was counted", next(r for r in retry if r.id == mine[1].id).attempts == 1)
        check("a delivered row is never claimed again", mine[0].id not in {r.id for r in retry})
        # Leave this run's rows delivered so a running service doesn't post them.
        for r in mine + [x for x in retry if x.sr_id in {a["id"], b["id"], c["id"]}]:
            await store.mark_delivered(r.id, datetime.now(UTC))
    finally:
        await store.close()

    print(f"\n{'All checks passed' if not FAILURES else f'{len(FAILURES)} FAILED'} (user {user})")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
