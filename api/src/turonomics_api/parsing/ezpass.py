"""
Parser for NY EZPass toll transaction CSV exports.

The NY EZPass account activity CSV (downloaded from myezpass.com →
Account Activity → Download) has the following columns:

    Lane Txn ID  — transaction identifier (not used for matching)
    Tag/Plate #  — EITHER a transponder tag number OR a license plate:
                     numeric string (after stripping whitespace) → transponder
                     alphanumeric with state prefix (e.g. "NY LZA7293") → plate
    Agency       — toll authority (NYSTA, MTAB&T, GSP, PANYNJ, CBDTP, …)
    Entry Plaza  — entry point (may be empty for barrier-free plazas)
    Exit Plaza   — exit/transaction point; "PAYMENT" indicates a credit row
    Class        — vehicle class code (ignored)
    Date         — MM/DD/YYYY
    Exit Time    — HH:MM:SS AM/PM
    Amount       — dollar amount; NEGATIVE values are toll charges,
                   POSITIVE values are account payments/credits (skip these)

Tag numbers in the examples below, and in ``examples/ezpass``, start 999 and
are invented. A real one is account-identifying and this repository is
public; the fleet's own tags live in the ``EZPASS_TAGS`` environment
variable on the API service and nowhere in the source.

Example row (transponder tag):
    "33232151931"," 99900000111","NYSTA","15","19","2L","12/29/2025","05:13:32 PM","$-2.86"

Example row (license plate):
    "33237138399","NY LZA7293","MTAB&T","","RKB","31","12/31/2025","03:10:36 PM","$-9.11"

Example payment row (skip):
    ""," ","","","PAYMENT","","12/29/2025","","$25.00"
"""

import csv
import io
import re
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from turonomics_api.models import EZPassToll
from turonomics_api.settings import fleet_timezone

# ---------------------------------------------------------------------------
# Column name → canonical key mapping (lowercase, spaces→underscores)
# ---------------------------------------------------------------------------
_COL_MAP: dict[str, list[str]] = {
    "date":        ["date"],
    "time":        ["exit_time", "time", "transaction_time"],
    "exit_plaza":  ["exit_plaza", "exit_point", "plaza"],
    "entry_plaza": ["entry_plaza", "entry_point"],
    "agency":      ["agency", "authority"],
    "tag_plate":   ["tag/plate_#", "tag/plate", "tag_plate_#", "tag_plate",
                    "tag_plate_number", "transponder/plate"],
    "amount":      ["amount", "debit", "charge", "fee"],
    # Optional: EZPass's own id for the crossing. Not used for matching — the
    # docstring above is right about that — but it is the only natural key the
    # CSV offers, so importing a statement twice can be made to count a toll
    # once. Absent from some exports, hence not in `required` below.
    "txn_id":      ["lane_txn_id", "txn_id", "transaction_id", "lane_transaction_id"],
    # Optional: when E-ZPass posted the crossing to the account. Not in the
    # site's download; the extension adds it from the transaction list (from
    # 1.24.0), to measure how late crossings post. Files without it — older
    # reads, the download, a manual upload — parse as before.
    "posted":      ["posted_date", "posting_date", "post_date", "posted", "posted_at",
                    "date_posted"],
}

_PAYMENT_MARKERS = {"payment", "pay", "credit", "replenishment"}


def _resolve_headers(raw_headers: list[str]) -> dict[str, str]:
    normalized = {re.sub(r"\s+", "_", h.strip().lower()): h for h in raw_headers}
    resolved: dict[str, str] = {}
    for canonical, aliases in _COL_MAP.items():
        for alias in aliases:
            if alias in normalized:
                resolved[canonical] = normalized[alias]
                break
    return resolved


def _parse_amount(value: str) -> float:
    """Strip currency symbols, return absolute value. Returns 0.0 for unparseable."""
    cleaned = re.sub(r"[^\d.\-]", "", value.strip())
    if not cleaned or cleaned == "-":
        return 0.0
    return float(cleaned)  # preserves sign; caller checks sign


# The one format whose text states its own zone. Everything else an EZPass
# statement prints is local wall-clock with nothing to say so.
_UTC_FORMATS = frozenset({"%Y-%m-%dT%H:%M:%SZ"})


def _parse_datetime(date_str: str, time_str: str = "", tz: ZoneInfo | None = None) -> datetime:
    """Parse the date and time an EZPass row carries, in any shape seen so far.

    The download and the website do not agree. A downloaded statement writes
    "12/29/2025" and "05:13:32 PM" in two columns; the account-activity page
    writes one column reading "10/4/26 3:19 PM" — two-digit year, no padding,
    no seconds. Both are the same crossing described differently, so both parse
    here rather than in two places.

    The two-digit-year formats are safe to sit beside the four-digit ones in any
    order: ``%Y`` refuses to match "26", and ``%y`` refuses to match "2026", so
    neither can quietly claim the other's dates. That was worth checking —
    ``%m/%d/%Y`` silently reading "10/4/26" as the year 26 would have put a
    toll in the Roman empire and still called it a success.

    The result is timezone-aware, in ``FLEET_TIMEZONE``. A statement prints the
    local wall-clock time of the crossing and says nothing about the zone, and
    treating that as UTC is not a display problem: the first real import put
    every crossing four hours early, which showed up as tolls at 4am and, far
    more expensively, moved crossings across the trip boundaries that decide
    which guest is billed. ``zoneinfo`` rather than a fixed offset, because
    half this statement is EDT and half will be EST.
    """
    tz = tz or fleet_timezone()
    combined = f"{date_str.strip()} {time_str.strip()}".strip()
    for fmt in (
        "%m/%d/%Y %I:%M:%S %p",
        "%m/%d/%Y %I:%M %p",
        "%m/%d/%Y %H:%M:%S",
        "%m/%d/%Y %H:%M",
        "%m/%d/%Y",
        # As the website renders it.
        "%m/%d/%y %I:%M:%S %p",
        "%m/%d/%y %I:%M %p",
        "%m/%d/%y %H:%M:%S",
        "%m/%d/%y %H:%M",
        "%m/%d/%y",
        "%Y-%m-%dT%H:%M:%SZ",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d",
    ):
        try:
            naive = datetime.strptime(combined, fmt)
        except ValueError:
            continue
        if fmt in _UTC_FORMATS:
            return naive.replace(tzinfo=UTC)
        return naive.replace(tzinfo=tz)
    raise ValueError(f"Unrecognized EZPass datetime: {combined!r}")


def _parse_posted(value: str, tz: ZoneInfo | None) -> datetime | None:
    """A posting date, or None when the row has none or one this cannot read.

    Unlike the crossing's own date, an unreadable posting date does not fail
    the row: it only measures how late the crossing posted, and a statement
    whose crossings could not be imported over it would be the worse loss. The
    extension's log says which key it was read from, so a misread is traceable.
    """
    if not value:
        return None
    try:
        return _parse_datetime(value, "", tz)
    except ValueError:
        return None


def _classify_tag_plate(value: str) -> tuple[str | None, str | None]:
    """Return (transponder_id, license_plate) from the Tag/Plate # field.

    Detection rule:
      - Strip all whitespace from the value.
      - If the result is all digits → transponder ID.
      - Otherwise → license plate (normalize: uppercase, remove spaces/hyphens).
    """
    stripped = value.strip()
    if not stripped:
        return None, None
    digits_only = re.sub(r"\s", "", stripped)
    if digits_only.isdigit():
        return digits_only, None  # transponder
    # Strip optional leading 2-letter state prefix (e.g. "NY LEH9892" → "LEH9892")
    plate_raw = re.sub(r"^[A-Za-z]{2}\s+", "", stripped)
    # Uppercase, drop spaces, dots, hyphens, middle-dots (·)
    plate = re.sub(r"[\s\-\.\·]", "", plate_raw).upper()
    return None, plate or None


def parse_ezpass_csv(
    content: str | bytes, *, tz: ZoneInfo | None = None
) -> list[EZPassToll]:
    """Parse a NY EZPass account activity CSV and return EZPassToll objects.

    Skips:
    - Payment/credit rows (Exit Plaza == "PAYMENT", or amount is positive)
    - Rows with zero or missing amounts

    Args:
        content: Raw CSV bytes or string (UTF-8, with or without BOM).

    Returns:
        List of validated EZPassToll objects (toll charges only).

    Raises:
        ValueError: If required columns are missing or a row cannot be parsed.
    """
    if isinstance(content, bytes):
        content = content.decode("utf-8-sig")

    reader = csv.DictReader(io.StringIO(content))
    if reader.fieldnames is None:
        raise ValueError("EZPass CSV appears to be empty.")

    headers = _resolve_headers(list(reader.fieldnames))

    required = {"date", "exit_plaza", "amount", "tag_plate"}
    missing = required - set(headers)
    if missing:
        raise ValueError(
            f"EZPass CSV is missing required columns: {', '.join(sorted(missing))}. "
            f"Found columns: {', '.join(str(f) for f in reader.fieldnames)}"
        )

    tolls: list[EZPassToll] = []

    for i, row in enumerate(reader, start=2):
        try:
            exit_plaza = row[headers["exit_plaza"]].strip()

            # Skip payment / credit rows
            if exit_plaza.lower() in _PAYMENT_MARKERS:
                continue

            raw_amount = _parse_amount(row[headers["amount"]])
            if raw_amount >= 0:
                # Positive = payment credit; zero = empty row — skip both
                continue
            amount = abs(raw_amount)

            date_str = row[headers["date"]].strip()
            time_str = row.get(headers.get("time", ""), "").strip() if "time" in headers else ""
            timestamp = _parse_datetime(date_str, time_str, tz)

            # Plaza: prefer Exit Plaza; fall back to Agency when exit is empty
            agency = row.get(headers.get("agency", ""), "").strip() if "agency" in headers else ""
            entry_plaza = row.get(headers.get("entry_plaza", ""), "").strip() if "entry_plaza" in headers else ""
            plaza = exit_plaza or agency or entry_plaza
            if not plaza:
                raise ValueError("could not determine plaza name")

            posted_raw = (row.get(headers["posted"]) or "").strip() if "posted" in headers else ""
            posted_at = _parse_posted(posted_raw, tz)

            tag_plate_raw = row[headers["tag_plate"]]
            transponder_id, license_plate = _classify_tag_plate(tag_plate_raw)

            tolls.append(
                EZPassToll(
                    txn_id=(
                        (row.get(headers["txn_id"]) or "").strip() or None
                        if "txn_id" in headers
                        else None
                    ),
                    timestamp=timestamp,
                    plaza=plaza,
                    amount=amount,
                    transponder_id=transponder_id,
                    license_plate=license_plate,
                    agency=agency or None,
                    entry_plaza=entry_plaza or None,
                    posted_at=posted_at,
                )
            )

        except (KeyError, ValueError) as exc:
            raise ValueError(f"EZPass CSV row {i}: {exc}") from exc

    return tolls
