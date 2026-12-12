"""The API as an MCP server: the transport, the guard on it, and each tool.

The tools call the same route functions the pages do, so what is tested here
is what each one picks out and how it says it, and that nothing leaves this
endpoint without the token.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, time, timedelta
from typing import Any

import pytest

from turonomics_api.db.models import (
    AspRule,
    ExtensionCommand,
    FilingProposal,
    ReimbursementInvoice,
    RuleSource,
    StreetSegmentSide,
    StreetSide,
    Toll,
    Trip,
    TripSource,
    TripState,
    Vehicle,
)
from turonomics_api.ingest.parking import open_parking_session
from turonomics_api.routers.mcp import PROTOCOL_VERSIONS

from .conftest import requires_db

TOKEN = "s3cret"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
NOW = datetime.now(UTC)


def rpc(client: Any, method: str, params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None, id_: int = 1) -> Any:
    body: dict[str, Any] = {"jsonrpc": "2.0", "id": id_, "method": method}
    if params is not None:
        body["params"] = params
    return client.post("/mcp", json=body, headers=AUTH if headers is None else headers)


def call(client: Any, name: str, **arguments: Any) -> dict[str, Any]:
    answer = rpc(client, "tools/call", {"name": name, "arguments": arguments}).json()
    result: dict[str, Any] = answer["result"]
    return result


def data(client: Any, name: str, **arguments: Any) -> dict[str, Any]:
    result = call(client, name, **arguments)
    assert result["isError"] is False, result
    parsed: dict[str, Any] = json.loads(result["content"][0]["text"])
    assert parsed == result["structuredContent"], "the text and the structure say the same"
    return parsed


@pytest.fixture()
def token(monkeypatch) -> None:
    monkeypatch.setenv("TOLLS_TOKEN", TOKEN)


@pytest.fixture()
def fleet(session) -> dict[str, Trip]:
    """Three rentals: one to file, one long settled, one expired."""
    car = Vehicle(nickname="Jolene", make="Toyota", model="Corolla", year=2025,
                  plate="LZA7293")
    session.add(car)
    session.flush()

    def rental(name: str, reservation: str, ended_days_ago: int, **extra: Any) -> Trip:
        ends = NOW - timedelta(days=ended_days_ago)
        trip = Trip(vehicle_id=car.id, turo_trip_id=reservation, guest_name=name,
                    starts_at=ends - timedelta(days=3), ends_at=ends,
                    state=TripState.completed, source=TripSource.extension, **extra)
        session.add(trip)
        session.flush()
        return trip

    soon = rental("Ana", "1001", 80)
    later = rental("Bo", "1002", 10, turo_detail={"secret": "x" * 50},
                   turo_messages=[{"text": "Keys are in the box", "authorDriverRole": "HOST",
                                   "author": {"firstName": "Host"}}])
    old = rental("Cy", "1003", 200)
    for i, (trip, cents) in enumerate([(soon, 746), (later, 911), (later, 300), (old, 500)]):
        session.add(Toll(fingerprint=f"f{i}", occurred_at=trip.starts_at + timedelta(hours=5),
                         plaza="RKB", amount_cents=cents, transponder_id="99900000111",
                         vehicle_id=car.id, trip_id=trip.id))
    # A crossing nobody can be billed for.
    session.add(Toll(fingerprint="loose", occurred_at=NOW - timedelta(days=5), plaza="VNB",
                     amount_cents=1234, transponder_id="99900000999"))
    session.commit()
    return {"soon": soon, "later": later, "old": old}


# ---------------------------------------------------------------------------
# The guard
# ---------------------------------------------------------------------------

@requires_db
def test_it_is_off_without_a_token_configured(api_client, monkeypatch) -> None:
    """The pages let everything through with TOLLS_TOKEN unset; this does not."""
    monkeypatch.delenv("TOLLS_TOKEN", raising=False)
    resp = rpc(api_client, "tools/list", headers={})
    assert resp.status_code == 503
    assert "TOLLS_TOKEN" in resp.json()["error"]["message"]


@requires_db
def test_a_wrong_or_missing_token_is_refused(api_client, token) -> None:
    for headers in ({}, {"Authorization": "Bearer nope"}):
        resp = rpc(api_client, "tools/list", headers=headers)
        assert resp.status_code == 401
        assert resp.headers["www-authenticate"].startswith("Bearer")


@requires_db
def test_a_page_on_another_origin_cannot_drive_it(api_client, token) -> None:
    resp = rpc(api_client, "tools/list", headers={**AUTH, "Origin": "https://evil.example"})
    assert resp.status_code == 403
    ok = rpc(api_client, "tools/list",
             headers={**AUTH, "Origin": "https://turonomics-site.onrender.com"})
    assert ok.status_code == 200


def test_there_is_no_event_stream(client) -> None:
    resp = client.get("/mcp")
    assert resp.status_code == 405 and resp.headers["allow"] == "POST"


# ---------------------------------------------------------------------------
# The protocol
# ---------------------------------------------------------------------------

@requires_db
def test_initialize_agrees_a_version_and_says_what_it_is(api_client, token) -> None:
    result = rpc(api_client, "initialize", {"protocolVersion": "2025-03-26",
                                            "capabilities": {}, "clientInfo": {"name": "t"}}
                 ).json()["result"]
    assert result["protocolVersion"] == "2025-03-26"
    assert result["capabilities"] == {"tools": {"listChanged": False}}
    assert result["serverInfo"]["name"] == "turonomics"
    assert "integer cents" in result["instructions"]
    newer = rpc(api_client, "initialize", {"protocolVersion": "2099-01-01"}).json()["result"]
    assert newer["protocolVersion"] == PROTOCOL_VERSIONS[0], "it offers its newest instead"


@requires_db
def test_a_notification_gets_no_answer(api_client, token) -> None:
    resp = api_client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                           headers=AUTH)
    assert resp.status_code == 202 and resp.content == b""


@requires_db
def test_what_is_not_offered_is_said_so(api_client, token) -> None:
    assert rpc(api_client, "resources/list").json()["error"]["code"] == -32601
    unknown = rpc(api_client, "tools/call", {"name": "file_on_turo", "arguments": {}}).json()
    assert unknown["error"]["code"] == -32602
    batch = api_client.post("/mcp", json=[{"jsonrpc": "2.0", "id": 1, "method": "ping"}],
                            headers=AUTH)
    assert batch.status_code == 400
    assert rpc(api_client, "ping").json()["result"] == {}


WRITERS = {"draft_message", "propose_filing", "confirm_parking", "complete_task",
           "reopen_task", "mark_charge_checked", "pull_from_turo", "read_ezpass",
           "change_turo_setting", "undo_turo_change", "file_toll_invoice", "file_ticket",
           "add_rental", "remove_rental", "mark_tolls_recovered",
           "mark_ticket_recovered", "mark_ticket_hosts_own",
           "add_task", "assign_task", "remove_task", "add_person", "remove_person",
           "set_alert_channel", "test_imessage", "use_browser"}
# Marked destructive: a filing asks a guest for money, and a removed rental or
# task comes back only under a new id.
DESTRUCTIVE = {"file_toll_invoice", "file_ticket", "remove_rental", "remove_task"}


@requires_db
def test_only_the_writing_tools_are_listed_as_writing(api_client, token) -> None:
    tools = rpc(api_client, "tools/list").json()["result"]["tools"]
    assert {t["name"] for t in tools} == {
        "next_to_file", "ledger", "find_trips", "trip", "tolls", "extension_status",
        "message_drafts", "fleet", "filing_proposals", "read_turo_setting",
        "turo_changes", "tickets", "trip_route", "people", "plan_visits",
        "parking_advice", "imessage_status", "toll_posting_lag"} | WRITERS
    for tool in tools:
        assert tool["annotations"]["readOnlyHint"] is (tool["name"] not in WRITERS)
        assert tool["annotations"]["destructiveHint"] is (tool["name"] in DESTRUCTIVE)
        assert tool["inputSchema"]["type"] == "object" and tool["description"]


@requires_db
def test_nothing_offered_sends_settles_or_refunds(api_client, token) -> None:
    """Filing is the one irreversible thing the operator chose to hand over.

    The one tool that marks money recovered is for an off-platform rental,
    paid back to the operator directly, and it can be taken back; it refuses a
    Turo rental (test_a_turo_rentals_tolls_are_not_marked_recovered). The one
    for a ticket is the same (test_tickets.py).
    """
    names = {t["name"] for t in rpc(api_client, "tools/list").json()["result"]["tools"]}
    names -= {"mark_tolls_recovered", "mark_ticket_recovered"}
    for word in ("send", "approve", "recovered", "settle", "refund", "cancel"):
        assert not any(word in name for name in names), word


# ---------------------------------------------------------------------------
# The tools
# ---------------------------------------------------------------------------

@requires_db
def test_next_to_file_is_the_open_window_soonest_first(api_client, token, fleet) -> None:
    out = data(api_client, "next_to_file")
    names = [r["guest_name"] for r in out["rentals"]]
    assert names == ["Ana", "Bo"], "Cy's window closed; Ana's closes first"
    assert out["rentals"][0]["tolls_to_file_cents"] == 746
    assert out["rentals"][1]["tolls_to_file_cents"] == 1211
    assert out["rentals"][0]["days_left"] < out["rentals"][1]["days_left"]
    assert out["collectable_cents"] == 746 + 1211
    assert "as_of" in out
    assert data(api_client, "next_to_file", limit=1)["more"] == 1


@requires_db
def test_next_to_file_leaves_out_what_turo_was_already_asked_for(
    api_client, token, fleet, session
) -> None:
    session.add(ReimbursementInvoice(
        fingerprint="res:1001:746", reservation_id="1001", state="charged", total_cents=746,
        toll_cents=746, lines=[["Tolls", 746]], trip_id=fleet["soon"].id,
        last_seen_at=NOW, charged_at=NOW))
    for toll in session.query(Toll).filter(Toll.trip_id == fleet["soon"].id):
        toll.filed_at = NOW
    session.commit()
    assert [r["guest_name"] for r in data(api_client, "next_to_file")["rentals"]] == ["Bo"]


# Turo's odometer figures for a rental 300 miles over at $0.35 a mile.
OVER = {"odometerDetail": {
    "distanceDriven": {"scalar": 500}, "distanceLimit": {"scalar": 200},
    "excessDistance": {"scalar": 300},
    "distanceOverageFee": {"money": {"amount": 0.35}, "distance": {"scalar": 1}},
}}


@requires_db
def test_distance_counts_only_while_the_window_is_open(api_client, token, fleet, session) -> None:
    fleet["soon"].turo_detail = OVER
    fleet["old"].turo_detail = OVER
    session.commit()
    rentals = data(api_client, "next_to_file")["rentals"]
    assert [r["guest_name"] for r in rentals] == ["Ana", "Bo"], "Cy's distance expired with it"
    assert rentals[0]["distance_to_file_cents"] == 10500


@requires_db
def test_crossings_held_for_a_look_are_not_offered_to_file(
    api_client, token, fleet, session
) -> None:
    """Turo charged Bo's rental without saying what for: the ledger says check
    that invoice first, and the tool must not count Bo's crossings as fileable."""
    session.add(ReimbursementInvoice(
        fingerprint="res:1002:5000", reservation_id="1002", state="charged", total_cents=5000,
        lines=[], trip_id=fleet["later"].id, last_seen_at=NOW, charged_at=NOW))
    session.commit()
    assert data(api_client, "ledger", guest="bo")["rows"][0]["state"] == "check Turo's invoice"
    assert [r["guest_name"] for r in data(api_client, "next_to_file")["rentals"]] == ["Ana"]


@requires_db
def test_the_ledger_filters_by_state_and_guest(api_client, token, fleet) -> None:
    every = data(api_client, "ledger")
    assert {r["guest_name"] for r in every["rows"]} == {"Ana", "Bo", "Cy"}
    assert every["totals"]["tolls_cents"] == 746 + 911 + 300 + 500
    assert [r["guest_name"] for r in data(api_client, "ledger", state="expired")["rows"]] == ["Cy"]
    assert [r["guest_name"] for r in data(api_client, "ledger", guest="an")["rows"]] == ["Ana"]


@requires_db
def test_find_trips_by_name_reservation_and_dates(api_client, token, fleet) -> None:
    assert [t["guest_name"] for t in data(api_client, "find_trips", query="bo")["trips"]] == ["Bo"]
    assert [t["guest_name"] for t in data(api_client, "find_trips", query="1003")["trips"]] == ["Cy"]
    # A range the rental overlaps, not one it sits inside: Ana's rental ended
    # 80 days ago, so a range starting the day before it ended still finds it.
    ended = fleet["soon"].ends_at.date()
    out = data(api_client, "find_trips", **{"from": (ended - timedelta(days=1)).isoformat(),
                                            "to": (ended + timedelta(days=30)).isoformat()})
    assert [t["guest_name"] for t in out["trips"]] == ["Ana"]
    # And a range that ends while the rental is still under way.
    started = fleet["soon"].starts_at.date()
    out = data(api_client, "find_trips", **{"from": (started - timedelta(days=5)).isoformat(),
                                            "to": (started + timedelta(days=1)).isoformat()})
    assert [t["guest_name"] for t in out["trips"]] == ["Ana"]
    bad = call(api_client, "find_trips", **{"from": "last tuesday"})
    assert bad["isError"] is True and "YYYY-MM-DD" in bad["content"][0]["text"]


@requires_db
def test_one_trip_without_turos_raw_detail_or_the_thread_unless_asked(
    api_client, token, fleet
) -> None:
    trip_id = str(fleet["later"].id)
    out = data(api_client, "trip", trip_id=trip_id)
    assert out["trip"]["guest_name"] == "Bo"
    assert len(out["tolls"]) == 2
    assert "turo_detail" not in out and "messages" not in out
    assert out["message_count"] == 1
    full = data(api_client, "trip", trip_id=trip_id, include_messages=True)
    assert full["messages"][0]["text"] == "Keys are in the box"
    missing = call(api_client, "trip", trip_id="00000000-0000-0000-0000-000000000000")
    assert missing["isError"] is True and "no rental" in missing["content"][0]["text"]
    garbled = call(api_client, "trip", trip_id="Bo's trip")
    assert garbled["isError"] is True and "find_trips" in garbled["content"][0]["text"]


@requires_db
def test_tolls_open_nobodys_or_one_rentals(api_client, token, fleet, session) -> None:
    every = data(api_client, "tolls", filter="all")
    assert len(every["tolls"]) == 5
    loose = data(api_client, "tolls", filter="no_rental")["tolls"]
    assert [t["amount_cents"] for t in loose] == [1234]
    bos = data(api_client, "tolls", filter="all", trip_id=str(fleet["later"].id))["tolls"]
    assert sorted(t["amount_cents"] for t in bos) == [300, 911]
    for toll in session.query(Toll).filter(Toll.trip_id == fleet["later"].id):
        toll.recovered_at = NOW
    session.commit()
    assert len(data(api_client, "tolls")["tolls"]) == 3, "open is the default"
    wrong = call(api_client, "tolls", filter="unpaid")
    assert wrong["isError"] is True


@requires_db
def test_extension_status_says_whether_it_is_listening(api_client, token) -> None:
    out = data(api_client, "extension_status")
    assert out["listening"] is False and out["commands"] == []


@requires_db
def test_use_browser_makes_one_active_and_null_frees_it(api_client, session, token) -> None:
    from turonomics_api.db.models import ExtensionBrowser

    now = datetime.now(UTC)
    for name in ("mini-0000-0000", "laptop-0000-0000"):
        session.add(ExtensionBrowser(id=name, version="1.25.0", first_seen_at=now,
                                     seen_at=now, active=False))
    session.commit()
    assert [b["active"] for b in data(api_client, "extension_status")["browsers"]] == [
        False, False]

    chosen = data(api_client, "use_browser", browser_id="laptop-0000-0000")["browsers"]
    assert [(b["id"], b["active"]) for b in chosen] == [
        ("laptop-0000-0000", True), ("mini-0000-0000", False)]
    listed = data(api_client, "extension_status")["browsers"]
    assert [b["id"] for b in listed if b["active"]] == ["laptop-0000-0000"]

    for wrong in ({"browser_id": "nobody-0000-0000"}, {"browser_id": 7}, {}):
        assert call(api_client, "use_browser", **wrong)["isError"] is True
    still = data(api_client, "extension_status")["browsers"]
    assert [b["id"] for b in still if b["active"]] == ["laptop-0000-0000"]

    freed = data(api_client, "use_browser", browser_id=None)["browsers"]
    assert not any(b["active"] for b in freed)


# ---------------------------------------------------------------------------
# Writing: proposed filings, and what can be undone
# ---------------------------------------------------------------------------

@requires_db
def test_a_filing_is_proposed_and_nothing_is_queued(api_client, token, fleet, session) -> None:
    out = data(api_client, "propose_filing", trip_id=str(fleet["soon"].id),
               note="closes first")
    assert out["state"] == "proposed" and out["filed"] is False
    assert out["amount_cents"] == 746 and out["note"] == "closes first"
    assert out["review_at"].endswith(f"/invoices/#{fleet['soon'].id}")
    assert session.query(ExtensionCommand).count() == 0, "proposing files nothing"

    again = data(api_client, "propose_filing", trip_id=str(fleet["soon"].id), note="still")
    assert again["id"] == out["id"] and again["note"] == "still", "one open proposal a rental"
    listed = data(api_client, "filing_proposals", state="proposed")["proposals"]
    assert [p["id"] for p in listed] == [out["id"]]


@requires_db
def test_a_filing_the_ledger_would_refuse_is_not_proposed(
    api_client, token, fleet, session
) -> None:
    closed = call(api_client, "propose_filing", trip_id=str(fleet["old"].id))
    assert closed["isError"] is True and "would not file" in closed["content"][0]["text"]
    car = session.query(Vehicle).one()
    typed = Trip(vehicle_id=car.id, guest_name="Dee", starts_at=NOW - timedelta(days=4),
                 ends_at=NOW - timedelta(days=2), state=TripState.completed,
                 source=TripSource.manual)
    session.add(typed)
    session.commit()
    off = call(api_client, "propose_filing", trip_id=str(typed.id))
    assert off["isError"] is True and "off-platform" in off["content"][0]["text"]
    assert session.query(FilingProposal).count() == 0


@requires_db
def test_pressing_file_is_the_approval(api_client, token, fleet, session) -> None:
    proposal = data(api_client, "propose_filing", trip_id=str(fleet["soon"].id))
    queued = api_client.post("/api/commands", headers=AUTH,
                             json={"kind": "file", "trip_id": str(fleet["soon"].id)})
    assert queued.status_code == 200, queued.text
    after = data(api_client, "filing_proposals", trip_id=str(fleet["soon"].id))["proposals"][0]
    assert after["id"] == proposal["id"] and after["state"] == "filed"
    assert after["filing_state"] == "queued"
    assert data(api_client, "filing_proposals", state="proposed")["proposals"] == []


@requires_db
def test_a_proposal_can_be_dismissed_once_and_only_with_the_token(
    api_client, token, fleet
) -> None:
    proposal = data(api_client, "propose_filing", trip_id=str(fleet["soon"].id))
    path = f"/api/filings/{proposal['id']}/dismiss"
    assert api_client.post(path).status_code == 401
    assert api_client.post(path, headers=AUTH).json()["state"] == "dismissed"
    assert api_client.post(path, headers=AUTH).status_code == 409
    listed = api_client.get("/api/filings?state=proposed", headers=AUTH).json()
    assert listed["proposals"] == []


@requires_db
def test_refreshing_queues_reads_and_never_a_filing(api_client, token, session) -> None:
    first = data(api_client, "pull_from_turo")
    assert first["command"]["kind"] == "pull" and first["extension_listening"] is False
    assert data(api_client, "pull_from_turo")["command"]["id"] == first["command"]["id"], (
        "a second ask while one waits is the same one")
    assert data(api_client, "read_ezpass")["command"]["kind"] == "tolls"
    assert {c.kind for c in session.query(ExtensionCommand)} == {"pull", "tolls"}


@requires_db
def test_turos_charge_can_be_marked_checked_and_back(api_client, token, fleet) -> None:
    trip = str(fleet["later"].id)
    assert data(api_client, "mark_charge_checked", trip_id=trip)["checked_at"] is not None
    assert data(api_client, "mark_charge_checked", trip_id=trip, undo=True)["checked_at"] is None
    missing = call(api_client, "mark_charge_checked", trip_id=str(uuid.uuid4()))
    assert missing["isError"] is True


@requires_db
def test_a_cars_side_is_confirmed_and_its_task_ticked_and_put_back(
    api_client, token, session
) -> None:
    car = Vehicle(nickname="Jimmy", make="Toyota", model="4-Runner", year=2023,
                  plate="ABC1234")
    session.add(car)
    session.flush()
    north = StreetSegmentSide(
        street_name="ST MARKS PLACE", side=StreetSide.north,
        geom="SRID=4326;LINESTRING(-73.9775 40.68045, -73.9750 40.68045)")
    session.add(north)
    session.flush()
    session.add(AspRule(segment_side_id=north.id, days_of_week=[3], starts_at=time(11, 0),
                        ends_at=time(12, 30), source=RuleSource.nyc_signs, confidence=1.0))
    open_parking_session(session, vehicle=car, lat=40.68044, lon=-73.976358, at=NOW)
    session.commit()

    jimmy = next(v for v in data(api_client, "fleet")["vehicles"] if v["nickname"] == "Jimmy")
    assert "plate" not in jimmy
    parking = jimmy["parking"]
    option = next(o for o in parking["options"] if o["street_name"] == "ST MARKS PLACE")
    after = data(api_client, "confirm_parking", session_id=parking["session_id"],
                 segment_side_id=option["id"])
    assert after["parking"]["confirmed"] is True and after["parking"]["must_move_by"]
    assert "plate" not in after
    task = after["tasks"][0]
    assert data(api_client, "complete_task", task_id=task["id"])["tasks"] == []
    assert [t["id"] for t in data(api_client, "reopen_task", task_id=task["id"])["tasks"]] == [
        task["id"]]
    gone = call(api_client, "complete_task", task_id=str(uuid.uuid4()))
    assert gone["isError"] is True and "no task" in gone["content"][0]["text"]


# ---------------------------------------------------------------------------
# Filing directly
# ---------------------------------------------------------------------------

@requires_db
def test_a_rental_whose_crossings_are_in_is_filed(api_client, token, fleet, session) -> None:
    """Ana's rental ended 80 days ago; the newest crossing (5 days ago) is long after."""
    out = data(api_client, "file_toll_invoice", trip_id=str(fleet["soon"].id))
    assert out["kind"] == "file" and out["state"] == "queued" and out["amount_cents"] == 746
    command = session.query(ExtensionCommand).one()
    assert command.trip_id == fleet["soon"].id
    again = data(api_client, "file_toll_invoice", trip_id=str(fleet["soon"].id))
    assert again["id"] == out["id"], "a second ask while one waits is the same filing"
    assert session.query(ExtensionCommand).count() == 1


def _rental_with_a_crossing(session, reservation: str, ended_days_ago: int) -> Trip:
    """A rental whose one crossing, the newest on record, was during it."""
    car = session.query(Vehicle).first()
    if car is None:
        car = Vehicle(nickname="Jolene", make="Toyota", model="Corolla", year=2025)
        session.add(car)
        session.flush()
    ends = NOW - timedelta(days=ended_days_ago)
    trip = Trip(vehicle_id=car.id, turo_trip_id=reservation, guest_name="Eve",
                starts_at=ends - timedelta(days=2), ends_at=ends,
                state=TripState.completed, source=TripSource.extension)
    session.add(trip)
    session.flush()
    session.add(Toll(fingerprint=f"t{reservation}", occurred_at=ends - timedelta(hours=3),
                     plaza="RKB", amount_cents=911, transponder_id="99900000111",
                     vehicle_id=car.id, trip_id=trip.id))
    session.commit()
    return trip


@requires_db
def test_a_rental_whose_late_crossings_may_not_be_in_waits(api_client, token, session) -> None:
    recent = _rental_with_a_crossing(session, "2001", 2)
    waits = call(api_client, "file_toll_invoice", trip_id=str(recent.id))
    assert waits["isError"] and "post days late" in waits["content"][0]["text"]
    assert session.query(ExtensionCommand).count() == 0


@requires_db
def test_near_the_end_of_the_window_it_is_filed_with_what_there_is(
    api_client, token, session
) -> None:
    """Five days left and nothing newer than the trip: waiting would lose it."""
    closing = _rental_with_a_crossing(session, "2002", 85)
    assert data(api_client, "file_toll_invoice", trip_id=str(closing.id))["state"] == "queued"


@requires_db
def test_the_wait_before_filing_is_the_configured_one(
    api_client, token, session, monkeypatch
) -> None:
    """The newest crossing on record is two days past the rental's end: not
    settled at a three-day wait, settled at a two-day one."""
    recent = _rental_with_a_crossing(session, "2003", 4)
    session.add(Toll(fingerprint="newer", occurred_at=recent.ends_at + timedelta(days=2),
                     plaza="VNB", amount_cents=100, transponder_id="99900000999"))
    session.commit()

    monkeypatch.setenv("TOLL_SETTLED_AFTER_DAYS", "3")
    waits = call(api_client, "file_toll_invoice", trip_id=str(recent.id))
    assert waits["isError"]
    assert (recent.ends_at + timedelta(days=3)).date().isoformat() in waits["content"][0]["text"]

    monkeypatch.setenv("TOLL_SETTLED_AFTER_DAYS", "2")
    assert data(api_client, "file_toll_invoice", trip_id=str(recent.id))["state"] == "queued"


@requires_db
def test_the_posting_lag_is_measured_from_what_is_on_file(
    api_client, token, session, monkeypatch
) -> None:
    monkeypatch.setenv("TOLL_SETTLED_AFTER_DAYS", "3")
    trip = _rental_with_a_crossing(session, "2004", 20)
    on_trip = session.query(Toll).filter(Toll.trip_id == trip.id).one()
    on_trip.posted_at = trip.ends_at + timedelta(days=6)
    on_trip.agency = "MTAB&T"
    session.add(Toll(fingerprint="quick", occurred_at=NOW - timedelta(days=10), plaza="VNB",
                     amount_cents=100, transponder_id="99900000999", agency="MTAB&T",
                     posted_at=NOW - timedelta(days=9)))
    session.add(Toll(fingerprint="undated", occurred_at=NOW - timedelta(days=10), plaza="VNB",
                     amount_cents=100, transponder_id="99900000999"))
    session.add(Toll(fingerprint="ancient", occurred_at=NOW - timedelta(days=400), plaza="VNB",
                     amount_cents=100, transponder_id="99900000999",
                     posted_at=NOW - timedelta(days=300)))
    session.commit()

    out = data(api_client, "toll_posting_lag")
    assert out["crossings"] == 3 and out["without_posting_date"] == 1
    assert out["lag_days"]["count"] == 2 and out["lag_days"]["max"] >= 6
    assert set(out["by_agency"]) == {"MTAB&T"}
    assert out["settled_after_days"] == 3
    assert out["late"] == {"after_days": 3, "crossings": 1, "amount_cents": 911, "rentals": 1}
    assert data(api_client, "toll_posting_lag", late_after_days=6)["late"]["crossings"] == 0
    assert data(api_client, "toll_posting_lag", days=500)["crossings"] == 4
    bad = call(api_client, "toll_posting_lag", days=0)
    assert bad["isError"] and "days" in bad["content"][0]["text"]
    assert call(api_client, "toll_posting_lag", late_after_days=-1)["isError"]


@requires_db
def test_a_rental_the_ledger_would_not_file_is_refused(api_client, token, fleet, session) -> None:
    closed = call(api_client, "file_toll_invoice", trip_id=str(fleet["old"].id))
    assert closed["isError"] and "would not file" in closed["content"][0]["text"]
    assert session.query(ExtensionCommand).count() == 0


@requires_db
def test_filing_settles_a_proposal_for_the_same_rental(api_client, token, fleet) -> None:
    data(api_client, "propose_filing", trip_id=str(fleet["soon"].id))
    data(api_client, "file_toll_invoice", trip_id=str(fleet["soon"].id))
    assert data(api_client, "filing_proposals", state="proposed")["proposals"] == []


# ---------------------------------------------------------------------------
# Off-platform rentals
# ---------------------------------------------------------------------------

# 2pm to 6pm in New York on a Sunday in October (EDT, UTC-4), and a crossing
# at 3:30pm local during it.
LOCAL_START, LOCAL_END = "2026-10-04 14:00", "2026-10-04 18:00"
DURING = datetime(2026, 10, 4, 19, 30, tzinfo=UTC)


def _loose_crossing(session, car: Vehicle, cents: int = 690, key: str = "wa1") -> Toll:
    """A crossing on the car with no rental to bill it to."""
    toll = Toll(fingerprint=key, occurred_at=DURING, plaza="GWB", amount_cents=cents,
                transponder_id="99900000111", vehicle_id=car.id)
    session.add(toll)
    session.commit()
    return toll


def _when_out(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


@requires_db
def test_an_off_platform_rental_is_recorded_and_its_crossings_attach(
    api_client, token, fleet, session
) -> None:
    car = session.query(Vehicle).one()
    toll = _loose_crossing(session, car)
    out = data(api_client, "add_rental", vehicle="jolene", guest_name="Walt",
               starts_at=LOCAL_START, ends_at=LOCAL_END, earnings_cents=15000)
    trip = out["trip"]
    assert trip["source"] == "manual" and trip["guest_name"] == "Walt"
    assert trip["vehicle_nickname"] == "Jolene" and trip["earnings_cents"] == 15000
    # A time without a zone is New York's, not UTC.
    assert _when_out(trip["starts_at"]) == datetime(2026, 10, 4, 18, 0, tzinfo=UTC)
    assert _when_out(trip["ends_at"]) == datetime(2026, 10, 4, 22, 0, tzinfo=UTC)
    assert trip["toll_count"] == 1 and trip["tolls_cents"] == 690
    assert out["tolls_matched"] == 1 and "as_of" in out
    session.refresh(toll)
    assert str(toll.trip_id) == trip["id"]
    found = data(api_client, "find_trips", query="walt")["trips"]
    assert [t["id"] for t in found] == [trip["id"]]

    # An offset is taken as given.
    other = data(api_client, "add_rental", vehicle="Jolene",
                 starts_at="2026-10-10T09:00:00-04:00", ends_at="2026-10-10T17:00:00Z")
    assert _when_out(other["trip"]["starts_at"]) == datetime(2026, 10, 10, 13, tzinfo=UTC)
    assert other["trip"]["toll_count"] == 0 and other["trip"]["tolls_cents"] == 0


@requires_db
def test_a_rental_that_cannot_be_recorded_says_why(api_client, token, fleet, session) -> None:
    before = session.query(Trip).count()
    nobody = call(api_client, "add_rental", vehicle="Herbie", starts_at=LOCAL_START,
                  ends_at=LOCAL_END)
    assert nobody["isError"] and "Jolene" in nobody["content"][0]["text"], "names the cars"
    backwards = call(api_client, "add_rental", vehicle="Jolene", starts_at=LOCAL_END,
                     ends_at=LOCAL_START)
    assert backwards["isError"] and "end after it starts" in backwards["content"][0]["text"]
    garbled = call(api_client, "add_rental", vehicle="Jolene", starts_at="Sunday afternoon",
                   ends_at=LOCAL_END)
    assert garbled["isError"] and "New York local" in garbled["content"][0]["text"]
    negative = call(api_client, "add_rental", vehicle="Jolene", starts_at=LOCAL_START,
                    ends_at=LOCAL_END, earnings_cents=-5)
    assert negative["isError"] and "cents" in negative["content"][0]["text"]
    assert session.query(Trip).count() == before


@requires_db
def test_a_removed_rental_reports_enough_to_put_it_back(
    api_client, token, fleet, session
) -> None:
    car = session.query(Vehicle).one()
    toll = _loose_crossing(session, car)
    added = data(api_client, "add_rental", vehicle="Jolene", guest_name="Walt",
                 starts_at=LOCAL_START, ends_at=LOCAL_END, earnings_cents=15000)["trip"]

    out = data(api_client, "remove_rental", trip_id=added["id"])
    assert out["removed"]["trip_id"] == added["id"] and out["removed"]["tolls_cents"] == 690
    assert out["tolls_released"] == 1
    assert out["re_add"] == {"vehicle": "Jolene", "guest_name": "Walt",
                             "starts_at": out["re_add"]["starts_at"],
                             "ends_at": out["re_add"]["ends_at"], "earnings_cents": 15000}
    assert session.get(Trip, uuid.UUID(added["id"])) is None
    session.refresh(toll)
    assert toll.trip_id is None, "the crossing is kept, with nobody to bill"

    again = data(api_client, "add_rental", **out["re_add"])["trip"]
    assert again["id"] != added["id"]
    # The same moments, whichever offset each is written with.
    assert (_when_out(again["starts_at"]), _when_out(again["ends_at"])) == (
        _when_out(added["starts_at"]), _when_out(added["ends_at"]))
    assert again["toll_count"] == 1 and again["tolls_cents"] == 690

    gone = call(api_client, "remove_rental", trip_id=added["id"])
    assert gone["isError"] and "no rental" in gone["content"][0]["text"]


@requires_db
def test_a_turo_rental_is_not_removed(api_client, token, fleet, session) -> None:
    turo = fleet["soon"]
    refused = call(api_client, "remove_rental", trip_id=str(turo.id))
    assert refused["isError"] is True
    assert "Turo rental" in refused["content"][0]["text"]
    session.expire_all()
    assert session.get(Trip, turo.id) is not None
    assert session.query(Toll).filter(Toll.trip_id == turo.id).count() == 1


@requires_db
def test_an_off_platform_rentals_tolls_are_marked_paid_back_and_back(
    api_client, token, fleet, session
) -> None:
    car = session.query(Vehicle).one()
    toll = _loose_crossing(session, car)
    trip_id = data(api_client, "add_rental", vehicle="Jolene", guest_name="Walt",
                   starts_at=LOCAL_START, ends_at=LOCAL_END)["trip"]["id"]

    out = data(api_client, "mark_tolls_recovered", trip_id=trip_id)
    assert out["recovered"] is True and out["off_platform"] is True
    assert out["trip_id"] == trip_id and out["tolls_cents"] == 690
    session.refresh(toll)
    assert toll.recovered_at is not None
    open_ = data(api_client, "tolls", trip_id=trip_id)["tolls"]
    assert open_ == [], "a recovered crossing is no longer open"

    back = data(api_client, "mark_tolls_recovered", trip_id=trip_id, undo=True)
    assert back["recovered"] is False
    session.refresh(toll)
    assert toll.recovered_at is None
    assert len(data(api_client, "tolls", trip_id=trip_id)["tolls"]) == 1

    empty = data(api_client, "add_rental", vehicle="Jolene", starts_at="2026-10-20 10:00",
                 ends_at="2026-10-20 12:00")["trip"]["id"]
    nothing = call(api_client, "mark_tolls_recovered", trip_id=empty)
    assert nothing["isError"] and "no crossings" in nothing["content"][0]["text"]


@requires_db
def test_a_turo_rentals_tolls_are_not_marked_recovered(
    api_client, token, fleet, session
) -> None:
    turo = fleet["soon"]
    refused = call(api_client, "mark_tolls_recovered", trip_id=str(turo.id))
    assert refused["isError"] and "Turo rental" in refused["content"][0]["text"]
    session.expire_all()
    assert all(t.recovered_at is None
               for t in session.query(Toll).filter(Toll.trip_id == turo.id))


# ---------------------------------------------------------------------------
# A rental's route
# ---------------------------------------------------------------------------

@requires_db
def test_a_route_is_summarised_per_drive_and_points_only_on_request(
    api_client, token, fleet, monkeypatch
) -> None:
    from turonomics_api.ingest.trip_map import Drive, Route

    rental = fleet["later"]
    start = rental.starts_at + timedelta(hours=1)
    # Two drives: one Bouncie measured, one it did not, about 1.4 miles of
    # track north along a meridian (0.01 degree of latitude is 0.69 miles).
    measured = Drive(starts_at=start, ends_at=start + timedelta(minutes=40),
                     points=[(40.70, -73.99), (40.75, -73.98), (40.80, -73.97)],
                     distance_mi=12.34)
    traced = Drive(starts_at=start + timedelta(hours=5), ends_at=start + timedelta(hours=6),
                   points=[(40.80, -73.97), (40.81, -73.97), (40.82, -73.97)])
    route = Route(drives=[measured, traced], source="bouncie")
    monkeypatch.setattr("turonomics_api.routers.trips.trip_route", lambda *_a, **_k: route)

    out = data(api_client, "trip_route", trip_id=str(rental.id))
    assert out["route_source"] == "bouncie" and out["drive_count"] == 2
    first, second = out["drives"]
    assert first["start"] == [40.7, -73.99] and first["end"] == [40.8, -73.97]
    assert first["point_count"] == 3
    assert first["miles"] == 12.3 and first["miles_from"] == "bouncie"
    assert second["miles"] == 1.4 and second["miles_from"] == "points"
    assert _when_out(first["starts_at"]) == start
    assert out["miles"] == 13.7
    assert "points" not in first and "points" not in second
    assert len(out["tolls"]) == 2, "Bo's two crossings, on the route"

    raw = data(api_client, "trip_route", trip_id=str(rental.id), include_points=True)
    assert raw["drives"][1]["points"] == [[40.8, -73.97], [40.81, -73.97], [40.82, -73.97]]

    missing = call(api_client, "trip_route", trip_id=str(uuid.uuid4()))
    assert missing["isError"] and "no rental" in missing["content"][0]["text"]
