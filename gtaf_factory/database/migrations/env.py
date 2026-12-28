from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool

from gtaf_factory.factory_common.home import load_environment

# Find the settings file (./.env, $GTAF_FACTORY_ENV or the factory home) wherever alembic is started.
# It must run before the settings below are built: they read the environment when imported.
load_environment()

# Import registers every ORM model on Base.metadata so autogenerate can see them.
import gtaf_factory.database.models  # noqa: E402,F401
from gtaf_factory.database.config import settings  # noqa: E402
from gtaf_factory.database.session import Base  # noqa: E402

# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config

# Interpret the config file for Python logging.
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# Single source of DB configuration: application settings, not alembic.ini.
config.set_main_option("sqlalchemy.url", settings.database_url)

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
