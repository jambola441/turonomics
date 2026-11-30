"""When E-ZPass posted each crossing: read, kept, backfilled and measured.

Every tag here starts 999 and is invented; no plate is used at all, since an
unmatched crossing is kept like any other and the backfill does not care whose
it is.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from turonomics_api import settings
from turonomics_api.db.models import Toll
from turonomics_api.ingest.tolls import fingerprint, import_tolls
from turonomics_api.parsing.ezpass import parse_ezpass_csv
from turonomics_api.posting_lag import (
    Crossing,
    distribution,
    lag_days,
    measure,
    percentile,
)

from .conftest import requires_db

EASTERN = ZoneInfo("America/New_York")
OLD_HEADER = "Lane Txn ID,Tag/Plate #,Agency,Entry Plaza,Exit Plaza,Class,Date,Exit Time,Amount"
NEW_HEADER = OLD_HEADER + ",Posted Date"


def _old(*rows: str) -> str:
    return OLD_HEADER + "\n" + "\n".join(rows) + "\n"


def _new(*rows: str) -> str:
    return NEW_HEADER + "\n" + "\n".join(rows) + "\n"


def _crossing(txn: str = "71000001", date: str = "10/04/2026", time: str = "05:13:32 PM",
              amount: str = "-2.86", agency: str = "NYSTA") -> str:
    return f"{txn},99900000222,{agency},15,19,2L,{date},{time},${amount}"


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

def test_a_statement_with_the_column_carries_the_posting_date() -> None:
    [toll] = parse_ezpass_csv(_new(_crossing() + ",10/07/2026"))
    assert toll.posted_at == datetime(2026, 10, 7, tzinfo=EASTERN)
    assert toll.timestamp == datetime(2026, 10, 4, 17, 13, 32, tzinfo=EASTERN)


@pytest.mark.parametrize(
    ("cell", "expected"),
    [
        ("10/07/2026 08:15:00 AM", datetime(2026, 10, 7, 8, 15, tzinfo=EASTERN)),
        ("2026-10-07T12:15:00Z", datetime(2026, 10, 7, 12, 15, tzinfo=UTC)),
        ("2026-10-07", datetime(2026, 10, 7, tzinfo=EASTERN)),
    ],
)
def test_every_shape_the_extension_writes_parses(cell: str, expected: datetime) -> None:
    [toll] = parse_ezpass_csv(_new(_crossing() + "," + cell))
    assert toll.posted_at == expected


def test_a_statement_without_the_column_parses_as_before() -> None:
    """The site's download, a manual upload and reads before 1.24.0 have none."""
    [toll] = parse_ezpass_csv(_old(_crossing()))
    assert toll.posted_at is None
    assert toll.plaza == "19" and toll.amount == pytest.approx(2.86)


@pytest.mark.parametrize("cell", ["", "pending", "13/45/2026"])
def test_a_blank_or_unreadable_posting_date_does_not_lose_the_crossing(cell: str) -> None:
    [toll] = parse_ezpass_csv(_new(_crossing() + "," + cell))
    assert toll.posted_at is None
    assert toll.timestamp == datetime(2026, 10, 4, 17, 13, 32, tzinfo=EASTERN)


def test_the_posting_date_is_no_part_of_a_crossings_identity() -> None:
    """Else the read that carries it would import every crossing a second time."""
    [bare] = parse_ezpass_csv(_old(_crossing()))
    [dated] = parse_ezpass_csv(_new(_crossing() + ",10/07/2026"))
    assert fingerprint(bare) == fingerprint(dated)
    [bare] = parse_ezpass_csv(_old(_crossing(txn="")))
    [dated] = parse_ezpass_csv(_new(_crossing(txn="") + ",10/07/2026"))
    assert fingerprint(bare) == fingerprint(dated)


# ---------------------------------------------------------------------------
# Storing and backfilling
# ---------------------------------------------------------------------------

@requires_db
def test_a_new_crossing_is_stored_with_its_posting_date(session) -> None:
    result = import_tolls(session, _new(_crossing() + ",10/07/2026"))
    assert result.imported == 1 and result.posted == 0
    toll = session.scalars(select(Toll)).one()
    assert toll.posted_at == datetime(2026, 10, 7, tzinfo=EASTERN)


@requires_db
def test_a_read_that_carries_it_fills_crossings_already_on_file(session) -> None:
    """One read of the last twelve months backfills history, adding nothing."""
    import_tolls(session, _old(_crossing("71000001"), _crossing("71000002", date="10/05/2026"),
                               _crossing("", date="10/06/2026")))
    again = import_tolls(session, _new(
        _crossing("71000001") + ",10/07/2026",
        _crossing("71000002", date="10/05/2026") + ",",
        _crossing("", date="10/06/2026") + ",10/09/2026",
    ))
    assert again.imported == 0 and again.already_known == 3
    assert again.posted == 2
    posted = {t.occurred_at.astimezone(EASTERN).day: t.posted_at
              for t in session.scalars(select(Toll))}
    assert posted == {
        4: datetime(2026, 10, 7, tzinfo=EASTERN),
        5: None,
        6: datetime(2026, 10, 9, tzinfo=EASTERN),
    }


@requires_db
def test_a_posting_date_on_file_is_never_overwritten(session) -> None:
    import_tolls(session, _new(_crossing() + ",10/07/2026"))
    again = import_tolls(session, _new(_crossing() + ",10/20/2026"))
    assert again.posted == 0
    assert session.scalars(select(Toll)).one().posted_at == datetime(2026, 10, 7, tzinfo=EASTERN)
    # Nor erased by a read without it.
    import_tolls(session, _old(_crossing()))
    assert session.scalars(select(Toll)).one().posted_at == datetime(2026, 10, 7, tzinfo=EASTERN)


@requires_db
def test_backfilling_touches_no_other_field(session) -> None:
    """Filed, recovered, billed to someone: all of it stays exactly as it was."""
    import_tolls(session, _old(_crossing()))
    toll = session.scalars(select(Toll)).one()
    stamped = datetime(2026, 10, 30, 9, 0, tzinfo=UTC)
    toll.filed_at = stamped
    toll.recovered_at = stamped
    toll.imported_at = stamped
    toll.plaza = "EDITED"
    session.flush()
    columns = [c.key for c in Toll.__table__.columns if c.key != "posted_at"]
    before = {c: getattr(toll, c) for c in columns}

    # The same crossing, described differently in every field the fingerprint
    # leaves out: a different agency and entry plaza, and the posting date.
    statement = _new("71000001,99900000222,NJTP,11,19,2L,10/04/2026,05:13:32 PM,$-2.86,10/07/2026")
    again = import_tolls(session, statement)
    assert again.imported == 0 and again.posted == 1
    session.expire_all()
    toll = session.scalars(select(Toll)).one()
    assert toll.posted_at == datetime(2026, 10, 7, tzinfo=EASTERN)
    assert {c: getattr(toll, c) for c in columns} == before


# ---------------------------------------------------------------------------
# The maths
# ---------------------------------------------------------------------------

def test_percentiles_are_nearest_rank() -> None:
    ten = list(range(10))
    assert percentile(ten, 50) == 4
    assert percentile(ten, 90) == 8
    assert percentile(ten, 95) == 9
    assert percentile(ten, 99) == 9
    assert percentile([7], 1) == 7 and percentile([7], 99) == 7
    hundred = list(range(1, 101))
    assert [percentile(hundred, p) for p in (50, 90, 95, 99, 100)] == [50, 90, 95, 99, 100]
    with pytest.raises(ValueError):
        percentile([], 50)


def test_a_distribution_is_of_its_values_in_any_order() -> None:
    lags = [3, 0, 1, 14, 2, 2, 5, 1, 1, 30]
    assert distribution(lags) == {
        "count": 10, "median": 2, "p90": 14, "p95": 30, "p99": 30, "max": 30,
    }
    assert distribution([]) == {
        "count": 0, "median": None, "p90": None, "p95": None, "p99": None, "max": None,
    }


def test_a_lag_is_counted_in_the_fleets_calendar_days() -> None:
    late_evening = datetime(2026, 1, 1, 23, 30, tzinfo=EASTERN)
    # 06:00 UTC is 1am the next day in New York: one day, not seven hours.
    assert lag_days(late_evening, datetime(2026, 1, 2, 6, 0, tzinfo=UTC), EASTERN) == 1
    # A date-only posting reads as midnight; the same day is zero, not negative.
    afternoon = datetime(2026, 1, 1, 17, 0, tzinfo=EASTERN)
    assert lag_days(afternoon, datetime(2026, 1, 1, tzinfo=EASTERN), EASTERN) == 0
    assert lag_days(afternoon, datetime(2026, 1, 11, tzinfo=EASTERN), EASTERN) == 10


SINCE = datetime(2026, 1, 1, tzinfo=EASTERN)
UNTIL = datetime(2027, 1, 1, tzinfo=EASTERN)


def _c(day: int, lag: int | None, *, agency: str | None = "NYSTA", cents: int = 100,
       trip: uuid.UUID | None = None, ended: int | None = None) -> Crossing:
    occurred = datetime(2026, 3, day, 12, 0, tzinfo=EASTERN)
    return Crossing(
        occurred_at=occurred,
        posted_at=None if lag is None else occurred + timedelta(days=lag),
        agency=agency,
        amount_cents=cents,
        trip_id=trip,
        trip_ends_at=None if ended is None else datetime(2026, 3, ended, 10, 0, tzinfo=EASTERN),
    )


def test_the_lag_is_measured_overall_and_by_agency() -> None:
    out = measure(
        [_c(1, 1), _c(2, 2), _c(3, 3), _c(4, 9, agency="PANYNJ"), _c(5, None),
         _c(6, 4, agency=None)],
        since=SINCE, until=UNTIL, late_after_days=3, tz=EASTERN,
    )
    assert out["crossings"] == 6
    assert out["with_posting_date"] == 5 and out["without_posting_date"] == 1
    assert out["lag_days"] == {"count": 5, "median": 3, "p90": 9, "p95": 9, "p99": 9, "max": 9}
    assert out["by_agency"] == {
        "NYSTA": {"count": 3, "median": 2, "p90": 3, "p95": 3, "p99": 3, "max": 3},
        "PANYNJ": {"count": 1, "median": 9, "p90": 9, "p95": 9, "p99": 9, "max": 9},
        "unknown": {"count": 1, "median": 4, "p90": 4, "p95": 4, "p99": 4, "max": 4},
    }


def test_only_crossings_inside_the_period_count() -> None:
    inside = _c(10, 2)
    before = Crossing(occurred_at=SINCE - timedelta(seconds=1), posted_at=SINCE,
                      agency="NYSTA", amount_cents=1)
    at_end = Crossing(occurred_at=UNTIL, posted_at=UNTIL, agency="NYSTA", amount_cents=1)
    at_start = Crossing(occurred_at=SINCE, posted_at=SINCE, agency="NYSTA", amount_cents=1)
    out = measure([inside, before, at_end, at_start], since=SINCE, until=UNTIL,
                  late_after_days=3, tz=EASTERN)
    assert out["crossings"] == 2 and out["lag_days"]["count"] == 2


def test_a_posting_before_its_crossing_is_a_misread_and_left_out() -> None:
    out = measure([_c(10, -2), _c(11, 1)], since=SINCE, until=UNTIL, late_after_days=3,
                  tz=EASTERN)
    assert out["posted_before_crossing"] == 1
    assert out["with_posting_date"] == 2
    assert out["lag_days"]["count"] == 1 and out["lag_days"]["max"] == 1


def test_crossings_posting_more_than_n_days_after_their_rental_ended_are_counted() -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    crossings = [
        # Rental a ended the 10th at 10am.
        _c(9, 1, trip=a, ended=10, cents=500),    # posted the 10th: 0 days after
        _c(9, 4, trip=a, ended=10, cents=700),    # the 13th: 3 days after, not more
        _c(9, 5, trip=a, ended=10, cents=900),    # the 14th: 4 days after
        _c(10, 9, trip=a, ended=10, cents=1100),  # the 19th: 9 days after
        # Rental b ended the 5th.
        _c(4, 8, trip=b, ended=5, cents=300),     # the 12th: 7 days after
        # Nobody's: never late for a rental.
        _c(9, 30, cents=5000),
        # No posting date: unknown, so not counted as late.
        _c(9, None, trip=b, ended=5, cents=10000),
    ]
    late = measure(crossings, since=SINCE, until=UNTIL, late_after_days=3, tz=EASTERN)["late"]
    assert late == {"after_days": 3, "crossings": 3, "amount_cents": 2300, "rentals": 2}
    later = measure(crossings, since=SINCE, until=UNTIL, late_after_days=7, tz=EASTERN)["late"]
    assert later == {"after_days": 7, "crossings": 1, "amount_cents": 1100, "rentals": 1}


# ---------------------------------------------------------------------------
# The setting
# ---------------------------------------------------------------------------

def test_the_wait_is_three_days_unless_set(monkeypatch) -> None:
    monkeypatch.delenv("TOLL_SETTLED_AFTER_DAYS", raising=False)
    assert settings.toll_settled_after_days() == 3
    monkeypatch.setenv("TOLL_SETTLED_AFTER_DAYS", "9")
    assert settings.toll_settled_after_days() == 9
    monkeypatch.setenv("TOLL_SETTLED_AFTER_DAYS", "a week")
    assert settings.toll_settled_after_days() == 3
    monkeypatch.setenv("TOLL_SETTLED_AFTER_DAYS", "-4")
    assert settings.toll_settled_after_days() == 0
