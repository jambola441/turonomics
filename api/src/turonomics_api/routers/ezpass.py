"""Where the extension reports whether Chrome is logged in to E-ZPass.

Posted after every keep-alive, every read and every automatic login attempt.
A logged-out report raises one push to the operator, through the same path as
every other alert; see ``ezpass_session`` for what is kept and why.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from turonomics_api import ezpass_session
from turonomics_api.db.base import get_session
from turonomics_api.notify.alerts import ezpass_alerts
from turonomics_api.notify.dispatch import DispatchResult, send_once
from turonomics_api.routers.commands import browser_id_from, stands_by
from turonomics_api.routers.tolls import require_token

log = logging.getLogger("turonomics.routers.ezpass")

router = APIRouter(prefix="/api/ezpass", tags=["ezpass"])

DbSession = Annotated[Session, Depends(get_session)]


class CheckIn(BaseModel):
    at: datetime
    state: Literal["in", "out", "unknown"]
    source: Literal["keepalive", "read", "relogin"]
    # A name from ``ezpass_session.OBSTACLES``; never shown as given.
    obstacle: str | None = Field(default=None, max_length=30, pattern=r"^[a-z-]+$")
    relogin_pending: bool = False


class ChecksIn(BaseModel):
    checks: list[CheckIn] = Field(max_length=500)


class ChecksOut(BaseModel):
    recorded: int
    session: ezpass_session.SessionOut | None


@router.get("/session", response_model=ezpass_session.SessionOut | None)
def read_session(session: DbSession) -> ezpass_session.SessionOut | None:
    return ezpass_session.session_out(session)


@router.post("/session", response_model=ChecksOut)
def report_session(
    payload: ChecksIn,
    session: DbSession,
    authorization: Annotated[str | None, Header()] = None,
    x_extension_version: Annotated[str | None, Header()] = None,
    x_extension_browser: Annotated[str | None, Header()] = None,
) -> ChecksOut:
    require_token(authorization)
    now = datetime.now(UTC)
    if stands_by(session, browser_id_from(x_extension_browser)):
        # Another browser is the active one. What this one sees of its own
        # E-ZPass session says nothing about the one the reads run in, and
        # kept, it would have the state flip between the two. Answered as
        # taken so the browser stops re-sending them.
        return ChecksOut(recorded=0, session=ezpass_session.session_out(session))
    recorded = 0
    for check in sorted(payload.checks, key=lambda c: c.at):
        at = check.at if check.at.tzinfo else check.at.replace(tzinfo=UTC)
        recorded += ezpass_session.record(
            session,
            at=at,
            state=check.state,
            source=check.source,
            obstacle=check.obstacle,
            relogin_pending=check.relogin_pending,
            version=(x_extension_version or "")[:20] or None,
            now=now,
        )
    session.commit()
    # Said now rather than at the next poll, which can be ten minutes away.
    # The poll asks the same question, so a push that could not be delivered
    # here is tried again there.
    result = DispatchResult()
    for alert in ezpass_alerts(session, now=now):
        send_once(session, alert, result, now=now)
    session.commit()
    if recorded:
        log.info("E-ZPass session: %d look(s) recorded, alerts: %s", recorded, result.summary())
    return ChecksOut(recorded=recorded, session=ezpass_session.session_out(session))
