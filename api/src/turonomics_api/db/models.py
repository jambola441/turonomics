"""SQLAlchemy models.

Design notes that are load-bearing, not incidental:

* ``TelemetryEvent`` is append-only. Derived state (where a car is parked, what
  the tank reads) is computed from it, never edited in place, so the derivation
  can be changed and replayed. Note Bouncie has no ignition-on/off event: the
  parked position derives from ``tripEnd``, not from an ignition signal.
* Bouncie's ``stats.localTimeZone`` is a UTC offset string ("-0400"), not an
  IANA zone, so it cannot describe a DST transition. Street-cleaning deadlines
  are computed in ``FLEET_TIMEZONE`` and never from that field.
* ``Task`` is the one abstraction the run sheet consumes. Every module emits
  Tasks; nothing else reaches the run sheet. Cross-module rules — suppressing a
  street-cleaning alert for a car out on a guest trip — are then a single rule
  over Tasks rather than four modules aware of each other.
* ``Task.owner_id`` is nullable from day one and nothing assumes a current
  user, so assignment becomes a feature rather than a migration when a helper
  starts (decision D7).
* Wall-clock times for street cleaning are stored as naive ``time`` and
  interpreted in ``FLEET_TIMEZONE``. Everything else is ``timestamptz``. Street
  cleaning is a local-time rule and DST shifts it, so a UTC-only model computes
  every deadline an hour wrong for half the year.
"""

from __future__ import annotations

import enum
import uuid
from datetime import date, datetime, time
from typing import Any

from geoalchemy2 import Geography
from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    SmallInteger,
    String,
    Text,
    Time,
    UniqueConstraint,
    false,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, validates

from turonomics_api.plates import normalize_plate


class Base(DeclarativeBase):
    pass


def _uuid_pk() -> Mapped[uuid.UUID]:
    return mapped_column(primary_key=True, default=uuid.uuid4)


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------


class StreetSide(enum.StrEnum):
    north = "north"
    south = "south"
    east = "east"
    west = "west"


class RuleSource(enum.StrEnum):
    nyc_signs = "nyc_signs"  # parsed from the Open Data sign dataset
    captured = "captured"  # read off the sign by the operator (D4)
    manual = "manual"  # entered or corrected by hand (D3 override)


class TaskKind(enum.StrEnum):
    asp_move = "asp_move"
    turnaround = "turnaround"
    trip_start = "trip_start"
    trip_end = "trip_end"
    message = "message"
    maintenance = "maintenance"
    fuel = "fuel"
    clean = "clean"


# ``Task.source_kind`` for a task somebody typed in, as opposed to one a module
# worked out. Only these can be taken back out by hand.
MANUAL_TASK_SOURCE = "manual"


class TaskState(enum.StrEnum):
    open = "open"
    done = "done"
    suppressed = "suppressed"
    cancelled = "cancelled"


class TripState(enum.StrEnum):
    upcoming = "upcoming"
    active = "active"
    completed = "completed"
    cancelled = "cancelled"


class TripSource(enum.StrEnum):
    extension = "extension"
    email = "email"
    manual = "manual"


# ---------------------------------------------------------------------------
# People
# ---------------------------------------------------------------------------


class User(Base):
    """Someone who does work on the fleet: the operator, or a contractor.

    A row here is a name a task can be assigned to and a set of devices to
    tell. It is not a login. Nothing authenticates against this table, and if
    sign-in ever arrives it has to be granted by something said on purpose
    (``google_sub``, a role), never by the row existing, because the person who
    cleans a car must not get the books by being assignable.

    ``email`` is optional for the same reason: a contractor is known here by
    ``display_name``, which is what an assignee is matched on, and nothing
    needs more of them than that.
    """

    __tablename__ = "app_user"

    id: Mapped[uuid.UUID] = _uuid_pk()
    email: Mapped[str | None] = mapped_column(String(320), unique=True)
    google_sub: Mapped[str | None] = mapped_column(String(255), unique=True)
    display_name: Mapped[str | None] = mapped_column(String(200))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    # Where this person's alerts go: "push" (their devices, as before),
    # "imessage" (a text from the Mac Mini's Messages, through the relay in
    # tools/imessage-relay) or "both". The handle is a phone number in
    # international form or an Apple ID email, and is only ever handed to the
    # relay with a message for this person. See ``notify.imessage``.
    imessage_handle: Mapped[str | None] = mapped_column(String(320))
    alert_channel: Mapped[str] = mapped_column(String(10), default="push", server_default="push")

    __table_args__ = (
        CheckConstraint(
            "alert_channel IN ('push', 'imessage', 'both')", name="ck_app_user_alert_channel"
        ),
    )


# ---------------------------------------------------------------------------
# Provider credentials
# ---------------------------------------------------------------------------


class MapCache(Base):
    """Things fetched from a map service, kept so each is fetched once.

    Keyed by what was asked: the roads around a plaza do not change from one
    filing to the next, and the service asks to be used lightly. A failed fetch
    is never stored here, so a service that was down is asked again next time.
    """

    __tablename__ = "map_cache"

    key: Mapped[str] = mapped_column(String(120), primary_key=True)
    data: Mapped[dict[str, object]] = mapped_column(JSONB)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class OAuthToken(Base):
    """Stored provider tokens.

    Bouncie rotates refresh tokens: each refresh returns a new one and
    invalidates the old, and an unused refresh token eventually expires. So the
    new pair is persisted before the access token is used, and a broken chain
    recovers by re-exchanging the authorization code — which, unusually, never
    expires.

    Tokens are stored as plaintext. Acceptable for a single-operator deployment
    on managed Postgres; worth revisiting before anyone else has database
    access.
    """

    __tablename__ = "oauth_token"

    id: Mapped[uuid.UUID] = _uuid_pk()
    provider: Mapped[str] = mapped_column(String(40), unique=True)

    access_token: Mapped[str] = mapped_column(Text)
    refresh_token: Mapped[str | None] = mapped_column(Text)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    obtained_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    refresh_count: Mapped[int] = mapped_column(Integer, default=0)

    # A fingerprint of the authorization that produced this grant, so a
    # re-authorisation actually takes effect. Bouncie consent is per-device:
    # authorising three cars and later fitting a fourth leaves the fourth
    # outside the grant, and the fix is to re-authorise and supply the new
    # code. Without this the stored refresh token keeps working, the new code
    # is never exchanged, and the new car stays invisible with the operator
    # believing they fixed it. Hashed rather than stored: knowing whether it
    # changed is all this needs.
    grant_fingerprint: Mapped[str | None] = mapped_column(String(64))


# ---------------------------------------------------------------------------
# Fleet
# ---------------------------------------------------------------------------


class Vehicle(Base):
    __tablename__ = "vehicle"

    id: Mapped[uuid.UUID] = _uuid_pk()

    nickname: Mapped[str] = mapped_column(String(60), unique=True)
    make: Mapped[str] = mapped_column(String(60))
    model: Mapped[str] = mapped_column(String(60))
    year: Mapped[int] = mapped_column(SmallInteger)

    # Plate joins to the EZPass matcher, VIN joins to telemetry. Normalised on
    # write by the same rule the toll parser uses.
    #
    # Nullable on purpose: Bouncie does not know plates, so a vehicle seeded
    # from a device has none until someone enters it. A placeholder string
    # would be a plate-shaped value that silently matches nothing, which reads
    # as "no tolls this month" rather than as missing data. Postgres permits
    # several NULLs under a unique index, so more than one vehicle may be
    # awaiting a plate.
    plate: Mapped[str | None] = mapped_column(String(16), unique=True, index=True)
    vin: Mapped[str | None] = mapped_column(String(17), unique=True)

    bouncie_imei: Mapped[str | None] = mapped_column(String(32), unique=True, index=True)
    # Turo's own id for the listing, read from the link behind the car's photo
    # in its notification emails. Unique, because two fleet cars claiming one
    # listing is a data error that would silently attach a guest's trip to the
    # wrong vehicle — and a street-cleaning alert rides on that.
    turo_listing_id: Mapped[str | None] = mapped_column(String(40), unique=True, index=True)

    # The EZPass transponder in this car. A tag-read toll names the tag and
    # nothing else, so without this the common case of a toll — the tag worked
    # — cannot be attributed to a vehicle at all. Plate-read rows (the tag
    # failed, so they billed the plate) match without it.
    ezpass_tag: Mapped[str | None] = mapped_column(String(40), unique=True, index=True)

    # What Bouncie calls this vehicle, so device-sourced rows can be matched
    # back to a registry row by something a human recognises.
    bouncie_nickname: Mapped[str | None] = mapped_column(String(60))

    tank_gallons: Mapped[float | None] = mapped_column(Float)

    # Bouncie reports fuel level only where the vehicle sends it over OBD, and
    # odometer has three tiers of fidelity. Discovered at setup; check-out falls
    # back to manual entry per car where these are false.
    reports_fuel_level: Mapped[bool | None] = mapped_column(Boolean)
    reports_obd_odometer: Mapped[bool | None] = mapped_column(Boolean)

    # The Transit runs passenger plates, so no commercial parking rules apply
    # (D11) — but it does not physically fit everywhere a Corolla does, and NYC
    # has no length-based cleaning rule. Parking *suggestions* filter on this.
    needs_large_spot: Mapped[bool] = mapped_column(Boolean, default=False)

    registration_expires: Mapped[date | None] = mapped_column(Date)
    inspection_expires: Mapped[date | None] = mapped_column(Date)

    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    @validates("plate")
    def _normalize_plate(self, _key: str, value: str | None) -> str | None:
        # Same rule the toll matcher applies, so the join cannot miss because
        # someone typed "LEH-9892" here and the CSV said "LEH9892".
        if value is None:
            return None
        return normalize_plate(value) or None

    telemetry: Mapped[list[TelemetryEvent]] = relationship(back_populates="vehicle")
    parking_sessions: Mapped[list[ParkingSession]] = relationship(back_populates="vehicle")
    trips: Mapped[list[Trip]] = relationship(back_populates="vehicle")
    tasks: Mapped[list[Task]] = relationship(back_populates="vehicle")


class TelemetryEvent(Base):
    """Raw Bouncie events, append-only.

    Nothing updates a row here. Parked position, fuel and odometer are derived
    from this stream, so a change to the derivation logic is a replay rather
    than a data migration.
    """

    __tablename__ = "telemetry_event"

    id: Mapped[uuid.UUID] = _uuid_pk()
    vehicle_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("vehicle.id", ondelete="CASCADE"))

    event_type: Mapped[str] = mapped_column(String(50))
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    location = mapped_column(Geography("POINT", srid=4326, spatial_index=False), nullable=True)
    heading_deg: Mapped[float | None] = mapped_column(Float)
    speed_mph: Mapped[float | None] = mapped_column(Float)

    # Bouncie reports engine state directly, so "parked" does not have to be
    # inferred from consecutive stationary fixes or waited for as a tripEnd
    # webhook. None means the provider did not say, which is not the same as
    # stopped.
    is_running: Mapped[bool | None] = mapped_column(Boolean)

    fuel_percent: Mapped[float | None] = mapped_column(Float)
    odometer_miles: Mapped[float | None] = mapped_column(Float)
    # Bouncie reports battery as a status string ("normal"), not a voltage,
    # despite what a generic OBD integration would lead you to expect.
    battery_status: Mapped[str | None] = mapped_column(String(30))
    mil_on: Mapped[bool | None] = mapped_column(Boolean)
    dtc_count: Mapped[int | None] = mapped_column(SmallInteger)

    # The provider's own payload, kept verbatim so a field we didn't model yet
    # is still recoverable without re-fetching.
    payload: Mapped[dict[str, object]] = mapped_column(JSONB, default=dict)

    # Provider event id where one exists, so webhook retries are idempotent.
    # Bouncie retries with backoff for up to ~11 hours, so duplicates are
    # expected rather than exceptional.
    provider_event_id: Mapped[str | None] = mapped_column(String(128))

    vehicle: Mapped[Vehicle] = relationship(back_populates="telemetry")

    __table_args__ = (
        UniqueConstraint("vehicle_id", "provider_event_id", name="uq_telemetry_provider_event"),
        Index("ix_telemetry_vehicle_time", "vehicle_id", "occurred_at"),
        Index("ix_telemetry_location", "location", postgresql_using="gist"),
    )


# ---------------------------------------------------------------------------
# Parking and alternate-side rules
# ---------------------------------------------------------------------------


class StreetSegmentSide(Base):
    """One side of one block. ASP rules are side-specific, so the side is part
    of the identity, not an attribute."""

    __tablename__ = "street_segment_side"

    id: Mapped[uuid.UUID] = _uuid_pk()

    street_name: Mapped[str] = mapped_column(String(120), index=True)
    from_cross_street: Mapped[str | None] = mapped_column(String(120))
    to_cross_street: Mapped[str | None] = mapped_column(String(120))
    borough: Mapped[str] = mapped_column(String(20), default="Brooklyn")
    side: Mapped[StreetSide] = mapped_column(Enum(StreetSide, name="street_side"))

    # The curb line, not the street centreline — a point snaps to the nearer of
    # the two sides, which is the whole difficulty.
    #
    # GEOMETRY rather than LINESTRING because the source is sign positions, and
    # signs sit on the curb: two or more on a block-side trace the curb, but 9%
    # of block-sides carry a single sign and a point is the honest
    # representation of those. Distance queries work against either.
    geom = mapped_column(Geography("GEOMETRY", srid=4326, spatial_index=False), nullable=True)

    # NYC has no length-based cleaning rule, so van fit is a spot property, not
    # a rule property. Parking suggestions for the Transit filter on it.
    fits_van: Mapped[bool | None] = mapped_column(Boolean)

    nyc_physical_id: Mapped[str | None] = mapped_column(String(40), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    rules: Mapped[list[AspRule]] = relationship(back_populates="segment_side")

    __table_args__ = (
        UniqueConstraint(
            "street_name",
            "from_cross_street",
            "to_cross_street",
            "borough",
            "side",
            name="uq_segment_side",
        ),
        Index("ix_segment_geom", "geom", postgresql_using="gist"),
    )


class AspRule(Base):
    """A cleaning window on one segment side.

    ``days_of_week`` is ISO: Monday=1 … Sunday=7. ``starts_at``/``ends_at`` are
    local wall-clock in FLEET_TIMEZONE, deliberately not UTC — the sign says
    11:30am year round, and UTC would drift it by an hour across DST.
    """

    __tablename__ = "asp_rule"

    id: Mapped[uuid.UUID] = _uuid_pk()
    segment_side_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("street_segment_side.id", ondelete="CASCADE")
    )

    days_of_week: Mapped[list[int]] = mapped_column(ARRAY(SmallInteger))
    starts_at: Mapped[time] = mapped_column(Time)
    ends_at: Mapped[time] = mapped_column(Time)

    source: Mapped[RuleSource] = mapped_column(Enum(RuleSource, name="rule_source"))
    # 1.0 for a rule the operator read off the sign; lower for a parsed one.
    # Below the alerting threshold the app asks for a capture instead of
    # guessing, and never stays silent (D4).
    confidence: Mapped[float] = mapped_column(Float, default=1.0)

    raw_sign_text: Mapped[str | None] = mapped_column(Text)
    effective_from: Mapped[date | None] = mapped_column(Date)
    effective_to: Mapped[date | None] = mapped_column(Date)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    created_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("app_user.id"))

    segment_side: Mapped[StreetSegmentSide] = relationship(back_populates="rules")

    __table_args__ = (
        CheckConstraint("confidence >= 0 AND confidence <= 1", name="ck_asp_confidence"),
        CheckConstraint(
            # array_length('{}', 1) is NULL, not 0, and a CHECK that evaluates to
            # NULL passes -- so without the coalesce this admits a cleaning rule
            # with no days, which would silently never fire.
            "coalesce(array_length(days_of_week, 1), 0) > 0",
            name="ck_asp_days_present",
        ),
        Index("ix_asp_rule_segment", "segment_side_id"),
    )


class AspSuspension(Base):
    """Days when alternate-side is suspended citywide.

    Planned suspensions come from the DOT calendar .ics; emergency ones (snow)
    are announced same-day and arrive by a different path, hence ``source``.
    """

    __tablename__ = "asp_suspension"

    id: Mapped[uuid.UUID] = _uuid_pk()
    suspended_on: Mapped[date] = mapped_column(Date, unique=True, index=True)
    reason: Mapped[str | None] = mapped_column(String(200))
    source: Mapped[str] = mapped_column(String(40), default="dot_calendar")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ParkingSession(Base):
    """Where a vehicle is parked, and until when it may stay.

    ``segment_side_id`` stays null until the guess is confirmed. GPS cannot
    resolve which side of an 11 m street a car is on, so the app confirms in one
    tap rather than automating it blindly, and caches the answer for that spot.
    """

    __tablename__ = "parking_session"

    id: Mapped[uuid.UUID] = _uuid_pk()
    vehicle_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("vehicle.id", ondelete="CASCADE"))

    location = mapped_column(Geography("POINT", srid=4326, spatial_index=False), nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    segment_side_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("street_segment_side.id", ondelete="SET NULL")
    )
    guessed_segment_side_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("street_segment_side.id", ondelete="SET NULL")
    )

    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    confirmed_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("app_user.id"))
    # True when the operator corrected the guess — the signal worth learning from.
    was_corrected: Mapped[bool] = mapped_column(Boolean, default=False)
    # True when the guess came from what was confirmed here before rather
    # than from distance. Recorded so the two can be scored separately.
    guess_from_memory: Mapped[bool] = mapped_column(Boolean, default=False)

    # Cached so the run sheet doesn't recompute rules per render. Recomputed
    # when the rule, the suspension calendar or the confirmed side changes.
    must_move_by: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)

    vehicle: Mapped[Vehicle] = relationship(back_populates="parking_sessions")

    # Two foreign keys point at the same table, so each relationship has to say
    # which one it follows.
    segment_side: Mapped[StreetSegmentSide | None] = relationship(
        foreign_keys=[segment_side_id]
    )
    guessed_segment_side: Mapped[StreetSegmentSide | None] = relationship(
        foreign_keys=[guessed_segment_side_id]
    )

    __table_args__ = (
        Index("ix_parking_vehicle_active", "vehicle_id", "ended_at"),
        Index("ix_parking_location", "location", postgresql_using="gist"),
    )


# ---------------------------------------------------------------------------
# Trips
# ---------------------------------------------------------------------------


class Trip(Base):
    __tablename__ = "trip"

    id: Mapped[uuid.UUID] = _uuid_pk()
    vehicle_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("vehicle.id", ondelete="CASCADE"))

    turo_trip_id: Mapped[str | None] = mapped_column(String(40), unique=True, index=True)
    guest_name: Mapped[str | None] = mapped_column(String(200))

    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    state: Mapped[TripState] = mapped_column(Enum(TripState, name="trip_state"))

    # Which adapter produced this, and when it was last seen. The Turo adapter
    # is best-effort and replaceable, so staleness is surfaced honestly rather
    # than hidden behind a confidently wrong schedule.
    source: Mapped[TripSource] = mapped_column(Enum(TripSource, name="trip_source"))
    synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    earnings_cents: Mapped[int | None] = mapped_column(Integer)

    # What Turo's own reservation detail says, as opposed to what its email
    # said. Null until the extension has pulled it; `detail_synced_at` is how
    # a stale one is told from an unfetched one.
    #
    # `grace_period_ends_at` is Turo's `booking.gracePeriodEnd`, and it is kept
    # for the record rather than used. Measured across all 57 reservations on
    # the live account, every one falls *before the trip starts* — a cluster at
    # exactly 24h before pickup — so it is the free-cancellation deadline and
    # has nothing to do with a late return. Using it to decide whose crossing a
    # toll is would have moved the window to a day before the rental began.
    # `read_grace` holds that conclusion where a test can keep it honest.
    grace_period_ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Turo answering, about this reservation, whether an invoice can still be
    # filed. `TOLL_FILING_WINDOW_DAYS` is a number read off a help page.
    can_file_reimbursement: Mapped[bool | None] = mapped_column(Boolean)
    detail_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Turo's whole reservation detail, as the extension last fetched it. The
    # fields above are the ones something here acts on; the trip view shows
    # the rest, and keeping it means a new question about a rental does not
    # need a new pull to answer.
    turo_detail: Mapped[dict[str, object] | None] = mapped_column(JSONB)
    # The trip's photos (check-in, check-out, trip) and its message thread, as
    # Turo's reservation page fetches them. Lists, kept whole for the trip
    # view; `extras_synced_at` says when, so a finished trip is not re-read on
    # every pull.
    #
    # Deferred, with the receipt below: they are the bulk of a trip row, and
    # only the trip view wants them. Every list and the ledger read the whole
    # trip table, and reading these three along with it was most of what made
    # those pages slow. Deferred means a query that does not ask for them
    # does not get them; touching one on a loaded trip fetches it then.
    turo_photos: Mapped[list[object] | None] = mapped_column(JSONB, deferred=True)
    turo_messages: Mapped[list[object] | None] = mapped_column(JSONB, deferred=True)
    extras_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Turo's receipt for the rental (`/api/reservation/<id>/receipt`), whole: what
    # the guest paid, what the host earned, and the reimbursements on top. The
    # place to see what actually reached the host, and the evidence that a
    # reimbursement was settled.
    turo_receipt: Mapped[dict[str, object] | None] = mapped_column(JSONB, deferred=True)
    receipt_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Miles the tracker recorded over the rental, from Bouncie's odometer at
    # the first and last drive. Set the first time the rental's route is read
    # after it ended; a check on Turo's odometer figure, never a substitute.
    tracker_miles: Mapped[float | None] = mapped_column(Float)
    tracker_miles_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Which version of the counting rule produced them (`TRACKER_MILES_RULE`),
    # so miles counted by an older one are read again.
    tracker_miles_rule: Mapped[int | None] = mapped_column(SmallInteger)
    # The operator looked at what Turo already charged on this rental, which
    # did not square with its crossings, and marked it checked. Held with the
    # charged total it was checked against: a check covers that charge, and a
    # new one from Turo brings the warning back.
    turo_charge_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    turo_charge_checked_cents: Mapped[int | None] = mapped_column(Integer)

    vehicle: Mapped[Vehicle] = relationship(back_populates="trips")

    __table_args__ = (
        CheckConstraint("ends_at > starts_at", name="ck_trip_interval"),
        Index("ix_trip_vehicle_window", "vehicle_id", "starts_at", "ends_at"),
    )


# ---------------------------------------------------------------------------
# The unifying abstraction
# ---------------------------------------------------------------------------


class Task(Base):
    """Every open obligation, whatever produced it.

    Modules produce Tasks; the run sheet consumes nothing else. That is what
    lets "this car is out on a guest trip, so don't nag about street cleaning"
    be one rule over Tasks instead of four modules knowing about each other —
    see ``suppressed_reason``.
    """

    __tablename__ = "task"

    id: Mapped[uuid.UUID] = _uuid_pk()
    vehicle_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("vehicle.id", ondelete="CASCADE"))

    kind: Mapped[TaskKind] = mapped_column(Enum(TaskKind, name="task_kind"))
    state: Mapped[TaskState] = mapped_column(
        Enum(TaskState, name="task_state"), default=TaskState.open, index=True
    )

    title: Mapped[str] = mapped_column(String(200))
    detail: Mapped[str | None] = mapped_column(Text)

    due_by: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    location = mapped_column(Geography("POINT", srid=4326, spatial_index=False), nullable=True)
    location_label: Mapped[str | None] = mapped_column(String(200))

    # Who the task is assigned to. Nullable, and nothing assumes a current
    # user (D7): unassigned means it is the operator's, as every task was
    # before there was anyone else to give one to.
    owner_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("app_user.id", ondelete="SET NULL")
    )

    suppressed_reason: Mapped[str | None] = mapped_column(String(200))

    # What produced this task, so a regenerating module can find its own rows
    # instead of duplicating them. A task typed in by a person or an agent is
    # ``MANUAL_TASK_SOURCE`` with no ``source_id``: nothing regenerates it, and
    # NULLs never collide in ``uq_task_source``, so two of them are two tasks.
    source_kind: Mapped[str | None] = mapped_column(String(40))
    source_id: Mapped[uuid.UUID | None] = mapped_column()

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("app_user.id"))

    vehicle: Mapped[Vehicle] = relationship(back_populates="tasks")
    owner: Mapped[User | None] = relationship(foreign_keys=[owner_id])

    __table_args__ = (
        UniqueConstraint("source_kind", "source_id", "kind", name="uq_task_source"),
        Index("ix_task_open_due", "state", "due_by"),
        Index("ix_task_location", "location", postgresql_using="gist"),
    )


# ---------------------------------------------------------------------------
# Alerts
# ---------------------------------------------------------------------------


class PushSubscription(Base):
    """One browser that has agreed to receive alerts.

    The endpoint is the push service's URL for this browser and is the identity
    of the subscription — a browser that re-subscribes gets a new endpoint, and
    the old one starts returning 410 Gone. ``p256dh`` and ``auth`` are the keys
    the message is encrypted to, so losing them means the subscription can
    still be posted to but never read.

    ``user_id`` says whose device it is, and null means the operator's. That
    is the default on purpose: every subscription made before tasks could be
    assigned is the operator's, and an operator's device hears everything that
    is not addressed to somebody else's. A contractor's device carries their
    row and hears only what is assigned to them. The column arrived with the
    second person; while there was one operator it would have been the same
    row on every device.
    """

    __tablename__ = "push_subscription"

    id: Mapped[uuid.UUID] = _uuid_pk()
    endpoint: Mapped[str] = mapped_column(Text, unique=True)
    p256dh: Mapped[str] = mapped_column(String(140))
    auth: Mapped[str] = mapped_column(String(40))

    # Deleting a person deletes their devices' subscriptions with them rather
    # than nulling this, which would quietly promote a contractor's phone to an
    # operator's and start sending it everything.
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("app_user.id", ondelete="CASCADE"), index=True
    )

    # What subscribed, so a dead subscription can be recognised in a log
    # without having to match endpoint strings by eye.
    label: Mapped[str | None] = mapped_column(String(120))

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # Last accepted delivery, and consecutive failures since. A push service
    # that returns 404 or 410 is saying the subscription is gone for good, so
    # those delete the row; anything else is transient and only counted.
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    failures: Mapped[int] = mapped_column(Integer, default=0)


class Notification(Base):
    """An alert that has been sent, so it is not sent again every poll.

    The poll runs every ten minutes and the condition that triggers an alert —
    a move deadline inside the warning window — stays true for hours. Without a
    record of what has gone out, "Jimmy must move by 9am" arrives eighteen
    times, which trains the operator to ignore it.

    ``dedupe_key`` is what makes two alerts the same alert. It is built from the
    task and the window it fired in, so a second warning closer to the deadline
    is deliberately a different key.
    """

    __tablename__ = "notification"

    id: Mapped[uuid.UUID] = _uuid_pk()
    dedupe_key: Mapped[str] = mapped_column(String(200), unique=True)
    channel: Mapped[str] = mapped_column(String(20))
    title: Mapped[str] = mapped_column(String(200))
    body: Mapped[str | None] = mapped_column(Text)
    task_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("task.id", ondelete="SET NULL"))
    sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # How many subscriptions accepted it. Zero with no error means nothing was
    # subscribed, which is the state the app is in before anyone presses the
    # button and is worth telling apart from a delivery failure.
    delivered: Mapped[int] = mapped_column(Integer, default=0)


class IMessageOutbox(Base):
    """An alert waiting for the Mac Mini to text it, and what became of it.

    The API runs where Messages.app does not, so it queues here and the relay
    on the Mac asks for work, sends with ``osascript`` and reports — the same
    shape as ``ExtensionCommand``. The handle is not copied in: the relay is
    given the person's handle as it is when it claims the message, so a
    person taken off the list, or one who switched back to push, is never
    texted from a stale row.

    queued -> claimed -> sent | failed; queued -> expired (nobody claimed it in
    time); claimed -> abandoned (claimed and never reported). One that ends
    anything but sent, for a person who gets no push alongside it, is pushed
    instead by the next poll, and ``pushed_instead_at`` says when.
    """

    __tablename__ = "imessage_outbox"

    id: Mapped[uuid.UUID] = _uuid_pk()
    # The alert's own key: one text per alert, whatever retries around it.
    dedupe_key: Mapped[str] = mapped_column(String(200), unique=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("app_user.id", ondelete="CASCADE"), index=True
    )
    title: Mapped[str] = mapped_column(String(200))
    body: Mapped[str | None] = mapped_column(Text)
    url: Mapped[str | None] = mapped_column(Text)
    urgent: Mapped[bool] = mapped_column(Boolean, default=False)
    # Whether a push went out alongside it ("both"), so a failed text is not
    # pushed a second time.
    also_pushed: Mapped[bool] = mapped_column(Boolean, default=False)
    task_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("task.id", ondelete="SET NULL"))
    state: Mapped[str] = mapped_column(String(10), index=True)
    queued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # What the relay said, or why nothing was sent.
    result: Mapped[str | None] = mapped_column(Text)
    pushed_instead_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    person: Mapped[User] = relationship()


class IMessageRelayCheckin(Base):
    """When the iMessage relay last asked for work. One row.

    Read before every text is queued: a relay that has not asked lately is
    not running, and a text queued for it would sit there while the deadline
    it is about goes by, so the alert is pushed instead.
    """

    __tablename__ = "imessage_relay_checkin"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    version: Mapped[str | None] = mapped_column(String(20))


class GuestMessage(Base):
    """What a guest actually wrote, kept against the car it is about.

    The only place in this app that stores a guest's prose. Everything else in
    the mail pipeline masks it — the probe exists specifically so that no
    guest's words reach a retained log. This is the opposite case and the
    reason is the same one: the operator confirming which side of the street a
    car is on is acting on what the guest told them, so the message belongs
    next to that decision rather than in another tab.

    Keyed on the Gmail message id. The sync re-reads the same window every ten
    minutes, so without it the same message is stored on every poll.
    """

    __tablename__ = "guest_message"

    id: Mapped[uuid.UUID] = _uuid_pk()
    vehicle_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("vehicle.id", ondelete="CASCADE"))
    trip_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("trip.id", ondelete="SET NULL"))

    gmail_message_id: Mapped[str] = mapped_column(String(128), unique=True)
    guest_name: Mapped[str | None] = mapped_column(String(200))
    body: Mapped[str] = mapped_column(Text)

    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    vehicle: Mapped[Vehicle] = relationship()

    __table_args__ = (Index("ix_guest_message_vehicle_time", "vehicle_id", "received_at"),)


class Toll(Base):
    """One EZPass crossing, and who was driving when it happened.

    Stored rather than computed per upload, because the question is not "what
    does this statement say" but "what have I not billed back yet" — which only
    has an answer if last month's statement is still around.

    A toll with no ``vehicle_id`` is not a failure to be hidden. It is either a
    crossing by a car that is not in this fleet, or a tag nobody has bound to a
    vehicle yet, and both are things the operator can act on once they can see
    them.
    """

    __tablename__ = "toll"

    id: Mapped[uuid.UUID] = _uuid_pk()

    # EZPass's own transaction id where the export has one, and a hash of the
    # crossing where it does not. Unique either way, because re-importing a
    # statement must not double what it says is owed.
    fingerprint: Mapped[str] = mapped_column(String(80), unique=True)

    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    plaza: Mapped[str] = mapped_column(String(60))
    # Integer cents. A reconciliation total built out of floats is a total that
    # disagrees with itself by a penny and cannot be trusted to the dollar.
    amount_cents: Mapped[int] = mapped_column(Integer)

    # Exactly as the statement billed it: a tag number or a plate, never both.
    transponder_id: Mapped[str | None] = mapped_column(String(40), index=True)
    license_plate: Mapped[str | None] = mapped_column(String(16), index=True)
    # The statement's Agency and Entry Plaza. Kept because a plaza code alone
    # is ambiguous — "15" is on the NJ Turnpike and the NY Thruway — and
    # placing a crossing on a map needs to know which.
    agency: Mapped[str | None] = mapped_column(String(40))
    entry_plaza: Mapped[str | None] = mapped_column(String(60))

    vehicle_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("vehicle.id", ondelete="SET NULL")
    )
    trip_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("trip.id", ondelete="SET NULL"))

    # Set when the operator has billed it back. Nullable rather than a boolean
    # so the sheet can say when, not just whether.
    recovered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # When this crossing was asked for, as distinct from paid. Filing was
    # tracked against the *rental* at first, which was safe against asking
    # twice and silently wrong the other way: a crossing arriving on a later
    # statement, for a rental already invoiced, could never be asked for at all
    # — it had a reimbursement against its trip, so it was skipped forever.
    filed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    imported_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    # When E-ZPass posted the crossing to the account, as its own transaction
    # list says: the moment it became visible, as distinct from when it
    # happened (``occurred_at``) and when this system first read it
    # (``imported_at``, only an upper bound, since reads are irregular). It is
    # what measures how late crossings post, which decides how long a rental
    # waits before its tolls are filed. Null on rows from a source that does
    # not carry it (the site's CSV download, reads before extension 1.24.0);
    # a later read that does carry it fills it in, and never overwrites it.
    posted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    vehicle: Mapped[Vehicle | None] = relationship()
    trip: Mapped[Trip | None] = relationship()

    __table_args__ = (Index("ix_toll_unrecovered", "recovered_at", "occurred_at"),)


class Ticket(Base):
    """One New York City parking or camera ticket on a fleet plate.

    From the city's "Open Parking and Camera Violations" data, by plate: parking
    tickets and the speed, red-light and bus-lane cameras. A police stop is
    issued to the driver, not the plate, and never appears here.

    Its own table rather than rows in ``toll``: a toll is a fixed charge, and a
    ticket changes after it is written. Penalties and interest are added, it is
    paid or reduced, it goes to a hearing. So it is updated in place by the
    city's summons number on every read, where a toll is inserted once.

    Billed the way tolls are: to the rental running on the car at the minute it
    was written, or to one returned late past it. The guest owes the fine as
    written; a penalty for paying the city late is the host's.
    """

    __tablename__ = "ticket"

    id: Mapped[uuid.UUID] = _uuid_pk()
    # The city's own number: each read updates the row it already has.
    summons_number: Mapped[str] = mapped_column(String(20), unique=True)
    plate: Mapped[str] = mapped_column(String(16), index=True)
    plate_state: Mapped[str | None] = mapped_column(String(4))
    # parking, speed_camera, red_light_camera or bus_lane_camera.
    kind: Mapped[str] = mapped_column(String(20))
    violation: Mapped[str] = mapped_column(String(80))
    # When it was written, New York time made absolute. A ticket with no time
    # on it is kept at the start of its day with time_known false, and is only
    # billed to a rental that had the car all of that day.
    issued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    time_known: Mapped[bool] = mapped_column(Boolean, default=True)
    county: Mapped[str | None] = mapped_column(String(20))
    precinct: Mapped[str | None] = mapped_column(String(10))
    issuing_agency: Mapped[str | None] = mapped_column(String(60))
    # What the city says, kept as it last said it. Integer cents.
    fine_cents: Mapped[int] = mapped_column(Integer, default=0)
    penalty_cents: Mapped[int] = mapped_column(Integer, default=0)
    interest_cents: Mapped[int] = mapped_column(Integer, default=0)
    reduction_cents: Mapped[int] = mapped_column(Integer, default=0)
    paid_cents: Mapped[int] = mapped_column(Integer, default=0)
    due_cents: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str | None] = mapped_column(String(60))
    # The city's picture of the ticket, for evidence.
    image_url: Mapped[str | None] = mapped_column(Text)

    vehicle_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("vehicle.id", ondelete="SET NULL")
    )
    trip_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("trip.id", ondelete="SET NULL"))
    # As for tolls: asked of the guest or Turo, and paid back.
    filed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    recovered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The host took it on: on a rental's dates but not the guest's to pay (the
    # car was already back, say). Nobody is asked for it. Never set together
    # with recovered_at.
    hosts_own_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Turo's id for the reimbursement request it was filed in, when it was
    # filed through Turo. Several tickets on one rental can share one.
    turo_reimbursement_id: Mapped[str | None] = mapped_column(String(40))
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    vehicle: Mapped[Vehicle | None] = relationship()
    trip: Mapped[Trip | None] = relationship()


class TicketEvidence(Base):
    """A photo that shows a ticket was the guest's: the notice, the camera's
    frames, the plate.

    Kept in the books rather than on the computer that took it, because the
    browser that files the claim on Turo is handed the photos by the API, and
    an agent elsewhere can only reach the API. Uploaded as taken: the guest
    and Turo see the city's own pictures, not a sheet drawn from them.
    """

    __tablename__ = "ticket_evidence"
    __table_args__ = (
        # The same photo uploaded twice is one photo.
        UniqueConstraint("ticket_id", "sha256", name="uq_ticket_evidence_photo"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    ticket_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("ticket.id", ondelete="CASCADE"), index=True
    )
    filename: Mapped[str] = mapped_column(String(200))
    content_type: Mapped[str] = mapped_column(String(40))
    sha256: Mapped[str] = mapped_column(String(64))
    size_bytes: Mapped[int] = mapped_column(Integer)
    data: Mapped[bytes] = mapped_column(LargeBinary, deferred=True)
    added_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ReimbursementInvoice(Base):
    """Money already asked of a guest through Turo.

    Built from the notification mail, which is the only record of it this side
    of the website: Turo tells the host when an invoice is filed, when the
    guest has not responded, and when they have been charged. Three emails, one
    invoice, collapsed onto one row by ``fingerprint``.

    It exists so the tolls page does not ask twice. A crossing already charged
    through a reimbursement is not money waiting to be collected, and showing
    it as such is worse than not showing it at all — the guest has paid it
    once, and a second invoice is a dispute rather than income.
    """

    __tablename__ = "reimbursement_invoice"

    id: Mapped[uuid.UUID] = _uuid_pk()

    # Turo's invoice id where a link carried one, else the reservation and the
    # amount. Unique either way, so the three notifications of one invoice do
    # not become three invoices.
    fingerprint: Mapped[str] = mapped_column(String(80), unique=True)

    reservation_id: Mapped[str] = mapped_column(String(40), index=True)
    turo_invoice_id: Mapped[str | None] = mapped_column(String(80))
    guest_name: Mapped[str | None] = mapped_column(String(200))

    # filed / unanswered / charged. Only the last means the money arrived.
    state: Mapped[str] = mapped_column(String(20))
    total_cents: Mapped[int] = mapped_column(Integer)

    # Every charge on the invoice, as [[label, cents], ...]. Kept because a
    # reimbursement bundles tolls with cleaning, fuel and damage, so the total
    # alone cannot be reconciled against a rental's crossings — and because
    # these labels are Turo's words, which nobody here can read otherwise: the
    # masked probe reports them as <NAME>.
    lines: Mapped[list[list[object]]] = mapped_column(JSONB, default=list)

    # What the invoice charged for tolls specifically, where a line said so.
    # Null when no line was recognisable as tolls.
    toll_cents: Mapped[int | None] = mapped_column(Integer)

    # When the "has been charged" notification was seen. Null while the invoice
    # is only filed, which is the difference between asked and collected.
    charged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # The rental it belongs to, once one with that reservation id exists. Null
    # when the invoice arrived before the trip mail, or for a reservation this
    # fleet has no record of.
    trip_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("trip.id", ondelete="SET NULL"))

    # Turo's invoice page for it, as last read — its status, line items and
    # evidence — for the trip view. Null for one only the mail has described.
    turo_body: Mapped[dict[str, object] | None] = mapped_column(JSONB)

    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    trip: Mapped[Trip | None] = relationship()

    __table_args__ = (Index("ix_reimbursement_trip", "trip_id", "state"),)


class ExtensionCommand(Base):
    """Something the site asked the browser extension to do.

    The site cannot talk to Turo: only the operator's own browser holds that
    session, and the extension is what runs in it. So the site queues a
    command here and the extension, asking every few seconds while Chrome is
    open, claims it, does it, and reports back — which works from a
    phone as long as the laptop is running.

    A filing is never retried. A command that was claimed and never reported
    may have filed and then lost its answer, and filing again is a guest asked
    twice; it is marked abandoned and left for a person.
    """

    __tablename__ = "extension_command"

    id: Mapped[uuid.UUID] = _uuid_pk()
    # "pull" or "file".
    kind: Mapped[str] = mapped_column(String(20))
    trip_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("trip.id", ondelete="SET NULL")
    )
    # queued -> running -> done | failed, or running -> abandoned.
    state: Mapped[str] = mapped_column(String(12), index=True)
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # What the extension said it did, in the same one line its popup shows.
    result: Mapped[str | None] = mapped_column(Text)
    # A Turo setting change: {"operation", "vehicle_id", "values"}. The
    # extension holds the list of operations; this only names one.
    payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    # What the extension reported for it: the setting before and after, and
    # the values that would put it back.
    detail: Mapped[dict[str, Any] | None] = mapped_column(JSONB)

    trip: Mapped[Trip | None] = relationship()


class MessageDraft(Base):
    """A message to a rental's guest, written but not sent until approved.

    Drafted by a person on the site or by Claude through the MCP endpoint, and
    sent only when the operator presses Send on the site, which queues a
    ``message`` command for the extension to post from a Turo tab. Nothing
    else sends one: the MCP tools can draft and read drafts, and there is no
    tool to approve.

    A message is never resent on its own. One that was handed to the extension
    and never reported may have gone out; it is marked failed with that said,
    and a person decides.
    """

    __tablename__ = "message_draft"

    id: Mapped[uuid.UUID] = _uuid_pk()
    trip_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("trip.id", ondelete="CASCADE"), index=True
    )
    body: Mapped[str] = mapped_column(Text)
    # draft -> approved -> sent | failed, or draft -> discarded.
    state: Mapped[str] = mapped_column(String(12), index=True)
    # "site" or "mcp": who wrote it, so a draft from Claude reads as one.
    created_by: Mapped[str] = mapped_column(String(10))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    command_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("extension_command.id", ondelete="SET NULL")
    )
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # What the extension said when it tried.
    result: Mapped[str | None] = mapped_column(Text)

    trip: Mapped[Trip] = relationship()


class FilingProposal(Base):
    """Claude's suggestion that a rental's tolls be filed on Turo.

    A filing asks a guest for money and cannot be taken back, so Claude does
    not file: it proposes, through the MCP endpoint, and the proposal shows on
    the invoices page beside the rental's File button. Pressing File is the
    approval, and is checked by the same ledger rule as any other File press;
    Dismiss is the refusal. Nothing else turns a proposal into a filing.
    """

    __tablename__ = "filing_proposal"

    id: Mapped[uuid.UUID] = _uuid_pk()
    trip_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("trip.id", ondelete="CASCADE"), index=True
    )
    # Claude's reason, shown to the operator beside the button.
    note: Mapped[str | None] = mapped_column(Text)
    # What the ledger said was left to file when it was proposed.
    amount_cents: Mapped[int] = mapped_column(Integer)
    # proposed -> filed (File pressed) | dismissed.
    state: Mapped[str] = mapped_column(String(12), index=True)
    created_by: Mapped[str] = mapped_column(String(10))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    command_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("extension_command.id", ondelete="SET NULL")
    )

    trip: Mapped[Trip] = relationship()
    command: Mapped[ExtensionCommand | None] = relationship()


class EzpassCheck(Base):
    """One look at whether the computer's Chrome is logged in to E-ZPass.

    Posted by the extension after each keep-alive, each read and each automatic
    login attempt. All of them are kept: how long a session really lasts is not
    known, and the gap between the first "in" and the next "out" is the only
    way to find out. See ``ezpass_session``.
    """

    __tablename__ = "ezpass_check"

    id: Mapped[uuid.UUID] = _uuid_pk()
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    # in | out | unknown (the site refused, or was down: neither in nor out).
    state: Mapped[str] = mapped_column(String(8))
    # keepalive | read | relogin
    source: Mapped[str] = mapped_column(String(10))
    # Why an automatic login stopped, by name; the words are in ezpass_session.
    obstacle: Mapped[str | None] = mapped_column(String(30))
    # A login attempt follows this look, so its alert waits for the outcome.
    relogin_pending: Mapped[bool] = mapped_column(Boolean, default=False)
    extension_version: Mapped[str | None] = mapped_column(String(20))


class ExtensionCheckin(Base):
    """When the extension last asked for work, so the site can say whether
    anything is listening before a person waits on a button that cannot fire.
    One row."""

    __tablename__ = "extension_checkin"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    version: Mapped[str | None] = mapped_column(String(20))


class ExtensionBrowser(Base):
    """One browser the extension is loaded in, by the id that copy made up
    for itself the first time it ran.

    More than one can hold the token: a second computer, an old profile.
    Before this each was indistinguishable from the others, and whichever
    asked first took the command, including a copy not logged in to E-ZPass.
    At most one row is ``active``; while one is, only it is handed commands
    and only its looks at the E-ZPass session are kept."""

    __tablename__ = "extension_browser"
    __table_args__ = (
        # At most one active browser, held by the database rather than by care.
        Index(
            "ix_extension_browser_one_active",
            "active",
            unique=True,
            postgresql_where=text("active"),
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    # What the copy calls itself ("Chrome 142 on mac"), for telling two apart.
    name: Mapped[str | None] = mapped_column(String(80))
    version: Mapped[str | None] = mapped_column(String(20))
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    active: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
