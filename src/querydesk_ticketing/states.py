"""
The SR status state machine (contract v1.1, PATCH /sr/{id}/status), and the
status webhook body. Pure functions: every store uses them, so the rules live
in one place.

    PENDING     -> APPROVED | REJECTED   when requires_approval
    PENDING     -> IN_PROGRESS           when not requires_approval
    APPROVED    -> IN_PROGRESS
    IN_PROGRESS -> RESOLVED
    RESOLVED    -> REVERTED              the UAT window ended (scheduler), or a
                                         manual revert with a note
"""

import json
from datetime import UTC, datetime
from enum import StrEnum


class Status(StrEnum):
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    IN_PROGRESS = "IN_PROGRESS"
    RESOLVED = "RESOLVED"
    REVERTED = "REVERTED"


CLOSED = frozenset({Status.RESOLVED, Status.REJECTED, Status.REVERTED})
OPEN = frozenset(Status) - CLOSED

_ALWAYS = {
    Status.APPROVED: {Status.IN_PROGRESS},
    Status.IN_PROGRESS: {Status.RESOLVED},
    Status.RESOLVED: {Status.REVERTED},
}

# Who the revert scheduler records as having made the change.
SCHEDULER = "revert-scheduler"


class TicketingError(Exception):
    """Base for errors the API maps to a status code."""

    status_code = 500


class BadRequest(TicketingError):
    status_code = 400


class NotFound(TicketingError):
    status_code = 404


class Conflict(TicketingError):
    status_code = 409


def allowed_targets(current: Status, requires_approval: bool) -> set[Status]:
    if current is Status.PENDING:
        if requires_approval:
            return {Status.APPROVED, Status.REJECTED}
        return {Status.IN_PROGRESS}
    return set(_ALWAYS.get(current, set()))


def check_transition(
    current: Status,
    target: Status,
    requires_approval: bool,
    note: str | None,
    scheduled: bool = False,
) -> None:
    """Raise Conflict for a move the state machine doesn't allow, BadRequest for a bad request."""
    if target not in allowed_targets(current, requires_approval):
        raise Conflict(f"Cannot move {current} -> {target}")
    if target is Status.REVERTED and not scheduled and not (note and note.strip()):
        raise BadRequest("A manual revert needs a note")


def parse_status(value: str) -> Status:
    try:
        return Status(value)
    except ValueError:
        raise BadRequest(f"Unknown status {value!r}") from None


def iso(dt: datetime | None) -> str | None:
    """ISO-8601 in UTC with a Z, as the contract's examples write it."""
    if dt is None:
        return None
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def revert_at(metadata: dict[str, str]) -> datetime | None:
    """
    `metadata.extend_until_at` (ISO-8601 with an offset) sets revert_at. Only a
    time-bound request (the UAT extension) sends it, so no category id is
    named here. A value that isn't a timestamp with an offset is a 400.
    """
    raw = metadata.get("extend_until_at")
    if raw is None:
        return None
    try:
        value = datetime.fromisoformat(raw)
    except ValueError:
        raise BadRequest("metadata.extend_until_at is not an ISO-8601 timestamp") from None
    if value.tzinfo is None:
        raise BadRequest("metadata.extend_until_at needs a UTC offset")
    return value.astimezone(UTC)


def event_body(
    sr_id: int,
    user_id: str,
    from_status: Status,
    to_status: Status,
    note: str | None,
    changed_at: datetime,
) -> str:
    """
    The status webhook body (SRStatusEvent). It is stored in the outbox and
    signed and sent exactly as returned: re-serialising it would change the
    signature.
    """
    return json.dumps(
        {
            "sr_id": sr_id,
            "user_id": user_id,
            "from_status": str(from_status),
            "to_status": str(to_status),
            "note": note,
            "changed_at": iso(changed_at),
        },
        separators=(",", ":"),
    )
