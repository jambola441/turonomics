"""Tasks somebody typed in, and who they are given to.

Every other task is worked out by a module from something that is true about
a car: where it is parked, when a guest hands it back. These are the ones that
are true because a person said so: "clean Jerry before the 4pm pickup". They
sit on the same run sheet and take the same deadline alerts; what differs is
that nothing regenerates them, so they can be made twice and they can be taken
back out.

Assignment is here too, and applies to any task, typed in or not. The person a
task is given to is told once, at the moment it is given.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from turonomics_api.db.models import (
    MANUAL_TASK_SOURCE,
    IMessageOutbox,
    Notification,
    PushSubscription,
    Task,
    TaskKind,
    TaskState,
    User,
    Vehicle,
)
from turonomics_api.notify import imessage, webpush
from turonomics_api.notify.alerts import Alert, assignment_alert
from turonomics_api.notify.dispatch import DispatchResult, send_once
from turonomics_api.settings import fleet_timezone, site_url

log = logging.getLogger("turonomics.hand_tasks")

# The kinds a person can ask for. The rest belong to modules: a street-cleaning
# move is derived from where the car is parked, and one typed in by hand would
# sit beside the real one saying something the parking session does not.
HAND_KINDS = (TaskKind.clean, TaskKind.maintenance, TaskKind.fuel, TaskKind.turnaround)

TITLE_MAX = 200
NAME_MAX = 200


class Refused(Exception):
    """Something asked for that will not be done, in words fit to show."""


# ---------------------------------------------------------------------------
# People
# ---------------------------------------------------------------------------


def people(session: Session) -> list[User]:
    """Everyone a task can be given to, by name."""
    return list(session.scalars(
        select(User)
        .where(User.is_active.is_(True), User.display_name.is_not(None))
        .order_by(func.lower(User.display_name))
    ).all())


def _names(session: Session) -> str:
    names = [p.display_name for p in people(session) if p.display_name]
    if not names:
        return "Nobody can be assigned yet; add_person adds someone by name."
    return f"Who can be assigned: {', '.join(names)}."


def find_person(session: Session, name: str) -> User:
    """The one person this name means.

    The whole name in any case first; failing that, the one person whose name
    contains it, so "sam" finds "Sam R." while there is one Sam. Two matches
    are refused rather than guessed at: the wrong person would be told.
    """
    wanted = name.strip().lower()
    if not wanted:
        raise Refused("assignee is a person's name. " + _names(session))
    everyone = people(session)
    exact = [p for p in everyone if (p.display_name or "").lower() == wanted]
    found = exact or [p for p in everyone if wanted in (p.display_name or "").lower()]
    if len(found) == 1:
        return found[0]
    if found:
        names = ", ".join(p.display_name or "" for p in found)
        raise Refused(f"{name!r} could be any of: {names}. Give the whole name.")
    raise Refused(f"nobody called {name!r}. " + _names(session))


def add_person(session: Session, name: str) -> tuple[User, bool]:
    """Someone to give tasks to, known by name alone. Returns (person, created).

    Adding a name that is already there gives that person back, and brings back
    one who was removed, with the devices they had.
    """
    wanted = " ".join(name.split())
    if not wanted:
        raise Refused("name is what to call them, as it should read on a task")
    if len(wanted) > NAME_MAX:
        raise Refused(f"name is at most {NAME_MAX} characters")
    existing = session.scalar(
        select(User).where(func.lower(User.display_name) == wanted.lower())
    )
    if existing is not None:
        created = not existing.is_active
        existing.is_active = True
        session.commit()
        return existing, created
    person = User(display_name=wanted, is_active=True)
    session.add(person)
    session.commit()
    return person, True


def remove_person(session: Session, name: str) -> User:
    """Stop offering someone as an assignee. Refused while they hold open tasks.

    Marked inactive rather than deleted: finished tasks still say who did them,
    and add_person with the same name puts them back.
    """
    person = find_person(session, name)
    held = session.scalar(
        select(func.count()).select_from(Task)
        .where(Task.owner_id == person.id, Task.state == TaskState.open)
    ) or 0
    if held:
        raise Refused(
            f"{person.display_name} still has {held} open task(s). Give them to someone "
            "else or unassign them with assign_task first."
        )
    person.is_active = False
    session.commit()
    return person


# Says "leave the handle as it is", as distinct from ``None``, which clears it.
KEEP = object()


def set_alert_channel(
    session: Session, name: str, *, channel: str | None = None, handle: object = KEEP,
) -> tuple[User, str]:
    """Change how a person hears about their tasks. Returns (person, what changed).

    A handle without a channel leaves the channel alone; clearing the handle
    of someone on iMessage puts them back on push, since a text with nowhere
    to go is an alert nobody gets.
    """
    person = find_person(session, name)
    if channel is None and handle is KEEP:
        raise Refused("give channel (push, imessage or both), imessage_handle, or both")
    if channel is not None and channel not in imessage.CHANNELS:
        raise Refused("channel is one of: " + ", ".join(imessage.CHANNELS))
    new_handle = person.imessage_handle
    if handle is not KEEP:
        if handle is None:
            new_handle = None
        elif isinstance(handle, str):
            try:
                new_handle = imessage.normalize_handle(handle)
            except imessage.BadHandle as exc:
                raise Refused(str(exc)) from exc
        else:
            raise Refused("imessage_handle is a phone number or email, or null to clear it")
    new_channel = channel or person.alert_channel
    said = []
    if new_channel != imessage.PUSH and new_handle is None:
        if channel is not None:
            raise Refused(
                f"{person.display_name} has no iMessage handle yet; give imessage_handle too"
            )
        new_channel = imessage.PUSH
        said.append("with no handle left, their alerts go by push again")
    before = (person.alert_channel, imessage.mask(person.imessage_handle))
    person.imessage_handle = new_handle
    person.alert_channel = new_channel
    session.commit()
    after = (person.alert_channel, imessage.mask(person.imessage_handle))
    said.insert(0, "nothing changed" if before == after
                else f"was {before[0]} ({before[1] or 'no handle'}), now {after[0]} "
                     f"({after[1] or 'no handle'})")
    return person, "; ".join(said)


TEST_EVERY = 60  # seconds between test texts to one person


def queue_test_text(session: Session, name: str, *, now: datetime | None = None) -> str:
    """Queue one test iMessage to a person on the list. Says what will happen."""
    now = now or datetime.now(UTC)
    person = find_person(session, name)
    if not imessage.wants_text(person):
        raise Refused(
            f"{person.display_name} is not set up for iMessage (channel {person.alert_channel}, "
            f"handle {imessage.mask(person.imessage_handle) or 'none'}); set_alert_channel first"
        )
    if not imessage.listening(session, now=now):
        raise Refused(imessage.status(session, now=now)["explanation"])
    key = f"test:{person.id}:{int(now.timestamp())}"
    recent = session.scalar(
        select(func.count()).select_from(IMessageOutbox).where(
            IMessageOutbox.user_id == person.id,
            IMessageOutbox.dedupe_key.startswith(f"test:{person.id}:"),
            IMessageOutbox.queued_at > now - timedelta(seconds=TEST_EVERY),
        )
    )
    if recent:
        raise Refused("a test text to them was queued under a minute ago; imessage_status shows it")
    alert = Alert(
        dedupe_key=key,
        title="Turonomics test",
        body=f"Task alerts for {person.display_name} will arrive here as iMessages.",
        url=site_url(),
        recipient_id=person.id,
    )
    # also_pushed, so a test that fails is reported and not pushed instead:
    # the test is of the text, and a push would make it look as if it worked.
    imessage.queue(session, alert, person, also_pushed=True, now=now)
    session.commit()
    return (f"a test text to {person.display_name} at {imessage.mask(person.imessage_handle)} "
            "is queued; the relay sends it within a minute and imessage_status shows the result")


def device_counts(session: Session) -> dict[uuid.UUID, int]:
    """How many devices each person has tied to their name."""
    rows = session.execute(
        select(PushSubscription.user_id, func.count())
        .where(PushSubscription.user_id.is_not(None))
        .group_by(PushSubscription.user_id)
    ).all()
    return {user_id: count for user_id, count in rows if user_id is not None}


def open_task_counts(session: Session) -> dict[uuid.UUID, int]:
    rows = session.execute(
        select(Task.owner_id, func.count())
        .where(Task.owner_id.is_not(None), Task.state == TaskState.open)
        .group_by(Task.owner_id)
    ).all()
    return {owner_id: count for owner_id, count in rows if owner_id is not None}


# ---------------------------------------------------------------------------
# Tasks
# ---------------------------------------------------------------------------


def _car(session: Session, name: str) -> Vehicle:
    wanted = name.strip().lower()
    found = session.scalar(select(Vehicle).where(func.lower(Vehicle.nickname) == wanted))
    if found is None:
        known = sorted(v.nickname for v in session.scalars(select(Vehicle)) if v.nickname)
        raise Refused(f"no car called {name!r}. Known: {', '.join(known)}")
    return found


def add_task(
    session: Session,
    *,
    vehicle: str,
    kind: str,
    title: str,
    detail: str | None = None,
    due_by: datetime | None = None,
    assignee: str | None = None,
    now: datetime | None = None,
) -> Task:
    """Put a task on a car's run sheet. Calling it twice makes two tasks."""
    now = now or datetime.now(UTC)
    car = _car(session, vehicle)
    allowed = {str(k): k for k in HAND_KINDS}
    if kind not in allowed:
        raise Refused(
            f"kind is one of: {', '.join(allowed)}. The other kinds are worked out by "
            "the books, not typed in."
        )
    wording = " ".join(title.split())
    if not wording:
        raise Refused("title is the task in a few words, like 'Clean Jerry'")
    if len(wording) > TITLE_MAX:
        raise Refused(f"title is at most {TITLE_MAX} characters; the rest belongs in detail")
    if due_by is not None:
        if due_by.tzinfo is None:
            # As the site's datetime-local input and add_rental read one.
            due_by = due_by.replace(tzinfo=fleet_timezone())
        if due_by <= now:
            # A deadline already gone would alert as overdue the moment it was
            # saved, and is far more often a wrong date than a real one.
            raise Refused(f"due_by {due_by.isoformat()} has already passed")
    # Looked up before anything is saved, so a misspelt name leaves no task.
    person = find_person(session, assignee) if assignee is not None else None

    task = Task(
        vehicle_id=car.id,
        kind=allowed[kind],
        state=TaskState.open,
        title=wording,
        detail=(detail or "").strip() or None,
        due_by=due_by,
        owner_id=person.id if person else None,
        source_kind=MANUAL_TASK_SOURCE,
        source_id=None,
    )
    session.add(task)
    session.commit()
    return task


def get_task(session: Session, task_id: uuid.UUID) -> Task:
    task = session.get(Task, task_id)
    if task is None:
        raise Refused("no task with that id")
    return task


def assign(session: Session, task_id: uuid.UUID, assignee: str | None) -> Task:
    """Give an open task to someone, or to nobody with ``None``."""
    task = get_task(session, task_id)
    if task.state is not TaskState.open:
        raise Refused(f"that task is {task.state}, not open; there is nothing left to assign")
    person = find_person(session, assignee) if assignee is not None else None
    task.owner_id = person.id if person else None
    session.commit()
    return task


def cancel(session: Session, task_id: uuid.UUID) -> Task:
    """Take a typed-in task back out. Refused for one a module produced.

    A module's task is cancelled by the module when it stops being true, and
    comes back on its next run if it is still true, so cancelling one by hand
    would only hide it until then.
    """
    task = get_task(session, task_id)
    if task.source_kind != MANUAL_TASK_SOURCE:
        raise Refused(
            "that task was worked out by the books, not typed in, and only a typed-in "
            "task can be removed. complete_task ticks it off instead."
        )
    if task.state is not TaskState.cancelled:
        task.state = TaskState.cancelled
        session.commit()
    return task


def tell_assignee(
    session: Session, task: Task, *, now: datetime | None = None,
    http: httpx.Client | None = None,
) -> str:
    """Tell the task's assignee it is theirs, once. Says what happened.

    Never raises: the task is saved by now, and a push service having a bad
    minute must not turn that into an error. Whatever is not delivered here
    goes out with the next poll, which finds every assigned task still untold.
    """
    person = session.get(User, task.owner_id) if task.owner_id else None
    if person is None:
        return "nobody is assigned"
    now = now or datetime.now(UTC)
    vehicle = session.get(Vehicle, task.vehicle_id)
    assert vehicle is not None  # the foreign key says so
    result = DispatchResult()
    try:
        send_once(session, assignment_alert(task, vehicle, person, now=now), result,
                  now=now, http=http)
        session.commit()
    except Exception as exc:  # noqa: BLE001 - the task is saved; telling is best effort
        session.rollback()
        log.warning("could not tell the assignee about a task: %s", exc)
        return "not sent; it goes out with the next poll"
    name = person.display_name or "the assignee"
    if result.already_sent:
        return f"{name} was already told about this task"
    if result.retrying:
        return "not delivered; it is tried again with the next poll"
    record = session.scalar(
        select(Notification).where(
            Notification.dedupe_key == assignment_alert(task, vehicle, person, now=now).dedupe_key
        )
    )
    if record is not None and record.channel.startswith(imessage.NAME):
        said = (f"{name} was sent an iMessage: it is queued for the relay on the Mac, which "
                "sends it within a minute (imessage_status shows whether it went)")
        if record.channel != imessage.NAME:
            said += f", and a notification to {record.delivered} device(s)"
        return said
    note = f"; {result.notes[0]}" if result.notes else ""
    if not webpush.configured():
        return "push is not set up on the server, so it was only logged" + note
    if record is None or not record.delivered:
        return "no device is subscribed to alerts, so nobody was reached" + note
    return f"{name} was sent a notification" + note
