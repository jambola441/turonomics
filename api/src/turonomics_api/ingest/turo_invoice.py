"""What a reimbursement invoice charged for, from Turo's invoice page.

The notification emails are the only other record of a reimbursement, and they
are uneven about it. The "filed" email itemises; the "has been charged" email
links the receipt instead and often gives a total and nothing else. An invoice
seen only through that email is a number nobody here can break down — Austin's
$140.40 on 59077848 is one — and a rental carrying one cannot be filed for,
because the number may already include the tolls.

Turo's invoice page can break it down, and states it as an enum rather than a
label to be read with a regular expression:

    GET /api/v2/reservations/<id>/reimbursement/invoice/<invoiceId>
    lineItems: [{type: TOLL_REIMBURSEMENT, title, total: {amount}}]

The extension fetches that with the session the browser holds and posts the
body here unmodified. This reads it, finds the invoice it belongs to, and
replaces what the email said about its lines with what Turo says.

Only ``TOLL`` types count as tolls. Every other type is a charge that is not
tolls, whatever it is called — the point of the enum is that it does not need
reading, and the other values (tickets, additional distance, refuelling) have
not all been observed, so a list of them would be a guess. An unrecognised type
is therefore "not tolls" rather than "unreadable", which is the right side to
err on only because `TOLL_REIMBURSEMENT` itself has been observed.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from turonomics_api.db.models import ReimbursementInvoice, Toll, Trip
from turonomics_api.gmail.parse import INVOICE_FILED, names_tolls
from turonomics_api.ingest.reimbursements import (
    _RANK,
    ReimbursementResult,
    _recover,
    mark_charged,
    settle_by_turo_status,
)

log = logging.getLogger("turonomics.ingest.turo_invoice")


@dataclass(frozen=True)
class TuroLine:
    type: str
    title: str
    cents: int

    @property
    def is_tolls(self) -> bool:
        # A TOLL token in the enum, not a substring: TOLL_REIMBURSEMENT is the
        # observed value, and a hypothetical PAYTOLL_FEE is not tolls.
        return "TOLL" in self.type.upper().split("_")


@dataclass(frozen=True)
class TuroInvoice:
    reservation_id: str
    invoice_id: str
    reimbursement_id: str | None
    status: str | None
    total_cents: int
    total_before_fees_cents: int | None
    lines: tuple[TuroLine, ...]
    # Turo's `fees`, summed, where every entry could be read. None otherwise.
    fees_cents: int | None = None

    @property
    def toll_cents(self) -> int | None:
        """The toll lines' total, or None when the invoice charged no tolls."""
        tolls = [line.cents for line in self.lines if line.is_tolls]
        return sum(tolls) if tolls else None


def _cents(money: Any) -> int | None:
    """``{amount, currencyCode}`` in dollars, to integer cents.

    Through Decimal from the string form, so 140.4 is 14040 and not 14039 — a
    float multiplied by a hundred is the classic way to lose a cent.
    """
    if not isinstance(money, Mapping):
        return None
    amount = money.get("amount")
    if isinstance(amount, bool) or not isinstance(amount, (int, float, str)):
        return None
    try:
        return int((Decimal(str(amount)) * 100).to_integral_value())
    except InvalidOperation:
        return None


def _fees(fees: Any) -> int | None:
    """Turo's `fees` list, summed — leniently, since no entry has been seen.

    It was empty on the one toll invoice probed. On a distance invoice it is
    presumably the cut that turns $156.00 into the $140.40 the email reports,
    but nothing here depends on that being so; see `_amounts`.
    """
    if not isinstance(fees, list):
        return None
    total = 0
    for fee in fees:
        if not isinstance(fee, Mapping):
            return None
        cents = _cents(fee.get("total"))
        if cents is None:
            cents = _cents(fee.get("amount"))
        if cents is None:
            cents = _cents(fee)
        if cents is None:
            return None
        total += abs(cents)
    return total


def _id(value: Any) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    text = str(value).strip()
    return text or None


def parse_turo_invoice(reservation_id: str, body: Mapping[str, Any]) -> TuroInvoice | None:
    """One invoice-page body, or None if it is not one.

    None rather than raising, as with reservation detail: the extension posts
    what it got, and a Turo error body is a thing to count, not a crash.
    """
    invoice_id = _id(body.get("invoiceId"))
    total = _cents(body.get("total"))
    items = body.get("lineItems")
    if invoice_id is None or total is None or not isinstance(items, list):
        return None
    lines: list[TuroLine] = []
    for item in items:
        if not isinstance(item, Mapping):
            return None
        kind = item.get("type")
        cents = _cents(item.get("total"))
        if not isinstance(kind, str) or cents is None:
            # One line unreadable makes the whole invoice unreadable. Keeping
            # the rest would read as "these are all its charges" when they
            # are not, which is the exact question this exists to answer.
            return None
        title = item.get("title")
        lines.append(TuroLine(kind, title.strip() if isinstance(title, str) else kind, cents))
    status = body.get("reimbursementStatus")
    return TuroInvoice(
        fees_cents=_fees(body.get("fees")),
        reservation_id=reservation_id,
        invoice_id=invoice_id,
        reimbursement_id=_id(body.get("reimbursementId")),
        status=status if isinstance(status, str) else None,
        total_cents=total,
        total_before_fees_cents=_cents(body.get("totalBeforeFees")),
        lines=tuple(lines),
    )


@dataclass
class TuroInvoiceResult:
    seen: int = 0
    # Matched to an invoice the mail had already recorded.
    matched: int = 0
    # Not known from mail at all, so recorded from this.
    created: int = 0
    # Duplicate rows of one invoice folded together: the email's net total
    # and Turo's gross one, recorded as two invoices before this matched them.
    merged: int = 0
    # Invoices whose toll share is now known where it was not before.
    newly_itemised: list[str] = field(default_factory=list)
    # Crossings stamped as asked for, or ticked off as paid, as a result.
    tolls_asked: int = 0
    tolls_recovered: int = 0
    # Invoices made charged by Turo's own status rather than by the mail.
    charged_by_status: int = 0
    # Every reimbursementStatus seen, so a new one is noticed. Only the ones in
    # `OWNER_PAID_STATUSES` change anything.
    statuses: list[str] = field(default_factory=list)


# Turo's cut on a non-toll incidental, as the email reports it. Read off two
# invoices on the live account rather than any published rate: Austin's
# distance invoice is $156.00 on Turo's page and "Total charge - $140.40" in the
# email, and 58313068's is $45.88 and $41.29. Tolls carry no cut — the toll
# invoices' totals agree between the two to the cent.
_HOST_SHARE = Decimal("0.9")


def _amounts(invoice: TuroInvoice) -> set[int]:
    """Every figure the mail may have reported this invoice's total as.

    Turo's page gives the gross, and the email the host's share of it. Matching
    on the gross alone missed Austin's $140.40 and recorded the $156.00 beside
    it as a second invoice — the same money twice.
    """
    amounts = {invoice.total_cents}
    if invoice.total_before_fees_cents is not None:
        amounts.add(invoice.total_before_fees_cents)
    if invoice.fees_cents:
        amounts.add(invoice.total_cents - invoice.fees_cents)
    tolls = sum(line.cents for line in invoice.lines if line.is_tolls)
    other = sum(line.cents for line in invoice.lines if not line.is_tolls)
    amounts.add(tolls + int((Decimal(other) * _HOST_SHARE).to_integral_value(ROUND_HALF_UP)))
    return amounts


def _same_lines(row: ReimbursementInvoice, invoice: TuroInvoice) -> bool:
    """Whether an itemised row's charges are this invoice's charges.

    By amount, not label: the email's labels are Turo's copy ("Tickets") and
    the page's are an enum. The email's line amounts are gross, like the page's
    — only its total is net.
    """
    mine = sorted(
        entry[1]
        for entry in row.lines or []
        if isinstance(entry, list) and len(entry) == 2 and isinstance(entry[1], int)
    )
    return mine == sorted(line.cents for line in invoice.lines)


def _rows_for(session: Session, invoice: TuroInvoice) -> list[ReimbursementInvoice]:
    """Every row that is this invoice, the one to keep first.

    By Turo's id — either of its ids, since the extension's own filings record
    the reimbursement id. And by amount, for a row the mail made without an id:
    the "charged" email links the receipt, not the invoice.

    Matching by amount is where a different invoice could be swallowed, so it
    is held to three conditions, all of which must hold:

    * exactly one id-less row on the reservation matches;
    * no row on the reservation already belongs to a *different* invoice with
      that amount, which would mean two invoices of one size;
    * if the row itemised, its charges are this invoice's charges.

    The id-less row is the one kept, because its fingerprint is the one the
    "charged" email will keep producing — delete it and the next mail sync
    makes it again, and the money is counted twice once more.
    """
    ids = {i for i in (invoice.invoice_id, invoice.reimbursement_id) if i}
    on_reservation = session.scalars(
        select(ReimbursementInvoice).where(
            ReimbursementInvoice.reservation_id == invoice.reservation_id
        )
    ).all()
    by_id = [row for row in on_reservation if row.turo_invoice_id in ids]
    amounts = _amounts(invoice)
    others = [
        row
        for row in on_reservation
        if row.turo_invoice_id is not None
        and row.turo_invoice_id not in ids
        and row.total_cents in amounts
    ]
    by_amount = [
        row
        for row in on_reservation
        if row.turo_invoice_id is None
        and row.total_cents in amounts
        and (not row.lines or _same_lines(row, invoice))
    ]
    if len(by_amount) != 1 or others:
        by_amount = []
    # Among rows found by id, the one keyed by the invoice id is the one the
    # "filed" email will keep producing, so it is the one to keep; the
    # extension's own, keyed by the reimbursement id, is folded into it.
    by_id.sort(key=lambda row: row.fingerprint != f"inv:{invoice.invoice_id}")
    return by_amount + [row for row in by_id if row not in by_amount]


def _merge(session: Session, keep: ReimbursementInvoice, gone: ReimbursementInvoice) -> None:
    """Fold a duplicate row of one invoice into the row being kept."""
    if _RANK.get(gone.state, 0) > _RANK.get(keep.state, 0):
        keep.state = gone.state
    charged = [when for when in (keep.charged_at, gone.charged_at) if when is not None]
    keep.charged_at = min(charged) if charged else None
    seen = [when for when in (keep.first_seen_at, gone.first_seen_at) if when is not None]
    if seen:
        # The ask happened when either sighting first saw it, and which
        # crossings it can have covered is decided by that moment.
        keep.first_seen_at = min(seen)
    keep.trip_id = keep.trip_id or gone.trip_id
    keep.guest_name = keep.guest_name or gone.guest_name
    session.delete(gone)


def apply_turo_invoice(
    session: Session, invoice: TuroInvoice, *, now: datetime, result: TuroInvoiceResult
) -> ReimbursementInvoice:
    result.seen += 1
    if invoice.status:
        result.statuses.append(f"{invoice.reservation_id}: {invoice.status}")
    rows = _rows_for(session, invoice)
    had_toll_line = any(r.toll_cents is not None for r in rows)
    # Said once, when it is news — not on every re-read of a reservation whose
    # other invoice is still being matched.
    was_unanswered = not rows or any(_unanswered(r) for r in rows)
    if not rows:
        row = ReimbursementInvoice(
            fingerprint=f"inv:{invoice.invoice_id}",
            reservation_id=invoice.reservation_id,
            turo_invoice_id=invoice.invoice_id,
            # Filed to begin with: "charged" is the claim that ticks crossings
            # off as paid. A status Turo reports as paid to the host
            # (`OWNER_PAID_STATUSES`) moves it on just below; the charged email
            # moves it forward as usual for the rest.
            state=INVOICE_FILED,
            total_cents=invoice.total_cents,
            lines=[],
            last_seen_at=now,
        )
        session.add(row)
        result.created += 1
    else:
        row = rows[0]
        result.matched += 1
        for duplicate in rows[1:]:
            _merge(session, row, duplicate)
            result.merged += 1
        # Turo's invoice id, even over the reimbursement id the extension's own
        # filing recorded. It is the id the invoice hub lists, so keeping it
        # is what stops every pull from reading this invoice again — and what
        # lets the mail's row for it land here instead of beside it.
        row.turo_invoice_id = invoice.invoice_id
        row.last_seen_at = now

    # Turo's own breakdown replaces the email's. It is typed, it is the whole
    # invoice, and the email's was a regular expression over whichever
    # notification happened to itemise.
    row.lines = [[line.title, line.cents] for line in invoice.lines]
    row.toll_cents = invoice.toll_cents

    if row.trip_id is None:
        trip = session.scalar(select(Trip).where(Trip.turo_trip_id == invoice.reservation_id))
        if trip is not None:
            row.trip_id = trip.id
    session.flush()

    if row.toll_cents is not None and not had_toll_line:
        result.newly_itemised.append(
            f"{invoice.reservation_id}: ${row.toll_cents / 100:,.2f} of "
            f"${row.total_cents / 100:,.2f} was tolls"
        )
        result.tolls_asked += _stamp_asked(session, row, now=now)
    elif row.toll_cents is None and was_unanswered:
        result.newly_itemised.append(
            f"{invoice.reservation_id}: none of ${row.total_cents / 100:,.2f} was tolls"
        )

    if settle_by_turo_status(row, invoice.status, now=now):
        result.charged_by_status += 1
        log.info(
            "reimbursement %s on reservation %s is charged: Turo says %s",
            row.turo_invoice_id or row.fingerprint,
            row.reservation_id,
            invoice.status,
        )

    if row.charged_at is not None and row.toll_cents is not None:
        recovered = ReimbursementResult()
        _recover(session, row, recovered)
        result.tolls_recovered += recovered.tolls_recovered
    return row


def _stamp_asked(session: Session, row: ReimbursementInvoice, *, now: datetime) -> int:
    """Mark as asked the crossings this invoice's toll line covered.

    The mail does this on an invoice's first sighting, for the crossings that
    existed then (`_mark_asked`). An invoice whose toll line is only learned
    now was asked at that first sighting all the same, so the crossings it can
    have covered are the ones imported by then — not every crossing on the
    rental today. One imported since was not part of the ask, and stamping it
    would strand it.
    """
    if row.trip_id is None:
        return 0
    stamped = 0
    for toll in session.scalars(
        select(Toll).where(
            Toll.trip_id == row.trip_id,
            Toll.filed_at.is_(None),
            Toll.recovered_at.is_(None),
            Toll.imported_at <= row.first_seen_at,
        )
    ):
        toll.filed_at = now
        stamped += 1
    return stamped


def wanted_invoices(session: Session, *, limit: int = 40) -> list[tuple[str, str]]:
    """Invoices worth reading from Turo: the ones the mail could not break down.

    Only those with an id to fetch by. An invoice seen only through the
    "charged" email has none, and is read when the operator opens its page and
    pulls from there instead.
    """
    rows = session.scalars(
        select(ReimbursementInvoice)
        .where(
            ReimbursementInvoice.turo_invoice_id.is_not(None),
            ReimbursementInvoice.toll_cents.is_(None),
        )
        .order_by(ReimbursementInvoice.last_seen_at.desc())
        .limit(limit * 4)
    ).all()
    out: list[tuple[str, str]] = []
    for row in rows:
        # An invoice that itemised and named no tolls has already answered.
        if not _unanswered(row):
            continue
        if row.turo_invoice_id:
            out.append((row.reservation_id, row.turo_invoice_id))
        if len(out) >= limit:
            break
    return out


@dataclass(frozen=True)
class HubInvoice:
    invoice_id: str
    status: str | None
    title: str | None


def parse_hub(body: Mapping[str, Any]) -> list[HubInvoice] | None:
    """The invoices `/api/reservations/<id>/invoice-hub` lists, or None.

    Observed on 59077848 as ``sections: [{type: RESOLVED, invoices: [{invoiceId,
    amount, status: PAID, title, type: INCIDENTAL, ...}]}]``. The ids and the
    status are relied on (``HUB_PAID``, see `settle_from_hub`): the breakdown
    comes from each invoice's own page, and the hub's amounts are integers
    where the invoice page's are dollars, which is a unit nobody has confirmed.
    """
    sections = body.get("sections")
    if not isinstance(sections, list):
        return None
    found: list[HubInvoice] = []
    for section in sections:
        if not isinstance(section, Mapping):
            continue
        invoices = section.get("invoices")
        if not isinstance(invoices, list):
            continue
        for entry in invoices:
            if not isinstance(entry, Mapping):
                continue
            invoice_id = _id(entry.get("invoiceId"))
            if invoice_id is None:
                continue
            status, title = entry.get("status"), entry.get("title")
            found.append(
                HubInvoice(
                    invoice_id=invoice_id,
                    status=status if isinstance(status, str) else None,
                    title=title if isinstance(title, str) else None,
                )
            )
    return found


def _unanswered(row: ReimbursementInvoice) -> bool:
    """Whether a row still cannot say how much of it was tolls."""
    if row.toll_cents is not None:
        return False
    labels = [entry[0] for entry in row.lines or [] if isinstance(entry, list) and entry]
    return not labels or any(isinstance(label, str) and names_tolls(label) for label in labels)


# The hub's status for an invoice the guest has paid. Its invoice page says
# ACCEPTED or PENDING over the same weeks, and neither is in
# `OWNER_PAID_STATUSES`, so before this a claim was only ever marked paid by
# Turo's "charged" email: Alejandro's $100 of tickets showed "Paid on Dec 13"
# on Turo and stayed filed here.
HUB_PAID = "PAID"

# How long a filed claim the hub does not yet call paid has its own page read
# again on each pull. Turo's guests have days, not weeks, to answer; past this
# a claim still open is the owner's to look at, not the pull's to keep asking.
FILED_REREAD = timedelta(days=30)


def settle_from_hub(
    session: Session, reservation_id: str, listed: list[HubInvoice], *, now: datetime
) -> TuroInvoiceResult:
    """Mark charged every invoice the hub lists as paid, and tick off what it covered.

    Forwards only, like `settle_by_turo_status`: a hub that later says
    something else undoes nothing. Crossings are ticked off on `_recover`'s own
    test, so a paid ticket claim never pays off a toll.
    """
    result = TuroInvoiceResult()
    paid = {invoice.invoice_id for invoice in listed if invoice.status == HUB_PAID}
    if not paid:
        return result
    rows = session.scalars(
        select(ReimbursementInvoice).where(
            ReimbursementInvoice.reservation_id == reservation_id,
            ReimbursementInvoice.turo_invoice_id.in_(paid),
        )
    )
    for row in rows:
        if not mark_charged(row, now=now):
            continue
        result.charged_by_status += 1
        log.info(
            "reimbursement %s on reservation %s is charged: the invoice hub says %s",
            row.turo_invoice_id, reservation_id, HUB_PAID,
        )
        if row.toll_cents is not None:
            recovered = ReimbursementResult()
            _recover(session, row, recovered)
            result.tolls_recovered += recovered.tolls_recovered
    session.flush()
    return result


def hub_to_read(
    session: Session,
    reservation_id: str,
    listed: list[HubInvoice],
    *,
    now: datetime | None = None,
) -> list[tuple[str, str]]:
    """Which of a hub's invoices are worth fetching.

    One this app has no row for, under Turo's invoice id — which includes one
    the mail only ever showed as a total, since that row has no id — one
    whose row still cannot say what share was tolls, and one still filed that
    the hub does not yet call paid, for `FILED_REREAD` after it was first seen,
    so its page's status stays current. An invoice already answered and
    settled is not fetched again on every pull.
    """
    known = {
        row.turo_invoice_id: row
        for row in session.scalars(
            select(ReimbursementInvoice).where(
                ReimbursementInvoice.reservation_id == reservation_id,
                ReimbursementInvoice.turo_invoice_id.is_not(None),
            )
        )
    }
    # A row this hub cannot account for is one of its invoices under another
    # name, and only reading them all can say which. Two shapes:
    #
    # * no id at all — the "charged" email links the receipt, so its row is
    #   keyed by amount. Austin's $140.40 was one.
    # * an id the hub does not list — the extension's own filing, keyed by
    #   Turo's reimbursement id. Katherine's $39.74 was counted twice this
    #   way, once under each id.
    #
    # Reading folds each into the invoice it is. Until then every invoice on
    # that reservation is read on each pull, which is a handful of requests on
    # the rentals where the ledger is wrong, and none anywhere else.
    listed_ids = {invoice.invoice_id for invoice in listed}
    unmatched = any(
        row.turo_invoice_id is None or row.turo_invoice_id not in listed_ids
        for row in session.scalars(
            select(ReimbursementInvoice).where(
                ReimbursementInvoice.reservation_id == reservation_id
            )
        )
    )
    def waiting(row: ReimbursementInvoice, invoice: HubInvoice) -> bool:
        return (
            now is not None
            and row.state == INVOICE_FILED
            and invoice.status != HUB_PAID
            and now - row.first_seen_at < FILED_REREAD
        )

    out: list[tuple[str, str]] = []
    for invoice in listed:
        row = known.get(invoice.invoice_id)
        if unmatched or row is None or _unanswered(row) or waiting(row, invoice):
            out.append((reservation_id, invoice.invoice_id))
    return out
