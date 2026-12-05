from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase

from app.config import Settings


class Base(DeclarativeBase):
    pass


# Request traffic fails fast; the separate migration step may run long statements but must not
# queue behind application locks for long (see app.launch.migrate).
REQUEST_OPTIONS = "-c statement_timeout=3000"
MIGRATION_OPTIONS = "-c statement_timeout=600000 -c lock_timeout=5000"


def make_engine(settings: Settings, *, options: str = REQUEST_OPTIONS):
    return create_engine(
        settings.database_url.get_secret_value(),
        pool_pre_ping=True,
        pool_size=5,
        max_overflow=5,
        pool_timeout=3,
        connect_args={"connect_timeout": 3, "options": options},
        hide_parameters=True,
    )
