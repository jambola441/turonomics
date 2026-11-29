/**
 * Opening a tab when Chrome may have no window, and taking turns.
 *
 * `chrome.tabs.create` puts the tab in the "current window". On a Mac, Chrome
 * keeps running with every window closed, and then there is no current window:
 * the call rejects with "No current window" and nothing is opened. That is the
 * state a computer left alone to run commands ends up in, and it is what a
 * queued E-ZPass read met on 2026-11-29 ("the run failed: No current window").
 *
 * Kept apart from background.ts, behind the two calls it needs, so the failure
 * can be reproduced by `npm test` without a browser.
 */

/** The two Chrome calls this needs; `chrome.tabs.create` and `chrome.windows.create` fit. */
export interface TabOpener {
  createTab(options: { url: string; active: boolean }): Promise<{ id?: number }>;
  createWindow(options: { url: string; focused: boolean }): Promise<{ tabs?: { id?: number }[] } | undefined>;
}

/** Whether an error is Chrome saying there is no window to put a tab in. */
export function isNoWindow(error: unknown): boolean {
  const message = error instanceof Error ? error.message : String(error);
  return /no (?:current|last-focused|browser) window/i.test(message);
}

/**
 * Open `url` in a tab and return its id, making a window when there is none.
 *
 * The tab is tried first, so a Chrome with a window open behaves exactly as it
 * did. Only "no window" falls through to a new window; any other refusal is
 * passed on, because a second attempt would not fix it. A background tab's
 * window is opened unfocused, so it does not take the keyboard from whoever is
 * at the computer.
 */
export async function openTab(chromeLike: TabOpener, url: string, active = false): Promise<number> {
  try {
    const tab = await chromeLike.createTab({ url, active });
    if (tab.id !== undefined) return tab.id;
  } catch (error) {
    if (!isNoWindow(error)) throw error;
  }
  const created = await chromeLike.createWindow({ url, focused: active });
  const id = created?.tabs?.[0]?.id;
  if (id === undefined) throw new Error("could not open a tab: Chrome has no window and would not make one");
  return id;
}

/**
 * A queue of one: each piece of work starts when the one before has finished,
 * whether it succeeded or threw.
 *
 * E-ZPass work comes from three places (the popup, a command from the site and
 * the keep-alive alarm) and none of them should be opening a tab, or logging
 * in, while another is.
 */
export function serialiser(): <T>(work: () => Promise<T>) => Promise<T> {
  let tail: Promise<unknown> = Promise.resolve();
  return <T>(work: () => Promise<T>): Promise<T> => {
    const run = tail.then(work, work);
    tail = run.catch(() => undefined);
    return run;
  };
}
