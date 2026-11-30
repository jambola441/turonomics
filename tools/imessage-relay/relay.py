#!/usr/bin/env python3
"""Send Turonomics alerts as iMessages from this Mac.

The API runs on Render and cannot drive Messages.app, so this asks it for work
every 30 to 60 seconds, sends each text it is handed with ``osascript`` and
reports whether it went. Asking is also how the API knows a relay is running;
while nothing asks, alerts go by web push instead.

What it will and will not do:

* It sends only the texts the API hands it, to the handle the API gives with
  each one, which is the handle of a person on the ``people`` list who chose
  iMessage. It has no list of its own and takes no recipient from anywhere else.
* It never reads Messages' history (``chat.db``) and never replies.
* It needs nothing but the standard library of the Python that ships with
  macOS (3.9 or later).

Run ``relay.py --once`` to do one round and exit, or with no arguments to
loop. Configuration, all optional except the token:

  TURONOMICS_API          the API's base URL (default https://turonomics.onrender.com)
  IMESSAGE_RELAY_TOKEN    the token set on the API; or put it in the token file
  --token-file PATH       default ~/.config/turonomics/imessage-relay-token
  --interval SECONDS      between rounds, 30 to 60 (default 45)
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, Optional

VERSION = "1.0.0"
DEFAULT_API = "https://turonomics.onrender.com"
DEFAULT_TOKEN_FILE = "~/.config/turonomics/imessage-relay-token"
# At most this many texts in one round, so a backlog cannot turn into a flood.
PER_ROUND = 10
OSASCRIPT_TIMEOUT = 30

log = logging.getLogger("imessage-relay")

# The same two shapes the API accepts. Checked again here so that nothing but
# a phone number or an email ever reaches Messages as a recipient.
_PHONE = re.compile(r"\+[1-9]\d{7,14}")
_EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")

# Text and handle go through argv: AppleScript's ``on run`` receives them as a
# list, so nothing from a message is ever spliced into script source. The same
# approach as the Claude iMessage plugin, sending to a handle rather than to a
# chat id, because this never reads chat.db to learn one.
SEND_SCRIPT = """on run argv
  set theText to item 1 of argv
  set theHandle to item 2 of argv
  tell application "Messages"
    set theService to 1st account whose service type = iMessage
    send theText to participant theHandle of theService
  end tell
end run
"""

# What osascript says when macOS has not let this program control Messages.
NOT_AUTHORISED = "-1743"


def send_imessage(handle: str, text: str) -> Optional[str]:
    """Send one iMessage. Returns None when Messages took it, or what went wrong.

    The one place this program touches Messages, kept apart so everything
    around it can be tested where there is no Messages to drive.
    """
    try:
        done = subprocess.run(
            ["osascript", "-", text, handle],
            input=SEND_SCRIPT,
            capture_output=True,
            text=True,
            timeout=OSASCRIPT_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return f"osascript did not finish within {OSASCRIPT_TIMEOUT}s"
    except OSError as exc:
        return f"could not run osascript: {exc}"
    if done.returncode == 0:
        return None
    said = (done.stderr or "").strip() or f"osascript exited {done.returncode}"
    if NOT_AUTHORISED in said:
        return (
            "macOS has not allowed this program to control Messages: approve the "
            "Automation prompt, or turn it on in System Settings > Privacy & Security > "
            f"Automation ({said})"
        )
    return said


def acceptable_handle(handle: Any) -> bool:
    return isinstance(handle, str) and bool(_PHONE.fullmatch(handle) or _EMAIL.fullmatch(handle))


Opener = Callable[..., Any]


class Api:
    """The two routes, over urllib."""

    def __init__(self, base: str, token: str, opener: Opener = urllib.request.urlopen) -> None:
        self.base = base.rstrip("/")
        self.token = token
        self.opener = opener

    def _post(self, path: str, body: Optional[Dict[str, Any]] = None) -> "tuple[int, Any]":
        data = json.dumps(body).encode() if body is not None else b""
        request = urllib.request.Request(
            self.base + path,
            data=data,
            method="POST",
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
                "X-Relay-Version": VERSION,
                "User-Agent": f"imessage-relay/{VERSION}",
            },
        )
        try:
            with self.opener(request, timeout=30) as response:
                status = response.status
                raw = response.read()
        except urllib.error.HTTPError as exc:
            status, raw = exc.code, exc.read()
        parsed = json.loads(raw) if raw else None
        return status, parsed

    def claim(self) -> Optional[Dict[str, Any]]:
        status, body = self._post("/api/imessage/claim")
        if status == 204:
            return None
        if status != 200 or not isinstance(body, dict):
            raise RuntimeError(f"claim returned {status}: {body}")
        return body

    def report(self, message_id: str, ok: bool, result: str) -> None:
        status, body = self._post(
            f"/api/imessage/{message_id}/done", {"ok": ok, "result": result[:4000]}
        )
        if status != 200:
            raise RuntimeError(f"report returned {status}: {body}")


Sender = Callable[[str, str], Optional[str]]


def run_round(api: Api, send: Sender = send_imessage, limit: int = PER_ROUND) -> int:
    """Claim and send until there is nothing left or ``limit`` is reached.

    Returns how many texts were handled. A report that cannot be delivered is
    retried a few times; if it never arrives, the API gives up on the text
    after a few minutes and pushes the alert instead.
    """
    handled = 0
    while handled < limit:
        message = api.claim()
        if message is None:
            break
        handled += 1
        message_id = str(message.get("id"))
        handle, text = message.get("handle"), message.get("text")
        if not acceptable_handle(handle):
            ok, result = False, "refused by the relay: not a phone number or email"
        elif not isinstance(text, str) or not text.strip():
            ok, result = False, "refused by the relay: empty text"
        else:
            assert isinstance(handle, str)
            problem = send(handle, text)
            ok, result = problem is None, problem or "sent"
        log.info("text %s: %s", message_id, result)
        for attempt in range(3):
            try:
                api.report(message_id, ok, result)
                break
            except Exception as exc:  # noqa: BLE001 - keep the loop alive
                log.warning("could not report text %s (try %d): %s", message_id, attempt + 1, exc)
                time.sleep(2 * (attempt + 1))
    return handled


def read_token(path: str) -> Optional[str]:
    from_env = os.environ.get("IMESSAGE_RELAY_TOKEN", "").strip()
    if from_env:
        return from_env
    file = Path(path).expanduser()
    if file.is_file():
        return file.read_text().strip() or None
    return None


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description="Send Turonomics alerts as iMessages.")
    parser.add_argument("--once", action="store_true", help="one round, then exit")
    parser.add_argument("--interval", type=int, default=45, help="seconds between rounds")
    parser.add_argument("--token-file", default=DEFAULT_TOKEN_FILE)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    token = read_token(args.token_file)
    if not token:
        log.error("no token: set IMESSAGE_RELAY_TOKEN or write it to %s", args.token_file)
        return 2
    api = Api(os.environ.get("TURONOMICS_API", "").strip() or DEFAULT_API, token)
    interval = max(30, min(args.interval, 60))
    log.info("relay %s asking %s every %ds", VERSION, api.base, interval)

    while True:
        try:
            run_round(api)
        except Exception as exc:  # noqa: BLE001 - a bad minute on Render must not stop it
            log.warning("round failed: %s", exc)
            if args.once:
                return 1
        if args.once:
            return 0
        time.sleep(interval)


if __name__ == "__main__":
    sys.exit(main())
