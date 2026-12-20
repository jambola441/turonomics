"""What Turo's own reservation detail says, as opposed to what its email said.

Email carries the trip times Turo wrote when it sent the notification. If a
guest extends a booking afterwards, no further email states the new end — so
the times in this database are the times at booking, and a crossing after the
original end looks like it belongs to nobody.

`/api/reservation/detail` carries the current booking. The extension fetches it
with the session the browser already holds (see docs/design/03-turo-api.md) and
posts it here. Two fields beyond the times are worth storing:

* ``allowedToRequestReimbursement`` — Turo answering whether an invoice can
  still be filed for this reservation, rather than ``TOLL_FILING_WINDOW_DAYS``,
  which is a number read off a help page.
* ``booking.gracePeriodEnd`` — stored and **not** used, and now for a measured
  reason rather than a cautious one. Across all 57 reservations on the live
  account every one falls before the trip *starts*, clustering at exactly 24
  hours before pickup: it is the free-cancellation deadline. Wiring it into
  attribution would have moved the toll window to a day before the rental
  began. The matcher keeps its two-hour guess, and keeps calling it a guess.
  :func:`read_grace` states the reading and :func:`describe_grace_periods`
  shows the offsets it was read from.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from turonomics_api.db.models import Trip, TripState, Vehicle
from turonomics_api.ingest.turo_reservations import is_cancelled_status
from turonomics_api.plates import normalize_plate

log = logging.getLogger("turonomics.ingest.turo_detail")

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _moment(value: Any) -> datetime | None:
    """A Turo timestamp block to an aware datetime.

    Turo sends ``{epochMillis, localDate, localTime}``. Only the first is
    unambiguous — ``localTime`` is "18:00" with the zone named in a sibling
    field — so the millis are what gets read.

    Added rather than divided, and the reason is weaker than it first looks:
    ``datetime.fromtimestamp(ms / 1000, UTC)`` gives the identical microsecond
    for every timestamp this app will ever see. The two diverge by 7µs around
    the year 9999 and not before, so a mutation between them is unkillable and
    there is no test here pretending otherwise. This form is kept because it
    is exact by construction rather than by the size of today's numbers.
    """
    if not isinstance(value, Mapping):
        return None
    millis = value.get("epochMillis")
    if not isinstance(millis, int) or isinstance(millis, bool):
        return None
    return _EPOCH + timedelta(milliseconds=millis)


@dataclass(frozen=True)
class ReservationDetail:
    """The parts of a reservation detail payload this app has a use for."""

    reservation_id: str
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    grace_period_ends_at: datetime | None = None
    can_file_reimbursement: bool | None = None
    license_plate: str | None = None
    # Whether Turo offers this reservation's invoice hub, which it does only
    # when there is an invoice to show. Saves fetching a hub for every rental.
    has_invoices: bool = False
    # Turo's ``statusCode``: BOOKED, COMPLETED, CANCELLED and the like.
    status: str | None = None

    @property
    def cancelled(self) -> bool:
        return is_cancelled_status(self.status)


def _interval(starts: datetime, ends: datetime) -> str:
    """A rental's interval, with the end's date kept when it is a different day.

    The first version wrote the end as ``%H:%M`` alone, and on a real pull that
    produced lines reading "2026-08-29 13:00–19:00 -> 2026-08-29 13:00–19:00"
    for a rental that had genuinely moved, and "19:00–19:00" for one that had
    not become zero-length. Both were multi-day rentals whose end had shifted
    by a whole day, and the format hid the only part that changed. A report of
    what moved is worth having only if it says what moved.
    """
    same_day = starts.date() == ends.date()
    return f"{starts:%Y-%m-%d %H:%M}–{ends:%H:%M}" if same_day else (
        f"{starts:%Y-%m-%d %H:%M}–{ends:%Y-%m-%d %H:%M}"
    )


def parse_detail(payload: Mapping[str, Any]) -> ReservationDetail | None:
    """One ``/api/reservation/detail`` response, or None if it is not one.

    None rather than raising: the extension posts what it got, and a Turo error
    body or a changed route is a thing to report rather than a crash.
    """
    reservation = payload.get("id")
    if isinstance(reservation, bool) or not isinstance(reservation, int):
        return None
    booking = payload.get("booking")
    booking = booking if isinstance(booking, Mapping) else {}
    registration = booking.get("vehicleRegistration")
    registration = registration if isinstance(registration, Mapping) else {}
    plate = registration.get("licensePlate")
    allowed = payload.get("allowedToRequestReimbursement")
    actions = payload.get("reservationActions")
    status = payload.get("statusCode")
    return ReservationDetail(
        status=status if isinstance(status, str) else None,
        has_invoices=isinstance(actions, list) and "VIEW_INVOICE_HUB" in actions,
        reservation_id=str(reservation),
        starts_at=_moment(booking.get("start")),
        ends_at=_moment(booking.get("end")),
        grace_period_ends_at=_moment(booking.get("gracePeriodEnd")),
        can_file_reimbursement=allowed if isinstance(allowed, bool) else None,
        license_plate=plate.strip().upper() if isinstance(plate, str) and plate.strip() else None,
    )


@dataclass
class DetailResult:
    seen: int = 0
    # Reservations this fleet has no trip for. Not an error: the account has
    # trips older than this database.
    unknown: list[str] = field(default_factory=list)
    stored: int = 0
    # Where Turo's booking disagrees with what the email said, which is the
    # entire reason for pulling this.
    retimed: list[str] = field(default_factory=list)
    # A plate that is not the one this app matched the rental to, on a rental
    # already under way or over.
    wrong_plate: list[str] = field(default_factory=list)
    # A rental not yet started that the host put on another of the fleet's
    # cars on Turo, and which was moved to it here: "reservation: was -> now".
    recarred: list[str] = field(default_factory=list)
    # Rentals Turo now says are cancelled, and which were marked so here. A
    # guest's cancellation sends the host no email this app reads as one, so
    # without this the trip stayed "upcoming" and the car looked booked.
    cancelled: list[str] = field(default_factory=list)


def apply_detail(
    session: Session, detail: ReservationDetail, *, now: datetime, result: DetailResult
) -> Trip | None:
    """Store one reservation's detail against its trip.

    Turo's booking times win. That is the point of fetching them — the email
    states the times as they were when it was sent, and nothing re-states them
    when a guest extends. A changed end time moves which crossings fall inside
    the rental, so each change is reported rather than applied quietly, and the
    caller re-runs attribution.
    """
    result.seen += 1
    trip = session.scalar(select(Trip).where(Trip.turo_trip_id == detail.reservation_id))
    if trip is None:
        result.unknown.append(detail.reservation_id)
        return None

    if detail.license_plate and trip.vehicle is not None:
        theirs = normalize_plate(detail.license_plate)
        known = normalize_plate(trip.vehicle.plate or "")
        if known and theirs and known != theirs:
            # Before pickup the host can put a booking on another car, and Turo
            # is then simply right: nothing has been driven, so no crossing or
            # ticket hangs on the old car and there is nothing to bill wrongly.
            # Left alone, the run sheet readies the wrong car for the guest.
            starts_at = detail.starts_at or trip.starts_at
            other = session.scalar(select(Vehicle).where(Vehicle.plate == theirs))
            if other is not None and starts_at > now:
                result.recarred.append(
                    f"{detail.reservation_id}: {trip.vehicle.nickname} -> {other.nickname}"
                )
                trip.vehicle = other
            else:
                # Reported, not corrected. Once a rental has started, the
                # crossings on it are billed to its guest, and reassigning it
                # between vehicles from inside a sync is not a repair, it is a
                # second guess. So is a plate this fleet does not have.
                result.wrong_plate.append(f"{detail.reservation_id}: {trip.vehicle.nickname}")

    # Bound to locals so one condition does the narrowing as well as the
    # guarding: an end before its start is a payload to ignore, not a trip to
    # write, and the interval has a database check constraint besides.
    starts, ends = detail.starts_at, detail.ends_at
    if (
        starts is not None
        and ends is not None
        and ends > starts
        and (trip.starts_at, trip.ends_at) != (starts, ends)
    ):
        was = _interval(trip.starts_at, trip.ends_at)
        now_is = _interval(starts, ends)
        result.retimed.append(f"{detail.reservation_id}: {was} -> {now_is}")
        trip.starts_at = starts
        trip.ends_at = ends

    # One way only, as in the mail ingest: a cancelled reservation is not
    # reinstated, so no later status moves a trip out of cancelled.
    if detail.cancelled and trip.state is not TripState.cancelled:
        trip.state = TripState.cancelled
        result.cancelled.append(detail.reservation_id)

    trip.grace_period_ends_at = detail.grace_period_ends_at
    trip.can_file_reimbursement = detail.can_file_reimbursement
    trip.detail_synced_at = now
    result.stored += 1
    return trip


def wanted_reservations(session: Session, *, limit: int = 200) -> list[str]:
    """Which reservations to fetch, never-fetched first.

    Ordered so that a pull interrupted halfway has still made progress on the
    rentals nothing is known about, rather than refreshing the same newest
    handful every time.
    """
    rows = session.scalars(
        select(Trip.turo_trip_id)
        .where(Trip.turo_trip_id.is_not(None), Trip.state != TripState.cancelled)
        .order_by(Trip.detail_synced_at.is_not(None), Trip.ends_at.desc())
        .limit(limit)
    ).all()
    return [row for row in rows if row]


def describe_grace_periods(session: Session) -> list[str]:
    """Where ``gracePeriodEnd`` actually falls, so it stops being a mystery.

    One line per rental, as an offset from the booking's start and end. If it
    lands a few hours after the start it is the free-cancellation deadline and
    is no use for attributing a late crossing. If it lands after the end, it is
    the return grace this app has been guessing at with a fixed two hours, and
    the matcher should use it.
    """
    lines: list[str] = []
    trips = session.scalars(
        select(Trip)
        .where(Trip.grace_period_ends_at.is_not(None))
        .order_by(Trip.ends_at.desc())
    ).all()
    for trip in trips:
        grace = trip.grace_period_ends_at
        if grace is None:  # pragma: no cover - the query says otherwise
            continue
        from_start = (grace - trip.starts_at).total_seconds() / 3600
        from_end = (grace - trip.ends_at).total_seconds() / 3600
        lines.append(
            f"{trip.turo_trip_id}: grace {from_start:+.1f}h from start, "
            f"{from_end:+.1f}h from end"
        )
    return lines


# What a grace period has to be after the end by before it is worth calling a
# return grace. Under this and it is indistinguishable from rounding.
_RETURN_GRACE_MINIMUM_HOURS = 0.25


def read_grace(lines: list[str]) -> str:
    """Say which grace period Turo's ``gracePeriodEnd`` is.

    The lines from :func:`describe_grace_periods` carry both offsets, and a
    person reading thirty of them will see the pattern. Stating it saves them
    doing that, and — more to the point — means the conclusion is written down
    somewhere a test can hold it still.
    """
    if not lines:
        return "nothing pulled yet"
    after_end = 0
    before_end = 0
    for line in lines:
        _, _, tail = line.partition("from start, ")
        hours = tail.removesuffix("h from end").strip()
        try:
            offset = float(hours)
        except ValueError:  # pragma: no cover - the format is ours
            continue
        if offset >= _RETURN_GRACE_MINIMUM_HOURS:
            after_end += 1
        else:
            before_end += 1
    total = after_end + before_end
    if total == 0:  # pragma: no cover - as above
        return "unreadable"
    if after_end == total:
        return (
            f"all {total} fall after the rental ends: this is the return grace, "
            "and the toll matcher should use it instead of its fixed two hours"
        )
    if before_end == total:
        return (
            f"all {total} fall at or before the rental ends: this is a "
            "cancellation deadline, not a return grace — the matcher keeps its "
            "own window"
        )
    return (
        f"{after_end} of {total} fall after the end and {before_end} do not, "
        "so it is not one thing and nothing should be built on it yet"
    )
