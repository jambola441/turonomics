/**
 * Popup script — runs in the extension popup window.
 *
 * Two flows, the same shape:
 *
 * Turo:    find the turo.com tab → SCRAPE_TRIPS → DOWNLOAD_CSV, and a file
 *          lands in Downloads.
 * E-ZPass: SEND_TOLLS from any page; the worker reads E-ZPass's API and the
 *          statement goes straight to the API. No file in between, because the
 *          point of it is not having to remember to do this by hand.
 */

import { browserId, describeStanding, type ListedBrowser } from "./browser.js";
import { describeSession, OBSTACLES, readRelogin, readSession } from "./ezpass-session.js";
import { describeFiling, describePull } from "./turo.js";
import type { MessageType, SendTollsResult, TuroTrip } from "./types.js";

const exportBtn = document.getElementById("exportBtn") as HTMLButtonElement;
const statusEl = document.getElementById("status") as HTMLDivElement;
const resultEl = document.getElementById("result") as HTMLDivElement;
const tripCountEl = document.getElementById("tripCount") as HTMLSpanElement;

function showStatus(msg: string, isError = false): void {
  statusEl.textContent = msg;
  statusEl.className = `status${isError ? " error" : ""}`;
  statusEl.classList.remove("hidden");
}

function showResult(count: number): void {
  tripCountEl.textContent = String(count);
  resultEl.classList.remove("hidden");
}

function reset(): void {
  statusEl.className = "status hidden";
  resultEl.classList.add("hidden");
}

async function getActiveTuroTab(): Promise<chrome.tabs.Tab | null> {
  const tabs = await chrome.tabs.query({ active: true, currentWindow: true });
  const tab = tabs[0];
  if (!tab?.url?.includes("turo.com")) return null;
  return tab;
}

async function scrapeTrips(tabId: number): Promise<TuroTrip[]> {
  // Ensure the content script is injected (handles cases where the tab was
  // opened before the extension was installed)
  await chrome.scripting.executeScript({
    target: { tabId },
    files: ["dist/content.js"],
  }).catch(() => {
    // Script may already be injected — ignore the error
  });

  return new Promise((resolve, reject) => {
    chrome.tabs.sendMessage(
      tabId,
      { type: "SCRAPE_TRIPS" } satisfies MessageType,
      (response: MessageType | undefined) => {
        if (chrome.runtime.lastError) {
          reject(new Error(chrome.runtime.lastError.message));
          return;
        }
        if (!response) {
          reject(new Error("No response from content script."));
          return;
        }
        if (response.type === "TRIPS_RESULT") {
          resolve(response.trips);
        } else if (response.type === "TRIPS_ERROR") {
          reject(new Error(response.error));
        } else {
          reject(new Error("Unexpected response from content script."));
        }
      }
    );
  });
}

exportBtn.addEventListener("click", async () => {
  reset();
  exportBtn.disabled = true;
  showStatus("Looking for Turo tab...");

  try {
    const tab = await getActiveTuroTab();
    if (!tab?.id) {
      showStatus(
        "No active Turo tab found. Navigate to turo.com/us/en/host-dashboard/trips first.",
        true
      );
      return;
    }

    showStatus("Scraping trip list...");
    const trips = await scrapeTrips(tab.id);

    if (trips.length === 0) {
      showStatus("No trips found in the last 90 days.", true);
      return;
    }

    // Note: the content script already fetched detail pages for exact times
    // before returning, so trips arrive fully enriched.
    showStatus(`Downloading CSV for ${trips.length} trips...`);
    chrome.runtime.sendMessage({ type: "DOWNLOAD_CSV", trips } satisfies MessageType);

    statusEl.classList.add("hidden");
    showResult(trips.length);
  } catch (err) {
    showStatus(err instanceof Error ? err.message : String(err), true);
  } finally {
    exportBtn.disabled = false;
  }
});


// ---------------------------------------------------------------------------
// E-ZPass → the API
// ---------------------------------------------------------------------------
const tollsBtn = document.getElementById("tollsBtn") as HTMLButtonElement;
const tollsResultEl = document.getElementById("tollsResult") as HTMLDivElement;
const tollsReportWrap = document.getElementById("tollsReportWrap") as HTMLDetailsElement;
const tollsReportEl = document.getElementById("tollsReport") as HTMLPreElement;

const apiBaseEl = document.getElementById("apiBase") as HTMLInputElement;
const tollsTokenEl = document.getElementById("tollsToken") as HTMLInputElement;
const tollsMonthsEl = document.getElementById("tollsMonths") as HTMLInputElement;
const autoReloginEl = document.getElementById("ezpassAutoRelogin") as HTMLInputElement;
const ezpassSessionEl = document.getElementById("ezpassSession") as HTMLDivElement;
const saveSettingsBtn = document.getElementById("saveSettings") as HTMLButtonElement;
const settingsSavedEl = document.getElementById("settingsSaved") as HTMLDivElement;

function showReport(report: string | undefined, open = true): void {
  if (!report) {
    tollsReportWrap.classList.add("hidden");
    return;
  }
  tollsReportEl.textContent = report;
  tollsReportWrap.classList.remove("hidden");
  tollsReportWrap.open = open;
}

/** The run log. */
function fullReport(result: SendTollsResult): string | undefined {
  return result.log?.length ? "=== run log ===\n" + result.log.join("\n") : undefined;
}

const copyLogBtn = document.getElementById("copyLogBtn") as HTMLButtonElement;
copyLogBtn.addEventListener("click", () => {
  void navigator.clipboard.writeText(tollsReportEl.textContent ?? "").then(() => {
    copyLogBtn.textContent = "Copied";
  });
});

function send<T extends MessageType>(target: number | null, message: MessageType): Promise<T> {
  return new Promise((resolve, reject) => {
    const callback = (response: MessageType | undefined) => {
      if (chrome.runtime.lastError) {
        reject(new Error(chrome.runtime.lastError.message));
        return;
      }
      if (!response) {
        reject(new Error("No response."));
        return;
      }
      resolve(response as T);
    };
    if (target === null) chrome.runtime.sendMessage(message, callback);
    else chrome.tabs.sendMessage(target, message, callback);
  });
}

/** What came back, in a sentence, including the cases that are not successes. */
function describeImport(result: SendTollsResult): { text: string; isError: boolean } {
  if (result.problem) {
    return { text: `Stopped: ${result.problem}`, isError: true };
  }
  if (!result.result) {
    return {
      text: "Nothing came back from E-ZPass. Check you're logged in at e-zpassny.com and try again.",
      isError: true,
    };
  }
  const { rows, imported, already_known, matched, unmatched, unknown_tags } = result.result;
  if (rows > 0 && imported === 0 && already_known === 0) {
    // Read rows, stored none: the API skips positive rows as payments, so
    // the site has changed how it signs a toll.
    return { text: `Read ${rows} rows and kept none. Nothing in them parsed as a toll charge.`, isError: true };
  }
  const parts: string[] = [];
  if (result.windows?.length) {
    const first = result.windows[result.windows.length - 1];
    parts.push(`${result.windows.length} date range${result.windows.length === 1 ? "" : "s"} since ${first.from}`);
  }
  parts.push(`${rows} rows read`, `${imported} new`);
  if (already_known) parts.push(`${already_known} already on file`);
  parts.push(`${matched} attributed`);
  if (unmatched) parts.push(`${unmatched} with nobody to bill`);
  if (unknown_tags.length) {
    parts.push(`${unknown_tags.length} unbound tag(s): ${unknown_tags.join(", ")}`);
  }
  return { text: parts.join(" · "), isError: false };
}

tollsBtn.addEventListener("click", async () => {
  reset();
  tollsResultEl.classList.add("hidden");
  showReport(undefined);
  tollsBtn.disabled = true;

  try {
    // From any page: the worker calls E-ZPass's own API from an open
    // e-zpassny.com tab or a hidden one, so only being logged in matters.
    showStatus("Reading E-ZPass three months at a time...");
    const sent = await send(null, { type: "SEND_TOLLS" });
    if (sent.type === "SEND_TOLLS_ERROR") throw new Error(sent.error);
    if (sent.type !== "SEND_TOLLS_RESULT") throw new Error("Unexpected response from the worker.");

    const described = describeImport(sent.result);
    copyLogBtn.textContent = "Copy log";
    if (described.isError) {
      showStatus(described.text, true);
      showReport(fullReport(sent.result));
    } else {
      statusEl.classList.add("hidden");
      tollsResultEl.textContent = described.text;
      tollsResultEl.classList.remove("hidden");
      showReport(fullReport(sent.result), false);
    }
  } catch (err) {
    showStatus(err instanceof Error ? err.message : String(err), true);
  } finally {
    tollsBtn.disabled = false;
  }
});

// ---------------------------------------------------------------------------
// Settings
// ---------------------------------------------------------------------------
void (async () => {
  const stored = await chrome.storage.local.get([
    "apiBase", "tollsToken", "tollsMonths", "ezpassAutoRelogin", "ezpassSession", "ezpassRelogin",
  ]);
  autoReloginEl.checked = stored.ezpassAutoRelogin === true;
  // Where the session stands and, if a login was tried, how it ended.
  const lines = [describeSession(readSession(stored.ezpassSession), Date.now())];
  const relogin = readRelogin(stored.ezpassRelogin);
  if (relogin && relogin.outcome !== "in" && relogin.outcome !== "started") {
    lines.push(`Last automatic login stopped: ${OBSTACLES[relogin.outcome] ?? relogin.outcome}.`);
  }
  ezpassSessionEl.textContent = lines.join(" ");
  if (stored.tollsMonths) tollsMonthsEl.value = String(stored.tollsMonths);
  if (stored.apiBase) apiBaseEl.value = String(stored.apiBase);
  if (stored.tollsToken) tollsTokenEl.value = String(stored.tollsToken);
})();

// ---------------------------------------------------------------------------
// "Pull trips from Turo"
// ---------------------------------------------------------------------------
const pullBtn = document.getElementById("pullBtn") as HTMLButtonElement;
const pullResultEl = document.getElementById("pullResult") as HTMLDivElement;
const pullReportWrap = document.getElementById("pullReportWrap") as HTMLDetailsElement;
const pullReportEl = document.getElementById("pullReport") as HTMLPreElement;

pullBtn.addEventListener("click", async () => {
  reset();
  pullResultEl.classList.add("hidden");
  pullReportWrap.classList.add("hidden");
  pullBtn.disabled = true;
  try {
    // Any page will do: the worker uses an open Turo tab, or a hidden one it
    // opens and closes, and only needs you logged in to Turo in this Chrome.
    showStatus("Asking Turo about each rental...");
    const reply = await send(null, { type: "PULL_TURO", tabId: await activeTuroTabId() });
    if (reply.type === "PULL_TURO_ERROR") throw new Error(reply.error);
    if (reply.type !== "PULL_TURO_RESULT") throw new Error("Unexpected response from the worker.");
    statusEl.classList.add("hidden");
    pullResultEl.textContent = describePull(reply.result);
    pullResultEl.classList.remove("hidden");
    // The detail lines are the point when something moved: which booking, and
    // where Turo's grace period actually falls.
    const lines = [
      ...reply.result.retimed.map((line) => `moved: ${line}`),
      ...reply.result.wrong_plate.map((line) => `plate: ${line}`),
      ...reply.result.grace_periods,
    ];
    if (lines.length) {
      pullReportEl.textContent = lines.join("\n");
      pullReportWrap.classList.remove("hidden");
    }
  } catch (error) {
    showStatus(error instanceof Error ? error.message : String(error), true);
  } finally {
    pullBtn.disabled = false;
  }
});

// ---------------------------------------------------------------------------
// "What does this page fetch?"
// ---------------------------------------------------------------------------
const probeBtn = document.getElementById("probeBtn") as HTMLButtonElement;
const probeNoteEl = document.getElementById("probeNote") as HTMLDivElement;
const probeReportWrap = document.getElementById("probeReportWrap") as HTMLDetailsElement;
const probeReportEl = document.getElementById("probeReport") as HTMLPreElement;
const probeCopyBtn = document.getElementById("probeCopy") as HTMLButtonElement;

probeBtn.addEventListener("click", async () => {
  reset();
  probeReportWrap.classList.add("hidden");
  probeBtn.disabled = true;
  probeNoteEl.classList.remove("hidden");
  try {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    if (!tab?.id || !isProbeable(tab.url)) {
      showStatus("Open a Turo page (a trip, an invoice) or the E-ZPass activity page first.", true);
      return;
    }
    showStatus("Reloading and watching what it fetches...");
    const reply = await send(null, { type: "PROBE_TURO", tabId: tab.id });
    if (reply.type === "PROBE_TURO_ERROR") throw new Error(reply.error);
    if (reply.type !== "PROBE_TURO_RESULT") throw new Error("Unexpected response from the worker.");
    statusEl.classList.add("hidden");
    probeReportEl.textContent = reply.report;
    probeReportWrap.classList.remove("hidden");
    probeReportWrap.open = true;
  } catch (error) {
    showStatus(error instanceof Error ? error.message : String(error), true);
  } finally {
    probeBtn.disabled = false;
    probeNoteEl.classList.add("hidden");
  }
});

const fileBtn = document.getElementById("fileBtn") as HTMLButtonElement;
const fileResultEl = document.getElementById("fileResult") as HTMLDivElement;

fileBtn.addEventListener("click", async () => {
  reset();
  fileResultEl.classList.add("hidden");
  fileBtn.disabled = true;
  try {
    showStatus("Drafting, attaching the evidence and filing...");
    const reply = await send(null, { type: "FILE_INVOICE", tabId: await activeTuroTabId() });
    if (reply.type === "FILE_INVOICE_ERROR") throw new Error(reply.error);
    if (reply.type !== "FILE_INVOICE_RESULT") throw new Error("Unexpected response from the worker.");
    statusEl.classList.add("hidden");
    fileResultEl.textContent = describeFiling(reply.result);
    fileResultEl.classList.remove("hidden");
  } catch (error) {
    showStatus(error instanceof Error ? error.message : String(error), true);
  } finally {
    fileBtn.disabled = false;
  }
});

const watchBtn = document.getElementById("watchBtn") as HTMLButtonElement;
const reportBtn = document.getElementById("reportBtn") as HTMLButtonElement;

/** The Turo or E-ZPass tab, or a message saying to open one. */
/** The Turo tab in front, if that is where the popup was opened; else none. */
async function activeTuroTabId(): Promise<number | undefined> {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  return tab?.id !== undefined && tab.url?.startsWith("https://turo.com/") ? tab.id : undefined;
}

async function turoTab(): Promise<chrome.tabs.Tab | null> {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  if (!tab?.id || !isProbeable(tab.url)) {
    showStatus("Open a Turo or E-ZPass page first.", true);
    return null;
  }
  return tab;
}

function isProbeable(url: string | undefined): boolean {
  return !!url && (url.startsWith("https://turo.com/") || url.includes("e-zpassny.com"));
}

watchBtn.addEventListener("click", async () => {
  reset();
  probeReportWrap.classList.add("hidden");
  watchBtn.disabled = true;
  try {
    const tab = await turoTab();
    if (!tab?.id) return;
    const reply = await send(null, { type: "WATCH_TURO", tabId: tab.id });
    if (reply.type === "PROBE_TURO_ERROR") throw new Error(reply.error);
    showStatus("Watching. Do the thing, then press report — the page reloaded, so fill the form now.");
  } catch (error) {
    showStatus(error instanceof Error ? error.message : String(error), true);
  } finally {
    watchBtn.disabled = false;
  }
});

reportBtn.addEventListener("click", async () => {
  reset();
  reportBtn.disabled = true;
  try {
    const tab = await turoTab();
    if (!tab?.id) return;
    const reply = await send(null, { type: "REPORT_WATCH", tabId: tab.id });
    if (reply.type === "PROBE_TURO_ERROR") throw new Error(reply.error);
    if (reply.type !== "PROBE_TURO_RESULT") throw new Error("Unexpected response from the worker.");
    statusEl.classList.add("hidden");
    probeReportEl.textContent = reply.report;
    probeReportWrap.classList.remove("hidden");
    probeReportWrap.open = true;
  } catch (error) {
    showStatus(error instanceof Error ? error.message : String(error), true);
  } finally {
    reportBtn.disabled = false;
  }
});

probeCopyBtn.addEventListener("click", async () => {
  await navigator.clipboard.writeText(probeReportEl.textContent ?? "");
  probeCopyBtn.textContent = "Copied";
  setTimeout(() => (probeCopyBtn.textContent = "Copy"), 1500);
});

saveSettingsBtn.addEventListener("click", async () => {
  await chrome.storage.local.set({
    apiBase: apiBaseEl.value.trim(),
    tollsToken: tollsTokenEl.value.trim(),
  });
  // Ticking it again after the site refused the saved password is the owner
  // saying the password is fixed, so the refusal is forgotten.
  const before = await chrome.storage.local.get(["ezpassAutoRelogin"]);
  if (autoReloginEl.checked && before.ezpassAutoRelogin !== true) {
    await chrome.storage.local.remove("ezpassReloginRejected");
  }
  await chrome.storage.local.set({ ezpassAutoRelogin: autoReloginEl.checked });
  // Blank means "the default", which is the absence of the key — undefined
  // would be dropped and leave the old number in place.
  const months = Number(tollsMonthsEl.value);
  if (months >= 1) await chrome.storage.local.set({ tollsMonths: Math.round(months) });
  else await chrome.storage.local.remove("tollsMonths");
  settingsSavedEl.classList.remove("hidden");
  setTimeout(() => settingsSavedEl.classList.add("hidden"), 1500);
});

// ---------------------------------------------------------------------------
// Which browser runs what the site asks for
// ---------------------------------------------------------------------------

const browserStandingEl = document.getElementById("browserStanding") as HTMLDivElement;
const useThisBrowserBtn = document.getElementById("useThisBrowser") as HTMLButtonElement;

async function apiSettings(): Promise<{ apiBase: string; headers: Record<string, string> }> {
  const stored = await chrome.storage.local.get(["apiBase", "tollsToken"]);
  const token = String(stored.tollsToken || "");
  return {
    apiBase: String(stored.apiBase || "https://turonomics.onrender.com").replace(/\/$/, ""),
    headers: {
      "Content-Type": "application/json",
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
    },
  };
}

function showStanding(browsers: ListedBrowser[] | undefined, mine: string): void {
  const { text, offer } = describeStanding(browsers, mine);
  browserStandingEl.textContent = text;
  useThisBrowserBtn.classList.toggle("hidden", !offer);
}

async function loadStanding(): Promise<void> {
  try {
    const { apiBase } = await apiSettings();
    const response = await fetch(`${apiBase}/api/commands?limit=1`);
    if (!response.ok) throw new Error(`the API answered ${response.status}`);
    const data = (await response.json()) as { browsers?: ListedBrowser[] };
    showStanding(data.browsers, await browserId());
  } catch (error) {
    browserStandingEl.textContent =
      `Could not ask which browser runs commands: ${error instanceof Error ? error.message : String(error)}`;
  }
}

useThisBrowserBtn.addEventListener("click", async () => {
  useThisBrowserBtn.disabled = true;
  try {
    const { apiBase, headers } = await apiSettings();
    const mine = await browserId();
    const response = await fetch(`${apiBase}/api/commands/browsers/active`, {
      method: "PUT",
      headers,
      body: JSON.stringify({ browser_id: mine }),
    });
    if (response.status === 404) {
      // Chosen before this browser has asked for work once, so the API has
      // not heard of it. The worker asks every few seconds.
      throw new Error("the site has not heard from this browser yet; try again in a few seconds");
    }
    if (!response.ok) throw new Error(`the API answered ${response.status}`);
    showStanding((await response.json()) as ListedBrowser[], mine);
  } catch (error) {
    browserStandingEl.textContent =
      `Not changed: ${error instanceof Error ? error.message : String(error)}`;
  } finally {
    useThisBrowserBtn.disabled = false;
  }
});

void loadStanding();
