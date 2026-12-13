/**
 * Tests for the E-ZPass session logic: what counts as logged out, when the
 * keep-alive runs, and above all when the one automatic login may press the
 * button and when it must stop.
 *
 * The pages are fixtures written by hand (fixtures/ezpass-login), read through
 * the same function the extension injects into the real page, in jsdom. Nobody
 * here has an account to try it on, so these are what stands between the
 * rules and a wrong submit.
 */

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

import { JSDOM } from "jsdom";

import {
  afterSubmit,
  appendCheck,
  decideLogin,
  describeSession,
  ezpassLoginInPage,
  isEzpassPage,
  keepAliveGate,
  KEEPALIVE_MINUTES,
  nextSession,
  NO_SESSION,
  OBSTACLES,
  passwordPointInPage,
  readHistory,
  readSession,
  reloginGate,
  RELOGIN_BACKOFF_MS,
  sessionVerdict,
  type LoginSnapshot,
  type SessionCheck,
} from "./ezpass-session.js";

const HOUR = 3_600_000;
// Stands in for what Chrome would fill. Not a real credential.
const FILLED_USER = "fixture-user";
const FILLED_PASSWORD = "fixture-password-value";

/**
 * Run the injected function against a fixture, as the page would.
 *
 * It uses the page's globals, so they are pointed at the fixture's document
 * for the length of the call.
 */
function onPage(
  file: string,
  options: { act?: boolean; prepare?: (document: Document) => void; url?: string } = {}
): { snapshot: LoginSnapshot; document: Document } {
  const html = readFileSync(new URL(`../fixtures/ezpass-login/${file}`, import.meta.url), "utf8");
  const dom = new JSDOM(html, { url: options.url ?? "https://www.e-zpassny.com/login" });
  const document = dom.window.document;
  // jsdom cannot navigate; the tests count submits themselves.
  document.addEventListener("submit", (event) => event.preventDefault());
  options.prepare?.(document);
  const scope = globalThis as Record<string, unknown>;
  const names = ["document", "location", "getComputedStyle"] as const;
  const saved = names.map((name) => scope[name]);
  scope.document = document;
  scope.location = dom.window.location;
  scope.getComputedStyle = dom.window.getComputedStyle.bind(dom.window);
  try {
    return { snapshot: ezpassLoginInPage(options.act ?? false), document };
  } finally {
    names.forEach((name, index) => (scope[name] = saved[index]));
  }
}

/** What Chrome's password manager does: put something in both fields. */
function autofill(document: Document): void {
  (document.getElementById("username") as HTMLInputElement).value = FILLED_USER;
  (document.getElementById("password") as HTMLInputElement).value = FILLED_PASSWORD;
}

// ---------------------------------------------------------------------------
// Logged in, out, or cannot tell
// ---------------------------------------------------------------------------

test("a token is logged in; the site answering without one is logged out", () => {
  assert.equal(sessionVerdict({ status: 200, json: true, token: true, text: "" }), "in");
  assert.equal(sessionVerdict({ status: 200, json: true, token: false, text: "" }), "out");
  assert.equal(sessionVerdict({ status: 401, json: false, token: false, text: "" }), "out");
});

test("a challenge page, a refusal or no answer is not a logout", () => {
  assert.equal(sessionVerdict({ status: 200, json: false, token: false, text: "<html>" }), "unknown");
  assert.equal(sessionVerdict({ status: 403, json: true, token: false, text: "" }), "unknown");
  assert.equal(sessionVerdict({ status: 503, json: false, token: false, text: "" }), "unknown");
  assert.equal(sessionVerdict({ status: 0, json: false, token: false, text: "Failed to fetch" }), "unknown");
  assert.equal(sessionVerdict(undefined), "unknown");
});

test("the record keeps when a state was first seen, across repeated checks", () => {
  const check = (at: number, state: SessionCheck["state"]): SessionCheck => ({ at, state, source: "keepalive" });
  let record = nextSession(null, check(1 * HOUR, "in"));
  record = nextSession(record, check(4 * HOUR, "in"));
  assert.deepEqual(record, { state: "in", checkedAt: 4 * HOUR, since: 1 * HOUR });
  record = nextSession(record, check(7 * HOUR, "out"));
  assert.deepEqual(record, { state: "out", checkedAt: 7 * HOUR, since: 7 * HOUR });
  record = nextSession(record, check(10 * HOUR, "out"));
  assert.equal(record.since, 7 * HOUR, "a second logged-out check is the same logout");
  record = nextSession(record, check(11 * HOUR, "in"));
  assert.deepEqual(record, { state: "in", checkedAt: 11 * HOUR, since: 11 * HOUR });
});

test("a check that could not tell changes nothing", () => {
  const before = { state: "in" as const, checkedAt: 5, since: 1 };
  assert.deepEqual(nextSession(before, { at: 9, state: "unknown", source: "keepalive" }), before);
  assert.deepEqual(nextSession(undefined, { at: 9, state: "unknown", source: "keepalive" }), NO_SESSION);
});

test("the history is capped, oldest first out, and storage junk is dropped", () => {
  let history: SessionCheck[] = [];
  for (let at = 1; at <= 5; at++) history = appendCheck(history, { at, state: "in", source: "keepalive" }, 3);
  assert.deepEqual(history.map((check) => check.at), [3, 4, 5]);
  assert.deepEqual(readHistory("nonsense"), []);
  assert.equal(readHistory([null, { at: "x", state: "in" }, { at: 1, state: "in", source: "read" }]).length, 1);
  assert.deepEqual(readSession({ state: "sideways" }), NO_SESSION);
});

test("the keep-alive waits out a refusal and skips when the session was just seen", () => {
  const now = 100 * HOUR;
  assert.equal(keepAliveGate(now, null, null), null);
  assert.match(keepAliveGate(now, null, now + 1) ?? "", /refusal/);
  assert.equal(keepAliveGate(now, null, now - 1), null);
  const half = (KEEPALIVE_MINUTES * 60_000) / 2;
  assert.match(keepAliveGate(now, now - half + 1, null) ?? "", /recently/);
  assert.equal(keepAliveGate(now, now - half, null), null);
});

test("the popup line says the state and how long ago", () => {
  assert.match(describeSession(NO_SESSION, 0), /not checked/);
  const line = describeSession({ state: "out", checkedAt: 9 * HOUR, since: 6 * HOUR }, 10 * HOUR);
  assert.match(line, /LOGGED OUT, checked 1h ago, first seen so 4h ago/);
});

// ---------------------------------------------------------------------------
// Whether a login may be tried at all
// ---------------------------------------------------------------------------

test("automatic login is off unless turned on", () => {
  const gate = reloginGate({ enabled: false, now: 0, loggedOutAt: 0, last: null, rejected: false });
  assert.match(gate ?? "", /off/);
});

test("one attempt per logout, and a day between attempts", () => {
  const now = 1000 * HOUR;
  const base = { enabled: true, now, rejected: false };
  assert.equal(reloginGate({ ...base, loggedOutAt: now, last: null }), null);
  // The same logout, long after: still only the one.
  const sameLogout = { at: now - 3 * RELOGIN_BACKOFF_MS, loggedOutAt: 77, outcome: "two-factor" as const };
  assert.match(reloginGate({ ...base, loggedOutAt: 77, last: sameLogout }) ?? "", /already tried/);
  // A new logout an hour after the last attempt: too soon.
  const recent = { at: now - HOUR, loggedOutAt: 5, outcome: "in" as const };
  assert.match(reloginGate({ ...base, loggedOutAt: now, last: recent }) ?? "", /another 23h/);
  // A new logout a day after it.
  const old = { at: now - RELOGIN_BACKOFF_MS, loggedOutAt: 5, outcome: "in" as const };
  assert.equal(reloginGate({ ...base, loggedOutAt: now, last: old }), null);
});

test("after the site refused the saved password, nothing is tried until a person steps in", () => {
  const gate = reloginGate({ enabled: true, now: 9e12, loggedOutAt: 9e12, last: null, rejected: true });
  assert.match(gate ?? "", /refused the saved password/);
});

// ---------------------------------------------------------------------------
// The page in front of us
// ---------------------------------------------------------------------------

test("a login form Chrome filled may be submitted", () => {
  const { snapshot } = onPage("login.html", { prepare: autofill });
  assert.equal(snapshot.passwords, 1);
  assert.equal(snapshot.keep, "unticked");
  assert.deepEqual(decideLogin(snapshot), { action: "submit" });
});

test("the bot protection's script on an ordinary page is not a challenge", () => {
  const { snapshot } = onPage("login.html", { prepare: autofill });
  assert.ok(snapshot.scripts.some((source) => source.includes("_Incapsula_Resource")));
  assert.equal(decideLogin(snapshot).action, "submit");
});

test("an empty form is left alone", () => {
  const { snapshot } = onPage("login.html");
  assert.deepEqual(decideLogin(snapshot), { action: "stop", obstacle: "not-autofilled" });
});

test("a form with only the username filled is left alone", () => {
  const { snapshot } = onPage("login.html", {
    prepare: (document) => ((document.getElementById("username") as HTMLInputElement).value = FILLED_USER),
  });
  assert.deepEqual(decideLogin(snapshot), { action: "stop", obstacle: "not-autofilled" });
});

test("a form with only the password filled is left alone", () => {
  const { snapshot } = onPage("login.html", {
    prepare: (document) => ((document.getElementById("password") as HTMLInputElement).value = FILLED_PASSWORD),
  });
  assert.deepEqual(decideLogin(snapshot), { action: "stop", obstacle: "not-autofilled" });
});

test("a field asking for a code stops it even when the page's words do not say so", () => {
  const { snapshot } = onPage("login.html", {
    prepare: (document) => {
      autofill(document);
      const code = document.createElement("input");
      code.setAttribute("autocomplete", "one-time-code");
      document.querySelector("form")?.append(code);
    },
  });
  assert.equal(snapshot.otp, true);
  assert.deepEqual(decideLogin(snapshot), { action: "stop", obstacle: "two-factor" });
});

test("a password Chrome shows but holds back is said in those words, not submitted", () => {
  const { snapshot } = onPage("login.html", {
    prepare: (document) => {
      (document.getElementById("username") as HTMLInputElement).value = FILLED_USER;
      // Chrome paints the saved password but gives the page an empty value
      // until a person clicks; jsdom has no such state, so it is stood in for.
      const password = document.getElementById("password") as HTMLInputElement;
      password.matches = (selector: string) => selector === ":-webkit-autofill";
    },
  });
  assert.equal(snapshot.heldBack, true);
  assert.deepEqual(decideLogin(snapshot), { action: "stop", obstacle: "autofill-held-back" });
});

/** A form whose password Chrome paints but holds back from the page. */
function heldBack(document: Document): void {
  (document.getElementById("username") as HTMLInputElement).value = FILLED_USER;
  const password = document.getElementById("password") as HTMLInputElement;
  password.matches = (selector: string) => selector === ":-webkit-autofill";
}

test("a held-back password may be released with one click, when the attempt allows it", () => {
  const { snapshot } = onPage("login.html", { prepare: heldBack });
  assert.deepEqual(decideLogin(snapshot, false, true), { action: "release" });
  assert.deepEqual(decideLogin(snapshot, true, true), { action: "release" });
  // After the one click is spent, the same page is a stop for a person.
  assert.deepEqual(decideLogin(snapshot, false, false), { action: "stop", obstacle: "autofill-held-back" });
});

test("a CAPTCHA, a code step or a registration form is never clicked to release a password", () => {
  const captcha = onPage("login-captcha.html", { prepare: heldBack }).snapshot;
  assert.deepEqual(decideLogin(captcha, false, true), { action: "stop", obstacle: "captcha" });
  const code = onPage("login.html", {
    prepare: (document) => {
      heldBack(document);
      const field = document.createElement("input");
      field.setAttribute("autocomplete", "one-time-code");
      document.querySelector("form")?.append(field);
    },
  }).snapshot;
  assert.deepEqual(decideLogin(code, false, true), { action: "stop", obstacle: "two-factor" });
  const elsewhere = onPage("login.html", { prepare: heldBack, url: "https://example.com/login" }).snapshot;
  assert.deepEqual(decideLogin(elsewhere, false, true), { action: "stop", obstacle: "wrong-site" });
});

test("a filled password needs no click", () => {
  const { snapshot } = onPage("login.html", { prepare: autofill });
  assert.deepEqual(decideLogin(snapshot, false, true), { action: "submit" });
});

/** Run passwordPointInPage against a fixture, as the page would. */
function pointOn(file: string, prepare?: (document: Document) => void): { x: number; y: number } | null {
  const html = readFileSync(new URL(`../fixtures/ezpass-login/${file}`, import.meta.url), "utf8");
  const dom = new JSDOM(html, { url: "https://www.e-zpassny.com/login" });
  const document = dom.window.document;
  // jsdom lays nothing out: give fields a place and let scrolling be a no-op.
  for (const input of Array.from(document.querySelectorAll("input"))) {
    input.scrollIntoView = () => undefined;
    input.getBoundingClientRect = () => ({ left: 100, top: 200, width: 240, height: 40 }) as DOMRect;
  }
  prepare?.(document);
  const scope = globalThis as Record<string, unknown>;
  const saved = [scope.document, scope.getComputedStyle];
  scope.document = document;
  scope.getComputedStyle = dom.window.getComputedStyle.bind(dom.window);
  try {
    return passwordPointInPage();
  } finally {
    [scope.document, scope.getComputedStyle] = saved;
  }
}

test("the click lands in the middle of the one password field", () => {
  assert.deepEqual(pointOn("login.html"), { x: 220, y: 220 });
});

test("no point when there is not exactly one visible password field, or it has no size", () => {
  assert.equal(
    pointOn("login.html", (document) => {
      const second = document.createElement("input");
      second.type = "password";
      document.querySelector("form")?.append(second);
    }),
    null
  );
  assert.equal(
    pointOn("login.html", (document) => {
      (document.getElementById("password") as HTMLInputElement).style.display = "none";
    }),
    null
  );
  assert.equal(
    pointOn("login.html", (document) => {
      (document.getElementById("password") as HTMLInputElement).getBoundingClientRect = () =>
        ({ left: 0, top: 0, width: 0, height: 0 }) as DOMRect;
    }),
    null
  );
});

test("a CAPTCHA stops it even with the form filled", () => {
  const { snapshot } = onPage("login-captcha.html", { prepare: autofill });
  assert.equal(snapshot.passwordFilled, true);
  assert.deepEqual(decideLogin(snapshot), { action: "stop", obstacle: "captcha" });
});

test("a one-time code step stops it", () => {
  const { snapshot } = onPage("two-factor.html");
  assert.equal(snapshot.otp, true);
  assert.deepEqual(decideLogin(snapshot), { action: "stop", obstacle: "two-factor" });
});

test("a code step is recognised from the words alone", () => {
  const { snapshot } = onPage("two-factor.html", {
    prepare: (document) => document.getElementById("code")?.removeAttribute("autocomplete"),
  });
  assert.deepEqual(decideLogin({ ...snapshot, otp: false }), { action: "stop", obstacle: "two-factor" });
});

test("a bot challenge page stops it", () => {
  const { snapshot } = onPage("bot-challenge.html");
  assert.deepEqual(decideLogin(snapshot, true), { action: "stop", obstacle: "bot-challenge" });
});

test("a registration form is not a login form", () => {
  const { snapshot } = onPage("register.html", {
    prepare: (document) => {
      for (const id of ["email", "password", "again"]) (document.getElementById(id) as HTMLInputElement).value = "x";
    },
  });
  assert.deepEqual(decideLogin(snapshot), { action: "stop", obstacle: "not-a-login-form" });
});

test("from the home page, the site's own login link is followed, once, and never off the site", () => {
  const { snapshot } = onPage("home-logged-out.html", { url: "https://www.e-zpassny.com/" });
  assert.deepEqual(decideLogin(snapshot, true), { action: "follow", url: "https://www.e-zpassny.com/login" });
  assert.deepEqual(decideLogin(snapshot, false), { action: "stop", obstacle: "no-login-form" });
  assert.equal(isEzpassPage("https://elsewhere.example/login"), false);
  assert.equal(isEzpassPage("http://www.e-zpassny.com/login"), false);
  assert.equal(isEzpassPage("https://not-e-zpassny.com/login"), false);
});

test("a page with no form and no link is a stop, not a guess", () => {
  const { snapshot } = onPage("account.html", { url: "https://www.e-zpassny.com/account" });
  assert.deepEqual(decideLogin(snapshot, true), { action: "stop", obstacle: "no-login-form" });
});

test("a filled form on any other site is never submitted", () => {
  const { snapshot } = onPage("login.html", { prepare: autofill, url: "https://e-zpassny.com.example.test/login" });
  assert.deepEqual(decideLogin(snapshot), { action: "stop", obstacle: "wrong-site" });
});

// ---------------------------------------------------------------------------
// Pressing the button
// ---------------------------------------------------------------------------

test("acting ticks Keep me Logged In and submits the filled form once", () => {
  const { snapshot, document } = onPage("login.html", { prepare: autofill, act: true });
  assert.equal(snapshot.submitted, true);
  assert.equal(snapshot.keep, "ticked");
  assert.equal((document.getElementById("keep") as HTMLInputElement).checked, true);
});

test("the form's submit event fires exactly once", () => {
  let submits = 0;
  onPage("login.html", {
    act: true,
    prepare: (document) => {
      autofill(document);
      document.addEventListener("submit", () => (submits += 1));
    },
  });
  assert.equal(submits, 1);
});

test("acting on an empty form presses nothing and ticks nothing", () => {
  let submits = 0;
  const { snapshot, document } = onPage("login.html", {
    act: true,
    prepare: (document) => document.addEventListener("submit", () => (submits += 1)),
  });
  assert.equal(snapshot.submitted, false);
  assert.equal(submits, 0);
  assert.equal((document.getElementById("keep") as HTMLInputElement).checked, false);
});

test("looking at a filled form, without acting, presses nothing", () => {
  let submits = 0;
  const { snapshot } = onPage("login.html", {
    prepare: (document) => {
      autofill(document);
      document.addEventListener("submit", () => (submits += 1));
    },
  });
  assert.equal(snapshot.submitted, undefined);
  assert.equal(submits, 0);
});

test("what comes back from the page holds neither the password nor the username", () => {
  for (const act of [false, true]) {
    const { snapshot } = onPage("login.html", { prepare: autofill, act });
    const carried = JSON.stringify(snapshot);
    assert.equal(carried.includes(FILLED_PASSWORD), false);
    assert.equal(carried.includes(FILLED_USER), false);
  }
});

// ---------------------------------------------------------------------------
// After the button
// ---------------------------------------------------------------------------

test("after submitting: a refusal, a code step and a challenge each end the attempt", () => {
  assert.equal(afterSubmit(onPage("login-rejected.html").snapshot), "rejected");
  assert.equal(afterSubmit(onPage("two-factor.html").snapshot), "two-factor");
  assert.equal(afterSubmit(onPage("bot-challenge.html").snapshot), "bot-challenge");
  assert.equal(afterSubmit(onPage("login-captcha.html").snapshot), "captcha");
});

test("after submitting: a page that says nothing yet is looked at again", () => {
  assert.equal(afterSubmit(onPage("login.html").snapshot), null);
  assert.equal(afterSubmit(onPage("account.html").snapshot), null);
});

test("every obstacle has words for the owner", () => {
  for (const words of Object.values(OBSTACLES)) assert.ok(words.length > 10);
});
