"""System-level checks."""

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.schemas.system import HealthResponse


def check_health(db: Session) -> HealthResponse:
    db.execute(text("SELECT 1"))
    backend = db.get_bind().dialect.name
    if backend == "sqlite":
        # SQLite ignores foreign keys unless every connection enables them.
        foreign_keys = db.execute(text("PRAGMA foreign_keys")).scalar_one() == 1
    else:
        foreign_keys = True  # PostgreSQL always enforces foreign keys
    return HealthResponse(status="ok", database="ok", foreign_keys=foreign_keys, backend=backend)
