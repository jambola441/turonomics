"""Fewer trips to the cars: the rules, on plain data.

Two things are decided here and both are advice somebody will act on at a
kerb: which side of the street costs the fewest moves before the next guest,
and which tasks can share a visit. A wrong answer to the first is a ticket and
to the second a car not ready, so each rule has a test that fails if the rule
is turned round.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from turonomics_api import settings
from turonomics_api.asp.schedule import Rule
from turonomics_api.visits import (
    Car,
    Estimates,
    OpenTask,
    Side,
    cleaning_windows,
    distance_m,
    horizon_for,
    plan_visits,
    rank_sides,
)

NYC = ZoneInfo("America/New_York")
MON, TUE, WED, THU, FRI, SAT, SUN = 1, 2, 3, 4, 5, 6, 7


def local(y: int, m: int, d: int, hh: int, mm: int = 0) -> datetime:
    return datetime(y, m, d, hh, mm, tzinfo=NYC)


def side(name: str, metres: float, *days: int, starts: time = time(8, 30),
         ends: time = time(10, 0)) -> Side:
    rules = (Rule(days_of_week=tuple(days), starts_at=starts, ends_at=ends),) if days else ()
    return Side(segment_side_id=name, street_name=name, side="north", distance_m=metres,
                rules=rules)


# Sunday noon in Brooklyn.
NOW = local(2026, 10, 4, 12)


def ranked(sides: list[Side], *, pickup: datetime | None = None, now: datetime = NOW,
           days: int = 14, suspended: tuple[date, ...] = ()) -> list[tuple[str, int]]:
    horizon = horizon_for(parked_from=now, next_pickup=pickup, tz=NYC, days=days)
    return [(a.side.street_name, a.moves_needed)
            for a in rank_sides(sides, horizon=horizon, suspended_dates=suspended, tz=NYC)]


# ---------------------------------------------------------------------------
# Where to park
# ---------------------------------------------------------------------------


def test_a_side_not_swept_before_the_pickup_beats_a_nearer_one_that_is() -> None:
    """Thursday's guest collects the car before Friday's sweep, so the far side
    costs no visit; the near one is swept Tuesday and costs one."""
    near = side("DEAN", 12, TUE)
    far = side("BERGEN", 240, FRI)
    assert ranked([near, far], pickup=local(2026, 10, 8, 10)) == [("BERGEN", 0), ("DEAN", 1)]


def test_a_sweep_that_starts_as_the_guest_drives_off_is_not_a_move() -> None:
    thursday = side("DEAN", 12, THU)
    assert ranked([thursday], pickup=local(2026, 10, 8, 8, 30)) == [("DEAN", 0)]
    assert ranked([thursday], pickup=local(2026, 10, 8, 8, 31)) == [("DEAN", 1)]


def test_with_nothing_booked_the_horizon_is_the_stated_days() -> None:
    horizon = horizon_for(parked_from=NOW, next_pickup=None, tz=NYC, days=14)
    assert horizon.ends_at == local(2026, 10, 18, 12) and horizon.until_pickup is False
    # Tuesdays the 6th and 13th; Mondays the 5th and 12th and Fridays too.
    assert ranked([side("TWICE", 10, MON, FRI), side("ONCE", 300, TUE)]) == [
        ("ONCE", 2), ("TWICE", 4)]
    assert ranked([side("ONCE", 300, TUE)], days=7) == [("ONCE", 1)]


def test_a_pickup_past_the_horizon_is_not_counted_to() -> None:
    """A rental two months off would make every side a dozen moves."""
    horizon = horizon_for(parked_from=NOW, next_pickup=local(2026, 12, 1, 10), tz=NYC)
    assert horizon.until_pickup is False and horizon.ends_at == local(2026, 10, 18, 12)
    booked = horizon_for(parked_from=NOW, next_pickup=local(2026, 10, 8, 10), tz=NYC)
    assert booked.until_pickup is True and booked.ends_at == local(2026, 10, 8, 10)


def test_equal_moves_go_to_the_longest_wait_then_the_nearest() -> None:
    monday, friday = side("MONDAY", 10, MON), side("FRIDAY", 300, FRI)
    assert [n for n, _ in ranked([monday, friday], days=7)] == ["FRIDAY", "MONDAY"]
    a, b = side("FAR", 200, FRI), side("NEAR", 20, FRI)
    assert [n for n, _ in ranked([a, b], days=7)] == ["NEAR", "FAR"]


def test_the_first_move_and_the_next_window_are_reported() -> None:
    horizon = horizon_for(parked_from=NOW, next_pickup=local(2026, 10, 8, 10), tz=NYC)
    tuesday, friday = rank_sides([side("FRI", 5, FRI), side("TUE", 5, TUE)],
                                 horizon=horizon, tz=NYC)[::-1]
    assert tuesday.first_move_by == local(2026, 10, 6, 8, 30)
    assert tuesday.next_cleaning is not None
    assert tuesday.next_cleaning.ends_at == local(2026, 10, 6, 10)
    # No move inside the horizon, and the next sweep is still said.
    assert friday.first_move_by is None and friday.next_cleaning is not None
    assert friday.next_cleaning.starts_at == local(2026, 10, 9, 8, 30)


def test_a_side_nobody_read_a_sign_for_is_left_out_not_ranked_free() -> None:
    assert ranked([side("UNREAD", 5), side("READ", 200, TUE)]) == [("READ", 2)]


def test_a_suspended_day_is_not_a_move() -> None:
    assert ranked([side("DEAN", 5, TUE)], suspended=(date(2026, 10, 6),)) == [("DEAN", 1)]


def test_a_side_being_swept_now_goes_last() -> None:
    sweeping = side("SWEEPING", 5, SUN, starts=time(11, 0), ends=time(13, 0))
    assert [n for n, _ in ranked([sweeping, side("QUIET", 300, MON, TUE, WED)], days=7)] == [
        "QUIET", "SWEEPING"]


def test_the_horizon_is_local_days_across_a_clock_change() -> None:
    """Clocks go back on 1 November 2026. Fourteen days from 11:45 on the 25th
    is 11:45 on the 8th by the sign's clock, which is fourteen days and an hour
    of elapsed time. Counted in UTC the horizon would end at 10:45 and miss
    that Sunday's 11:00 sweep."""
    now = local(2026, 10, 25, 11, 45)
    horizon = horizon_for(parked_from=now, next_pickup=None, tz=NYC)
    assert horizon.ends_at.astimezone(UTC) == datetime(2026, 11, 8, 16, 45, tzinfo=UTC)
    sunday = Rule(days_of_week=(SUN,), starts_at=time(11, 0), ends_at=time(12, 30))
    found = cleaning_windows([sunday], after=now, until=horizon.ends_at, tz=NYC)
    # 11:00 on the sign both times: 15:00 UTC before the change, 16:00 after.
    assert [w.starts_at.astimezone(UTC) for w in found] == [
        datetime(2026, 11, 1, 16, 0, tzinfo=UTC), datetime(2026, 11, 8, 16, 0, tzinfo=UTC)]
    assert ranked([side("SUNDAY", 5, SUN, starts=time(11, 0), ends=time(12, 30))],
                  now=now) == [("SUNDAY", 2)]


# ---------------------------------------------------------------------------
# Which tasks share a visit
# ---------------------------------------------------------------------------

EST = Estimates(
    minutes_by_kind={"asp_move": 20, "turnaround": 45, "clean": 45, "fuel": 20,
                     "maintenance": 30},
    other_minutes=15, travel_minutes=30, between_cars_minutes=5, share_within_m=500.0)

# About 110 m apart, and a third a couple of kilometres off.
JERRY = Car("Jerry", lat=40.6799, lon=-73.9702)
JOLENE = Car("Jolene", lat=40.6809, lon=-73.9702)
JADE = Car("Jade", lat=40.7000, lon=-73.9702)
CARS = {c.nickname: c for c in (JERRY, JOLENE, JADE)}


def task(id_: str, car: str, kind: str, due: datetime | None = None,
         assignee: str | None = None) -> OpenTask:
    return OpenTask(task_id=id_, vehicle=car, kind=kind, title=f"{kind} {car}", due_by=due,
                    assignee=assignee)


def groups(plan) -> list[list[str]]:
    return [[job.task.task_id for job in visit.jobs] for visit in plan.visits]


def test_tasks_whose_windows_overlap_are_one_visit() -> None:
    plan = plan_visits(
        [task("move", "Jerry", "asp_move", local(2026, 10, 6, 8, 30)),
         task("clean", "Jolene", "clean", local(2026, 10, 7, 16)),
         task("fuel", "Jerry", "fuel")],
        CARS, now=NOW, estimates=EST)
    assert groups(plan) == [["move", "clean", "fuel"]]
    visit = plan.visits[0]
    assert visit.cars == ("Jerry", "Jolene")
    assert visit.earliest_start == NOW
    # The move has to be finished by 08:30 Tuesday after the walk between the
    # two cars: 08:30 less five and twenty minutes.
    assert visit.latest_start == local(2026, 10, 6, 8, 5)
    assert (visit.task_minutes, visit.between_cars_minutes, visit.travel_minutes) == (85, 5, 30)
    assert visit.minutes == 120 and visit.late is False


def test_tasks_whose_windows_do_not_overlap_stay_separate() -> None:
    """Jolene is out until Wednesday; Jerry has to move on Tuesday. No one
    visit can do both."""
    cars = {**CARS, "Jolene": Car("Jolene", lat=40.6809, lon=-73.9702,
                                  on_trip_until=local(2026, 10, 7, 10))}
    plan = plan_visits(
        [task("move", "Jerry", "asp_move", local(2026, 10, 6, 8, 30)),
         task("prep", "Jolene", "turnaround", local(2026, 10, 9, 10))],
        cars, now=NOW, estimates=EST)
    assert groups(plan) == [["move"], ["prep"]]
    prep = plan.visits[1]
    # Not before the guest brings it back, and done by the next one's pickup.
    assert prep.earliest_start == local(2026, 10, 7, 10)
    assert prep.latest_start == local(2026, 10, 9, 9, 15)


def test_a_car_out_with_a_guest_cannot_be_moved() -> None:
    """Its move is due while the guest has it. Nobody can do that, so it is
    reported, and it is not a visit and not in the baseline either."""
    cars = {"Jerry": Car("Jerry", lat=40.6799, lon=-73.9702,
                         on_trip_until=local(2026, 10, 7, 10))}
    plan = plan_visits(
        [task("move", "Jerry", "asp_move", local(2026, 10, 6, 8, 30)),
         task("clean", "Jerry", "clean", local(2026, 10, 8, 12))],
        cars, now=NOW, estimates=EST)
    assert [(b.task.task_id, b.reason) for b in plan.blocked] == [
        ("move", "the car is out with a guest until after this is due")]
    assert groups(plan) == [["clean"]]
    assert plan.visits[0].earliest_start == local(2026, 10, 7, 10)
    assert plan.baseline.visits == 1


def test_a_trip_that_has_ended_holds_nothing_back() -> None:
    cars = {"Jerry": Car("Jerry", lat=40.6799, lon=-73.9702,
                         on_trip_until=NOW - timedelta(hours=1))}
    plan = plan_visits([task("prep", "Jerry", "turnaround", local(2026, 10, 6, 10))],
                       cars, now=NOW, estimates=EST)
    assert plan.blocked == () and plan.visits[0].earliest_start == NOW


def test_a_visit_takes_only_what_can_be_finished_in_time() -> None:
    """Three cleans due in two hours are 135 minutes of work. Two fit."""
    due = NOW + timedelta(hours=2)
    plan = plan_visits([task(n, "Jerry", "clean", due) for n in ("a", "b", "c")],
                       CARS, now=NOW, estimates=EST)
    assert groups(plan) == [["a", "b"], ["c"]]
    assert plan.visits[0].latest_start == NOW + timedelta(minutes=30)


def test_cars_too_far_apart_or_nowhere_known_do_not_share_a_visit() -> None:
    cars = {**CARS, "Jimmy": Car("Jimmy")}
    plan = plan_visits(
        [task("a", "Jerry", "fuel"), task("b", "Jade", "fuel"), task("c", "Jimmy", "fuel"),
         task("d", "Jimmy", "clean"), task("e", "Jolene", "fuel")],
        cars, now=NOW, estimates=EST)
    # None has a deadline, so the visits come out in order of car.
    assert groups(plan) == [["b"], ["a", "e"], ["c", "d"]]
    assert distance_m((40.6799, -73.9702), (40.6809, -73.9702)) == pytest.approx(111, abs=1)
    # One metre inside the limit shares; one metre outside does not.
    for limit, expected in ((112.0, [["a", "e"]]), (110.0, [["a"], ["e"]])):
        tight = Estimates(EST.minutes_by_kind, 15, 30, 5, share_within_m=limit)
        assert groups(plan_visits([task("a", "Jerry", "fuel"), task("e", "Jolene", "fuel")],
                                  CARS, now=NOW, estimates=tight)) == expected


def test_a_visit_is_one_persons_unless_planned_as_one() -> None:
    tasks = [task("mine", "Jerry", "fuel"), task("sams", "Jerry", "clean", assignee="Sam"),
             task("also sams", "Jolene", "fuel", assignee="Sam")]
    plan = plan_visits(tasks, CARS, now=NOW, estimates=EST)
    assert groups(plan) == [["mine"], ["sams", "also sams"]]
    assert [v.assignee for v in plan.visits] == [None, "Sam"]
    together = plan_visits(tasks, CARS, now=NOW, estimates=EST, one_person=True)
    assert groups(together) == [["mine", "sams", "also sams"]]


def test_a_task_already_too_late_is_gone_to_at_once() -> None:
    """Due in ten minutes and twenty minutes of work: it cannot be saved, and
    the visit says to start now rather than offering a window."""
    plan = plan_visits(
        [task("move", "Jerry", "asp_move", NOW + timedelta(minutes=10)),
         task("fuel", "Jolene", "fuel"),
         task("later", "Jolene", "clean", NOW - timedelta(hours=1))],
        CARS, now=NOW, estimates=EST)
    assert groups(plan) == [["later", "move", "fuel"]]
    visit = plan.visits[0]
    assert visit.late is True and [j.late for j in visit.jobs] == [True, True, False]
    assert visit.earliest_start == visit.latest_start == NOW


def test_the_latest_start_is_elapsed_time_across_a_clock_change() -> None:
    """Clocks go back at 02:00 on 1 November 2026, so 01:30 happens twice. A
    45-minute job due at 02:15 standard time has to start by the second 01:30,
    which is 06:30 UTC. Subtracting on the wall clock gives the first 01:30,
    an hour early."""
    due = datetime(2026, 11, 1, 7, 15, tzinfo=UTC).astimezone(NYC)
    assert (due.hour, due.minute) == (2, 15)
    plan = plan_visits([task("clean", "Jerry", "clean", due)], CARS,
                       now=local(2026, 10, 31, 12), estimates=EST)
    assert plan.visits[0].latest_start == datetime(2026, 11, 1, 6, 30, tzinfo=UTC)
    # And forward: on 14 March 2027 02:00 becomes 03:00. Due 03:15 daylight
    # time is 07:15 UTC, and 45 minutes before that is 01:30 standard time.
    spring = datetime(2027, 3, 14, 7, 15, tzinfo=UTC).astimezone(NYC)
    plan = plan_visits([task("clean", "Jerry", "clean", spring)], CARS,
                       now=local(2027, 3, 13, 12), estimates=EST)
    assert plan.visits[0].latest_start == datetime(2027, 3, 14, 6, 30, tzinfo=UTC)


def test_a_job_is_late_by_elapsed_time_across_a_clock_change() -> None:
    """At the first 01:30 there are 105 minutes until 02:15 standard time, not
    45, so a 100-minute job is still in time."""
    now = datetime(2026, 11, 1, 5, 30, tzinfo=UTC).astimezone(NYC)
    due = datetime(2026, 11, 1, 7, 15, tzinfo=UTC).astimezone(NYC)
    long = Estimates({"clean": 100}, 15, 30, 5, 500.0)
    plan = plan_visits([task("clean", "Jerry", "clean", due)], CARS, now=now, estimates=long)
    assert plan.visits[0].late is False
    assert plan.visits[0].latest_start == datetime(2026, 11, 1, 5, 35, tzinfo=UTC)


def test_the_baseline_is_a_visit_per_task_and_the_plan_is_fewer() -> None:
    tasks = [task("move", "Jerry", "asp_move", local(2026, 10, 6, 8, 30)),
             task("clean", "Jolene", "clean", local(2026, 10, 7, 16)),
             task("fuel", "Jerry", "fuel"),
             task("far", "Jade", "maintenance")]
    plan = plan_visits(tasks, CARS, now=NOW, estimates=EST)
    # 20 + 45 + 20 + 30 minutes of work either way; travel is paid per visit.
    assert (plan.baseline.visits, plan.baseline.minutes) == (4, 115 + 4 * 30)
    assert (plan.totals.visits, plan.totals.minutes) == (2, 115 + 5 + 2 * 30)
    assert plan.totals.cost_cents is None and plan.baseline.cost_cents is None

    paid = Estimates(EST.minutes_by_kind, 15, 30, 5, 500.0, hourly_rate_cents=2400)
    costed = plan_visits(tasks, CARS, now=NOW, estimates=paid)
    assert (costed.totals.cost_cents, costed.baseline.cost_cents) == (180 * 40, 235 * 40)


def test_a_kind_with_no_figure_takes_the_other_minutes() -> None:
    plan = plan_visits([task("msg", "Jerry", "message")], CARS, now=NOW, estimates=EST)
    assert plan.visits[0].task_minutes == 15


def test_a_parked_car_with_no_confirmed_side_is_said_not_planned_around() -> None:
    cars = {
        "Jerry": Car("Jerry", parking_session_id="p1", side_confirmed=True,
                     has_side_options=True),
        "Jolene": Car("Jolene", parking_session_id="p2", has_side_options=True),
        "Jade": Car("Jade", parking_session_id="p3"),
        # Out with a guest: where the guest left it is not ours to confirm.
        "Jimmy": Car("Jimmy", parking_session_id="p4", has_side_options=True,
                     on_trip_until=NOW + timedelta(days=1)),
        "June": Car("June"),
    }
    plan = plan_visits([], cars, now=NOW, estimates=EST)
    assert [c.nickname for c in plan.needs_confirming] == ["Jolene"]
    assert [c.nickname for c in plan.not_covered] == ["Jade"]
    assert plan.visits == () and plan.totals.visits == 0 and plan.baseline.visits == 0


# ---------------------------------------------------------------------------
# What it assumes
# ---------------------------------------------------------------------------


def test_the_estimates_have_defaults_and_can_be_set(monkeypatch) -> None:
    for name in ("VISIT_TASK_MINUTES", "VISIT_TRAVEL_MINUTES", "VISIT_BETWEEN_CARS_MINUTES",
                 "VISIT_SHARE_METRES", "VISIT_HOURLY_RATE"):
        monkeypatch.delenv(name, raising=False)
    assert settings.visit_task_minutes() == settings.DEFAULT_VISIT_TASK_MINUTES
    assert settings.visit_travel_minutes() == 30
    assert settings.visit_between_cars_minutes() == 5
    assert settings.visit_share_metres() == 500.0
    assert settings.visit_hourly_rate_cents() is None

    monkeypatch.setenv("VISIT_TASK_MINUTES", "asp_move=15, clean=sixty, fuel=0, wash=25")
    assert settings.visit_task_minutes() == {
        **settings.DEFAULT_VISIT_TASK_MINUTES, "asp_move": 15, "wash": 25}
    monkeypatch.setenv("VISIT_TRAVEL_MINUTES", "40")
    monkeypatch.setenv("VISIT_BETWEEN_CARS_MINUTES", "junk")
    monkeypatch.setenv("VISIT_SHARE_METRES", "250.5")
    assert settings.visit_travel_minutes() == 40
    assert settings.visit_between_cars_minutes() == 5
    assert settings.visit_share_metres() == 250.5
    for raw, cents in (("22.50", 2250), ("25", 2500), ("0", None), ("lots", None)):
        monkeypatch.setenv("VISIT_HOURLY_RATE", raw)
        assert settings.visit_hourly_rate_cents() == cents
