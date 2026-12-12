"""Whether tickets can be claimed from a guest on Turo, and what the claim says.

Pure: it is handed the tickets, their rental, how many photos each has and the
time, and decides. The API, the MCP tool and the extension's own last check
all ask this one function, so none can file what another would refuse.

One claim is one reimbursement request on one rental: every ticket in it is
on the same Turo reservation, and the request carries one ``TICKETS`` item
for their total with every ticket's photos as its evidence (the shape a toll
filing has; see docs/design/03-turo-api.md). The message itemises them, so the
guest can match each summons to its photos.

A ticket is refused when it has already been dealt with, filed, paid back, or
taken on by the host, because a second claim for one ticket is a guest asked
twice.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol
from zoneinfo import ZoneInfo

from turonomics_api.db.models import TripSource

# This fleet's own cap, not Turo's: a ticket needs a few photos (notice,
# frames, plate), and a claim with dozens is more likely a mistake than a case.
MOST_PHOTOS = 20

KIND_WORDS = {
    "parking": "Parking ticket",
    "speed_camera": "Speed camera ticket",
    "red_light_camera": "Red light camera ticket",
    "bus_lane_camera": "Bus lane camera ticket",
}


class _Trip(Protocol):
    @property
    def source(self) -> TripSource: ...
    @property
    def turo_trip_id(self) -> str | None: ...
    @property
    def ends_at(self) -> datetime: ...


class _Ticket(Protocol):
    @property
    def summons_number(self) -> str: ...
    @property
    def kind(self) -> str: ...
    @property
    def violation(self) -> str: ...
    @property
    def issued_at(self) -> datetime: ...
    @property
    def time_known(self) -> bool: ...
    @property
    def trip_id(self) -> object: ...
    @property
    def filed_at(self) -> datetime | None: ...
    @property
    def recovered_at(self) -> datetime | None: ...
    @property
    def hosts_own_at(self) -> datetime | None: ...


@dataclass(frozen=True)
class Claim:
    tickets: Sequence[_Ticket]
    trip: _Trip | None
    # Photos uploaded for each ticket, by summons number.
    photos: dict[str, int]
    # What the guest is asked for each, by summons number: the fine as
    # written, less any reduction (ingest.tickets.billable_cents).
    billable: dict[str, int]


def problem(claim: Claim, *, now: datetime, window_days: int) -> str | None:
    """Why this claim cannot be filed, in a sentence; None when it can."""
    tickets = claim.tickets
    if not tickets:
        return "name at least one ticket"
    numbers = [t.summons_number for t in tickets]
    if len(set(numbers)) != len(numbers):
        return "a ticket is named twice"
    for ticket in tickets:
        if ticket.trip_id is None:
            return (f"summons {ticket.summons_number} is on no rental: there is no guest to "
                    "claim it from")
    if len({t.trip_id for t in tickets}) != 1:
        return "the tickets are on different rentals; one claim is for one reservation"
    trip = claim.trip
    if trip is None:
        return "the rental these tickets are on is not in the books"
    if trip.source is TripSource.manual or not trip.turo_trip_id:
        # An off-platform guest is asked directly, never through Turo.
        return ("that rental is off-platform: its tickets are not claimed through Turo "
                "(mark_ticket_recovered when the guest pays)")
    for ticket in tickets:
        if ticket.filed_at is not None:
            return f"summons {ticket.summons_number} has already been filed"
        if ticket.recovered_at is not None:
            return f"summons {ticket.summons_number} has already been paid back"
        if ticket.hosts_own_at is not None:
            return f"summons {ticket.summons_number} is marked as the host's own"
        if claim.billable.get(ticket.summons_number, 0) <= 0:
            return f"summons {ticket.summons_number} has nothing to ask the guest for"
        if claim.photos.get(ticket.summons_number, 0) == 0:
            return (f"summons {ticket.summons_number} has no photos: upload the notice and "
                    "the camera's frames first")
    if sum(claim.photos.get(n, 0) for n in numbers) > MOST_PHOTOS:
        return f"more than {MOST_PHOTOS} photos in one claim"
    deadline = trip.ends_at + timedelta(days=window_days)
    if now > deadline:
        return (f"Turo's {window_days}-day window for this rental closed on "
                f"{deadline.date().isoformat()}")
    return None


def amount_cents(claim: Claim) -> int:
    return sum(claim.billable.get(t.summons_number, 0) for t in claim.tickets)


def _dollars(cents: int) -> str:
    return f"${cents // 100}.{cents % 100:02d}"


def message(claim: Claim, zone: ZoneInfo) -> str:
    """What the guest reads: each ticket, when it was written, and its fine.

    No place: the notice in the photos shows where, as the city wrote it, and
    the host's own street does not belong in a message.
    """
    lines = []
    for ticket in sorted(claim.tickets, key=lambda t: t.issued_at):
        local = ticket.issued_at.astimezone(zone)
        when = (local.strftime("%b %-d, %Y at %-I:%M %p") if ticket.time_known
                else local.strftime("%b %-d, %Y"))
        kind = KIND_WORDS.get(ticket.kind, "Ticket")
        lines.append(
            f"- {kind}, summons {ticket.summons_number}, {when} "
            f"({ticket.violation.strip().lower()}): "
            f"{_dollars(claim.billable.get(ticket.summons_number, 0))}"
        )
    noun = "ticket was" if len(lines) == 1 else "tickets were"
    return (
        f"Hi, the following New York City {noun} issued to the car during your trip:\n"
        + "\n".join(lines)
        + f"\nTotal: {_dollars(amount_cents(claim))}, the fine as written, with no late "
        "fees. The city's notice and camera photos for each are attached."
    )
