/**
 * Tests for what the popup says about which browser runs commands.
 */

import assert from "node:assert/strict";
import { test } from "node:test";

import { browserName, describeStanding, type ListedBrowser } from "./browser.js";

function listed(id: string, over: Partial<ListedBrowser> = {}): ListedBrowser {
  return { id, name: null, version: "1.25.0", seen_at: "2026-12-01T14:00:00Z", listening: true, active: false, ...over };
}

test("the name says the browser, its major version and the system", () => {
  const ua = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36";
  assert.equal(browserName(ua, "mac"), "Chrome 142 on mac");
  assert.equal(browserName(`${ua} Edg/141.0.0.0`, "win"), "Edge 141 on win");
  assert.equal(browserName("something else"), "A browser");
});

test("the active browser is told so, and is not offered what it already has", () => {
  const alone = describeStanding([listed("me", { active: true })], "me");
  assert.equal(alone.offer, false);
  assert.match(alone.text, /^This browser runs/);
  const withOther = describeStanding([listed("me", { active: true }), listed("other")], "me");
  assert.match(withOther.text, /1 other is standing by/);
});

test("a browser standing by names the active one and can take over", () => {
  const out = describeStanding(
    [listed("other", { active: true, name: "Chrome 142 on mac" }), listed("me")],
    "me",
  );
  assert.equal(out.offer, true);
  assert.match(out.text, /^Standing by: Chrome 142 on mac runs/);
  const quiet = describeStanding([listed("other", { active: true, listening: false })], "me");
  assert.match(quiet.text, /Another browser \(not listening now\)/);
});

test("with none chosen it says a race is on only when another is listening", () => {
  const race = describeStanding([listed("me"), listed("other")], "me");
  assert.equal(race.offer, true);
  assert.match(race.text, /1 other is listening: whichever asks first/);
  const alone = describeStanding([listed("me"), listed("gone", { listening: false })], "me");
  assert.match(alone.text, /^No browser is chosen: any browser/);
});

test("an API that lists no browsers at all is not offered a button that would fail", () => {
  assert.equal(describeStanding(undefined, "me").offer, false);
});
