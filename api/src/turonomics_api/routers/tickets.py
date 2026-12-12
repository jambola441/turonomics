"""NYC parking and camera tickets on the fleet's plates, and whose they are.

Behind the token: a ticket says where a car was and names the rental that had
it. The list carries both what the city says is still owed and what is to be
asked of a guest, which are different numbers: the city's includes penalties
for paying late, the guest's is the fine as written.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response, UploadFile
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from turonomics_api import ticket_filing
from turonomics_api.db.base import get_session
from turonomics_api.db.models import Ticket, TicketEvidence, Trip
from turonomics_api.ingest.tickets import billable_cents, sync_tickets
from turonomics_api.routers.tolls import require_token
from turonomics_api.settings import fleet_timezone, toll_filing_window_days

router = APIRouter(prefix="/api/tickets", tags=["tickets"])

DbSession = Annotated[Session, Depends(get_session)]


class TicketRow(BaseModel):
    id: uuid.UUID
    summons_number: str
    kind: str
    violation: str
    issued_at: datetime
    time_known: bool
    county: str | None
    vehicle_nickname: str | None
    trip_id: uuid.UUID | None
    guest_name: str | None
    turo_trip_id: str | None
    fine_cents: int
    penalty_cents: int
    paid_cents: int
    # Still owed to the city, penalties and interest included.
    due_cents: int
    # To be asked of the rental's guest: the fine, less any reduction.
    billable_cents: int
    status: str | None
    image_url: str | None
    filed_at: datetime | None
    recovered_at: datetime | None
    # The host took it on; nobody is asked for it.
    hosts_own_at: datetime | None
    # Turo's reimbursement id, when it was filed through Turo.
    turo_reimbursement_id: str | None = None
    # Photos uploaded for filing it.
    photos: int = 0


class TicketsResponse(BaseModel):
    tickets: list[TicketRow]
    # Owed to the city across every ticket.
    due_cents: int
    # On rentals, not yet recovered from the guest and not taken on by the host.
    to_recover_cents: int
    # No rental claims them: the host's, or a rental not yet recorded.
    unattributed_cents: int
    last_seen_at: datetime | None


def ticket_row(ticket: Ticket, photos: int = 0) -> TicketRow:
    trip = ticket.trip
    return TicketRow(
        id=ticket.id,
        summons_number=ticket.summons_number,
        kind=ticket.kind,
        violation=ticket.violation,
        issued_at=ticket.issued_at,
        time_known=ticket.time_known,
        county=ticket.county,
        vehicle_nickname=ticket.vehicle.nickname if ticket.vehicle else None,
        trip_id=ticket.trip_id,
        guest_name=trip.guest_name if trip else None,
        turo_trip_id=trip.turo_trip_id if trip else None,
        fine_cents=ticket.fine_cents,
        penalty_cents=ticket.penalty_cents,
        paid_cents=ticket.paid_cents,
        due_cents=ticket.due_cents,
        billable_cents=billable_cents(ticket),
        status=ticket.status,
        image_url=ticket.image_url,
        filed_at=ticket.filed_at,
        recovered_at=ticket.recovered_at,
        hosts_own_at=ticket.hosts_own_at,
        turo_reimbursement_id=ticket.turo_reimbursement_id,
        photos=photos,
    )


def is_open(ticket: Ticket) -> bool:
    """Still to be asked of a guest: on a rental, not paid back, not the host's."""
    return (
        ticket.trip_id is not None
        and ticket.recovered_at is None
        and ticket.hosts_own_at is None
    )


def list_tickets(session: Session) -> TicketsResponse:
    tickets = list(session.scalars(
        select(Ticket)
        .options(selectinload(Ticket.trip), selectinload(Ticket.vehicle))
        .order_by(Ticket.issued_at.desc())
    ))
    photos = photo_counts(session, [t.id for t in tickets])
    return TicketsResponse(
        tickets=[ticket_row(t, photos.get(t.id, 0)) for t in tickets],
        due_cents=sum(t.due_cents for t in tickets),
        to_recover_cents=sum(
            billable_cents(t) for t in tickets if is_open(t)
        ),
        unattributed_cents=sum(billable_cents(t) for t in tickets if t.trip_id is None),
        last_seen_at=max((t.last_seen_at for t in tickets), default=None),
    )


@router.get("", response_model=TicketsResponse)
def get_tickets(
    session: DbSession, authorization: Annotated[str | None, Header()] = None
) -> TicketsResponse:
    require_token(authorization)
    return list_tickets(session)


@router.post("/sync", response_model=TicketsResponse)
def sync_now(
    session: DbSession, authorization: Annotated[str | None, Header()] = None
) -> TicketsResponse:
    """Read the city's data now rather than at the next scheduled read."""
    require_token(authorization)
    sync_tickets(session, force=True)
    return list_tickets(session)


@router.post("/{ticket_id}/recovered", response_model=TicketRow)
def mark_recovered(
    ticket_id: uuid.UUID,
    session: DbSession,
    undo: bool = False,
    authorization: Annotated[str | None, Header()] = None,
) -> TicketRow:
    """Tick a ticket off once the guest has paid it back, or untick it."""
    require_token(authorization)
    ticket = session.get(Ticket, ticket_id)
    if ticket is None:
        raise HTTPException(404, "no ticket with that id")
    ticket.recovered_at = None if undo else datetime.now(UTC)
    if not undo:
        ticket.hosts_own_at = None
    session.commit()
    return ticket_row(ticket)


@router.post("/{ticket_id}/hosts-own", response_model=TicketRow)
def mark_hosts_own(
    ticket_id: uuid.UUID,
    session: DbSession,
    undo: bool = False,
    authorization: Annotated[str | None, Header()] = None,
) -> TicketRow:
    """Record that the host took a ticket on, so no guest is asked, or take that back."""
    require_token(authorization)
    ticket = session.get(Ticket, ticket_id)
    if ticket is None:
        raise HTTPException(404, "no ticket with that id")
    ticket.hosts_own_at = None if undo else datetime.now(UTC)
    if not undo:
        ticket.recovered_at = None
    session.commit()
    return ticket_row(ticket)


# ---------------------------------------------------------------------------
# Claiming tickets from a Turo guest
# ---------------------------------------------------------------------------
# Photos go up here, from wherever they were taken; the extension, which is
# the only thing that can talk to Turo as the host, reads them back from here
# when it files. Filing itself is queued by the MCP tool ``file_ticket``.

PHOTO_TYPES = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}
MOST_PHOTO_BYTES = 10 * 1024 * 1024


def photo_counts(session: Session, ticket_ids: list[uuid.UUID]) -> dict[uuid.UUID, int]:
    if not ticket_ids:
        return {}
    rows = session.execute(
        select(TicketEvidence.ticket_id, func.count())
        .where(TicketEvidence.ticket_id.in_(ticket_ids))
        .group_by(TicketEvidence.ticket_id)
    ).all()
    return {ticket_id: count for ticket_id, count in rows}


def _sniff(data: bytes) -> str | None:
    """What an image really is, from its first bytes, not from its name."""
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


class EvidenceRow(BaseModel):
    id: uuid.UUID
    ticket_id: uuid.UUID
    filename: str
    content_type: str
    size_bytes: int
    added_at: datetime


def _evidence_row(e: TicketEvidence) -> EvidenceRow:
    return EvidenceRow(id=e.id, ticket_id=e.ticket_id, filename=e.filename,
                       content_type=e.content_type, size_bytes=e.size_bytes, added_at=e.added_at)


def evidence_for(session: Session, ticket_ids: list[uuid.UUID]) -> list[TicketEvidence]:
    return list(session.scalars(
        select(TicketEvidence)
        .where(TicketEvidence.ticket_id.in_(ticket_ids))
        .order_by(TicketEvidence.ticket_id, TicketEvidence.filename)
    ))


@router.post("/{ticket_id}/evidence", response_model=list[EvidenceRow])
async def add_evidence(
    ticket_id: uuid.UUID,
    files: list[UploadFile],
    session: DbSession,
    authorization: Annotated[str | None, Header()] = None,
) -> list[EvidenceRow]:
    """Keep photos of one ticket: the notice, the camera's frames, the plate.

    Multipart, any number of ``files``. JPEG, PNG or WebP as they are; the
    same photo twice is kept once. Every photo kept for the ticket is listed.
    """
    require_token(authorization)
    ticket = session.get(Ticket, ticket_id)
    if ticket is None:
        raise HTTPException(404, "no ticket with that id")
    if ticket.filed_at is not None:
        raise HTTPException(409, "that ticket has been filed; its evidence went with it")
    now = datetime.now(UTC)
    for upload in files:
        data = await upload.read(MOST_PHOTO_BYTES + 1)
        name = (upload.filename or "photo").rsplit("/", 1)[-1][:200]
        if len(data) > MOST_PHOTO_BYTES:
            raise HTTPException(413, f"{name} is over {MOST_PHOTO_BYTES // (1024 * 1024)} MB")
        kind = _sniff(data)
        if kind is None:
            raise HTTPException(415, f"{name} is not a JPEG, PNG or WebP image")
        digest = hashlib.sha256(data).hexdigest()
        exists = session.scalar(select(TicketEvidence.id).where(
            TicketEvidence.ticket_id == ticket_id, TicketEvidence.sha256 == digest))
        if exists is None:
            session.add(TicketEvidence(
                ticket_id=ticket_id, filename=name, content_type=kind, sha256=digest,
                size_bytes=len(data), data=data, added_at=now,
            ))
            session.flush()
    session.commit()
    return [_evidence_row(e) for e in evidence_for(session, [ticket_id])]


@router.get("/{ticket_id}/evidence", response_model=list[EvidenceRow])
def list_evidence(
    ticket_id: uuid.UUID,
    session: DbSession,
    authorization: Annotated[str | None, Header()] = None,
) -> list[EvidenceRow]:
    require_token(authorization)
    return [_evidence_row(e) for e in evidence_for(session, [ticket_id])]


@router.get("/evidence/{evidence_id}")
def get_evidence(
    evidence_id: uuid.UUID,
    session: DbSession,
    authorization: Annotated[str | None, Header()] = None,
) -> Response:
    """The photo itself, for the extension to upload to Turo."""
    require_token(authorization)
    evidence = session.get(TicketEvidence, evidence_id)
    if evidence is None:
        raise HTTPException(404, "no such photo")
    return Response(content=evidence.data, media_type=evidence.content_type,
                    headers={"Cache-Control": "no-store"})


@router.delete("/evidence/{evidence_id}", status_code=204)
def delete_evidence(
    evidence_id: uuid.UUID,
    session: DbSession,
    authorization: Annotated[str | None, Header()] = None,
) -> Response:
    """Take back a photo uploaded to the wrong ticket."""
    require_token(authorization)
    evidence = session.get(TicketEvidence, evidence_id)
    if evidence is None:
        raise HTTPException(404, "no such photo")
    ticket = session.get(Ticket, evidence.ticket_id)
    if ticket is not None and ticket.filed_at is not None:
        raise HTTPException(409, "that ticket has been filed with this photo")
    session.delete(evidence)
    session.commit()
    return Response(status_code=204)


def load_claim(session: Session, ticket_ids: list[uuid.UUID]) -> ticket_filing.Claim:
    """The tickets named, their rental, their photos. Unknown ids are a 404."""
    tickets = list(session.scalars(
        select(Ticket).options(selectinload(Ticket.trip)).where(Ticket.id.in_(ticket_ids))
    ))
    found = {t.id for t in tickets}
    missing = [str(i) for i in dict.fromkeys(ticket_ids) if i not in found]
    if missing:
        raise HTTPException(404, f"no ticket with id {missing[0]}")
    # In the order named, and named twice if it was, so the check can say so.
    by_id = {t.id: t for t in tickets}
    named = [by_id[i] for i in ticket_ids]
    trip_ids = {t.trip_id for t in named if t.trip_id is not None}
    trip = session.get(Trip, next(iter(trip_ids))) if len(trip_ids) == 1 else None
    counts = photo_counts(session, list(found))
    return ticket_filing.Claim(
        tickets=named,
        trip=trip,
        photos={t.summons_number: counts.get(t.id, 0) for t in named},
        billable={t.summons_number: billable_cents(t) for t in named},
    )


def claim_problem(claim: ticket_filing.Claim, now: datetime | None = None) -> str | None:
    return ticket_filing.problem(
        claim, now=now or datetime.now(UTC), window_days=toll_filing_window_days()
    )


class ClaimPhoto(BaseModel):
    id: uuid.UUID
    summons_number: str
    filename: str
    content_type: str


class ClaimDraft(BaseModel):
    ticket_ids: list[uuid.UUID]
    summons_numbers: list[str]
    fileable: bool
    held_because: str | None
    trip_id: uuid.UUID | None
    turo_trip_id: str | None
    guest_name: str | None
    amount_cents: int
    # What Turo is sent: dollars, as its toll filings are.
    amount_dollars: float
    message: str
    photos: list[ClaimPhoto]


def _ids(raw: str) -> list[uuid.UUID]:
    try:
        return [uuid.UUID(part) for part in raw.split(",") if part.strip()]
    except ValueError as exc:
        raise HTTPException(422, "ids is a comma-separated list of ticket ids") from exc


def claim_draft(session: Session, ticket_ids: list[uuid.UUID]) -> ClaimDraft:
    claim = load_claim(session, ticket_ids)
    held = claim_problem(claim)
    cents = ticket_filing.amount_cents(claim)
    # load_claim keeps the order named, so the two lists pair up.
    by_summons = {tid: t.summons_number for tid, t in zip(ticket_ids, claim.tickets, strict=True)}
    photos = evidence_for(session, list(by_summons))
    trip = claim.trip
    return ClaimDraft(
        ticket_ids=ticket_ids,
        summons_numbers=[t.summons_number for t in claim.tickets],
        fileable=held is None,
        held_because=held,
        trip_id=getattr(trip, "id", None),
        turo_trip_id=trip.turo_trip_id if trip is not None else None,
        guest_name=getattr(trip, "guest_name", None),
        amount_cents=cents,
        amount_dollars=cents / 100,
        message=ticket_filing.message(claim, fleet_timezone()),
        photos=[ClaimPhoto(id=p.id, summons_number=by_summons[p.ticket_id],
                           filename=p.filename, content_type=p.content_type) for p in photos],
    )


@router.get("/claim", response_model=ClaimDraft)
def get_claim(
    session: DbSession,
    ids: Annotated[str, Query()],
    authorization: Annotated[str | None, Header()] = None,
) -> ClaimDraft:
    """What a claim for these tickets would ask, and whether it may be filed.

    The extension reads this when it runs a ``ticket`` command and checks
    ``fileable`` again then: a ticket marked paid back between the queueing
    and the filing is not claimed.
    """
    require_token(authorization)
    return claim_draft(session, _ids(ids))


class FiledIn(BaseModel):
    ticket_ids: list[uuid.UUID]
    reimbursement_id: str


@router.post("/filed", response_model=list[TicketRow])
def mark_filed(
    payload: FiledIn,
    session: DbSession,
    authorization: Annotated[str | None, Header()] = None,
) -> list[TicketRow]:
    """Record that Turo accepted a claim for these tickets.

    Called by the extension only after Turo has answered with a
    reimbursement id: a claim refused halfway, its photos uploaded and the
    request turned down, never reaches here.
    """
    require_token(authorization)
    reimbursement = payload.reimbursement_id.strip()[:40]
    if not payload.ticket_ids or not reimbursement:
        raise HTTPException(422, "which tickets, and Turo's reimbursement id")
    tickets = list(session.scalars(select(Ticket).where(Ticket.id.in_(payload.ticket_ids))))
    if len(tickets) != len(set(payload.ticket_ids)):
        raise HTTPException(404, "a ticket named is not in the books")
    now = datetime.now(UTC)
    for ticket in tickets:
        if ticket.filed_at is not None and ticket.turo_reimbursement_id != reimbursement:
            raise HTTPException(
                409, f"summons {ticket.summons_number} was already filed in another claim"
            )
    for ticket in tickets:
        if ticket.filed_at is None:
            ticket.filed_at = now
            ticket.turo_reimbursement_id = reimbursement
    session.commit()
    counts = photo_counts(session, [t.id for t in tickets])
    return [ticket_row(t, counts.get(t.id, 0)) for t in tickets]
