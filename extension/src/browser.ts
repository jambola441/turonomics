/**
 * Which browser this copy of the extension is, and whether it is the one the
 * site hands commands to.
 *
 * The extension can be loaded in more than one browser with the same token: a
 * second computer, an old profile. The API could not tell them apart, so a
 * copy logged out of E-ZPass took the reads meant for the one logged in. Each
 * copy now makes up an id the first time it runs and sends it with every
 * request; one of them can be marked active, and the rest stand by.
 */

/** A browser as `/api/commands` lists it. */
export interface ListedBrowser {
  id: string;
  name: string | null;
  version: string | null;
  seen_at: string;
  listening: boolean;
  active: boolean;
}

/**
 * This copy's id, made once and kept. Reloading or updating the extension
 * keeps it; removing the extension and loading it again makes a new one.
 */
export async function browserId(): Promise<string> {
  const stored = await chrome.storage.local.get(["browserId"]);
  if (typeof stored.browserId === "string" && /^[A-Za-z0-9-]{8,64}$/.test(stored.browserId)) {
    return stored.browserId;
  }
  const made = crypto.randomUUID();
  await chrome.storage.local.set({ browserId: made });
  return made;
}

/** "Chrome 142 on mac": enough to tell a laptop's copy from the Mac Mini's. */
export function browserName(userAgent: string, os?: string): string {
  const edge = /Edg\/(\d+)/.exec(userAgent);
  const chrome = /Chrome\/(\d+)/.exec(userAgent);
  const browser = edge ? `Edge ${edge[1]}` : chrome ? `Chrome ${chrome[1]}` : "A browser";
  return os ? `${browser} on ${os}` : browser;
}

/** The headers that say which browser is asking. */
export async function browserHeaders(): Promise<Record<string, string>> {
  let os: string | undefined;
  try {
    os = (await chrome.runtime.getPlatformInfo()).os;
  } catch {
    os = undefined;
  }
  return {
    "X-Extension-Browser": await browserId(),
    "X-Extension-Name": browserName(navigator.userAgent, os),
  };
}

/**
 * What to tell the person looking at this browser's popup, and whether to
 * offer to make this one the active one.
 */
export function describeStanding(
  browsers: ListedBrowser[] | undefined,
  mine: string,
): { text: string; offer: boolean } {
  if (!browsers) {
    return { text: "This Turonomics is too old to say which browser runs commands.", offer: false };
  }
  const active = browsers.find((b) => b.active);
  const others = browsers.filter((b) => b.id !== mine && b.listening).length;
  if (active?.id === mine) {
    return {
      text: others
        ? `This browser runs what the site asks for. ${others} other${others === 1 ? " is" : "s are"} standing by.`
        : "This browser runs what the site asks for.",
      offer: false,
    };
  }
  if (active) {
    const who = active.name ?? "Another browser";
    const state = active.listening ? "" : " (not listening now)";
    return { text: `Standing by: ${who}${state} runs what the site asks for.`, offer: true };
  }
  return {
    text: others
      ? `No browser is chosen, and ${others} other${others === 1 ? " is" : "s are"} listening: whichever asks first runs each command.`
      : "No browser is chosen: any browser with the extension runs what the site asks for.",
    offer: true,
  };
}
