"""Per-store data isolation.

Every row of a store-owned table (products, batches, stock movements) carries a `store_id`.
A database session is bound to exactly one store (`bind_session_to_store`), and from then on:

- every SELECT / UPDATE / DELETE the ORM issues for a store-owned model gets
  `WHERE store_id = <that store>` added automatically - plain queries, `Session.get`, joins,
  sub-queries, aggregates and relationship loads alike - so a service cannot forget the filter;
- every new row is stamped with the session's store, and writing a row for another store is refused;
- a session that is not bound to a store cannot touch store-owned tables at all: it fails loudly
  instead of returning every store's data.

Not filtered, on purpose: plain SQL (`text(...)`) and statements written against a bare `Table`
(`Product.__table__`) instead of the model. The application only uses them for health checks,
schema upgrades and one deliberate cross-store check in `app/seed.py`. A session without a store
still refuses any statement that mentions a store-owned table, bare tables included.
"""

from sqlalchemy import Table, TextClause, event, inspect
from sqlalchemy.orm import Mapped, ORMExecuteState, Session, mapped_column, with_loader_criteria
from sqlalchemy.sql import visitors

STORE_ID_KEY = "store_id"


class StoreNotSelectedError(RuntimeError):
    """A store-owned table was used by a session that is not bound to a store."""


class StoreMismatchError(RuntimeError):
    """A row of another store was about to be written."""


class StoreScoped:
    """Mixin for models whose rows belong to one store."""

    # Last column of the table, whatever the model declares before it.
    store_id: Mapped[int] = mapped_column(index=True, sort_order=1000)


def bind_session_to_store(session: Session, store_id: int) -> None:
    """Make every query and write of this session work inside one store only."""
    current = session.info.get(STORE_ID_KEY)
    if current == store_id:
        return
    if session.new or session.dirty or session.deleted:
        raise RuntimeError("A session with unsaved changes cannot be moved to another store")
    session.expunge_all()  # objects of the previous store must not be served from the identity map
    session.info[STORE_ID_KEY] = store_id


def session_store_id(session: Session) -> int | None:
    return session.info.get(STORE_ID_KEY)


def require_store_id(session: Session) -> int:
    store_id = session_store_id(session)
    if store_id is None:
        raise StoreNotSelectedError("The database session is not bound to a store")
    return store_id


def _mentions_store_owned_table(statement) -> bool:
    """True if the statement reads or writes any table that has a `store_id` column (joins,
    sub-queries and `select_from` included)."""
    return any(isinstance(element, Table) and "store_id" in element.c for element in visitors.iterate(statement))


@event.listens_for(Session, "do_orm_execute")
def _limit_to_the_session_store(state: ORMExecuteState) -> None:
    if state.is_column_load or isinstance(state.statement, TextClause):
        return
    store_id = session_store_id(state.session)
    if store_id is None:
        if _mentions_store_owned_table(state.statement):
            raise StoreNotSelectedError("The database session is not bound to a store")
        return
    if state.is_select or state.is_update or state.is_delete:
        # Always added (even when no store-owned model is named as a column, e.g. a bare
        # `select(func.count()).select_from(Product)`); it is a no-op for other tables.
        state.statement = state.statement.options(
            with_loader_criteria(StoreScoped, lambda cls: cls.store_id == store_id, include_aliases=True)
        )


@event.listens_for(Session, "before_flush")
def _keep_writes_inside_the_session_store(session: Session, _flush_context, _instances) -> None:
    store_id = session_store_id(session)
    for row in session.new:
        if not isinstance(row, StoreScoped):
            continue
        if store_id is None:
            raise StoreNotSelectedError("The database session is not bound to a store")
        if row.store_id is None:
            row.store_id = store_id
        elif row.store_id != store_id:
            raise StoreMismatchError(f"Cannot create a row of store {row.store_id} in store {store_id}")
    for row in session.dirty:
        if isinstance(row, StoreScoped) and inspect(row).attrs.store_id.history.has_changes():
            raise StoreMismatchError("A row cannot be moved to another store")
