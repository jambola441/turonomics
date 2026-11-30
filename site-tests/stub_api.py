"""The API with nothing behind it, for rendering the site in CI.

Both pages are static files against a separate service, so the only way to
exercise them without deploying is to serve a believable payload. The shapes
here follow the real ``/api/fleet`` and ``/api/tolls`` responses; the values
are invented.

Deliberately includes the states that are easy to get wrong and impossible to
notice in a screenshot of the happy path: a car on a trip, a car whose parking
side is unconfirmed, tasks with and without deadlines, a multi-paragraph guest
note, and a vehicle with no tracker at all.
"""

from __future__ import annotations

import datetime as dt
import json
from http.server import BaseHTTPRequestHandler, HTTPServer

NOW = dt.datetime.now(dt.UTC)


def _iso(**delta: float) -> str:
    return (NOW + dt.timedelta(**delta)).isoformat()


VEHICLE_ID = "74cc645f-de1a-4c12-bd9e-33a396708f82"

FLEET = {
    "as_of": NOW.isoformat(),
    "untracked_count": 1,
    "fleet_timezone": "America/New_York",
    "map_tiles": {
        "url": "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
        "attribution": "&copy; OpenStreetMap contributors",
        "invert": False,
        "max_zoom": 19,
    },
    "vehicles": [
        {
            "id": VEHICLE_ID,
            "nickname": "Jolene",
            "make": "Toyota",
            "model": "Corolla",
            "year": 2025,
            "plate": "LWH4685",
            "has_tracker": True,
            "position": {"lat": 40.6779, "lon": -73.9700, "heading": 287.0,
                         "reported_at": _iso(minutes=-12)},
            "fuel_percent": 38.0,
            "odometer_miles": 24252.1,
            "battery_status": "normal",
            "on_trip_with": None,
            "trip_ends_at": None,
            "parking": {
                "session_id": "498b56d0-635c-4e18-9dc1-aa8a397d8da7",
                "since": _iso(hours=-3), "confirmed": True, "confirmed_side": "north",
                "street_name": "PROSPECT PLACE", "must_move_by": _iso(hours=2),
                "guess_from_memory": False, "times_confirmed": 1, "options": [],
            },
            "open_task_count": 2,
            "tasks": [
                {"id": "11111111-1111-1111-1111-111111111111", "kind": "asp_move",
                 "title": "Move Jolene", "detail": "street cleaning 8:30am-10am",
                 "due_by": _iso(hours=2), "location_label": "Prospect Place — north side"},
                {"id": "22222222-2222-2222-2222-222222222222", "kind": "fuel",
                 "title": "Top up the tank", "detail": "38% left",
                 "due_by": None, "location_label": None,
                 "assignee": "Sam", "by_hand": True},
            ],
            "guest_notes": [
                {"received_at": _iso(minutes=-18), "guest_name": "Cambria",
                 "body": "195 prospect place\n\nNote: keys in the lockbox."},
            ],
        },
        {
            "id": "0652acd1-25f8-454f-8a94-b7cbffa27179",
            "nickname": "Jimmy", "make": "Toyota", "model": "4-Runner", "year": 2023,
            "plate": "LEH9892", "has_tracker": True,
            "position": {"lat": 42.0511, "lon": -74.0331, "heading": None,
                         "reported_at": _iso(hours=-5)},
            "fuel_percent": 65.5, "odometer_miles": 46978.3, "battery_status": "normal",
            "on_trip_with": "Michael", "trip_ends_at": _iso(hours=6),
            "parking": None, "open_task_count": 0, "tasks": [], "guest_notes": [],
        },
        {
            "id": "10a6ccef-5972-4bc0-8b73-b91a109ebd33",
            "nickname": "Jerry", "make": "Toyota", "model": "Corolla", "year": 2025,
            "plate": None, "has_tracker": False,
            "position": None, "fuel_percent": None, "odometer_miles": None,
            "battery_status": None, "on_trip_with": None, "trip_ends_at": None,
            "parking": {
                "session_id": "aaaa0000-0000-0000-0000-00000000aaaa",
                "since": _iso(hours=-1), "confirmed": False, "confirmed_side": None,
                "street_name": None, "must_move_by": None,
                "guess_from_memory": False, "times_confirmed": 0,
                "options": [
                    {"id": "bbbb0000-0000-0000-0000-00000000bbbb",
                     "street_name": "BERGEN STREET", "side": "north",
                     "distance_m": 4.2, "is_guess": True, "from_memory": False},
                    {"id": "cccc0000-0000-0000-0000-00000000cccc",
                     "street_name": "BERGEN STREET", "side": "south",
                     "distance_m": 6.8, "is_guess": False, "from_memory": False},
                ],
            },
            "open_task_count": 0, "tasks": [], "guest_notes": [],
        },
    ],
}

SPOTS = {
    "vehicle": "Jolene",
    "on_trip_until": None,
    "horizon": {"from": NOW.isoformat(), "until": _iso(days=3),
                "reason": "the next pickup"},
    "measured_from": "where it is parked now",
    "radius_m": 400,
    "staying_put": {"segment_side_id": "aaaaaaaa-0000-0000-0000-000000000000",
                    "street": "PROSPECT PLACE", "side": "north", "between": None,
                    "distance_m": 3, "moves_needed": 2, "first_move_by": _iso(hours=2),
                    "next_cleaning": {"starts_at": _iso(hours=2), "ends_at": _iso(hours=3)},
                    "cleaning_now": False},
    "options": [
        {"segment_side_id": "aaaaaaaa-0000-0000-0000-000000000001",
         "street": "ST MARKS AVENUE", "side": "south", "between": "6 AVENUE to 7 AVENUE",
         "distance_m": 212, "moves_needed": 0, "first_move_by": None,
         "next_cleaning": {"starts_at": _iso(days=4), "ends_at": _iso(days=4, hours=1)},
         "cleaning_now": False},
        {"segment_side_id": "aaaaaaaa-0000-0000-0000-000000000002",
         "street": "LINCOLN PLACE", "side": "north", "between": "8 AVENUE to 7 AVENUE",
         "distance_m": 391, "moves_needed": 1, "first_move_by": _iso(days=2),
         "next_cleaning": {"starts_at": _iso(days=2), "ends_at": _iso(days=2, hours=1)},
         "cleaning_now": False},
        # Same street, same side, one metre apart — a separate block, not a
        # duplicate. NYC splits a street into a segment per block and the only
        # thing telling these apart is the cross streets.
        {"segment_side_id": "aaaaaaaa-0000-0000-0000-000000000003",
         "street": "LINCOLN PLACE", "side": "north", "between": "PLAZA STREET to 8 AVENUE",
         "distance_m": 392, "moves_needed": 1, "first_move_by": _iso(days=2),
         "next_cleaning": {"starts_at": _iso(days=2), "ends_at": _iso(days=2, hours=1)},
         "cleaning_now": False},
    ],
    "more": 0,
}


# A transponder number that belongs to nothing. Written to look nothing like a
# real one on purpose: an earlier fixture in this repo was committed as a "real
# world example", and a later session read its tag number back out as fleet
# data. A fixture should be impossible to mistake for the thing it stands in
# for.
STUB_TAG_A = "99900000001"
STUB_TAG_B = "99900000002"
STUB_TAG_C = "99900000003"


# The visit plan, in the shape ``visit_inputs.visit_plan`` returns. One visit
# with a window and two cars, one already late, a car left out because nobody
# confirmed its side, and a task that cannot be done in time: every branch the
# panel words differently.
VISITS = {
    "visits": [
        {"window": {"earliest_start": _iso(minutes=-1), "latest_start": _iso(minutes=-1)},
         "late": True, "assignee": None, "cars": ["Jolene"],
         "tasks": [{"task_id": "11111111-1111-1111-1111-111111111111", "vehicle": "Jolene",
                    "kind": "asp_move", "title": "Move Jolene", "due_by": _iso(minutes=10),
                    "not_before": _iso(minutes=-1), "minutes": 20, "assignee": None,
                    "late": True}],
         "minutes": {"tasks": 20, "between_cars": 0, "travel": 30, "total": 50},
         "cost_cents": 2500},
        {"window": {"earliest_start": _iso(hours=6), "latest_start": _iso(hours=20)},
         "late": False, "assignee": "Sam", "cars": ["Jimmy", "Jolene"],
         "tasks": [{"task_id": "22222222-2222-2222-2222-222222222222", "vehicle": "Jolene",
                    "kind": "fuel", "title": "Top up the tank", "due_by": _iso(hours=21),
                    "not_before": _iso(minutes=-1), "minutes": 20, "assignee": "Sam",
                    "late": False},
                   {"task_id": "33333333-3333-3333-3333-333333333333", "vehicle": "Jimmy",
                    "kind": "clean", "title": "Clean Jimmy", "due_by": None,
                    "not_before": _iso(hours=6), "minutes": 45, "assignee": "Sam",
                    "late": False}],
         "minutes": {"tasks": 65, "between_cars": 5, "travel": 30, "total": 100},
         "cost_cents": 5000},
    ],
    "totals": {"visits": 2, "minutes": 150, "cost_cents": 7500},
    "baseline": {"visits": 3, "minutes": 175, "cost_cents": 8750,
                 "what": "the same tasks with a visit each"},
    "saving": {"visits": 1, "minutes": 25, "cost_cents": 1250},
    "blocked": [{"task_id": "44444444-4444-4444-4444-444444444444", "vehicle": "Jimmy",
                 "kind": "maintenance", "title": "Wipers", "due_by": _iso(hours=3),
                 "assignee": None,
                 "why": "the car is out with a guest until after this is due"}],
    "needs_confirming": [{"vehicle": "Jade", "session_id": "55555555-5555-5555-5555-555555555555",
                          "parked_since": _iso(hours=-2), "why": "not confirmed"}],
    "not_covered": [],
    "fleet_timezone": "America/New_York",
}


def _toll(**over: object) -> dict:
    row = {
        "id": "dddd0000-0000-0000-0000-000000000000",
        "occurred_at": _iso(days=-3),
        "plaza": "RKB",
        "amount_cents": 911,
        "transponder_id": None,
        "license_plate": None,
        "vehicle_nickname": None,
        "guest_name": None,
        "trip_id": None,
        "recovered_at": None,
        "outside_label": None,
        "near_guest": None,
        "near_gap_seconds": None,
        "near_relation": None,
        "near_trip_id": None,
        "overrun_seconds": None,
    }
    row.update(over)
    return row


# Every case the page renders differently, because the happy path is the one
# case that cannot go unnoticed:
#   - billed to a guest
#   - charged to one of ours with nobody in it
#   - a tag nobody has bound (two, so the plural wording and the env-var line
#     both get exercised)
#   - a plate from outside the fleet
#   - one already billed back, so the tick's undo path is reachable
# The amounts are chosen to break float money: 201 cents is the $2.01 that
# int(2.01 * 100) turns into 200, and 123456 needs a thousands separator.
TOLLS = [
    _toll(id="dddd0000-0000-0000-0000-00000000001a", plaza="CRZ", amount_cents=900,
          license_plate="LEH9892", vehicle_nickname="Jimmy", guest_name="Michael",
          trip_id="eeee0000-0000-0000-0000-00000000000a"),
    _toll(id="dddd0000-0000-0000-0000-00000000002a", plaza="GWB", amount_cents=123456,
          license_plate="LWH4685", vehicle_nickname="Jolene"),
    _toll(id="dddd0000-0000-0000-0000-00000000003a", plaza="NYSTA 15 to 19",
          amount_cents=201, transponder_id=STUB_TAG_A),
    _toll(id="dddd0000-0000-0000-0000-0000000000aa", plaza="VNB", amount_cents=1263,
          license_plate="LEH9892", vehicle_nickname="Jimmy", guest_name="Priya",
          trip_id="eeee0000-0000-0000-0000-00000000000d", overrun_seconds=34 * 60),
    _toll(id="dddd0000-0000-0000-0000-00000000009a", plaza="TNB", amount_cents=688,
          license_plate="LWH4685", vehicle_nickname="Jolene",
          near_guest="Dylan", near_gap_seconds=20 * 60, near_relation="after",
          near_trip_id="eeee0000-0000-0000-0000-00000000000c"),
    _toll(id="dddd0000-0000-0000-0000-00000000004a", plaza="LNT", amount_cents=1700,
          transponder_id=STUB_TAG_A),
    _toll(id="dddd0000-0000-0000-0000-00000000005a", plaza="BER", amount_cents=217,
          transponder_id=STUB_TAG_B),
    _toll(id="dddd0000-0000-0000-0000-00000000006a", plaza="HBT", amount_cents=1700,
          license_plate="ABC1234"),
    # A crossing on the account that is not the fleet's — a family car. Real
    # money out, nobody's to repay, and no binding will fix it.
    _toll(id="dddd0000-0000-0000-0000-00000000008a", plaza="GSP", amount_cents=925,
          transponder_id=STUB_TAG_C, outside_label="Mum's car"),
    _toll(id="dddd0000-0000-0000-0000-00000000007a", plaza="WDG", amount_cents=150,
          license_plate="LZA7293", vehicle_nickname="Jerry", guest_name="Dana",
          trip_id="eeee0000-0000-0000-0000-00000000000b",
          recovered_at=_iso(days=-1)),
]


# The stub demands a token, because the page's behaviour when one is required
# is the part worth checking: it has to ask for it, keep it, and send it. Set to
# a list so the handler can record what actually arrived on the wire — a page
# that prompts and then forgets to send the header would otherwise look fine.
TOLLS_TOKEN = "letmein"
SEEN_AUTH: list[str] = []


TRIPS = [
    {"id": "eeee0000-0000-0000-0000-00000000000e", "vehicle_nickname": "Jolene",
     "guest_name": "Priya", "starts_at": _iso(days=-2), "ends_at": _iso(days=-1),
     "source": "manual", "earnings_cents": 18000, "toll_count": 3},
    # A rental that caught nothing: usually a window typed slightly wrong, and
    # the page calls it out rather than leaving it to be noticed.
    {"id": "eeee0000-0000-0000-0000-00000000000f", "vehicle_nickname": "Bubba",
     "guest_name": None, "starts_at": _iso(days=-9), "ends_at": _iso(days=-8),
     "source": "manual", "earnings_cents": None, "toll_count": 0},
]


# A Turo rental for the trips page, beside the typed-in ones above. Its id is
# the ledger fixture's first row, so the page can join the two as the real one
# does.
TURO_TRIP = {"id": "11111111-1111-1111-1111-111111111111", "vehicle_nickname": "Jolene",
             "guest_name": "Alice", "starts_at": "2026-07-09T11:00:00Z",
             "ends_at": "2026-07-12T18:00:00Z", "source": "email",
             "turo_trip_id": "58626257", "state": "completed",
             "earnings_cents": None, "toll_count": 2,
             "distance_over_mi": 156, "distance_unbilled_cents": 5460,
             "tracker_miles": 845, "distance_disagrees": True}


def _trip_view(trip_id: str) -> dict | None:
    """`/api/trips/<id>/view`, for the Turo rental and the typed-in ones."""
    if trip_id == TURO_TRIP["id"]:
        ledger = next(r for r in _ledger_payload()["rows"]  # type: ignore[union-attr]
                      if r["trip_id"] == trip_id)
        return {
            "trip": TURO_TRIP, "turo_trip_id": "58626257", "plate": "LWH4685",
            "state": "completed",
            "reservation_url": "https://turo.com/us/en/reservation/58626257",
            "invoice_hub_url": "https://turo.com/us/en/reservation/58626257/invoice-hub",
            "ledger": ledger, "fileable": True, "held_because": None,
            "turo_synced_at": NOW.isoformat(),
            "turo_facts": [{"label": "Status", "value": "COMPLETED"},
                           {"label": "Trip price", "value": "$212.50"},
                           {"label": "Over the limit", "value": "156 mi"}],
            "turo_detail": {"statusCode": "COMPLETED", "protectionLevel": "PREMIUM"},
            "distance": {"included_mi": 600, "driven_mi": 756, "over_mi": 156,
                         "rate_cents": 35, "owed_cents": 5460, "invoiced_cents": 0,
                         "unbilled_cents": 5460, "tracker_mi": 845, "tracker_over_mi": 245,
                         "disagrees": True},
            "tolls": [
                {"id": "t1", "occurred_at": "2026-07-10T15:15:00Z", "plaza": "BWB",
                 "amount_cents": 679, "filed_at": NOW.isoformat(), "recovered_at": None},
                {"id": "t2", "occurred_at": "2026-07-12T13:10:00Z", "plaza": "VNB",
                 "amount_cents": 1100, "filed_at": None, "recovered_at": None},
            ],
            "invoices": [
                {"turo_invoice_id": "113672232", "state": "charged", "turo_status": "ACCEPTED",
                 "total_cents": 5000, "toll_cents": None,
                 "lines": [{"label": "Tickets", "value": "$50.00"}],
                 "first_seen_at": NOW.isoformat(), "charged_at": NOW.isoformat(),
                 "url": "https://turo.com/us/en/reservation/58626257/reimbursement/invoice"
                        "?invoiceId=113672232"},
            ],
            "commands": [],
            "photos": [
                {"step": "RENTER_CHECK_IN", "count": 12, "by": "GUEST",
                 "first": "2026-07-09T11:02:00Z", "last": "2026-07-09T11:09:00Z"},
                {"step": "RENTER_CHECK_OUT", "count": 9, "by": "GUEST",
                 "first": "2026-07-12T17:40:00Z", "last": "2026-07-12T17:44:00Z"},
            ],
            "messages": [
                {"role": "HOST", "name": "Host", "sent_at": "2026-07-09T09:00:00Z",
                 "text": "Welcome! Keys are in the box.", "images": 0},
                {"role": "GUEST", "name": "Alice", "sent_at": "2026-07-12T17:45:00Z",
                 "text": "Returned, thanks", "images": 2},
            ],
            "extras_synced_at": NOW.isoformat(),
            "receipt": {
                "earnings": [{"label": "Turo fees", "value": "-$21.25"},
                             {"label": "Total earned", "value": "$191.25"}],
                "reimbursements": [{"label": "Tolls were incurred", "value": "$17.79"},
                                   {"label": "Reimbursement total", "value": "$17.79"}],
                "total_earned": "$191.25",
                "synced_at": NOW.isoformat(),
            },
        }
    for trip in TRIPS:
        if trip["id"] == trip_id:
            return {
                "trip": trip, "turo_trip_id": None, "plate": None, "state": "completed",
                "reservation_url": None, "invoice_hub_url": None, "ledger": None,
                "fileable": False, "held_because": "off-platform — invoice the guest directly",
                "turo_synced_at": None, "turo_facts": [], "turo_detail": None,
                "tolls": [], "invoices": [], "commands": [],
            }
    return None


def _tolls_payload() -> dict:
    """Recomputed per request, so a tick changes what the next load reports.

    A stub that serves a constant cannot tell a page that re-renders from the
    response apart from one that re-renders from the tap, which is the bug the
    smoke test is there to catch.
    """
    # The real API leaves a labelled tag out of this list: it is not waiting
    # for a car, so asking for a binding every month would be noise.
    unknown = sorted(
        {t["transponder_id"] for t in TOLLS
         if t["vehicle_nickname"] is None and t["transponder_id"]
         and not t["outside_label"]}
    )
    return {
        "tolls": TOLLS,
        "total_cents": sum(t["amount_cents"] for t in TOLLS),
        "unrecovered_cents": sum(t["amount_cents"] for t in TOLLS if not t["recovered_at"]),
        "unattributed_cents": sum(
            t["amount_cents"] for t in TOLLS
            if not t["trip_id"] and not t["outside_label"]
        ),
        "outside_cents": sum(
            t["amount_cents"] for t in TOLLS
            if not t["trip_id"] and t["outside_label"]
        ),
        "unknown_tags": unknown,
        "token_required": True,
    }


# Invoices: one of each case the page groups differently, because the grouping
# is the whole point of the view — what to file this week, what can wait, what
# has to be invoiced directly, and what is already lost.
def _invoice(**over: object) -> dict:
    row = {
        "trip_id": "ffff0000-0000-0000-0000-000000000001",
        "guest_name": "Dylan",
        "vehicle_nickname": "Jolene",
        "starts_at": _iso(days=-40),
        "ends_at": _iso(days=-39),
        "off_platform": False,
        "turo_trip_id": "54958910",
        "total_cents": 1555,
        "lines": [
            {"toll_id": "dddd0000-0000-0000-0000-00000000001a", "occurred_at": _iso(days=-39),
             "plaza": "RKB", "amount_cents": 911, "overrun_seconds": None},
            {"toll_id": "dddd0000-0000-0000-0000-00000000002a", "occurred_at": _iso(days=-39),
             "plaza": "GWB", "amount_cents": 644, "overrun_seconds": 34 * 60},
        ],
        "file_by": _iso(days=51),
        "days_left": 51,
        "expired": False,
        "charged_cents": 0,
        "pending_cents": 0,
        "charged_but_different": False,
        "charged_tolls_cents": None,
        "charged_lines": [],
    }
    row.update(over)
    return row


INVOICES = [
    _invoice(trip_id="ffff0000-0000-0000-0000-000000000002", guest_name="Samuel",
             days_left=6, file_by=_iso(days=6), total_cents=1666),
    _invoice(),
    _invoice(trip_id="ffff0000-0000-0000-0000-000000000003", guest_name="Priya",
             off_platform=True, turo_trip_id=None, days_left=None, file_by=None,
             total_cents=2200),
    # Turo charged a different amount on this rental: cleaning or fuel rode on
    # the same invoice, so it cannot be ticked off automatically.
    _invoice(trip_id="ffff0000-0000-0000-0000-000000000005", guest_name="Katherine",
             days_left=30, file_by=_iso(days=30), total_cents=911,
             charged_cents=5555, charged_but_different=True,
             charged_tolls_cents=1555,
             charged_lines=["7 tolls $15.55", "22 mi additional distance $40.00"]),
    _invoice(trip_id="ffff0000-0000-0000-0000-000000000006", guest_name="AUSTIN",
             days_left=33, file_by=_iso(days=33), total_cents=4071, pending_cents=4071),
    # Turo charged this rental for something plainly not tolls. It is said as
    # that, not as a warning: the tolls are still owed and nothing is unclear.
    _invoice(trip_id="ffff0000-0000-0000-0000-000000000007", guest_name="Shashi",
             days_left=40, file_by=_iso(days=40), total_cents=2263,
             charged_cents=5000, charged_lines=["Tickets $50.00"]),
    _invoice(trip_id="ffff0000-0000-0000-0000-000000000004", guest_name="Brandon",
             days_left=-5, file_by=_iso(days=-5), expired=True, total_cents=1679),
]


# Commands queued from the invoices page for the extension. The stub plays the
# API's half only: it records what was queued and says an extension is
# listening, which is what the page shows and acts on.
COMMANDS: list[dict[str, object]] = []

# A message Claude drafted to the Turo rental's guest, waiting for a person.
DRAFTS: list[dict[str, object]] = [{
    "id": "dddd1111-0000-0000-0000-000000000001",
    "trip_id": "11111111-1111-1111-1111-111111111111", "guest_name": "Alice",
    "vehicle_nickname": "Jolene", "turo_trip_id": "58626257",
    "body": "Hi Alice, a toll from your trip is on its way as an invoice.",
    "state": "draft", "created_by": "mcp", "created_at": NOW.isoformat(),
    "updated_at": NOW.isoformat(), "approved_at": None, "sent_at": None, "result": None,
}]


# A filing Claude proposed through the MCP endpoint, waiting for File or Dismiss.
PROPOSALS: list[dict[str, object]] = [{
    "id": "eeee1111-0000-0000-0000-000000000001",
    "trip_id": "ffff0000-0000-0000-0000-000000000007", "guest_name": "Shashi",
    "vehicle_nickname": "Jolene", "turo_trip_id": "54958911", "amount_cents": 2263,
    "note": "forty days left and nothing asked yet", "state": "proposed", "created_by": "mcp",
    "created_at": NOW.isoformat(), "decided_at": None,
    "filing_state": None, "filing_result": None,
}]


def _commands_payload() -> dict[str, object]:
    return {
        "commands": list(reversed(COMMANDS)),
        "extension_seen_at": NOW.isoformat(),
        "extension_version": "1.10.0",
        "listening": True,
        "token_required": True,
    }


def _ledger_payload() -> dict[str, object]:
    """Both ledgers per rental, including rentals already dealt with.

    The settled row is the point of the fixture: the invoices list leaves it
    out, and a reader checking where the money went needs it or the columns do
    not add up.
    """
    rows = [
        {
            "trip_id": "11111111-1111-1111-1111-111111111111",
            "turo_trip_id": "58626257", "guest_name": "Alice",
            "vehicle_nickname": "Jolene",
            "starts_at": "2026-07-09T11:00:00Z", "ends_at": "2026-07-12T18:00:00Z",
            "days_left": 4,
            "tolls_cents": 1779, "unfiled_cents": 1100, "filed_cents": 679,
            "recovered_cents": 0, "asked_cents": 679, "charged_cents": 0,
            "turo_toll_line_cents": None,
            "turo_tolls_cents": 0, "turo_tickets_cents": 5000,
            "turo_distance_cents": 15600, "turo_other_cents": 0,
            "turo_unknown_cents": 777,
            "state": "partly billed",
            "note": "11.00 arrived after the first invoice",
            "distance_unbilled_cents": 5460,
        },
        {
            "trip_id": "22222222-2222-2222-2222-222222222222",
            "turo_trip_id": "58322522", "guest_name": "Marguerite",
            "vehicle_nickname": "Jerry",
            "starts_at": "2026-07-03T11:00:00Z", "ends_at": "2026-07-05T18:00:00Z",
            "days_left": -2,
            "tolls_cents": 979, "unfiled_cents": 0, "filed_cents": 0,
            "recovered_cents": 979, "asked_cents": 2500, "charged_cents": 2500,
            "turo_toll_line_cents": 2500,
            "state": "settled", "note": None,
        },
        {
            # Inside the window and on Turo, so only its state says there is
            # nothing to file: asked for already, waiting on the guest.
            "trip_id": "33333333-3333-3333-3333-333333333333",
            "turo_trip_id": "58468508", "guest_name": "Katherine",
            "vehicle_nickname": "Jerry",
            "starts_at": "2026-07-11T12:00:00Z", "ends_at": "2026-07-14T22:00:00Z",
            "days_left": 20,
            "tolls_cents": 0, "unfiled_cents": 0, "filed_cents": 0,
            "recovered_cents": 0, "asked_cents": 3974, "charged_cents": 0,
            "turo_toll_line_cents": 3974,
            "state": "awaiting payment", "note": None,
        },
        {
            "trip_id": "44444444-4444-4444-4444-444444444444",
            "turo_trip_id": "47336177", "guest_name": "Early",
            "vehicle_nickname": "Jolene",
            "starts_at": "2026-05-01T12:00:00Z", "ends_at": "2026-05-03T22:00:00Z",
            "days_left": -66,
            "tolls_cents": 0, "unfiled_cents": 0, "filed_cents": 0,
            "recovered_cents": 0, "asked_cents": 0, "charged_cents": 0,
            "turo_toll_line_cents": None,
            "state": "no statement yet",
            "note": "outside the imported statements (3 Jul 2026 – 4 Oct 2026)",
        },
    ]
    return {
        "statements_from": "2026-07-03T12:00:00Z",
        "statements_to": "2026-10-04T12:00:00Z",
        "rows": rows,
        "tolls_cents": 2758,
        "unfiled_cents": 1100,
        "filed_cents": 679,
        "recovered_cents": 979,
        "charged_cents": 2500,
        "collectable_cents": 1100,
        "awaiting_cents": 679,
        "lost_cents": 0,
        "distance_collectable_cents": 5460,
        "distance_lost_cents": 9333,
    }


def _invoices_payload() -> dict:
    return {
        "invoices": INVOICES,
        "window_days": 90,
        "billable_cents": sum(i["total_cents"] for i in INVOICES),
        "urgent_cents": sum(i["total_cents"] for i in INVOICES
                            if i["days_left"] is not None and 0 <= i["days_left"] <= 21),
        "expired_cents": sum(i["total_cents"] for i in INVOICES if i["expired"]),
        "off_platform_cents": sum(i["total_cents"] for i in INVOICES if i["off_platform"]),
        "needs_a_look_cents": sum(i["total_cents"] for i in INVOICES
                                  if i["charged_but_different"] and not i.get("checked_at")),
        "token_required": True,
    }


class Handler(BaseHTTPRequestHandler):
    def _send(self, payload: dict, status: int = 200) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self) -> None:
        # The page is on another origin, so a DELETE is preflighted. Naming the
        # methods matters: the real API allows GET, POST and DELETE, and a stub
        # that waved everything through would hide a missing one.
        body = b"{}"
        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path.startswith("/api/commands"):
            self._send(_commands_payload())
        elif self.path.startswith("/api/invoices/ledger"):
            if not self._authorized(record=False):
                return
            self._send(_ledger_payload())
        elif self.path.startswith("/api/invoices"):
            if not self._authorized(record=False):
                return
            self._send(_invoices_payload())
        elif self.path.startswith("/api/trips/") and self.path.endswith("/map"):
            if not self._authorized():
                return
            line = [[40.6782, -73.9655], [40.6400, -74.0100], [40.6066, -74.0447]]
            self._send({
                "starts_at": "2026-07-09T11:00:00Z", "ends_at": "2026-07-12T18:00:00Z",
                "drives": [{"starts_at": "2026-07-10T15:00:00Z",
                            "ends_at": "2026-07-10T15:40:00Z", "points": line}],
                "tolls": [
                    {"occurred_at": "2026-07-10T15:15:00Z", "plaza": "VNB", "amount_cents": 679,
                     "lat": 40.6022, "lon": -74.0628, "how": "plaza",
                     "name": "Verrazzano-Narrows Bridge (Staten Island)",
                     "source": "https://www.openstreetmap.org/node/5621353068",
                     "off_route_km": None},
                    {"occurred_at": "2026-07-10T15:30:00Z", "plaza": "24", "amount_cents": 400,
                     "lat": 42.6978, "lon": -73.8455, "how": "plaza",
                     "name": "Exit 24 Albany (I-90)", "source": None, "off_route_km": 213.4},
                    {"occurred_at": "2026-07-12T13:10:00Z", "plaza": "583", "amount_cents": 1100,
                     "lat": None, "lon": None, "how": None},
                ],
                "route_source": "bouncie", "note": None,
            })
        elif self.path.startswith("/api/filings"):
            if not self._authorized(record=False):
                return
            self._send({"proposals": [p for p in PROPOSALS if p["state"] == "proposed"]})
        elif self.path.startswith("/api/messages"):
            if not self._authorized(record=False):
                return
            self._send({"drafts": DRAFTS})
        elif self.path.startswith("/api/trips/") and self.path.endswith("/view"):
            # Behind the token, as the real one is: Turo's detail names the
            # guest and the pickup address.
            if not self._authorized():
                return
            view = _trip_view(self.path.split("/")[3])
            if view is None:
                self._send({"detail": "no such rental"}, status=404)
            else:
                self._send(view)
        elif self.path.startswith("/api/trips"):
            # The list names guests: behind the token, as the real one is.
            if not self._authorized(record=False):
                return
            everything = "manual_only=false" in self.path
            self._send({"trips": ([TURO_TRIP] if everything else []) + TRIPS})
        elif self.path.startswith("/seen-auth"):
            self._send({"seen": SEEN_AUTH})
        elif self.path.startswith("/api/tolls"):
            # Behind the token, as the real one is: rows carry transponders.
            # Not counted with the writes, which the smoke test tallies.
            if not self._authorized(record=False):
                return
            self._send(_tolls_payload())
        elif self.path.startswith("/api/visits"):
            if not self._authorized(record=False):
                return
            self._send(VISITS)
        elif "/parking-advice" in self.path:
            if not self._authorized(record=False):
                return
            self._send(SPOTS)
        else:
            # Where every car is: behind the token, as the real one is.
            if not self._authorized(record=False):
                return
            self._send(FLEET)

    def _authorized(self, record: bool = True) -> bool:
        supplied = (self.headers.get("Authorization") or "").removeprefix("Bearer ").strip()
        if record:
            SEEN_AUTH.append(supplied)
        if supplied == TOLLS_TOKEN:
            return True
        body = b'{"detail":"bad or missing token"}'
        self.send_response(401)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        return False

    def do_POST(self) -> None:
        path, _, query = self.path.partition("?")
        if (path.startswith("/api/tolls") or path.startswith("/api/trips")
                or path.startswith("/api/invoices") or path.startswith("/api/messages")
                or path.startswith("/api/commands") or path.startswith("/api/filings")
                ) and not self._authorized():
            return
        # The fleet page's writes: behind the token, not counted with the rest.
        if (path.startswith("/api/tasks") or path.startswith("/api/parking")) \
                and not self._authorized(record=False):
            return
        if path == "/api/commands":
            body = json.loads(self._read_body() or b"{}")
            guest = None
            for row in _ledger_payload()["rows"]:  # type: ignore[union-attr]
                if row["trip_id"] == body.get("trip_id"):
                    guest = row["guest_name"]
            command = {
                "id": f"cmd-{len(COMMANDS) + 1}", "kind": body.get("kind"),
                "trip_id": body.get("trip_id"), "turo_trip_id": None,
                "guest_name": guest, "state": "queued",
                "requested_at": NOW.isoformat(), "claimed_at": None,
                "finished_at": None, "result": None,
            }
            COMMANDS.append(command)
            self._send(command)
            return
        if path.startswith("/api/filings/") and path.endswith("/dismiss"):
            for proposal in PROPOSALS:
                if proposal["id"] == path.split("/")[3]:
                    proposal["state"] = "dismissed"
                    self._send(proposal)
                    return
            self._send({"detail": "no such proposal"}, status=404)
            return
        if path.startswith("/api/messages"):
            body = json.loads(self._read_body() or b"{}")
            parts = path.split("/")
            if path == "/api/messages":
                draft = {**DRAFTS[0], "id": f"dddd1111-0000-0000-0000-{len(DRAFTS) + 1:012d}",
                         "trip_id": body["trip_id"], "body": body["body"].strip(),
                         "created_by": "site", "state": "draft"}
                DRAFTS.insert(0, draft)
                self._send(draft)
                return
            for draft in DRAFTS:
                if draft["id"] == parts[3]:
                    if parts[4] == "edit":
                        draft["body"] = body["body"].strip()
                    elif parts[4] == "discard":
                        draft["state"] = "discarded"
                    elif parts[4] == "send":
                        draft["state"] = "approved"
                    self._send(draft)
                    return
            self._send({"detail": "no such draft"}, status=404)
            return
        if path.startswith("/api/invoices/") and path.endswith("/checked"):
            trip_id = path.split("/")[-2]
            undo = "undo=true" in query
            for invoice in INVOICES:
                if invoice["trip_id"] == trip_id:
                    invoice["checked_at"] = None if undo else NOW.isoformat()
                    self._send({"trip_id": trip_id, "checked_at": invoice["checked_at"],
                                "checked_cents": invoice["charged_cents"]})
                    return
            self._send({})
            return
        if path.startswith("/api/invoices/") and path.endswith("/recovered"):
            trip_id = path.split("/")[-2]
            for index, invoice in enumerate(INVOICES):
                if invoice["trip_id"] == trip_id:
                    self._send(INVOICES.pop(index))
                    return
            self._send({})
            return
        if path.endswith("/recovered"):
            toll_id = path.split("/")[-2]
            undo = "undo=true" in query
            for toll in TOLLS:
                if toll["id"] == toll_id:
                    toll["recovered_at"] = None if undo else NOW.isoformat()
                    self._send(toll)
                    return
            self._send({})
        elif path == "/api/tolls/import":
            # Nothing is parsed: the upload path under test is the page's, and
            # the parser has its own tests against real statement rows.
            self._read_body()
            self._send({"rows": 9, "imported": 7, "already_known": 2,
                        "matched": 4, "unmatched": 3, "unknown_tags": [STUB_TAG_A, STUB_TAG_B]})
        elif path == "/api/trips":
            self._read_body()
            self._send({"trip": TRIPS[0], "tolls_matched": 2})
        elif path == "/api/tolls/rematch":
            self._send({"rows": 3, "imported": 0, "already_known": 0,
                        "matched": 0, "unmatched": 3, "unknown_tags": []})
        else:
            self._send(FLEET["vehicles"][0])

    def do_DELETE(self) -> None:
        path, _, _query = self.path.partition("?")
        if (path.startswith("/api/tolls") or path.startswith("/api/trips")) \
                and not self._authorized():
            return
        if path.startswith("/api/trips/"):
            trip_id = path.rsplit("/", 1)[-1]
            for index, trip in enumerate(TRIPS):
                if trip["id"] == trip_id:
                    TRIPS.pop(index)
                    self._send({"deleted": 1, "tolls_released": trip["toll_count"]})
                    return
            self._send({"deleted": 0, "tolls_released": 0})
            return
        toll_id = path.rsplit("/", 1)[-1]
        for index, toll in enumerate(TOLLS):
            if toll["id"] == toll_id:
                TOLLS.pop(index)
                self._send({"deleted": 1})
                return
        self._send({"deleted": 0})

    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    def log_message(self, *args: object) -> None:
        pass


if __name__ == "__main__":
    HTTPServer(("127.0.0.1", 8910), Handler).serve_forever()
