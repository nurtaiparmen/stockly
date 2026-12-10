"""Batches: schemas, expiry status, FEFO ordering, filters and database constraints."""

from datetime import UTC, date, timedelta

import pytest
from pydantic import ValidationError
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.exceptions import (
    InactiveProductError,
    InvalidBatchDatesError,
    NotFoundError,
    UnknownProductError,
)
from app.models import Batch
from app.schemas.catalog import CategoryCreate, ProductCreate
from app.schemas.inventory import MAX_QUANTITY, BatchCreate
from app.services import catalog, inventory
from app.services.inventory import calculate_expiry
from tests.conftest import TEST_TODAY

TODAY = TEST_TODAY  # 2026-12-01


def _days(offset: int) -> date:
    return TODAY + timedelta(days=offset)


# --- Expiry status ---


@pytest.mark.parametrize(
    ("days_left", "status", "red"),
    [
        (-365, "expired", True),
        (-2, "expired", True),
        (-1, "expired", True),
        (0, "critical", True),  # expiration_date == today is NOT expired yet
        (1, "critical", True),
        (3, "critical", True),
        (4, "warning", False),
        (7, "warning", False),
        (8, "ok", False),
        (365, "ok", False),
    ],
)
def test_expiry_status_thresholds(days_left: int, status: str, red: bool) -> None:
    info = calculate_expiry(_days(days_left), TODAY)

    assert (info.days_left, info.status, info.is_red_alert) == (days_left, status, red)


def test_expiry_depends_only_on_the_injected_today() -> None:
    expiration = date(2026, 12, 10)

    assert calculate_expiry(expiration, date(2026, 12, 1)).status == "ok"
    assert calculate_expiry(expiration, date(2026, 12, 5)).status == "warning"
    assert calculate_expiry(expiration, date(2026, 12, 8)).status == "critical"
    assert calculate_expiry(expiration, date(2026, 12, 10)).status == "critical"
    assert calculate_expiry(expiration, date(2026, 12, 11)).status == "expired"


# --- Schema validation ---


def _data(product_id: int = 1, **overrides) -> dict:
    values = {
        "product_id": product_id,
        "expiration_date": _days(10),
        "quantity_received": 20,
        "unit_cost_minor": 32000,
    }
    return values | overrides


def test_minimal_batch_gets_defaults() -> None:
    data = BatchCreate(**_data())

    assert (data.batch_code, data.received_date, data.quantity_on_hand) == (None, None, None)


@pytest.mark.parametrize(
    ("raw", "expected"), [("  LOT   42 ", "LOT 42"), ("", None), ("   ", None), (None, None), ("A" * 64, "A" * 64)]
)
def test_batch_code_is_trimmed(raw: str | None, expected: str | None) -> None:
    assert BatchCreate(**_data(batch_code=raw)).batch_code == expected


@pytest.mark.parametrize(
    "overrides",
    [
        {"batch_code": "A" * 65},
        {"product_id": 0},
        {"product_id": "1"},
        {"quantity_received": 0},
        {"quantity_received": -5},
        {"quantity_received": 1.5},
        {"quantity_received": "10"},
        {"quantity_received": True},
        {"quantity_received": MAX_QUANTITY + 1},
        {"quantity_on_hand": -1},
        {"quantity_on_hand": 21},  # more than received
        {"quantity_on_hand": 2.5},
        {"unit_cost_minor": 0},
        {"unit_cost_minor": -100},
        {"unit_cost_minor": 10.5},
        {"unit_cost_minor": "100"},
        {"expiration_date": "2026-13-01"},
        {"expiration_date": "01.12.2026"},
        {"expiration_date": 1796000000},
        {"expiration_date": None},
        {"received_date": "yesterday"},
        {"received_date": _days(5), "expiration_date": _days(4)},  # expires before received
        {"unexpected": 1},
    ],
)
def test_invalid_batch_is_rejected(overrides: dict) -> None:
    with pytest.raises(ValidationError):
        BatchCreate(**_data(**overrides))


@pytest.mark.parametrize(
    "overrides",
    [
        {"received_date": _days(5), "expiration_date": _days(5)},  # same day is allowed
        {"quantity_on_hand": 0},
        {"quantity_on_hand": 20},
        {"quantity_received": MAX_QUANTITY},
        {"expiration_date": "2026-12-31", "received_date": "2026-12-01"},
    ],
)
def test_boundary_values_are_accepted(overrides: dict) -> None:
    BatchCreate(**_data(**overrides))


def test_missing_required_fields_are_rejected() -> None:
    for field in ("product_id", "expiration_date", "quantity_received", "unit_cost_minor"):
        values = _data()
        del values[field]
        with pytest.raises(ValidationError):
            BatchCreate(**values)


# --- Receiving ---


@pytest.fixture
def milk(db_session: Session):
    category = catalog.create_category(db_session, CategoryCreate(name="Молочные", max_discount_percent=50))
    return catalog.create_product(
        db_session, ProductCreate(sku="milk-1", name="Молоко 1 л", category_id=category.id, price_minor=45000)
    )


@pytest.fixture
def kefir(db_session: Session, milk):
    return catalog.create_product(
        db_session, ProductCreate(sku="kefir-1", name="Кефир", category_id=milk.category_id, price_minor=39000)
    )


def _receive(db: Session, product_id: int, **overrides) -> inventory.BatchView:
    return inventory.receive_batch(db, BatchCreate(**_data(product_id, **overrides)), TODAY)


def test_receive_sets_defaults_and_status(db_session: Session, milk) -> None:
    view = _receive(db_session, milk.id, batch_code=" lot-1 ", expiration_date=_days(2))

    assert view.id is not None
    assert (view.product_sku, view.product_name) == ("MILK-1", "Молоко 1 л")
    assert view.batch_code == "lot-1"
    assert view.received_date == TODAY  # omitted -> today
    assert (view.quantity_received, view.quantity_on_hand) == (20, 20)  # omitted -> all in stock
    assert view.unit_cost_minor == 32000
    assert (view.days_left, view.expiry_status, view.is_red_alert) == (2, "critical", True)
    assert view.created_at.tzinfo is not None


def test_receive_keeps_explicit_values(db_session: Session, milk) -> None:
    view = _receive(
        db_session, milk.id, received_date=_days(-3), quantity_on_hand=5, expiration_date=_days(-3)
    )

    assert (view.received_date, view.quantity_on_hand, view.quantity_received) == (_days(-3), 5, 20)
    assert view.expiry_status == "expired"


def test_created_at_is_stored_in_utc(db_session: Session, milk) -> None:
    view = _receive(db_session, milk.id)

    stored = db_session.get(Batch, view.id)
    db_session.expire(stored)
    assert stored.created_at.utcoffset() == timedelta(0)
    assert stored.created_at.tzinfo == UTC


def test_receive_rejects_unknown_and_inactive_products(db_session: Session, milk) -> None:
    with pytest.raises(UnknownProductError):
        _receive(db_session, 999)
    catalog.deactivate_product(db_session, milk.id)
    with pytest.raises(InactiveProductError):
        _receive(db_session, milk.id)
    assert inventory.list_batches(db_session, TODAY) == []


def test_default_received_date_cannot_be_after_expiration(db_session: Session, milk) -> None:
    with pytest.raises(InvalidBatchDatesError):
        _receive(db_session, milk.id, expiration_date=_days(-1))  # received defaults to today
    assert inventory.list_batches(db_session, TODAY) == []


def test_get_batch_and_missing_batch(db_session: Session, milk) -> None:
    view = _receive(db_session, milk.id, expiration_date=_days(8))

    assert inventory.get_batch(db_session, view.id, TODAY) == view
    # The same row has a different status on another day: nothing is stored.
    later = inventory.get_batch(db_session, view.id, _days(5))
    assert (later.days_left, later.expiry_status) == (3, "critical")
    with pytest.raises(NotFoundError):
        inventory.get_batch(db_session, 999, TODAY)


def test_status_is_not_a_database_column(db_session: Session) -> None:
    columns = {column["name"] for column in inspect(db_session.get_bind()).get_columns("batches")}

    assert columns == {
        "id", "product_id", "batch_code", "received_date", "expiration_date",
        "quantity_received", "quantity_on_hand", "unit_cost_minor", "created_at", "store_id",
    }  # fmt: skip


# --- FEFO ordering and filters ---


def test_list_is_sorted_fefo(db_session: Session, milk, kefir) -> None:
    late = _receive(db_session, milk.id, expiration_date=_days(20))
    early = _receive(db_session, kefir.id, expiration_date=_days(2))
    # Same expiration date: earlier received first, then lower id.
    same_day_new = _receive(db_session, milk.id, expiration_date=_days(5), received_date=_days(-1))
    same_day_old = _receive(db_session, kefir.id, expiration_date=_days(5), received_date=_days(-4))
    same_day_old_2 = _receive(db_session, milk.id, expiration_date=_days(5), received_date=_days(-4))
    expired = _receive(db_session, milk.id, expiration_date=_days(-1), received_date=_days(-10))

    ids = [view.id for view in inventory.list_batches(db_session, TODAY)]

    assert ids == [expired.id, early.id, same_day_old.id, same_day_old_2.id, same_day_new.id, late.id]


def test_filter_by_product(db_session: Session, milk, kefir) -> None:
    a = _receive(db_session, milk.id)
    b = _receive(db_session, kefir.id)

    assert [v.id for v in inventory.list_batches(db_session, TODAY, product_id=kefir.id)] == [b.id]
    assert [v.id for v in inventory.list_batches(db_session, TODAY, product_id=milk.id)] == [a.id]
    assert inventory.list_batches(db_session, TODAY, product_id=999) == []


@pytest.fixture
def spread(db_session: Session, milk) -> dict[int, int]:
    """One batch per interesting day offset; returns {offset: batch id}."""
    offsets = (-30, -1, 0, 1, 3, 4, 7, 8, 30)
    return {
        offset: _receive(db_session, milk.id, expiration_date=_days(offset), received_date=_days(-40)).id
        for offset in offsets
    }


@pytest.mark.parametrize(
    ("status", "offsets"),
    [
        ("expired", (-30, -1)),
        ("critical", (0, 1, 3)),
        ("warning", (4, 7)),
        ("ok", (8, 30)),
    ],
)
def test_filter_by_status(db_session: Session, spread, status: str, offsets: tuple[int, ...]) -> None:
    views = inventory.list_batches(db_session, TODAY, status=status)

    assert [view.id for view in views] == [spread[offset] for offset in offsets]
    assert {view.expiry_status for view in views} == {status}


def test_filter_by_alert_flag(db_session: Session, spread) -> None:
    red = inventory.list_batches(db_session, TODAY, alert=True)
    calm = inventory.list_batches(db_session, TODAY, alert=False)

    assert [v.id for v in red] == [spread[o] for o in (-30, -1, 0, 1, 3)]
    assert all(v.is_red_alert for v in red)
    assert [v.id for v in calm] == [spread[o] for o in (4, 7, 8, 30)]
    assert not any(v.is_red_alert for v in calm)
    assert len(inventory.list_batches(db_session, TODAY)) == 9


@pytest.mark.parametrize(
    ("days", "offsets"),
    [
        (0, (0,)),  # today only; expired batches are excluded
        (1, (0, 1)),
        (3, (0, 1, 3)),
        (4, (0, 1, 3, 4)),
        (7, (0, 1, 3, 4, 7)),
        (30, (0, 1, 3, 4, 7, 8, 30)),
    ],
)
def test_filter_expiring_within_days(db_session: Session, spread, days: int, offsets: tuple[int, ...]) -> None:
    views = inventory.list_batches(db_session, TODAY, expiring_within_days=days)

    assert [view.id for view in views] == [spread[offset] for offset in offsets]


def test_filters_follow_the_injected_today(db_session: Session, spread) -> None:
    tomorrow = TODAY + timedelta(days=1)

    expired = inventory.list_batches(db_session, tomorrow, status="expired")
    expiring_today = inventory.list_batches(db_session, tomorrow, expiring_within_days=0)

    assert [v.id for v in expired] == [spread[o] for o in (-30, -1, 0)]
    assert [v.id for v in expiring_today] == [spread[1]]


def test_filters_combine_and_page(db_session: Session, spread, milk) -> None:
    assert [v.id for v in inventory.list_batches(db_session, TODAY, status="critical", expiring_within_days=1)] == [
        spread[0],
        spread[1],
    ]
    assert inventory.list_batches(db_session, TODAY, status="ok", alert=True) == []
    assert inventory.list_batches(db_session, TODAY, status="expired", expiring_within_days=30) == []

    page = inventory.list_batches(db_session, TODAY, limit=2, offset=1)
    assert [v.id for v in page] == [spread[-1], spread[0]]


def test_in_stock_filter(db_session: Session, milk) -> None:
    full = _receive(db_session, milk.id)
    empty = _receive(db_session, milk.id, quantity_on_hand=0)

    assert {v.id for v in inventory.list_batches(db_session, TODAY)} == {full.id, empty.id}
    assert [v.id for v in inventory.list_batches(db_session, TODAY, in_stock_only=True)] == [full.id]


# --- Database constraints back up the rules ---


def test_database_constraints(db_session: Session, milk) -> None:
    _receive(db_session, milk.id)

    for statement in (
        "UPDATE batches SET quantity_received = 0",
        "UPDATE batches SET quantity_on_hand = -1",
        "UPDATE batches SET quantity_on_hand = quantity_received + 1",
        "UPDATE batches SET unit_cost_minor = 0",
        "UPDATE batches SET expiration_date = '2000-01-01'",
        "UPDATE batches SET product_id = 999",
        "DELETE FROM products",
    ):
        with pytest.raises(IntegrityError):
            db_session.execute(text(statement))
        db_session.rollback()
