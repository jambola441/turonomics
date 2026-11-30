# iMessage relay

Sends Turonomics task alerts as iMessages from the Mac Mini.

The API runs on Render and cannot drive Messages.app. This small program runs
on the Mac, asks the API every 45 seconds for texts to send
(`POST /api/imessage/claim`), sends each one with `osascript` and reports the
result (`POST /api/imessage/{id}/done`). Asking is also its check-in: while it
has not asked for three minutes, the API sends alerts by web push instead and
says so, and a text it does not send (failed, never picked up within 15
minutes, or picked up and never reported) is pushed instead.

It sends only what the API hands it, to the handle the API gives with each
text: that of a person on the `people` list who chose iMessage. It never reads
Messages' history (`chat.db`), never replies, and has no recipients of its own.
Standard library only; the Python that ships with macOS is enough.

## Install

1. **Make a token** and keep it out of the plist:

   ```bash
   mkdir -p ~/.config/turonomics && umask 077 && python3 -c "import secrets; print(secrets.token_urlsafe(32))" > ~/.config/turonomics/imessage-relay-token
   ```

2. **Give the same token to the API.** On Render, set the environment variable
   `IMESSAGE_RELAY_TOKEN` on the API service to the contents of that file, and
   let it redeploy. Until it is set, the relay's routes answer 503 and every
   alert goes by push.

3. **Try one round by hand** from a Terminal on the Mac Mini:

   ```bash
   python3 ~/turonomics/repo/tools/imessage-relay/relay.py --once
   ```

   It should log `relay 1.0.0 asking https://turonomics.onrender.com` and exit
   0. With nothing queued it sends nothing, but the API now counts it as
   listening for three minutes (`imessage_status` in the MCP tools).

4. **Install the launchd job** so it runs at login and stays running:

   ```bash
   sed -e "s|__PYTHON__|$(command -v python3)|" -e "s|__RELAY__|$HOME/turonomics/repo/tools/imessage-relay/relay.py|" ~/turonomics/repo/tools/imessage-relay/com.turonomics.imessage-relay.plist.template > ~/Library/LaunchAgents/com.turonomics.imessage-relay.plist
   ```

   ```bash
   launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.turonomics.imessage-relay.plist
   ```

   Its log is `/tmp/turonomics-imessage-relay.log`. To stop it:
   `launchctl bootout gui/$(id -u)/com.turonomics.imessage-relay`.

   Point `__RELAY__` at a checkout that stays put (the main checkout, not a
   worktree), and after pulling a new version restart it with
   `launchctl kickstart -k gui/$(id -u)/com.turonomics.imessage-relay`.

5. **Approve the Automation prompt.** The first real send makes macOS ask
   whether `python3` (or `osascript`) may control Messages. Click OK. If no
   prompt appears and `imessage_status` shows a failure mentioning `-1743`, turn
   it on in System Settings > Privacy & Security > Automation. Messages must be
   signed in to iMessage on this Mac.

## Choose who gets texts

Through the MCP tools (Claude, connected to Turonomics):

- `set_alert_channel` with `name`, `imessage_handle` (a phone number with its
  country code, like `+1 212 555 0100`, or an Apple ID email) and `channel`:
  `imessage` for texts only, `both` for texts and push, `push` to go back.
- `people` shows each person's channel and handle, masked.
- `test_imessage` with `name` queues one fixed test text; `imessage_status`
  shows within a minute whether it went.

Only alerts addressed to a person are texted: their assignments and the
deadline alerts of tasks assigned to them. Alerts for unassigned tasks are the
operator's and stay on push.

## Testing

`api/tests/test_imessage_relay.py` runs this program's rounds against the real
API routes with a stand-in for `send_imessage`, the one function that calls
`osascript`. That function itself cannot run in CI; it is checked by the test
text above.
