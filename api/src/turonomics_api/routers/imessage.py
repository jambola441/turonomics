"""The iMessage relay's two routes: ask for a text, say what became of it.

The relay runs on the Mac Mini (``tools/imessage-relay``) and asks here every
thirty to sixty seconds. Each ask is also its check-in, which is what lets the
dispatcher decide between a text and a push. The relay sends only what it is
handed here: a handle and a text for a person on the ``people`` list.

Both routes need ``IMESSAGE_RELAY_TOKEN``, and refuse outright while it is
unset rather than letting everyone in the way the open pages do: what they
hand out is a person's phone number or email and the text of their alerts.
"""

from __future__ import annotations

import hmac
import logging
import uuid
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from turonomics_api.db.base import get_session
from turonomics_api.notify import imessage
from turonomics_api.settings import imessage_relay_token

log = logging.getLogger("turonomics.routers.imessage")

router = APIRouter(prefix="/api/imessage", tags=["imessage"])

DbSession = Annotated[Session, Depends(get_session)]


def require_relay_token(authorization: str | None) -> None:
    expected = imessage_relay_token()
    if expected is None:
        raise HTTPException(503, "the iMessage relay is not set up: IMESSAGE_RELAY_TOKEN is unset")
    supplied = (authorization or "").removeprefix("Bearer ").strip()
    if not supplied or not hmac.compare_digest(supplied, expected):
        raise HTTPException(401, "bad or missing token")


class ClaimOut(BaseModel):
    id: uuid.UUID
    handle: str
    text: str


class DoneIn(BaseModel):
    ok: bool
    result: str = Field(max_length=4000)


class DoneOut(BaseModel):
    id: uuid.UUID
    state: str


@router.post("/claim", response_model=ClaimOut, responses={204: {"description": "nothing"}})
def claim(
    session: DbSession,
    authorization: Annotated[str | None, Header()] = None,
    x_relay_version: Annotated[str | None, Header()] = None,
) -> ClaimOut | Response:
    """The oldest text to send, now claimed — or 204. Also the check-in."""
    require_relay_token(authorization)
    found = imessage.claim(session, now=datetime.now(UTC), version=x_relay_version)
    session.commit()
    if found is None:
        return Response(status_code=204)
    log.info("imessage %s claimed", found.id)
    return ClaimOut(id=found.id, handle=found.handle, text=found.text)


@router.post("/{message_id}/done", response_model=DoneOut)
def done(
    message_id: uuid.UUID,
    payload: DoneIn,
    session: DbSession,
    authorization: Annotated[str | None, Header()] = None,
) -> DoneOut:
    require_relay_token(authorization)
    try:
        row = imessage.report(
            session, message_id, ok=payload.ok, result=payload.result, now=datetime.now(UTC)
        )
    except imessage.NotClaimed as exc:
        raise HTTPException(409, str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    session.commit()
    log.info("imessage %s %s: %s", row.id, row.state, row.result)
    return DoneOut(id=row.id, state=row.state)
