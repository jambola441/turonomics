"""Decide which open tasks deserve a notification right now.

Separate from delivery on purpose. The question "should the operator be told
about this, and in these words" is a fleet question with a right answer that
can be asserted in a test; the question "did the push service accept it" is
plumbing. Keeping them apart also means the rules can be run and logged with no
channel configured at all, which is how the timing gets checked against a real
fleet before any key exists.

A task's deadline stays true for hours, so an alert is pinned to a *stage* of
its approach rather than to the condition. Each stage fires once.

Who an alert is for is decided here too: ``Alert.recipient_id`` is the task's
assignee, or nobody in particular, which means the operator. Which devices that
comes to is delivery's business; see ``notify.webpush``.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

from sqlalchemy import select
from sqlalchemy.orm import Session

from turonomics_api import ezpass_session
from turonomics_api.db.models import Task, TaskState, User, Vehicle
from turonomics_api.settings import asp_alert_lead_minutes, fleet_timezone, site_url

# A deadline that passed a week ago is history, not an alert. The window only
# needs to be long enough that a deploy over a weekend still reports the
# Monday-morning move it slept through.
OVERDUE_WINDOW = timedelta(days=2)

OVERDUE_STAGE = "overdue"


@dataclass(frozen=True)
class Alert:
    """One thing to tell the operator, once."""

    dedupe_key: str
    title: str
    body: str
    url: str
    task_id: uuid.UUID | None = None
    # Push services treat this as a hint about waking the device. A move
    # deadline is worth waking a phone for; nothing else here is.
    urgent: bool = False
    # The person this is for: the task's assignee. None is the operator, as
    # every alert was before a task could be given to anyone.
    recipient_id: uuid.UUID | None = None


def _stage(task: Task, *, now: datetime, leads: list[int]) -> str | None:
    """Which stage of this task's approach ``now`` falls in, if any.

    The *shortest* eligible lead, not the longest. When the service has been
    asleep through several windows — a free Render instance, a deploy, a
    weekend — every one of them is eligible at once, and firing them all sends
    four notifications in the same second saying progressively less true
    things. The shortest is the only one that is still accurate.
    """
    if task.due_by is None:
        return None
    due = task.due_by if task.due_by.tzinfo else task.due_by.replace(tzinfo=UTC)
    if now >= due:
        return OVERDUE_STAGE if now - due <= OVERDUE_WINDOW else None
    for lead in sorted(leads):
        if now >= due - timedelta(minutes=lead):
            return f"lead{lead}"
    return None


def _phrase(due: datetime, *, now: datetime) -> str:
    """How long there is, in words, rounded the way a person would say it."""
    if now >= due:
        minutes = int((now - due).total_seconds() // 60)
        if minutes < 60:
            return f"{minutes} min ago" if minutes else "just now"
        return f"{minutes // 60}h{minutes % 60:02d} ago"
    remaining = int((due - now).total_seconds() // 60)
    if remaining < 60:
        return f"in {remaining} min"
    if remaining < 24 * 60:
        return f"in {remaining // 60}h{remaining % 60:02d}"
    return f"in {remaining // (24 * 60)}d"


def _url(vehicle_id: uuid.UUID) -> str:
    base = site_url()
    joiner = "&" if "?" in base else "?"
    return f"{base}{joiner}{urlencode({'car': str(vehicle_id)})}"


def alert_for(task: Task, vehicle: Vehicle, *, now: datetime, leads: list[int]) -> Alert | None:
    """The alert this task warrants now, or ``None``."""
    stage = _stage(task, now=now, leads=leads)
    if stage is None:
        return None
    due = task.due_by
    assert due is not None  # _stage returns None without one
    if due.tzinfo is None:
        due = due.replace(tzinfo=UTC)
    local = due.astimezone(fleet_timezone())
    when = local.strftime("%-I:%M %p").lower()
    overdue = stage == OVERDUE_STAGE
    # Waking a phone is a cost. The last warning before a deadline and the
    # notice that it has passed earn it; the twelve-hour heads-up does not.
    urgent = overdue or (bool(leads) and stage == f"lead{min(leads)}")
    # The car's name leads, because the operator is reading this on a lock
    # screen and "Jimmy" is the word that says whether it is their problem.
    title = f"{vehicle.nickname}: {task.title}"
    pieces = [f"{'Was due' if overdue else 'By'} {when} ({_phrase(due, now=now)})"]
    if task.location_label:
        pieces.append(task.location_label)
    if task.detail:
        pieces.append(task.detail)
    return Alert(
        # The deadline is part of the key, not just the task and the stage. A
        # move task is reused for the life of a parking session and its
        # ``due_by`` rolls forward to the next cleaning window once one passes
        # — same row, new obligation. Keyed on the task alone, Monday's warning
        # would be suppressed by Thursday's having already gone out.
        dedupe_key=f"task:{task.id}:{int(due.timestamp())}:{stage}",
        title=title,
        body=" — ".join(pieces),
        url=_url(vehicle.id),
        task_id=task.id,
        urgent=urgent,
        recipient_id=task.owner_id,
    )


def _due_phrase(due: datetime, *, now: datetime) -> str:
    """A deadline the way it is said aloud: "3pm", "3:30pm", "Tue 9am"."""
    zone = fleet_timezone()
    local = due.astimezone(zone)
    clock = local.strftime("%-I%p" if local.minute == 0 else "%-I:%M%p").lower()
    if local.date() == now.astimezone(zone).date():
        return clock
    return f"{local.strftime('%a')} {clock}"


def assignment_alert(task: Task, vehicle: Vehicle, assignee: User, *, now: datetime) -> Alert:
    """What to tell someone who has just been given a task: "Clean Jerry — due 3pm".

    Keyed on the task and the person and nothing else, so it is said once per
    person per task. Assigning it to the same person again says nothing, and
    neither does handing it away and back: they were told, and the deadline
    alerts follow the task to whoever holds it.
    """
    # A hand-written title usually names the car already ("Clean Jerry"); one
    # that does not gets the name put in front, as the deadline alerts do.
    headline = task.title
    if vehicle.nickname.lower() not in headline.lower():
        headline = f"{vehicle.nickname}: {headline}"
    if task.due_by is not None:
        due = task.due_by if task.due_by.tzinfo else task.due_by.replace(tzinfo=UTC)
        headline = f"{headline} — due {_due_phrase(due, now=now)}"
    # The name is in the body because an assignee with no device of their own
    # is told through the operator's, and the operator needs to know whose it is.
    pieces = [f"Assigned to {assignee.display_name or 'you'}"]
    if task.location_label:
        pieces.append(task.location_label)
    if task.detail:
        pieces.append(task.detail)
    return Alert(
        dedupe_key=f"task:{task.id}:assigned:{assignee.id}",
        title=headline,
        body=" — ".join(pieces),
        url=_url(vehicle.id),
        task_id=task.id,
        recipient_id=assignee.id,
    )


def assignments_due(session: Session, *, now: datetime | None = None) -> list[Alert]:
    """An assignment alert for every open task that has an assignee.

    All of them, every time, the same way ``alerts_due`` repeats a deadline
    that is still approaching: the dispatcher remembers which have been said.
    That is what lets an assignment that could not be delivered when it was
    made go out on the next poll instead of never.
    """
    now = now or datetime.now(UTC)
    rows = session.execute(
        select(Task, Vehicle, User)
        .join(Vehicle, Vehicle.id == Task.vehicle_id)
        .join(User, User.id == Task.owner_id)
        .where(Task.state == TaskState.open, User.is_active.is_(True))
        .order_by(Task.created_at)
    ).all()
    return [assignment_alert(task, vehicle, user, now=now) for task, vehicle, user in rows]


def ezpass_alerts(session: Session, *, now: datetime) -> list[Alert]:
    """The one thing to say while the computer's Chrome is logged out of E-ZPass.

    Due for as long as it is logged out, and keyed on when this logout was
    first seen: the extension reports it again every few hours and it is still
    said once. Logging back in ends it, and the next logout has a new key.
    """
    found = ezpass_session.status(session)
    if not ezpass_session.alert_due(found, now=now) or found.since is None:
        return []
    body = "Tolls cannot be read until someone logs in at e-zpassny.com in that Chrome."
    if found.obstacle:
        reason = ezpass_session.OBSTACLES.get(found.obstacle, "it could not finish")
        body = f"{body} Automatic login stopped: {reason}."
    return [
        Alert(
            dedupe_key=f"ezpass:logged-out:{int(found.since.timestamp())}",
            title="E-ZPass is logged out on the Mac Mini",
            body=body,
            url=site_url(),
        )
    ]


def alerts_due(session: Session, *, now: datetime | None = None) -> list[Alert]:
    """Every alert the fleet warrants at this moment, before deduplication.

    Deduplication is the dispatcher's job: this says what is true, and the
    dispatcher remembers what has already been said.
    """
    now = now or datetime.now(UTC)
    leads = asp_alert_lead_minutes()
    horizon = now + timedelta(minutes=max(leads)) if leads else now
    rows = session.execute(
        select(Task, Vehicle)
        .join(Vehicle, Vehicle.id == Task.vehicle_id)
        .where(
            Task.state == TaskState.open,
            Task.due_by.is_not(None),
            Task.due_by <= horizon,
            Task.due_by >= now - OVERDUE_WINDOW,
        )
        .order_by(Task.due_by)
    ).all()
    found = [alert_for(task, vehicle, now=now, leads=leads) for task, vehicle in rows]
    deadlines = [alert for alert in found if alert is not None]
    return deadlines + assignments_due(session, now=now) + ezpass_alerts(session, now=now)
