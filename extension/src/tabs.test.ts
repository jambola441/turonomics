/**
 * Tests for opening a tab with no window, and for taking turns.
 *
 * The first is the 2026-11-29 failure reproduced: Chrome running with every
 * window closed rejects `tabs.create` with "No current window".
 */

import assert from "node:assert/strict";
import { test } from "node:test";

import { isNoWindow, openTab, serialiser, type TabOpener } from "./tabs.js";

/** A Chrome with `windows` windows open, recording what it was asked to do. */
function fakeChrome(windows: number): TabOpener & { calls: string[] } {
  const calls: string[] = [];
  let nextId = 100;
  return {
    calls,
    async createTab({ url, active }) {
      calls.push(`tab ${url} active=${active}`);
      if (windows === 0) throw new Error("No current window");
      return { id: nextId++ };
    },
    async createWindow({ url, focused }) {
      calls.push(`window ${url} focused=${focused}`);
      windows += 1;
      return { tabs: [{ id: nextId++ }] };
    },
  };
}

test("with a window open, the tab goes in it and no window is made", async () => {
  const chromeLike = fakeChrome(1);
  assert.equal(await openTab(chromeLike, "https://example.test/"), 100);
  assert.deepEqual(chromeLike.calls, ["tab https://example.test/ active=false"]);
});

test("with no window, a window is made instead of failing with 'No current window'", async () => {
  const chromeLike = fakeChrome(0);
  assert.equal(await openTab(chromeLike, "https://example.test/"), 100);
  assert.deepEqual(chromeLike.calls, [
    "tab https://example.test/ active=false",
    "window https://example.test/ focused=false",
  ]);
});

test("a background tab's window is not focused, and a visible one's is", async () => {
  const hidden = fakeChrome(0);
  await openTab(hidden, "https://example.test/", false);
  assert.ok(hidden.calls.includes("window https://example.test/ focused=false"));
  const visible = fakeChrome(0);
  await openTab(visible, "https://example.test/", true);
  assert.ok(visible.calls.includes("window https://example.test/ focused=true"));
});

test("two commands in the same second with no window each get a tab", async () => {
  const chromeLike = fakeChrome(0);
  const ids = await Promise.all([
    openTab(chromeLike, "https://one.test/"),
    openTab(chromeLike, "https://two.test/"),
  ]);
  assert.equal(new Set(ids).size, 2);
});

test("any other refusal is passed on, not papered over with a window", async () => {
  const chromeLike: TabOpener = {
    createTab: async () => {
      throw new Error("Tabs cannot be edited right now");
    },
    createWindow: async () => {
      throw new Error("should not be reached");
    },
  };
  await assert.rejects(openTab(chromeLike, "https://example.test/"), /cannot be edited/);
});

test("a window that comes back without a tab is an error, not an undefined id", async () => {
  const chromeLike: TabOpener = {
    createTab: async () => {
      throw new Error("No current window");
    },
    createWindow: async () => ({ tabs: [] }),
  };
  await assert.rejects(openTab(chromeLike, "https://example.test/"), /no window/);
});

test("only Chrome's no-window messages count as no window", () => {
  assert.equal(isNoWindow(new Error("No current window")), true);
  assert.equal(isNoWindow("No last-focused window"), true);
  assert.equal(isNoWindow(new Error("No tab with id: 7")), false);
});

test("serialised work runs one at a time, in order, and survives a failure", async () => {
  const turn = serialiser();
  const log: string[] = [];
  const job = (name: string, fail = false) => async () => {
    log.push(`${name} start`);
    await new Promise((resolve) => setTimeout(resolve, 5));
    log.push(`${name} end`);
    if (fail) throw new Error(name);
    return name;
  };
  const first = turn(job("a", true));
  const second = turn(job("b"));
  await assert.rejects(first, /a/);
  assert.equal(await second, "b");
  assert.deepEqual(log, ["a start", "a end", "b start", "b end"]);
});
