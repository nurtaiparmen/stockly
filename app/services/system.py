"""System-level checks."""

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.schemas.system import HealthResponse


def check_health(db: Session) -> HealthResponse:
    db.execute(text("SELECT 1"))
    foreign_keys = db.execute(text("PRAGMA foreign_keys")).scalar_one() == 1
    return HealthResponse(status="ok", database="ok", foreign_keys=foreign_keys)
