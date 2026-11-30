"""Send each alert once, over whatever channel is configured.

The poll runs every ten minutes and an approaching deadline stays approaching,
so "has this already been said" is the whole problem. ``Notification`` is the
record of what has been said; this module is the thing that consults it.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from turonomics_api.db.models import Notification
from turonomics_api.notify import imessage, webpush
from turonomics_api.notify.alerts import Alert, alerts_due

log = logging.getLogger("turonomics.notify")

# The channel recorded when nothing can actually be delivered. Alerts still get
# decided and logged, so the rules can be checked against a real fleet before
# any key is set — which is the whole reason this is not an error.
LOG_ONLY = "log"


@dataclass
class DispatchResult:
    considered: int = 0
    sent: int = 0
    already_sent: int = 0
    retrying: int = 0
    subscriptions_dropped: int = 0
    texts_queued: int = 0
    texts_pushed_instead: int = 0
    # Said about a channel choice: that a text was wanted and push went instead.
    notes: list[str] = field(default_factory=list)

    def summary(self) -> str:
        return (
            f"{self.considered} due, {self.sent} sent, {self.already_sent} already sent, "
            f"{self.retrying} to retry, {self.subscriptions_dropped} subscription(s) dropped, "
            f"{self.texts_queued} text(s) queued, {self.texts_pushed_instead} unsent text(s) "
            "pushed instead"
        )


def _already_sent(session: Session, alert: Alert) -> bool:
    return (
        session.scalar(select(Notification.id).where(Notification.dedupe_key == alert.dedupe_key))
        is not None
    )


def dispatch(
    session: Session, *, now: datetime | None = None, http: httpx.Client | None = None
) -> DispatchResult:
    """Decide, deliver, and remember. Never raises."""
    now = now or datetime.now(UTC)
    result = DispatchResult()
    try:
        due = alerts_due(session, now=now)
    except Exception as exc:  # noqa: BLE001 - a broken rule must not stop the poll
        log.warning("could not work out which alerts are due: %s", exc)
        return result

    try:
        # Texts that will not be sent as they stand, pushed instead, before
        # anything new is decided. In a savepoint, so a failure here undoes
        # only itself and not what the poll synced before it.
        with session.begin_nested():
            result.texts_pushed_instead = imessage.sweep(session, now=now, http=http)
    except Exception as exc:  # noqa: BLE001 - the deadline alerts still go out
        log.warning("could not sweep the iMessage outbox: %s", exc)

    result.considered = len(due)
    for alert in due:
        send_once(session, alert, result, now=now, http=http)

    # Logged unconditionally, even when nothing was due. A dispatcher that
    # reports nothing when it found nothing is indistinguishable from one that
    # is not running, and this project has already paid for that twice — once
    # in the poller, once in the mail sync. "No deadlines are close" is an
    # answer; silence is not.
    log.info("alerts: %s", result.summary())
    return result


def send_once(
    session: Session,
    alert: Alert,
    result: DispatchResult,
    *,
    now: datetime,
    http: httpx.Client | None = None,
) -> None:
    """Deliver one alert unless it has been said already, and remember it.

    The poll calls this for everything due; assigning a task calls it for that
    one alert, so the assignee hears now rather than at the next poll. Adds to
    the session and leaves the commit to the caller.
    """
    if _already_sent(session, alert):
        result.already_sent += 1
        return

    route = imessage.route(session, alert, now=now)
    if route.note:
        result.notes.append(route.note)
        log.warning("alert %s: %s", alert.title, route.note)
    pushing = route.push and webpush.configured()

    # THE SECOND-CHANNEL SEAM. The channel is chosen from the recipient
    # (``imessage.route``): a person who chose iMessage gets a text queued for
    # the relay on the Mac, "both" adds a push, and everyone else — the
    # operator, anyone on push, anyone whose relay is silent — gets push alone.
    # Whatever went out is recorded below under that channel's name.
    queued = None
    if route.text_to is not None:
        queued = imessage.queue(session, alert, route.text_to, also_pushed=pushing, now=now)
        result.texts_queued += 1

    if not pushing:
        if queued is not None:
            session.add(_record(alert, channel=imessage.NAME, delivered=0, now=now))
            session.flush()
            result.sent += 1
            log.info("alert queued as an iMessage: %s", alert.title)
            return
        # Logged at info, in full. This is the state the app is in until
        # VAPID_PRIVATE_KEY is set, and a silent no-op would make "push is
        # not configured" indistinguishable from "nothing is due".
        log.info("alert (no channel configured): %s — %s", alert.title, alert.body)
        session.add(_record(alert, channel=LOG_ONLY, delivered=0, now=now))
        result.sent += 1
        return

    delivery = webpush.send(session, alert, http=http, now=now)
    result.subscriptions_dropped += delivery.removed
    if delivery.sent == 0 and delivery.failed and queued is None:
        # Every attempt failed, and none of them permanently. Not recorded,
        # so the next poll tries again — recording it here would discard
        # the alert over a push service having a bad minute. (With a text
        # queued beside it the alert has been said, and is recorded.)
        result.retrying += 1
        log.warning("alert not delivered, will retry: %s (%s)", alert.title, delivery.summary())
        return
    channel = f"{imessage.NAME}+{webpush.NAME}" if queued is not None else webpush.NAME
    session.add(_record(alert, channel=channel, delivered=delivery.sent, now=now))
    # Flushed so the same alert met again in this session is seen as sent.
    session.flush()
    result.sent += 1
    log.info("alert sent: %s — %s", alert.title, delivery.summary())


def _record(alert: Alert, *, channel: str, delivered: int, now: datetime) -> Notification:
    return Notification(
        dedupe_key=alert.dedupe_key,
        channel=channel,
        title=alert.title,
        body=alert.body,
        task_id=alert.task_id,
        sent_at=now,
        delivered=delivered,
    )
