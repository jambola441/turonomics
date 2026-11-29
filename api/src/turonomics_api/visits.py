"""Fewer trips to the cars: where to park one, and which tasks share a visit.

The cars live on the street, and keeping them legal and ready is paid for in
visits: somebody goes to a car, does something to it and comes home. Two
questions decide how many visits a week takes, and this answers both.

**Where to park.** A side of a street costs one visit for every cleaning
window that starts while the car is on it. A side whose next window starts
after the next guest collects the car costs none. So sides are ranked by the
number of windows before the pickup, then by how long until the first.

**Which tasks share a visit.** Every open task has a stretch of time it can be
done in: not before the car is back from a guest, and finished by its
deadline. Tasks whose stretches overlap, on cars a short walk apart, for the
same person, are one visit.

Everything here is a function of plain data handed in. Nothing reads the
database, the clock or the environment, so the rules can be tested exactly,
and ``visit_inputs`` is the only place that knows where the data comes from.
Nothing here changes anything either: it is advice.

Two things about time.

Cleaning windows are local wall-clock (see ``asp.schedule``), and so is a
horizon of "fourteen days": it ends at the same time of day a fortnight on,
whatever the clocks did in between. That is built in the fleet's zone.

Durations are the opposite. "Forty-five minutes before the deadline" is
elapsed time, and Python subtracts a timedelta from a zoned datetime on the
wall clock, which is an hour out across a clock change. So every instant is
taken to UTC before any arithmetic or comparison, and only put back in the
fleet's zone to be shown.

What this cannot know, and says rather than hides: whether there is a space at
the kerb, how long anything really takes (the minutes are configured
estimates), and when a car whose parking side nobody confirmed has to move.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from turonomics_api.asp.schedule import (
    CleaningWindow,
    Rule,
    is_in_cleaning_window,
    next_cleaning_window,
)

# How far ahead to count cleaning windows for a car with no pickup booked.
DEFAULT_HORIZON_DAYS = 14

# More windows than any side has in the longest horizon asked for; a stop for
# a loop that would otherwise trust its inputs to end it.
_MAX_WINDOWS = 400


def _utc(moment: datetime) -> datetime:
    return moment.astimezone(UTC)


# ---------------------------------------------------------------------------
# Where to park
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Side:
    """One side of one block, with the cleaning rules read off its sign."""

    segment_side_id: str
    street_name: str
    side: str
    distance_m: float
    rules: tuple[Rule, ...]
    between: str | None = None


@dataclass(frozen=True)
class Horizon:
    """The stretch a parking choice has to last for."""

    starts_at: datetime
    ends_at: datetime
    # True when it ends at a booked pickup, False when at the stated number
    # of days because nothing is booked inside them.
    until_pickup: bool
    days: int


@dataclass(frozen=True)
class SideAdvice:
    side: Side
    # Cleaning windows that start inside the horizon. Each is a time the car
    # has to be somewhere else, which is a visit.
    moves_needed: int
    # The first of them; None when there are none.
    first_move_by: datetime | None
    # The next window whether or not it falls inside the horizon.
    next_cleaning: CleaningWindow | None
    # Being swept at the moment the car would arrive. Not somewhere to park.
    cleaning_now: bool


def horizon_for(
    *,
    parked_from: datetime,
    next_pickup: datetime | None,
    tz: ZoneInfo,
    days: int = DEFAULT_HORIZON_DAYS,
) -> Horizon:
    """From when the car is parked until its next pickup, or ``days`` on.

    The days are local ones: the horizon ends at the same wall-clock time
    ``days`` later. A pickup further off than that is treated as not booked
    yet, so a rental two months away does not turn every side into a dozen
    moves and the ranking into noise.
    """
    local = parked_from.astimezone(tz)
    limit = local + timedelta(days=days)  # wall-clock, on purpose
    if next_pickup is not None and _utc(parked_from) < _utc(next_pickup) <= _utc(limit):
        return Horizon(parked_from, next_pickup, until_pickup=True, days=days)
    return Horizon(parked_from, limit, until_pickup=False, days=days)


def cleaning_windows(
    rules: Sequence[Rule],
    *,
    after: datetime,
    until: datetime,
    suspended_dates: Iterable[date] = (),
    tz: ZoneInfo,
) -> list[CleaningWindow]:
    """Every window that starts after ``after`` and before ``until``.

    A window starting exactly at ``until`` is left out: the horizon ends when
    the guest drives off, and a sweep that begins at that minute finds the
    kerb empty.
    """
    suspended = frozenset(suspended_dates)
    found: list[CleaningWindow] = []
    cursor = after
    while len(found) < _MAX_WINDOWS:
        window = next_cleaning_window(list(rules), now=cursor, suspended_dates=suspended, tz=tz)
        if window is None or _utc(window.starts_at) >= _utc(until):
            break
        found.append(window)
        cursor = window.starts_at
    return found


def rank_sides(
    sides: Iterable[Side],
    *,
    horizon: Horizon,
    suspended_dates: Iterable[date] = (),
    tz: ZoneInfo,
) -> list[SideAdvice]:
    """Sides in the order worth parking on, best first.

    Fewest moves before the horizon ends; among equals, the longest wait
    before the first one; among those, the nearest. A side being swept as the
    car would arrive goes last whatever else is true of it.

    A side with no rules is left out, not ranked first. No rules means nobody
    has read a sign there, and "zero moves" built out of missing data would
    be this module's most confident answer and its least reliable.
    """
    suspended = frozenset(suspended_dates)
    ranked: list[SideAdvice] = []
    for side in sides:
        if not side.rules:
            continue
        within = cleaning_windows(side.rules, after=horizon.starts_at, until=horizon.ends_at,
                                  suspended_dates=suspended, tz=tz)
        ranked.append(SideAdvice(
            side=side,
            moves_needed=len(within),
            first_move_by=within[0].starts_at if within else None,
            next_cleaning=within[0] if within else next_cleaning_window(
                list(side.rules), now=horizon.starts_at, suspended_dates=suspended, tz=tz),
            cleaning_now=is_in_cleaning_window(
                list(side.rules), now=horizon.starts_at, suspended_dates=suspended, tz=tz),
        ))

    def order(advice: SideAdvice) -> tuple[bool, int, float, float, str, str]:
        first = advice.first_move_by
        # Negated so that a later first move sorts earlier.
        wait = -_utc(first).timestamp() if first is not None else 0.0
        return (advice.cleaning_now, advice.moves_needed, wait, advice.side.distance_m,
                advice.side.street_name, advice.side.side)

    ranked.sort(key=order)
    return ranked


# ---------------------------------------------------------------------------
# Which tasks share a visit
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Estimates:
    """How long things are assumed to take. Configured guesses, all of them."""

    minutes_by_kind: Mapping[str, int]
    other_minutes: int
    # Getting there and back, once per visit.
    travel_minutes: int
    # Walking to each further car within a visit.
    between_cars_minutes: int
    # How far apart two cars may be and still share a visit, straight line.
    share_within_m: float
    hourly_rate_cents: int | None = None

    def minutes_for(self, kind: str) -> int:
        return self.minutes_by_kind.get(kind, self.other_minutes)

    def cost_cents(self, minutes: int) -> int | None:
        if self.hourly_rate_cents is None:
            return None
        return round(minutes * self.hourly_rate_cents / 60)


@dataclass(frozen=True)
class Car:
    """What the planner needs to know about a car, and nothing else."""

    nickname: str
    lat: float | None = None
    lon: float | None = None
    # When the guest who has it now is due to bring it back; None when it is
    # not out.
    on_trip_until: datetime | None = None
    # The open parking session, when there is one.
    parking_session_id: str | None = None
    parked_since: datetime | None = None
    # Whether the operator has said which side of the street it is on. Only a
    # confirmed side has a move deadline.
    side_confirmed: bool = False
    # Whether there is any side on file near enough to confirm.
    has_side_options: bool = False


@dataclass(frozen=True)
class OpenTask:
    task_id: str
    vehicle: str
    kind: str
    title: str
    due_by: datetime | None = None
    assignee: str | None = None


@dataclass(frozen=True)
class Job:
    """A task with the stretch of time it can be done in."""

    task: OpenTask
    minutes: int
    # Not before this: now, or when the car is back from its guest.
    earliest: datetime
    # It cannot be finished by its deadline even if started at ``earliest``.
    late: bool


@dataclass(frozen=True)
class Visit:
    jobs: tuple[Job, ...]
    cars: tuple[str, ...]
    assignee: str | None
    earliest_start: datetime
    # The last moment to start and still finish everything in time. None when
    # nothing in the visit has a deadline.
    latest_start: datetime | None
    task_minutes: int
    between_cars_minutes: int
    travel_minutes: int

    @property
    def minutes(self) -> int:
        return self.task_minutes + self.between_cars_minutes + self.travel_minutes

    @property
    def late(self) -> bool:
        return any(job.late for job in self.jobs)


@dataclass(frozen=True)
class Blocked:
    task: OpenTask
    reason: str


@dataclass(frozen=True)
class Totals:
    visits: int
    minutes: int
    cost_cents: int | None


@dataclass(frozen=True)
class Plan:
    visits: tuple[Visit, ...]
    totals: Totals
    # The same tasks with a visit each, so the saving is visible.
    baseline: Totals
    # Tasks that cannot be done by their deadline at all, and why.
    blocked: tuple[Blocked, ...] = ()
    # Parked cars whose side nobody has confirmed. They have no move deadline,
    # so no move is planned for them, which is not the same as none being due.
    needs_confirming: tuple[Car, ...] = ()
    # Parked where no side is on file, so there is nothing to confirm.
    not_covered: tuple[Car, ...] = ()
    estimates: Estimates | None = field(default=None, compare=False)


def distance_m(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Straight-line metres between two (lat, lon) points.

    An equirectangular approximation, which over the few hundred metres this
    is asked about is right to well under a metre. It is a straight line
    through buildings either way.
    """
    lat = math.radians((a[0] + b[0]) / 2)
    dy = math.radians(b[0] - a[0])
    dx = math.radians(b[1] - a[1]) * math.cos(lat)
    return 6_371_000.0 * math.hypot(dx, dy)


def _near(a: Car, b: Car, within_m: float) -> bool:
    if a.nickname == b.nickname:
        return True
    if a.lat is None or a.lon is None or b.lat is None or b.lon is None:
        # A car nobody can place is not assumed to be next to anything.
        return False
    return distance_m((a.lat, a.lon), (b.lat, b.lon)) <= within_m


def _in_doing_order(jobs: Iterable[Job]) -> list[Job]:
    """Late ones first, then the soonest deadline, then those with none."""
    far = datetime.max.replace(tzinfo=UTC)

    def order(job: Job) -> tuple[bool, datetime, datetime, str, str]:
        due = _utc(job.task.due_by) if job.task.due_by is not None else far
        return (not job.late, _utc(job.earliest) if job.late else due, due,
                job.task.vehicle, job.task.task_id)

    return sorted(jobs, key=order)


def _window(
    jobs: Sequence[Job], *, n_cars: int, estimates: Estimates
) -> tuple[datetime, datetime | None]:
    """When a visit doing all of ``jobs`` can start: (earliest, latest).

    The tasks are done in deadline order, so each has to be finished by its
    own deadline rather than all of them by the first. A late task is already
    past saving, and what it asks is to be started the moment it can be.
    """
    earliest = max(_utc(job.earliest) for job in jobs)
    latest: datetime | None = None
    elapsed = timedelta(minutes=estimates.between_cars_minutes * max(n_cars - 1, 0))
    for job in _in_doing_order(jobs):
        elapsed += timedelta(minutes=job.minutes)
        if job.late:
            cap = _utc(job.earliest)
        elif job.task.due_by is not None:
            cap = _utc(job.task.due_by) - elapsed
        else:
            continue
        latest = cap if latest is None else min(latest, cap)
    return earliest, latest


def _fits(
    jobs: Sequence[Job], cars: Mapping[str, Car], estimates: Estimates, *, one_person: bool
) -> bool:
    if not one_person and len({job.task.assignee for job in jobs}) > 1:
        return False
    names = sorted({job.task.vehicle for job in jobs})
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            if not _near(cars[a], cars[b], estimates.share_within_m):
                return False
    earliest, latest = _window(jobs, n_cars=len(names), estimates=estimates)
    return latest is None or earliest <= latest


def _visit(jobs: Sequence[Job], estimates: Estimates, *, one_person: bool) -> Visit:
    ordered = tuple(_in_doing_order(jobs))
    names = tuple(sorted({job.task.vehicle for job in ordered}))
    earliest, latest = _window(ordered, n_cars=len(names), estimates=estimates)
    return Visit(
        jobs=ordered,
        cars=names,
        assignee=None if one_person else ordered[0].task.assignee,
        earliest_start=earliest,
        latest_start=latest,
        task_minutes=sum(job.minutes for job in ordered),
        between_cars_minutes=estimates.between_cars_minutes * (len(names) - 1),
        travel_minutes=estimates.travel_minutes,
    )


def plan_visits(
    tasks: Iterable[OpenTask],
    cars: Mapping[str, Car],
    *,
    now: datetime,
    estimates: Estimates,
    one_person: bool = False,
) -> Plan:
    """Group open tasks into as few visits as the rule below finds.

    The rule, which is greedy and says so:

    1. Give each task its stretch. It cannot start before now, nor before the
       car is back from the guest who has it. It has to be finished by its
       ``due_by``. A task due before its car is back cannot be done in time by
       anybody and is reported as blocked, not planned.
    2. Put the tasks in order of deadline, the ones already too late to finish
       in time first, the ones with no deadline last.
    3. Open a visit for the first task. Go down the rest in order and add each
       one that fits: it is for the same person (unless ``one_person``), its
       car is within ``share_within_m`` of every car already in the visit, and
       there is still a moment to start at which every task has begun no
       earlier than it may and is finished, in deadline order, by its own
       deadline.
    4. Repeat from 3 with what is left.

    Taking the earliest deadline first and filling its visit is the classic
    answer for intervals on a line and is the fewest visits when tasks take no
    time and cars are all in one place. With durations and distance it is a
    good answer rather than a proven best one, which for four cars is the
    right trade: the plan can be read and checked by hand.
    """
    blocked: list[Blocked] = []
    jobs: list[Job] = []
    for task in tasks:
        car = cars[task.vehicle]
        earliest = _utc(now)
        if car.on_trip_until is not None and _utc(car.on_trip_until) > earliest:
            earliest = _utc(car.on_trip_until)
            if task.due_by is not None and _utc(task.due_by) <= earliest:
                blocked.append(Blocked(
                    task, "the car is out with a guest until after this is due"))
                continue
        minutes = estimates.minutes_for(task.kind)
        late = (task.due_by is not None
                and earliest + timedelta(minutes=minutes) > _utc(task.due_by))
        jobs.append(Job(task=task, minutes=minutes, earliest=earliest, late=late))

    remaining = _in_doing_order(jobs)
    visits: list[Visit] = []
    while remaining:
        group = [remaining[0]]
        for job in remaining[1:]:
            if _fits([*group, job], cars, estimates, one_person=one_person):
                group.append(job)
        visits.append(_visit(group, estimates, one_person=one_person))
        taken = {job.task.task_id for job in group}
        remaining = [job for job in remaining if job.task.task_id not in taken]

    far = datetime.max.replace(tzinfo=UTC)
    visits.sort(key=lambda v: (v.latest_start or far, v.earliest_start, v.cars))

    planned = sum(v.minutes for v in visits)
    alone = sum(job.minutes + estimates.travel_minutes for job in jobs)
    parked = [c for c in cars.values()
              if c.parking_session_id is not None and c.on_trip_until is None
              and not c.side_confirmed]
    return Plan(
        visits=tuple(visits),
        totals=Totals(len(visits), planned, estimates.cost_cents(planned)),
        baseline=Totals(len(jobs), alone, estimates.cost_cents(alone)),
        blocked=tuple(blocked),
        needs_confirming=tuple(sorted((c for c in parked if c.has_side_options),
                                      key=lambda c: c.nickname)),
        not_covered=tuple(sorted((c for c in parked if not c.has_side_options),
                                 key=lambda c: c.nickname)),
        estimates=estimates,
    )
