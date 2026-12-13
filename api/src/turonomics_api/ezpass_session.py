"""Whether the computer's Chrome is logged in to E-ZPass, from what the extension reports.

Tolls are read in the operator's browser, because the E-ZPass site is behind
bot protection and nothing here holds its password. That only works while the
browser is logged in, and until now the first sign that it was not was a read
failing. The extension now looks every few hours and after every read, and
posts each look here.

Every look is kept, not just the latest, for one reason: nobody knows how long
an E-ZPass session lasts, or whether the extension's keep-alive extends it.
The rows are the measurement. The time from the first "in" of a run to the
first "out" after it is how long that session lived.

This module records and summarises. Whether to tell anyone is
``notify.alerts.ezpass_alerts``; the route is ``routers.ezpass``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from turonomics_api.db.models import EzpassCheck

IN, OUT, UNKNOWN = "in", "out", "unknown"
STATES = frozenset({IN, OUT, UNKNOWN})
SOURCES = frozenset({"keepalive", "read", "relogin"})

# Why the extension's one automatic login stopped. The extension sends the
# name; the words are here so that what reaches a lock screen is never text a
# request supplied.
OBSTACLES = {
    "captcha": "the login page has a CAPTCHA",
    "bot-challenge": "the site answered with a bot challenge",
    "two-factor": "the site asked for a one-time code",
    "no-login-form": "no login form was found",
    "not-a-login-form": "the page with a password field did not look like a login form",
    "not-autofilled": "Chrome did not fill in a saved password",
    "autofill-held-back": (
        "Chrome filled the form but holds the password back until someone clicks the page"
    ),
    "click-refused": (
        "Chrome would not let the extension click the page to release the saved password"
    ),
    "no-submit-button": "the login form had no button to press",
    "rejected": "the site refused the saved password",
    "no-session-after-submit": "the form was submitted but no session followed",
    "wrong-site": "the tab was not on e-zpassny.com",
    "error": "the attempt failed before it reached the form",
}

# A logged-out report marked "a login attempt follows" holds its alert for the
# outcome, so the one push can say what the attempt met. If the outcome never
# arrives (the browser was closed mid-attempt) the alert goes out anyway.
PENDING_GRACE = timedelta(minutes=10)


@dataclass(frozen=True)
class Status:
    """Where the session stands. ``state`` is None before any look could tell."""

    state: str | None = None
    # The latest look that could tell, and what made it.
    checked_at: datetime | None = None
    source: str | None = None
    # The first look of this run of the same answer: when this login, or this
    # logout, was first seen.
    since: datetime | None = None
    # While logged out: the last time it was seen logged in.
    last_seen_in_at: datetime | None = None
    # While logged out: why the automatic login stopped, by name.
    obstacle: str | None = None
    relogin_pending: bool = False
    # A later look that could not tell (a refusal, an outage), if there is one.
    unclear_at: datetime | None = None


class SessionOut(BaseModel):
    """The session as the site and the MCP endpoint are told it."""

    state: str | None
    checked_at: datetime | None
    checked_by: str | None
    since: datetime | None
    last_seen_in_at: datetime | None
    # In words, when an automatic login was tried and stopped.
    relogin_stopped_because: str | None
    unclear_at: datetime | None


def status(session: Session) -> Status:
    definite = EzpassCheck.state.in_([IN, OUT])
    latest = session.scalar(
        select(EzpassCheck).where(definite).order_by(EzpassCheck.at.desc()).limit(1)
    )
    unclear_at = session.scalar(
        select(func.max(EzpassCheck.at)).where(
            EzpassCheck.state == UNKNOWN,
            *([EzpassCheck.at > latest.at] if latest is not None else []),
        )
    )
    if latest is None:
        return Status(unclear_at=unclear_at)
    # The last look that said the opposite; this run started after it.
    turned_at = session.scalar(
        select(func.max(EzpassCheck.at)).where(definite, EzpassCheck.state != latest.state)
    )
    run = [EzpassCheck.state == latest.state]
    if turned_at is not None:
        run.append(EzpassCheck.at > turned_at)
    since = session.scalar(select(func.min(EzpassCheck.at)).where(*run))
    obstacle = None
    if latest.state == OUT:
        obstacle = session.scalar(
            select(EzpassCheck.obstacle)
            .where(*run, EzpassCheck.obstacle.is_not(None))
            .order_by(EzpassCheck.at.desc())
            .limit(1)
        )
    return Status(
        state=latest.state,
        checked_at=latest.at,
        source=latest.source,
        since=since,
        last_seen_in_at=turned_at if latest.state == OUT else None,
        obstacle=obstacle,
        relogin_pending=latest.state == OUT and latest.relogin_pending,
        unclear_at=unclear_at,
    )


def alert_due(found: Status, *, now: datetime) -> bool:
    """Whether the operator should be told the session is logged out.

    True for as long as it is out; saying it once is the dispatcher's job. Held
    back only while a login attempt's outcome is still expected.
    """
    if found.state != OUT or found.checked_at is None:
        return False
    return not (found.relogin_pending and now - found.checked_at < PENDING_GRACE)


def session_out(session: Session) -> SessionOut | None:
    """The summary, or None when the extension has never reported a look."""
    found = status(session)
    if found.state is None and found.unclear_at is None:
        return None
    return SessionOut(
        state=found.state,
        checked_at=found.checked_at,
        checked_by=found.source,
        since=found.since,
        last_seen_in_at=found.last_seen_in_at,
        relogin_stopped_because=(
            OBSTACLES.get(found.obstacle, "it stopped for a reason this version does not know")
            if found.obstacle
            else None
        ),
        unclear_at=found.unclear_at,
    )


def record(
    session: Session,
    *,
    at: datetime,
    state: str,
    source: str,
    obstacle: str | None,
    relogin_pending: bool,
    version: str | None,
    now: datetime,
) -> bool:
    """Keep one look. False when it was already on file.

    The extension re-sends a look until it hears back, so the same one can
    arrive twice. A time from a clock that runs ahead is pulled back to now:
    the newest row decides the state, and a row dated tomorrow would decide it
    until tomorrow.
    """
    at = min(at, now)
    if session.scalar(
        select(EzpassCheck.id).where(
            EzpassCheck.at == at, EzpassCheck.state == state, EzpassCheck.source == source
        )
    ):
        return False
    session.add(
        EzpassCheck(
            at=at,
            state=state,
            source=source,
            obstacle=obstacle,
            relogin_pending=relogin_pending,
            extension_version=version,
        )
    )
    session.flush()
    return True
