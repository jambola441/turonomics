"""The relay on the Mac, run against the real routes with Messages stood in for.

``send_imessage`` is the one function that calls ``osascript`` and cannot run
here. Everything around it does: the HTTP it speaks, what it refuses to send,
and that what it reports is what the API records.
"""

from __future__ import annotations

import importlib.util
import io
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from sqlalchemy import select

from turonomics_api.db.models import IMessageOutbox, User
from turonomics_api.notify import imessage
from turonomics_api.notify.alerts import Alert

from .conftest import requires_db

pytestmark = requires_db

RELAY_PATH = Path(__file__).resolve().parents[2] / "tools" / "imessage-relay" / "relay.py"
RELAY_TOKEN = "relay-s3cret"
PHONE = "+12125550123"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("imessage_relay", RELAY_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


relay = _load()


class _Response:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *exc: Any) -> None:
        return None


def _opener(client: Any):
    """urlopen, answered by the app in process; raises on 4xx/5xx as urlopen does."""

    def open_(request: urllib.request.Request, timeout: float = 0) -> _Response:
        path = request.full_url.removeprefix("http://api.test")
        resp = client.post(path, content=request.data, headers=dict(request.header_items()))
        if resp.status_code >= 400:
            raise urllib.error.HTTPError(request.full_url, resp.status_code, "", {},  # type: ignore[arg-type]
                                         io.BytesIO(resp.content))
        return _Response(resp.status_code, resp.content)

    return open_


@pytest.fixture()
def api(api_client, monkeypatch) -> Any:
    monkeypatch.setenv("IMESSAGE_RELAY_TOKEN", RELAY_TOKEN)
    monkeypatch.delenv("VAPID_PRIVATE_KEY", raising=False)
    return relay.Api("http://api.test/", RELAY_TOKEN, opener=_opener(api_client))


def _person(session, handle: str = PHONE) -> User:
    person = User(display_name="Pablo", imessage_handle=handle, alert_channel="imessage")
    session.add(person)
    session.commit()
    return person


def _queue(session, person: User, key: str = "k1") -> IMessageOutbox:
    alert = Alert(dedupe_key=key, title="Clean Jerry — due 4pm", body="Assigned to Pablo",
                  url="https://site.example.com/fleet/", recipient_id=person.id)
    row = imessage.queue(session, alert, person, also_pushed=False, now=datetime.now(UTC))
    session.commit()
    return row


def _states(session) -> list[str]:
    session.expire_all()
    return [r.state for r in session.scalars(select(IMessageOutbox).order_by(
        IMessageOutbox.queued_at))]


def test_a_round_sends_what_is_queued_to_the_handle_given(api, session) -> None:
    person = _person(session)
    _queue(session, person, "k1")
    _queue(session, person, "k2")
    sent: list[tuple[str, str]] = []

    def fake(handle: str, text: str) -> None:
        sent.append((handle, text))

    assert relay.run_round(api, send=fake) == 2
    assert [h for h, _ in sent] == [PHONE, PHONE]
    assert sent[0][1].startswith("Clean Jerry — due 4pm\nAssigned to Pablo")
    assert _states(session) == ["sent", "sent"]
    assert relay.run_round(api, send=fake) == 0, "nothing left"


def test_a_send_that_fails_is_reported_as_failed_with_what_messages_said(api, session) -> None:
    _queue(session, _person(session))
    relay.run_round(api, send=lambda h, t: "execution error: -1743")
    session.expire_all()
    row = session.scalar(select(IMessageOutbox))
    assert row is not None and row.state == "failed" and "-1743" in (row.result or "")


def test_a_handle_that_is_neither_a_phone_number_nor_an_email_is_not_sent(api, session) -> None:
    # The API never queues one; this is the relay not trusting that.
    _queue(session, _person(session, handle="Pablo's iPad"))
    sent: list[str] = []
    relay.run_round(api, send=lambda h, t: sent.append(h))
    assert sent == []
    assert _states(session) == ["failed"]


def test_a_round_stops_at_its_limit(api, session) -> None:
    person = _person(session)
    for n in range(3):
        _queue(session, person, f"k{n}")
    assert relay.run_round(api, send=lambda h, t: None, limit=2) == 2
    assert sorted(_states(session)) == ["queued", "sent", "sent"]


def test_a_wrong_token_is_an_error_not_an_empty_queue(api_client, session, monkeypatch) -> None:
    monkeypatch.setenv("IMESSAGE_RELAY_TOKEN", RELAY_TOKEN)
    wrong = relay.Api("http://api.test", "nope", opener=_opener(api_client))
    with pytest.raises(RuntimeError, match="401"):
        wrong.claim()


@pytest.mark.parametrize("handle,ok", [(PHONE, True), ("pablo@example.com", True),
                                       ("2125550123", False), ("", False), (None, False)])
def test_the_relay_accepts_the_same_handles_as_the_api(handle: Any, ok: bool) -> None:
    assert relay.acceptable_handle(handle) is ok


def test_send_passes_text_and_handle_as_arguments_not_as_script(monkeypatch) -> None:
    seen: dict[str, Any] = {}

    class Done:
        returncode = 0
        stderr = ""

    def fake_run(args: list[str], **kwargs: Any) -> Done:
        seen["args"], seen["input"] = args, kwargs["input"]
        return Done()

    monkeypatch.setattr(relay.subprocess, "run", fake_run)
    text = 'Move Jerry" & do shell script "rm -rf ~'
    assert relay.send_imessage(PHONE, text) is None
    assert seen["args"] == ["osascript", "-", text, PHONE]
    assert text not in seen["input"], "content never becomes script source"


def test_a_refusal_from_macos_is_said_plainly(monkeypatch) -> None:
    class Refused:
        returncode = 1
        stderr = "execution error: Not authorized to send Apple events to Messages. (-1743)"

    monkeypatch.setattr(relay.subprocess, "run", lambda *a, **k: Refused())
    said = relay.send_imessage(PHONE, "hi")
    assert said is not None and "Automation" in said and "-1743" in said
