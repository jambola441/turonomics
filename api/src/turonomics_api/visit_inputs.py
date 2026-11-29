"""What the visit planner is told, read from the books, and how it answers.

``visits`` decides; this fetches and words. It reads and never writes: no task
is made, no side confirmed, nobody told. The two functions at the bottom are
what the MCP tools call, and each returns plain JSON-able data with its times
in the fleet's own zone.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from geoalchemy2 import Geometry
from geoalchemy2.functions import ST_X, ST_Y
from sqlalchemy import cast, func, select
from sqlalchemy.orm import Session

from turonomics_api import settings, visits
from turonomics_api.asp.schedule import CleaningWindow, Rule
from turonomics_api.db.models import (
    AspRule,
    ParkingSession,
    StreetSegmentSide,
    Task,
    TaskState,
    TelemetryEvent,
    Trip,
    TripState,
    User,
    Vehicle,
)
from turonomics_api.ingest import spots
from turonomics_api.ingest.tasks import active_trip, suspended_dates

# As far as the fleet page's own "Where to?" looks: a walk back, not a drive.
DEFAULT_RADIUS_M = spots.DEFAULT_RADIUS_M
# Enough sides to choose between; the best of them are the point.
DEFAULT_OPTIONS = 8
MOST_OPTIONS = 25
MOST_HORIZON_DAYS = 60
MOST_RADIUS_M = 1500.0

KERB = ("This knows the cleaning rules, not the kerb: it cannot see whether there is a "
        "space on any of these blocks.")


class Refused(Exception):
    """Something asked for that cannot be answered, in words fit to show."""


def estimates() -> visits.Estimates:
    """The planner's assumptions, as configured."""
    return visits.Estimates(
        minutes_by_kind=settings.visit_task_minutes(),
        other_minutes=settings.DEFAULT_VISIT_OTHER_MINUTES,
        travel_minutes=settings.visit_travel_minutes(),
        between_cars_minutes=settings.visit_between_cars_minutes(),
        share_within_m=settings.visit_share_metres(),
        hourly_rate_cents=settings.visit_hourly_rate_cents(),
    )


def _local(moment: datetime | None) -> str | None:
    if moment is None:
        return None
    return moment.astimezone(settings.fleet_timezone()).isoformat(timespec="minutes")


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


def _open_parking(session: Session, vehicle_id: uuid.UUID) -> ParkingSession | None:
    return session.scalar(
        select(ParkingSession)
        .where(ParkingSession.vehicle_id == vehicle_id, ParkingSession.ended_at.is_(None))
        .order_by(ParkingSession.started_at.desc())
        .limit(1)
    )


def _parking_point(session: Session, parking_id: uuid.UUID) -> tuple[float, float] | None:
    geometry = cast(ParkingSession.location, Geometry)
    row = session.execute(
        select(ST_Y(geometry), ST_X(geometry)).where(ParkingSession.id == parking_id)
    ).first()
    return (float(row[0]), float(row[1])) if row and row[0] is not None else None


def _last_position(session: Session, vehicle_id: uuid.UUID) -> tuple[float, float] | None:
    geometry = cast(TelemetryEvent.location, Geometry)
    row = session.execute(
        select(ST_Y(geometry), ST_X(geometry))
        .where(TelemetryEvent.vehicle_id == vehicle_id, TelemetryEvent.location.is_not(None))
        .order_by(TelemetryEvent.occurred_at.desc())
        .limit(1)
    ).first()
    return (float(row[0]), float(row[1])) if row and row[0] is not None else None


def _next_pickup(session: Session, vehicle_id: uuid.UUID, *, after: datetime) -> Trip | None:
    return session.scalar(
        select(Trip)
        .where(Trip.vehicle_id == vehicle_id, Trip.state != TripState.cancelled,
               Trip.starts_at >= after)
        .order_by(Trip.starts_at.asc())
        .limit(1)
    )


def car_state(session: Session, vehicle: Vehicle, *, now: datetime) -> visits.Car:
    """One car as the planner sees it."""
    trip = active_trip(session, vehicle.id, now=now)
    parking = _open_parking(session, vehicle.id)
    if trip is not None:
        # Wherever the guest has it, which is not where the work will be.
        point = None
    elif parking is not None:
        point = _parking_point(session, parking.id)
    else:
        point = _last_position(session, vehicle.id)
    return visits.Car(
        nickname=vehicle.nickname,
        lat=point[0] if point else None,
        lon=point[1] if point else None,
        on_trip_until=trip.ends_at if trip is not None else None,
        parking_session_id=str(parking.id) if parking is not None else None,
        parked_since=parking.started_at if parking is not None else None,
        side_confirmed=parking is not None and parking.segment_side_id is not None,
        has_side_options=parking is not None and parking.guessed_segment_side_id is not None,
    )


def open_tasks(session: Session, *, owner_id: uuid.UUID | None = None) -> list[visits.OpenTask]:
    """Every open task. A suppressed one (the car is out) is not open."""
    query = (
        select(Task, Vehicle.nickname, User.display_name)
        .join(Vehicle, Vehicle.id == Task.vehicle_id)
        .outerjoin(User, User.id == Task.owner_id)
        .where(Task.state == TaskState.open)
        .order_by(Task.due_by.asc().nullslast(), Task.created_at.asc())
    )
    if owner_id is not None:
        query = query.where(Task.owner_id == owner_id)
    return [
        visits.OpenTask(task_id=str(task.id), vehicle=nickname, kind=str(task.kind),
                        title=task.title, due_by=task.due_by, assignee=assignee)
        for task, nickname, assignee in session.execute(query).all()
    ]


def _sides_near(
    session: Session, *, lat: float, lon: float, radius_m: float, large: bool
) -> list[visits.Side]:
    """Sides within reach that somebody has read a sign for, with their rules."""
    point = func.ST_GeogFromText(f"SRID=4326;POINT({lon} {lat})")
    distance = func.ST_Distance(StreetSegmentSide.geom, point)
    query = (
        select(StreetSegmentSide, distance)
        .where(StreetSegmentSide.geom.is_not(None))
        .where(func.ST_DWithin(StreetSegmentSide.geom, point, radius_m))
        .order_by(distance)
    )
    if large:
        query = query.where(StreetSegmentSide.fits_van.is_not(False))
    rows = session.execute(query).all()
    if not rows:
        return []

    # Every side's rules in one query, not one per side: four hundred metres
    # of Brooklyn is a hundred sides.
    rules: dict[uuid.UUID, list[Rule]] = {}
    for rule in session.scalars(
        select(AspRule).where(AspRule.segment_side_id.in_([side.id for side, _ in rows]))
    ):
        rules.setdefault(rule.segment_side_id, []).append(Rule(
            days_of_week=tuple(rule.days_of_week), starts_at=rule.starts_at,
            ends_at=rule.ends_at))
    return [
        visits.Side(
            segment_side_id=str(side.id),
            street_name=side.street_name,
            side=str(side.side.value),
            distance_m=float(metres),
            rules=tuple(rules.get(side.id, ())),
            between=(f"{side.from_cross_street} to {side.to_cross_street}"
                     if side.from_cross_street and side.to_cross_street else None),
        )
        for side, metres in rows
    ]


def _vehicle(session: Session, name: str) -> Vehicle:
    found = session.scalar(
        select(Vehicle).where(func.lower(Vehicle.nickname) == name.strip().lower()))
    if found is None:
        known = sorted(v.nickname for v in session.scalars(select(Vehicle)) if v.nickname)
        raise Refused(f"no car called {name!r}. Known: {', '.join(known)}")
    return found


# ---------------------------------------------------------------------------
# Where to park
# ---------------------------------------------------------------------------


def _window_view(window: CleaningWindow | None) -> dict[str, Any] | None:
    if window is None:
        return None
    return {"starts_at": _local(window.starts_at), "ends_at": _local(window.ends_at)}


def _side_view(advice: visits.SideAdvice) -> dict[str, Any]:
    side = advice.side
    return {
        "segment_side_id": side.segment_side_id,
        "street": side.street_name,
        "side": side.side,
        "between": side.between,
        "distance_m": round(side.distance_m),
        "moves_needed": advice.moves_needed,
        "first_move_by": _local(advice.first_move_by),
        "next_cleaning": _window_view(advice.next_cleaning),
        "cleaning_now": advice.cleaning_now,
    }


def parking_advice(
    session: Session,
    *,
    vehicle: str,
    now: datetime | None = None,
    horizon_days: int = visits.DEFAULT_HORIZON_DAYS,
    radius_m: float = DEFAULT_RADIUS_M,
    limit: int = DEFAULT_OPTIONS,
) -> dict[str, Any]:
    """Nearby street sides for one car, the fewest moves before its pickup first."""
    now = now or datetime.now(UTC)
    tz = settings.fleet_timezone()
    car = _vehicle(session, vehicle)
    trip = active_trip(session, car.id, now=now)
    parking = _open_parking(session, car.id)

    if trip is not None:
        # Out with a guest. The question is where to put it when it is back,
        # and the best guess at where that is, is where it was collected.
        parked_from = trip.ends_at
        before = session.scalar(
            select(ParkingSession)
            .where(ParkingSession.vehicle_id == car.id,
                   ParkingSession.started_at <= trip.starts_at)
            .order_by(ParkingSession.started_at.desc())
            .limit(1)
        )
        origin = _parking_point(session, before.id) if before is not None else None
        measured_from = ("where it was parked before this trip, taken as where it will "
                         "be returned")
        current_side = None
    else:
        parked_from = now
        origin = _parking_point(session, parking.id) if parking is not None else None
        measured_from = "where it is parked now"
        if origin is None:
            origin = _last_position(session, car.id)
            measured_from = "its last reported position"
        current_side = parking.segment_side_id if parking is not None else None
    if origin is None:
        raise Refused(f"{car.nickname} has no known position, so there is nowhere to "
                      "measure from")

    pickup = _next_pickup(session, car.id, after=parked_from)
    horizon = visits.horizon_for(parked_from=parked_from,
                                 next_pickup=pickup.starts_at if pickup else None,
                                 tz=tz, days=horizon_days)
    ranked = visits.rank_sides(
        _sides_near(session, lat=origin[0], lon=origin[1], radius_m=radius_m,
                    large=car.needs_large_spot),
        horizon=horizon, suspended_dates=suspended_dates(session), tz=tz)

    here = str(current_side) if current_side is not None else None
    staying = next((a for a in ranked if a.side.segment_side_id == here), None)
    options = [a for a in ranked if a.side.segment_side_id != here]

    answer: dict[str, Any] = {
        "vehicle": car.nickname,
        "on_trip_until": _local(trip.ends_at) if trip is not None else None,
        "horizon": {
            "from": _local(horizon.starts_at),
            "until": _local(horizon.ends_at),
            "reason": ("the next pickup" if horizon.until_pickup else
                       f"no pickup booked in the next {horizon.days} days, so "
                       f"{horizon.days} days"),
        },
        "measured_from": measured_from,
        "radius_m": round(radius_m),
        # The side it is on now, when that is confirmed and has rules on file.
        "staying_put": _side_view(staying) if staying is not None else None,
        "options": [_side_view(a) for a in options[:limit]],
        "more": max(len(options) - limit, 0),
        "ranking": ("Fewest moves_needed first: each is a cleaning window on that side "
                    "that starts before the horizon ends, and a visit to move the car. "
                    "Then the longest wait before the first one, then the nearest. "
                    "Distances are straight lines."),
        "limits": [KERB,
                   "Sides nobody has read a sign for are left out, not ranked as free."],
    }
    if trip is None and parking is not None and parking.segment_side_id is None:
        answer["needs_confirming"] = {
            "session_id": str(parking.id),
            "why": ("Which side it is on now is not confirmed, so there is no move "
                    "deadline for where it is and staying_put cannot be given. fleet "
                    "lists the sides; confirm_parking sets one."),
        }
    if not ranked:
        answer["limits"].append(
            "No side within the radius has cleaning rules on file. That is missing "
            "data, not an empty street.")
    return answer


# ---------------------------------------------------------------------------
# The visit plan
# ---------------------------------------------------------------------------


def _totals_view(totals: visits.Totals) -> dict[str, Any]:
    view: dict[str, Any] = {"visits": totals.visits, "minutes": totals.minutes}
    if totals.cost_cents is not None:
        view["cost_cents"] = totals.cost_cents
    return view


def _task_view(job: visits.Job) -> dict[str, Any]:
    task = job.task
    return {
        "task_id": task.task_id,
        "vehicle": task.vehicle,
        "kind": task.kind,
        "title": task.title,
        "due_by": _local(task.due_by),
        "not_before": _local(job.earliest),
        "minutes": job.minutes,
        "assignee": task.assignee,
        "late": job.late,
    }


def _visit_view(visit: visits.Visit, rate: visits.Estimates) -> dict[str, Any]:
    view: dict[str, Any] = {
        "window": {
            "earliest_start": _local(visit.earliest_start),
            # null: nothing in it has a deadline, so any time from the earliest.
            "latest_start": _local(visit.latest_start),
        },
        "late": visit.late,
        "assignee": visit.assignee,
        "cars": list(visit.cars),
        "tasks": [_task_view(job) for job in visit.jobs],
        "minutes": {
            "tasks": visit.task_minutes,
            "between_cars": visit.between_cars_minutes,
            "travel": visit.travel_minutes,
            "total": visit.minutes,
        },
    }
    cost = rate.cost_cents(visit.minutes)
    if cost is not None:
        view["cost_cents"] = cost
    return view


def _car_view(car: visits.Car, why: str) -> dict[str, Any]:
    return {"vehicle": car.nickname, "session_id": car.parking_session_id,
            "parked_since": _local(car.parked_since), "why": why}


def visit_plan(
    session: Session,
    *,
    now: datetime | None = None,
    assignee: str | None = None,
    one_person: bool = False,
) -> dict[str, Any]:
    """Every open task across the fleet, grouped into visits. See ``visits``."""
    from turonomics_api import hand_tasks

    now = now or datetime.now(UTC)
    owner_id = None
    if assignee is not None:
        try:
            owner_id = hand_tasks.find_person(session, assignee).id
        except hand_tasks.Refused as exc:
            raise Refused(str(exc)) from exc

    tasks = open_tasks(session, owner_id=owner_id)
    wanted = {task.vehicle for task in tasks}
    cars = {
        vehicle.nickname: car_state(session, vehicle, now=now)
        for vehicle in session.scalars(select(Vehicle).order_by(Vehicle.nickname))
        if vehicle.is_active or vehicle.nickname in wanted
    }
    assumed = estimates()
    plan = visits.plan_visits(tasks, cars, now=now, estimates=assumed, one_person=one_person)

    answer: dict[str, Any] = {
        "visits": [_visit_view(v, assumed) for v in plan.visits],
        "totals": _totals_view(plan.totals),
        "baseline": {**_totals_view(plan.baseline),
                     "what": "the same tasks with a visit each"},
        "saving": {"visits": plan.baseline.visits - plan.totals.visits,
                   "minutes": plan.baseline.minutes - plan.totals.minutes},
        "blocked": [{"task_id": b.task.task_id, "vehicle": b.task.vehicle,
                     "kind": b.task.kind, "title": b.task.title,
                     "due_by": _local(b.task.due_by), "assignee": b.task.assignee,
                     "why": b.reason} for b in plan.blocked],
        "needs_confirming": [
            _car_view(car, "Which side of the street it is on is not confirmed, so it has "
                           "no move deadline and no move is planned for it. That is not "
                           "the same as none being due. fleet lists the sides; "
                           "confirm_parking sets one.")
            for car in plan.needs_confirming],
        "not_covered": [
            _car_view(car, "Parked where no street side is on file, so whether it has to "
                           "move is unknown.")
            for car in plan.not_covered],
        "estimates": {
            "task_minutes": dict(sorted(assumed.minutes_by_kind.items())),
            "other_task_minutes": assumed.other_minutes,
            "travel_minutes_per_visit": assumed.travel_minutes,
            "between_cars_minutes": assumed.between_cars_minutes,
            "share_a_visit_within_m": round(assumed.share_within_m),
            "hourly_rate_cents": assumed.hourly_rate_cents,
            "note": ("Every minute here is a configured estimate, not a measurement; "
                     "read the totals as roughly, not exactly."
                     + ("" if assumed.hourly_rate_cents is not None else
                        " No hourly rate is configured (VISIT_HOURLY_RATE), so there is "
                        "no cost.")),
        },
        "rule": ("Earliest deadline first: a visit is opened for the most pressing task "
                 "and takes every other task that can be done in it, meaning the same "
                 "person, cars within share_a_visit_within_m of each other in a straight "
                 "line, and a start time that is not before any task can begin (now, or "
                 "when its car is back from a guest) and finishes each by its due_by. "
                 "A good grouping, not a proven best one."),
        "limits": [
            KERB,
            "A late task could not be finished by its due_by even if started at once; "
            "its visit says to go as soon as it can be started.",
            "Work for a car still out with a guest becomes a task when the car is back, "
            "so it is not in this plan yet.",
        ],
        "fleet_timezone": str(settings.fleet_timezone()),
    }
    if plan.baseline.cost_cents is not None and plan.totals.cost_cents is not None:
        answer["saving"]["cost_cents"] = plan.baseline.cost_cents - plan.totals.cost_cents
    if assignee is not None:
        answer["only_for"] = assignee
    if one_person:
        answer["one_person"] = ("Planned as if one person did everything; who each task "
                                "is given to was ignored.")
    return answer
