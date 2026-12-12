/**
 * Reading Turo's own JSON, rather than Turo's HTML.
 *
 * The trip scraper in `content.ts` matches on `p.css-dbccrj-StyledText`. That
 * is an emotion-generated class name: it changes when Turo changes a style,
 * not when they change the data, and it carries no year — which is why the
 * detail page has to be fetched a second time just to learn what year a trip
 * was in.
 *
 * The page gets its data as JSON, over the session the browser already holds.
 * So does the invoice hub, which carries the whole invoice: every charge at
 * its gross amount, and the status. The notification email carries one label
 * per charge, the mileage already netted down by Turo's ten percent, and no
 * status beyond what the subject line says.
 *
 * What stands in the way is not access, it is knowing the endpoints. This
 * module answers that the same way the mail pipeline did: by reporting the
 * *shape* of what the page fetched and masking the values. A shape is enough
 * to write a parser against, and it is not somebody's trip history.
 */

/** A value kind, named rather than shown. */
const ISO_DATETIME = /^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}/;
const ISO_DATE = /^\d{4}-\d{2}-\d{2}$/;
const MONEY = /^-?\$?\d[\d,]*\.\d{2}$/;
const DIGITS = /^\d+$/;
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
// SCREAMING_SNAKE and kebab/lower-snake tokens are an API's own vocabulary —
// "CHARGED", "REIMBURSEMENT", "toll_fee". They are the single most useful
// thing in a payload and they are not personal data, so they survive whole.
// A value with a space in it is a sentence, not an enum.
//
// No digits, and that rule is load-bearing rather than tidy: "LWH4685" is
// upper-case, separator-free and looks exactly like an enum, and the first
// version of this reported Jolene's plate verbatim. A status never needs a
// digit; a plate, a VIN and a confirmation code always have one. Losing a
// digit-bearing enum costs one round trip, and that is the cheaper mistake.
const ENUM_TOKEN = /^[A-Za-z]+(?:[_-][A-Za-z]+)*$/;
// Raised from 32 after the first real invoice payload came back with
// `reimbursementStatus: str(34)`. A status is the thing worth reading and
// Turo's are sentence-length in screaming snake, so a cap tuned to "CHARGED"
// masked exactly the field the probe existed to find.
const MAX_ENUM_LENGTH = 64;

// A descriptor this probe wrote itself: "<file image/png 92579 bytes>",
// "<text 20>", "<blob …>". They are structure by construction and must survive
// the masker, which otherwise reduces them to their own length — the upload
// call reported `file: str(28)`, and 28 is the length of
// "<file image/png 92579 bytes>", the one field written to describe it.
const OWN_DESCRIPTOR = /^<[a-z]+[^<>]*>$/;

const US_DATE = /^\d{1,2}\/\d{1,2}\/(?:\d{2}|\d{4})$/;

export function stringShape(value: string): string {
  if (value === "") return "str(0)";
  if (OWN_DESCRIPTOR.test(value)) return value;
  if (ISO_DATETIME.test(value)) return "iso-datetime";
  if (ISO_DATE.test(value)) return "iso-date";
  // A slash date, with its width: whether a field wants a two- or four-digit
  // year is the whole question for E-ZPass, and "str(8)" cannot answer it.
  if (US_DATE.test(value)) return `us-date(${value.replace(/\d/g, "#")})`;
  if (MONEY.test(value)) return "money";
  if (UUID.test(value)) return "uuid";
  if (DIGITS.test(value)) return `digits(${value.length})`;
  if (/^https?:\/\//.test(value)) return urlShape(value);
  // Upper-case vocabulary first: "CHARGED" is structure. A capitalised word on
  // its own ("Marguerite") is not, and must not ride out on the same rule.
  if (value.length <= MAX_ENUM_LENGTH && ENUM_TOKEN.test(value)) {
    if (value === value.toUpperCase()) return value;
    if (value === value.toLowerCase()) return value;
  }
  return `str(${value.length})`;
}

/**
 * A URL's route, with its identifiers named instead of shown.
 *
 * The base matters. Turo fetches `/api/...`, which `new URL` refuses on its
 * own — and the first version reported those as the bare word "url", so the
 * two first-party endpoints on the page were the only two whose route was
 * thrown away.
 */
/**
 * A numeric path segment, said to be the one already in the page's own URL.
 *
 * Which id a route takes is the difference between a filing and a 404, and a
 * masked report cannot tell an eight-digit reservation id from an eight-digit
 * reimbursement id. It can say whether the number is the one the operator is
 * looking at, which is the distinction that matters and is not a value.
 */
function placed(segment: string, page: string | undefined): string | null {
  if (!page || !/^\d+$/.test(segment)) return null;
  const inPage = new RegExp(`(?:^|[/?=&-])${segment}(?:$|[/?=&-])`).test(page);
  return inPage ? `<digits(${segment.length})=the one in the page url>` : null;
}

export function urlShape(
  raw: string,
  base = "https://turo.com/",
  page?: string,
  queryValues = false
): string {
  let url: URL;
  try {
    url = new URL(raw, base);
  } catch {
    return "url";
  }
  const path = url.pathname
    .split("/")
    .filter(Boolean)
    .map((segment) =>
      // A version segment is structure, and masking it cost a filing: a probe
      // reported `/api/<str(2)>/reimbursement/<id>/request`, that was read as
      // a locale, and the POST went to a path that does not exist. Narrow on
      // purpose — "v2" and not every short alphanumeric, which is what an id
      // looks like.
      /^[a-z][a-z-]*$/.test(segment) || /^v\d{1,3}$/.test(segment)
        ? segment
        : (placed(segment, page) ?? `<${stringShape(segment)}>`)
    )
    .join("/");
  const keys = [...new Set([...url.searchParams.keys()])].sort();
  // Names only by default. With `queryValues`, each value's shape too — never
  // the value: a date reads `us-date(##/##/##)`, which is what shows how a
  // range is asked for, and a token reads `str(32)`.
  const query = keys.length
    ? `?${keys.map((key) => (queryValues ? `${key}=${stringShape(url.searchParams.get(key) ?? "")}` : key)).join("&")}`
    : "";
  return `${url.origin}/${path}${query}`;
}

const MAX_DEPTH = 6;
const MAX_KEYS = 80;
const MAX_VARIANTS = 3;
// Raised for objects, because a payload's keys are the map of it. Arrays stay
// summarised: sixty trips of the same shape say it once.


/**
 * The shape of a parsed JSON value: its structure, with every leaf replaced by
 * the name of its kind.
 */
export function jsonShape(value: unknown, depth = 0): string {
  if (value === null) return "null";
  if (typeof value === "boolean") return "bool";
  if (typeof value === "number") return Number.isInteger(value) ? "int" : "num";
  if (typeof value === "string") return stringShape(value);
  if (depth >= MAX_DEPTH) return Array.isArray(value) ? "[…]" : "{…}";
  if (Array.isArray(value)) {
    if (value.length === 0) return "[]";
    // Distinct element shapes, not every element's: a hundred trips in one
    // array say the same thing a hundred times, and a heterogeneous array is
    // worth knowing about.
    const variants = [...new Set(value.map((item) => jsonShape(item, depth + 1)))];
    const shown = variants.slice(0, MAX_VARIANTS).join(" | ");
    const more = variants.length > MAX_VARIANTS ? ` | +${variants.length - MAX_VARIANTS}` : "";
    return `[${value.length} × ${shown}${more}]`;
  }
  if (typeof value === "object") {
    const entries = Object.entries(value as Record<string, unknown>);
    const kept = entries.slice(0, MAX_KEYS);
    const body = kept
      .map(([key, item]) => `${key}: ${jsonShape(item, depth + 1)}`)
      .join(", ");
    // The *names* of what was dropped, not a count. Turo's reservation detail
    // has around eighty keys, and "+38 more" hid whichever of them holds the
    // actual return time — the one field the whole late-return grace period
    // exists to guess at. A key is structure, so printing it costs nothing;
    // it is the values beside it that are shaped away.
    const dropped = entries.slice(MAX_KEYS).map(([key]) => key);
    const more = dropped.length ? `, +${dropped.length} more: ${dropped.join(" ")}` : "";
    return `{${body}${more}}`;
  }
  return typeof value;
}

/** One request the page made, as the probe records it. */
export interface SeenCall {
  method: string;
  url: string;
  status: number;
  /** The response body, already parsed, or null when it was not JSON. */
  body: unknown;
  /**
   * What was sent. Null on a GET, and on anything recorded before the hook
   * learned to keep it — which was every probe run up to 1.6.0, and is why
   * none of them could say how an invoice is filed.
   */
  request?: unknown;
  /** The page the call was made from. */
  page?: string;
}

// Only Turo's own backend. Everything else on the page is somebody's
// analytics, and the filter cannot be written as a list of their domains:
// New Relic and Google both put the *page* URL in a query parameter, so a
// beacon sent from /reservation/<id>/reimbursement/invoice contains the words
// "reservation" and "reimbursement" and reads as the most interesting call on
// the page. Six of the eight endpoints in the first real report were that.
//
// Hence two rules rather than one. First party, and matched on the route —
// never on the query string, which is where the borrowed words live.
const FIRST_PARTY = /^(?:[a-z0-9-]+\.)*turo\.com$/i;
const ASSET = /\.(?:png|jpe?g|gif|svg|ico|woff2?|ttf|css|js|map)$/i;
// First party by host and still not Turo's data: Cloudflare's RUM beacon and
// Turo's own analytics collector, both of which answer 204 or HTML.
const FIRST_PARTY_NOISE = /^\/(?:cdn-cgi\/|api\/tracking$)/i;
// Hosts whose only business is measurement. Everything else that is written to
// is worth seeing, including storage hosts nobody can name in advance.
const ANALYTICS =
  /(?:nr-data\.net|segment\.(?:io|com)|sentry\.io|datadoghq|googletagmanager|google-analytics|google\.com|doubleclick|osano|fullstory|launchdarkly|optimizely|facebook\.com|bing\.com|clarity\.ms)$|^(?:[a-z0-9-]+\.)*(?:nr-data\.net|osano\.com)$/i;

export function interestingCall(
  url: string,
  base = "https://turo.com/",
  method = "GET",
  firstParty: RegExp = FIRST_PARTY
): boolean {
  let parsed: URL;
  try {
    parsed = new URL(url, base);
  } catch {
    return false;
  }
  // A write is reported wherever it goes, unless it is going somewhere whose
  // only business is analytics. First party only was too narrow and cost a
  // real finding: the filing POST came back carrying `mediaEvidenceUuids`,
  // meaning the evidence image had already been uploaded — and the upload
  // itself was missing from the report, because an image goes to a presigned
  // URL on a storage host rather than to turo.com.
  //
  // A denylist rather than an allowlist, because the storage host cannot be
  // guessed in advance and the analytics vendors can: they are the ones
  // already seen beaconing from these pages.
  if (method.toUpperCase() !== "GET") return !ANALYTICS.test(parsed.hostname);
  if (!firstParty.test(parsed.hostname)) return false;
  if (FIRST_PARTY_NOISE.test(parsed.pathname)) return false;
  return !ASSET.test(parsed.pathname);
}

/**
 * The report: which calls carried data, and what their payloads look like.
 *
 * Deduplicated by method and route, because a list page fetches the same
 * endpoint once per card and the question is which *endpoints* exist.
 */
export interface SummaryOptions {
  base?: string;
  /** The host whose own backend is the interesting one. */
  firstParty?: RegExp;
  /** Show the shape of each query value, not only its name. */
  queryValues?: boolean;
}

/** The same report for E-ZPass: its host, and query values shaped. */
export const EZPASS_SUMMARY: SummaryOptions = {
  base: "https://www.e-zpassny.com/",
  firstParty: /^(?:[a-z0-9-]+\.)*e-zpassny\.com$/i,
  queryValues: true,
};

export function summariseCalls(calls: SeenCall[], options: SummaryOptions = {}): string {
  const base = options.base ?? "https://turo.com/";
  const interesting = calls.filter((call) =>
    interestingCall(call.url, base, call.method, options.firstParty)
  );
  if (interesting.length === 0) {
    return `no data calls seen (${calls.length} request(s) in total)`;
  }
  const byRoute = new Map<string, SeenCall>();
  for (const call of interesting) {
    const key = `${call.method} ${urlShape(call.url, base, call.page, options.queryValues)}`;
    // Keep the first that actually carried a body: a 204 or a failed retry on
    // the same route says nothing about the payload.
    const existing = byRoute.get(key);
    if (!existing || (existing.body === null && call.body !== null)) {
      byRoute.set(key, call);
    }
  }
  const lines = [`${byRoute.size} data endpoint(s) of ${calls.length} request(s)`];
  for (const [key, call] of [...byRoute.entries()].sort()) {
    lines.push("");
    lines.push(`${key} -> ${call.status}`);
    // The request first. For a POST it is the thing being looked for, and
    // burying it under the response is how it gets skimmed past.
    if (call.request !== null && call.request !== undefined) {
      lines.push(`  sent: ${jsonShape(call.request)}`);
    }
    lines.push(call.body === null ? "  (not json)" : `  ${jsonShape(call.body)}`);
  }
  return lines.join("\n");
}

// ---------------------------------------------------------------------------
// Whatever JSON the document carries
// ---------------------------------------------------------------------------
//
// Written on a conclusion that turned out to be wrong, and kept because the
// next page may yet need it. The first probe of a trip page found no call
// carrying a trip, and "the pages are server-rendered" was read off that. They
// are not: the data comes over XHR, and the probe was hiding it — a relative
// URL was reported as the bare word "url", and six analytics beacons were
// outranking the two calls that mattered. With both fixed, the trip page shows
// `/api/reservation/detail` plainly and the document holds nothing but
// schema.org markup.
//
// The lesson is the one this file keeps relearning: an absence reported by a
// tool is a claim about the tool first.

import type { FileInvoiceResult, TuroPullResult } from "./types.js";

/** A blob of JSON found in the document. */
export interface Embedded {
  /** Where it was: `script#__NEXT_DATA__`, `window.__APOLLO_STATE__`. */
  label: string;
  /** The raw text, parsed by the caller so that nothing here holds a value. */
  text: string;
}

export interface FoundPath {
  path: string;
  shape: string;
}

/** Keys worth finding in a hydration blob the size of a whole page. */
export const CHARGE_KEYS =
  /(?:toll|charge|invoice|reimburs|fee|amount|total|price|mileage|distance|fuel|ticket|citation)/i;
export const TRIP_KEYS =
  /(?:reservation|trip|pickup|dropoff|dropOff|return|start|end|scheduled|actual|vehicle|plate|odometer)/i;

const MAX_FOUND = 25;

/**
 * Paths into a structure whose key names say they hold what we are after.
 *
 * A Next.js blob is the whole page, so reporting its shape reports nothing
 * usable. Reporting the paths where "toll" or "scheduledEnd" live is the
 * answer to "how do I read this".
 *
 * Array indices collapse to `[]`: an index is not structure, and sixty trips
 * would otherwise be sixty paths saying the same thing.
 */
export function findByKey(
  value: unknown,
  pattern: RegExp,
  limit = MAX_FOUND
): FoundPath[] {
  const found: FoundPath[] = [];
  const seen = new Set<string>();

  const walk = (node: unknown, path: string, depth: number): void => {
    if (found.length >= limit || depth > 8) return;
    if (Array.isArray(node)) {
      // One element stands for all of them: they are the same shape, or the
      // shape report says otherwise.
      if (node.length) walk(node[0], `${path}[]`, depth + 1);
      return;
    }
    if (node === null || typeof node !== "object") return;
    for (const [key, child] of Object.entries(node as Record<string, unknown>)) {
      if (found.length >= limit) return;
      const here = path ? `${path}.${key}` : key;
      if (pattern.test(key)) {
        // A path, not a subtree: the same key under a hundred siblings is one
        // finding once the indices are collapsed.
        if (!seen.has(here)) {
          seen.add(here);
          found.push({ path: here, shape: jsonShape(child, 3) });
        }
        continue;
      }
      walk(child, here, depth + 1);
    }
  };

  walk(value, "", 0);
  return found;
}

/**
 * The report for what the document carries, rather than what it fetched.
 *
 * Unparseable blobs are named and skipped: an inline script that is not JSON
 * is the common case, and silence about it reads as "there was nothing there".
 */
export function describeEmbedded(blobs: Embedded[]): string {
  if (blobs.length === 0) return "no embedded json found in the document";
  const lines: string[] = [];
  for (const blob of blobs) {
    lines.push("");
    let parsed: unknown;
    try {
      parsed = JSON.parse(blob.text);
    } catch {
      lines.push(`${blob.label} — ${blob.text.length} chars, not json`);
      continue;
    }
    lines.push(`${blob.label} — ${blob.text.length} chars`);
    const charges = findByKey(parsed, CHARGE_KEYS);
    const trips = findByKey(parsed, TRIP_KEYS);
    if (!charges.length && !trips.length) {
      lines.push(`  nothing charge- or trip-shaped; top level: ${jsonShape(parsed, 4)}`);
      continue;
    }
    for (const [title, hits] of [
      ["charges", charges],
      ["trips", trips],
    ] as const) {
      if (!hits.length) continue;
      lines.push(`  ${title}:`);
      for (const hit of hits) lines.push(`    ${hit.path}: ${hit.shape}`);
    }
  }
  return lines.join("\n").trim();
}


// ---------------------------------------------------------------------------
// Saying what a pull did
// ---------------------------------------------------------------------------

/** What the pull did, in one line, with the interesting parts named. */
export function describePull(result: TuroPullResult): string {
  const parts: string[] = [];
  const found = result.discovered;
  if (found) {
    // First, because it is the answer to "does the app have every trip".
    parts.push(`${found.found} reservation(s) on Turo`);
    if (found.created) parts.push(`${found.created} new trip(s) added`);
    if (found.unmatched.length) parts.push(`${found.unmatched.length} on a car not in the fleet`);
    if (found.failed.length) parts.push(`${found.failed.length} list(s) Turo would not return`);
  }
  parts.push(`${result.stored} of ${result.asked} rental(s) read`);
  if (result.retimed.length) parts.push(`${result.retimed.length} booking(s) moved`);
  if (result.tolls_rematched) parts.push(`${result.tolls_rematched} crossing(s) re-attributed`);
  if (result.wrong_plate.length) parts.push(`${result.wrong_plate.length} on the wrong car`);
  if (result.unknown.length) parts.push(`${result.unknown.length} not in the app`);
  // Named separately from the ones the API refused, because the two have
  // different causes: Turo would not hand it over, versus the API could not
  // read it.
  if (result.failed) parts.push(`${result.failed} Turo would not return`);
  if (result.unparsed) parts.push(`${result.unparsed} unreadable`);
  if (result.extras_read) parts.push(`photos and messages for ${result.extras_read} trip(s)`);
  const receipts = result.receipts;
  if (receipts) {
    if (receipts.read) parts.push(`${receipts.read} receipt(s) read`);
    if (receipts.failed) parts.push(`${receipts.failed} receipt(s) Turo would not return`);
    // The answers, not a count: which toll line was shown paid.
    parts.push(...receipts.settled);
    if (receipts.recovered) parts.push(`${receipts.recovered} crossing(s) ticked off by them`);
  }
  const invoices = result.invoices;
  if (invoices && !invoices.asked && invoices.hubs) {
    parts.push(`${invoices.hubs} invoice hub(s) read, nothing new on them`);
  }
  if (invoices && invoices.asked) {
    if (invoices.hubs) {
      parts.push(`${invoices.hubs} invoice hub(s) listing ${invoices.listed ?? 0} invoice(s)`);
    }
    parts.push(`${invoices.seen} of ${invoices.asked} invoice(s) read`);
    if (invoices.failed) parts.push(`${invoices.failed} invoice(s) Turo would not return`);
    if (invoices.unparsed) parts.push(`${invoices.unparsed} invoice(s) unreadable`);
    // The answers themselves, not a count of them: "$40.71 of $140.40 was
    // tolls" is the thing the operator pulled to find out.
    parts.push(...invoices.itemised);
  }
  return parts.join(" · ");
}

/**
 * The invoice a Turo page is showing, as [reservation, invoice], or null.
 *
 * `turo.com/us/en/reservation/58358939/reimbursement/invoice?invoiceId=113672232`
 * is the shape observed. An invoice seen only through the "charged" email has
 * no id this app knows, so the way to read one is to open its page and pull
 * from there — which needs the page's own URL read.
 */
export function invoiceOnPage(url: string): [string, string] | null {
  let parsed: URL;
  try {
    parsed = new URL(url);
  } catch {
    return null;
  }
  if (!/(^|\.)turo\.com$/.test(parsed.hostname)) return null;
  const reservation = /\/reservation\/(\d+)\/reimbursement\/invoice\/?$/.exec(parsed.pathname);
  const invoice = parsed.searchParams.get("invoiceId");
  if (!reservation || !invoice || !/^\d+$/.test(invoice)) return null;
  return [reservation[1], invoice];
}

/** The reservation whose invoice hub a page is showing, or null. */
export function hubOnPage(url: string): string | null {
  let parsed: URL;
  try {
    parsed = new URL(url);
  } catch {
    return null;
  }
  if (!/(^|\.)turo\.com$/.test(parsed.hostname)) return null;
  const found = /\/reservation\/(\d+)\/invoice-hub\/?$/.exec(parsed.pathname);
  return found ? found[1] : null;
}

/** Hubs to read: the ones the API named, plus the open page's, once each. */
export function hubsToRead(named: string[] | undefined, pageUrl: string | undefined): string[] {
  const onPage = pageUrl ? hubOnPage(pageUrl) : null;
  return [...new Set([...(onPage ? [onPage] : []), ...(named ?? [])])].filter((id) =>
    /^\d+$/.test(id)
  );
}

/** The invoices a pull should read: the API's list, plus the open page's. */
export function invoicesToRead(
  wanted: [string, string][] | undefined,
  pageUrl: string | undefined
): [string, string][] {
  const out: [string, string][] = [];
  const seen = new Set<string>();
  const onPage = pageUrl ? invoiceOnPage(pageUrl) : null;
  for (const pair of [...(onPage ? [onPage] : []), ...(wanted ?? [])]) {
    const key = pair.join("/");
    if (seen.has(key)) continue;
    seen.add(key);
    out.push(pair);
  }
  return out;
}

/** Turo's invoice route, filled in. Both parts are digits or this refuses. */
export function invoicePath(template: string, reservation: string, invoice: string): string {
  if (!/^\d+$/.test(reservation) || !/^\d+$/.test(invoice)) {
    throw new Error(`not an invoice: ${reservation}/${invoice}`);
  }
  return template.replace("{id}", reservation).replace("{invoice}", invoice);
}

/**
 * Where a toll invoice is filed, for one reservation.
 *
 * `v3`, read unmasked off the operator's own filing of 58426608, which Turo
 * answered 200. The same page fetched `/api/v2/driver/detail` and
 * `/api/v2/reservations/<id>/reimbursement/invoice` — Turo versions each route
 * separately, so no other call's segment says anything about this one.
 *
 * It used to be discovered from whatever the page had fetched, which is how it
 * came to be `v2`: on a filing page the only versioned calls are those two, and
 * the filing route itself is never fetched until somebody files. Discovery that
 * can only ever find the wrong route is worse than a constant, because a
 * constant at least fails the same way every time and names itself.
 *
 * The id is the reservation's — the probe placed it as "the one in the page
 * url" — not a reimbursement or invoice id.
 */
export function reimbursementRequestPath(reservationId: string): string {
  if (!/^\d+$/.test(reservationId)) {
    throw new Error(`not a reservation id: ${JSON.stringify(reservationId)}`);
  }
  return `/api/v3/reimbursement/${reservationId}/request`;
}

/**
 * The item type a ticket claim is filed under, or null to refuse to send one.
 *
 * `TICKETS`, read off Turo's own `GET /api/reservations/<id>/reimbursement-options`
 * for reservation 62005648 on 2026-12-12 — the list the reimbursement page
 * builds its choices from, and where `TOLLS` (which files) was taken from too.
 * Its ticket option is `{itemType: TICKETS, unit: CURRENCY,
 * reimbursementCalculationDto: {type: TICKET_REIMBURSEMENT, reimbursementInputUnit:
 * CURRENCY}}` with no amount breakdowns or line items of its own: an amount and
 * evidence, as for tolls. Turo asks that the evidence show the date, time,
 * place and plate, which the city's notice and camera frames do.
 *
 * Not yet seen on the wire is a ticket request itself. If Turo wants a field
 * the toll request does not carry, the request is refused, the filing fails
 * at the "request" stage with Turo's status named, and nothing is recorded as
 * filed. Set this to null to stop ticket filings outright.
 */
export const TICKET_ITEM_TYPE: string | null = "TICKETS";

export interface TicketRequestBody {
  items: {
    amount: number;
    itemType: string;
    invoiceItemType: null;
    mediaEvidenceUuids: string[];
  }[];
  message: string;
  automatedTollTransactionsDto: { transactionUuids: string[] };
  automatedOnTripEVTransactionsDto: null;
  evPostTripRechargingBatteryLevelsDto: null;
}

/**
 * The request a ticket claim sends: one `TICKETS` item for the tickets' total,
 * every photo as its evidence. The toll request's shape, item type aside.
 *
 * Throws rather than build a body Turo should not get: no item type, no
 * photos, an amount that is not a positive number of whole cents.
 */
export function ticketRequestBody(
  amountDollars: number,
  evidenceUuids: string[],
  message: string,
  itemType: string | null = TICKET_ITEM_TYPE
): TicketRequestBody {
  if (!itemType) {
    throw new Error("ticket filing is switched off: Turo's item type for tickets is not set");
  }
  if (!Number.isFinite(amountDollars) || amountDollars <= 0) {
    throw new Error(`not an amount to claim: ${amountDollars}`);
  }
  if (Math.abs(Math.round(amountDollars * 100) - amountDollars * 100) > 1e-6) {
    throw new Error(`not a whole number of cents: ${amountDollars}`);
  }
  if (!evidenceUuids.length) throw new Error("a ticket claim needs its photos");
  return {
    items: [
      {
        amount: amountDollars,
        itemType,
        invoiceItemType: null,
        mediaEvidenceUuids: [...evidenceUuids],
      },
    ],
    message,
    automatedTollTransactionsDto: { transactionUuids: [] },
    automatedOnTripEVTransactionsDto: null,
    evPostTripRechargingBatteryLevelsDto: null,
  };
}

export interface TicketClaimDraft {
  ticket_ids: string[];
  summons_numbers: string[];
  fileable: boolean;
  held_because: string | null;
  turo_trip_id: string | null;
  guest_name: string | null;
  amount_cents: number;
  amount_dollars: number;
  message: string;
  photos: { id: string; summons_number: string; filename: string; content_type: string }[];
}

/** Why the extension will not file this claim now, or null if it will. */
export function ticketClaimProblem(draft: TicketClaimDraft, itemType: string | null = TICKET_ITEM_TYPE): string | null {
  if (!itemType) return "ticket filing is switched off in this version of the extension";
  if (!draft.fileable) return `held back — ${draft.held_because ?? "the books would not file it"}`;
  if (!draft.turo_trip_id || !/^\d+$/.test(draft.turo_trip_id)) {
    return "that rental is not on Turo — its guest is asked directly";
  }
  if (!draft.photos.length) return "no photos to send";
  if (!(draft.amount_cents > 0)) return "nothing to claim";
  return null;
}

export type TicketFilingOutcome =
  | { ok: true; reimbursementId: number; uploaded: number }
  | { ok: false; stage: string; error: string; uploaded: number };

/** What a ticket claim did, in one line. */
export function describeTicketFiling(draft: TicketClaimDraft | null, outcome: TicketFilingOutcome | { ok: false; error: string }): string {
  const money = draft ? ` for $${(draft.amount_cents / 100).toFixed(2)}` : "";
  const which = draft?.summons_numbers.length ? ` (summons ${draft.summons_numbers.join(", ")})` : "";
  if (outcome.ok) {
    const who = draft?.guest_name ? ` to ${draft.guest_name}` : "";
    return `Filed${money}${which}${who} on reservation ${draft?.turo_trip_id}, ${outcome.uploaded} photo(s), reimbursement ${outcome.reimbursementId}`;
  }
  const stage = "stage" in outcome ? `${outcome.stage}: ` : "";
  // Photos uploaded and the request refused is said in those words: the
  // photos sit on the trip, and nothing was asked of the guest.
  const partial =
    "uploaded" in outcome && outcome.uploaded > 0 && !outcome.error.includes("may have filed")
      ? ` (${outcome.uploaded} photo(s) were uploaded to the trip; no claim was made)`
      : "";
  return `Not filed${money}${which} — ${stage}${outcome.error}${partial}`;
}

/** What a filing did, in one line. */
export function describeFiling(result: FileInvoiceResult): string {
  const money =
    result.amountCents === undefined ? "" : ` for $${(result.amountCents / 100).toFixed(2)}`;
  if (!result.filed) {
    // The amount is named even on a failure, because "it did not work" about
    // an unknown sum is not something anyone can act on.
    return result.reason ? `Not filed${money} — ${result.reason}` : `Not filed${money}`;
  }
  const who = result.guest ? ` to ${result.guest}` : "";
  const urgency =
    result.daysLeft !== undefined && result.daysLeft <= 7
      ? ` (${result.daysLeft} day(s) left on it)`
      : "";
  return `Filed${money}${who} on reservation ${result.reservation}${urgency}`;
}


/**
 * Whether to read another page of a Turo reservation list, and which.
 *
 * Turo's lists are paged and nothing observed says whether pages count from 0
 * or from 1, so the stop is decided by what comes back rather than by the
 * page number: two pages running with nothing new on them is the end. One is
 * not enough — if pages count from 1, page 0 may simply repeat page 1, and
 * stopping there would read one page of a long history. The page count, where
 * Turo states it, is a ceiling; so is a hard cap, against a list that never
 * ends.
 */
export function nextPage(
  page: number,
  freshIds: number,
  quietBefore: number,
  numPages: number | null
): { next: number | null; quiet: number } {
  const quiet = freshIds > 0 ? 0 : quietBefore + 1;
  if (quiet >= 2) return { next: null, quiet };
  if (numPages !== null && page >= numPages) return { next: null, quiet };
  if (page >= MAX_LIST_PAGES - 1) return { next: null, quiet };
  return { next: page + 1, quiet };
}

export const MAX_LIST_PAGES = 60;

/** A list path with its page and size filled in. Digits only, or this refuses. */
export function listPath(template: string, page: number, size: number): string {
  if (!Number.isInteger(page) || page < 0 || !Number.isInteger(size) || size <= 0) {
    throw new Error(`not a page: ${page}/${size}`);
  }
  return template.replace("{page}", String(page)).replace("{size}", String(size));
}
/**
 * Whether Turo's answer to an account call means the session is live.
 *
 * Only 401 and 403 count as logged out. Anything else, a network failure or
 * a probe that could not run included, lets the work go ahead and fail in
 * its own words, rather than being stopped by a check that could not tell.
 */
export function sessionLooksLive(status: number | undefined | null): boolean {
  return status !== 401 && status !== 403;
}

// ---------------------------------------------------------------------------
// Sending an approved message
// ---------------------------------------------------------------------------
// Turo's own thread page sends with POST /api/v2/message/send, a form with
// `message` and `reservationId`, and the session's cookies; no CSRF header.
// Read from its bundled code, not from a recorded send. The answer is the
// message as stored, of which only its id is relied on here.

export const MESSAGE_SEND_PATH = "/api/v2/message/send";

/** Why a claimed message command cannot be sent as it stands, or null. */
export function messageProblem(command: {
  turo_trip_id: string | null;
  message?: string | null;
}): string | null {
  if (!command.turo_trip_id || !/^\d+$/.test(command.turo_trip_id)) {
    return "no Turo reservation to send to";
  }
  if (!command.message || !command.message.trim()) return "the message is empty";
  return null;
}

export interface MessageSendOutcome {
  status: number;
  /** The stored message's id, when Turo answered with one. */
  id?: string;
  /** Turo's own words when it refused, as its page would toast them. */
  error?: string;
}

/** What to report to the site: sent only when Turo gave the message an id. */
export function describeMessageSend(outcome: MessageSendOutcome): { ok: boolean; result: string } {
  if (outcome.status >= 200 && outcome.status < 300 && outcome.id) {
    return { ok: true, result: "sent on Turo" };
  }
  if (outcome.status === 401 || outcome.status === 403) {
    return { ok: false, result: "Turo refused it — the browser is not logged in to Turo" };
  }
  return {
    ok: false,
    result: `Turo did not take it (${outcome.status || "no answer"}${
      outcome.error ? `: ${outcome.error.slice(0, 200)}` : ""
    }) — nothing was sent`,
  };
}
