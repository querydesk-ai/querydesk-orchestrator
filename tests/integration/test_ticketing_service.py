"""
The ticketing service (src/querydesk_ticketing) against contract v1.1, offline:
its app in-process over ASGITransport with the in-memory store, the outbox
against a mock receiver, and the orchestrator's own ticketing client talking
to it as it would in production.
"""

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from querydesk.core.config import settings
from querydesk.services.notifications import signing
from querydesk.services.ticketing import client as tk
from querydesk_ticketing import worker
from querydesk_ticketing.main import create_app
from querydesk_ticketing.states import (
    BadRequest,
    Conflict,
    Status,
    allowed_targets,
    check_transition,
    event_body,
    revert_at,
)
from tests.fakes.memory_ticketing_store import FAR_FUTURE, MemoryStore

BASE = "http://ticketing.test"
PASSWORD = "approver-secret"
AUTH = ("approver1", PASSWORD)
# A made-up idempotency key (32 hex characters), built so it never looks like a secret.
KEY = "f" * 32
RESTART = {
    "user_id": "u1",
    "category_id": "it_application_restart",
    "description": "restart the claims app in UAT",
    "requires_approval": False,
    "metadata": {"application": "claims", "environment": "UAT"},
}
UAT = {
    "user_id": "u1",
    "category_id": "it_uat_extension",
    "description": "keep UAT-2 up till 11 PM",
    "requires_approval": True,
    "metadata": {"environment": "UAT-2", "extend_until": "11 PM", "reason": "release testing"},
}


@pytest.fixture
def store():
    return MemoryStore()


@pytest.fixture
def http(store, monkeypatch):
    monkeypatch.setattr(settings, "ticketing_approver_password", PASSWORD)
    app = create_app(store=store, run_worker=False)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE)


def key(n: int) -> str:
    return f"{n:032x}"


async def _create(http, body=RESTART, k=KEY):
    return await http.post("/sr", json=body, headers={"Idempotency-Key": k})


async def _move(http, sr_id, status, note=None, auth=AUTH):
    return await http.patch(f"/sr/{sr_id}/status", json={"status": status, "note": note}, auth=auth)


# --- state machine (pure) -------------------------------------------------------


@pytest.mark.parametrize(
    ("current", "approval", "allowed"),
    [
        (Status.PENDING, True, {Status.APPROVED, Status.REJECTED}),
        (Status.PENDING, False, {Status.IN_PROGRESS}),
        (Status.APPROVED, True, {Status.IN_PROGRESS}),
        (Status.IN_PROGRESS, False, {Status.RESOLVED}),
        (Status.RESOLVED, False, {Status.REVERTED}),
        (Status.REJECTED, True, set()),
        (Status.REVERTED, True, set()),
    ],
)
def test_transitions_match_the_contract_table(current, approval, allowed):
    assert allowed_targets(current, approval) == allowed


def test_a_manual_revert_needs_a_note_but_the_scheduler_does_not():
    with pytest.raises(BadRequest):
        check_transition(Status.RESOLVED, Status.REVERTED, False, "  ")
    check_transition(Status.RESOLVED, Status.REVERTED, False, None, scheduled=True)
    with pytest.raises(Conflict):
        check_transition(Status.PENDING, Status.APPROVED, False, None)


def test_extend_until_at_sets_revert_at_and_rejects_a_naive_time():
    assert revert_at({}) is None
    assert revert_at({"extend_until_at": "2026-12-02T23:00:00+05:30"}) == datetime(
        2026, 12, 2, 17, 30, tzinfo=UTC
    )
    with pytest.raises(BadRequest):
        revert_at({"extend_until_at": "2026-12-02T23:00:00"})
    with pytest.raises(BadRequest):
        revert_at({"extend_until_at": "11 PM"})


def test_event_body_is_the_contracts_example_byte_for_byte():
    # openapi.yaml, webhooks.srStatus: sign exactly these bytes.
    body = event_body(
        1001, "u123", Status.PENDING, Status.APPROVED, None, datetime(2026, 10, 16, 10, tzinfo=UTC)
    )
    assert body == (
        '{"sr_id":1001,"user_id":"u123","from_status":"PENDING","to_status":"APPROVED",'
        '"note":null,"changed_at":"2026-10-16T10:00:00Z"}'
    )


# --- POST /sr -------------------------------------------------------------------


@pytest.mark.anyio
async def test_create_then_replay_returns_the_original_with_200(http):
    first = await _create(http)
    again = await _create(http, {**RESTART, "description": "something else"})

    assert first.status_code == 201
    sr = first.json()
    assert sr["id"] == 1001 and sr["status"] == "PENDING" and sr["revert_at"] is None
    assert sr["created_at"].endswith("Z")
    assert again.status_code == 200
    assert again.json() == sr


@pytest.mark.anyio
async def test_a_closed_sr_is_still_replayed_never_409(http):
    sr_id = (await _create(http)).json()["id"]
    await _move(http, sr_id, "IN_PROGRESS")
    await _move(http, sr_id, "RESOLVED")

    again = await _create(http)

    assert again.status_code == 200
    assert again.json()["status"] == "RESOLVED"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("body", "headers"),
    [
        ({**RESTART, "category_id": "it_coffee_machine"}, {"Idempotency-Key": KEY}),
        (RESTART, {}),
        (RESTART, {"Idempotency-Key": "not-hex"}),
        ({k: v for k, v in RESTART.items() if k != "requires_approval"}, {"Idempotency-Key": KEY}),
        (
            {**UAT, "metadata": {**UAT["metadata"], "extend_until_at": "11 PM"}},
            {"Idempotency-Key": KEY},
        ),
    ],
    ids=["unknown-category", "no-key", "bad-key", "missing-field", "bad-extend-until-at"],
)
async def test_invalid_creates_are_400_with_a_message(http, body, headers):
    resp = await http.post("/sr", json=body, headers=headers)

    assert resp.status_code == 400
    assert resp.json()["message"]


@pytest.mark.anyio
async def test_extend_until_at_is_stored_as_revert_at(http):
    body = {**UAT, "metadata": {**UAT["metadata"], "extend_until_at": "2026-12-02T23:00:00Z"}}

    sr = (await _create(http, body)).json()

    assert sr["revert_at"] == "2026-12-02T23:00:00Z"
    assert sr["requires_approval"] is True  # stored as received


# --- GET /sr, GET /sr/{id} ----------------------------------------------------------


@pytest.mark.anyio
async def test_list_filters_pages_and_orders_by_updated_at(http):
    a = (await _create(http, k=key(1))).json()["id"]
    b = (await _create(http, {**RESTART, "user_id": "u2"}, k=key(2))).json()["id"]
    c = (await _create(http, UAT, k=key(3))).json()["id"]
    await _move(http, a, "IN_PROGRESS")  # a is now the most recently updated

    everyone = (await http.get("/sr", params={"size": 2})).json()
    mine_open = (
        await http.get("/sr", params={"user_id": "u1", "status": "PENDING,IN_PROGRESS"})
    ).json()
    page2 = (await http.get("/sr", params={"size": 2, "page": 1})).json()

    assert [r["id"] for r in everyone["items"]] == [b, c]
    assert everyone["total_items"] == 3 and everyone["total_pages"] == 2
    assert [r["id"] for r in page2["items"]] == [a]
    assert {r["id"] for r in mine_open["items"]} == {a, c}


@pytest.mark.anyio
async def test_updated_since_is_inclusive_and_needs_an_offset(http):
    sr_id = (await _create(http)).json()["id"]
    updated_at = (await http.get(f"/sr/{sr_id}")).json()["updated_at"]

    hit = (await http.get("/sr", params={"updated_since": updated_at})).json()
    naive = await http.get("/sr", params={"updated_since": "2026-01-01T00:00:00"})

    assert [r["id"] for r in hit["items"]] == [sr_id]
    assert naive.status_code == 400


@pytest.mark.anyio
@pytest.mark.parametrize(
    "params", [{"status": "OPEN"}, {"size": 0}, {"size": 201}, {"updated_since": "yesterday"}]
)
async def test_bad_list_parameters_are_400(http, params):
    assert (await http.get("/sr", params=params)).status_code == 400


@pytest.mark.anyio
async def test_get_unknown_sr_is_404(http):
    resp = await http.get("/sr/999999")
    assert resp.status_code == 404
    assert resp.json() == {"message": "SR 999999 not found"}


# --- PATCH /sr/{id}/status ------------------------------------------------------------


@pytest.mark.anyio
async def test_the_full_approval_path_writes_history_and_one_webhook_per_change(http, store):
    sr_id = (await _create(http, UAT)).json()["id"]

    for status in ("APPROVED", "IN_PROGRESS", "RESOLVED"):
        resp = await _move(http, sr_id, status)
        assert resp.status_code == 200 and resp.json()["status"] == status
    reverted = await _move(http, sr_id, "REVERTED", note="window over early")

    assert reverted.json()["status"] == "REVERTED"
    history = await store.history(sr_id)
    assert [(h["from_status"], h["to_status"]) for h in history] == [
        (None, "PENDING"),
        ("PENDING", "APPROVED"),
        ("APPROVED", "IN_PROGRESS"),
        ("IN_PROGRESS", "RESOLVED"),
        ("RESOLVED", "REVERTED"),
    ]
    assert history[1]["changed_by"] == "approver1"  # from Basic auth
    # PENDING is never sent: one webhook per change after creation.
    assert [json.loads(r["body"])["to_status"] for r in store.outbox] == [
        "APPROVED",
        "IN_PROGRESS",
        "RESOLVED",
        "REVERTED",
    ]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("body", "steps", "target", "note", "code"),
    [
        (RESTART, [], "APPROVED", None, 409),  # no approval needed: can't approve
        (UAT, [], "IN_PROGRESS", None, 409),  # needs approval first
        (UAT, ["REJECTED"], "APPROVED", None, 409),  # closed
        (RESTART, ["IN_PROGRESS", "RESOLVED"], "REVERTED", None, 400),  # manual revert, no note
        (RESTART, [], "DONE", None, 400),  # unknown status
    ],
)
async def test_disallowed_changes(http, store, body, steps, target, note, code):
    sr_id = (await _create(http, body)).json()["id"]
    for step in steps:
        await _move(http, sr_id, step)
    before = len(store.outbox)

    resp = await _move(http, sr_id, target, note)

    assert resp.status_code == code
    assert len(store.outbox) == before  # a refused change sends nothing


@pytest.mark.anyio
async def test_status_changes_need_the_approver_password(http, monkeypatch):
    sr_id = (await _create(http, UAT)).json()["id"]

    assert (await _move(http, sr_id, "APPROVED", auth=None)).status_code == 401
    assert (await _move(http, sr_id, "APPROVED", auth=("x", "wrong"))).status_code == 401
    monkeypatch.setattr(settings, "ticketing_approver_password", "")
    assert (await _move(http, sr_id, "APPROVED")).status_code == 503
    assert (await http.get(f"/sr/{sr_id}")).json()["status"] == "PENDING"


@pytest.mark.anyio
async def test_unknown_sr_status_change_is_404(http):
    assert (await _move(http, 424242, "APPROVED")).status_code == 404


# --- approver page ---------------------------------------------------------------


@pytest.mark.anyio
async def test_approver_page_and_list_need_auth_and_show_next_steps(http):
    await _create(http, UAT)

    assert (await http.get("/approve")).status_code == 401
    page = await http.get("/approve", auth=AUTH)
    listed = (await http.get("/approve/srs", auth=AUTH)).json()["items"]

    assert page.status_code == 200 and "QueryDesk approvals" in page.text
    assert listed[0]["next"] == ["APPROVED", "REJECTED"]
    assert listed[0]["category_name"] == "UAT extension past 9 PM"


@pytest.mark.anyio
async def test_approver_page_never_builds_html_from_sr_text(http):
    page = (await http.get("/approve", auth=AUTH)).text
    assert "innerHTML" not in page


# --- worker: outbox and reverts ------------------------------------------------------


class Receiver:
    """The orchestrator's webhook endpoint: answers `codes` in turn, records requests."""

    def __init__(self, *codes: int):
        self.codes = list(codes)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        code = self.codes.pop(0) if self.codes else 202
        if code == 0:
            raise httpx.ConnectError("connection refused")
        return httpx.Response(code)


@pytest.fixture
def webhook(monkeypatch):
    monkeypatch.setattr(settings, "webhook_secret", "dev-secret")
    monkeypatch.setattr(
        settings, "ticketing_webhook_url", "http://orchestrator.test/webhooks/sr-status"
    )


@pytest.mark.anyio
async def test_outbox_delivers_a_signed_body_once(http, store, webhook):
    sr_id = (await _create(http)).json()["id"]
    await _move(http, sr_id, "IN_PROGRESS")
    receiver = Receiver(202)

    async with httpx.AsyncClient(transport=httpx.MockTransport(receiver)) as client:
        assert await worker.deliver_outbox(store, client, settings.ticketing_webhook_url) == (1, 0)
        assert await worker.deliver_outbox(store, client, settings.ticketing_webhook_url) == (0, 0)

    sent = receiver.requests[0]
    assert sent.content.decode() == store.outbox[0]["body"]
    assert signing.verify(sent.content, sent.headers["X-Signature"])
    assert json.loads(sent.content)["to_status"] == "IN_PROGRESS"


@pytest.mark.anyio
async def test_outbox_backs_off_then_gives_up_after_five_attempts(http, store, webhook):
    sr_id = (await _create(http)).json()["id"]
    await _move(http, sr_id, "IN_PROGRESS")
    receiver = Receiver(500, 0, 503, 500, 500, 202)
    row = store.outbox[0]

    async with httpx.AsyncClient(transport=httpx.MockTransport(receiver)) as client:
        await worker.deliver_outbox(store, client, settings.ticketing_webhook_url)
        first_retry = row["next_attempt_at"]
        # Not due yet: a pass before the backoff ends sends nothing.
        store.clock = first_retry - timedelta(milliseconds=1)
        assert await worker.deliver_outbox(store, client, settings.ticketing_webhook_url) == (0, 0)
        store.clock = FAR_FUTURE
        for _ in range(6):
            await worker.deliver_outbox(store, client, settings.ticketing_webhook_url)

    assert len(receiver.requests) == 5  # 5 attempts in total, never a 6th
    assert row["attempts"] == 5 and row["delivered_at"] is None
    assert row["last_error"] == "HTTP 500"


def test_backoff_doubles():
    from querydesk_ticketing.store import backoff

    assert [backoff(n).total_seconds() for n in (1, 2, 3, 4)] == [1, 2, 4, 8]


@pytest.mark.anyio
async def test_scheduler_reverts_an_ended_uat_window_and_notifies(http, store):
    past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    future = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    ended = (
        await _create(
            http, {**UAT, "metadata": {**UAT["metadata"], "extend_until_at": past}}, k=key(1)
        )
    ).json()["id"]
    running = (
        await _create(
            http, {**UAT, "metadata": {**UAT["metadata"], "extend_until_at": future}}, k=key(2)
        )
    ).json()["id"]
    for sr_id in (ended, running):
        for status in ("APPROVED", "IN_PROGRESS", "RESOLVED"):
            await _move(http, sr_id, status)

    assert await worker.run_reverts(store) == 1
    assert await worker.run_reverts(store) == 0  # idempotent

    assert (await http.get(f"/sr/{ended}")).json()["status"] == "REVERTED"
    assert (await http.get(f"/sr/{running}")).json()["status"] == "RESOLVED"
    last = (await store.history(ended))[-1]
    assert last["changed_by"] == "revert-scheduler"
    assert json.loads(store.outbox[-1]["body"])["to_status"] == "REVERTED"


# --- the orchestrator's client against the real service ----------------------------------


@pytest.mark.anyio
async def test_orchestrator_client_round_trip(store, monkeypatch):
    """create (with key), replay, duplicate check and reconcile listing, as /chat uses them."""
    monkeypatch.setattr(settings, "ticketing_base_url", BASE)
    monkeypatch.setattr(settings, "ticketing_approver_password", PASSWORD)
    app = create_app(store=store, run_worker=False)
    monkeypatch.setattr(
        tk,
        "_make_client",
        lambda: httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE),
    )
    sr = tk.SRCreate(**RESTART)
    k = tk.idempotency_key(sr.user_id, sr.category_id, sr.metadata)

    created = await tk.create_sr(sr, k)
    replay = await tk.create_sr(sr, k)
    open_srs = await tk.list_open_srs("u1")
    since = await tk.list_updated_since(datetime.now(UTC) - timedelta(minutes=5))

    assert created.id == replay.id == "1001"
    assert not created.replayed and replay.replayed
    assert [s.id for s in open_srs] == [created.id]
    assert [s.id for s in since] == [created.id]
