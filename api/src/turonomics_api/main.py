import asyncio
import contextlib
import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from turonomics_api.bouncie.sync import SyncResult
from turonomics_api.db.base import session_scope
from turonomics_api.ingest.poller import interval_minutes, poll_once, summarize
from turonomics_api.routers import (
    commands,
    ezpass,
    filings,
    fleet,
    gmail,
    imessage,
    invoices,
    match,
    mcp,
    messages,
    push,
    sync,
    tickets,
    tolls,
    trips,
    turo,
)

# Uvicorn configures its own loggers and leaves everything else to the root
# logger, which has no handler — so anything this package logs below WARNING
# vanishes in the server process. The boot script calls basicConfig for its own
# process; this is the equivalent for the server, and without it the poller
# runs completely unobservably.
logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "info").upper(),
    format="%(levelname)s %(name)s: %(message)s",
)

log = logging.getLogger("turonomics.poller")


async def _poll_forever(minutes: int) -> None:
    """Pull from Bouncie on a timer for as long as the process lives.

    Sleeps before the first poll rather than after: boot already syncs, so
    polling immediately would duplicate that work on every restart.

    The poll is blocking (a database session and an HTTP call), so it runs in a
    worker thread; doing it on the event loop would stall every request for its
    duration.
    """
    while True:
        await asyncio.sleep(minutes * 60)
        try:
            result = await asyncio.to_thread(_poll_blocking)
            log.info("poll: %s", summarize(result))
        except Exception as exc:  # noqa: BLE001 - a bad poll must not end the loop
            log.warning("poll failed, will retry in %dm: %s", minutes, exc)


def _poll_blocking() -> SyncResult:
    with session_scope() as session:
        return poll_once(session)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    if not tolls.token_configured():
        # Said once, at boot, where it will be read. The toll writes are the
        # only endpoints here that change a figure the operator bills somebody.
        log.warning(
            "TOLLS_TOKEN is unset — anyone can post a statement to /api/tolls/import"
        )
    minutes = interval_minutes()
    task: asyncio.Task[None] | None = None
    if minutes:
        task = asyncio.create_task(_poll_forever(minutes))
        log.info("polling Bouncie every %d minutes", minutes)
    else:
        log.info("SYNC_INTERVAL_MINUTES=0 — not polling")
    try:
        yield
    finally:
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


app = FastAPI(
    title="Turonomics API",
    description="Match NY EZPass toll charges to Turo rental trips.",
    version="0.1.0",
    lifespan=lifespan,
)

# The UI is a separate static site, so these calls are cross-origin. Named
# origins rather than "*": the API is about to hold fleet positions and trip
# history, and a wildcard would let any page in any tab read them.
_ALLOWED_ORIGINS = [
    o.strip()
    for o in os.environ.get(
        "CORS_ALLOW_ORIGINS",
        "https://turonomics-site.onrender.com,http://localhost:8080,http://127.0.0.1:8080",
    ).split(",")
    if o.strip()
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_ALLOWED_ORIGINS,
    # DELETE for the site's "Remove this rental" and the tolls page's removals;
    # without it the browser's preflight fails and those buttons only ever
    # report "Failed to fetch".
    allow_methods=["GET", "POST", "DELETE"],
    allow_headers=["*"],
)

app.include_router(match.router)
app.include_router(fleet.router)
app.include_router(sync.router)
app.include_router(gmail.router)
app.include_router(push.router)
app.include_router(tolls.router)
app.include_router(tickets.router)
app.include_router(trips.router)
app.include_router(invoices.router)
app.include_router(turo.router)
app.include_router(commands.router)
app.include_router(ezpass.router)
app.include_router(messages.router)
app.include_router(filings.router)
app.include_router(imessage.router)
app.include_router(mcp.router)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}

