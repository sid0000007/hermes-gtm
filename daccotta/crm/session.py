"""Database connection. Everything comes from DATABASE_URL, so any Postgres 15+ works."""
from __future__ import annotations

import getpass
from contextlib import contextmanager
from functools import lru_cache
from typing import Iterator

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.orm import Session, sessionmaker

from ..config import env


def database_url() -> str:
    # Default: local Postgres, current OS user, no password (Homebrew / Postgres.app default).
    url = env("DATABASE_URL") or f"postgresql+psycopg://{getpass.getuser()}@127.0.0.1:5432/daccotta"
    if url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://"):]
    return url


@lru_cache(maxsize=4)
def engine(url: str | None = None) -> Engine:
    return create_engine(url or database_url(), pool_pre_ping=True, future=True)


@lru_cache(maxsize=4)
def _factory(url: str | None = None) -> sessionmaker[Session]:
    return sessionmaker(bind=engine(url), expire_on_commit=False)


@contextmanager
def session_scope(url: str | None = None) -> Iterator[Session]:
    """A transaction: commits on success, rolls back on error."""
    s = _factory(url)()
    try:
        yield s
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


def ensure_database(url: str | None = None) -> bool:
    """Create the database named in the URL if it doesn't exist. Returns True if it was created."""
    u = make_url(url or database_url())
    admin = create_engine(u.set(database="postgres"), isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as c:
            exists = c.execute(text("SELECT 1 FROM pg_database WHERE datname = :n"), {"n": u.database}).first()
            if exists:
                return False
            c.execute(text(f'CREATE DATABASE "{u.database}"'))
            return True
    finally:
        admin.dispose()


def safe_url(url: str | None = None) -> str:
    """The URL with any password hidden, for logs and doctor output."""
    return make_url(url or database_url()).render_as_string(hide_password=True)
