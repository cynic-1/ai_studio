from logging.config import fileConfig

from alembic import context

from backend.db import Base, DB_PATH

config = context.config
config.set_main_option("sqlalchemy.url", f"sqlite:///{DB_PATH}")
if config.config_file_name:
    fileConfig(config.config_file_name)
target_metadata = Base.metadata


def run_migrations_offline():
    context.configure(url=config.get_main_option("sqlalchemy.url"), target_metadata=target_metadata,
                      literal_binds=True, dialect_opts={"paramstyle": "named"}, render_as_batch=True)
    with context.begin_transaction(): context.run_migrations()


def run_migrations_online():
    from backend.db import engine
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata, render_as_batch=True)
        with context.begin_transaction(): context.run_migrations()


run_migrations_offline() if context.is_offline_mode() else run_migrations_online()

