/**
 * Keeping the E-ZPass session alive, noticing when it is gone, and the one
 * careful attempt at logging back in.
 *
 * Everything that decides something is a pure function over plain data, as in
 * tolls.ts, so `npm test` reaches it without a browser or an account. The two
 * functions that run inside the page are at the bottom; they collect facts and
 * decide nothing.
 *
 * What this never does: read, store, log or send the password. The page
 * functions report whether a field has something in it, never what. When
 * Chrome has filled the password but holds it back from the page until a
 * person clicks, the extension clicks the password field once through
 * chrome.debugger, as a person would; Chrome then hands the page its own saved
 * password, and the extension still never sees it. A CAPTCHA,
 * a bot challenge or a one-time code ends the attempt at once and is left to
 * the owner.
 */

// ---------------------------------------------------------------------------
// The keep-alive
// ---------------------------------------------------------------------------

export const KEEPALIVE_ALARM = "turonomics-ezpass-keepalive";

/**
 * How often the session route is touched, in minutes.
 *
 * Still a guess, but a measured one. At 180 the session did not survive to
 * the first touch, twice: logged in by hand on Dec 1 and Dec 4 2026, found
 * logged out at the next touch three hours later both times. The site is
 * said to drop an idle session after about ten minutes, so the touch now
 * comes at half that: at ten it would race the timeout. Whether a touch extends the session is still not
 * known: every one is recorded (logged in or out, and when) in extension
 * storage and sent to the API, and if a session now outlives three hours the
 * touch is what kept it.
 */
export const KEEPALIVE_MINUTES = 5;
/** The first touch after install or start-up, so there is a measurement the same day. */
export const KEEPALIVE_FIRST_MINUTES = 2;

/** How many checks are kept in extension storage. A week at one every five minutes is 2016. */
export const CHECK_HISTORY = 2100;

export type SessionState = "in" | "out" | "unknown";
export type CheckSource = "keepalive" | "read" | "relogin";

/** What the session route answered, as facts. The token itself never leaves the page. */
export interface SessionProbe {
  status: number;
  /** Whether the answer parsed as JSON. A bot challenge is HTML. */
  json: boolean;
  /** Whether that JSON carried an access token. */
  token: boolean;
  /** The first of a non-JSON answer, to tell a block from an outage. */
  text: string;
}

/**
 * Logged in, logged out, or cannot tell.
 *
 * "Out" is only said when the site itself answered and gave no token. A
 * refusal, an outage or a challenge page is "unknown": calling that a logout
 * would send an alert that is not true, and start a login the site would see
 * as one more automated request while it is already refusing them.
 */
export function sessionVerdict(probe: SessionProbe | null | undefined): SessionState {
  if (!probe) return "unknown";
  if (probe.token) return "in";
  if (probe.status === 401) return "out";
  if (probe.json && probe.status >= 200 && probe.status < 300) return "out";
  return "unknown";
}

/** One check of the session, as kept in storage and sent to the API. */
export interface SessionCheck {
  /** Milliseconds since the epoch. */
  at: number;
  state: SessionState;
  source: CheckSource;
  /** Why an automatic login stopped, when one was tried. */
  obstacle?: Obstacle;
  /** A login attempt follows this check; the API holds its alert for the outcome. */
  pending?: boolean;
  /** Set once the API has it. */
  reported?: boolean;
}

/** Where the session stands, from the checks so far. */
export interface SessionRecord {
  /** Null before the first check that could tell. */
  state: "in" | "out" | null;
  /** When it was last seen in that state. */
  checkedAt: number | null;
  /** When it was first seen in that state: the start of this login, or of this logout. */
  since: number | null;
}

export const NO_SESSION: SessionRecord = { state: null, checkedAt: null, since: null };

/** The record after one more check. A check that could not tell changes nothing. */
export function nextSession(previous: SessionRecord | null | undefined, check: SessionCheck): SessionRecord {
  const before = previous ?? NO_SESSION;
  if (check.state === "unknown") return before;
  return {
    state: check.state,
    checkedAt: check.at,
    since: before.state === check.state && before.since !== null ? before.since : check.at,
  };
}

/** The history with one more check, oldest dropped past the cap. */
export function appendCheck(history: SessionCheck[], check: SessionCheck, cap = CHECK_HISTORY): SessionCheck[] {
  return [...history, check].slice(-cap);
}

/** Whatever storage held, as a list of checks; anything else is dropped. */
export function readHistory(value: unknown): SessionCheck[] {
  if (!Array.isArray(value)) return [];
  return value.filter(
    (item): item is SessionCheck =>
      !!item &&
      typeof item === "object" &&
      typeof (item as SessionCheck).at === "number" &&
      ["in", "out", "unknown"].includes((item as SessionCheck).state)
  );
}

/** Whatever storage held, as a session record. */
export function readSession(value: unknown): SessionRecord {
  if (!value || typeof value !== "object") return NO_SESSION;
  const record = value as SessionRecord;
  if (record.state !== "in" && record.state !== "out") return NO_SESSION;
  return {
    state: record.state,
    checkedAt: typeof record.checkedAt === "number" ? record.checkedAt : null,
    since: typeof record.since === "number" ? record.since : null,
  };
}

/**
 * A reason not to touch the session now, or null.
 *
 * Not while the site is being left alone after a refusal, and not when
 * something else (a read, an earlier touch) saw the session within half an
 * interval: that already did what a keep-alive would.
 */
export function keepAliveGate(now: number, lastSeenAt: number | null, blockedUntil: number | null): string | null {
  if (blockedUntil !== null && now < blockedUntil) return "paused after a refusal by the site";
  const halfInterval = (KEEPALIVE_MINUTES * 60_000) / 2;
  if (lastSeenAt !== null && now - lastSeenAt < halfInterval) return "the session was seen recently";
  return null;
}

/** The session as one line for the popup. */
export function describeSession(record: SessionRecord, now: number): string {
  if (record.state === null || record.checkedAt === null) return "E-ZPass session: not checked yet";
  const ago = (ms: number): string => {
    const minutes = Math.max(0, Math.round((now - ms) / 60_000));
    if (minutes < 60) return `${minutes} min ago`;
    const hours = Math.round(minutes / 60);
    return hours < 48 ? `${hours}h ago` : `${Math.round(hours / 24)}d ago`;
  };
  const state = record.state === "in" ? "logged in" : "LOGGED OUT";
  const since = record.since !== null && record.since !== record.checkedAt ? `, first seen so ${ago(record.since)}` : "";
  return `E-ZPass session: ${state}, checked ${ago(record.checkedAt)}${since}`;
}

// ---------------------------------------------------------------------------
// Logging back in
// ---------------------------------------------------------------------------

/**
 * How long after one automatic login before another may be tried, whatever
 * has happened in between. Long on purpose: a saved password that is wrong
 * must not be submitted often enough to lock the account.
 */
export const RELOGIN_BACKOFF_MS = 24 * 60 * 60_000;
/** How long Chrome's password manager is given to fill the form. */
export const AUTOFILL_WAIT_MS = 6_000;
export const AUTOFILL_POLL_MS = 1_000;
/** After submitting: how many looks, this far apart, before giving up. */
export const AFTER_SUBMIT_POLLS = 8;
export const AFTER_SUBMIT_POLL_MS = 2_500;

/** Why an automatic login stopped. The words for each are in `OBSTACLES`. */
export type Obstacle =
  | "captcha"
  | "bot-challenge"
  | "two-factor"
  | "no-login-form"
  | "not-a-login-form"
  | "not-autofilled"
  | "autofill-held-back"
  | "click-refused"
  | "no-submit-button"
  | "rejected"
  | "no-session-after-submit"
  | "wrong-site"
  | "error";

export const OBSTACLES: Record<Obstacle, string> = {
  captcha: "the login page has a CAPTCHA",
  "bot-challenge": "the site answered with a bot challenge",
  "two-factor": "the site asked for a one-time code",
  "no-login-form": "no login form was found",
  "not-a-login-form": "the page with a password field did not look like a login form",
  "not-autofilled": "Chrome did not fill in a saved password",
  "autofill-held-back": "Chrome filled the form but holds the password back until someone clicks the page",
  "click-refused": "Chrome would not let the extension click the page to release the saved password",
  "no-submit-button": "the login form had no button to press",
  rejected: "the site refused the saved password",
  "no-session-after-submit": "the form was submitted but no session followed",
  "wrong-site": "the tab was not on e-zpassny.com",
  error: "the attempt failed before it reached the form",
};

/** The last automatic login, as kept in storage. */
export interface ReloginRecord {
  at: number;
  /** `since` of the logout it was for: one attempt per logout. */
  loggedOutAt: number | null;
  outcome: "started" | "in" | Obstacle;
}

export function readRelogin(value: unknown): ReloginRecord | null {
  if (!value || typeof value !== "object") return null;
  const record = value as ReloginRecord;
  if (typeof record.at !== "number") return null;
  return {
    at: record.at,
    loggedOutAt: typeof record.loggedOutAt === "number" ? record.loggedOutAt : null,
    outcome: record.outcome,
  };
}

/**
 * A reason not to try logging in now, or null.
 *
 * Off unless the owner turned it on. Then at most one attempt per logout, at
 * least `RELOGIN_BACKOFF_MS` after the last one, and never again after the
 * site has refused the saved password until someone has logged in by hand or
 * switched the setting off and on.
 */
export function reloginGate(input: {
  enabled: boolean;
  now: number;
  /** When this logout was first seen. */
  loggedOutAt: number | null;
  last: ReloginRecord | null;
  /** The site refused the saved password and nobody has logged in by hand since. */
  rejected: boolean;
}): string | null {
  if (!input.enabled) return "automatic login is off";
  if (input.rejected) return "the site refused the saved password last time; waiting for someone to log in by hand";
  const last = input.last;
  if (!last) return null;
  if (last.loggedOutAt !== null && last.loggedOutAt === input.loggedOutAt) {
    return "already tried once for this logout";
  }
  const waited = input.now - last.at;
  if (waited < RELOGIN_BACKOFF_MS) {
    const hours = Math.ceil((RELOGIN_BACKOFF_MS - waited) / 3_600_000);
    return `tried recently; not again for another ${hours}h`;
  }
  return null;
}

/**
 * What a page looks like, as facts collected by `ezpassLoginInPage`.
 *
 * No field's contents are in here, only whether it has any. `text` is the
 * page's own words and is used for matching only: nothing from it is logged,
 * stored or sent, because a logged-in page carries the account holder's name.
 */
export interface LoginSnapshot {
  host: string;
  path: string;
  text: string;
  /** Where each iframe and script comes from, without its query. */
  frames: string[];
  scripts: string[];
  /** Password fields a person could see. */
  passwords: number;
  usernameFound: boolean;
  usernameFilled: boolean;
  passwordFilled: boolean;
  /** Chrome marks the password as autofilled, but the page cannot see a value. */
  heldBack: boolean;
  /** A field that asks for a one-time code. */
  otp: boolean;
  keep: "ticked" | "unticked" | "missing";
  /** A button that submits the password's form. */
  submit: boolean;
  /** Where the page's own "Log in" links go. */
  loginLinks: string[];
  /** Set by a call asked to act: whether it pressed the button. */
  submitted?: boolean;
}

const CAPTCHA_SOURCE = /recaptcha|hcaptcha|turnstile|challenges\.cloudflare\.com|arkoselabs|funcaptcha|geetest|captcha/i;
const CAPTCHA_TEXT = /captcha|i(?:'| a)m not a robot|verify (?:that )?you(?:'re| are) (?:a )?human/i;
// Imperva's script is on every page of the site, so the script alone means
// nothing. Its challenge is an iframe of the same resource and these words.
const CHALLENGE_FRAME = /_Incapsula_Resource|incapsula|imperva/i;
const CHALLENGE_TEXT =
  /request unsuccessful|incident id|pardon our interruption|unusual (?:activity|traffic)|automated (?:access|requests?|traffic)|access denied|(?:has been|was|been) blocked|checking your browser/i;
const TWO_FACTOR_TEXT =
  /verification code|one[- ]time (?:pass)?(?:code|word)|security code|authentication code|two[- ](?:factor|step)|2[- ]step|multi[- ]factor|enter the code|(?:sent|texted|emailed) (?:you )?(?:a|the) code/i;
const REJECTED_TEXT =
  /incorrect|invalid|did(?: not|n't) match|does(?: not|n't) match|not recogni[sz]ed|try again|locked|too many (?:attempts|tries)|unable to (?:log|sign)/i;

function obstacleOnPage(page: LoginSnapshot): Obstacle | null {
  if (!/(^|\.)e-zpassny\.com$/i.test(page.host)) return "wrong-site";
  if ([...page.frames, ...page.scripts].some((source) => CAPTCHA_SOURCE.test(source)) || CAPTCHA_TEXT.test(page.text)) {
    return "captcha";
  }
  if (page.frames.some((source) => CHALLENGE_FRAME.test(source)) || CHALLENGE_TEXT.test(page.text)) {
    return "bot-challenge";
  }
  if (page.otp || TWO_FACTOR_TEXT.test(page.text)) return "two-factor";
  return null;
}

export type LoginDecision =
  | { action: "submit" }
  | { action: "release" }
  | { action: "follow"; url: string }
  | { action: "stop"; obstacle: Obstacle };

/**
 * What to do with the page in front of us: press the button, go to the page's
 * own login link, click once to release a held-back password, or stop.
 *
 * Stopping is the default. The button is pressed only when the page is the
 * site's, shows no CAPTCHA, challenge or code step, has exactly one password
 * field with a username beside it, and Chrome has put something in both.
 * A challenge or a code step is checked first, so it wins over everything.
 */
export function decideLogin(page: LoginSnapshot, mayFollow = false, mayRelease = false): LoginDecision {
  const obstacle = obstacleOnPage(page);
  if (obstacle) return { action: "stop", obstacle };
  if (page.passwords === 0) {
    const link = mayFollow ? page.loginLinks.find(isEzpassPage) : undefined;
    return link ? { action: "follow", url: link } : { action: "stop", obstacle: "no-login-form" };
  }
  // Two password fields is a registration or a change-password form.
  if (page.passwords > 1 || !page.usernameFound) return { action: "stop", obstacle: "not-a-login-form" };
  // Chrome shows the saved password but gives it to the page only after a
  // person's click. One click is allowed, on the field itself; if it is still
  // held back after that, a person has to do it.
  if (page.heldBack) return mayRelease ? { action: "release" } : { action: "stop", obstacle: "autofill-held-back" };
  if (!page.usernameFilled || !page.passwordFilled) return { action: "stop", obstacle: "not-autofilled" };
  if (!page.submit) return { action: "stop", obstacle: "no-submit-button" };
  return { action: "submit" };
}

/** Whether a link stays on the site, over https. */
export function isEzpassPage(url: string): boolean {
  try {
    const parsed = new URL(url);
    return parsed.protocol === "https:" && /(^|\.)e-zpassny\.com$/i.test(parsed.hostname);
  } catch {
    return false;
  }
}

/**
 * What the page says after the button was pressed, when no session has
 * appeared yet: an obstacle that ends the attempt, or null to look again.
 *
 * The form is never submitted a second time, whatever this says.
 */
export function afterSubmit(page: LoginSnapshot): Obstacle | null {
  const obstacle = obstacleOnPage(page);
  if (obstacle) return obstacle;
  if (page.passwords > 0 && REJECTED_TEXT.test(page.text)) return "rejected";
  return null;
}

// ---------------------------------------------------------------------------
// In the page
// ---------------------------------------------------------------------------
// Both are handed to chrome.scripting.executeScript, which sends the function's
// own text to the page: they can use nothing from outside themselves.

/** Ask the site's session route whether there is a session, from inside an e-zpassny.com page. */
export async function ezpassSessionInPage(): Promise<SessionProbe> {
  try {
    const response = await fetch("/api/auth/session", {
      credentials: "include",
      headers: { Accept: "application/json" },
    });
    const raw = await response.text();
    let body: unknown = null;
    let json = true;
    try {
      body = JSON.parse(raw);
    } catch {
      json = false;
    }
    const token =
      json && !!body && typeof body === "object" && typeof (body as { accessToken?: unknown }).accessToken === "string"
        ? (body as { accessToken: string }).accessToken.length > 0
        : false;
    // The token stays here: only whether there was one goes back.
    return { status: response.status, json, token, text: json ? "" : raw.slice(0, 400) };
  } catch (error) {
    return { status: 0, json: false, token: false, text: error instanceof Error ? error.message : String(error) };
  }
}

/**
 * Describe the page and, when `act` is true and both fields are filled, tick
 * "Keep me Logged In" and press the form's own button.
 *
 * It looks at whether a field has a value and never at the value. It types
 * nothing: a form Chrome did not fill is left as it is.
 */
export function ezpassLoginInPage(act: boolean): LoginSnapshot {
  const shown = (element: Element): boolean => {
    const input = element as HTMLInputElement;
    if (input.type === "hidden" || input.disabled || element.closest("[hidden]")) return false;
    const style = getComputedStyle(element);
    return style.display !== "none" && style.visibility !== "hidden";
  };
  const autofilled = (element: Element): boolean => {
    try {
      return element.matches(":-webkit-autofill");
    } catch {
      return false;
    }
  };
  const words = (input: HTMLInputElement): string =>
    [
      input.name,
      input.id,
      input.placeholder,
      input.getAttribute("aria-label") ?? "",
      input.getAttribute("autocomplete") ?? "",
      ...Array.from(input.labels ?? []).map((label) => label.textContent ?? ""),
      input.closest("label")?.textContent ?? "",
    ].join(" ");
  const source = (value: string | null): string => (value ?? "").split("?")[0].slice(0, 200);

  const inputs = Array.from(document.querySelectorAll("input")).filter(shown);
  const passwords = inputs.filter((input) => input.type === "password");
  const password = passwords[0];
  const form: ParentNode = password?.form ?? document;
  const username = password
    ? Array.from(form.querySelectorAll("input"))
        .filter(shown)
        .find((input) => input !== password && ["text", "email", "tel", ""].includes(input.type))
    : undefined;
  const otp = inputs.some(
    (input) =>
      input !== password &&
      input !== username &&
      input.type !== "checkbox" &&
      /one-time-code|\botp\b|one.?time|verification|\b2fa\b|\bmfa\b|security.?code|auth(?:entication)?.?code/i.test(
        words(input)
      )
  );
  const keep = inputs.find(
    (input) => input.type === "checkbox" && /keep me (?:logged|signed) in|remember me|stay (?:logged|signed) in/i.test(words(input))
  );
  const submit = password
    ? (Array.from(form.querySelectorAll("button, input[type=submit]")).filter(shown) as (HTMLButtonElement | HTMLInputElement)[]).find(
        (button) => button.type === "submit" || /^\s*(?:log ?in|sign ?in)\s*$/i.test(button.textContent ?? "")
      )
    : undefined;
  const loginLinks = Array.from(document.querySelectorAll("a[href]"))
    .filter((link) => /^\s*(?:log ?in|sign ?in|account log ?in)\s*$/i.test(link.textContent ?? ""))
    .map((link) => (link as HTMLAnchorElement).href)
    .slice(0, 5);

  const snapshot: LoginSnapshot = {
    host: location.hostname,
    path: location.pathname,
    text: ((document.body as HTMLElement | null)?.innerText ?? document.body?.textContent ?? "").replace(/\s+/g, " ").slice(0, 8000),
    frames: Array.from(document.querySelectorAll("iframe")).map((frame) => source(frame.getAttribute("src"))),
    scripts: Array.from(document.querySelectorAll("script[src]")).map((script) => source(script.getAttribute("src"))),
    passwords: passwords.length,
    usernameFound: !!username,
    usernameFilled: !!username && username.value.length > 0,
    passwordFilled: !!password && password.value.length > 0,
    heldBack: !!password && password.value.length === 0 && autofilled(password),
    otp,
    keep: keep ? (keep.checked ? "ticked" : "unticked") : "missing",
    submit: !!submit,
    loginLinks,
  };

  if (act) {
    snapshot.submitted = false;
    if (passwords.length === 1 && username && submit && snapshot.usernameFilled && snapshot.passwordFilled && !otp) {
      // A click, not `checked = true`: the site's own handlers have to see it.
      if (keep && !keep.checked) keep.click();
      snapshot.keep = keep ? (keep.checked ? "ticked" : "unticked") : "missing";
      submit.click();
      snapshot.submitted = true;
    }
  }
  return snapshot;
}

/**
 * Bring the one visible password field into view and say where its middle is,
 * in the page's CSS pixels, for a click from chrome.debugger. Null when there
 * is not exactly one, or it has no size.
 *
 * It reads the field's place on the page and nothing in it.
 */
export function passwordPointInPage(): { x: number; y: number } | null {
  const fields = Array.from(document.querySelectorAll("input[type=password]")).filter((element) => {
    const input = element as HTMLInputElement;
    if (input.disabled || element.closest("[hidden]")) return false;
    const style = getComputedStyle(element);
    return style.display !== "none" && style.visibility !== "hidden";
  }) as HTMLInputElement[];
  if (fields.length !== 1) return null;
  const field = fields[0];
  field.scrollIntoView({ block: "center", inline: "center" });
  const rect = field.getBoundingClientRect();
  if (rect.width <= 0 || rect.height <= 0) return null;
  return { x: Math.round(rect.left + rect.width / 2), y: Math.round(rect.top + rect.height / 2) };
}
