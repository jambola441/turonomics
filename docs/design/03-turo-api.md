# Turo's own API, as the pages use it

Observed 2026-10-05 with the extension's page probe, from a trip page and from
`reservation/<id>/reimbursement/invoice?invoiceId=<id>`. Shapes only — the
probe masks every value, so what follows is field names and value *kinds*.

The point of writing this down: the trip scraper matches on emotion class
names (`p.css-dbccrj-StyledText`) and reads a date range with no year in it.
These endpoints carry the same data typed, with ids, and in epoch millis.

Everything here is fetched with the session the browser already holds, so the
extension can call it directly. None of it needs a key.

**The pages are not server-rendered.** An earlier read of a broken probe said
they were: the trip page appeared to fetch nothing, so the data "must" have
shipped inside the document. It does not. With the probe's two bugs fixed — a
relative URL reported as the bare word `url`, and analytics beacons outranking
real calls because the filter read their query strings — the trip page shows
`/api/reservation/detail` plainly, and the only JSON in the document is 892
characters of schema.org markup for search engines. An absence reported by a
tool is a claim about the tool first.

## The two that matter

### `GET /api/reservation/detail?reservationId=<id>&oppTermsAware=true`

```
allowedToRequestReimbursement: bool
booking: {
  start:          {epochMillis, localDate, localTime}
  end:            {epochMillis, localDate, localTime}
  gracePeriodEnd: {epochMillis, localDate, localTime}
  cost, costWithCurrency: {amount, currencyCode}
  distanceLimit: {scalar, unit: MI, unlimited}, mileageLimit
  location: {address, city, state, latitude, longitude, timeZone, type: STREET}
  vehicleRegistration: {licensePlate, state, insuranceCardUrl}
}
odometerDetail: {
  checkInOdometerReading:  {scalar, unit: MI}
  checkOutOdometerReading: {scalar, unit: MI} | null
  distanceDriven, excessDistance, latestOdometerReading
  distanceOverageFee: {distance, money: {amount, currencyCode}}
}
cleaningRecord: {cleaned: bool, cleanedAt}
checkInParkingRecord, checkOutParkingRecord
created: {epochMillis, ...}, driverRole: HOST, endEditable: bool
cancellationPolicyType: NON_REFUNDABLE
id, messageCount, cohosts[], owner, +38 more
```

Three fields here replace guesses in this codebase:

**`booking.gracePeriodEnd`** is the free-cancellation deadline, and it is no
use at all for a late return. Measured across all 57 reservations on the live
account, every one of them falls *before the trip starts* — a cluster at
exactly 24 hours before pickup, and much larger negatives for bookings made
months ahead:

```
61311766: grace  -24.0h from start,  -86.0h from end
61838661: grace -873.5h from start, -938.0h from end
```

Written down because the first reading of this field was the opposite — "this
is the real boundary" — and building on it would have moved the toll window to
a day before the rental began. `GET /api/turo/grace` reports the offsets and
states the reading, so this is a measurement rather than an impression.

The toll matcher keeps `TOLL_OVERRUN_GRACE_MINUTES` as a **ceiling**, and Turo
does not appear to publish a return grace anywhere in this payload. What does
settle it is the fleet's own trackers: Bouncie reports engine state on every
poll, so the moment a car came to rest and stayed at rest is recorded already.
`ingest/returns.py` reads it, and narrows the window to the car's actual
return — see the note there for why it narrows only.

**`allowedToRequestReimbursement` is not the filing window**, whatever it
looks like. It was read that way and briefly made a hard gate, and against the
live account it is `false` for all 37 rentals — including one that was then
filed by hand, accepted, and charged to the guest an hour and a half later.
The gate answered "nothing to file" for the whole account while $1,218 sat
uncollected.

It is stored and reported, in case it starts meaning something legible, and
nothing is decided by it. The 90-day window from the help pages remains the
gate.

**`booking.vehicleRegistration.licensePlate`** identifies the car without
matching a nickname or guessing between two identical Corollas.

`+38 more` was not captured — the probe's key cap. Raised to 80, and it now
names what it drops, so the next run will say whether an *actual* check-out
time is in there. `odometerDetail.checkOutOdometerReading` being null on a
finished trip suggests some of these only fill in once the host checks out.

### `GET /api/v2/reservations/<id>/reimbursement/invoice/<invoiceId>`

```
invoiceId, reimbursementId
reimbursementStatus: str(34)          <- a long screaming-snake status
description, title
lineItems: [{
  id, type: TOLL_REIMBURSEMENT, title, description
  total: {amount, currencyCode}
  reimbursementLineItems: []
  evidenceImagesResponse: {images: [{imageId, step: TRIP_PHOTO,
                                     photographerDriverRole: HOST, ...}]}
}]
fees: []
total:           {amount, currencyCode}
totalBeforeFees: {amount, currencyCode}
tripInfo: {
  tripStart: {epochMillis, localDate, localTime}
  tripEnd:   {epochMillis, localDate, localTime}
  timeZone, distanceUnit: MI
  guestFirstName, hostFirstName, vehicleMakeModelYear
}
```

**`lineItems[].type`** is the charge type as an enum. The mail parser gets at
this with a regular expression over a label — `\btolls?\b`, and a list of
other words to refuse a label like "Tolls and fuel". `TOLL_REIMBURSEMENT` is
the same fact, stated.

**`totalBeforeFees` beside `total`** is the ×0.9 that the email shapes note
records as a mystery: $45.88 of additional distance totalling as $41.29.
`fees` is empty on this toll invoice, and `total` equals `totalBeforeFees`.
So Turo's cut is a fee on some charge types and not others, and it is itemised
rather than inferred. An invoice's toll line is gross either way, which is why
it reconciles against a statement and the total does not.

## Filing a reimbursement

Observed 2026-10-05 by watching a real toll invoice being filed for
reservation 58626257, with the extension's watch mode.

### `GET /api/reservations/<id>/reimbursement-options`

What may be claimed, and how much:

```
alreadyRequested: {amount, currencyCode}
maximumReimbursementPerTrip: {amount, currencyCode}
maximumReimbursementRequestAmount: int
options: [{
  itemType: TOLLS | TICKETS
  name, description, shortDescription, unit: CURRENCY
  reimbursementCalculationDto: {
    type:            TOLL_REIMBURSEMENT | TICKET_REIMBURSEMENT
    invoiceItemType: TOLL_REIMBURSEMENT | TICKET_REIMBURSEMENT
    reimbursementInputUnit: CURRENCY
    maxReimbursementAmount: {amount, currencyCode}
    hostEarningsCalculationDto: {hostEarningsTakeRate, hostEarningsUnitCost}
  }
}]
tripInfo: {tripStart, tripEnd, timeZone, guestFirstName, hostFirstName, …}
```

`hostEarningsTakeRate` is the ×0.9 that the email shapes note recorded as a
mystery, stated per item type rather than inferred from two invoices. The
three caps — `alreadyRequested`, `maximumReimbursementPerTrip` and
`maximumReimbursementRequestAmount` — are worth reading before filing rather
than after being refused.

**Tickets**, read off this endpoint for reservation 62005648 on 2026-12-12
(the live account, unmasked):

```
options[1]: {
  itemType: TICKETS, name: "Tickets", unit: CURRENCY
  reimbursementCalculationDto: {
    type: TICKET_REIMBURSEMENT, invoiceItemType: TICKET_REIMBURSEMENT
    reimbursementInputUnit: CURRENCY, reimbursementUnitCost: {amount: 1}
    maxReimbursementAmount: {amount: 10000}, suggestedAmount: null
  }
  reimbursementOptionAmountDtos: [], reimbursementLineItems: []
}
```

An amount and evidence, like tolls: no citation number or date field of its
own. Turo's description asks that the evidence show the date, time, location
and plate or VIN. `file_ticket` sends the toll request's shape with
`itemType: TICKETS` (`TICKET_ITEM_TYPE` in `extension/src/turo.ts`); a ticket
request itself had not been seen on the wire when that was written, so if Turo
wants more, the first filing fails at the request stage with Turo's status in
the message and nothing is recorded as filed. The form's own bundle
(`load.*.js` on resources.turo.com, the one chunk that mentions
`mediaEvidenceUuids`) was found but not read.

### Ticket evidence

The photos for a ticket claim are the city's own (notice, camera frames, plate
close-up), uploaded per ticket to the books first and sent to Turo as they are:

```
curl -H "Authorization: Bearer $TOLLS_TOKEN" \
  -F files=@<summons>-notice.jpg -F files=@<summons>-exhibitA.jpg ... \
  https://<api>/api/tickets/<ticket_id>/evidence
```

`tickets` lists each ticket's id and how many photos it has. The extension
reads them back from `GET /api/tickets/evidence/<id>` when it files.

### `POST /api/v3/reimbursement/<reservationId>/request`

```
sent: {
  items: [{
    amount: num                     # dollars, not cents
    itemType: TOLLS                 # from reimbursement-options
    invoiceItemType: null           # null on the wire, despite the options
    mediaEvidenceUuids: [uuid]      # evidence, uploaded beforehand
  }]
  message: str                      # the host's note to the guest
  automatedTollTransactionsDto: {transactionUuids: []}
  automatedOnTripEVTransactionsDto: null
  evPostTripRechargingBatteryLevelsDto: null
}
-> {messageUuid: uuid, reimbursementId: int}
```

**`v3`, read directly, and not the `v2` the page's other calls use.** The
operator filed 58426608 by hand with the watch running, and the report showed
`POST /api/v3/reimbursement/<digits(8)=the one in the page url>/request -> 200`.
On the same page, `/api/v2/driver/detail` and
`/api/v2/reservations/<id>/reimbursement/invoice` were fetched. Turo versions
each route separately.

How this got wrong twice is worth keeping:

* It was first hard-coded as `us`, from a masked `/api/<str(2)>/…`, and 404'd.
* The extension then read the segment from whatever the page had fetched. A
  filing page never fetches the filing route before somebody files, so the
  only versioned calls it could find were the `v2` ones. That 404'd too, as
  `/api/v2/reimbursement/58426608/request`.
* The operator's reading of `en` was the page URL, `turo.com/us/en/…`, not the
  API path.

So the path is now a constant (`reimbursementRequestPath` in
`extension/src/turo.ts`), and the id in it is the reservation id. If Turo moves
the route to `v4`, the filing fails with the path named in the message, and a
watch report on a hand filing will show the new one.

Two things to note before building on this.

**`mediaEvidenceUuids` comes from a separate upload**, observed on the second
run:

```
POST /api/reservation/image                       # multipart, same origin
  sent: {file: <file image/png 92579 bytes>, reservationId: int}
-> {uuid, imageId, step: TRIP_PHOTO, photographerDriverRole: HOST, success}
```

The `uuid` from that response is what goes in `mediaEvidenceUuids`. So filing
is two calls, in order: upload, then request. No presigned storage host and no
separate media service — the guess that the upload must have gone off-origin
was wrong, though the widened write filter it prompted is worth keeping.

Note the image is uploaded as `step: TRIP_PHOTO`, the same bucket as the
check-in photos, rather than as anything invoice-specific. Evidence is a trip
photo that a reimbursement happens to point at.

### What the evidence image shows

The image uploaded above is rendered by `ingest/evidence.py`: a table of the
crossings, and, when the car's tracker has data, a small drawing per plaza of
where the tracker was near it (`ingest/evidence_map.py`). Decisions behind the
drawing, because the sheet goes to a guest and to Turo:

* **Local only.** Each leg of the route is clipped to a 1.2 km circle around the
  plaza before anything is drawn; the rest of the trip is not in the data the
  renderer receives. A guest's whole route is theirs.
* **The claim is "came within N m", not "was there at that minute".** A drive's
  GPS points carry no timestamps, so nothing can say when the car was at the
  plaza. The red marker is the plaza's position, labelled as such.
* **Tighter than the circle.** An inset is drawn only if the tracker came within
  1 km. Track between 1 and 1.2 km is in the circle but is not evidence of
  having passed.
* **No guessed plazas.** High and medium confidence only, never a zone's middle;
  a medium plaza is labelled "position approximate".
* **A charging zone by the drive that went in** (`ingest/crz.py`). A CRZ line
  names no gantry, so it is matched to the drive under way at the time (start to
  end, ten minutes either side), and the inset is centred where that drive
  crossed into the zone, with the zone shaded and its edge dashed. The caption
  says "drive 10:00–10:30 AM entered the zone here", or "began inside the zone".
  No drive at the time, or one that never went in, leaves the charge a row. The
  outline is the MTA's own (data.ny.gov `srxy-5nxn`, "Central Business District
  Geofence"): its first polygon is the zone with the FDR Drive and West Side
  Highway already left out, and the others are those highway strips.
* **No data, no inset.** No tracker, Bouncie not answering, an unknown plaza or
  any error building the picture leaves that sheet as the plain table. A toll
  invoice never fails to draft for want of a map.
* Stored telemetry (a fix every few minutes) is described as such, not as a GPS
  track. At most six plazas are drawn (two to a row, 340 by 190 px each) and the
  sheet says how many it left out.

**Roads under the track** (`ingest/osm_roads.py`). A track on a blank square does
not say that a plaza is on a bridge approach, so the major roads inside each
circle are drawn faintly beneath it, with up to three names laid along them.

* From OpenStreetMap's Overpass API (`OVERPASS_URL` to point at another
  instance), one small query per plaza, **kept in `map_cache`** for 180 days: the
  roads around a plaza do not change between filings and the public servers ask
  for light use. A failed fetch is never cached.
* **Never at the invoice's expense.** Misses are fetched in parallel under a
  12 s deadline (8 s per request). Slow, down, or any error: no roads, the inset
  is drawn as it was, and the next filing asks again.
* Motorway to tertiary only. A name is drawn only if it fits along the road
  (OpenStreetMap cuts a road into a way per block, so the road's whole length in
  view counts), stays off the plaza marker and is never upside down. Everything
  is clipped to the circle, so a label cannot run out over a caption.
* The data is ODbL, which requires saying so: the sheet carries "Roads:
  (c) OpenStreetMap contributors" whenever roads are drawn.
* Tests never reach the service: `tests/conftest.py` stubs the fetch.

**`automatedTollTransactionsDto.transactionUuids` was empty** on a manual
filing. Turo evidently has its own automated toll feed, and those uuids are
presumably its transactions rather than ours. Filing with an empty list and an
amount works, which is the path this app would take.

## Also present

| endpoint | carries |
|---|---|
| `GET /api/<version>/feeds/conversation?page&itemsPerPage` | paginated reservations: `id`, `statusCode: BOOKED \| COMPLETED`, `booking`/`request`/`interval`/`cancelledRequest` start+end, `vehicle` with `licensePlate` and `vin`, `renter`, `location`, plus `numPages` |
| `GET /api/<version>/reservation/conversation?reservationId` | the whole message thread: `authorDriverRole: HOST \| GUEST`, `sentTime`, `sentTimeZone`, `text`, attached `media.images[]` |
| `GET /api/reservation/photos?reservationId` | 39 trip photos with `step: TRIP_PHOTO \| OWNER_CHECK_IN` and `imageType: ODOMETER` |
| `GET /api/me` | the host: `driverRoles`, `driverLicenseStatus`, `alerts.searchExcludedVehicleIds` |
| `GET /api/reservations/<id>/my-role` | `driverRole` |
| `GET /api/sse/auth?recipientId` | a token for `sse.turo.com/drivers/<id>/events`, a live event stream |
| `GET /api/properties/<locale>` | app config |
| `GET /api/feature-flags?platform` | 122 flags as `{name, treatment: on \| off}` |

Two of these are worth more than they look.

**The conversation feed is the trip enumeration.** It is paginated and it
carries the reservation with four different start/end pairs —
`request`, `booking`, `interval` and `cancelledRequest`. Email only ever shows
one of them, and which one is not stated. A modified trip is exactly where
those pairs disagree.

**`sse.turo.com/drivers/<id>/events`** is a live stream, authorised by a token
this endpoint hands out. The alerting in this app polls Gmail every ten
minutes; this is where a guest message actually arrives from.

## What reads it

`extension/src/background.ts` holds `pullTuro`, and it holds no policy: it asks
`GET /api/turo/wanted` which reservations to fetch and which route to fetch
them from, fetches each with the page's own session, and posts the bodies back
to `POST /api/turo/details` unmodified.

Everything those bodies mean is decided in `ingest/turo_detail.py`, where
`npm test` is not needed to run it. That split is on purpose: a change in
Turo's shape is then a change to one Python module with tests against the
observed payload, rather than to a TypeScript file that has to be rebuilt and
side-loaded before anyone can see whether it worked.

Turo's booking times win over the email's, which is the whole reason for
pulling: email states a trip's times as they were when it was sent, and nothing
re-states them when a guest extends. Each change is reported rather than
applied quietly, and a change re-runs toll attribution.

### Invoices the email did not break down

The "has been charged" email links the receipt rather than the invoice and
often gives only a total. A rental carrying one of those cannot be filed for:
Austin's 59077848 had $140.40 charged that way beside $40.71 of crossings, and
nothing here could say the $140.40 was not those tolls. Next-draft skips such a
rental and the ledger calls it "check Turo's invoice".

The pull reads them. `GET /api/turo/wanted` lists `invoices` — reservation and
invoice id pairs for invoices with no readable toll line — and the
`invoice_path` to fetch each from. The extension also adds the invoice page
that is open, because an invoice seen only through the charged email has no id
the API knows: opening it on Turo and pressing Pull is how that one is read.
Bodies go to `POST /api/turo/invoices` unmodified.

That was the first version. The pull now finds them unaided, from the invoice
hub Turo shows each trip's invoices on:

```
GET /api/reservations/<id>/invoice-hub
  sections: [{type: RESOLVED, invoices: [{invoiceId, amount: {amount: int},
              status: PAID, title, type: INCIDENTAL, invoiceLabel, description}]}]
```

Only trips whose reservation detail lists `VIEW_INVOICE_HUB` in
`reservationActions` are asked for one — `POST /api/turo/details` answers with
those as `invoice_hubs`. The hubs go to `POST /api/turo/hubs`, which answers
with the invoices worth reading: any it has no row for under that invoice id,
and any whose row still cannot say what share was tolls. An invoice already
answered is not fetched again. The hub's `amount` is an integer where the
invoice page's is dollars; nothing relies on it until its unit is confirmed.

`ingest/turo_invoice.py` takes the toll share from `lineItems[].type`, never
the title. It matches the invoice to the mail's row by either Turo id, then —
only for a row with no lines — by total, and refuses to guess between two such
rows of one amount. A toll line learned this way stamps as asked the crossings
imported before the invoice was first seen, and ticks them off if it was
charged. An invoice the mail never saw is recorded as filed, not charged,
because `reimbursementStatus` has not yet been read unmasked; the response
reports every status it sees until it has.

### The receipt

```
GET /api/reservation/<id>/receipt
  earningLineItems:       [{label, value, receiptLineItemType}]
                          fees taken off (CURRENCY_NEGATIVE, value "-$x.xx") and
                          one typed TOTAL_EARNED
  reimbursementLineItems: [{label, value, receiptLineItemType: CURRENCY_POSITIVE}]
  costDetailLineItems, depositLineItems, refundLineItems, disputes,
  reimbursementPaymentDetailLineItems, reimbursementTotalLineItem  (null on the
  trip probed), tripStart/EndBlock, titleLineItem, vehicleMakeModel
```

The reservation detail's `receiptAvailable` says whether there is one. The probe
masks text, so the labels were seen by length only; nothing depends on their
wording beyond `names_tolls`, the test the email path already uses for a toll
line.

The pull reads the receipts of rentals with a reimbursement that is not yet
charged (re-read after a day), and a few never-read ones each time so the rest
fill in over several pulls (`BACKFILL_PER_PULL`). Bodies go to
`POST /api/turo/receipts` unmodified and are kept on the trip
(`trip.turo_receipt`), shown on the trip view as what reached the host.

One inference is made from it, and it is deliberately narrow. An invoice that is
not yet charged, with a readable toll line, is marked charged when the receipt
has a *reimbursement line naming tolls for exactly that amount*, one receipt
line per invoice. The invoice's status word is not consulted: `ACCEPTED` has
been seen before the guest was charged, and nothing in the mail links every
charge back to its invoice. Crossings are then ticked off by the same coverage
test as for a charged email. A bigger line, a smaller one, or a line not about
tolls settles nothing.

Not yet known: whether a receipt can list a reimbursement that has been
accepted but not yet collected. If it can, the exact-match rule would mark an
invoice charged early. The first pull that reads a receipt for a known-unpaid
invoice will say.

## Driving it from the site

The site cannot call Turo; only the operator's browser holds the session. So
the invoices page queues commands — **Pull from Turo**, and **File** on a
ledger row — at `POST /api/commands`, and the extension runs them:

* An offscreen document (`extension/offscreen.html`) pings the service worker
  every five seconds, which keeps it awake and makes it ask
  `POST /api/commands/claim` for work. A thirty-second alarm sits behind it
  and recreates the document if Chrome closes it.
* A claim takes the oldest queued command under a row lock that skips locked
  rows, so two browsers never run one. It is also the check-in the site reads
  to say whether an extension is listening.
* The command runs in an open Turo tab, or a background one opened for it and
  closed after. The answer goes to `POST /api/commands/<id>/done` — the same
  one line the popup would show.

Filing from the site follows the ledger's rule twice: a File command is only
queued for a rental next-draft would file, and the extension checks the
draft's `fileable` again when it runs. A second click while one is waiting
returns the same command. A filing claimed and never answered is marked
abandoned after ten minutes and never re-run: it may have filed and lost its
answer, and running it again would ask the guest twice.

## Every reservation, from Turo's own lists

Trips used to enter the database only through Turo's email, and the pull only
refreshed trips already on file — so the account's history before the mail
backfill (July 2026) was missing. Turo's Trips page lists them itself:

```
GET /api/v2/feeds/trip-history?driverRoles&itemsPerPage&page
  tripHistoryFeeds: {list: [{month: {month, year}, trips: [
    {id, booking: {start, end}, interval, request, cancelledRequest,
     statusCode: COMPLETED | CANCELLED, statusSummary, renter, owner,
     vehicle: {id, registration: {licensePlate}, vin}, location}]}],
  numPages}
GET /api/v2/feeds/upcoming-trips?appMode
  upcomingTripItems: [{reservationId, interval, actor, vehicle,
                       upcomingTripFeedItemType: OWNER_TRIP_START | OWNER_TRIP_END}]
```

The probe masked the query values; `RESERVATION_LISTS` in `routers/turo.py`
holds the reading of them, served to the extension so a correction needs no
rebuild. The pull reads each list first, posting every page to
`POST /api/turo/reservations`, which adds any reservation not on file — on the
car matched by Turo's listing id, then plate, then VIN, and reported rather
than guessed when none matches. Pages are read until two in a row add nothing
new, since nothing says whether Turo counts pages from 0 or 1. The detail and
invoice reads then cover the new trips like any other.

The inbox's `/api/v2/feeds/conversation` carries the same reservation shape,
but it is a list of message threads, so a rental nobody wrote about is not in
it. It is not used.

## The trip view

`GET /api/trips/<id>/view` is one rental, both sides: Turo's reservation detail
— kept whole on the trip as `turo_detail` at each pull, with the fields a
person reads first picked out — its invoices with Turo's own status (each
invoice page kept as `turo_body`), our crossings and what became of each, the
ledger's row, and the commands the site sent about it. It is behind the token,
unlike the lists, because Turo's detail names the guest and the pickup
address. The site's trips page lists Turo and off-platform rentals together
and is where off-platform ones are added.

The pull also reads each trip's photos and message thread, the two other
calls a reservation page makes —
`GET /api/reservation/photos?reservationId` (`images[]`: `step`, who took it,
`takenAtTime`; ids, no image URL) and
`GET /api/v2/reservation/conversation?reservationId` (messages with author
role, time, text and attached images). Kept whole on the trip; read once a
trip has started and again until five days after it ends, never-read first.
Photos are counted by step in the view until their URL pattern is known.

`GET /api/trips/<id>/map` draws where the car went and where each toll was
charged (`ingest/trip_map.py`). The route is the car's Bouncie drives over the
rental (`/v1/trips`, a week at a time, Bouncie's limit), falling back to the
positions the poller stored. A crossing goes at its plaza where
`ingest/plazas.py` knows it — researched from the agencies' plaza lists and
OpenStreetMap's gantries, a source on every row — matched on the statement's
agency where the code is ambiguous ("17" is the Thruway's Newburgh exit and the
Turnpike's Secaucus one). A plaza this app does not know is listed, not placed.

An earlier version estimated where the car was at the moment of charge by
splitting a drive's duration evenly along its track. Traffic and stops made
that miles wrong, and the operator called it, rightly, worse than useless; it
is gone. The route checks plazas without timing instead: one more than 3 km
from anywhere the car drove during the rental is flagged, since the code
probably means another plaza.

After filing, the extension reads that rental's invoice hub at once. The
filing is recorded under Turo's reimbursement id and Turo's email arrives keyed
by the invoice id; reading the hub ties the two together before the email
lands, so it is not counted as a second invoice.

## What this does not answer

- Whether a check-out *time* (as opposed to an odometer reading) is in the
  `+38 more` of reservation detail. Still unanswered: the two clean reports
  were taken on 1.3.0, before the probe started naming the keys it drops.
- How an invoice is filed. The invoice page here is a finished invoice; the
  filing form is a different route, and its POST has not been observed.
- Whether the conversation feed lists reservations with no messages.
