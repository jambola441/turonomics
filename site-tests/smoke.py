"""Render the pages in a real browser and assert they still work.

Every UI change in this project has been checked by loading the page, clicking
through it and looking — and nothing in CI did any of that, because the
workflows are path-filtered to ``api/**`` and ``extension/**``. The whole web
UI had no automated coverage at all.

This is the cheap version of what was being done by hand: serve the page
against a stub API, drive it, and fail on a console error or a section that
did not render. It will not catch a sentence that reads badly — only a person
looking at it will — but it catches the class of thing that makes the page
blank, which is worse and easier to miss.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

import stub_api
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
API = "http://127.0.0.1:8910"
SITE = "http://127.0.0.1:8909"


def _money(cents: int) -> str:
    """The same string the page should render, derived independently.

    Deliberately not the page's function: the thing worth checking is that
    integer cents and the rendered dollars agree, and a shared helper would
    make any disagreement invisible.
    """
    return f"${cents // 100:,}.{cents % 100:02d}"


def _wait_for(url: str, *, tries: int = 40) -> None:
    for _ in range(tries):
        try:
            urllib.request.urlopen(url, timeout=1)
            return
        except Exception:  # noqa: BLE001 - still starting
            time.sleep(0.25)
    raise RuntimeError(f"{url} never came up")


def main() -> int:
    stub = subprocess.Popen([sys.executable, str(Path(__file__).parent / "stub_api.py")])
    site = subprocess.Popen(
        [sys.executable, "-m", "http.server", "8909", "--bind", "127.0.0.1"],
        cwd=ROOT / "docs",
    )
    failures: list[str] = []
    try:
        _wait_for(f"{API}/api/commands")
        _wait_for(f"{SITE}/fleet/")

        with sync_playwright() as pw:
            # CI installs its own chromium; this container ships one at a
            # fixed path and no downloader. One env var covers both.
            executable = os.environ.get("PLAYWRIGHT_CHROMIUM") or None
            browser = pw.chromium.launch(executable_path=executable)
            page = browser.new_page(viewport={"width": 390, "height": 1200})

            # Hermetic: nothing but the stub and the site. Web fonts and map
            # tiles are somebody else's uptime, and a test that fails when
            # Google is slow is a test people learn to ignore.
            page.route(
                "**/*",
                lambda route: route.continue_()
                if "127.0.0.1" in route.request.url
                else route.abort(),
            )

            errors: list[str] = []
            # An uncaught exception is always ours. A console message about a
            # resource is not: the blocked externals above produce one each,
            # and so would a flaky CDN. Conflating the two is how a smoke test
            # becomes noise and stops being read.
            page.on("pageerror", lambda e: errors.append(f"uncaught: {e}"))
            page.on(
                "console",
                lambda m: errors.append(f"console: {m.text}")
                if m.type == "error" and "Failed to load resource" not in m.text
                else None,
            )
            page.goto(f"{SITE}/fleet/?api={API}", wait_until="domcontentloaded")
            page.wait_for_timeout(800)

            def check(name: str, condition: bool) -> None:
                print(f"  {'ok  ' if condition else 'FAIL'}  {name}")
                if not condition:
                    failures.append(name)

            # The token is asked for in the shell's settings panel, never with
            # window.prompt: a browser that blocks prompts used to show only
            # "prompt() is not supported". True if the panel was there to fill.
            def give_token(token: str = stub_api.TOLLS_TOKEN) -> bool:
                panel = page.locator("#tn-settings[open]")
                try:
                    panel.wait_for(timeout=3000)
                except Exception:
                    return False
                page.fill("#tn-token", token)
                page.click("#tn-save")
                page.wait_for_timeout(600)
                return True

            def nav_ok(current: str) -> bool:
                links = page.locator(".tn-nav a")
                here = page.locator('.tn-nav a[aria-current="page"]')
                return links.count() == 4 and (
                    here.count() == 1 and here.inner_text().lower() == current
                    if current else here.count() == 0)

            # Where every car is and who has it: the page asks for the token
            # before it shows any of it.
            check("the fleet page asks for the token before showing the cars",
                  page.locator(".chip").count() == 0 and give_token())
            page.wait_for_timeout(600)
            check("the fleet page has the same nav as the others", nav_ok("fleet"))
            # Tiles are blocked here, so none ever paints: the map says it is
            # loading rather than sitting there dark and empty.
            check("the map says it is loading until a tile arrives",
                  page.locator("#map .map-wait").is_visible())

            check("the error banner is not showing", page.locator("#err").is_hidden())
            check("every vehicle has a chip", page.locator(".chip").count() == 3)
            check("the selected car has a name", page.locator(".name").count() >= 1)
            check("tasks render", page.locator(".task").count() == 2)
            check("an assigned task names who has it, and an unassigned one nobody",
                  page.locator(".task .t-who").all_inner_texts() == ["Sam"])
            check("a guest note renders", page.locator(".note-guest").count() == 1)
            check("the alerts button renders", page.locator("#alerts").count() == 1)

            # Ticking a task must re-render from the response, not silently fail.
            page.locator(".task").first.click()
            page.wait_for_timeout(600)
            check("ticking a task does not break the page", page.locator("#err").is_hidden())

            # "Where to?" is the one section fetched on demand.
            page.locator(".chip").first.click()
            page.wait_for_timeout(400)
            if page.locator(".where-btn").count():
                page.locator(".where-btn").click()
                page.wait_for_timeout(600)
                check("spot suggestions render", page.locator(".spot").count() == 3)
                check(
                    "two blocks of one street are told apart by their cross streets",
                    page.locator(".spot .s-between").count() == 3
                    # text_content, not inner_text: the cross streets are
                    # styled lowercase, and inner_text returns what the CSS
                    # renders rather than what the markup says. The first
                    # version of this check failed on a page that was correct.
                    and "PLAZA STREET" in (page.locator(".spots").text_content() or ""),
                )
                spots = page.locator(".spots").text_content() or ""
                check(
                    "each block says how many moves it would cost, a free one first",
                    page.locator(".spot .s-free").all_inner_texts()[0].startswith(
                        "no move needed")
                    and page.locator(".spot .s-moves").count() == 2
                    and "1 move · first" in spots,
                )
                check(
                    "the counts say what they are counted until, and staying put is costed",
                    "Counted until the next pickup" in spots
                    and "Staying put: 2 moves" in spots,
                )
                check(
                    "the 'no space guarantee' caveat is shown",
                    page.locator(".spots .caveat").count() >= 1,
                )

            # The visit plan is fetched on demand too, and is about the whole
            # fleet, whichever car is selected.
            page.locator("[data-visits]").click()
            page.wait_for_timeout(600)
            visits = page.locator(".visits").text_content() or ""
            check("the visit plan renders each visit", page.locator(".visit").count() == 2)
            check("the totals are set beside a visit per task",
                  "2 visits, about 2h 30m, $75.00" in visits
                  and "instead of 3 visits, about 2h 55m" in visits)
            check("a late visit says to go now and a timed one gives its window",
                  page.locator(".visit.late .v-when").count() == 1
                  and "already late" in (page.locator(".visit.late").text_content() or "")
                  and "Start from" in (page.locator(".visit:not(.late)").text_content() or ""))
            check("a visit names its cars, who it is for and its tasks",
                  "Jimmy, Jolene" in visits and "Sam" in visits
                  and page.locator(".visit:not(.late) .v-task").count() == 2)
            check("a car with no confirmed side and a task that cannot be done are said",
                  page.locator(".visits .v-flag").count() == 2
                  and "Jade: side of the street not confirmed" in visits
                  and "Wipers: not planned" in visits)
            check("the plan says its figures are estimates",
                  "estimates" in (page.locator(".visits .caveat").text_content() or ""))
            # A plan is thrown away when what it was built from changes.
            page.locator(".task").first.click()
            page.wait_for_timeout(600)
            check("ticking a task drops the plan and offers to ask again",
                  page.locator(".visits").count() == 0
                  and page.locator("[data-visits]").count() == 1)

            # Switching cars must not throw on the one with no tracker.
            for index in range(page.locator(".chip").count()):
                page.locator(".chip").nth(index).click()
                page.wait_for_timeout(250)
            check("no uncaught errors anywhere in that journey", not errors)

            # The run sheet collapses to its handle so the map can have the
            # screen. Hidden, not removed: the vehicle panel must survive a
            # round trip, and the button has to say what state it is in.
            # The journey above ends on the car with no tracker, which has no
            # tasks to find afterwards; start from one that does.
            page.locator(".chip").first.click()
            page.wait_for_timeout(250)
            sheet_height = lambda: page.locator("#sheet").bounding_box()["height"]
            open_height = sheet_height()
            page.locator("#grab").click()
            page.wait_for_timeout(300)
            check(
                "collapsing hides the vehicle panel",
                page.locator("#sheet-body").is_hidden()
                and page.locator("#grab").get_attribute("aria-expanded") == "false"
                and sheet_height() < open_height / 4,
            )
            page.locator("#grab").click()
            page.wait_for_timeout(300)
            check(
                "expanding brings it back intact",
                page.locator("#sheet-body").is_visible()
                and page.locator("#grab").get_attribute("aria-expanded") == "true"
                and page.locator(".task").count() >= 1,
            )

            # The pages after this one test asking for the token themselves.
            page.evaluate("localStorage.removeItem('turonomics.tolls.token')")

            # ---- the tolls page -------------------------------------------
            # Its own page on purpose: reconciling a statement is a monthly
            # back-office sit-down, not the thing the run sheet is for.
            tolls = stub_api.TOLLS
            total = sum(t["amount_cents"] for t in tolls)
            owed = sum(t["amount_cents"] for t in tolls if not t["recovered_at"])
            loose = sum(t["amount_cents"] for t in tolls
                        if not t["trip_id"] and not t["outside_label"])
            outside = sum(t["amount_cents"] for t in tolls
                          if not t["trip_id"] and t["outside_label"])

            # One handler for both kinds of dialog the page raises, routed by
            # type. Two handlers do not work: Playwright calls every one that
            # is registered and the first to act wins, so a blanket "accept"
            # for the token prompt silently confirmed the delete as well — and
            # the test for cancelling a delete passed a page that had deleted.
            confirm_answers: list[bool] = []

            prompts: list[str] = []

            def dialog(d) -> None:
                if d.type == "prompt":
                    prompts.append(d.message)
                    d.dismiss()
                elif confirm_answers.pop(0) if confirm_answers else False:
                    d.accept()
                else:
                    d.dismiss()

            page.on("dialog", dialog)

            page.goto(f"{SITE}/tolls/?api={API}", wait_until="domcontentloaded")
            check("the token is asked for in the settings panel", give_token())
            page.wait_for_timeout(700)

            check("the tolls error banner is not showing", page.locator("#err").is_hidden())
            check("the tolls page has the shared nav", nav_ok("tolls"))
            open_count = sum(1 for t in tolls if not t["recovered_at"])
            check("it opens on the open crossings, the work",
                  page.locator(".toll").count() == open_count < len(tolls))
            page.locator("#f-loose").click()
            check("'no rental' shows the crossings nobody can be billed for",
                  page.locator(".toll").count() == sum(
                      1 for t in tolls if not t["trip_id"] and not t["outside_label"]))
            page.locator("#f-all").click()
            check("every crossing is listed", page.locator(".toll").count() == len(tolls))
            check("the charged total is the sum of the cents",
                  page.locator("#s-total").text_content() == _money(total))
            ledger = stub_api._ledger_payload()
            check("what is to bill is the ledger's collectable money, not every open crossing",
                  page.locator("#s-bill").text_content() == _money(ledger["collectable_cents"])
                  and page.locator("#s-bill").text_content() != _money(owed))
            check("and what Turo was asked for is apart from it",
                  page.locator("#s-wait").text_content() == _money(ledger["awaiting_cents"]))
            check("distance past the window is counted as lost, apart from tolls",
                  page.locator("#s-lost").is_visible()
                  and "$93.33 additional distance" in page.locator("#s-lost").inner_text()
                  and " tolls" not in page.locator("#s-lost").inner_text())
            check("unattributed money is reported apart from recoverable money",
                  page.locator("#s-loose").text_content() == _money(loose))

            # A crossing billed to a guest because the car came back late is
            # an inference about whose money it is, so it is shown as one
            # rather than appearing as an ordinary attribution.
            over = page.locator(".t-over")
            check("a late return is billed but labelled",
                  over.count() == 1 and "late return" in (over.first.text_content() or ""))
            check("and says how far over it ran",
                  "34m" in (over.first.text_content() or ""))

            # Off-platform rentals: the place an unattributed crossing leads.
            check("recorded rentals are listed",
                  page.locator(".rental").count() == len(stub_api.TRIPS))
            check("a rental that caught no tolls is called out",
                  page.locator(".r-tolls.none").count() == 1)

            page.locator("#r-car").fill("Jerry")
            page.locator("#r-from").fill("2026-10-04T13:00")
            page.locator("#r-to").fill("2026-10-04T18:00")
            page.locator("#r-save").click()
            page.wait_for_timeout(700)
            check("recording a rental reports what it attributed",
                  "2 tolls now attributed" in (page.locator("#r-result").text_content() or ""))

            # Removing one is confirmed, like removing a toll: it unbills a
            # guest rather than just tidying a list.
            rentals_before = page.locator(".rental").count()
            confirm_answers.append(False)
            page.locator(".rental").first.locator(".drop").click()
            page.wait_for_timeout(400)
            check("cancelling keeps the rental",
                  page.locator(".rental").count() == rentals_before)
            confirm_answers.append(True)
            page.locator(".rental").first.locator(".drop").click()
            page.wait_for_timeout(700)
            check("confirming removes it",
                  page.locator(".rental").count() == rentals_before - 1)

            # An unattributed crossing shows how far it sits from the nearest
            # rental, which is the difference between "the guest was still
            # driving" and "that was one of mine".
            check("the nearest rental is offered as a hint",
                  page.locator(".t-near").count() == 1)
            hint = page.locator(".t-near").first.text_content() or ""
            check("the hint says how long and which way",
                  "20m" in hint and "after" in hint and "Dylan" in hint)
            check("the hint is not phrased as an attribution",
                  "probably" not in hint.lower() and "owes" not in hint.lower())

            # A crossing on a car outside the fleet is labelled, kept out of the
            # chase-this figure, and still counted in what the account paid.
            note = page.locator("#outside-note")
            check("money outside the fleet is reported apart",
                  note.is_visible() and _money(outside) in (note.text_content() or ""))
            check("and named, so it is recognisable next month",
                  "Mum's car" in (note.text_content() or ""))
            check("an outside crossing is not shown as a gap",
                  page.locator(".t-who.outside").count() == 1
                  and page.locator(".t-who.loose").count()
                      == sum(1 for t in tolls
                             if not t["vehicle_nickname"] and not t["outside_label"]))

            # $2.01 is the amount that int(2.01 * 100) turns into 200. It cost
            # a cent on 137 of the first 2000 amounts when the importer did
            # that, and it would do the same here if the page divided floats.
            ledger_text = page.locator(".ledger").text_content() or ""
            check("a $2.01 crossing renders as $2.01", "$2.01" in ledger_text)
            check("four figures get a thousands separator", "$1,234.56" in ledger_text)

            # The whole reason this card exists: a tag nobody has bound bills
            # to nobody, and the operator cannot fix that from a number they
            # cannot read in full.
            # A labelled tag is not an unbound one: it belongs to a car that is
            # not in this fleet and never will be, so it must not appear here.
            expected_tags = sorted({t["transponder_id"] for t in tolls
                                    if t["transponder_id"] and not t["vehicle_nickname"]
                                    and not t["outside_label"]})
            check("unbound transponders are called out",
                  page.locator("#unknown-wrap").is_visible()
                  and page.locator(".tag").count() == len(expected_tags))
            tag_text = page.locator("#unknown-tags").text_content() or ""
            check("each unbound tag is shown in full",
                  all(tag in tag_text for tag in expected_tags))
            env_text = page.locator("#unknown-env").text_content() or ""
            check("the env var line is ready to paste",
                  env_text.startswith("EZPASS_TAGS=")
                  and all(tag in env_text for tag in expected_tags))

            # Ticking must re-render from the response.
            first_open = next(t for t in tolls if not t["recovered_at"])
            row = page.locator(".toll").filter(
                has=page.locator(f'.t-amt:text-is("{_money(first_open["amount_cents"])}")')
            ).first
            row.locator(".tick").click()
            page.wait_for_timeout(600)
            check("the row it was ticked on is shown as done",
                  page.locator(".toll.done").count() == 2)

            # And untick, so the stub is left as it was found and the undo
            # path is covered.
            row.locator(".tick").click()
            page.wait_for_timeout(600)
            check("unticking puts it back",
                  page.locator(".toll.done").count() == 1)

            page.locator("#f-owed").click()
            page.wait_for_timeout(200)
            check("the 'to recover' filter hides what was billed back",
                  page.locator(".toll").count() == len(tolls) - 1)
            page.locator("#f-all").click()
            page.wait_for_timeout(200)

            statement = Path(tempfile.mkdtemp()) / "activity.csv"
            statement.write_text(
                '"Lane Txn ID","Tag/Plate #","Agency","Entry Plaza","Exit Plaza",'
                '"Class","Date","Exit Time","Amount"\n'
                '"1"," 99900000001","NYSTA","15","19","2L","12/29/2025",'
                '"05:13:32 PM","$-2.01"\n'
            )
            page.locator("#file").set_input_files(str(statement))
            page.wait_for_timeout(700)
            check("uploading a statement reports what it read",
                  "9 rows read" in (page.locator("#import-result").text_content() or ""))

            # Removing a crossing is confirmed, unlike the tick: a mis-tap
            # loses money the operator was owed.
            before = page.locator(".toll").count()
            confirm_answers.append(False)
            page.locator(".toll").first.locator(".drop").click()
            page.wait_for_timeout(500)
            check("cancelling the confirm keeps the crossing",
                  page.locator(".toll").count() == before)

            confirm_answers.append(True)
            page.locator(".toll").first.locator(".drop").click()
            page.wait_for_timeout(700)
            check("confirming removes it", page.locator(".toll").count() == before - 1)
            check("and the charged total drops with it",
                  page.locator("#s-total").text_content() != _money(total))

            page.locator("#rematch").click()
            page.wait_for_timeout(600)
            check("re-matching says when nothing changed",
                  "Nothing changed" in (page.locator("#import-result").text_content() or ""))

            # Nothing above would have worked without the token, but assert it
            # from the server's side too: the page could have been handed a 401
            # on each write and shown a stale figure.
            seen = json.loads(urllib.request.urlopen(f"{API}/seen-auth").read())["seen"]
            # Every write above: recording a rental, removing one, the tick,
            # the untick, the toll delete, the upload, the re-match. An exact
            # count rather than a floor, so an extra write nobody meant to add
            # shows up here — and the two cancelled confirms must not appear at
            # all, because a dismissed confirm must not reach the API.
            check(f"the page sent the token on every write (saw {len(seen)})",
                  seen == [stub_api.TOLLS_TOKEN] * 7)

            # And a rejected token must be forgotten, or the page asks nobody
            # and fails the same way forever.
            page.evaluate("localStorage.setItem('turonomics.tolls.token', 'wrong')")
            page.locator("#rematch").click()
            page.wait_for_timeout(600)
            check("a rejected token is shown as rejected",
                  "rejected" in (page.locator("#err").text_content() or "").lower())
            check("a rejected token is not kept",
                  page.evaluate("localStorage.getItem('turonomics.tolls.token')") in (None, ""))

            check("no uncaught errors on the tolls page", not errors)

            # One rental's crossings, linked from its trip, and one crossing,
            # linked by its id even when the default view would hide it.
            on_file = json.loads(urllib.request.urlopen(urllib.request.Request(
                f"{API}/api/tolls", headers={"Authorization": f"Bearer {stub_api.TOLLS_TOKEN}"}
            )).read())["tolls"]
            rental = next(t["trip_id"] for t in on_file if t["trip_id"])
            page.goto(f"{SITE}/tolls/?api={API}&trip={rental}", wait_until="domcontentloaded")
            give_token()
            page.wait_for_timeout(700)
            check("a rental's crossings open from a link to them",
                  page.locator(".toll").count() == sum(1 for t in on_file if t["trip_id"] == rental)
                  and page.locator("#scope").is_visible()
                  and "show every crossing" in page.locator("#scope").inner_text())
            settled = next(t["id"] for t in on_file if t["recovered_at"])
            page.goto(f"{SITE}/tolls/?api={API}#toll-{settled}", wait_until="domcontentloaded")
            page.wait_for_timeout(700)
            check("a crossing opens from a link to it, billed back or not",
                  page.locator(f"#toll-{settled}.linked").count() == 1)
            check("no page asked for the token with a browser prompt", not prompts)

            # ---- the invoices page ----------------------------------------
            # The view that turns the ledger into money: what to bill whom, and
            # how long is left to ask. The grouping is the point, so that is
            # what gets checked.
            invoices = stub_api.INVOICES
            page.goto(f"{SITE}/invoices/?api={API}", wait_until="domcontentloaded")
            give_token()
            page.wait_for_timeout(700)

            check("the invoices error banner is not showing", page.locator("#err").is_hidden())
            check("the invoices page has the shared nav", nav_ok("invoices"))
            check("a guest name in one case is shown in title case",
                  "Austin" in (page.locator("#groups").text_content() or "")
                  and "AUSTIN" not in (page.locator("#groups").text_content() or ""))
            first_top = page.evaluate(
                "() => { const f = document.querySelector('.inv'); return f ? f.getBoundingClientRect().top : 9999; }")
            check(f"the first rental to file is near the top on a phone (at {first_top:.0f}px)",
                  first_top < 400)
            check("every rental to bill is listed",
                  page.locator(".inv").count() == len(invoices))
            check("the total to bill is the sum of the invoices",
                  page.locator("#s-total").text_content()
                  == _money(sum(i["total_cents"] for i in invoices)))

            # An expired invoice must be reported apart from collectable money:
            # Turo will not take it, and counting it as work to do would have
            # the operator chasing something that cannot be filed.
            expired = [i for i in invoices if i["expired"]]
            check("money past the window is reported apart",
                  page.locator("#s-gone").text_content()
                  == _money(sum(i["total_cents"] for i in expired)))
            check("and it is not counted as due soon",
                  page.locator("#s-urgent").text_content()
                  != page.locator("#s-total").text_content())

            headings = (page.locator("#groups").text_content() or "")
            check("the urgent ones get their own heading", "File these first" in headings)
            check("the expired ones get their own heading", "Past the window" in headings)
            check("off-platform rentals are separated",
                  "Off-platform" in headings and "no deadline" in headings)
            check("an expired invoice says how long ago it lapsed",
                  "5 days past the window" in headings)
            check("an urgent one says how long is left", "6 days left" in headings)

            # The soonest deadline has to be at the top, or the view does not
            # answer the question it exists for.
            first = page.locator(".inv").first.text_content() or ""
            check("the soonest deadline is first", "Samuel" in first)

            # Lines are collapsed until a rental is picked.
            check("lines start hidden", page.locator(".line").count() == 0)
            page.locator(".inv-head").first.click()
            page.wait_for_timeout(300)
            check("opening a rental shows its lines", page.locator(".line").count() >= 1)
            check("a late-return line says why it is on the bill",
                  page.locator(".line .late").count() == 1)
            check("and there is a link to file it on Turo",
                  "reservation/54958910" in (
                      page.locator(".acts a").first.get_attribute("href") or ""))

            before_count = page.locator(".inv").count()
            confirm_answers.append(False)
            page.locator(".acts .btn.go").first.click()
            page.wait_for_timeout(400)
            check("cancelling leaves the invoice alone",
                  page.locator(".inv").count() == before_count)
            confirm_answers.append(True)
            page.locator(".acts .btn.go").first.click()
            page.wait_for_timeout(700)
            check("marking it billed back removes it from the list",
                  page.locator(".inv").count() == before_count - 1)

            # Money Turo has already charged. Asking twice for what a guest has
            # paid is a dispute rather than income, so it is on the row.
            text = page.locator("#groups").text_content() or ""
            check("a rental charged a different amount is flagged",
                  "Turo already charged" in text and "check before asking again" in text)
            # A bundled invoice has to read as a bundle: its total alone looks
            # like a mystery, its lines explain it.
            check("the bundled invoice's toll line is quoted",
                  "its toll line was $15.55" in text)
            # Turo's own word for the section, and its own quantified labels.
            # The page used to say "that invoice:" and the labels used to be
            # invented, which is how a parser that read none of them went a
            # year unnoticed.
            check("the charges are listed the way the invoice words them",
                  "charges: 7 tolls $15.55" in text
                  and "22 mi additional distance $40.00" in text)
            # The ledger: the second look at the same money.
            page.locator("#ledgerWrap > summary").click()
            # Lowercased: the state cells are uppercased by CSS, and
            # inner_text returns what is rendered rather than what is in the
            # DOM. Asserting on the source casing fails for a page that is
            # working perfectly.
            ledger = page.locator("#ledgerWrap").inner_text().lower()
            check("the ledger splits a rental into asked and not yet asked",
                  "$11.00" in ledger and "$6.79" in ledger and "partly billed" in ledger)
            check("and says what arrived after the first invoice",
                  "arrived after the first invoice" in ledger)
            check("additional distance sits beside the tolls to file, tolls | distance",
                  "| $54.60 distance" in ledger and "| distance to file $54.60" in ledger)
            check("and distance past the window is totalled as expired",
                  "| distance expired $93.33" in ledger)
            check("a settled rental appears in the ledger though not in the list",
                  "settled" in ledger and "$9.79" in ledger)
            check("Turo's own charge is shown beside ours, not merged into it",
                  "$25.00" in ledger)
            check("the ledger totals are stated",
                  "tolls $27.58" in ledger and "to bill $11.00" in ledger)

            # Driving the extension from the site. The page cannot reach Turo,
            # so a button queues a command for the browser that can.
            check("the page says whether the extension is listening",
                  "extension listening (v1.10.0)" in
                  page.locator("#remoteStatus").inner_text().lower())
            file_buttons = page.locator("#ledgerBody .btn.go")
            check("a rental to bill can be filed from its ledger row",
                  file_buttons.count() == 1 and "$11.00" in file_buttons.first.inner_text())
            check("a rental settled or awaiting payment has no file button",
                  "awaiting payment" in ledger and file_buttons.count() == 1)
            confirm_answers.append(False)
            file_buttons.first.click()
            page.wait_for_timeout(400)
            check("cancelling the confirmation queues nothing",
                  page.locator("#remoteLog li").count() == 0)
            check("the extension's buttons stay on screen",
                  page.locator("#pullTuro").is_visible() and page.locator("#readEzpass").is_visible())
            confirm_answers.append(True)
            file_buttons.first.click()
            page.wait_for_timeout(700)
            log = (page.locator("#remoteLog").text_content() or "").lower()
            check("filing queues a command and shows it waiting",
                  "queued" in log and "file alice" in log)
            check("the log is folded to its newest line",
                  page.locator("#remoteLogWrap").get_attribute("open") is None
                  and "file alice" in page.locator("#remoteLast").inner_text().lower())
            page.locator("#pullTuro").click()
            page.wait_for_timeout(700)
            check("pull from turo queues one too",
                  "pull from turo" in (page.locator("#remoteLog").text_content() or "").lower())

            check("a charge that is plainly not tolls is said as that, not as a warning",
                  "turo charged $50.00 here for other things: tickets $50.00 — none of it tolls"
                  in text.lower())
            check("the old 'did not itemise' warning is gone",
                  "did not itemise" not in text)
            check("the ledger splits what Turo charged by kind",
                  "$156.00" in ledger and "$50.00" in ledger)
            check("money nobody has broken down is called out",
                  "+$7.77 not broken down" in ledger)
            check("a rental outside every statement says so",
                  "no statement yet" in ledger and "outside the imported statements" in ledger)
            check("the ledger says which dates the statements cover",
                  "statements imported cover jul 3 – oct 4" in ledger)
            check("days left to file is a column", "days left" in ledger and "closed" in ledger)
            # Eleven columns on a phone: the table scrolls inside its box, and
            # the page itself must not.
            check("the wider ledger does not push the page sideways",
                  page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"))
            check("an invoice filed but unpaid is distinguished from one paid",
                  "filed and unpaid" in text)
            # Turo's charge on a rental that does not square with its
            # crossings: the warning is on the card, with a way to say it has
            # been looked at, and the rental keeps its place.
            card = page.locator("#rental-ffff0000-0000-0000-0000-000000000005")
            check("the warning sits on the rental it concerns",
                  "check before asking again" in card.inner_text())
            card.locator("button", has_text="Mark Turo's charge checked").click()
            page.wait_for_timeout(700)
            card = page.locator("#rental-ffff0000-0000-0000-0000-000000000005")
            check("marking it checked folds the warning, and keeps the rental",
                  card.count() == 1 and "check before asking again" not in card.inner_text()
                  and "checked" in card.inner_text().lower()
                  and card.locator("button", has_text="Undo checked").count() == 1)
            card.locator("button", has_text="Undo checked").click()
            page.wait_for_timeout(700)

            # A filing Claude proposed sits on its rental's card, with its
            # reason; File is the approval and Dismiss the refusal.
            shashi = page.locator("#rental-ffff0000-0000-0000-0000-000000000007")
            check("claude's proposal shows on the rental it is for, with its reason",
                  "claude suggests filing this: forty days left and nothing asked yet"
                  in shashi.inner_text().lower()
                  and page.locator(".inv .proposal").count() == 1)
            shashi.locator("button", has_text="Dismiss suggestion").click()
            page.wait_for_timeout(700)
            check("dismissing it takes it off the card and leaves the rental",
                  page.locator(".inv .proposal").count() == 0
                  and page.locator("#rental-ffff0000-0000-0000-0000-000000000007").count() == 1
                  and json.loads(urllib.request.urlopen(urllib.request.Request(
                      f"{API}/api/filings?state=proposed",
                      headers={"Authorization": f"Bearer {stub_api.TOLLS_TOKEN}"})).read()
                  )["proposals"] == [])

            # Past the window, folded: kept for the total, out of the way.
            check("rentals past the window are folded away",
                  page.locator("details.archive").count() == 1
                  and page.locator("details.archive").get_attribute("open") is None)
            # The card's File button follows the ledger's word on that rental.
            # The stub's ledger and its invoices are separate fixtures, so one
            # ledger row is pointed at a card's rental for this check.
            ledger_rows = json.loads(urllib.request.urlopen(urllib.request.Request(
                f"{API}/api/invoices/ledger",
                headers={"Authorization": f"Bearer {stub_api.TOLLS_TOKEN}"})).read())
            fileable = next(r for r in ledger_rows["rows"] if r["state"] == "partly billed")
            fileable["trip_id"] = "ffff0000-0000-0000-0000-000000000005"
            page.route("**/api/invoices/ledger", lambda route: route.fulfill(
                status=200, content_type="application/json", body=json.dumps(ledger_rows)))
            page.reload(wait_until="domcontentloaded")
            page.wait_for_timeout(900)
            katherine = page.locator("#rental-ffff0000-0000-0000-0000-000000000005")
            check("a rental to file can be filed from its card",
                  katherine.locator(".quick .btn.go", has_text="File $11.00 on Turo").count() == 1)
            check("and only a rental the ledger says can be filed",
                  page.locator(".quick .btn.go").count() == 1)
            page.unroute("**/api/invoices/ledger")

            # A link to one rental opens it, in the archive too.
            page.goto(f"{SITE}/invoices/?api={API}#ffff0000-0000-0000-0000-000000000004",
                      wait_until="domcontentloaded")
            page.wait_for_timeout(900)
            linked = page.locator("#rental-ffff0000-0000-0000-0000-000000000004")
            check("a rental opens from a link to it",
                  linked.count() == 1 and linked.locator(".line").count() >= 1
                  and linked.is_visible())

            check("no uncaught errors on the invoices page", not errors)

            # The trips page: every rental, Turo's and typed-in, and everything
            # linked to one.
            page.goto(f"{SITE}/trips/?api={API}", wait_until="domcontentloaded")
            page.wait_for_timeout(800)
            trips_text = page.locator("#list").inner_text().lower()
            # Counted off the page, not the fixture: the stub is another
            # process, and the tolls page above removed one typed-in rental.
            typed_in = page.locator(".badge.off").count()
            check("the trips page lists Turo and off-platform rentals",
                  typed_in >= 1 and page.locator(".trip").count() == typed_in + 1)
            check("a Turo rental shows its ledger state beside it",
                  "partly billed" in trips_text and "$11.00" in trips_text)
            check("and what is left to file, tolls | distance",
                  "$11.00 | $54.60" in trips_text and "tolls | distance" in trips_text)
            page.wait_for_timeout(600)
            odd_card = page.locator("#trip-11111111-1111-1111-1111-111111111111 .badge.odd")
            check("a rental with a plaza off its route says so on the list",
                  odd_card.count() == 1 and "1 off route" in odd_card.inner_text().lower()
                  and page.locator(".trip .badge.odd").count() == 1)
            check("and the header counts them",
                  "1 with a plaza off the route" in page.locator("#stamp").inner_text())
            page.locator("#seg button[data-f=off]").click()
            check("the off-platform filter shows only typed-in rentals",
                  page.locator(".trip").count() == typed_in
                  and page.locator(".badge.off").count() == typed_in)
            page.locator("#seg button[data-f=all]").click()
            page.fill("#q", "58626257")
            check("search finds a rental by its reservation",
                  page.locator(".trip").count() == 1)
            page.fill("#q", "")
            check("the trips page has the shared nav", nav_ok("trips"))
            waiting = page.locator("#waiting")
            check("a message Claude drafted waits at the top of the trips page",
                  waiting.is_visible() and "1 message waiting" in waiting.inner_text().lower()
                  and "drafted by Claude" in waiting.inner_text())
            check("trips are grouped, the work first and finished ones folded",
                  "needs filing" in trips_text
                  and page.locator("details.finished").count() <= 1)
            check("a rental to file is not folded away",
                  page.locator("#trip-11111111-1111-1111-1111-111111111111").is_visible())
            check("a rental that went over its miles uninvoiced says so on the list",
                  page.locator("#trip-11111111-1111-1111-1111-111111111111 .badge.miles",
                               has_text="mi over").count() == 1)
            check("and a rental with no crossings does not say '0 crossings'",
                  "0 crossings" not in page.locator("#list").inner_text())
            page.locator("#trip-11111111-1111-1111-1111-111111111111 .trip-head").click()
            page.wait_for_timeout(700)
            check("the messages are folded until asked for",
                  page.locator(".view details.fold", has_text="Messages (2)").count() == 1
                  and "Welcome! Keys" not in page.locator(
                      "#trip-11111111-1111-1111-1111-111111111111 .view").inner_text())
            page.locator(".view details.fold summary", has_text="Messages").click()
            view = page.locator("#trip-11111111-1111-1111-1111-111111111111 .view").inner_text()
            tiles = page.locator("#trip-11111111-1111-1111-1111-111111111111 .tiles").inner_text()
            check("the view opens on its answers: tolls, distance, earnings, the window",
                  "$11.00" in tiles and "156 mi over" in tiles
                  and "$54.60 not invoiced" in tiles and "$191.25" in tiles and "4 days" in tiles)
            check("Turo's miles and the tracker's are both shown, and a gap is said",
                  "Turo: 756 mi driven of 600 included" in view
                  and "Tracker (Bouncie): 845 mi" in view
                  and "differ by 89 mi" in view and "Filing uses Turo's figure" in view)
            check("and the list flags a trip whose miles differ",
                  page.locator("#trip-11111111-1111-1111-1111-111111111111 .badge.miles",
                               has_text="differ").count() == 1)
            check("the trip says what is left to file, tolls | distance",
                  "To file: $11.00 tolls | $54.60 distance" in view)
            check("and says what additional distance is owed and how it was worked out",
                  "756 mi driven of 600 included" in view and "$0.35/mi = $54.60" in view)
            check("opening a rental shows Turo's side",
                  "$212.50" in view and "COMPLETED" in view)
            check("and its invoices with Turo's status",
                  "Tickets $50.00" in view and "Turo: accepted" in view)
            check("and its crossings with what became of each",
                  "BWB" in view and "asked" in view and "to bill" in view)
            check("an invoice's date says when it was first seen charged, not that it was charged then",
                  "first seen charged" in view)
            tolls_link = page.locator(".view a", has_text="Its crossings on Tolls")
            check("and a link to its crossings on the tolls page",
                  tolls_link.count() == 1
                  and "trip=11111111-1111-1111-1111-111111111111"
                      in (tolls_link.get_attribute("href") or ""))
            check("and a link to the reservation on Turo",
                  page.locator(".view a", has_text="Reservation on Turo").count() == 1)
            check("and everything Turo said, folded away",
                  page.locator(".view details.raw").count() == 1)
            check("its photos are counted by step",
                  "Guest check-in" in view and "12 photos by the guest" in view)
            check("and its messages read as a thread",
                  "Welcome! Keys are in the box." in view and "Returned, thanks [2 photos]" in view)
            check("its receipt shows what reached the host",
                  "Paid back to you" in view and "Tolls" in view
                  and "You earned" in view and "$191.25" in view)
            receipt = page.locator("#trip-11111111-1111-1111-1111-111111111111 .inv",
                                   has_text="Paid back to you").inner_text()
            check("and reads as a person would, without Turo's repeats",
                  receipt.count("$17.79") == 1 and "Reimbursement total" not in receipt
                  and "were incurred" not in receipt and "Reimbursed:" not in receipt)
            page.wait_for_timeout(500)
            trip_card = page.locator("#trip-11111111-1111-1111-1111-111111111111")
            check("its route is drawn on a map",
                  trip_card.locator(".route.leaflet-container").count() == 1
                  and trip_card.locator(".route path.leaflet-interactive").count() >= 2)
            route_note = trip_card.locator(".view").inner_text()
            check("and the map says where the route came from and what it could not place",
                  "Route from Bouncie" in route_note
                  and "1 toll at a plaza this app does not know yet" in route_note)
            check("tolls sit at their plaza, and one the route never came near is flagged",
                  "2 at the plaza" in route_note and "route never came near" in route_note)
            check("nothing claims to be where the car was at a moment",
                  "at that moment" not in route_note and "estimate" not in route_note)
            check("a rental to bill can be filed from its view",
                  page.locator(".view .btn.go").count() == 1
                  and "$11.00" in page.locator(".view .btn.go").inner_text())
            # Messages: the draft is on its trip, editable, and goes only on Send,
            # after a confirm that shows the whole message.
            draft_box = page.locator("#trip-11111111-1111-1111-1111-111111111111 .draft textarea")
            check("the draft is on its trip, editable",
                  draft_box.count() == 1 and "toll from your trip" in draft_box.input_value())
            confirm_answers.append(False)
            page.locator(".draft .btn.approve", has_text="Send on Turo").click()
            page.wait_for_timeout(500)
            check("cancelling the confirm sends nothing",
                  page.locator(".draft .sub").first.inner_text().startswith("draft"))
            confirm_answers.append(True)
            page.locator(".draft .btn.approve", has_text="Send on Turo").click()
            page.wait_for_timeout(900)
            check("Send, confirmed, hands it to the extension",
                  "sending" in page.locator(".draft .sub").first.inner_text()
                  and page.locator(".draft textarea").count() == 0)
            check("and it leaves the waiting list", page.locator("#waiting").is_hidden())
            page.locator(".compose textarea").fill("Thanks for a great trip!")
            page.locator(".compose .btn", has_text="Save as draft").click()
            page.wait_for_timeout(900)
            check("a message written here is saved as a draft, not sent",
                  page.locator(".draft textarea").count() == 1
                  and page.locator(".draft textarea").input_value() == "Thanks for a great trip!")
            check("the trip view does not push the page sideways",
                  page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"))
            check("the trips page says the extension is listening, by the File button too",
                  "Extension listening" in page.locator("#ext").inner_text()
                  and "files within seconds" in page.locator(".view .ext-file").inner_text())

            # Chrome closed: the API last heard from the extension an hour ago.
            asleep = {"commands": [], "extension_version": "1.14.1", "listening": False,
                      "extension_seen_at": "2026-07-14T11:00:00+00:00", "token_required": True}
            page.route("**/api/commands", lambda route: route.fulfill(
                status=200, content_type="application/json", body=json.dumps(asleep)))
            page.evaluate("window.dispatchEvent(new Event('focus'))")
            page.wait_for_timeout(600)
            check("and says so when it is asleep, before anything is queued",
                  "Extension asleep" in page.locator("#ext").inner_text()
                  and "not listening" in page.locator(".view .ext-file").inner_text())
            page.unroute("**/api/commands")

            # Linked from the invoices ledger by its id, so it opens itself.
            page.goto(f"{SITE}/trips/?api={API}#eeee0000-0000-0000-0000-00000000000f",
                      wait_until="domcontentloaded")
            page.wait_for_timeout(900)
            typed = page.locator("#trip-eeee0000-0000-0000-0000-00000000000f .view")
            check("a trip opens from a link to it",
                  typed.count() == 1 and "outside Turo" in typed.inner_text())
            check("a typed-in rental can be removed from its view",
                  page.locator(".view .btn.drop").count() == 1)
            check("an off-platform rental can be added here",
                  page.locator("#a-save").count() == 1 and page.locator("#a-car option").count() > 0)
            check("no uncaught errors on the trips page", not errors)

            # The front door is the work, and the old matcher has a page of its own.
            page.goto(f"{SITE}/?api={API}", wait_until="domcontentloaded")
            page.wait_for_timeout(900)
            check("the site's front door opens Invoices, keeping ?api",
                  "/invoices/" in page.url and f"api={API}" in page.url)
            page.goto(f"{SITE}/match/?api={API}", wait_until="domcontentloaded")
            page.wait_for_timeout(500)
            check("the two-file matcher has its own page with the nav",
                  page.locator(".tn-nav a").count() == 4
                  and page.locator("#api-url").count() == 1)
            check("no uncaught errors on the matcher or the front door", not errors)

            if errors:
                print("\nconsole/page errors:")
                for message in errors[:10]:
                    print(f"  {message}")
            browser.close()
    finally:
        stub.terminate()
        site.terminate()

    if failures:
        print(f"\n{len(failures)} check(s) failed")
        return 1
    print("\nall checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
