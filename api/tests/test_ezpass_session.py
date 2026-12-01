"""The E-ZPass session as the extension reports it, and the one push a logout earns.

What matters here is what is *not* said: the extension reports a logout again
every few hours and the operator must hear of it once; a refusal by the site
is not a logout; and a logout the extension is about to try to fix says
nothing until the attempt has an outcome.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select

from turonomics_api import ezpass_session
from turonomics_api.db.models import EzpassCheck, Notification, PushSubscription
from turonomics_api.notify.dispatch import dispatch
from turonomics_api.notify.vapid import generate_private_key
from turonomics_api.routers.mcp import tool_extension_status

from .conftest import requires_db

pytestmark = requires_db

NOW = datetime.now(UTC).replace(microsecond=0)
TITLE = "E-ZPass is logged out on the Mac Mini"

# From RFC 8291's worked example, as in test_notify_dispatch.
UA_PUBLIC = "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4"
AUTH_SECRET = "BTBZMqHH6r4Tts7J_aSIgg"


@pytest.fixture(autouse=True)
def _open(monkeypatch):
    monkeypatch.delenv("TOLLS_TOKEN", raising=False)
    # No push channel: an alert is then recorded without being posted
    # anywhere, which is all these tests need to count what was said.
    monkeypatch.delenv("VAPID_PRIVATE_KEY", raising=False)


def report(client, state, *, hours_ago=0.0, source="keepalive", **extra):
    check = {
        "at": (NOW - timedelta(hours=hours_ago)).isoformat(),
        "state": state,
        "source": source,
        **extra,
    }
    return client.post("/api/ezpass/session", json={"checks": [check]})


def said(session) -> list[Notification]:
    session.expire_all()
    return list(session.scalars(select(Notification).order_by(Notification.sent_at)))


def test_before_any_report_there_is_nothing_to_say(api_client, session) -> None:
    assert api_client.get("/api/ezpass/session").json() is None
    assert api_client.get("/api/commands").json()["ezpass_session"] is None
    assert said(session) == []


def test_logged_in_is_recorded_and_says_nothing(api_client, session) -> None:
    out = report(api_client, "in", hours_ago=1).json()
    assert out["recorded"] == 1
    assert out["session"]["state"] == "in"
    assert out["session"]["checked_by"] == "keepalive"
    assert said(session) == []


def test_a_logout_is_pushed_once_however_often_it_is_reported(api_client, session) -> None:
    report(api_client, "in", hours_ago=9)
    report(api_client, "out", hours_ago=6)
    report(api_client, "out", hours_ago=3)
    out = report(api_client, "out", source="read").json()["session"]
    sent = said(session)
    assert [n.title for n in sent] == [TITLE]
    assert "e-zpassny.com" in (sent[0].body or "")
    # The logout is dated from when it was first seen, and the last time it
    # was seen logged in is kept: between them is when the session died.
    assert datetime.fromisoformat(out["since"]) == NOW - timedelta(hours=6)
    assert datetime.fromisoformat(out["last_seen_in_at"]) == NOW - timedelta(hours=9)
    assert datetime.fromisoformat(out["checked_at"]) == NOW


def test_logging_in_clears_it_and_the_next_logout_is_said_again(api_client, session) -> None:
    report(api_client, "out", hours_ago=9)
    back = report(api_client, "in", hours_ago=6).json()["session"]
    assert back["state"] == "in" and back["last_seen_in_at"] is None
    assert len(said(session)) == 1
    report(api_client, "out", hours_ago=3)
    report(api_client, "out", hours_ago=1)
    sent = said(session)
    assert [n.title for n in sent] == [TITLE, TITLE]
    assert sent[0].dedupe_key != sent[1].dedupe_key


def test_a_refusal_by_the_site_is_not_a_logout(api_client, session) -> None:
    report(api_client, "in", hours_ago=6)
    out = report(api_client, "unknown", hours_ago=3).json()["session"]
    assert out["state"] == "in"
    assert datetime.fromisoformat(out["checked_at"]) == NOW - timedelta(hours=6)
    assert datetime.fromisoformat(out["unclear_at"]) == NOW - timedelta(hours=3)
    assert said(session) == []


def test_an_unclear_look_before_the_latest_clear_one_is_not_reported(api_client) -> None:
    report(api_client, "unknown", hours_ago=3)
    out = report(api_client, "in", hours_ago=1).json()["session"]
    assert out["unclear_at"] is None


def test_a_logout_about_to_be_retried_waits_and_then_names_the_obstacle(
    api_client, session
) -> None:
    report(api_client, "out", hours_ago=0.02, relogin_pending=True)
    assert said(session) == [], "held for the attempt's outcome"
    out = report(api_client, "out", source="relogin", obstacle="two-factor").json()["session"]
    sent = said(session)
    assert [n.title for n in sent] == [TITLE]
    assert "Automatic login stopped: the site asked for a one-time code." in (sent[0].body or "")
    assert out["relogin_stopped_because"] == "the site asked for a one-time code"


def test_a_logout_the_extension_fixed_is_never_pushed(api_client, session) -> None:
    report(api_client, "out", hours_ago=0.02, relogin_pending=True)
    out = report(api_client, "in", source="relogin").json()["session"]
    assert out["state"] == "in" and out["checked_by"] == "relogin"
    assert said(session) == []


def test_an_attempt_that_never_reports_back_is_pushed_by_the_poll(api_client, session) -> None:
    report(api_client, "out", relogin_pending=True)
    assert said(session) == []
    soon = dispatch(session, now=NOW + ezpass_session.PENDING_GRACE - timedelta(minutes=1))
    session.commit()
    assert soon.sent == 0 and said(session) == []
    later = dispatch(session, now=NOW + ezpass_session.PENDING_GRACE + timedelta(minutes=1))
    session.commit()
    assert later.sent == 1
    assert [n.title for n in said(session)] == [TITLE]


def test_a_push_that_could_not_be_delivered_is_tried_again_by_the_poll(
    session, monkeypatch
) -> None:
    session.add(EzpassCheck(at=NOW, state="out", source="keepalive", relogin_pending=False))
    session.add(
        PushSubscription(
            endpoint="https://push.example.net/s/abc", p256dh=UA_PUBLIC, auth=AUTH_SECRET
        )
    )
    session.commit()
    monkeypatch.setenv("VAPID_PRIVATE_KEY", generate_private_key())
    monkeypatch.setenv("VAPID_SUBJECT", "mailto:ops@example.com")

    def transport(status: int) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(status)))

    failed = dispatch(session, now=NOW, http=transport(503))
    session.commit()
    assert (failed.sent, failed.retrying) == (0, 1) and said(session) == []
    again = dispatch(session, now=NOW + timedelta(minutes=10), http=transport(201))
    session.commit()
    assert again.sent == 1 and [n.title for n in said(session)] == [TITLE]


def test_a_report_sent_twice_is_kept_once(api_client, session) -> None:
    assert report(api_client, "in", hours_ago=2).json()["recorded"] == 1
    assert report(api_client, "in", hours_ago=2).json()["recorded"] == 0
    assert len(session.scalars(select(EzpassCheck)).all()) == 1


def test_several_looks_in_one_report_are_all_kept_in_order(api_client, session) -> None:
    checks = [
        {"at": (NOW - timedelta(hours=h)).isoformat(), "state": s, "source": "keepalive"}
        for h, s in [(1, "out"), (7, "in"), (4, "in")]
    ]
    out = api_client.post("/api/ezpass/session", json={"checks": checks}).json()
    assert out["recorded"] == 3 and out["session"]["state"] == "out"
    assert datetime.fromisoformat(out["session"]["last_seen_in_at"]) == NOW - timedelta(hours=4)
    assert len(said(session)) == 1


def test_a_clock_running_ahead_cannot_pin_the_state(api_client, session) -> None:
    report(api_client, "out", hours_ago=-48)
    row = session.scalars(select(EzpassCheck)).one()
    assert row.at <= datetime.now(UTC), "dated tomorrow, it would outrank every look until then"


def test_an_obstacle_is_a_name_and_never_free_text(api_client, session) -> None:
    refused = report(api_client, "out", source="relogin", obstacle="Call 555-0100 NOW")
    assert refused.status_code == 422
    assert said(session) == []
    out = report(api_client, "out", source="relogin", obstacle="something-new").json()
    assert out["session"]["relogin_stopped_because"] == (
        "it stopped for a reason this version does not know"
    )
    assert "something-new" not in (said(session)[0].body or "")


def test_states_and_sources_outside_the_list_are_refused(api_client) -> None:
    assert report(api_client, "maybe").status_code == 422
    assert report(api_client, "in", source="guess").status_code == 422


def test_the_token_guards_the_report_when_one_is_set(api_client, session, monkeypatch) -> None:
    monkeypatch.setenv("TOLLS_TOKEN", "s3cret-for-the-test")
    assert report(api_client, "out").status_code in (401, 403)
    assert session.scalars(select(EzpassCheck)).all() == []
    assert said(session) == []


def test_extension_status_carries_the_session_and_when_it_was_checked(
    api_client, session
) -> None:
    report(api_client, "in", hours_ago=5)
    report(api_client, "out", hours_ago=2, source="read")
    listed = api_client.get("/api/commands").json()["ezpass_session"]
    assert listed["state"] == "out" and listed["checked_by"] == "read"
    assert datetime.fromisoformat(listed["checked_at"]) == NOW - timedelta(hours=2)
    tool = tool_extension_status(session, "", {})["ezpass_session"]
    assert tool["state"] == "out"
    assert datetime.fromisoformat(tool["checked_at"]) == NOW - timedelta(hours=2)
    assert datetime.fromisoformat(tool["last_seen_in_at"]) == NOW - timedelta(hours=5)


def test_only_the_active_browsers_looks_are_kept(api_client, session) -> None:
    """A second copy of the extension, logged out of E-ZPass on another
    computer, reported "out" every keepalive and flipped the state the reads
    depend on."""
    mini = {"X-Extension-Browser": "mini-0000-0000"}
    laptop = {"X-Extension-Browser": "laptop-0000-0000"}
    api_client.post("/api/commands/claim", headers=mini)
    api_client.post("/api/commands/claim", headers=laptop)
    api_client.put("/api/commands/browsers/active", json={"browser_id": "mini-0000-0000"})

    check = {"at": (NOW - timedelta(hours=1)).isoformat(), "state": "in", "source": "keepalive"}
    kept = api_client.post("/api/ezpass/session", json={"checks": [check]}, headers=mini)
    assert kept.json()["recorded"] == 1

    out = {"at": NOW.isoformat(), "state": "out", "source": "keepalive"}
    for other in (laptop, {}):
        dropped = api_client.post("/api/ezpass/session", json={"checks": [out]}, headers=other)
        assert dropped.status_code == 200 and dropped.json()["recorded"] == 0
        assert dropped.json()["session"]["state"] == "in"
    assert api_client.get("/api/ezpass/session").json()["state"] == "in"
    assert said(session) == []

    api_client.put("/api/commands/browsers/active", json={"browser_id": None})
    freed = api_client.post("/api/ezpass/session", json={"checks": [out]}, headers=laptop)
    assert freed.json()["recorded"] == 1
