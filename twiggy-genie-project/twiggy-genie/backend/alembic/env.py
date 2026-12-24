from alembic import context
from sqlalchemy import Connection

from app import models  # noqa: F401  (registers tables on Base.metadata)
from app.config import get_settings
from app.db import Base, UTCDateTime, make_engine


def render_item(kind, obj, autogen_context):  # type: ignore[no-untyped-def]
    if kind == "type" and isinstance(obj, UTCDateTime):
        return "sa.DateTime(timezone=True)"
    return False


def run(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=Base.metadata,
        render_item=render_item,
        render_as_batch=connection.dialect.name == "sqlite",
    )
    with context.begin_transaction():
        context.run_migrations()


# seed.py passes its own connection so migration and seeding use the same database.
shared = context.config.attributes.get("connection")
if shared is not None:
    run(shared)
else:
    with make_engine(get_settings().database_url).connect() as connection:
        run(connection)
