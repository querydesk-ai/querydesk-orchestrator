"""
The ticketing service's background work, run in its own process every
`ticketing_worker_interval_s` (started by the app's lifespan):

1. **UAT revert scheduler.** A RESOLVED SR whose `revert_at` has passed moves
   to REVERTED, recorded as changed by the scheduler.
2. **Webhook outbox.** Each due row is signed (HMAC-SHA256 of the stored body,
   `X-Signature`) and POSTed to the orchestrator. A 2xx marks it delivered;
   anything else is retried with backoff (1, 2, 4, 8 s), up to
   `ticketing_webhook_max_attempts` attempts. After that the row stays
   undelivered and the orchestrator's reconcile poll picks the change up.

Both are idempotent and safe with several replicas: reverts go through the
same locked transition as an approver's change, and outbox rows are leased.
"""

import asyncio
import logging
from datetime import UTC, datetime

import httpx

from querydesk.core.config import settings
from querydesk.services.notifications import signing
from querydesk_ticketing.states import SCHEDULER, Status, TicketingError
from querydesk_ticketing.store import Store, backoff

log = logging.getLogger(__name__)

BATCH = 50
# How long a claimed outbox row is held before it is due again (a crash mid-send).
LEASE_S = 30.0


def _now() -> datetime:
    return datetime.now(UTC)


async def run_reverts(store: Store) -> int:
    """Revert every RESOLVED SR whose window ended. Returns how many moved."""
    moved = 0
    for sr_id in await store.due_reverts(_now(), BATCH):
        try:
            await store.change_status(
                sr_id,
                Status.REVERTED,
                "The UAT extension window ended",
                SCHEDULER,
                _now(),
                scheduled=True,
            )
            moved += 1
        except TicketingError as e:
            # Someone moved it first (e.g. a manual revert): nothing to do.
            log.info("Revert of SR %s skipped: %s", sr_id, e)
    return moved


async def deliver_outbox(store: Store, client: httpx.AsyncClient, url: str) -> tuple[int, int]:
    """Send every due webhook once. Returns (delivered, failed)."""
    delivered = failed = 0
    rows = await store.claim_outbox(settings.ticketing_webhook_max_attempts, BATCH, LEASE_S)
    for row in rows:
        body = row.body.encode("utf-8")
        headers = {"Content-Type": "application/json", signing.SIGNATURE_HEADER: signing.sign(body)}
        error = None
        try:
            resp = await client.post(url, content=body, headers=headers)
            if resp.status_code >= 300:
                error = f"HTTP {resp.status_code}"
        except httpx.HTTPError as e:
            error = f"{type(e).__name__}: {e}"

        if error is None:
            await store.mark_delivered(row.id, _now())
            delivered += 1
            continue
        attempts = row.attempts + 1
        await store.mark_failed(row.id, error, _now() + backoff(attempts))
        failed += 1
        if attempts >= settings.ticketing_webhook_max_attempts:
            log.error(
                "Webhook for SR %s gave up after %d attempts (%s); reconcile will catch it",
                row.sr_id,
                attempts,
                error,
            )
        else:
            log.warning("Webhook for SR %s failed (attempt %d): %s", row.sr_id, attempts, error)
    return delivered, failed


async def run_once(store: Store, client: httpx.AsyncClient) -> None:
    await run_reverts(store)
    if settings.ticketing_webhook_url:
        await deliver_outbox(store, client, settings.ticketing_webhook_url)


async def run_forever(store: Store) -> None:
    """The loop the app starts. One failed pass (e.g. the database blipped) never stops it."""
    if not settings.ticketing_webhook_url:
        log.warning("TICKETING_WEBHOOK_URL is empty: status webhooks wait in the outbox")
    if not settings.webhook_secret:
        log.warning("WEBHOOK_SECRET is empty: the orchestrator will reject every webhook")
    async with httpx.AsyncClient(timeout=settings.ticketing_webhook_timeout_s) as client:
        while True:
            try:
                await run_once(store, client)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Ticketing worker pass failed; retrying next interval")
            await asyncio.sleep(settings.ticketing_worker_interval_s)
