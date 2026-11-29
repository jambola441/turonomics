"""Tasks typed in through the MCP server, who they are given to, and who is told.

Three things have to hold. A typed-in task is a task like any other on the run
sheet, except that it can be taken back out. The person it is given to hears
about it once. And an alert about somebody's task reaches that person's
devices and nobody else's, without the operator's own alerts changing at all.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from turonomics_api import hand_tasks
from turonomics_api.db.models import (
    MANUAL_TASK_SOURCE,
    Notification,
    PushSubscription,
    Task,
    TaskKind,
    TaskState,
    User,
    Vehicle,
)
from turonomics_api.notify.alerts import alerts_due, assignment_alert
from turonomics_api.notify.dispatch import LOG_ONLY, dispatch
from turonomics_api.notify.vapid import generate_private_key
from turonomics_api.settings import fleet_timezone

from .conftest import requires_db

pytestmark = requires_db

TOKEN = "s3cret"
AUTH = {"Authorization": f"Bearer {TOKEN}"}

# From RFC 8291's worked example, so the encryption runs rather than being
# stubbed past.
UA_PUBLIC = "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4"
AUTH_SECRET = "BTBZMqHH6r4Tts7J_aSIgg"

OPERATOR_PHONE = "https://push.example.net/s/operator"
SAM_PHONE = "https://push.example.net/s/sam"
RIO_PHONE = "https://push.example.net/s/rio"

# A Friday afternoon in New York, in winter: 1pm, with a pickup at 4.
NOW = datetime(2026, 12, 4, 18, 0, tzinfo=UTC)


def call(client: Any, tool: str, /, **arguments: Any) -> dict[str, Any]:
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": tool, "arguments": arguments}}
    result: dict[str, Any] = client.post("/mcp", json=body, headers=AUTH).json()["result"]
    return result


def data(client: Any, tool: str, /, **arguments: Any) -> dict[str, Any]:
    result = call(client, tool, **arguments)
    assert result["isError"] is False, result
    parsed: dict[str, Any] = json.loads(result["content"][0]["text"])
    return parsed


def refusal(client: Any, tool: str, /, **arguments: Any) -> str:
    result = call(client, tool, **arguments)
    assert result["isError"] is True, result
    text: str = result["content"][0]["text"]
    return text


@pytest.fixture()
def token(monkeypatch) -> None:
    monkeypatch.setenv("TOLLS_TOKEN", TOKEN)
    # No channel, so a tool call never reaches for the network: alerts are
    # decided and recorded, which is what these tests read.
    monkeypatch.delenv("VAPID_PRIVATE_KEY", raising=False)


@pytest.fixture()
def configured(monkeypatch) -> None:
    monkeypatch.setenv("VAPID_PRIVATE_KEY", generate_private_key())
    monkeypatch.setenv("VAPID_SUBJECT", "mailto:ops@example.com")
    monkeypatch.setenv("ASP_ALERT_LEAD_MINUTES", "720,60")


@pytest.fixture()
def jerry(session) -> Vehicle:
    car = Vehicle(nickname="Jerry", make="Toyota", model="Corolla", year=2025)
    session.add(car)
    session.commit()
    return car


@pytest.fixture()
def sam(session) -> User:
    person = User(display_name="Sam")
    session.add(person)
    session.commit()
    return person


def _person(session, name: str) -> User:
    person = User(display_name=name)
    session.add(person)
    session.commit()
    return person


def _device(session, endpoint: str, person: User | None = None) -> PushSubscription:
    row = PushSubscription(endpoint=endpoint, p256dh=UA_PUBLIC, auth=AUTH_SECRET,
                           user_id=person.id if person else None)
    session.add(row)
    session.commit()
    return row


def _push_service(seen: list[str], status: int = 201) -> httpx.Client:
    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(status)

    return httpx.Client(transport=httpx.MockTransport(handle))


def _tasks(client: Any, car: str = "Jerry") -> list[dict[str, Any]]:
    vehicle = next(v for v in data(client, "fleet")["vehicles"] if v["nickname"] == car)
    tasks: list[dict[str, Any]] = vehicle["tasks"]
    return tasks


def _future(hours: float = 3) -> datetime:
    return (datetime.now(UTC) + timedelta(hours=hours)).replace(microsecond=0)


# ---------------------------------------------------------------------------
# add_task
# ---------------------------------------------------------------------------


def test_a_task_is_added_to_a_car_and_fleet_shows_who_has_it(
    api_client, token, session, jerry, sam
) -> None:
    due = _future()
    out = data(api_client, "add_task", vehicle="jerry", kind="clean", title="Clean Jerry",
               detail="before the pickup", due_by=due.isoformat(), assignee="sam")
    task = out["task"]
    assert task["kind"] == "clean" and task["state"] == "open"
    assert task["assignee"] == "Sam" and task["by_hand"] is True
    assert datetime.fromisoformat(task["due_by"]) == due

    row = session.get(Task, uuid.UUID(task["task_id"]))
    assert row.kind is TaskKind.clean
    assert (row.source_kind, row.source_id) == (MANUAL_TASK_SOURCE, None)
    assert row.owner_id == sam.id and row.vehicle_id == jerry.id

    [shown] = _tasks(api_client)
    assert shown["id"] == task["task_id"]
    assert (shown["kind"], shown["assignee"], shown["by_hand"]) == ("clean", "Sam", True)
    assert datetime.fromisoformat(shown["due_by"]) == due
    assert shown["detail"] == "before the pickup"


def test_a_task_nobody_is_given_is_the_operators(api_client, token, session, jerry) -> None:
    out = data(api_client, "add_task", vehicle="Jerry", kind="fuel", title="Fuel Jerry")
    assert out["task"]["assignee"] is None and out["task"]["due_by"] is None
    assert out["notification"] == "nobody is assigned"
    [shown] = _tasks(api_client)
    assert shown["assignee"] is None and shown["by_hand"] is True
    assert session.scalars(select(Notification)).all() == []


def test_a_time_without_a_zone_is_new_york_time(api_client, token, session, jerry) -> None:
    local = (datetime.now(fleet_timezone()) + timedelta(days=2)).replace(
        hour=16, minute=0, second=0, microsecond=0)
    out = data(api_client, "add_task", vehicle="Jerry", kind="clean", title="Clean Jerry",
               due_by=local.strftime("%Y-%m-%d %H:%M"))
    assert datetime.fromisoformat(out["task"]["due_by"]) == local
    row = session.get(Task, uuid.UUID(out["task"]["task_id"]))
    assert row.due_by == local.astimezone(UTC)


def test_adding_twice_makes_two_tasks(api_client, token, session, jerry) -> None:
    """Nothing regenerates a typed-in task, so there is nothing to make the
    second call the same task. Two calls must not collide on uq_task_source
    either: that would be a 500 instead of a duplicate."""
    first = data(api_client, "add_task", vehicle="Jerry", kind="clean", title="Clean Jerry")
    second = data(api_client, "add_task", vehicle="Jerry", kind="clean", title="Clean Jerry")
    assert first["task"]["task_id"] != second["task"]["task_id"]
    assert len(_tasks(api_client)) == 2


@pytest.mark.parametrize(
    ("arguments", "says"),
    [
        ({"vehicle": "Jolene"}, "no car called"),
        ({"kind": "asp_move"}, "kind is one of"),
        ({"kind": "trip_end"}, "kind is one of"),
        ({"title": "   "}, "title is"),
        ({"title": "x" * 201}, "at most 200"),
        ({"due_by": "next tuesday"}, "due_by is"),
        ({"due_by": "2020-01-01 09:00"}, "already passed"),
        ({"assignee": "Alex"}, "nobody called 'Alex'"),
        ({"assignee": 7}, "assignee is"),
        ({"detail": 7}, "detail is"),
    ],
)
def test_a_task_that_cannot_be_added_says_why_and_adds_nothing(
    api_client, token, session, jerry, sam, arguments, says
) -> None:
    good = {"vehicle": "Jerry", "kind": "clean", "title": "Clean Jerry"}
    assert says in refusal(api_client, "add_task", **{**good, **arguments})
    assert session.scalars(select(Task)).all() == []


def test_a_name_that_could_be_two_people_is_not_guessed(api_client, token, session, jerry) -> None:
    _person(session, "Sam R")
    _person(session, "Sam T")
    said = refusal(api_client, "add_task", vehicle="Jerry", kind="clean", title="Clean Jerry",
                   assignee="sam")
    assert "Sam R" in said and "Sam T" in said
    assert session.scalars(select(Task)).all() == []
    # The whole name is not ambiguous, and neither is part of one name alone.
    out = data(api_client, "add_task", vehicle="Jerry", kind="clean", title="Clean Jerry",
               assignee="sam t")
    assert out["task"]["assignee"] == "Sam T"


def test_an_exact_name_wins_over_a_longer_one_containing_it(
    api_client, token, session, jerry
) -> None:
    _person(session, "Sam")
    _person(session, "Samantha")
    out = data(api_client, "add_task", vehicle="Jerry", kind="clean", title="Clean Jerry",
               assignee="SAM")
    assert out["task"]["assignee"] == "Sam"


# ---------------------------------------------------------------------------
# assign_task
# ---------------------------------------------------------------------------


def test_a_task_is_given_to_someone_and_taken_back(api_client, token, session, jerry, sam) -> None:
    task_id = data(api_client, "add_task", vehicle="Jerry", kind="clean",
                   title="Clean Jerry")["task"]["task_id"]
    given = data(api_client, "assign_task", task_id=task_id, assignee="Sam")
    assert given["task"]["assignee"] == "Sam"
    assert _tasks(api_client)[0]["assignee"] == "Sam"

    back = data(api_client, "assign_task", task_id=task_id, assignee=None)
    assert back["task"]["assignee"] is None and back["notification"] == "nobody is assigned"
    assert session.get(Task, uuid.UUID(task_id)).owner_id is None
    assert _tasks(api_client)[0]["assignee"] is None


def test_a_task_the_books_worked_out_can_be_given_to_someone_too(
    api_client, token, session, jerry, sam
) -> None:
    move = Task(vehicle_id=jerry.id, kind=TaskKind.asp_move, title="Move Jerry",
                source_kind="parking_session", source_id=uuid.uuid4())
    session.add(move)
    session.commit()
    given = data(api_client, "assign_task", task_id=str(move.id), assignee="Sam")
    assert given["task"]["assignee"] == "Sam" and given["task"]["by_hand"] is False


def test_an_assignment_that_cannot_be_made_says_why(api_client, token, session, jerry, sam) -> None:
    task_id = data(api_client, "add_task", vehicle="Jerry", kind="clean",
                   title="Clean Jerry", assignee="Sam")["task"]["task_id"]
    assert "nobody called" in refusal(api_client, "assign_task", task_id=task_id, assignee="Alex")
    assert session.get(Task, uuid.UUID(task_id)).owner_id == sam.id, "a bad name changes nothing"
    # Leaving the assignee out is not the same as saying null: one is a
    # mistake, and reading it as "unassign" would quietly take a task away.
    assert "assignee is" in refusal(api_client, "assign_task", task_id=task_id)
    assert session.get(Task, uuid.UUID(task_id)).owner_id == sam.id
    assert "no task" in refusal(api_client, "assign_task", task_id=str(uuid.uuid4()),
                                assignee="Sam")
    data(api_client, "complete_task", task_id=task_id)
    assert "not open" in refusal(api_client, "assign_task", task_id=task_id, assignee=None)


# ---------------------------------------------------------------------------
# remove_task
# ---------------------------------------------------------------------------


def test_a_typed_in_task_is_removed_and_can_be_put_back(
    api_client, token, session, jerry, sam
) -> None:
    due = _future()
    added = data(api_client, "add_task", vehicle="Jerry", kind="clean", title="Clean Jerry",
                 detail="inside and out", due_by=due.isoformat(), assignee="Sam")["task"]
    out = data(api_client, "remove_task", task_id=added["task_id"])
    assert out["removed"]["state"] == "cancelled"
    assert session.get(Task, uuid.UUID(added["task_id"])).state is TaskState.cancelled
    assert _tasks(api_client) == [], "off the run sheet"
    assert alerts_due(session) == [], "and nothing more is said about it"

    again = data(api_client, "remove_task", task_id=added["task_id"])
    assert again["removed"]["state"] == "cancelled", "removing twice is not an error"

    back = data(api_client, "add_task", **out["re_add"])["task"]
    assert back["task_id"] != added["task_id"]
    same = ("vehicle", "kind", "title", "detail", "assignee")
    assert {k: back[k] for k in same} == {k: added[k] for k in same}
    assert datetime.fromisoformat(back["due_by"]) == due


def test_a_task_the_books_worked_out_is_not_removed(api_client, token, session, jerry) -> None:
    """A module's task comes back on its next run if it is still true, so
    cancelling it by hand would only hide a street-cleaning move for a while."""
    move = Task(vehicle_id=jerry.id, kind=TaskKind.asp_move, title="Move Jerry",
                source_kind="parking_session", source_id=uuid.uuid4())
    unsourced = Task(vehicle_id=jerry.id, kind=TaskKind.fuel, title="Fuel Jerry")
    session.add_all([move, unsourced])
    session.commit()
    for task in (move, unsourced):
        assert "only a typed-in task" in refusal(api_client, "remove_task", task_id=str(task.id))
        session.refresh(task)
        assert task.state is TaskState.open
    assert "no task" in refusal(api_client, "remove_task", task_id=str(uuid.uuid4()))


# ---------------------------------------------------------------------------
# people
# ---------------------------------------------------------------------------


def test_people_are_added_listed_and_removed_by_name(api_client, token, session, jerry) -> None:
    assert data(api_client, "people")["people"] == []
    assert "add_person" in refusal(api_client, "add_task", vehicle="Jerry", kind="clean",
                                   title="Clean Jerry", assignee="Sam")

    added = data(api_client, "add_person", name="  Sam ")
    assert added["added"] is True and added["person"]["name"] == "Sam"
    sam = session.scalars(select(User)).one()
    assert sam.email is None and sam.google_sub is None, "a name, and nothing else of them"
    assert added["person"]["alerts_link"].endswith(f"me={sam.id}")

    again = data(api_client, "add_person", name="sam")
    assert again["added"] is False
    assert len(session.scalars(select(User)).all()) == 1, "the same name is the same person"

    _device(session, SAM_PHONE, sam)
    data(api_client, "add_task", vehicle="Jerry", kind="clean", title="Clean Jerry",
         assignee="Sam")
    [listed] = data(api_client, "people")["people"]
    assert (listed["name"], listed["open_tasks"], listed["devices"]) == ("Sam", 1, 1)
    assert "id" not in listed and "email" not in listed


def test_someone_holding_open_tasks_is_not_removed(api_client, token, session, jerry) -> None:
    data(api_client, "add_person", name="Sam")
    task_id = data(api_client, "add_task", vehicle="Jerry", kind="clean", title="Clean Jerry",
                   assignee="Sam")["task"]["task_id"]
    assert "1 open task" in refusal(api_client, "remove_person", name="Sam")
    assert session.scalars(select(User)).one().is_active is True

    data(api_client, "assign_task", task_id=task_id, assignee=None)
    assert data(api_client, "remove_person", name="Sam")["removed"] == "Sam"
    assert data(api_client, "people")["people"] == []
    assert "nobody called" in refusal(api_client, "assign_task", task_id=task_id, assignee="Sam")

    assert data(api_client, "add_person", name="Sam")["added"] is True, "and back again"
    assert len(session.scalars(select(User)).all()) == 1
    assert data(api_client, "assign_task", task_id=task_id,
                assignee="Sam")["task"]["assignee"] == "Sam"


def test_a_person_needs_a_name(api_client, token, session) -> None:
    assert "name is" in refusal(api_client, "add_person", name="  ")
    assert "name is" in refusal(api_client, "add_person")
    assert "at most" in refusal(api_client, "add_person", name="x" * 201)
    assert "nobody called" in refusal(api_client, "remove_person", name="Sam")
    assert session.scalars(select(User)).all() == []


@pytest.mark.parametrize("tool", ["add_task", "assign_task", "remove_task", "people",
                                  "add_person", "remove_person"])
def test_none_of_it_answers_without_the_token(api_client, token, session, jerry, tool) -> None:
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": tool, "arguments": {"name": "Sam"}}}
    assert api_client.post("/mcp", json=body).status_code == 401
    assert api_client.post("/mcp", json=body,
                           headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert session.scalars(select(User)).all() == []


# ---------------------------------------------------------------------------
# Telling the assignee
# ---------------------------------------------------------------------------


def test_the_words_an_assignee_is_sent(session, jerry, sam) -> None:
    due = datetime(2026, 12, 4, 20, 0, tzinfo=UTC)  # 3pm in New York, the same day
    task = Task(vehicle_id=jerry.id, kind=TaskKind.clean, title="Clean Jerry", due_by=due,
                detail="before the 4pm pickup", owner_id=sam.id)
    session.add(task)
    session.commit()
    alert = assignment_alert(task, jerry, sam, now=NOW)
    assert alert.title == "Clean Jerry — due 3pm"
    assert alert.body == "Assigned to Sam — before the 4pm pickup"
    assert alert.recipient_id == sam.id and alert.task_id == task.id
    assert f"car={jerry.id}" in alert.url

    task.title, task.due_by = "Vacuum the boot", datetime(2026, 12, 7, 14, 30, tzinfo=UTC)
    later = assignment_alert(task, jerry, sam, now=NOW)
    assert later.title == "Jerry: Vacuum the boot — due Mon 9:30am", (
        "a title that does not name the car gets it, and another day says which")
    task.due_by = None
    assert assignment_alert(task, jerry, sam, now=NOW).title == "Jerry: Vacuum the boot"


def test_adding_a_task_for_someone_tells_them_once(api_client, token, session, jerry, sam) -> None:
    out = data(api_client, "add_task", vehicle="Jerry", kind="clean", title="Clean Jerry",
               assignee="Sam")
    assert "only logged" in out["notification"]
    [note] = session.scalars(select(Notification)).all()
    assert note.channel == LOG_ONLY and note.title == "Clean Jerry"
    assert str(note.task_id) == out["task"]["task_id"]
    assert note.dedupe_key == f"task:{note.task_id}:assigned:{sam.id}"

    again = data(api_client, "assign_task", task_id=out["task"]["task_id"], assignee="Sam")
    assert "already told" in again["notification"]
    assert len(session.scalars(select(Notification)).all()) == 1


def test_giving_it_to_someone_else_tells_them_and_not_the_first_again(
    api_client, token, session, jerry, sam
) -> None:
    rio = _person(session, "Rio")
    task_id = data(api_client, "add_task", vehicle="Jerry", kind="clean", title="Clean Jerry",
                   assignee="Sam")["task"]["task_id"]
    data(api_client, "assign_task", task_id=task_id, assignee="Rio")
    data(api_client, "assign_task", task_id=task_id, assignee="Sam")
    keys = sorted(n.dedupe_key for n in session.scalars(select(Notification)))
    assert keys == sorted([f"task:{task_id}:assigned:{sam.id}",
                           f"task:{task_id}:assigned:{rio.id}"])


def test_an_assignment_reaches_the_assignees_devices_and_no_one_elses(
    session, jerry, sam, configured
) -> None:
    rio = _person(session, "Rio")
    _device(session, OPERATOR_PHONE)
    _device(session, SAM_PHONE, sam)
    _device(session, RIO_PHONE, rio)
    task = hand_tasks.add_task(session, vehicle="Jerry", kind="clean", title="Clean Jerry",
                               assignee="Sam")
    seen: list[str] = []
    said = hand_tasks.tell_assignee(session, task, http=_push_service(seen))
    assert seen == [SAM_PHONE]
    assert said == "Sam was sent a notification"
    [note] = session.scalars(select(Notification)).all()
    assert (note.channel, note.delivered) == ("webpush", 1)

    # Told once: assigning it to Sam again posts nothing.
    hand_tasks.assign(session, task.id, "Sam")
    assert "already told" in hand_tasks.tell_assignee(session, task, http=_push_service(seen))
    assert seen == [SAM_PHONE]

    # Rio's turn goes to Rio's phone, and back to Sam says nothing more.
    hand_tasks.assign(session, task.id, "Rio")
    hand_tasks.tell_assignee(session, task, http=_push_service(seen))
    hand_tasks.assign(session, task.id, "Sam")
    hand_tasks.tell_assignee(session, task, http=_push_service(seen))
    assert seen == [SAM_PHONE, RIO_PHONE]


def test_someone_with_no_device_of_their_own_is_told_through_the_operators(
    session, jerry, sam, configured
) -> None:
    """The operator is the only contractor today and their phone subscribed
    before a device could belong to anyone. Assigning them a task has to reach
    it, and so does a task for a contractor who has not enabled alerts yet:
    the alternative is that it reaches nobody."""
    rio = _person(session, "Rio")
    _device(session, OPERATOR_PHONE)
    _device(session, RIO_PHONE, rio)
    task = hand_tasks.add_task(session, vehicle="Jerry", kind="clean", title="Clean Jerry",
                               assignee="Sam")
    seen: list[str] = []
    hand_tasks.tell_assignee(session, task, http=_push_service(seen))
    assert seen == [OPERATOR_PHONE]


def test_with_no_device_at_all_it_says_nobody_was_reached(session, jerry, sam, configured) -> None:
    task = hand_tasks.add_task(session, vehicle="Jerry", kind="clean", title="Clean Jerry",
                               assignee="Sam")
    said = hand_tasks.tell_assignee(session, task, http=_push_service([]))
    assert said == "no device is subscribed to alerts, so nobody was reached"


def test_an_assignment_that_could_not_be_delivered_goes_out_with_the_next_poll(
    session, jerry, sam, configured
) -> None:
    _device(session, SAM_PHONE, sam)
    task = hand_tasks.add_task(session, vehicle="Jerry", kind="clean", title="Clean Jerry",
                               assignee="Sam")
    said = hand_tasks.tell_assignee(session, task, http=_push_service([], status=503))
    assert "tried again" in said
    assert session.scalars(select(Notification)).all() == [], "not recorded, so not lost"

    seen: list[str] = []
    result = dispatch(session, http=_push_service(seen))
    session.commit()
    assert seen == [SAM_PHONE] and result.sent == 1
    assert dispatch(session, http=_push_service(seen)).already_sent == 1
    assert seen == [SAM_PHONE]


def test_a_push_service_falling_over_does_not_lose_the_task(
    session, jerry, sam, configured, monkeypatch
) -> None:
    task = hand_tasks.add_task(session, vehicle="Jerry", kind="clean", title="Clean Jerry",
                               assignee="Sam")

    def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("the push library fell over")

    monkeypatch.setattr("turonomics_api.hand_tasks.send_once", boom)
    assert "next poll" in hand_tasks.tell_assignee(session, task)
    assert session.get(Task, task.id).owner_id == sam.id


# ---------------------------------------------------------------------------
# Deadline alerts follow the assignee
# ---------------------------------------------------------------------------


def _due_soon(session, car: Vehicle, title: str, person: User | None) -> Task:
    """A task inside its last warning window, already told to its assignee, so
    the only thing left to send is the deadline alert."""
    task = Task(vehicle_id=car.id, kind=TaskKind.clean, title=title,
                due_by=NOW + timedelta(minutes=30), owner_id=person.id if person else None,
                source_kind=MANUAL_TASK_SOURCE)
    session.add(task)
    session.flush()
    if person is not None:
        session.add(Notification(dedupe_key=f"task:{task.id}:assigned:{person.id}",
                                 channel="webpush", title=title, sent_at=NOW))
    session.commit()
    return task


def test_a_deadline_alert_goes_to_the_assignee_and_an_unassigned_one_to_the_operator(
    session, jerry, sam, configured
) -> None:
    _device(session, OPERATOR_PHONE)
    _device(session, SAM_PHONE, sam)
    _due_soon(session, jerry, "Clean Jerry", sam)
    seen: list[str] = []
    assert dispatch(session, now=NOW, http=_push_service(seen)).sent == 1
    session.commit()
    assert seen == [SAM_PHONE], "Sam's task: Sam's phone, and not the operator's"

    _due_soon(session, jerry, "Fuel Jerry", None)
    seen.clear()
    assert dispatch(session, now=NOW, http=_push_service(seen)).sent == 1
    assert seen == [OPERATOR_PHONE], "nobody's task: the operator's, and not Sam's"


def test_existing_subscriptions_still_hear_everything_unassigned(
    session, jerry, configured
) -> None:
    """Every subscription made before this change has no person on it. Those
    are the operator's devices, and all of them still get an unassigned alert."""
    _device(session, OPERATOR_PHONE)
    _device(session, "https://push.example.net/s/operator-laptop")
    _due_soon(session, jerry, "Fuel Jerry", None)
    seen: list[str] = []
    dispatch(session, now=NOW, http=_push_service(seen))
    assert sorted(seen) == sorted([OPERATOR_PHONE, "https://push.example.net/s/operator-laptop"])


def test_the_poll_does_not_tell_someone_removed_or_about_a_finished_task(
    session, jerry, sam
) -> None:
    task = Task(vehicle_id=jerry.id, kind=TaskKind.clean, title="Clean Jerry", owner_id=sam.id)
    session.add(task)
    session.commit()
    assert [a.recipient_id for a in alerts_due(session, now=NOW)] == [sam.id]
    task.state = TaskState.done
    session.commit()
    assert alerts_due(session, now=NOW) == []
    task.state, sam.is_active = TaskState.open, False
    session.commit()
    assert alerts_due(session, now=NOW) == []


# ---------------------------------------------------------------------------
# Whose device a subscription is
# ---------------------------------------------------------------------------


def _subscription(endpoint: str, **extra: Any) -> dict[str, Any]:
    return {"endpoint": endpoint, "expirationTime": None,
            "keys": {"p256dh": UA_PUBLIC, "auth": AUTH_SECRET}, **extra}


def test_a_device_subscribes_as_a_person_or_as_the_operators(api_client, session, sam) -> None:
    assert api_client.post("/api/push/subscribe",
                           json=_subscription(OPERATOR_PHONE)).status_code == 200
    assert api_client.post("/api/push/subscribe",
                           json=_subscription(SAM_PHONE, person_id=str(sam.id))).status_code == 200
    whose = {s.endpoint: s.user_id for s in session.scalars(select(PushSubscription))}
    assert whose == {OPERATOR_PHONE: None, SAM_PHONE: sam.id}

    # A browser re-subscribes when its keys rotate, and does not say who it is
    # again. That must not turn a contractor's phone into the operator's.
    api_client.post("/api/push/subscribe", json=_subscription(SAM_PHONE))
    session.expire_all()
    assert session.scalars(select(PushSubscription).where(
        PushSubscription.endpoint == SAM_PHONE)).one().user_id == sam.id


def test_a_device_cannot_subscribe_as_someone_who_is_not_there(api_client, session, sam) -> None:
    """Refused, not stored without the person: stored that way it would be an
    operator's device and hear everything."""
    unknown = api_client.post("/api/push/subscribe",
                              json=_subscription(SAM_PHONE, person_id=str(uuid.uuid4())))
    assert unknown.status_code == 404
    sam.is_active = False
    session.commit()
    removed = api_client.post("/api/push/subscribe",
                              json=_subscription(SAM_PHONE, person_id=str(sam.id)))
    assert removed.status_code == 404
    assert session.scalars(select(PushSubscription)).all() == []


def test_the_wire_test_reaches_every_device(session, sam, configured) -> None:
    """It tests devices, not anybody's work, so a contractor pressing it on
    their own phone has to get it."""
    from turonomics_api.notify import webpush
    from turonomics_api.notify.alerts import Alert

    _device(session, OPERATOR_PHONE)
    _device(session, SAM_PHONE, sam)
    seen: list[str] = []
    alert = Alert(dedupe_key="test:1", title="t", body="b", url="https://example.com")
    webpush.send(session, alert, http=_push_service(seen), everyone=True)
    assert sorted(seen) == sorted([OPERATOR_PHONE, SAM_PHONE])
    seen.clear()
    webpush.send(session, alert, http=_push_service(seen))
    assert seen == [OPERATOR_PHONE]


def test_the_test_button_sends_to_every_device(api_client, session, configured, monkeypatch) -> None:
    from turonomics_api.notify import webpush

    asked: list[dict[str, Any]] = []

    def fake(session: Any, alert: Any, **kwargs: Any) -> webpush.Delivery:
        asked.append(kwargs)
        return webpush.Delivery(sent=2)

    monkeypatch.setattr(webpush, "send", fake)
    assert api_client.post("/api/push/test").json()["sent"] == 2
    assert asked == [{"everyone": True}]


def test_removing_a_person_outright_takes_their_devices_with_them(session, sam) -> None:
    """Nulling the link instead would promote their phone to an operator's."""
    _device(session, SAM_PHONE, sam)
    _device(session, OPERATOR_PHONE)
    session.delete(sam)
    session.commit()
    assert [s.endpoint for s in session.scalars(select(PushSubscription))] == [OPERATOR_PHONE]

