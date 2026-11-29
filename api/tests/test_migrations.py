"""The migrations, run for real against a database of their own.

CI applies and round-trips them, which says they run. This says what they
leave behind, for the one that changes what existing rows mean: a subscription
made before a device could belong to anyone, and an enum that has to take a
new value inside a run that is otherwise one transaction.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import IntegrityError

from .conftest import TEST_URL, requires_db

pytestmark = requires_db

API = Path(__file__).resolve().parents[1]
BEFORE = "b8d0f2a4c6e8"
THIS = "c3e5a7b9d1f2"


def _alembic(url: str, *args: str) -> None:
    done = subprocess.run(
        [sys.executable, "-c", "from alembic.config import main; main()", *args],
        cwd=API, env={**os.environ, "DATABASE_URL": url}, capture_output=True, text=True,
    )
    assert done.returncode == 0, done.stderr[-2000:]


@pytest.fixture()
def scratch() -> Iterator[tuple[str, Engine]]:
    """An empty database beside the test one, dropped afterwards.

    Its own, because the rest of the suite builds the schema from the models
    and this has to start from nothing.
    """
    name = f"migrate_{uuid.uuid4().hex[:12]}"
    admin = create_engine(TEST_URL, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    url = make_url(TEST_URL).set(database=name).render_as_string(hide_password=False)
    engine = create_engine(url)
    try:
        yield url, engine
    finally:
        engine.dispose()
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
        admin.dispose()


def _car(conn) -> uuid.UUID:
    car = uuid.uuid4()
    conn.execute(text(
        "INSERT INTO vehicle (id, nickname, make, model, year, is_active, needs_large_spot) "
        "VALUES (:id, 'Jerry', 'Toyota', 'Corolla', 2025, true, false)"), {"id": car})
    return car


def test_every_migration_applies_in_one_run_and_clean_is_usable_after(scratch) -> None:
    """From nothing to head in one alembic run, as a new database gets it."""
    url, engine = scratch
    _alembic(url, "upgrade", "head")
    with engine.begin() as conn:
        labels = conn.execute(text(
            "SELECT enumlabel FROM pg_enum JOIN pg_type ON pg_type.oid = enumtypid "
            "WHERE typname = 'task_kind'")).scalars().all()
        assert "clean" in labels
        conn.execute(text(
            "INSERT INTO task (id, vehicle_id, kind, state, title) "
            "VALUES (:id, :car, 'clean', 'open', 'Clean Jerry')"),
            {"id": uuid.uuid4(), "car": _car(conn)})


def test_the_new_kind_can_be_written_by_whatever_runs_after_it(scratch) -> None:
    """Postgres refuses a new enum value inside the transaction that added it,
    and one alembic run is one transaction. So the value is committed by
    itself, and here the migration is followed, in the same run, by something
    that writes it: what the next migration to backfill a 'clean' task does."""
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from alembic.script import ScriptDirectory

    url, engine = scratch
    _alembic(url, "upgrade", BEFORE)
    with engine.begin() as conn:
        car = _car(conn)
    module = ScriptDirectory(str(API / "alembic")).get_revision(THIS).module
    with engine.connect() as conn:
        context = MigrationContext.configure(conn)
        with context.begin_transaction(), Operations.context(context):
            module.upgrade()
            conn.execute(text(
                "INSERT INTO task (id, vehicle_id, kind, state, title) "
                "VALUES (:id, :car, 'clean', 'open', 'Clean Jerry')"),
                {"id": uuid.uuid4(), "car": car})
    with engine.begin() as conn:
        assert conn.execute(text("SELECT kind::text FROM task")).scalars().all() == ["clean"]


def test_existing_subscriptions_become_the_operators_and_a_person_needs_no_email(
    scratch,
) -> None:
    url, engine = scratch
    _alembic(url, "upgrade", BEFORE)
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO push_subscription (id, endpoint, p256dh, auth, failures) "
            "VALUES (:id, 'https://push.example.net/s/old', 'k', 'a', 0)"),
            {"id": uuid.uuid4()})
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO app_user (id, display_name, is_active) VALUES (:id, 'Sam', true)"),
            {"id": uuid.uuid4()})

    _alembic(url, "upgrade", THIS)
    sam = uuid.uuid4()
    with engine.begin() as conn:
        assert conn.execute(text("SELECT user_id FROM push_subscription")).scalars().all() == [
            None], "a subscription from before is nobody's in particular: the operator's"
        conn.execute(text(
            "INSERT INTO app_user (id, display_name, is_active) VALUES (:id, 'Sam', true)"),
            {"id": sam})
        conn.execute(text(
            "INSERT INTO push_subscription (id, endpoint, p256dh, auth, failures, user_id) "
            "VALUES (:id, 'https://push.example.net/s/sam', 'k', 'a', 0, :sam)"),
            {"id": uuid.uuid4(), "sam": sam})
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO push_subscription (id, endpoint, p256dh, auth, failures, user_id) "
            "VALUES (:id, 'https://push.example.net/s/x', 'k', 'a', 0, :nobody)"),
            {"id": uuid.uuid4(), "nobody": uuid.uuid4()})
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM app_user WHERE id = :sam"), {"sam": sam})
        assert conn.execute(text("SELECT endpoint FROM push_subscription")).scalars().all() == [
            "https://push.example.net/s/old"], "a person's devices go with them"


def test_it_comes_back_out_and_goes_in_again(scratch) -> None:
    """Postgres cannot drop one enum value, so going back retires the tasks
    that use it and going forward again has to cope with the value being there."""
    url, engine = scratch
    _alembic(url, "upgrade", THIS)
    task = uuid.uuid4()
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO app_user (id, display_name, is_active) VALUES (:id, 'Sam', true)"),
            {"id": uuid.uuid4()})
        conn.execute(text(
            "INSERT INTO task (id, vehicle_id, kind, state, title) "
            "VALUES (:id, :car, 'clean', 'open', 'Clean Jerry')"),
            {"id": task, "car": _car(conn)})

    _alembic(url, "downgrade", BEFORE)
    with engine.begin() as conn:
        assert conn.execute(text("SELECT kind::text, state::text FROM task")).all() == [
            ("maintenance", "cancelled")]
        [email] = conn.execute(text("SELECT email FROM app_user")).scalars().all()
        assert email and email.endswith("@invalid")
        columns = conn.execute(text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'push_subscription'")).scalars().all()
        assert "user_id" not in columns

    _alembic(url, "upgrade", THIS)
    with engine.begin() as conn:
        conn.execute(text("UPDATE task SET kind = 'clean' WHERE id = :id"), {"id": task})
