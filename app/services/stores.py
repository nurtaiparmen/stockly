"""Store business logic: listing, creating and choosing the active store.

`Store` itself is not store-owned, so these functions work on any session, bound or not.
"""

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.exceptions import DuplicateStoreError, StoreNotFoundError
from app.models import Store
from app.schemas.stores import StoreCreate
from app.store_scope import bind_session_to_store


def list_stores(db: Session) -> list[Store]:
    return list(db.scalars(select(Store).order_by(Store.name_key, Store.address_key, Store.id)))


def get_store(db: Session, store_id: int) -> Store:
    store = db.get(Store, store_id)
    if store is None:
        raise StoreNotFoundError(f"Store {store_id} not found")
    return store


def find_store(db: Session, store_id: int) -> Store | None:
    return db.get(Store, store_id)


def get_default_store(db: Session) -> Store | None:
    """The store used when none was chosen: the oldest one."""
    return db.scalar(select(Store).order_by(Store.id).limit(1))


def use_default_store(db: Session) -> Store:
    """Bind a session to the default store (scripts and tests; web requests use the chosen store)."""
    store = get_default_store(db)
    if store is None:
        raise StoreNotFoundError("There are no stores yet")
    bind_session_to_store(db, store.id)
    return store


def _duplicate(data: StoreCreate) -> DuplicateStoreError:
    where = f" at '{data.address}'" if data.address else ""
    return DuplicateStoreError(f"Store '{data.name}'{where} already exists")


def create_store(db: Session, data: StoreCreate) -> Store:
    taken = db.scalar(
        select(Store.id).where(
            Store.name_key == data.name.casefold(), Store.address_key == data.address.casefold()
        )
    )
    if taken is not None:
        raise _duplicate(data)
    store = Store(name=data.name, address=data.address)
    db.add(store)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        if "UNIQUE constraint failed" in str(exc.orig):
            raise _duplicate(data) from exc
        raise
    return store
