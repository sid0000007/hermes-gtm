"""Alembic environment: the URL comes from DATABASE_URL (or the -x url=... override in tests)."""
from alembic import context

from daccotta.crm.models import Base
from daccotta.crm.session import database_url

config = context.config
url = context.get_x_argument(as_dictionary=True).get("url") or config.get_main_option("sqlalchemy.url") or database_url()


def run_offline() -> None:
    context.configure(url=url, target_metadata=Base.metadata, literal_binds=True, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()


def run_online() -> None:
    from sqlalchemy import create_engine

    engine = create_engine(url)
    with engine.connect() as conn:
        context.configure(connection=conn, target_metadata=Base.metadata, compare_type=True)
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


run_offline() if context.is_offline_mode() else run_online()
