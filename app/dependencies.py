"""Shared FastAPI dependencies."""

from collections.abc import Iterator
from datetime import date
from typing import Annotated

from fastapi import Depends, Header, Request
from sqlalchemy.orm import Session

from app.auth import Principal, request_principal
from app.exceptions import InvalidStoreIdError, StoreAccessDeniedError
from app.models import Store
from app.services import stores as stores_service
from app.store_scope import StoreNotSelectedError, bind_session_to_store

# The web interface remembers the chosen store in this cookie (set by the store switcher).
STORE_COOKIE_NAME = "stockly_store_id"
# API clients (scanners, scripts) name the store explicitly with this header.
STORE_HEADER_NAME = "X-Store-Id"

_MAX_STORE_ID_DIGITS = 18


def parse_store_id(value: str) -> int | None:
    value = value.strip()
    if value.isascii() and value.isdecimal() and len(value) <= _MAX_STORE_ID_DIGITS and int(value) >= 1:
        return int(value)
    return None


def _signed_in_store(db: Session, principal: Principal, header_value: str | None) -> Store:
    """A store sign-in works in its own store only: the store cookie is ignored, and an `X-Store-Id`
    header may only repeat the store's own id. Any other id - another store's or one that does not
    exist - is the same 403, so a store cannot find out which other stores exist."""
    if header_value is not None:
        store_id = parse_store_id(header_value)
        if store_id is None:
            raise InvalidStoreIdError(f"{STORE_HEADER_NAME} must be a positive integer store id")
        if store_id != principal.store_id:
            raise StoreAccessDeniedError("This sign-in has no access to that store")
    return stores_service.get_store(db, principal.store_id)


def _resolve_store(db: Session, request: Request, header_value: str | None) -> Store | None:
    """Which store this request works in.

    0. Signed in as a store: always that store (see `_signed_in_store`).
    The owner (or everybody, when the site has no password):
    1. `X-Store-Id` header (API): must name an existing store, otherwise the request fails -
       a script never silently writes into the wrong store.
    2. The store cookie (web): a stale or damaged cookie quietly falls back to the default store.
    3. No choice made yet: the default (oldest) store.
    """
    principal = request_principal(request)
    if not principal.is_owner:
        return _signed_in_store(db, principal, header_value)
    if header_value is not None:
        store_id = parse_store_id(header_value)
        if store_id is None:
            raise InvalidStoreIdError(f"{STORE_HEADER_NAME} must be a positive integer store id")
        return stores_service.get_store(db, store_id)
    cookie = request.cookies.get(STORE_COOKIE_NAME)
    if cookie is not None:
        store_id = parse_store_id(cookie)
        if store_id is not None:
            store = stores_service.find_store(db, store_id)
            if store is not None:
                return store
    return stores_service.get_default_store(db)


def get_db(
    request: Request,
    x_store_id: Annotated[
        str | None,
        Header(
            alias=STORE_HEADER_NAME,
            description=(
                "Store to work in (API clients). Without it the web cookie, then the default store, is used. "
                "A store sign-in may only name its own store (otherwise 403 store_forbidden)."
            ),
        ),
    ] = None,
) -> Iterator[Session]:
    """One session per request, bound to the request's store; rolled back if the request fails.

    Everything a handler reads or writes through this session stays inside that store.
    """
    session: Session = request.app.state.session_factory()
    try:
        store = _resolve_store(session, request, x_store_id)
        if store is not None:
            bind_session_to_store(session, store.id)
        request.state.store = store
        request.state.db = session  # lets templates list the stores for the switcher
        yield session
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
        # An error page rendered after this point (422, a business error) must not touch the closed
        # session: a closed Session silently opens a new connection and transaction that nobody
        # closes, which exhausts the pool (seen on PostgreSQL). Such pages show no store in the header.
        request.state.db = None
        request.state.store = None


def get_current_store(request: Request, _db: Session = Depends(get_db)) -> Store:
    """The store the request works in (runs after `get_db` has chosen it)."""
    store: Store | None = getattr(request.state, "store", None)
    if store is None:
        raise StoreNotSelectedError("There are no stores yet")
    return store


def require_owner(request: Request) -> None:
    """Only the owner may do this (create stores, set store sign-in); a store sign-in gets 403."""
    if not request_principal(request).is_owner:
        raise StoreAccessDeniedError("Only the owner can do this")


def get_unscoped_db(request: Request) -> Iterator[Session]:
    """A session not bound to any store (sign-in page): it can read stores, but no store data."""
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
