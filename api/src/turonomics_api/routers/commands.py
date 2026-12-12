"""Commands the site queues for the browser extension.

The site cannot talk to Turo; only the operator's browser holds that session.
So a button on the site queues a command here, and the extension — asking
every few seconds while Chrome is open — claims it, runs it, and reports.

The kinds:

* ``pull`` — read Turo's trips and invoices.
* ``file`` — file the toll invoice for one rental.
* ``tolls`` — read E-ZPass.
* ``message`` — send an approved message to a rental's guest. Never queued
  here directly: only Send on an approved draft queues one (routers/messages).
* ``turo`` — change one of Turo's listing or account settings, an operation
  the extension knows by name, and report it before and after. Queued only by
  the MCP endpoint (routers/turo_changes), never here.
* ``ticket`` — claim parking or camera tickets from a Turo guest, with their
  photos. Queued only by the MCP tool ``file_ticket``, never here; its
  payload names the tickets.

What keeps this from being a way to bill a guest twice:

* A filing is only queued for a rental the ledger would file, by the same rule
  next-draft uses, and checked again by the extension when it runs.
* A second click while one is queued or running returns the same command.
* Claude can only propose a filing (routers/filings); this press is what
  files it.
* A filing claimed and never reported is never retried. It may have filed and
  lost its answer; it is marked abandoned and left for a person.
"""

from __future__ import annotations

import logging
import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Response
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from turonomics_api.db.base import get_session
from turonomics_api.db.models import (
    ExtensionBrowser,
    ExtensionCheckin,
    ExtensionCommand,
    MessageDraft,
    Trip,
)
from turonomics_api.ezpass_session import SessionOut as EzpassSessionOut
from turonomics_api.ezpass_session import session_out as ezpass_session_out
from turonomics_api.routers.filings import filed_by_hand
from turonomics_api.routers.invoices import fileable_invoice
from turonomics_api.routers.tolls import require_token, token_configured

log = logging.getLogger("turonomics.routers.commands")

router = APIRouter(prefix="/api/commands", tags=["commands"])

DbSession = Annotated[Session, Depends(get_session)]

# "tolls" reads E-ZPass in the computer's Chrome, wherever it is logged in to
# E-ZPass: the phone has no E-ZPass session and the site has no E-ZPass password.
KINDS = frozenset({"pull", "file", "tolls"})
MESSAGE = "message"
TURO = "turo"
TICKET = "ticket"
# The first extension that can file a ticket claim (1.26.0).
TICKET_MIN_VERSION = (1, 26, 0)
# The first extension that knows every Turo operation the API can name:
# 1.22.0 added calendar prices. One older would refuse the newer ones.
TURO_MIN_VERSION = (1, 22, 0)
# The first extension that can send a message. An older one would claim the
# command, fail it with "this version cannot message", and leave the draft
# failed for no reason; it is never handed one.
MESSAGE_MIN_VERSION = (1, 20, 0)
QUEUED, RUNNING, DONE, FAILED, ABANDONED = "queued", "running", "done", "failed", "abandoned"

# A filing takes seconds and a full pull under a minute. Ten minutes without a
# report means the browser closed or the worker died mid-command.
STALE_AFTER = timedelta(minutes=10)

# The extension asks every few seconds, kept awake by an offscreen document,
# with a thirty-second alarm behind it. Past this it is not listening.
LISTENING_WITHIN = timedelta(minutes=2)
CHECKIN_EVERY = timedelta(seconds=20)

# A browser's id is one the extension made up (a UUID); anything else in the
# header is not kept. One not seen for this long is left out of the list, so a
# copy that was removed stops being offered.
BROWSER_ID = re.compile(r"[A-Za-z0-9-]{8,64}")
BROWSERS_SHOWN_FOR = timedelta(days=30)


class CommandIn(BaseModel):
    kind: str
    trip_id: uuid.UUID | None = None


class CommandOut(BaseModel):
    id: uuid.UUID
    kind: str
    trip_id: uuid.UUID | None
    turo_trip_id: str | None
    guest_name: str | None
    state: str
    requested_at: datetime
    claimed_at: datetime | None
    finished_at: datetime | None
    result: str | None
    # For a message, given only to the extension that claims it: the text to
    # send. Never in the public list.
    message: str | None = None
    # For a Turo change: the operation's name, in the list too, and its
    # values, given only to the extension that claims it (guest instructions
    # can hold a lockbox code).
    operation: str | None = None
    payload: dict[str, Any] | None = None


class BrowserOut(BaseModel):
    id: str
    name: str | None
    version: str | None
    first_seen_at: datetime
    seen_at: datetime
    listening: bool
    active: bool


class CommandsResponse(BaseModel):
    commands: list[CommandOut]
    # Whether an extension has checked in lately, so the site can say before a
    # click whether anything will pick it up.
    extension_seen_at: datetime | None
    extension_version: str | None
    listening: bool
    token_required: bool
    # Whether that Chrome is logged in to E-ZPass and when that was last
    # looked at; None until an extension that reports it has checked.
    ezpass_session: EzpassSessionOut | None = None
    # Every browser the extension has asked from lately. While one is active,
    # only it is handed commands; while none is, whichever asks first is.
    browsers: list[BrowserOut] = []


class DoneIn(BaseModel):
    ok: bool
    result: str
    # For a Turo change: before, after and how to put it back.
    detail: dict[str, Any] | None = None


def command_out(command: ExtensionCommand) -> CommandOut:
    trip = command.trip
    return CommandOut(
        id=command.id,
        kind=command.kind,
        trip_id=command.trip_id,
        turo_trip_id=trip.turo_trip_id if trip is not None else None,
        guest_name=trip.guest_name if trip is not None else None,
        state=command.state,
        requested_at=command.requested_at,
        claimed_at=command.claimed_at,
        finished_at=command.finished_at,
        result=command.result,
        operation=str(command.payload.get("operation")) if command.payload else None,
    )


def version_at_least(version: str | None, wanted: tuple[int, ...]) -> bool:
    """Whether "1.20.0" is at least (1, 20, 0); anything unreadable is not."""
    try:
        parts = tuple(int(p) for p in (version or "").split(".")[:3])
    except ValueError:
        return False
    return len(parts) == 3 and parts >= wanted


def browser_id_from(header: str | None) -> str | None:
    """The id a browser sent, or None when it sent none worth keeping."""
    value = (header or "").strip()
    return value if BROWSER_ID.fullmatch(value) else None


def active_browser(session: Session) -> ExtensionBrowser | None:
    return session.scalar(select(ExtensionBrowser).where(ExtensionBrowser.active))


def stands_by(session: Session, browser_id: str | None) -> bool:
    """Whether a browser is to be given nothing: another one is the active
    one. A copy too old to send an id stands by whenever any is active."""
    active = active_browser(session)
    return active is not None and active.id != browser_id


def _see_browser(
    session: Session, browser_id: str | None, name: str | None, version: str | None, now: datetime
) -> None:
    if browser_id is None:
        return
    name = (name or "").strip()[:80] or None
    version = (version or "").strip()[:20] or None
    browser = session.get(ExtensionBrowser, browser_id)
    if browser is None:
        session.add(
            ExtensionBrowser(
                id=browser_id, name=name, version=version, first_seen_at=now, seen_at=now,
                active=False,
            )
        )
        session.flush()
    elif (
        now - browser.seen_at >= CHECKIN_EVERY
        or (version and version != browser.version)
        or (name and name != browser.name)
    ):
        browser.seen_at = now
        browser.version = version or browser.version
        browser.name = name or browser.name


def browsers_out(session: Session, now: datetime) -> list[BrowserOut]:
    rows = session.scalars(
        select(ExtensionBrowser)
        .where(ExtensionBrowser.active | (ExtensionBrowser.seen_at >= now - BROWSERS_SHOWN_FOR))
        .order_by(ExtensionBrowser.active.desc(), ExtensionBrowser.seen_at.desc())
    ).all()
    return [
        BrowserOut(
            id=b.id,
            name=b.name,
            version=b.version,
            first_seen_at=b.first_seen_at,
            seen_at=b.seen_at,
            listening=now - b.seen_at <= LISTENING_WITHIN,
            active=b.active,
        )
        for b in rows
    ]


def _draft_for(session: Session, command: ExtensionCommand) -> MessageDraft | None:
    return session.scalar(select(MessageDraft).where(MessageDraft.command_id == command.id))


def _abandon_stale(session: Session, now: datetime) -> None:
    for command in session.scalars(
        select(ExtensionCommand).where(
            ExtensionCommand.state == RUNNING,
            ExtensionCommand.claimed_at < now - STALE_AFTER,
        )
    ):
        command.state = ABANDONED
        command.finished_at = now
        command.result = (
            "the browser never reported back — check Turo before filing this again"
            if command.kind in ("file", TICKET)
            else "the browser never reported back — check the thread on Turo before "
            "sending this again"
            if command.kind == MESSAGE
            else "the browser never reported back — read the setting before changing it again"
            if command.kind == TURO
            else "the browser never reported back"
        )
        if command.kind == MESSAGE:
            draft = _draft_for(session, command)
            if draft is not None and draft.state == "approved":
                draft.state = "failed"
                draft.result = command.result
        log.warning("command %s (%s) abandoned", command.id, command.kind)


@router.get("", response_model=CommandsResponse)
def list_commands(session: DbSession, limit: int = 10) -> CommandsResponse:
    now = datetime.now(UTC)
    _abandon_stale(session, now)
    session.commit()
    commands = session.scalars(
        select(ExtensionCommand)
        .order_by(ExtensionCommand.requested_at.desc())
        .limit(max(1, min(limit, 50)))
    ).all()
    checkin = session.get(ExtensionCheckin, 1)
    return CommandsResponse(
        commands=[command_out(c) for c in commands],
        extension_seen_at=checkin.seen_at if checkin else None,
        extension_version=checkin.version if checkin else None,
        listening=checkin is not None and now - checkin.seen_at <= LISTENING_WITHIN,
        token_required=token_configured(),
        ezpass_session=ezpass_session_out(session),
        browsers=browsers_out(session, now),
    )


@router.post("", response_model=CommandOut)
def queue_command(
    payload: CommandIn,
    session: DbSession,
    authorization: Annotated[str | None, Header()] = None,
) -> CommandOut:
    require_token(authorization)
    if payload.kind == MESSAGE:
        raise HTTPException(
            status_code=422, detail="a message is sent with Send on its approved draft"
        )
    if payload.kind == TURO:
        raise HTTPException(status_code=422, detail="a Turo change is made through the MCP tools")
    if payload.kind == TICKET:
        raise HTTPException(status_code=422, detail="a ticket claim is filed through file_ticket")
    if payload.kind not in KINDS:
        raise HTTPException(status_code=422, detail=f"no such command: {payload.kind}")
    if payload.kind == "file":
        if payload.trip_id is None:
            raise HTTPException(status_code=422, detail="which rental?")
        trip = session.get(Trip, payload.trip_id)
        if trip is None or not trip.turo_trip_id:
            raise HTTPException(status_code=404, detail="no such Turo rental")
        _, held = fileable_invoice(session, payload.trip_id)
        if held is not None:
            # Refused here rather than left for the extension to refuse, so the
            # person clicking learns why while they are looking at the row.
            raise HTTPException(status_code=409, detail=held)
    elif payload.trip_id is not None:
        raise HTTPException(status_code=422, detail=f"a {payload.kind} is not for one rental")

    # A second click while one is waiting is the same request. For a filing
    # this is the double-click that would otherwise ask a guest twice.
    pending = session.scalar(
        select(ExtensionCommand).where(
            ExtensionCommand.kind == payload.kind,
            ExtensionCommand.trip_id == payload.trip_id
            if payload.trip_id is not None
            else ExtensionCommand.trip_id.is_(None),
            ExtensionCommand.state.in_([QUEUED, RUNNING]),
        )
    )
    if pending is not None:
        return command_out(pending)

    command = ExtensionCommand(
        kind=payload.kind,
        trip_id=payload.trip_id,
        state=QUEUED,
        requested_at=datetime.now(UTC),
    )
    session.add(command)
    if payload.kind == "file":
        # This press is the approval of anything Claude proposed for the rental.
        session.flush()
        filed_by_hand(session, command)
    session.commit()
    log.info("command %s queued: %s %s", command.id, command.kind, payload.trip_id or "")
    return command_out(command)


@router.post("/claim", response_model=CommandOut, responses={204: {"description": "nothing"}})
def claim(
    session: DbSession,
    authorization: Annotated[str | None, Header()] = None,
    x_extension_version: Annotated[str | None, Header()] = None,
    x_extension_browser: Annotated[str | None, Header()] = None,
    x_extension_name: Annotated[str | None, Header()] = None,
) -> CommandOut | Response:
    """The oldest queued command, now running — or 204 if there is none.

    Called every few seconds by every browser with the extension, so it is
    also the check-in. Claimed with a row lock that skips locked rows, so two
    browsers never run one command.

    While one browser is marked active, every other one is told there is
    nothing, and is not the check-in either: "listening" then means the
    active one is.
    """
    require_token(authorization)
    now = datetime.now(UTC)
    browser_id = browser_id_from(x_extension_browser)
    _see_browser(session, browser_id, x_extension_name, x_extension_version, now)
    if stands_by(session, browser_id):
        session.commit()
        return Response(status_code=204, headers={"X-Extension-Standby": "1"})
    checkin = session.get(ExtensionCheckin, 1)
    if checkin is None:
        session.add(ExtensionCheckin(id=1, seen_at=now, version=x_extension_version))
    elif now - checkin.seen_at >= CHECKIN_EVERY or (
        x_extension_version and x_extension_version != checkin.version
    ):
        # Not on every call: the extension asks every few seconds, and a row
        # rewritten that often says nothing a write every half-minute does not.
        checkin.seen_at = now
        checkin.version = x_extension_version or checkin.version
    _abandon_stale(session, now)

    query = select(ExtensionCommand).where(ExtensionCommand.state == QUEUED)
    if not version_at_least(x_extension_version, MESSAGE_MIN_VERSION):
        query = query.where(ExtensionCommand.kind != MESSAGE)
    if not version_at_least(x_extension_version, TURO_MIN_VERSION):
        query = query.where(ExtensionCommand.kind != TURO)
    if not version_at_least(x_extension_version, TICKET_MIN_VERSION):
        query = query.where(ExtensionCommand.kind != TICKET)
    command = session.scalar(
        query.order_by(ExtensionCommand.requested_at).limit(1).with_for_update(skip_locked=True)
    )
    if command is None:
        session.commit()
        return Response(status_code=204)
    command.state = RUNNING
    command.claimed_at = now
    out = command_out(command)
    if command.kind == MESSAGE:
        draft = _draft_for(session, command)
        out.message = draft.body if draft is not None else None
    if command.kind in (TURO, TICKET):
        out.payload = command.payload
    session.commit()
    log.info("command %s claimed: %s", command.id, command.kind)
    return out


class ActiveIn(BaseModel):
    # None: no browser is the active one, and any of them is handed commands.
    browser_id: str | None


def set_active_browser(
    session: Session, browser_id: str | None, now: datetime
) -> list[BrowserOut]:
    """Make one browser the active one, or none. ValueError names why not."""
    chosen = None
    if browser_id is not None:
        chosen = session.get(ExtensionBrowser, browser_id)
        if chosen is None:
            raise ValueError(
                "no such browser: it has to have asked for work once, from an "
                "extension new enough to say which browser it is (1.25.0)"
            )
    current = active_browser(session)
    if current is not None and current is not chosen:
        current.active = False
        # Before the next one is set: the index allows one active row.
        session.flush()
    if chosen is not None:
        chosen.active = True
    session.flush()
    log.info("active browser: %s", browser_id or "none")
    return browsers_out(session, now)


@router.put("/browsers/active", response_model=list[BrowserOut])
def put_active_browser(
    payload: ActiveIn,
    session: DbSession,
    authorization: Annotated[str | None, Header()] = None,
) -> list[BrowserOut]:
    require_token(authorization)
    try:
        out = set_active_browser(session, payload.browser_id, datetime.now(UTC))
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    session.commit()
    return out


@router.post("/{command_id}/done", response_model=CommandOut)
def done(
    command_id: uuid.UUID,
    payload: DoneIn,
    session: DbSession,
    authorization: Annotated[str | None, Header()] = None,
) -> CommandOut:
    require_token(authorization)
    command = session.get(ExtensionCommand, command_id)
    if command is None:
        raise HTTPException(status_code=404, detail="no such command")
    if command.state not in (RUNNING, ABANDONED):
        # A report for a command that was never claimed, or reported twice.
        raise HTTPException(status_code=409, detail=f"that command is {command.state}")
    # Accepted even after it was given up on: a late answer is still the truth
    # about what happened, and for a filing it is the part that matters.
    command.state = DONE if payload.ok else FAILED
    command.finished_at = datetime.now(UTC)
    command.result = payload.result[:2000]
    if command.kind == TURO and payload.detail is not None:
        command.detail = payload.detail
    if command.kind == MESSAGE:
        draft = _draft_for(session, command)
        if draft is not None:
            draft.state = "sent" if payload.ok else "failed"
            draft.sent_at = command.finished_at if payload.ok else None
            draft.result = command.result
    session.commit()
    log.info("command %s %s: %s", command.id, command.state, command.result)
    return command_out(command)
