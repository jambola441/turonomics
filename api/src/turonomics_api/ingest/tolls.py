"""Work out who was driving when each toll was charged.

The matcher this calls has been in the repo since before any of the rest of
it, taking two uploaded CSVs and matching them in memory. That made sense when
there were no stored trips. There are now months of them, with guest names and
exact windows, so the Turo half of that upload is redundant: a statement alone
is enough.

What this adds on top is persistence, and the reason is the question being
asked. "What does this statement say" is answerable from a file. "What have I
not billed back yet" is only answerable if last month's statement is still
around, and that is the question worth money.

A toll that matches nothing is kept, not dropped. It is either a crossing by a
car that is not in this fleet — a personal one on the same account — or a
transponder nobody has bound to a vehicle, and the second is fixable the
moment the operator can see which tag it was.
"""

from __future__ import annotations

import hashlib
import logging
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from turonomics_api.db.models import Toll, Trip, TripState, Vehicle
from turonomics_api.ingest.returns import settled_at
from turonomics_api.models import EZPassToll
from turonomics_api.parsing.ezpass import parse_ezpass_csv
from turonomics_api.settings import outside_fleet, toll_overrun_minutes

log = logging.getLogger("turonomics.ingest.tolls")


@dataclass
class ImportResult:
    """What one statement did to the ledger."""

    rows: int = 0
    imported: int = 0
    already_known: int = 0
    matched: int = 0
    unmatched: int = 0
    unknown_tags: set[str] = field(default_factory=set)
    # Crossings already on file that this statement told the agency of —
    # statements imported before it was kept are filled in by re-importing.
    described: int = 0
    # Crossings already on file that this statement gave a posting date, which
    # is how one read of the last twelve months backfills history.
    posted: int = 0

    def summary(self) -> str:
        tags = f", {len(self.unknown_tags)} unknown tag(s)" if self.unknown_tags else ""
        return (
            f"{self.rows} row(s), {self.imported} new, {self.already_known} already known, "
            f"{self.matched} matched to a trip, {self.unmatched} unmatched{tags}"
        )


def fingerprint(toll: EZPassToll) -> str:
    """A stable identity for one crossing.

    EZPass's own transaction id when the export carries one. Otherwise a hash
    of the things that make a crossing unique, because importing a statement
    twice must not double what it says is owed — and some exports have no id
    column at all.
    """
    if toll.txn_id:
        return f"txn:{toll.txn_id}"
    raw = "|".join(
        [
            # To the minute, not the second, and that is the whole point.
            #
            # The same crossing reads "05:13:32 PM" in a downloaded statement
            # and "3:19 PM" on the account-activity page the extension scrapes
            # — the website does not render seconds. Hashing the exact time
            # would give one crossing two identities depending on where it came
            # from, so scraping a page and later uploading the official CSV
            # would bill every toll twice. That is the failure this hash exists
            # to prevent, arriving through the front door.
            #
            # The cost is that two charges at one plaza, in one minute, for one
            # amount, against one tag collapse into one. A car cannot cross the
            # same plaza twice in sixty seconds, so such a pair is EZPass
            # billing the same crossing twice rather than two crossings — and
            # if it ever is real, undercounting by one toll beats double-billing
            # a guest for every toll they incurred.
            toll.timestamp.replace(second=0, microsecond=0).isoformat(),
            toll.plaza,
            f"{toll.amount:.2f}",
            toll.transponder_id or "",
            toll.license_plate or "",
        ]
    )
    return "sha:" + hashlib.sha256(raw.encode()).hexdigest()[:40]


def _vehicle_for(session: Session, toll: EZPassToll) -> Vehicle | None:
    """The car this toll was billed against, by plate or by tag."""
    if toll.license_plate:
        found = session.scalar(select(Vehicle).where(Vehicle.plate == toll.license_plate))
        if found is not None:
            return found
    if toll.transponder_id:
        return session.scalar(select(Vehicle).where(Vehicle.ezpass_tag == toll.transponder_id))
    return None


def _trip_at(session: Session, vehicle_id: uuid.UUID, when: datetime) -> Trip | None:
    """The trip that was running at that moment, if one was.

    Narrowest window first. Back-to-back rentals of one car can overlap by a
    few minutes around the handover, and the shorter trip is the more specific
    claim — the same tie-break the original matcher used.
    """
    return session.scalar(
        select(Trip)
        .where(
            Trip.vehicle_id == vehicle_id,
            Trip.state != TripState.cancelled,
            Trip.starts_at <= when,
            Trip.ends_at >= when,
        )
        .order_by((Trip.ends_at - Trip.starts_at).asc())
        .limit(1)
    )



@dataclass(frozen=True)
class NearestTrip:
    """The closest rental to a crossing that no rental contains.

    A hint, never an attribution. A toll twenty minutes after a trip ended is
    usually the guest still driving — Turo's end time is when they marked the
    car returned, not when they stopped using it — while one three days out is
    the operator's own errand. Both are unattributed and only the gap tells
    them apart, so the gap is what gets shown.
    """

    trip_id: uuid.UUID
    guest_name: str | None
    gap_seconds: int
    # Where the crossing sits relative to the rental: "after" it ended, or
    # "before" it began.
    relation: str


# Beyond this, the nearest rental says nothing useful about a crossing, and a
# label would be noise dressed as a clue.
NEAREST_TRIP_WINDOW = timedelta(days=3)


def nearest_trip(
    trips: Iterable[Trip], when: datetime, *, within: timedelta = NEAREST_TRIP_WINDOW
) -> NearestTrip | None:
    """The rental nearest to ``when`` among ``trips``, or None.

    Takes the trips rather than querying for them: a statement leaves a hundred
    crossings unattributed, and two queries each is a hundred round trips to
    answer a question one query could. The caller fetches a car's rentals once.

    A trip that contains ``when`` is skipped. Those are already attributed, and
    reporting a gap of zero to the trip a crossing is already billed against
    would be a hint about nothing.
    """
    best: NearestTrip | None = None
    for trip in trips:
        if trip.state is TripState.cancelled:
            continue
        if trip.starts_at <= when <= trip.ends_at:
            continue
        if when > trip.ends_at:
            gap, relation = when - trip.ends_at, "after"
        else:
            gap, relation = trip.starts_at - when, "before"
        if gap > within:
            continue
        if best is None or gap.total_seconds() < best.gap_seconds:
            best = NearestTrip(
                trip_id=trip.id,
                guest_name=trip.guest_name,
                gap_seconds=int(gap.total_seconds()),
                relation=relation,
            )
    return best


def _trip_overrunning(
    session: Session,
    vehicle_id: uuid.UUID,
    when: datetime,
    grace: timedelta,
    *,
    now: datetime,
) -> Trip | None:
    """The rental this crossing belongs to because the car came back late.

    Turo's end time is when the guest marked the car returned, not when they
    stopped driving it. A guest who runs over without extending the booking
    leaves their last crossings outside every window, and they were the only
    person with the keys.

    Bounded twice over, because this attributes money to a guest on an
    inference. By ``grace``, so an evening of the operator's own driving cannot
    be swallowed; and by the next rental of that car, because once somebody
    else has the keys the crossing is plainly theirs. The most recent qualifying
    rental wins, which for back-to-back lets is the one that actually just
    ended.
    """
    if not grace:
        # Redundant with the window below, which is empty when grace is zero,
        # but said out loud: "off" has to be unmistakable in a function that
        # decides whose money this is.
        return None
    candidate = session.scalar(
        select(Trip)
        .where(
            Trip.vehicle_id == vehicle_id,
            Trip.state != TripState.cancelled,
            Trip.ends_at < when,
            Trip.ends_at >= when - grace,
        )
        .order_by(Trip.ends_at.desc())
        .limit(1)
    )
    if candidate is None:
        return None

    # The tracker, where it has something to say. The car came back when it came
    # to rest and stayed at rest, and a crossing after that is not the guest's
    # however much of the grace is left. This only ever narrows the window —
    # `settled_at` is bounded by the grace — because billing a guest for the
    # operator's own driving is the expensive direction and no tracker can say
    # who is holding the keys.
    came_back = settled_at(
        session, vehicle_id, ends_at=candidate.ends_at, grace=grace, now=now
    )
    if when > came_back.at:
        if came_back.from_tracker:
            log.info(
                "crossing at %s is past %s coming to rest at %s — not billed to "
                "reservation %s",
                when.isoformat(),
                candidate.vehicle.nickname if candidate.vehicle else vehicle_id,
                came_back.at.isoformat(),
                candidate.turo_trip_id,
            )
        return None

    # Somebody else took the car in between, so the overrun is over.
    #
    # Unreachable through `_claim`, which tries exact containment first and
    # would have matched the later rental — and the ordering above already
    # prefers the latest-ending one. Kept because this function is callable on
    # its own, and without it a direct caller would bill the morning's guest
    # for a crossing during the afternoon's rental. Tested directly, for that
    # reason.
    handed_over = session.scalar(
        select(Trip)
        .where(
            Trip.vehicle_id == vehicle_id,
            Trip.state != TripState.cancelled,
            Trip.id != candidate.id,
            Trip.starts_at > candidate.ends_at,
            Trip.starts_at <= when,
        )
        .limit(1)
    )
    return None if handed_over is not None else candidate


def _claim(
    session: Session, vehicle_id: uuid.UUID, when: datetime, *, now: datetime | None = None
) -> Trip | None:
    """The rental a crossing is billed to: containing it, or overrun into."""
    return _trip_at(session, vehicle_id, when) or _trip_overrunning(
        session,
        vehicle_id,
        when,
        timedelta(minutes=toll_overrun_minutes()),
        now=now or datetime.now(UTC),
    )


def import_tolls(
    session: Session, content: str | bytes, *, now: datetime | None = None
) -> ImportResult:
    """Read a statement, attribute every crossing, and keep the result."""
    now = now or datetime.now(UTC)
    result = ImportResult()
    tolls = parse_ezpass_csv(content)
    result.rows = len(tolls)

    for toll in tolls:
        key = fingerprint(toll)
        known = session.scalar(select(Toll).where(Toll.fingerprint == key))
        if known is not None:
            result.already_known += 1
            # Filled, never overwritten: the first statement to say is as good
            # as any, and a scraped page that leaves the column blank must not
            # erase what an official statement said.
            if known.agency is None and toll.agency:
                known.agency = toll.agency
                result.described += 1
            if known.entry_plaza is None and toll.entry_plaza:
                known.entry_plaza = toll.entry_plaza
            if known.posted_at is None and toll.posted_at is not None:
                known.posted_at = toll.posted_at
                result.posted += 1
            continue

        vehicle = _vehicle_for(session, toll)
        trip = _claim(session, vehicle.id, toll.timestamp) if vehicle else None
        if trip is not None:
            result.matched += 1
        else:
            result.unmatched += 1
            if (
                vehicle is None
                and toll.transponder_id
                and toll.transponder_id.upper() not in outside_fleet()
            ):
                # Named so it can be bound. A tag the fleet does not recognise
                # is one env var away from matching every toll it ever charges.
                result.unknown_tags.add(toll.transponder_id)

        session.add(
            Toll(
                fingerprint=key,
                occurred_at=toll.timestamp,
                plaza=toll.plaza,
                # Rounded at the boundary, once. Every total after this is
                # integer arithmetic and agrees with itself.
                amount_cents=int(round(toll.amount * 100)),
                transponder_id=toll.transponder_id,
                license_plate=toll.license_plate,
                agency=toll.agency,
                entry_plaza=toll.entry_plaza,
                posted_at=toll.posted_at,
                vehicle_id=vehicle.id if vehicle else None,
                trip_id=trip.id if trip else None,
            )
        )
        result.imported += 1

    session.flush()
    log.info("toll import: %s", result.summary())
    if result.unknown_tags:
        log.info(
            "unrecognised transponder(s): %s — bind with EZPASS_TAGS=<car>=<tag>",
            ", ".join(sorted(result.unknown_tags)),
        )
    return result


def rematch_unattributed(session: Session) -> int:
    """Attach tolls that could not be matched when they were imported.

    Binding a transponder, correcting a plate or back-filling a trip all make
    old tolls matchable, and re-importing the statement will not help because
    the rows are already known. Returns how many found a home.
    """
    fixed = 0
    for toll in session.scalars(select(Toll).where(Toll.trip_id.is_(None))).all():
        vehicle = session.get(Vehicle, toll.vehicle_id) if toll.vehicle_id else None
        if vehicle is None:
            vehicle = _vehicle_for(
                session,
                EZPassToll(
                    timestamp=toll.occurred_at,
                    plaza=toll.plaza,
                    amount=toll.amount_cents / 100,
                    transponder_id=toll.transponder_id,
                    license_plate=toll.license_plate,
                ),
            )
            if vehicle is None:
                continue
            toll.vehicle_id = vehicle.id
        trip = _claim(session, vehicle.id, toll.occurred_at)
        if trip is not None:
            toll.trip_id = trip.id
            fixed += 1
    session.flush()
    return fixed
