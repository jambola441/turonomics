"""The visit planner against the books, and as the two MCP tools.

``test_visits`` holds the rules. This is what is read to feed them (which
tasks are open, where a car is, whether its side is confirmed, when the next
guest collects it) and that asking changes nothing.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, time, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select

from turonomics_api import hand_tasks, visit_inputs
from turonomics_api.db.models import (
    MANUAL_TASK_SOURCE,
    AspRule,
    Notification,
    ParkingSession,
    RuleSource,
    StreetSegmentSide,
    StreetSide,
    Task,
    TaskKind,
    TaskState,
    Trip,
    TripSource,
    TripState,
    Vehicle,
)
from turonomics_api.ingest.parking import confirm_side, open_parking_session
from turonomics_api.ingest.tasks import refresh_move_task

from .conftest import requires_db

pytestmark = requires_db

TOKEN = "s3cret"
AUTH = {"Authorization": f"Bearer {TOKEN}"}

# Sunday noon in Brooklyn, daylight time.
NOW = datetime(2026, 10, 4, 16, 0, tzinfo=UTC)
LAT, LON = 40.679884, -73.970193
MON, TUE, WED, THU, FRI = 1, 2, 3, 4, 5
# A degree of latitude is about 111 km, so this is about eleven metres.
STEP = 0.0001


def _side(session, name: str, day: int, *, north_m: float = 0.0,
          side: StreetSide = StreetSide.north, fits_van: bool | None = None,
          rules: bool = True) -> StreetSegmentSide:
    """A block running east-west, ``north_m`` metres north of the car."""
    lat = LAT + north_m / 11.1 * STEP
    row = StreetSegmentSide(
        street_name=name, side=side, fits_van=fits_van,
        geom=f"SRID=4326;LINESTRING({LON - 0.001} {lat}, {LON + 0.001} {lat})")
    session.add(row)
    session.flush()
    if rules:
        session.add(AspRule(segment_side_id=row.id, days_of_week=[day], starts_at=time(8, 30),
                            ends_at=time(10, 0), source=RuleSource.nyc_signs, confidence=1.0))
        session.flush()
    return row


def _car(session, name: str, **extra: Any) -> Vehicle:
    car = Vehicle(nickname=name, make="Toyota", model="Corolla", year=2025, **extra)
    session.add(car)
    session.flush()
    return car


def _park(session, car: Vehicle, *, on: StreetSegmentSide | None = None,
          north_m: float = 0.0, at: datetime = NOW - timedelta(hours=1)) -> ParkingSession:
    """Park a car; with ``on``, confirm the side and work out its move task."""
    parking = open_parking_session(session, vehicle=car, lat=LAT + north_m / 11.1 * STEP,
                                   lon=LON, at=at)
    if on is not None:
        confirm_side(session, parking_session=parking, segment_side=on, confirmed_at=at)
        refresh_move_task(session, vehicle=car, now=NOW)
    session.flush()
    return parking


def _trip(session, car: Vehicle, starts: datetime, ends: datetime,
          state: TripState = TripState.upcoming) -> Trip:
    trip = Trip(vehicle_id=car.id, guest_name="A guest", starts_at=starts, ends_at=ends,
                state=state, source=TripSource.extension)
    session.add(trip)
    session.flush()
    return trip


def _hand_task(session, car: Vehicle, kind: TaskKind, title: str,
               due: datetime | None = None) -> Task:
    task = Task(vehicle_id=car.id, kind=kind, title=title, due_by=due,
                source_kind=MANUAL_TASK_SOURCE)
    session.add(task)
    session.flush()
    return task


# ---------------------------------------------------------------------------
# Where to park
# ---------------------------------------------------------------------------


def test_a_side_swept_after_the_pickup_is_put_before_the_nearer_one(session) -> None:
    car = _car(session, "Jerry")
    dean = _side(session, "DEAN STREET", TUE, north_m=5)
    _side(session, "BERGEN STREET", FRI, north_m=200, side=StreetSide.south)
    _side(session, "UNREAD STREET", MON, north_m=100, rules=False)
    _park(session, car, on=dean)
    # Thursday 10:00 local: after Tuesday's sweep, before Friday's.
    _trip(session, car, datetime(2026, 10, 8, 14, tzinfo=UTC),
          datetime(2026, 10, 10, 14, tzinfo=UTC))
    session.commit()

    advice = visit_inputs.parking_advice(session, vehicle="jerry", now=NOW)
    assert advice["horizon"] == {"from": "2026-10-04T12:00-04:00",
                                 "until": "2026-10-08T10:00-04:00",
                                 "reason": "the next pickup"}
    assert advice["measured_from"] == "where it is parked now"
    here = advice["staying_put"]
    assert (here["street"], here["moves_needed"]) == ("DEAN STREET", 1)
    assert here["first_move_by"] == "2026-10-06T08:30-04:00"
    [bergen] = advice["options"]
    assert (bergen["street"], bergen["side"], bergen["moves_needed"]) == (
        "BERGEN STREET", "south", 0)
    assert bergen["first_move_by"] is None
    assert bergen["next_cleaning"] == {"starts_at": "2026-10-09T08:30-04:00",
                                       "ends_at": "2026-10-09T10:00-04:00"}
    assert bergen["distance_m"] == pytest.approx(200, abs=3)
    assert "needs_confirming" not in advice
    assert any("cannot see whether there is a space" in line for line in advice["limits"])


def test_with_nothing_booked_it_counts_the_stated_days(session) -> None:
    car = _car(session, "Jerry")
    _side(session, "DEAN STREET", TUE, north_m=5)
    _park(session, car)
    session.commit()

    advice = visit_inputs.parking_advice(session, vehicle="Jerry", now=NOW)
    assert advice["horizon"]["until"] == "2026-10-18T12:00-04:00"
    assert "no pickup booked in the next 14 days" in advice["horizon"]["reason"]
    assert [o["moves_needed"] for o in advice["options"]] == [2]
    week = visit_inputs.parking_advice(session, vehicle="Jerry", now=NOW, horizon_days=7)
    assert [o["moves_needed"] for o in week["options"]] == [1]
    # Parked, with a side on file to confirm, and nobody has: said, and no
    # staying_put invented from the guess.
    assert advice["staying_put"] is None
    assert advice["needs_confirming"]["session_id"]


def test_a_car_out_with_a_guest_is_advised_from_where_it_will_come_back(session) -> None:
    car = _car(session, "Jerry")
    _side(session, "DEAN STREET", TUE, north_m=5)
    _side(session, "BERGEN STREET", MON, north_m=200)
    home = _park(session, car, at=NOW - timedelta(days=3))
    home.ended_at = NOW - timedelta(days=1)
    # Out until Monday 18:00 local, after Monday's sweep; where the guest has
    # left it for the night is two kilometres away and is not the question.
    _trip(session, car, NOW - timedelta(days=1), datetime(2026, 10, 5, 22, tzinfo=UTC),
          state=TripState.active)
    open_parking_session(session, vehicle=car, lat=LAT + 0.02, lon=LON,
                         at=NOW - timedelta(hours=2))
    _trip(session, car, datetime(2026, 10, 8, 14, tzinfo=UTC),
          datetime(2026, 10, 9, 14, tzinfo=UTC))
    session.commit()

    advice = visit_inputs.parking_advice(session, vehicle="Jerry", now=NOW)
    assert advice["on_trip_until"] == "2026-10-05T18:00-04:00"
    assert advice["horizon"]["from"] == "2026-10-05T18:00-04:00"
    assert advice["horizon"]["until"] == "2026-10-08T10:00-04:00"
    assert advice["measured_from"].startswith("where it was parked before this trip")
    assert advice["staying_put"] is None and "needs_confirming" not in advice
    # Monday's sweep is over by the time it is back; Tuesday's is not.
    assert [(o["street"], o["moves_needed"], o["distance_m"]) for o in advice["options"]] == [
        ("BERGEN STREET", 0, pytest.approx(200, abs=3)),
        ("DEAN STREET", 1, pytest.approx(5, abs=2))]


def test_a_van_is_not_sent_where_it_does_not_fit_and_far_sides_are_not_offered(session) -> None:
    van = _car(session, "Jumbo", needs_large_spot=True)
    _side(session, "NARROW STREET", FRI, north_m=20, fits_van=False)
    _side(session, "WIDE STREET", TUE, north_m=60)
    _side(session, "FAR STREET", FRI, north_m=900)
    _park(session, van)
    session.commit()
    advice = visit_inputs.parking_advice(session, vehicle="Jumbo", now=NOW)
    assert [o["street"] for o in advice["options"]] == ["WIDE STREET"]
    limited = visit_inputs.parking_advice(session, vehicle="Jumbo", now=NOW, radius_m=1000,
                                          limit=1)
    assert [o["street"] for o in limited["options"]] == ["FAR STREET"] and limited["more"] == 1


def test_a_car_nobody_can_place_or_name_is_refused(session) -> None:
    _car(session, "Jerry")
    session.commit()
    with pytest.raises(visit_inputs.Refused, match="no known position"):
        visit_inputs.parking_advice(session, vehicle="Jerry", now=NOW)
    with pytest.raises(visit_inputs.Refused, match="Known: Jerry"):
        visit_inputs.parking_advice(session, vehicle="Nobody", now=NOW)


# ---------------------------------------------------------------------------
# The visit plan
# ---------------------------------------------------------------------------


@pytest.fixture()
def street(session) -> dict[str, Any]:
    """Four cars on a Sunday.

    Jerry and Jolene are parked a hundred metres apart with confirmed sides,
    so each has a move task. Jolene also has a clean somebody asked for. Jimmy
    is out with a guest, his move suppressed. Jade is parked and nobody has
    said which side she is on.
    """
    dean = _side(session, "DEAN STREET", TUE, north_m=0)
    bergen = _side(session, "BERGEN STREET", WED, north_m=100)
    jerry, jolene = _car(session, "Jerry"), _car(session, "Jolene")
    jimmy, jade = _car(session, "Jimmy"), _car(session, "Jade")
    _park(session, jerry, on=dean)
    _park(session, jolene, on=bergen, north_m=100)
    clean = _hand_task(session, jolene, TaskKind.clean, "Clean Jolene",
                       datetime(2026, 10, 6, 20, tzinfo=UTC))
    _trip(session, jimmy, NOW - timedelta(days=1), NOW + timedelta(days=2),
          state=TripState.active)
    _park(session, jimmy, on=dean, north_m=2)
    _park(session, jade, north_m=3)
    session.commit()
    return {"jerry": jerry, "jolene": jolene, "jimmy": jimmy, "jade": jade, "clean": clean}


def test_the_fleets_open_tasks_become_one_visit(session, street, monkeypatch) -> None:
    monkeypatch.delenv("VISIT_HOURLY_RATE", raising=False)
    suppressed = session.scalar(select(Task).where(Task.vehicle_id == street["jimmy"].id))
    assert suppressed.state is TaskState.suppressed

    plan = visit_inputs.visit_plan(session, now=NOW)
    [visit] = plan["visits"]
    assert visit["cars"] == ["Jerry", "Jolene"] and visit["assignee"] is None
    assert [(t["vehicle"], t["kind"], t["due_by"]) for t in visit["tasks"]] == [
        ("Jerry", "asp_move", "2026-10-06T08:30-04:00"),
        ("Jolene", "clean", "2026-10-06T16:00-04:00"),
        ("Jolene", "asp_move", "2026-10-07T08:30-04:00")]
    assert visit["window"] == {"earliest_start": "2026-10-04T12:00-04:00",
                               "latest_start": "2026-10-06T08:05-04:00"}
    assert visit["minutes"] == {"tasks": 85, "between_cars": 5, "travel": 30, "total": 120}
    assert plan["totals"] == {"visits": 1, "minutes": 120}
    assert plan["baseline"] == {"visits": 3, "minutes": 175,
                                "what": "the same tasks with a visit each"}
    assert plan["saving"] == {"visits": 2, "minutes": 55}
    assert "cost_cents" not in visit and "No hourly rate" in plan["estimates"]["note"]
    assert "estimate" in plan["estimates"]["note"]
    # The car out with a guest is not planned, and the one with no confirmed
    # side is named instead of being treated as having nothing due.
    [unconfirmed] = plan["needs_confirming"]
    assert unconfirmed["vehicle"] == "Jade" and unconfirmed["session_id"]
    assert plan["blocked"] == [] and plan["not_covered"] == []


def test_an_hourly_rate_puts_a_cost_on_it(session, street, monkeypatch) -> None:
    monkeypatch.setenv("VISIT_HOURLY_RATE", "30")
    plan = visit_inputs.visit_plan(session, now=NOW)
    assert plan["visits"][0]["cost_cents"] == 6000
    assert plan["totals"] == {"visits": 1, "minutes": 120, "cost_cents": 6000}
    assert plan["baseline"]["cost_cents"] == 8750
    assert plan["saving"] == {"visits": 2, "minutes": 55, "cost_cents": 2750}
    assert plan["estimates"]["hourly_rate_cents"] == 3000


def test_tasks_given_to_someone_are_their_own_visit(session, street) -> None:
    hand_tasks.add_person(session, "Sam")
    hand_tasks.assign(session, street["clean"].id, "sam")

    plan = visit_inputs.visit_plan(session, now=NOW)
    assert [(v["assignee"], [t["kind"] for t in v["tasks"]]) for v in plan["visits"]] == [
        (None, ["asp_move", "asp_move"]), ("Sam", ["clean"])]
    only = visit_inputs.visit_plan(session, now=NOW, assignee="Sam")
    assert [t["title"] for v in only["visits"] for t in v["tasks"]] == ["Clean Jolene"]
    assert only["only_for"] == "Sam" and only["baseline"]["visits"] == 1
    together = visit_inputs.visit_plan(session, now=NOW, one_person=True)
    assert together["totals"]["visits"] == 1 and "one_person" in together
    with pytest.raises(visit_inputs.Refused, match="nobody called"):
        visit_inputs.visit_plan(session, now=NOW, assignee="Alex")


def test_a_task_due_while_the_car_is_out_is_blocked_and_one_after_waits(
    session, street
) -> None:
    back = NOW + timedelta(days=2)
    _hand_task(session, street["jimmy"], TaskKind.clean, "Clean Jimmy",
               NOW + timedelta(days=1))
    _hand_task(session, street["jimmy"], TaskKind.maintenance, "Wipers",
               NOW + timedelta(days=5))
    session.commit()
    plan = visit_inputs.visit_plan(session, now=NOW)
    assert [(b["title"], b["why"]) for b in plan["blocked"]] == [
        ("Clean Jimmy", "the car is out with a guest until after this is due")]
    wipers = next(v for v in plan["visits"] if v["cars"] == ["Jimmy"])
    assert wipers["window"]["earliest_start"] == visit_inputs._local(back)
    assert plan["totals"]["visits"] == 2 and plan["baseline"]["visits"] == 4


def test_a_car_out_with_a_guest_is_not_placed_where_the_guest_left_it(
    session, street
) -> None:
    """Jimmy's guest has him parked three metres from Jade tonight. That says
    nothing about where he will be when he is back, so his work is not folded
    into a visit to Jade on the strength of it."""
    hand_tasks.add_person(session, "Sam")
    wipers = _hand_task(session, street["jimmy"], TaskKind.maintenance, "Wipers",
                        NOW + timedelta(days=5))
    fuel = _hand_task(session, street["jade"], TaskKind.fuel, "Fuel Jade")
    session.commit()
    for task in (wipers, fuel):
        hand_tasks.assign(session, task.id, "Sam")
    plan = visit_inputs.visit_plan(session, now=NOW, assignee="Sam")
    assert sorted(v["cars"] for v in plan["visits"]) == [["Jade"], ["Jimmy"]]


def test_a_parked_car_with_no_side_on_file_is_not_covered(session) -> None:
    car = _car(session, "Jerry")
    _park(session, car)
    session.commit()
    plan = visit_inputs.visit_plan(session, now=NOW)
    assert [c["vehicle"] for c in plan["not_covered"]] == ["Jerry"]
    assert plan["needs_confirming"] == [] and plan["visits"] == []


# ---------------------------------------------------------------------------
# As MCP tools
# ---------------------------------------------------------------------------


def _call(client: Any, name: str, **arguments: Any) -> dict[str, Any]:
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": arguments}}
    result: dict[str, Any] = client.post("/mcp", json=body, headers=AUTH).json()["result"]
    return result


def _data(client: Any, name: str, **arguments: Any) -> dict[str, Any]:
    result = _call(client, name, **arguments)
    assert result["isError"] is False, result
    parsed: dict[str, Any] = json.loads(result["content"][0]["text"])
    return parsed


def _books(session) -> list[Any]:
    """Everything the planner reads and could, if it were wrong, write."""
    session.expire_all()
    return [
        sorted((str(t.id), str(t.state), str(t.owner_id), str(t.due_by))
               for t in session.scalars(select(Task))),
        sorted((str(p.id), str(p.segment_side_id), str(p.confirmed_at), str(p.must_move_by))
               for p in session.scalars(select(ParkingSession))),
        session.scalar(select(func.count()).select_from(Notification)),
    ]


def test_both_tools_answer_and_change_nothing(api_client, session, street, monkeypatch) -> None:
    monkeypatch.setenv("TOLLS_TOKEN", TOKEN)
    before = _books(session)

    plan = _data(api_client, "plan_visits")
    assert plan["as_of"] and plan["fleet_timezone"] == "America/New_York"
    # Planned from the real clock, so the tasks are past due and what holds is
    # what does not depend on the day: which tasks, and who is left out.
    planned = sorted((t["vehicle"], t["kind"]) for v in plan["visits"] for t in v["tasks"])
    assert planned == [("Jerry", "asp_move"), ("Jolene", "asp_move"), ("Jolene", "clean")]
    assert [c["vehicle"] for c in plan["needs_confirming"]] == ["Jade"]
    assert plan["baseline"]["visits"] == 3

    advice = _data(api_client, "parking_advice", vehicle="Jade")
    assert {o["street"] for o in advice["options"]} == {"DEAN STREET", "BERGEN STREET"}
    assert advice["needs_confirming"]["session_id"] and advice["staying_put"] is None

    assert _books(session) == before


def test_the_tools_say_what_is_wrong_with_what_they_are_given(
    api_client, session, street, monkeypatch
) -> None:
    monkeypatch.setenv("TOLLS_TOKEN", TOKEN)
    for name, arguments, said in (
        ("parking_advice", {}, "vehicle is the car's nickname"),
        ("parking_advice", {"vehicle": "Nobody"}, "no car called 'Nobody'"),
        ("parking_advice", {"vehicle": "Jade", "horizon_days": 0}, "from 1 to 60"),
        ("parking_advice", {"vehicle": "Jade", "radius_m": True}, "radius_m is a whole"),
        ("plan_visits", {"assignee": "Alex"}, "nobody called 'Alex'"),
        ("plan_visits", {"one_person": "yes"}, "one_person is true or false"),
    ):
        result = _call(api_client, name, **arguments)
        assert result["isError"] is True and said in result["content"][0]["text"], result


def test_the_server_says_the_tools_are_there(api_client, monkeypatch) -> None:
    monkeypatch.setenv("TOLLS_TOKEN", TOKEN)
    body = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {}}}
    said = api_client.post("/mcp", json=body, headers=AUTH).json()["result"]["instructions"]
    assert "plan_visits" in said and "parking_advice" in said
    assert "change nothing" in said
