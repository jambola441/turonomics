/**
 * Ticket claims: the request body Turo is sent, and when the extension
 * refuses to send one. The body is the toll request's shape, observed on the
 * wire, with the item type Turo's own reimbursement-options lists for tickets.
 */

import assert from "node:assert/strict";
import { test } from "node:test";

import {
  describeTicketFiling,
  TICKET_ITEM_TYPE,
  ticketClaimProblem,
  ticketRequestBody,
  type TicketClaimDraft,
} from "./turo.js";

const UUIDS = ["11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"];

test("the item type is Turo's own word for tickets", () => {
  assert.equal(TICKET_ITEM_TYPE, "TICKETS");
});

test("a claim is one TICKETS item for the total, with every photo as evidence", () => {
  const body = ticketRequestBody(100, UUIDS, "two tickets");
  assert.deepEqual(body, {
    items: [
      {
        amount: 100,
        itemType: "TICKETS",
        invoiceItemType: null,
        mediaEvidenceUuids: UUIDS,
      },
    ],
    message: "two tickets",
    automatedTollTransactionsDto: { transactionUuids: [] },
    automatedOnTripEVTransactionsDto: null,
    evPostTripRechargingBatteryLevelsDto: null,
  });
});

test("the photos are copied, not shared with the caller", () => {
  const uuids = [...UUIDS];
  const body = ticketRequestBody(50, uuids, "m");
  uuids.push("later");
  assert.equal(body.items[0].mediaEvidenceUuids.length, 2);
});

test("cents survive as dollars", () => {
  assert.equal(ticketRequestBody(65.5, UUIDS, "m").items[0].amount, 65.5);
});

test("with no item type nothing is built", () => {
  assert.throws(() => ticketRequestBody(100, UUIDS, "m", null), /switched off/);
});

test("no photos, no claim", () => {
  assert.throws(() => ticketRequestBody(100, [], "m"), /photos/);
});

test("an amount that is not a positive number of cents is refused", () => {
  for (const amount of [0, -5, Number.NaN, Number.POSITIVE_INFINITY, 10.005]) {
    assert.throws(() => ticketRequestBody(amount, UUIDS, "m"), /amount|cents/, String(amount));
  }
});

function draft(over: Partial<TicketClaimDraft> = {}): TicketClaimDraft {
  return {
    ticket_ids: ["a", "b"],
    summons_numbers: ["6407369757", "6407615744"],
    fileable: true,
    held_because: null,
    turo_trip_id: "62005648",
    guest_name: "Alejandro",
    amount_cents: 10000,
    amount_dollars: 100,
    message: "m",
    photos: [{ id: "p", summons_number: "6407369757", filename: "a.jpg", content_type: "image/jpeg" }],
    ...over,
  };
}

test("a claim the books allow is sent", () => {
  assert.equal(ticketClaimProblem(draft()), null);
});

test("a claim the books hold back is not, and says why", () => {
  assert.match(
    ticketClaimProblem(draft({ fileable: false, held_because: "summons 1 has already been filed" })) ?? "",
    /already been filed/
  );
});

test("an off-platform rental is never claimed through Turo", () => {
  assert.match(ticketClaimProblem(draft({ turo_trip_id: null })) ?? "", /not on Turo/);
  assert.match(ticketClaimProblem(draft({ turo_trip_id: "../x" })) ?? "", /not on Turo/);
});

test("no photos or nothing to claim is refused", () => {
  assert.match(ticketClaimProblem(draft({ photos: [] })) ?? "", /photos/);
  assert.match(ticketClaimProblem(draft({ amount_cents: 0 })) ?? "", /nothing/);
});

test("with the item type unset nothing is sent", () => {
  assert.match(ticketClaimProblem(draft(), null) ?? "", /switched off/);
});

test("a filing refused halfway says the photos went up and nothing was asked", () => {
  const line = describeTicketFiling(draft(), {
    ok: false,
    stage: "request",
    error: "Turo said 400 to /api/v3/reimbursement/62005648/request",
    uploaded: 4,
  });
  assert.match(line, /^Not filed for \$100\.00/);
  assert.match(line, /4 photo\(s\) were uploaded to the trip; no claim was made/);
});

test("a lost answer does not claim nothing was asked", () => {
  const line = describeTicketFiling(draft(), {
    ok: false,
    stage: "request",
    error: "network — it may have filed; check the trip on Turo before filing again",
    uploaded: 4,
  });
  assert.doesNotMatch(line, /no claim was made/);
  assert.match(line, /may have filed/);
});

test("a filing names its money, summonses and reimbursement", () => {
  const line = describeTicketFiling(draft(), { ok: true, reimbursementId: 777, uploaded: 8 });
  assert.equal(
    line,
    "Filed for $100.00 (summons 6407369757, 6407615744) to Alejandro on reservation 62005648, 8 photo(s), reimbursement 777"
  );
});
