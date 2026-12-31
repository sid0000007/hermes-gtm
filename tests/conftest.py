"""Shared fixtures. CRM tests run against a separate Postgres database (TEST_DATABASE_URL,
default: local `daccotta_test`) and skip cleanly when no Postgres is reachable."""
from __future__ import annotations

import getpass
import os

import pytest

TEST_URL = os.environ.get("TEST_DATABASE_URL") or \
    f"postgresql+psycopg://{getpass.getuser()}@127.0.0.1:5432/daccotta_test"


@pytest.fixture(autouse=True)
def _never_touch_real_db(monkeypatch):
    """Every test, CRM or not, is pointed at the test database, so code that writes to the CRM
    as a side effect (e.g. the scout) can never reach the real one."""
    from daccotta.crm import session as sess

    monkeypatch.setenv("DATABASE_URL", TEST_URL)
    sess.engine.cache_clear()
    sess._factory.cache_clear()
    yield
    sess.engine.cache_clear()
    sess._factory.cache_clear()


@pytest.fixture(scope="session")
def pg_url():
    from sqlalchemy import create_engine, text

    from daccotta.crm import migrate
    from daccotta.crm.session import ensure_database

    try:
        ensure_database(TEST_URL)
        eng = create_engine(TEST_URL)
        with eng.connect() as c:
            c.execute(text("SELECT 1"))
        eng.dispose()
    except Exception as e:  # noqa: BLE001
        pytest.skip(f"no test Postgres at {TEST_URL}: {type(e).__name__}")
    migrate.upgrade(TEST_URL)
    return TEST_URL


@pytest.fixture
def crm(pg_url, monkeypatch):
    """A clean CRM database, with DATABASE_URL pointed at it for code that reads the default."""
    from sqlalchemy import text

    from daccotta.crm import session as sess
    from daccotta.crm.models import Base

    monkeypatch.setenv("DATABASE_URL", pg_url)
    sess.engine.cache_clear()
    sess._factory.cache_clear()
    tables = ", ".join(f'"{t.name}"' for t in Base.metadata.sorted_tables)
    with sess.engine(pg_url).begin() as c:
        c.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
    yield pg_url
    sess.engine.cache_clear()
    sess._factory.cache_clear()
