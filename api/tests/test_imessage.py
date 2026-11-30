"""Alerts as iMessages: who gets a text, the outbox the relay reads, and what
happens to a text that is not sent.

The thing that must never happen is an alert that reaches nobody: a text
queued for a relay that is not running, or one that failed and was dropped.
The other is a text to the wrong handle. Every handle here is a fictional
555-01xx number or an example.com address.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select

from turonomics_api.db.models import (
    IMessageOutbox,
    IMessageRelayCheckin,
    Notification,
    PushSubscription,
    Task,
    TaskKind,
    TaskState,
    User,
    Vehicle,
)
from turonomics_api.notify import imessage
from turonomics_api.notify.alerts import Alert
from turonomics_api.notify.dispatch import LOG_ONLY, DispatchResult, dispatch, send_once
from turonomics_api.notify.vapid import generate_private_key

from .conftest import requires_db

TOKEN = "s3cret"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
RELAY_TOKEN = "relay-s3cret"
RELAY = {"Authorization": f"Bearer {RELAY_TOKEN}", "X-Relay-Version": "1.0.0"}

UA_PUBLIC = "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4"
AUTH_SECRET = "BTBZMqHH6r4Tts7J_aSIgg"

PHONE = "+12125550123"
NOW = datetime(2026, 12, 4, 18, 0, tzinfo=UTC)


# ---------------------------------------------------------------------------
# Handles
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("raw", ["+1 212 555 0123", "+1 (212) 555-0123", " +1.212.555.0123 "])
def test_a_phone_number_is_kept_in_international_form(raw: str) -> None:
    assert imessage.normalize_handle(raw) == PHONE


def test_an_email_is_kept_in_lower_case() -> None:
    assert imessage.normalize_handle(" Sam.R@Example.COM ") == "sam.r@example.com"


@pytest.mark.parametrize("raw", ["212 555 0123", "2125550123", "+0 212 555 0123", "+1 555",
                                 "sam@", "@example.com", "sam@example", "call me"])
def test_a_handle_that_could_text_a_stranger_is_refused(raw: str) -> None:
    # Ten digits with no country code is read by the Mac's region; a wrong
    # guess is somebody else's phone.
    with pytest.raises(imessage.BadHandle):
        imessage.normalize_handle(raw)


def test_a_phone_number_is_masked_to_its_last_four_digits() -> None:
    masked = imessage.mask(PHONE)
    assert masked == "••••••••0123"
    assert "555" not in (masked or "") and "212" not in (masked or "")


def test_an_email_is_masked_but_for_its_last_two_letters_and_domain() -> None:
    assert imessage.mask("samantha@example.com") == "••••••ha@example.com"
    assert imessage.mask("al@example.com") == "••@example.com"
    assert imessage.mask(None) is None


# ---------------------------------------------------------------------------
# Choosing the channel
# ---------------------------------------------------------------------------


@pytest.fixture()
def relay(monkeypatch, session) -> IMessageRelayCheckin:
    """A relay that asked for work a moment ago."""
    monkeypatch.setenv("IMESSAGE_RELAY_TOKEN", RELAY_TOKEN)
    row = IMessageRelayCheckin(id=1, seen_at=NOW - timedelta(seconds=30), version="1.0.0")
    session.add(row)
    session.commit()
    return row


@pytest.fixture()
def push(monkeypatch) -> None:
    monkeypatch.setenv("VAPID_PRIVATE_KEY", generate_private_key())
    monkeypatch.setenv("VAPID_SUBJECT", "mailto:ops@example.com")
    monkeypatch.setenv("ASP_ALERT_LEAD_MINUTES", "720,60")


@pytest.fixture()
def no_push(monkeypatch) -> None:
    monkeypatch.delenv("VAPID_PRIVATE_KEY", raising=False)


def _person(session, name: str = "Sam", *, channel: str = "push",
            handle: str | None = PHONE) -> User:
    person = User(display_name=name, imessage_handle=handle, alert_channel=channel)
    session.add(person)
    session.commit()
    return person


def _device(session, person: User | None, endpoint: str = "https://push.example.net/s/a") -> None:
    session.add(PushSubscription(endpoint=endpoint, p256dh=UA_PUBLIC, auth=AUTH_SECRET,
                                 user_id=person.id if person else None))
    session.commit()


def _push_service(seen: list[str], status: int = 201) -> httpx.Client:
    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(status)

    return httpx.Client(transport=httpx.MockTransport(handle))


def _alert(person: User | None, key: str = "task:x:assigned") -> Alert:
    return Alert(dedupe_key=key, title="Clean Jerry — due 4pm", body="Assigned to Sam",
                 url="https://site.example.com/fleet/?car=1",
                 recipient_id=person.id if person else None)


def _send(session, alert: Alert, http: httpx.Client | None = None) -> DispatchResult:
    result = DispatchResult()
    send_once(session, alert, result, now=NOW, http=http)
    session.commit()
    return result


def _outbox(session) -> list[IMessageOutbox]:
    return list(session.scalars(select(IMessageOutbox).order_by(IMessageOutbox.queued_at)))


def _channel(session, key: str = "task:x:assigned") -> str | None:
    return session.scalar(select(Notification.channel).where(Notification.dedupe_key == key))


@requires_db
def test_someone_on_push_is_pushed_and_not_texted(session, relay, push) -> None:
    sam = _person(session, channel="push")
    _device(session, sam)
    seen: list[str] = []
    _send(session, _alert(sam), _push_service(seen))
    assert len(seen) == 1
    assert _outbox(session) == []
    assert _channel(session) == "webpush"


@requires_db
def test_someone_on_imessage_is_texted_and_not_pushed(session, relay, push) -> None:
    sam = _person(session, channel="imessage")
    _device(session, sam)
    seen: list[str] = []
    result = _send(session, _alert(sam), _push_service(seen))
    assert seen == [], "no push alongside a text when they chose iMessage alone"
    [row] = _outbox(session)
    assert row.state == "queued" and row.user_id == sam.id and not row.also_pushed
    assert _channel(session) == "imessage"
    assert result.texts_queued == 1 and result.sent == 1 and result.notes == []


@requires_db
def test_someone_on_both_is_texted_and_pushed(session, relay, push) -> None:
    sam = _person(session, channel="both")
    _device(session, sam)
    seen: list[str] = []
    _send(session, _alert(sam), _push_service(seen))
    assert len(seen) == 1
    [row] = _outbox(session)
    assert row.also_pushed
    assert _channel(session) == "imessage+webpush"


@requires_db
def test_an_alert_for_nobody_in_particular_is_the_operators_push(session, relay, push) -> None:
    _person(session, channel="imessage")
    _device(session, None)
    seen: list[str] = []
    _send(session, _alert(None), _push_service(seen))
    assert len(seen) == 1 and _outbox(session) == []


@requires_db
def test_a_text_is_queued_even_when_push_is_not_set_up(session, relay, no_push) -> None:
    sam = _person(session, channel="imessage")
    _send(session, _alert(sam))
    assert len(_outbox(session)) == 1
    assert _channel(session) == "imessage"


@requires_db
def test_with_no_text_and_no_push_it_is_only_logged(session, no_push) -> None:
    sam = _person(session, channel="push")
    _send(session, _alert(sam))
    assert _outbox(session) == [] and _channel(session) == LOG_ONLY


@requires_db
def test_a_silent_relay_means_push_and_saying_so(session, relay, push) -> None:
    relay.seen_at = NOW - timedelta(minutes=12)
    session.commit()
    sam = _person(session, channel="imessage")
    _device(session, sam)
    seen: list[str] = []
    result = _send(session, _alert(sam), _push_service(seen))
    assert len(seen) == 1, "pushed instead"
    assert _outbox(session) == [], "nothing queued for a relay that is not reading"
    assert _channel(session) == "webpush"
    [note] = result.notes
    assert "has not checked in for 12 min" in note and "Sam" in note and "push" in note


@requires_db
def test_a_relay_just_inside_the_window_is_listening(session, relay, push) -> None:
    relay.seen_at = NOW - imessage.LISTENING_WITHIN
    session.commit()
    sam = _person(session, channel="imessage")
    _send(session, _alert(sam))
    assert len(_outbox(session)) == 1


@requires_db
def test_a_relay_that_never_checked_in_means_push(session, monkeypatch, push) -> None:
    monkeypatch.setenv("IMESSAGE_RELAY_TOKEN", RELAY_TOKEN)
    sam = _person(session, channel="imessage")
    _device(session, sam)
    result = _send(session, _alert(sam), _push_service([]))
    assert _outbox(session) == []
    assert "never checked in" in result.notes[0]


@requires_db
def test_with_no_relay_token_on_the_server_it_is_push(session, relay, monkeypatch, push) -> None:
    monkeypatch.delenv("IMESSAGE_RELAY_TOKEN")
    sam = _person(session, channel="imessage")
    _device(session, sam)
    result = _send(session, _alert(sam), _push_service([]))
    assert _outbox(session) == []
    assert "IMESSAGE_RELAY_TOKEN" in result.notes[0]


@requires_db
def test_someone_removed_from_the_list_is_not_texted(session, relay, push) -> None:
    sam = _person(session, channel="imessage")
    sam.is_active = False
    session.commit()
    _send(session, _alert(sam), _push_service([]))
    assert _outbox(session) == []


# ---------------------------------------------------------------------------
# Once per alert
# ---------------------------------------------------------------------------


@pytest.fixture()
def jerry(session) -> Vehicle:
    car = Vehicle(nickname="Jerry", make="Toyota", model="Corolla", year=2025)
    session.add(car)
    session.commit()
    return car


def _task_for(session, car: Vehicle, person: User) -> Task:
    task = Task(vehicle_id=car.id, kind=TaskKind.clean, state=TaskState.open,
                title="Clean Jerry", owner_id=person.id, source_kind="manual")
    session.add(task)
    session.commit()
    return task


@requires_db
def test_the_poll_texts_an_assignment_once(session, relay, no_push, jerry) -> None:
    sam = _person(session, channel="imessage")
    _task_for(session, jerry, sam)
    first = dispatch(session, now=NOW)
    session.commit()
    second = dispatch(session, now=NOW + timedelta(minutes=10))
    session.commit()
    assert first.texts_queued == 1
    assert second.texts_queued == 0 and second.already_sent == 1
    assert len(_outbox(session)) == 1
    assert session.scalar(select(func.count()).select_from(Notification)) == 1


# ---------------------------------------------------------------------------
# The relay's routes
# ---------------------------------------------------------------------------


@pytest.fixture()
def live_relay(monkeypatch) -> None:
    """The relay token set, for the routes, which use the real clock."""
    monkeypatch.setenv("IMESSAGE_RELAY_TOKEN", RELAY_TOKEN)
    monkeypatch.delenv("VAPID_PRIVATE_KEY", raising=False)


def _queued(session, person: User, *, ago: timedelta = timedelta(0), key: str | None = None,
            also_pushed: bool = False) -> IMessageOutbox:
    row = imessage.queue(session, _alert(person, key or f"k:{uuid.uuid4()}"), person,
                         also_pushed=also_pushed, now=datetime.now(UTC) - ago)
    session.commit()
    return row


@requires_db
def test_the_routes_refuse_without_the_token(api_client, session, live_relay) -> None:
    assert api_client.post("/api/imessage/claim").status_code == 401
    assert api_client.post("/api/imessage/claim",
                           headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert api_client.post(f"/api/imessage/{uuid.uuid4()}/done", json={"ok": True, "result": ""}
                           ).status_code == 401


@requires_db
def test_the_routes_refuse_when_no_relay_is_set_up(api_client, session, monkeypatch) -> None:
    # Not open by default like the other pages: these hand out phone numbers.
    monkeypatch.delenv("IMESSAGE_RELAY_TOKEN", raising=False)
    assert api_client.post("/api/imessage/claim", headers=RELAY).status_code == 503


@requires_db
def test_the_relay_claims_a_text_with_the_persons_handle(api_client, session, live_relay) -> None:
    sam = _person(session, channel="imessage")
    row = _queued(session, sam)
    resp = api_client.post("/api/imessage/claim", headers=RELAY)
    assert resp.status_code == 200
    body = resp.json()
    assert body == {"id": str(row.id), "handle": PHONE,
                    "text": "Clean Jerry — due 4pm\nAssigned to Sam\n"
                            "https://site.example.com/fleet/?car=1"}
    assert api_client.post("/api/imessage/claim", headers=RELAY).status_code == 204
    session.refresh(row)
    assert row.state == "claimed"


@requires_db
def test_asking_is_the_check_in(api_client, session, live_relay) -> None:
    assert not imessage.listening(session, now=datetime.now(UTC))
    assert api_client.post("/api/imessage/claim", headers=RELAY).status_code == 204
    session.expire_all()
    assert imessage.listening(session, now=datetime.now(UTC))
    assert imessage.last_checkin(session).version == "1.0.0"  # type: ignore[union-attr]


@requires_db
def test_texts_are_claimed_oldest_first(api_client, session, live_relay) -> None:
    sam = _person(session, channel="imessage")
    newer = _queued(session, sam, ago=timedelta(minutes=1))
    older = _queued(session, sam, ago=timedelta(minutes=2))
    ids = [api_client.post("/api/imessage/claim", headers=RELAY).json()["id"] for _ in range(2)]
    assert ids == [str(older.id), str(newer.id)]


@requires_db
def test_the_handle_is_read_when_claimed_not_when_queued(api_client, session, live_relay) -> None:
    sam = _person(session, channel="imessage")
    _queued(session, sam)
    sam.imessage_handle = "sam@example.com"
    session.commit()
    assert api_client.post("/api/imessage/claim", headers=RELAY).json()["handle"] == \
        "sam@example.com"


@requires_db
def test_someone_back_on_push_is_not_handed_out(api_client, session, live_relay) -> None:
    sam = _person(session, channel="imessage")
    row = _queued(session, sam)
    sam.alert_channel = "push"
    session.commit()
    assert api_client.post("/api/imessage/claim", headers=RELAY).status_code == 204
    session.refresh(row)
    assert row.state == "failed" and "no longer takes" in (row.result or "")


@requires_db
def test_the_relay_reports_a_text_sent(api_client, session, live_relay) -> None:
    sam = _person(session, channel="imessage")
    row = _queued(session, sam)
    api_client.post("/api/imessage/claim", headers=RELAY)
    resp = api_client.post(f"/api/imessage/{row.id}/done", headers=RELAY,
                           json={"ok": True, "result": "sent"})
    assert resp.json() == {"id": str(row.id), "state": "sent"}
    again = api_client.post(f"/api/imessage/{row.id}/done", headers=RELAY,
                            json={"ok": True, "result": "sent"})
    assert again.status_code == 409, "reported twice"


@requires_db
def test_a_report_for_a_text_never_claimed_is_refused(api_client, session, live_relay) -> None:
    sam = _person(session, channel="imessage")
    row = _queued(session, sam)
    resp = api_client.post(f"/api/imessage/{row.id}/done", headers=RELAY,
                           json={"ok": True, "result": "sent"})
    assert resp.status_code == 409
    missing = api_client.post(f"/api/imessage/{uuid.uuid4()}/done", headers=RELAY,
                              json={"ok": True, "result": "sent"})
    assert missing.status_code == 404


@requires_db
def test_a_failure_the_relay_reports_is_kept_and_visible(api_client, session, live_relay) -> None:
    sam = _person(session, channel="imessage")
    row = _queued(session, sam)
    api_client.post("/api/imessage/claim", headers=RELAY)
    api_client.post(f"/api/imessage/{row.id}/done", headers=RELAY,
                    json={"ok": False, "result": "Messages is not allowed to be controlled"})
    session.refresh(row)
    assert row.state == "failed"
    status = imessage.status(session, now=datetime.now(UTC))
    [shown] = status["not_sent"]
    assert shown["result"].startswith("Messages is not allowed")
    assert shown["handle"] == "••••••••0123", "masked in the status"
    assert status["last_7_days"]["failed"] == 1


# ---------------------------------------------------------------------------
# A text that is not sent is pushed instead
# ---------------------------------------------------------------------------


@requires_db
def test_a_text_nobody_claims_expires_and_is_pushed_instead(session, relay, push) -> None:
    sam = _person(session, channel="imessage")
    _device(session, sam)
    row = imessage.queue(session, _alert(sam), sam, also_pushed=False,
                         now=NOW - imessage.EXPIRE_AFTER - timedelta(minutes=1))
    session.commit()
    seen: list[str] = []
    result = dispatch(session, now=NOW, http=_push_service(seen))
    session.commit()
    session.refresh(row)
    assert row.state == "expired"
    assert row.pushed_instead_at == NOW and len(seen) == 1
    assert result.texts_pushed_instead == 1
    dispatch(session, now=NOW + timedelta(minutes=10), http=_push_service(seen))
    assert len(seen) == 1, "pushed instead once, not every poll"


@requires_db
def test_a_text_inside_the_window_is_left_to_the_relay(session, relay, push) -> None:
    sam = _person(session, channel="imessage")
    row = imessage.queue(session, _alert(sam), sam, also_pushed=False,
                         now=NOW - imessage.EXPIRE_AFTER + timedelta(minutes=1))
    session.commit()
    dispatch(session, now=NOW, http=_push_service([]))
    session.refresh(row)
    assert row.state == "queued" and row.pushed_instead_at is None


@requires_db
def test_a_text_claimed_and_never_reported_is_abandoned_and_pushed(session, relay, push) -> None:
    sam = _person(session, channel="imessage")
    _device(session, sam)
    row = imessage.queue(session, _alert(sam), sam, also_pushed=False, now=NOW)
    row.state = "claimed"
    row.claimed_at = NOW - imessage.STALE_AFTER - timedelta(seconds=1)
    session.commit()
    seen: list[str] = []
    dispatch(session, now=NOW, http=_push_service(seen))
    session.refresh(row)
    assert row.state == "abandoned" and "may or may not" in (row.result or "")
    assert len(seen) == 1
    # A late answer is still the truth about what happened.
    imessage.report(session, row.id, ok=True, result="sent", now=NOW)
    assert row.state == "sent"


@requires_db
def test_a_failed_text_is_pushed_instead_at_once(session, relay, push) -> None:
    sam = _person(session, channel="imessage")
    _device(session, sam)
    row = imessage.queue(session, _alert(sam), sam, also_pushed=False, now=NOW)
    row.state, row.claimed_at = "claimed", NOW
    session.commit()
    seen: list[str] = []
    imessage.report(session, row.id, ok=False, result="no such buddy", now=NOW,
                    http=_push_service(seen))
    assert len(seen) == 1 and row.pushed_instead_at == NOW


@requires_db
def test_a_failed_text_that_was_pushed_alongside_is_not_pushed_again(session, relay, push) -> None:
    sam = _person(session, channel="both")
    _device(session, sam)
    row = imessage.queue(session, _alert(sam), sam, also_pushed=True, now=NOW)
    row.state, row.claimed_at = "claimed", NOW
    session.commit()
    seen: list[str] = []
    imessage.report(session, row.id, ok=False, result="no such buddy", now=NOW,
                    http=_push_service(seen))
    dispatch(session, now=NOW, http=_push_service(seen))
    assert seen == [] and row.pushed_instead_at is None


@requires_db
def test_a_fallback_push_that_fails_is_tried_again(session, relay, push) -> None:
    sam = _person(session, channel="imessage")
    _device(session, sam)
    row = imessage.queue(session, _alert(sam), sam, also_pushed=False, now=NOW)
    row.state, row.finished_at = "failed", NOW
    session.commit()
    seen: list[str] = []
    dispatch(session, now=NOW, http=_push_service(seen, status=503))
    assert row.pushed_instead_at is None
    dispatch(session, now=NOW + timedelta(minutes=10), http=_push_service(seen))
    assert row.pushed_instead_at is not None and len(seen) == 2


# ---------------------------------------------------------------------------
# Through the MCP endpoint
# ---------------------------------------------------------------------------


@pytest.fixture()
def token(monkeypatch) -> None:
    monkeypatch.setenv("TOLLS_TOKEN", TOKEN)
    monkeypatch.delenv("VAPID_PRIVATE_KEY", raising=False)


def call(client: Any, tool: str, /, **arguments: Any) -> dict[str, Any]:
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": tool, "arguments": arguments}}
    result: dict[str, Any] = client.post("/mcp", json=body, headers=AUTH).json()["result"]
    return result


def data(client: Any, tool: str, /, **arguments: Any) -> dict[str, Any]:
    result = call(client, tool, **arguments)
    assert result["isError"] is False, result
    parsed: dict[str, Any] = json.loads(result["content"][0]["text"])
    return parsed


def refusal(client: Any, tool: str, /, **arguments: Any) -> str:
    result = call(client, tool, **arguments)
    assert result["isError"] is True, result
    text: str = result["content"][0]["text"]
    return text


def _listening_now(session, monkeypatch) -> None:
    monkeypatch.setenv("IMESSAGE_RELAY_TOKEN", RELAY_TOKEN)
    session.merge(IMessageRelayCheckin(id=1, seen_at=datetime.now(UTC), version="1.0.0"))
    session.commit()


@requires_db
def test_a_handle_and_channel_are_set_and_people_shows_them_masked(
    api_client, session, token
) -> None:
    _person(session, "Pablo", handle=None)
    out = data(api_client, "set_alert_channel", name="Pablo", channel="imessage",
               imessage_handle="+1 212 555 0123")
    assert out["person"]["alert_channel"] == "imessage"
    assert out["person"]["imessage_handle"] == "••••••••0123"
    [pablo] = data(api_client, "people")["people"]
    assert pablo["imessage_handle"] == "••••••••0123" and pablo["alert_channel"] == "imessage"
    assert PHONE not in json.dumps(data(api_client, "people")), "never in full"
    assert session.scalar(select(User.imessage_handle)) == PHONE


@requires_db
def test_imessage_without_a_handle_is_refused(api_client, session, token) -> None:
    _person(session, "Pablo", handle=None)
    assert "no iMessage handle" in refusal(api_client, "set_alert_channel", name="Pablo",
                                           channel="imessage")
    assert "international form" in refusal(api_client, "set_alert_channel", name="Pablo",
                                            imessage_handle="212 555 0123")
    assert "one of" in refusal(api_client, "set_alert_channel", name="Pablo", channel="sms")
    assert "give channel" in refusal(api_client, "set_alert_channel", name="Pablo")
    assert session.scalar(select(User.alert_channel)) == "push"


@requires_db
def test_clearing_the_handle_puts_them_back_on_push(api_client, session, token) -> None:
    _person(session, "Pablo", channel="both")
    out = data(api_client, "set_alert_channel", name="Pablo", imessage_handle=None)
    assert out["person"]["alert_channel"] == "push"
    assert out["person"]["imessage_handle"] is None
    assert "push again" in out["changed"]


@requires_db
def test_a_handle_alone_leaves_the_channel_alone(api_client, session, token) -> None:
    _person(session, "Pablo", channel="push", handle=None)
    out = data(api_client, "set_alert_channel", name="Pablo", imessage_handle="P@Example.com")
    assert out["person"]["alert_channel"] == "push"
    assert session.scalar(select(User.imessage_handle)) == "p@example.com"


@requires_db
def test_assigning_a_task_says_it_went_as_a_text(
    api_client, session, token, jerry, monkeypatch
) -> None:
    pablo = _person(session, "Pablo", channel="imessage")
    _listening_now(session, monkeypatch)
    task = _task_for(session, jerry, pablo)
    task.owner_id = None
    session.commit()
    out = data(api_client, "assign_task", task_id=str(task.id), assignee="Pablo")
    assert "was sent an iMessage" in out["notification"]
    assert len(_outbox(session)) == 1


@requires_db
def test_assigning_a_task_says_when_the_relay_is_silent(
    api_client, session, token, jerry, monkeypatch
) -> None:
    pablo = _person(session, "Pablo", channel="imessage")
    monkeypatch.setenv("IMESSAGE_RELAY_TOKEN", RELAY_TOKEN)
    task = _task_for(session, jerry, pablo)
    task.owner_id = None
    session.commit()
    out = data(api_client, "assign_task", task_id=str(task.id), assignee="Pablo")
    assert "never checked in" in out["notification"] and "by push instead" in out["notification"]
    assert _outbox(session) == []


@requires_db
def test_imessage_status_says_whether_the_relay_is_listening(
    api_client, session, token, monkeypatch
) -> None:
    monkeypatch.setenv("IMESSAGE_RELAY_TOKEN", RELAY_TOKEN)
    silent = data(api_client, "imessage_status")
    assert silent["listening"] is False and "never checked in" in silent["explanation"]
    _listening_now(session, monkeypatch)
    assert data(api_client, "imessage_status")["listening"] is True


@requires_db
def test_a_test_text_is_queued_once_a_minute_and_only_while_listening(
    api_client, session, token, monkeypatch
) -> None:
    _person(session, "Pablo", channel="imessage")
    monkeypatch.setenv("IMESSAGE_RELAY_TOKEN", RELAY_TOKEN)
    assert "never checked in" in refusal(api_client, "test_imessage", name="Pablo")
    _listening_now(session, monkeypatch)
    out = data(api_client, "test_imessage", name="Pablo")
    assert "••••••••0123" in out["queued"] and PHONE not in out["queued"]
    [row] = _outbox(session)
    assert row.also_pushed, "a failed test is reported, not pushed instead"
    assert "under a minute ago" in refusal(api_client, "test_imessage", name="Pablo")


@requires_db
def test_a_test_text_needs_someone_set_up_for_imessage(
    api_client, session, token, monkeypatch
) -> None:
    _person(session, "Sam", channel="push")
    _listening_now(session, monkeypatch)
    assert "not set up for iMessage" in refusal(api_client, "test_imessage", name="Sam")
    assert "nobody called" in refusal(api_client, "test_imessage", name="Stranger")
    assert _outbox(session) == []

