import os

from alembic import context
from sqlalchemy import create_engine

from sync_service import rate_limits  # Registers the rate-limit table on the shared metadata.
from sync_service.store import metadata


url = os.environ["LINGUASPARK_DATABASE_URL"]
if context.is_offline_mode():
    context.configure(url=url, target_metadata=metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()
else:
    engine = create_engine(url)
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=metadata)
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()
