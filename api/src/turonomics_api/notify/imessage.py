"""Alerts as iMessages, sent from the Mac Mini by a relay that asks for them.

The API runs on Render and cannot drive Messages.app. The Mac Mini that runs
the operator's Chrome can, so a small program there (``tools/imessage-relay``)
asks this API every thirty seconds or so for texts to send, sends each with
``osascript`` and reports what happened. This is the API's half: which alerts
become texts, the outbox they wait in, and what happens when one is not sent.

Rules that keep it from texting the wrong person, or nobody:

* A text goes only to a person on the ``people`` list who has a handle and has
  chosen ``imessage`` or ``both``. The handle is read when the relay claims
  the text, not when it was queued, so someone removed or switched back to
  push in between is not texted.
* A text is queued only while the relay is listening, which is to say it has
  asked for work in the last few minutes. Otherwise the alert goes by push and
  says so: a text sitting in a queue nothing reads is an alert that never
  arrives.
* A text that ends any way but sent (refused, never claimed, claimed and never
  reported) is pushed instead, once, unless a push already went with it.
"""

from __future__ import annotations

import logging
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from turonomics_api.db.models import IMessageOutbox, IMessageRelayCheckin, User
from turonomics_api.notify import webpush
from turonomics_api.notify.alerts import Alert
from turonomics_api.settings import imessage_relay_token, site_url

log = logging.getLogger("turonomics.notify.imessage")

NAME = "imessage"

PUSH, IMESSAGE, BOTH = "push", "imessage", "both"
CHANNELS = (PUSH, IMESSAGE, BOTH)

QUEUED, CLAIMED, SENT, FAILED, EXPIRED, ABANDONED = (
    "queued", "claimed", "sent", "failed", "expired", "abandoned",
)
UNSENT = (FAILED, EXPIRED, ABANDONED)

# The relay asks every 30 to 60 seconds. Three minutes of silence is several
# missed polls, which is a relay that is not running, not one that is slow.
LISTENING_WITHIN = timedelta(minutes=3)
CHECKIN_EVERY = timedelta(seconds=20)
# A text nobody picked up in this long is about a deadline that has moved on;
# it is pushed instead rather than sent late.
EXPIRE_AFTER = timedelta(minutes=15)
# Sending one text takes a second or two. Claimed and unreported for this long
# means the relay died mid-send, and the text may or may not have gone.
STALE_AFTER = timedelta(minutes=5)
# A push carries a three-hour TTL; past that a fallback push is not worth trying.
PUSH_INSTEAD_WITHIN = timedelta(seconds=webpush.TTL_SECONDS)

# Messages handles a long text fine; this only keeps a runaway body bounded.
MAX_TEXT = 1500

_PHONE_NOISE = re.compile(r"[\s().\-]")
_PHONE = re.compile(r"\+[1-9]\d{7,14}")
_EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")


class BadHandle(ValueError):
    """Not a phone number in international form or an email, in words fit to show."""


def normalize_handle(raw: str) -> str:
    """A phone number as ``+<country><number>``, or an email in lower case.

    International form is required for a phone number, because Messages reads
    a bare ten digits by the Mac's region and a wrong guess texts a stranger.
    """
    text = raw.strip()
    if "@" in text:
        if not _EMAIL.fullmatch(text):
            raise BadHandle("imessage_handle looks like an email but is not one")
        return text.lower()
    number = _PHONE_NOISE.sub("", text)
    if not _PHONE.fullmatch(number):
        raise BadHandle(
            "imessage_handle is a phone number in international form, starting with + and "
            "the country code (like +1 212 555 0100), or an Apple ID email"
        )
    return number


def mask(handle: str | None) -> str | None:
    """Enough of a handle to recognise it, not enough to text it.

    A phone number keeps its last four digits. An email keeps the last two
    characters before the @ and its domain, which says which address it is
    without saying the address.
    """
    if handle is None:
        return None
    if "@" in handle:
        local, _, domain = handle.partition("@")
        keep = local[-2:] if len(local) > 2 else ""
        return "•" * (len(local) - len(keep)) + keep + "@" + domain
    keep = handle[-4:]
    return "•" * (len(handle) - len(keep)) + keep


def token_configured() -> bool:
    return imessage_relay_token() is not None


def last_checkin(session: Session) -> IMessageRelayCheckin | None:
    return session.get(IMessageRelayCheckin, 1)


def listening(session: Session, *, now: datetime) -> bool:
    """Whether a relay has asked for work recently enough to send a text now."""
    if not token_configured():
        return False
    checkin = last_checkin(session)
    return checkin is not None and now - _aware(checkin.seen_at) <= LISTENING_WITHIN


def check_in(session: Session, *, now: datetime, version: str | None) -> None:
    checkin = last_checkin(session)
    if checkin is None:
        session.add(IMessageRelayCheckin(id=1, seen_at=now, version=version))
    elif now - _aware(checkin.seen_at) >= CHECKIN_EVERY or (
        version and version != checkin.version
    ):
        checkin.seen_at = now
        checkin.version = version or checkin.version


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _silence(session: Session, *, now: datetime) -> str:
    """Why a text cannot be queued, said the way the operator would want it."""
    if not token_configured():
        return "the iMessage relay is not set up on the server (IMESSAGE_RELAY_TOKEN)"
    checkin = last_checkin(session)
    if checkin is None:
        return "the iMessage relay on the Mac has never checked in"
    minutes = int((now - _aware(checkin.seen_at)).total_seconds() // 60)
    return f"the iMessage relay on the Mac has not checked in for {minutes} min"


# ---------------------------------------------------------------------------
# Choosing the channel
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Route:
    """How one alert goes out."""

    # Queue a text for this person, or ``None`` for no text.
    text_to: User | None
    push: bool
    # Something worth saying about the choice: that a text was wanted and the
    # alert went by push instead, and why.
    note: str | None = None


def wants_text(person: User | None) -> bool:
    return (
        person is not None
        and person.is_active
        and bool(person.imessage_handle)
        and person.alert_channel in (IMESSAGE, BOTH)
    )


def route(session: Session, alert: Alert, *, now: datetime) -> Route:
    """Which channels this alert takes, decided from who it is for.

    An alert for nobody in particular is the operator's and goes by push, as
    every alert did before; so does one for a person who has not chosen
    iMessage. A person who has, while the relay is silent, gets push and a
    note saying so.
    """
    person = session.get(User, alert.recipient_id) if alert.recipient_id else None
    if person is None or not wants_text(person):
        return Route(text_to=None, push=True)
    if not listening(session, now=now):
        name = person.display_name or "the assignee"
        return Route(
            text_to=None,
            push=True,
            note=f"{_silence(session, now=now)}, so {name} was sent this by push instead",
        )
    return Route(text_to=person, push=person.alert_channel == BOTH)


def queue(
    session: Session, alert: Alert, person: User, *, also_pushed: bool, now: datetime
) -> IMessageOutbox:
    row = IMessageOutbox(
        dedupe_key=alert.dedupe_key,
        user_id=person.id,
        title=alert.title[:200],
        body=alert.body,
        url=alert.url,
        urgent=alert.urgent,
        also_pushed=also_pushed,
        task_id=alert.task_id,
        state=QUEUED,
        queued_at=now,
    )
    session.add(row)
    return row


def text_of(row: IMessageOutbox) -> str:
    """The text itself: the alert's title, its body, and the link to the car."""
    lines = [row.title]
    if row.body:
        lines.append(row.body)
    if row.url:
        lines.append(row.url)
    text = "\n".join(lines)
    return text if len(text) <= MAX_TEXT else text[: MAX_TEXT - 1] + "…"


# ---------------------------------------------------------------------------
# The relay's side: claim and report
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Claimed:
    id: uuid.UUID
    handle: str
    text: str


def expire_and_abandon(session: Session, *, now: datetime) -> None:
    """Close the texts that will never be sent as they stand."""
    for row in session.scalars(
        select(IMessageOutbox).where(
            IMessageOutbox.state == QUEUED, IMessageOutbox.queued_at < now - EXPIRE_AFTER
        )
    ):
        row.state = EXPIRED
        row.finished_at = now
        row.result = f"the relay did not pick it up within {int(EXPIRE_AFTER.total_seconds() // 60)} min"
        log.warning("imessage %s expired unclaimed", row.id)
    for row in session.scalars(
        select(IMessageOutbox).where(
            IMessageOutbox.state == CLAIMED, IMessageOutbox.claimed_at < now - STALE_AFTER
        )
    ):
        row.state = ABANDONED
        row.finished_at = now
        row.result = "the relay claimed it and never reported; it may or may not have been sent"
        log.warning("imessage %s abandoned by the relay", row.id)


def claim(session: Session, *, now: datetime, version: str | None) -> Claimed | None:
    """The oldest text still worth sending, now claimed — or ``None``.

    Also the relay's check-in. The handle comes from the person as they are
    now; a text for someone who no longer takes them is failed here, and
    pushed instead by the next poll, rather than handed out.
    """
    check_in(session, now=now, version=version)
    expire_and_abandon(session, now=now)
    while True:
        row = session.scalar(
            select(IMessageOutbox)
            .where(IMessageOutbox.state == QUEUED)
            .order_by(IMessageOutbox.queued_at)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if row is None:
            return None
        person = session.get(User, row.user_id)
        if person is None or not wants_text(person):
            row.state = FAILED
            row.finished_at = now
            row.result = "not sent: this person no longer takes alerts by iMessage"
            continue
        assert person.imessage_handle is not None  # wants_text says so
        row.state = CLAIMED
        row.claimed_at = now
        return Claimed(id=row.id, handle=person.imessage_handle, text=text_of(row))


class NotClaimed(LookupError):
    pass


def report(
    session: Session, row_id: uuid.UUID, *, ok: bool, result: str, now: datetime,
    http: httpx.Client | None = None,
) -> IMessageOutbox:
    """Record what the relay said. A failure is pushed instead at once."""
    row = session.get(IMessageOutbox, row_id)
    if row is None:
        raise LookupError("no such message")
    if row.state not in (CLAIMED, ABANDONED):
        # Accepted after it was given up on: a late answer is still the truth.
        raise NotClaimed(f"that message is {row.state}")
    row.state = SENT if ok else FAILED
    row.finished_at = now
    row.result = result[:2000]
    if not ok:
        push_instead(session, row, now=now, http=http)
    return row


# ---------------------------------------------------------------------------
# What happens to a text that was not sent
# ---------------------------------------------------------------------------


def push_instead(
    session: Session, row: IMessageOutbox, *, now: datetime, http: httpx.Client | None = None
) -> str:
    """Push an alert whose text was not sent, once. Says what happened. Never raises."""
    if row.also_pushed or row.pushed_instead_at is not None or row.state not in UNSENT:
        return "nothing to do"
    if not webpush.configured():
        row.pushed_instead_at = now
        row.result = f"{row.result or 'not sent'}; push is not set up either, so it was only logged"
        log.info("imessage not sent and no push to fall back on: %s", row.title)
        return "push is not set up"
    alert = Alert(
        dedupe_key=row.dedupe_key,
        title=row.title,
        body=row.body or "",
        url=row.url or site_url(),
        task_id=row.task_id,
        urgent=row.urgent,
        recipient_id=row.user_id,
    )
    try:
        delivery = webpush.send(session, alert, http=http, now=now)
    except Exception as exc:  # noqa: BLE001 - one bad push must not stop the sweep
        log.warning("could not push an unsent imessage instead: %s", exc)
        delivery = webpush.Delivery(failed=1)
    if delivery.sent == 0 and delivery.failed:
        if now - _aware(row.queued_at) < PUSH_INSTEAD_WITHIN:
            return "push failed; tried again with the next poll"
        # Past the push TTL the alert is stale; stop trying.
        row.pushed_instead_at = now
        return "push failed and the alert is too old to try again"
    row.pushed_instead_at = now
    log.info("imessage %s not sent, pushed instead: %s", row.id, delivery.summary())
    return f"pushed instead ({delivery.summary()})"


def sweep(session: Session, *, now: datetime, http: httpx.Client | None = None) -> int:
    """Close what will not be sent and push it instead. Returns how many were pushed."""
    expire_and_abandon(session, now=now)
    pushed = 0
    for row in list(session.scalars(
        select(IMessageOutbox).where(
            IMessageOutbox.state.in_(UNSENT),
            IMessageOutbox.also_pushed.is_(False),
            IMessageOutbox.pushed_instead_at.is_(None),
        )
    )):
        push_instead(session, row, now=now, http=http)
        if row.pushed_instead_at is not None:
            pushed += 1
    return pushed


# ---------------------------------------------------------------------------
# Status, for the MCP endpoint
# ---------------------------------------------------------------------------


def status(session: Session, *, now: datetime, limit: int = 10) -> dict[str, Any]:
    checkin = last_checkin(session)
    counts: dict[str, int] = {
        state: count for state, count in session.execute(
            select(IMessageOutbox.state, func.count())
            .where(IMessageOutbox.queued_at >= now - timedelta(days=7))
            .group_by(IMessageOutbox.state)
        ).all()
    }
    problems = session.scalars(
        select(IMessageOutbox)
        .where(IMessageOutbox.state.in_(UNSENT))
        .order_by(IMessageOutbox.queued_at.desc())
        .limit(limit)
    ).all()
    recent = session.scalars(
        select(IMessageOutbox).order_by(IMessageOutbox.queued_at.desc()).limit(limit)
    ).all()
    alive = listening(session, now=now)
    return {
        "relay_token_set": token_configured(),
        "relay_seen_at": checkin.seen_at.isoformat() if checkin else None,
        "relay_version": checkin.version if checkin else None,
        "listening": alive,
        "explanation": (
            "The relay is listening; texts go out within a minute."
            if alive
            else f"Not listening: {_silence(session, now=now)}. Alerts for people who chose "
                 "iMessage go by push until it checks in."
        ),
        "last_7_days": {state: counts.get(state, 0) for state in
                        (QUEUED, CLAIMED, SENT, FAILED, EXPIRED, ABANDONED)},
        "not_sent": [_row_view(row) for row in problems],
        "recent": [_row_view(row) for row in recent],
    }


def _row_view(row: IMessageOutbox) -> dict[str, Any]:
    person = row.person
    return {
        "id": str(row.id),
        "to": person.display_name if person else None,
        "handle": mask(person.imessage_handle) if person else None,
        "title": row.title,
        "state": row.state,
        "queued_at": row.queued_at.isoformat(),
        "finished_at": row.finished_at.isoformat() if row.finished_at else None,
        "result": row.result,
        "pushed_instead_at": row.pushed_instead_at.isoformat() if row.pushed_instead_at else None,
    }
