"""How late E-ZPass posts a crossing, measured from the crossings on file.

A rental's tolls are filed once E-ZPass is thought to have posted all of them
(``toll_settled_after_days``). How long that takes was a guess. This measures
it: for every crossing whose posting date is known (``Toll.posted_at``), the
lag in days between the crossing and its posting, overall and by agency, and
how many crossings posted later after their rental ended than a given wait.

The pure functions decide and take plain data, so they are tested without a
database; ``posting_lag`` at the bottom is the thin layer the MCP tool calls.
It only reads.

Lags are whole calendar days in the fleet's zone, not elapsed hours. A posting
date may come without a time, read as midnight, and a crossing at 5pm posted
"the next day" would otherwise measure seven hours on one row and thirty on
another for the same thing. Percentiles are nearest-rank, so each is a lag that
was actually seen and the 95th is never rounded down to a value nobody waited.
"""

from __future__ import annotations

import math
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from turonomics_api.settings import fleet_timezone, toll_settled_after_days

PERCENTILES = (50, 90, 95, 99)
# Crossings with no agency on file are grouped under this name.
NO_AGENCY = "unknown"


@dataclass(frozen=True)
class Crossing:
    """What the measurement needs of one toll, and nothing that names anyone."""

    occurred_at: datetime
    posted_at: datetime | None
    agency: str | None
    amount_cents: int
    # The rental it is billed to and when that ended, or None when it is
    # nobody's.
    trip_id: uuid.UUID | None = None
    trip_ends_at: datetime | None = None


def lag_days(earlier: datetime, later: datetime, tz: ZoneInfo) -> int:
    """Whole calendar days from one moment to the other, in the fleet's zone."""
    return (later.astimezone(tz).date() - earlier.astimezone(tz).date()).days


def percentile(ordered: Sequence[int], p: float) -> int:
    """The nearest-rank ``p``th percentile of a sorted, non-empty list."""
    if not ordered:
        raise ValueError("no values")
    rank = max(math.ceil(p / 100 * len(ordered)), 1)
    return ordered[rank - 1]


def distribution(lags: Iterable[int]) -> dict[str, int | None]:
    """Count, median, 90th, 95th, 99th percentile and max of some lags."""
    ordered = sorted(lags)
    out: dict[str, int | None] = {"count": len(ordered)}
    for p in PERCENTILES:
        out["median" if p == 50 else f"p{p}"] = percentile(ordered, p) if ordered else None
    out["max"] = ordered[-1] if ordered else None
    return out


def measure(
    crossings: Iterable[Crossing],
    *,
    since: datetime,
    until: datetime,
    late_after_days: int,
    tz: ZoneInfo,
) -> dict[str, Any]:
    """The posting lag of the crossings that happened in [since, until).

    ``late_after_days`` is N in "how many crossings posted more than N days
    after their rental ended": a rental filed N days after it ended, as the
    wait files it at the earliest, misses exactly these, and each is a second
    filing or money lost.

    A crossing posted before it happened is not a lag: it means the posting
    date was read from the wrong field. Those are counted apart and left out of
    every figure, so a misread shows up as a number rather than as zeros that
    look like an answer.
    """
    in_period = [c for c in crossings if since <= c.occurred_at < until]
    lags: list[int] = []
    by_agency: dict[str, list[int]] = {}
    before = 0
    late_count = 0
    late_cents = 0
    late_rentals: set[uuid.UUID] = set()
    for crossing in in_period:
        if crossing.posted_at is None:
            continue
        lag = lag_days(crossing.occurred_at, crossing.posted_at, tz)
        if lag < 0:
            before += 1
            continue
        lags.append(lag)
        by_agency.setdefault(crossing.agency or NO_AGENCY, []).append(lag)
        if (
            crossing.trip_id is not None
            and crossing.trip_ends_at is not None
            and lag_days(crossing.trip_ends_at, crossing.posted_at, tz) > late_after_days
        ):
            late_count += 1
            late_cents += crossing.amount_cents
            late_rentals.add(crossing.trip_id)
    known = len(lags) + before
    return {
        "since": since.astimezone(tz).date().isoformat(),
        "until": until.astimezone(tz).date().isoformat(),
        "crossings": len(in_period),
        "with_posting_date": known,
        "without_posting_date": len(in_period) - known,
        "posted_before_crossing": before,
        "lag_days": distribution(lags),
        "by_agency": {
            agency: distribution(values) for agency, values in sorted(by_agency.items())
        },
        "late": {
            "after_days": late_after_days,
            "crossings": late_count,
            "amount_cents": late_cents,
            "rentals": len(late_rentals),
        },
    }


# ---------------------------------------------------------------------------
# The database, read
# ---------------------------------------------------------------------------

def crossings_since(session: Session, since: datetime) -> list[Crossing]:
    """Every crossing from ``since`` on, with the end of its rental."""
    from turonomics_api.db.models import Toll, Trip

    rows = session.execute(
        select(Toll.occurred_at, Toll.posted_at, Toll.agency, Toll.amount_cents, Toll.trip_id,
               Trip.ends_at)
        .outerjoin(Trip, Trip.id == Toll.trip_id)
        .where(Toll.occurred_at >= since)
    ).all()
    return [
        Crossing(
            occurred_at=occurred,
            posted_at=posted,
            agency=agency,
            amount_cents=cents,
            trip_id=trip,
            trip_ends_at=ends,
        )
        for occurred, posted, agency, cents, trip, ends in rows
    ]


def posting_lag(
    session: Session,
    *,
    days: int = 365,
    late_after_days: int | None = None,
    now: datetime,
) -> dict[str, Any]:
    """The MCP tool's answer: the lag over the last ``days`` days."""
    tz = fleet_timezone()
    since = now - timedelta(days=days)
    wait = toll_settled_after_days()
    out = measure(
        crossings_since(session, since),
        since=since,
        until=now,
        late_after_days=wait if late_after_days is None else late_after_days,
        tz=tz,
    )
    out["settled_after_days"] = wait
    return out
