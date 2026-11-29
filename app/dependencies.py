"""Shared FastAPI dependencies."""

from collections.abc import Iterator
from datetime import date

from fastapi import Request
from sqlalchemy.orm import Session


def get_db(request: Request) -> Iterator[Session]:
    """One session per request; rolled back if the request fails."""
    session: Session = request.app.state.session_factory()
    try:
        yield session
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_today() -> date:
    """Current business date. Overridden in tests to fix 'today'."""
    return date.today()
