"""Claiming tickets from a Turo guest: what is refused, what the guest reads,
and that a ticket is called filed only once Turo has said yes.

The pure checks run without a database; the rest go through the API and the
MCP tool the way the extension and an agent do.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from turonomics_api.db.models import ExtensionCheckin, ExtensionCommand, TripSource, Vehicle
from turonomics_api.ingest.tickets import store
from turonomics_api.routers.mcp import ticket_retry_problem
from turonomics_api.settings import fleet_timezone
from turonomics_api.ticket_filing import Claim, amount_cents, message, problem

from .conftest import requires_db
from .test_tickets import AUTH, PLATE, SEP8, rental, row

NY = fleet_timezone()
NOW = datetime(2026, 10, 1, tzinfo=UTC)
TRIP_ID = uuid.uuid4()


@dataclass(frozen=True)
class T:
    summons_number: str = "6407369757"
    kind: str = "parking"
    violation: str = "NO PARKING-STREET CLEANING"
    issued_at: datetime = datetime(2026, 9, 8, 22, 1, tzinfo=UTC)
    time_known: bool = True
    trip_id: object = TRIP_ID
    filed_at: datetime | None = None
    recovered_at: datetime | None = None
    hosts_own_at: datetime | None = None


@dataclass(frozen=True)
class R:
    source: TripSource = TripSource.extension
    turo_trip_id: str | None = "62005648"
    ends_at: datetime = datetime(2026, 9, 10, tzinfo=UTC)


def claim(*tickets: T, trip: R | None = R(), photos: int = 4, fine: int = 5000) -> Claim:
    tickets = tickets or (T(),)
    return Claim(
        tickets=list(tickets),
        trip=trip,
        photos={t.summons_number: photos for t in tickets},
        billable={t.summons_number: fine for t in tickets},
    )


def why(c: Claim, now: datetime = NOW) -> str | None:
    return problem(c, now=now, window_days=90)


# ---------------------------------------------------------------------------
# The pure checks
# ---------------------------------------------------------------------------

def test_two_tickets_on_one_turo_rental_with_photos_may_be_claimed() -> None:
    c = claim(T(), T(summons_number="6407615744"))
    assert why(c) is None
    assert amount_cents(c) == 10000


def test_an_off_platform_rental_is_never_claimed_through_turo() -> None:
    assert "off-platform" in (why(claim(trip=R(source=TripSource.manual))) or "")
    assert "off-platform" in (why(claim(trip=R(turo_trip_id=None))) or "")


@pytest.mark.parametrize("field", ["filed_at", "recovered_at", "hosts_own_at"])
def test_a_ticket_already_dealt_with_is_refused(field: str) -> None:
    dealt = replace(T(summons_number="2"), **{field: NOW})
    assert "summons 2" in (why(claim(T(), dealt)) or "")


def test_tickets_on_two_rentals_are_two_claims() -> None:
    assert "different rentals" in (why(claim(T(), T(summons_number="2", trip_id=uuid.uuid4())))
                                   or "")


def test_a_ticket_on_no_rental_has_no_guest() -> None:
    assert "no rental" in (why(claim(T(trip_id=None))) or "")


def test_a_ticket_named_twice_is_refused() -> None:
    assert "twice" in (why(claim(T(), T())) or "")


def test_no_tickets_no_claim() -> None:
    assert why(Claim(tickets=[], trip=R(), photos={}, billable={})) is not None


def test_a_ticket_without_photos_is_refused() -> None:
    assert "no photos" in (why(claim(photos=0)) or "")


def test_a_ticket_with_nothing_to_ask_is_refused() -> None:
    assert "nothing to ask" in (why(claim(fine=0)) or "")


def test_too_many_photos_is_refused() -> None:
    assert "photos" in (why(claim(photos=21)) or "")
    assert why(claim(photos=20)) is None


def test_the_window_closes_ninety_days_after_the_trip() -> None:
    ends = R().ends_at
    assert why(claim(), now=ends + timedelta(days=90)) is None, "the last moment is in"
    closed = why(claim(), now=ends + timedelta(days=90, seconds=1))
    assert closed is not None and "closed on 2026-12-09" in closed


def test_the_message_itemises_each_ticket_in_new_york_time() -> None:
    text = message(claim(T(), T(summons_number="6407615744", time_known=False,
                                issued_at=datetime(2026, 9, 9, 4, tzinfo=UTC))), NY)
    assert "summons 6407369757, Sep 8, 2026 at 6:01 PM" in text, "22:01 UTC is 6:01 PM in NY"
    assert "summons 6407615744, Sep 9, 2026 (" in text, "no time of day when it is unknown"
    assert text.index("6407369757") < text.index("6407615744"), "in the order written"
    assert "$50.00" in text and "Total: $100.00" in text
    assert "tickets were" in text


def test_one_ticket_reads_as_one() -> None:
    assert "ticket was issued" in message(claim(), NY)


@pytest.mark.parametrize(("state", "result", "stops"), [
    ("queued", None, True),
    ("running", None, True),
    ("done", "Filed for $100.00", True),
    ("abandoned", "never reported", True),
    ("failed", "request: network — it may have filed; check the trip", True),
    ("failed", "Not filed — request: Turo said 400 to /api/v3/…", False),
    ("failed", "held back — summons 1 has no photos", False),
])
def test_only_a_claim_that_certainly_asked_nobody_is_tried_again(
    state: str, result: str | None, stops: bool
) -> None:
    assert (ticket_retry_problem(state, result) is not None) is stops


# ---------------------------------------------------------------------------
# Through the API and the MCP tool
# ---------------------------------------------------------------------------

JPEG = b"\xff\xd8\xff\xe0" + b"frame" * 20
PNG = b"\x89PNG\r\n\x1a\n" + b"plate" * 20


def _mcp(api_client, name: str, **arguments: Any) -> dict[str, Any]:
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": arguments}}
    result: dict[str, Any] = api_client.post("/mcp", json=body, headers=AUTH).json()["result"]
    return result


def _data(result: dict[str, Any]) -> dict[str, Any]:
    assert result["isError"] is False, result
    data: dict[str, Any] = json.loads(result["content"][0]["text"])
    return data


def _refusal(result: dict[str, Any]) -> str:
    assert result["isError"] is True, result
    text: str = result["content"][0]["text"]
    return text


@pytest.fixture(autouse=True)
def _short_wait(monkeypatch):
    """file_ticket waits for a listening extension; none answers in a test."""
    from turonomics_api.routers import turo_changes

    monkeypatch.setattr(turo_changes, "WAIT_SECONDS", 0.1)


@pytest.fixture()
def turo_tickets(session, monkeypatch):
    """Two tickets on one Turo rental that ended recently, and a car."""
    monkeypatch.setenv("TOLLS_TOKEN", "s3cret")
    car = Vehicle(nickname="Jerry", make="Toyota", model="Corolla", year=2025, plate=PLATE)
    session.add(car)
    session.commit()
    now = datetime.now(UTC)
    start = (now - timedelta(days=12)).astimezone(NY).replace(hour=0, minute=0, second=0,
                                                              microsecond=0)
    trip = rental(session, car, start, start + timedelta(days=3), guest="Alejandro",
                  turo_trip_id="62005648")
    trip.source = TripSource.extension
    session.commit()
    day = (start + timedelta(days=1)).strftime("%m/%d/%Y")
    store(session, [row("6407369757", day=day, at="09:15A", fine="50"),
                    row("6407615744", day=day, at="10:20A", fine="50")])
    return trip


def _ids(api_client) -> list[str]:
    tickets = api_client.get("/api/tickets", headers=AUTH).json()["tickets"]
    return [t["id"] for t in sorted(tickets, key=lambda t: t["summons_number"])]


def _upload(api_client, ticket_id: str, *photos: tuple[str, bytes]) -> Any:
    return api_client.post(f"/api/tickets/{ticket_id}/evidence", headers=AUTH,
                           files=[("files", (name, data, "application/octet-stream"))
                                  for name, data in photos])


@requires_db
def test_photos_are_kept_by_what_they_are_and_once(api_client, session, turo_tickets) -> None:
    one, _ = _ids(api_client)
    assert api_client.post(f"/api/tickets/{one}/evidence",
                           files=[("files", ("a.jpg", JPEG))]).status_code == 401
    kept = _upload(api_client, one, ("exhibitA.jpg", JPEG), ("plate.png", PNG),
                   ("again.jpg", JPEG)).json()
    assert sorted((p["filename"], p["content_type"]) for p in kept) == [
        ("exhibitA.jpg", "image/jpeg"), ("plate.png", "image/png")], "the same photo once"
    assert _upload(api_client, one, ("notes.jpg", b"not an image")).status_code == 415
    assert api_client.get(f"/api/tickets/evidence/{kept[0]['id']}").status_code == 401
    listed = {t["id"]: t["photos"] for t in
              api_client.get("/api/tickets", headers=AUTH).json()["tickets"]}
    assert listed[one] == 2


@requires_db
def test_a_photo_comes_back_byte_for_byte(api_client, session, turo_tickets) -> None:
    one, _ = _ids(api_client)
    kept = _upload(api_client, one, ("plate.png", PNG)).json()
    got = api_client.get(f"/api/tickets/evidence/{kept[0]['id']}", headers=AUTH)
    assert got.content == PNG and got.headers["content-type"] == "image/png"


@requires_db
def test_the_claim_the_extension_reads(api_client, session, turo_tickets) -> None:
    one, two = _ids(api_client)
    _upload(api_client, one, ("a.jpg", JPEG))
    _upload(api_client, two, ("b.png", PNG))
    draft = api_client.get(f"/api/tickets/claim?ids={one},{two}", headers=AUTH).json()
    assert draft["fileable"] is True, draft
    assert draft["turo_trip_id"] == "62005648"
    assert draft["amount_cents"] == 10000 and draft["amount_dollars"] == 100
    assert sorted(p["summons_number"] for p in draft["photos"]) == ["6407369757", "6407615744"]
    assert "summons 6407369757" in draft["message"]
    assert api_client.get(f"/api/tickets/claim?ids={one}").status_code == 401


@requires_db
def test_file_ticket_queues_one_claim_for_the_extension(api_client, session, turo_tickets) -> None:
    one, two = _ids(api_client)
    _upload(api_client, one, ("a.jpg", JPEG))
    _upload(api_client, two, ("b.png", PNG))
    out = _data(_mcp(api_client, "file_ticket", ticket_ids=[one, two]))
    assert out["kind"] == "ticket" and out["state"] == "queued" and out["filed"] is False
    assert out["amount_cents"] == 10000 and out["photos"] == 2
    assert "extension is listening" in out["next"]

    again = _refusal(_mcp(api_client, "file_ticket", ticket_ids=[two]))
    assert "already with the extension" in again, "one ticket in a pending claim is enough"

    # An extension too old to file tickets is never handed the claim.
    old = api_client.post("/api/commands/claim", headers={**AUTH, "X-Extension-Version": "1.25.1"})
    assert old.status_code == 204
    new = api_client.post("/api/commands/claim", headers={**AUTH, "X-Extension-Version": "1.26.0"})
    claimed = new.json()
    assert claimed["kind"] == "ticket"
    assert sorted(claimed["payload"]["ticket_ids"]) == sorted([one, two])

    # Not filed until Turo says so.
    assert all(t["filed_at"] is None for t in
               api_client.get("/api/tickets", headers=AUTH).json()["tickets"])
    filed = api_client.post("/api/tickets/filed", headers=AUTH,
                            json={"ticket_ids": [one, two], "reimbursement_id": "9001"})
    assert filed.status_code == 200
    assert {t["turo_reimbursement_id"] for t in filed.json()} == {"9001"}
    done = api_client.post(f"/api/commands/{claimed['id']}/done", headers=AUTH,
                           json={"ok": True, "result": "Filed for $100.00"})
    assert done.status_code == 200
    assert "already been filed" in _refusal(_mcp(api_client, "file_ticket", ticket_ids=[one]))
    assert _upload(api_client, one, ("late.png", PNG)).status_code == 409


@requires_db
def test_a_claim_turo_refused_halfway_is_not_filed_and_may_be_tried_again(
    api_client, session, turo_tickets
) -> None:
    one, _ = _ids(api_client)
    _upload(api_client, one, ("a.jpg", JPEG))
    _data(_mcp(api_client, "file_ticket", ticket_ids=[one]))
    claimed = api_client.post("/api/commands/claim",
                              headers={**AUTH, "X-Extension-Version": "1.26.0"}).json()
    api_client.post(f"/api/commands/{claimed['id']}/done", headers=AUTH, json={
        "ok": False,
        "result": "Not filed — request: Turo said 400 (1 photo(s) were uploaded to the trip; "
                  "no claim was made)",
    })
    ticket = next(t for t in api_client.get("/api/tickets", headers=AUTH).json()["tickets"]
                  if t["id"] == one)
    assert ticket["filed_at"] is None, "photos up and the request refused is not filed"
    assert _data(_mcp(api_client, "file_ticket", ticket_ids=[one]))["state"] == "queued"


@requires_db
def test_a_claim_whose_answer_was_lost_is_not_tried_again(api_client, session, turo_tickets) -> None:
    one, _ = _ids(api_client)
    _upload(api_client, one, ("a.jpg", JPEG))
    _data(_mcp(api_client, "file_ticket", ticket_ids=[one]))
    claimed = api_client.post("/api/commands/claim",
                              headers={**AUTH, "X-Extension-Version": "1.26.0"}).json()
    api_client.post(f"/api/commands/{claimed['id']}/done", headers=AUTH, json={
        "ok": False, "result": "request: Failed to fetch — it may have filed; check the trip",
    })
    assert "may have gone through" in _refusal(_mcp(api_client, "file_ticket", ticket_ids=[one]))


@requires_db
def test_file_ticket_refuses_what_it_must(api_client, session, turo_tickets) -> None:
    one, two = _ids(api_client)
    assert "no photos" in _refusal(_mcp(api_client, "file_ticket", ticket_ids=[one]))
    assert "list of one or more" in _refusal(_mcp(api_client, "file_ticket", ticket_ids=[]))
    assert "ticket_id" in _refusal(_mcp(api_client, "file_ticket", ticket_ids=["nope"]))
    assert "no ticket with id" in _refusal(
        _mcp(api_client, "file_ticket", ticket_ids=[str(uuid.uuid4())]))
    _upload(api_client, one, ("a.jpg", JPEG))
    api_client.post(f"/api/tickets/{one}/hosts-own", headers=AUTH)
    assert "host's own" in _refusal(_mcp(api_client, "file_ticket", ticket_ids=[one]))

    # The window: the rental ended over ninety days ago.
    turo_tickets.starts_at = datetime.now(UTC) - timedelta(days=94)
    turo_tickets.ends_at = datetime.now(UTC) - timedelta(days=91)
    session.commit()
    _upload(api_client, two, ("b.png", PNG))
    assert "window" in _refusal(_mcp(api_client, "file_ticket", ticket_ids=[two]))
    assert session.query(ExtensionCommand).count() == 0, "nothing queued for any of these"


@requires_db
def test_an_off_platform_rentals_tickets_never_go_to_turo(api_client, session, monkeypatch) -> None:
    monkeypatch.setenv("TOLLS_TOKEN", "s3cret")
    car = Vehicle(nickname="Jimmy", make="Toyota", model="Corolla", year=2025, plate=PLATE)
    session.add(car)
    session.commit()
    rental(session, car, SEP8, SEP8 + timedelta(days=1))  # source manual: off-platform
    store(session, [row("6408252229")])
    (one,) = _ids(api_client)
    _upload(api_client, one, ("a.jpg", JPEG))
    assert "off-platform" in _refusal(_mcp(api_client, "file_ticket", ticket_ids=[one]))
    assert session.query(ExtensionCommand).count() == 0


@requires_db
def test_filed_is_refused_for_a_ticket_filed_in_another_claim(
    api_client, session, turo_tickets
) -> None:
    one, _ = _ids(api_client)
    api_client.post("/api/tickets/filed", headers=AUTH,
                    json={"ticket_ids": [one], "reimbursement_id": "1"})
    same = api_client.post("/api/tickets/filed", headers=AUTH,
                           json={"ticket_ids": [one], "reimbursement_id": "1"})
    assert same.status_code == 200, "the same report twice is the same filing"
    other = api_client.post("/api/tickets/filed", headers=AUTH,
                            json={"ticket_ids": [one], "reimbursement_id": "2"})
    assert other.status_code == 409


@requires_db
def test_a_ticket_command_cannot_be_queued_by_hand(api_client, session, turo_tickets) -> None:
    refused = api_client.post("/api/commands", headers=AUTH, json={"kind": "ticket"})
    assert refused.status_code == 422
    assert "file_ticket" in refused.json()["detail"], "said where a claim is made"


@requires_db
def test_with_a_listening_old_extension_the_agent_is_told(api_client, session, turo_tickets) -> None:
    session.add(ExtensionCheckin(id=1, seen_at=datetime.now(UTC), version="1.25.1"))
    session.commit()
    one, _ = _ids(api_client)
    _upload(api_client, one, ("a.jpg", JPEG))
    out = _data(_mcp(api_client, "file_ticket", ticket_ids=[one]))
    assert out["state"] == "queued" and "older than 1.26.0" in out["next"]
