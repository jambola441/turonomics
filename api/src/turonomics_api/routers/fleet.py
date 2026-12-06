"""Fleet state for the UI.

One endpoint that answers "where is everything and what does it need", because
that is the question the run sheet is built from. Assembling it server-side
keeps the client from having to know how parked position is derived.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from turonomics_api.db.base import get_session
from turonomics_api.db.models import (
    MANUAL_TASK_SOURCE,
    GuestMessage,
    ParkingSession,
    StreetSegmentSide,
    Task,
    TaskState,
    TelemetryEvent,
    User,
    Vehicle,
)
from turonomics_api.ingest.parking import SEARCH_RADIUS_M, confirm_side, resolve_side
from turonomics_api.ingest.spots import DEFAULT_RADIUS_M, suggest_spots
from turonomics_api.ingest.tasks import active_trip, next_pickup, refresh_move_task
from turonomics_api.routers.tolls import require_token
from turonomics_api.settings import fleet_timezone, map_tiles
from turonomics_api.visit_inputs import Refused, parking_advice, visit_plan

router = APIRouter(prefix="/api", tags=["fleet"])

# Annotated rather than a Depends() default: same behaviour, and it does not
# read as a mutable default argument to a linter.
DbSession = Annotated[Session, Depends(get_session)]
# Behind TOLLS_TOKEN like the pages that name guests: this says where every
# car is, which guest has it, and lets anyone who can reach it tick off work.
Auth = Annotated[str | None, Header()]


class Position(BaseModel):
    lat: float
    lon: float
    heading: float | None = None
    reported_at: datetime


class SideOption(BaseModel):
    id: uuid.UUID
    street_name: str
    side: str
    distance_m: float | None = None
    is_guess: bool = False
    # True when this option is what was confirmed at this spot before.
    from_memory: bool = False


class ParkingState(BaseModel):
    session_id: uuid.UUID
    since: datetime
    confirmed: bool
    confirmed_side: str | None = None
    street_name: str | None = None
    must_move_by: datetime | None = None
    # No confidence score by design: see SideGuess. The distances in `options`
    # say more, and more honestly, than a number derived from them.
    guess_from_memory: bool = False
    times_confirmed: int = 0
    options: list[SideOption] = []


class TaskItem(BaseModel):
    """One thing the operator has to do."""

    id: uuid.UUID
    kind: str
    title: str
    detail: str | None = None
    due_by: datetime | None = None
    location_label: str | None = None
    # Who it is given to, by name. None is the operator's own.
    assignee: str | None = None
    # Typed in by a person or an agent rather than worked out by a module.
    by_hand: bool = False


class GuestNote(BaseModel):
    """A message a guest sent about this car."""

    received_at: datetime
    guest_name: str | None = None
    body: str


class VehicleState(BaseModel):
    id: uuid.UUID
    nickname: str
    make: str
    model: str
    year: int
    plate: str | None
    has_tracker: bool
    position: Position | None = None
    fuel_percent: float | None = None
    odometer_miles: float | None = None
    battery_status: str | None = None
    on_trip_with: str | None = None
    trip_ends_at: datetime | None = None
    # The next booked rental that has not started: who collects the car, and
    # when. Without it a car leaving tomorrow morning reads as a car sitting
    # idle, and the day gets planned around a car that will not be there.
    next_pickup_with: str | None = None
    next_pickup_at: datetime | None = None
    next_pickup_ends_at: datetime | None = None
    parking: ParkingState | None = None
    open_task_count: int = 0
    # The open ones themselves, soonest first. The count alone was the whole
    # output of the abstraction every other module feeds — a car could have
    # three things to do and no way to find out what they were.
    tasks: list[TaskItem] = []
    # Newest first, and only a couple: this sits beside the "which side of the
    # street?" prompt, where the useful thing is the note that answers it, not
    # a thread.
    guest_notes: list[GuestNote] = []


class FleetResponse(BaseModel):
    as_of: datetime
    vehicles: list[VehicleState]
    untracked_count: int
    # Sent so the client formats deadlines in the zone the rules are written
    # in, rather than in whatever zone the device happens to be set to. A sign
    # says 11:30am in Brooklyn whoever is reading the screen and wherever they
    # are standing.
    fleet_timezone: str
    map_tiles: dict[str, object]


def _latest_located_event(session: Session, vehicle_id: uuid.UUID) -> TelemetryEvent | None:
    return session.scalar(
        select(TelemetryEvent)
        .where(TelemetryEvent.vehicle_id == vehicle_id, TelemetryEvent.location.is_not(None))
        .order_by(TelemetryEvent.occurred_at.desc())
        .limit(1)
    )


def _latest_event(session: Session, vehicle_id: uuid.UUID) -> TelemetryEvent | None:
    return session.scalar(
        select(TelemetryEvent)
        .where(TelemetryEvent.vehicle_id == vehicle_id)
        .order_by(TelemetryEvent.occurred_at.desc())
        .limit(1)
    )


def _lat_lon(session: Session, table: str, row_id: uuid.UUID) -> tuple[float, float] | None:
    """Pull lat/lon out of a geography column.

    Done in SQL rather than by parsing WKB in Python: PostGIS already knows how,
    and the cast to geometry is what exposes ST_X/ST_Y.
    """
    row = session.execute(
        text(
            f"SELECT ST_Y(location::geometry) AS lat, ST_X(location::geometry) AS lon "  # noqa: S608
            f"FROM {table} WHERE id = :id AND location IS NOT NULL"
        ),
        {"id": str(row_id)},
    ).first()
    return (float(row.lat), float(row.lon)) if row else None


# Two, newest first. This is context for a decision, not an inbox — a third
# note from last week pushes the one that matters off the screen.
GUEST_NOTE_LIMIT = 2

# A note older than this is not about where the car is now. Keeping it would
# make a stale "parked on the north side" look current next to a fresh parking
# session, which is exactly the wrong thing to be confidently wrong about.
GUEST_NOTE_WINDOW = timedelta(days=3)


def _open_tasks(session: Session, vehicle_id: uuid.UUID) -> list[TaskItem]:
    """This vehicle's open work, soonest deadline first.

    Suppressed tasks are left out rather than greyed: a car a guest is driving
    is not the operator's to move, and showing the obligation anyway is how a
    run sheet stops being a list of things that are actually true.
    """
    # The assignee's name comes with the task in one query. A lazy load per
    # task would be a query per row on the page that is polled every minute.
    rows = session.execute(
        select(Task, User.display_name)
        .outerjoin(User, User.id == Task.owner_id)
        .where(Task.vehicle_id == vehicle_id, Task.state == TaskState.open)
        # Nulls last: a task with a deadline outranks one without, and Postgres
        # sorts NULL first on ASC unless told otherwise.
        .order_by(Task.due_by.asc().nullslast(), Task.created_at.asc())
    ).all()
    return [
        TaskItem(
            id=t.id,
            kind=str(t.kind),
            title=t.title,
            detail=t.detail,
            due_by=t.due_by,
            location_label=t.location_label,
            assignee=assignee,
            by_hand=t.source_kind == MANUAL_TASK_SOURCE,
        )
        for t, assignee in rows
    ]


def _guest_notes(session: Session, vehicle_id: uuid.UUID) -> list[GuestNote]:
    rows = session.scalars(
        select(GuestMessage)
        .where(
            GuestMessage.vehicle_id == vehicle_id,
            GuestMessage.received_at >= datetime.now(UTC) - GUEST_NOTE_WINDOW,
        )
        .order_by(GuestMessage.received_at.desc())
        .limit(GUEST_NOTE_LIMIT)
    ).all()
    return [
        GuestNote(received_at=r.received_at, guest_name=r.guest_name, body=r.body) for r in rows
    ]


def _parking_state(session: Session, vehicle: Vehicle) -> ParkingState | None:
    parking = session.scalar(
        select(ParkingSession)
        .where(ParkingSession.vehicle_id == vehicle.id, ParkingSession.ended_at.is_(None))
        .order_by(ParkingSession.started_at.desc())
        .limit(1)
    )
    if parking is None:
        return None

    pos = _lat_lon(session, "parking_session", parking.id)
    options: list[SideOption] = []
    times_confirmed = 0
    if pos is not None:
        guess = resolve_side(session, lat=pos[0], lon=pos[1],
                             needs_large_spot=vehicle.needs_large_spot)
        times_confirmed = guess.times_confirmed
        distance = func.ST_Distance(
            StreetSegmentSide.geom,
            func.ST_GeogFromText(f"SRID=4326;POINT({pos[1]} {pos[0]})"),
        ).label("distance_m")
        # Bounded by the same radius the guess uses. Without it, a vehicle far
        # from any signed block is offered the nearest segments anywhere in the
        # dataset — a car upstate gets handed Brooklyn kerbs to confirm, and
        # confirming one would produce a deadline for a street it is nowhere
        # near.
        nearby = session.execute(
            select(StreetSegmentSide, distance)
            .where(StreetSegmentSide.geom.is_not(None))
            .where(
                func.ST_DWithin(
                    StreetSegmentSide.geom,
                    func.ST_GeogFromText(f"SRID=4326;POINT({pos[1]} {pos[0]})"),
                    SEARCH_RADIUS_M,
                )
            )
            .order_by(distance)
            .limit(4)
        ).all()
        for seg, dist in nearby:
            is_guess = guess.segment_side is not None and seg.id == guess.segment_side.id
            options.append(SideOption(
                id=seg.id, street_name=seg.street_name, side=seg.side.value,
                distance_m=round(float(dist), 1),
                is_guess=is_guess,
                from_memory=is_guess and guess.remembered,
            ))

    confirmed = parking.segment_side
    return ParkingState(
        session_id=parking.id,
        since=parking.started_at,
        confirmed=parking.segment_side_id is not None,
        confirmed_side=confirmed.side.value if confirmed else None,
        street_name=confirmed.street_name if confirmed else None,
        must_move_by=parking.must_move_by,
        guess_from_memory=parking.guess_from_memory,
        times_confirmed=times_confirmed,
        options=options,
    )


@router.get("/fleet", response_model=FleetResponse)
def get_fleet(session: DbSession, authorization: Auth = None) -> FleetResponse:
    require_token(authorization)
    return fleet_state(session)


def fleet_state(session: Session) -> FleetResponse:
    """Every car now, for the route above and for the writes that answer with one."""
    now = datetime.now(UTC)
    states: list[VehicleState] = []
    untracked = 0

    for vehicle in session.scalars(
        select(Vehicle).where(Vehicle.is_active.is_(True)).order_by(Vehicle.nickname)
    ):
        if not vehicle.bouncie_imei:
            untracked += 1

        located = _latest_located_event(session, vehicle.id)
        latest = _latest_event(session, vehicle.id)

        position = None
        if located is not None:
            coords = _lat_lon(session, "telemetry_event", located.id)
            if coords:
                position = Position(lat=coords[0], lon=coords[1],
                                    heading=located.heading_deg,
                                    reported_at=located.occurred_at)

        trip = active_trip(session, vehicle.id, now=now)
        pickup = next_pickup(session, vehicle.id, now=now)
        open_tasks = session.scalar(
            select(func.count()).select_from(Task).where(
                Task.vehicle_id == vehicle.id, Task.state == TaskState.open
            )
        ) or 0

        states.append(VehicleState(
            id=vehicle.id, nickname=vehicle.nickname, make=vehicle.make,
            model=vehicle.model, year=vehicle.year, plate=vehicle.plate,
            has_tracker=bool(vehicle.bouncie_imei),
            position=position,
            fuel_percent=latest.fuel_percent if latest else None,
            odometer_miles=latest.odometer_miles if latest else None,
            battery_status=latest.battery_status if latest else None,
            on_trip_with=trip.guest_name if trip else None,
            trip_ends_at=trip.ends_at if trip else None,
            next_pickup_with=pickup.guest_name if pickup else None,
            next_pickup_at=pickup.starts_at if pickup else None,
            next_pickup_ends_at=pickup.ends_at if pickup else None,
            parking=_parking_state(session, vehicle),
            open_task_count=int(open_tasks),
            tasks=_open_tasks(session, vehicle.id),
            guest_notes=_guest_notes(session, vehicle.id),
        ))

    return FleetResponse(
        as_of=now,
        vehicles=states,
        untracked_count=untracked,
        fleet_timezone=str(fleet_timezone()),
        map_tiles=map_tiles(),
    )


class ConfirmRequest(BaseModel):
    segment_side_id: uuid.UUID


@router.post("/parking/{session_id}/confirm", response_model=VehicleState)
def confirm_parking_side(
    session_id: uuid.UUID,
    body: ConfirmRequest,
    session: DbSession,
    authorization: Auth = None,
) -> VehicleState:
    """Apply the operator's answer to 'which side are you on?'.

    This is the step that turns a coin-flip guess into a deadline, so it is the
    only thing that can produce one.
    """
    require_token(authorization)
    parking = session.get(ParkingSession, session_id)
    if parking is None or parking.ended_at is not None:
        raise HTTPException(404, "no open parking session with that id")

    side = session.get(StreetSegmentSide, body.segment_side_id)
    if side is None:
        raise HTTPException(404, "unknown street segment side")

    confirm_side(session, parking_session=parking, segment_side=side,
                 confirmed_at=datetime.now(UTC))
    vehicle = session.get(Vehicle, parking.vehicle_id)
    if vehicle is None:  # pragma: no cover - the FK makes this unreachable
        raise HTTPException(500, "parking session has no vehicle")
    refresh_move_task(session, vehicle=vehicle, now=datetime.now(UTC))
    session.commit()

    fleet = fleet_state(session)
    for v in fleet.vehicles:
        if v.id == vehicle.id:
            return v
    raise HTTPException(500, "vehicle vanished mid-request")


def _vehicle_after(session: Session, vehicle_id: uuid.UUID) -> VehicleState:
    """The car's whole state, so the client re-renders from one round trip."""
    for v in fleet_state(session).vehicles:
        if v.id == vehicle_id:
            return v
    raise HTTPException(500, "vehicle vanished mid-request")


@router.post("/tasks/{task_id}/done", response_model=VehicleState)
def complete_task(
    task_id: uuid.UUID, session: DbSession, authorization: Auth = None
) -> VehicleState:
    """Tick a task off.

    Idempotent: ticking an already-done task is success, not a 409. The button
    is on a phone and the network is the network — a double tap must not be an
    error the operator has to think about.

    Note that a street-cleaning task reopens by itself when its deadline rolls
    to the next sweep, because that is a new obligation rather than the same
    one. See ``refresh_move_task``.
    """
    require_token(authorization)
    task = session.get(Task, task_id)
    if task is None:
        raise HTTPException(404, "no task with that id")
    if task.state is not TaskState.done:
        task.state = TaskState.done
        task.completed_at = datetime.now(UTC)
        session.commit()
    return _vehicle_after(session, task.vehicle_id)


@router.post("/tasks/{task_id}/undo", response_model=VehicleState)
def reopen_task(
    task_id: uuid.UUID, session: DbSession, authorization: Auth = None
) -> VehicleState:
    """Put a task back, for the tap that was meant for the one below it.

    Only reopens something that was done. A cancelled task is one a module
    retired because it stopped being true — a move task for a spot the car has
    left — and resurrecting that from the UI would put a lie back on the run
    sheet.
    """
    require_token(authorization)
    task = session.get(Task, task_id)
    if task is None:
        raise HTTPException(404, "no task with that id")
    if task.state is TaskState.cancelled:
        raise HTTPException(409, "that task was retired because it stopped applying")
    if task.state is not TaskState.open:
        task.state = TaskState.open
        task.completed_at = None
        task.completed_by_id = None
        session.commit()
    return _vehicle_after(session, task.vehicle_id)


class SpotSuggestion(BaseModel):
    """A block worth moving to.

    ``next_cleaning`` is the only thing this is confident about. There is no
    field for whether a space is free because the app cannot see the kerb, and
    inventing one would be the most useful lie it could tell.
    """

    segment_side_id: uuid.UUID
    street_name: str
    side: str
    between: str | None = None
    distance_m: float
    next_cleaning: datetime | None = None
    fits_van: bool | None = None


class SpotsResponse(BaseModel):
    vehicle_id: uuid.UUID
    searched_from: Position
    radius_m: float
    spots: list[SpotSuggestion]


@router.get("/vehicles/{vehicle_id}/spots", response_model=SpotsResponse)
def suggest_parking(
    vehicle_id: uuid.UUID,
    session: DbSession,
    radius_m: float = DEFAULT_RADIUS_M,
    authorization: Auth = None,
) -> SpotsResponse:
    """Where to move this car, ranked by how long it could then be forgotten.

    A separate call rather than part of the fleet payload: it is a spatial
    query per vehicle, and it is only wanted at the moment somebody is about to
    drive the car somewhere. Running it for four cars on every sixty-second
    refresh would cost the database real work to answer a question nobody asked.
    """
    require_token(authorization)
    vehicle = session.get(Vehicle, vehicle_id)
    if vehicle is None:
        raise HTTPException(404, "no vehicle with that id")

    located = _latest_located_event(session, vehicle.id)
    coords = _lat_lon(session, "telemetry_event", located.id) if located else None
    if coords is None:
        raise HTTPException(
            409, "no recent position for that vehicle, so there is nothing to search around"
        )

    parking = session.scalar(
        select(ParkingSession)
        .where(ParkingSession.vehicle_id == vehicle.id, ParkingSession.ended_at.is_(None))
        .order_by(ParkingSession.started_at.desc())
        .limit(1)
    )
    found = suggest_spots(
        session,
        vehicle=vehicle,
        lat=coords[0],
        lon=coords[1],
        radius_m=radius_m,
        # The block it is on is the one it has to leave.
        exclude_side_id=parking.segment_side_id if parking else None,
    )
    return SpotsResponse(
        vehicle_id=vehicle.id,
        searched_from=Position(
            lat=coords[0],
            lon=coords[1],
            heading=located.heading_deg if located else None,
            reported_at=located.occurred_at if located else datetime.now(UTC),
        ),
        radius_m=radius_m,
        spots=[
            SpotSuggestion(
                segment_side_id=s.segment_side_id,
                street_name=s.street_name,
                side=s.side,
                between=(
                    f"{s.from_cross_street} to {s.to_cross_street}"
                    if s.from_cross_street and s.to_cross_street
                    else None
                ),
                distance_m=round(s.distance_m, 1),
                next_cleaning=s.next_cleaning,
                fits_van=s.fits_van,
            )
            for s in found
        ],
    )


@router.get("/visits")
def get_visit_plan(session: DbSession, authorization: Auth = None) -> dict[str, Any]:
    """Every open task across the fleet, grouped into the fewest visits.

    The same answer the MCP ``plan_visits`` tool gives, for the fleet page. A
    separate call rather than part of the fleet payload, like the spots: it is
    wanted when somebody is deciding when to go, not on every refresh. It reads
    and changes nothing.
    """
    require_token(authorization)
    return visit_plan(session)


@router.get("/vehicles/{vehicle_id}/parking-advice")
def get_parking_advice(
    vehicle_id: uuid.UUID, session: DbSession, authorization: Auth = None
) -> dict[str, Any]:
    """Where to move this car, ranked by the moves each side would cost.

    What the page's "Where to?" asks for: the same answer the MCP
    ``parking_advice`` tool gives. ``/spots`` ranks by how long a side stays
    clear; this counts the sweeps before the next guest collects the car,
    which is the number of visits a side would cost. It reads and changes
    nothing.
    """
    require_token(authorization)
    vehicle = session.get(Vehicle, vehicle_id)
    if vehicle is None:
        raise HTTPException(404, "no vehicle with that id")
    try:
        return parking_advice(session, vehicle=vehicle.nickname, limit=5)
    except Refused as exc:
        raise HTTPException(409, str(exc)) from exc
