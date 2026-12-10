"""Movements service: FEFO sales, expiry protection, write-offs, rollback and cost capture."""

from datetime import date, timedelta

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.exceptions import (
    BatchNotExpiredError,
    InactiveProductError,
    InsufficientStockError,
    NotFoundError,
)
from app.models import Batch, StockMovement
from app.schemas.catalog import CategoryCreate, ProductCreate
from app.schemas.inventory import BatchCreate
from app.schemas.movements import SaleCreate, WriteOffCreate
from app.services import catalog, inventory, movements
from tests.conftest import TEST_TODAY

TODAY = TEST_TODAY  # 2026-12-01


def _days(offset: int) -> date:
    return TODAY + timedelta(days=offset)


@pytest.fixture
def category_id(db_session: Session) -> int:
    return catalog.create_category(db_session, CategoryCreate(name="Молочные", max_discount_percent=50)).id


def _product(db: Session, category_id: int, sku: str = "MILK-1", price: int = 45000) -> int:
    data = ProductCreate(sku=sku, name=f"Товар {sku}", category_id=category_id, price_minor=price)
    return catalog.create_product(db, data).id


def _batch(
    db: Session,
    product_id: int,
    expires_in: int,
    quantity: int = 10,
    cost: int = 30000,
    received_ago: int = 10,
    on_hand: int | None = None,
) -> int:
    data = BatchCreate(
        product_id=product_id,
        received_date=_days(-received_ago),
        expiration_date=_days(expires_in),
        quantity_received=quantity,
        quantity_on_hand=on_hand,
        unit_cost_minor=cost,
    )
    return inventory.receive_batch(db, data, TODAY).id


def _on_hand(db: Session, batch_id: int) -> int:
    db.expire_all()
    return db.get(Batch, batch_id).quantity_on_hand


def _movement_count(db: Session) -> int:
    return db.scalar(select(func.count(StockMovement.id)))


@pytest.fixture
def product_id(db_session: Session, category_id: int) -> int:
    return _product(db_session, category_id)


# --- Sales: single batch ---


def test_single_batch_sale_uses_product_price_and_captures_cost(db_session: Session, product_id: int) -> None:
    batch_id = _batch(db_session, product_id, expires_in=5, quantity=10, cost=31000)

    result = movements.record_sale(db_session, product_id, 3, today=TODAY)

    assert (result.quantity, result.unit_price_minor) == (3, 45000)
    assert (result.revenue_minor, result.cost_minor) == (135000, 93000)
    assert len(result.movements) == 1
    movement = result.movements[0]
    assert movement.movement_type == "sale"
    assert (movement.batch_id, movement.quantity) == (batch_id, 3)
    assert (movement.unit_price_minor, movement.unit_cost_minor) == (45000, 31000)
    assert movement.business_date == TODAY
    assert movement.reason is None
    assert _on_hand(db_session, batch_id) == 7


def test_explicit_unit_price_overrides_product_price(db_session: Session, product_id: int) -> None:
    _batch(db_session, product_id, expires_in=5)

    result = movements.record_sale(db_session, product_id, 2, unit_price_minor=39900, today=TODAY)

    assert result.unit_price_minor == 39900
    assert result.movements[0].unit_price_minor == 39900
    assert result.revenue_minor == 79800


def test_sale_can_empty_a_batch_exactly(db_session: Session, product_id: int) -> None:
    batch_id = _batch(db_session, product_id, expires_in=5, quantity=4)

    movements.record_sale(db_session, product_id, 4, today=TODAY)

    assert _on_hand(db_session, batch_id) == 0


# --- Sales: FEFO split ---


def test_multi_batch_sale_splits_strictly_in_fefo_order(db_session: Session, product_id: int) -> None:
    # Received in an order different from expiry order on purpose.
    late = _batch(db_session, product_id, expires_in=9, quantity=10, cost=33000, received_ago=1)
    early = _batch(db_session, product_id, expires_in=2, quantity=4, cost=30000, received_ago=3)
    middle = _batch(db_session, product_id, expires_in=5, quantity=3, cost=31000, received_ago=8)

    result = movements.record_sale(db_session, product_id, 9, today=TODAY)

    assert [(m.batch_id, m.quantity) for m in result.movements] == [(early, 4), (middle, 3), (late, 2)]
    assert [m.unit_cost_minor for m in result.movements] == [30000, 31000, 33000]
    assert result.cost_minor == 4 * 30000 + 3 * 31000 + 2 * 33000
    assert result.revenue_minor == 9 * 45000
    assert (_on_hand(db_session, early), _on_hand(db_session, middle), _on_hand(db_session, late)) == (0, 0, 8)
    assert _movement_count(db_session) == 3


def test_fefo_tie_breaks_by_received_date_then_id(db_session: Session, product_id: int) -> None:
    newer = _batch(db_session, product_id, expires_in=5, quantity=2, received_ago=1)
    older = _batch(db_session, product_id, expires_in=5, quantity=2, received_ago=4)
    same_day = _batch(db_session, product_id, expires_in=5, quantity=2, received_ago=4)

    result = movements.record_sale(db_session, product_id, 5, today=TODAY)

    assert [(m.batch_id, m.quantity) for m in result.movements] == [(older, 2), (same_day, 2), (newer, 1)]


def test_batches_without_stock_are_skipped(db_session: Session, product_id: int) -> None:
    empty = _batch(db_session, product_id, expires_in=1, quantity=5, on_hand=0)
    full = _batch(db_session, product_id, expires_in=6, quantity=5)

    result = movements.record_sale(db_session, product_id, 2, today=TODAY)

    assert [m.batch_id for m in result.movements] == [full]
    assert _on_hand(db_session, empty) == 0


def test_sale_only_uses_batches_of_the_sold_product(db_session: Session, category_id: int) -> None:
    milk = _product(db_session, category_id, "MILK-1")
    kefir = _product(db_session, category_id, "KEFIR-1")
    kefir_batch = _batch(db_session, kefir, expires_in=1, quantity=10)
    milk_batch = _batch(db_session, milk, expires_in=5, quantity=10)

    result = movements.record_sale(db_session, milk, 3, today=TODAY)

    assert [m.batch_id for m in result.movements] == [milk_batch]
    assert _on_hand(db_session, kefir_batch) == 10


# --- Sales: expiry protection ---


def test_never_sells_expired_batches_even_when_they_expire_first(db_session: Session, product_id: int) -> None:
    expired = _batch(db_session, product_id, expires_in=-1, quantity=10)
    fresh = _batch(db_session, product_id, expires_in=4, quantity=10)

    result = movements.record_sale(db_session, product_id, 6, today=TODAY)

    assert [(m.batch_id, m.quantity) for m in result.movements] == [(fresh, 6)]
    assert _on_hand(db_session, expired) == 10


def test_batch_expiring_today_is_still_sellable(db_session: Session, product_id: int) -> None:
    today_batch = _batch(db_session, product_id, expires_in=0, quantity=3)

    result = movements.record_sale(db_session, product_id, 3, today=TODAY)

    assert [m.batch_id for m in result.movements] == [today_batch]


def test_refuses_to_sell_when_only_expired_stock_exists(db_session: Session, product_id: int) -> None:
    expired = _batch(db_session, product_id, expires_in=-1, quantity=10)

    with pytest.raises(InsufficientStockError, match="expired units on hand that cannot be sold: 10"):
        movements.record_sale(db_session, product_id, 1, today=TODAY)

    assert _on_hand(db_session, expired) == 10
    assert _movement_count(db_session) == 0


def test_expiry_is_judged_by_the_injected_today(db_session: Session, product_id: int) -> None:
    batch_id = _batch(db_session, product_id, expires_in=2, quantity=5)

    with pytest.raises(InsufficientStockError):
        movements.record_sale(db_session, product_id, 1, today=_days(3))
    movements.record_sale(db_session, product_id, 1, today=_days(2))

    assert _on_hand(db_session, batch_id) == 4


# --- Sales: insufficient stock and rollback ---


def test_insufficient_non_expired_stock_changes_nothing(db_session: Session, product_id: int) -> None:
    first = _batch(db_session, product_id, expires_in=2, quantity=4)
    second = _batch(db_session, product_id, expires_in=5, quantity=3)
    expired = _batch(db_session, product_id, expires_in=-2, quantity=50)

    with pytest.raises(InsufficientStockError, match="requested 8, available 7"):
        movements.record_sale(db_session, product_id, 8, today=TODAY)

    assert (_on_hand(db_session, first), _on_hand(db_session, second), _on_hand(db_session, expired)) == (4, 3, 50)
    assert _movement_count(db_session) == 0


def test_failure_mid_allocation_rolls_back_earlier_batches(
    db_session: Session, product_id: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _batch(db_session, product_id, expires_in=2, quantity=4)
    second = _batch(db_session, product_id, expires_in=5, quantity=4)
    real_take = movements._take_from_batch
    calls = {"n": 0}

    def flaky_take(db, batch, quantity, sellable_on=None):
        calls["n"] += 1
        if calls["n"] == 2:
            raise InsufficientStockError("simulated concurrent change")
        real_take(db, batch, quantity, sellable_on)

    monkeypatch.setattr(movements, "_take_from_batch", flaky_take)

    with pytest.raises(InsufficientStockError, match="simulated"):
        movements.record_sale(db_session, product_id, 6, today=TODAY)

    assert (_on_hand(db_session, first), _on_hand(db_session, second)) == (4, 4)
    assert _movement_count(db_session) == 0


def test_guarded_update_refuses_stale_quantities(db_session: Session, product_id: int) -> None:
    batch_id = _batch(db_session, product_id, expires_in=5, quantity=10)
    batch = db_session.get(Batch, batch_id)
    # Another sale lowers the stock behind this session's back.
    db_session.execute(text("UPDATE batches SET quantity_on_hand = 2 WHERE id = :id"), {"id": batch_id})

    with pytest.raises(InsufficientStockError):
        movements._take_from_batch(db_session, batch, 5)
    db_session.rollback()


def test_unknown_product_is_not_found(db_session: Session, product_id: int) -> None:
    with pytest.raises(NotFoundError):
        movements.record_sale(db_session, 999, 1, today=TODAY)


def test_inactive_product_cannot_be_sold(db_session: Session, product_id: int) -> None:
    batch_id = _batch(db_session, product_id, expires_in=5)
    catalog.deactivate_product(db_session, product_id)

    with pytest.raises(InactiveProductError):
        movements.record_sale(db_session, product_id, 1, today=TODAY)
    assert _on_hand(db_session, batch_id) == 10


def test_today_defaults_to_the_real_date(db_session: Session, product_id: int) -> None:
    far_future = date.today() + timedelta(days=30)
    data = BatchCreate(
        product_id=product_id, received_date=date.today(), expiration_date=far_future,
        quantity_received=5, unit_cost_minor=30000,
    )
    inventory.receive_batch(db_session, data, date.today())

    result = movements.record_sale(db_session, product_id, 1)

    assert result.movements[0].business_date == date.today()


# --- Historical cost capture ---


def test_movement_keeps_cost_and_price_from_the_time_of_the_movement(
    db_session: Session, product_id: int
) -> None:
    batch_id = _batch(db_session, product_id, expires_in=5, quantity=10, cost=30000)
    movements.record_sale(db_session, product_id, 2, today=TODAY)

    # Later corrections to the batch cost and the product price must not rewrite history.
    db_session.execute(text("UPDATE batches SET unit_cost_minor = 99900 WHERE id = :id"), {"id": batch_id})
    db_session.execute(text("UPDATE products SET price_minor = 10000 WHERE id = :id"), {"id": product_id})
    db_session.commit()
    db_session.expire_all()

    [movement] = movements.list_movements(db_session)
    assert (movement.unit_cost_minor, movement.unit_price_minor) == (30000, 45000)
    assert (movement.cost_minor, movement.revenue_minor) == (60000, 90000)


# --- Write-offs ---


def test_write_off_defaults_to_whole_batch_with_reason_expired(db_session: Session, product_id: int) -> None:
    batch_id = _batch(db_session, product_id, expires_in=-1, quantity=10, cost=25000, on_hand=6)

    movement = movements.record_write_off(db_session, batch_id, today=TODAY)

    assert movement.movement_type == "write_off"
    assert (movement.quantity, movement.reason) == (6, "expired")
    assert (movement.unit_price_minor, movement.revenue_minor) == (None, 0)
    assert (movement.unit_cost_minor, movement.cost_minor) == (25000, 150000)
    assert _on_hand(db_session, batch_id) == 0


def test_partial_write_off(db_session: Session, product_id: int) -> None:
    batch_id = _batch(db_session, product_id, expires_in=-3, quantity=10)

    movements.record_write_off(db_session, batch_id, quantity=4, today=TODAY)

    assert _on_hand(db_session, batch_id) == 6


def test_damaged_fresh_batch_can_be_written_off(db_session: Session, product_id: int) -> None:
    batch_id = _batch(db_session, product_id, expires_in=8, quantity=10)

    movement = movements.record_write_off(db_session, batch_id, quantity=1, reason="damaged", today=TODAY)

    assert movement.reason == "damaged"
    assert _on_hand(db_session, batch_id) == 9


@pytest.mark.parametrize("reason", ["expired", "EXPIRED"])
def test_reason_expired_requires_an_expired_batch(db_session: Session, product_id: int, reason: str) -> None:
    batch_id = _batch(db_session, product_id, expires_in=0, quantity=10)  # expires today: still sellable

    with pytest.raises(BatchNotExpiredError):
        movements.record_write_off(db_session, batch_id, reason=reason, today=TODAY)
    assert _on_hand(db_session, batch_id) == 10
    assert _movement_count(db_session) == 0


@pytest.mark.parametrize("quantity", [11, 1_000])
def test_write_off_more_than_on_hand_is_refused(db_session: Session, product_id: int, quantity: int) -> None:
    batch_id = _batch(db_session, product_id, expires_in=-1, quantity=10)

    with pytest.raises(InsufficientStockError):
        movements.record_write_off(db_session, batch_id, quantity=quantity, today=TODAY)
    assert _on_hand(db_session, batch_id) == 10


def test_write_off_of_empty_batch_is_refused(db_session: Session, product_id: int) -> None:
    batch_id = _batch(db_session, product_id, expires_in=-1, quantity=10, on_hand=0)

    with pytest.raises(InsufficientStockError):
        movements.record_write_off(db_session, batch_id, today=TODAY)
    assert _movement_count(db_session) == 0


def test_write_off_unknown_batch_is_not_found(db_session: Session) -> None:
    with pytest.raises(NotFoundError):
        movements.record_write_off(db_session, 999, today=TODAY)


# --- Bulk expired write-off ---


def test_write_off_all_expired_in_one_go(db_session: Session, category_id: int) -> None:
    milk = _product(db_session, category_id, "MILK-1")
    kefir = _product(db_session, category_id, "KEFIR-1")
    old_milk = _batch(db_session, milk, expires_in=-3, quantity=10, cost=20000, on_hand=4)
    old_kefir = _batch(db_session, kefir, expires_in=-1, quantity=5, cost=30000)
    empty_expired = _batch(db_session, kefir, expires_in=-2, quantity=5, on_hand=0)
    today_batch = _batch(db_session, milk, expires_in=0, quantity=7)
    fresh = _batch(db_session, kefir, expires_in=6, quantity=8)

    result = movements.write_off_all_expired(db_session, today=TODAY)

    assert (result.batches_count, result.units_count) == (2, 9)
    assert result.loss_minor == 4 * 20000 + 5 * 30000
    assert [m.batch_id for m in result.movements] == [old_milk, old_kefir]  # FEFO order
    assert all(m.reason == "expired" and m.movement_type == "write_off" for m in result.movements)
    assert [_on_hand(db_session, b) for b in (old_milk, old_kefir, empty_expired, today_batch, fresh)] == [
        0, 0, 0, 7, 8
    ]

    again = movements.write_off_all_expired(db_session, today=TODAY)
    assert (again.batches_count, again.units_count, again.loss_minor) == (0, 0, 0)
    assert _movement_count(db_session) == 2


def test_bulk_write_off_is_all_or_nothing(
    db_session: Session, product_id: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _batch(db_session, product_id, expires_in=-3, quantity=4)
    second = _batch(db_session, product_id, expires_in=-1, quantity=4)
    real_take = movements._take_from_batch
    calls = {"n": 0}

    def flaky_take(db, batch, quantity, sellable_on=None):
        calls["n"] += 1
        if calls["n"] == 2:
            raise InsufficientStockError("simulated")
        real_take(db, batch, quantity, sellable_on)

    monkeypatch.setattr(movements, "_take_from_batch", flaky_take)

    with pytest.raises(InsufficientStockError):
        movements.write_off_all_expired(db_session, today=TODAY)
    assert (_on_hand(db_session, first), _on_hand(db_session, second)) == (4, 4)
    assert _movement_count(db_session) == 0


def test_count_expired_in_stock(db_session: Session, product_id: int) -> None:
    _batch(db_session, product_id, expires_in=-1)
    _batch(db_session, product_id, expires_in=-1, on_hand=0)
    _batch(db_session, product_id, expires_in=0)

    assert movements.count_expired_in_stock(db_session, TODAY) == 1
    assert movements.sellable_quantity(db_session, product_id, TODAY) == 10


# --- Listing ---


def test_list_movements_newest_first_with_filters(db_session: Session, category_id: int) -> None:
    milk = _product(db_session, category_id, "MILK-1")
    kefir = _product(db_session, category_id, "KEFIR-1")
    milk_batch = _batch(db_session, milk, expires_in=5)
    kefir_old = _batch(db_session, kefir, expires_in=-1)
    _batch(db_session, kefir, expires_in=5)
    movements.record_sale(db_session, milk, 1, today=TODAY)
    movements.record_sale(db_session, kefir, 2, today=TODAY)
    movements.record_write_off(db_session, kefir_old, today=TODAY)

    everything = movements.list_movements(db_session)
    assert [m.movement_type for m in everything] == ["write_off", "sale", "sale"]
    assert [m.product_sku for m in everything] == ["KEFIR-1", "KEFIR-1", "MILK-1"]

    assert [m.product_id for m in movements.list_movements(db_session, product_id=milk)] == [milk]
    assert len(movements.list_movements(db_session, product_id=kefir)) == 2
    assert [m.batch_id for m in movements.list_movements(db_session, movement_type="write_off")] == [kefir_old]
    assert len(movements.list_movements(db_session, movement_type="sale")) == 2
    assert movements.list_movements(db_session, product_id=kefir, movement_type="sale")[0].quantity == 2
    assert [m.batch_id for m in movements.list_movements(db_session, batch_id=milk_batch)] == [milk_batch]
    assert len(movements.list_movements(db_session, limit=1, offset=1)) == 1


# --- Schemas ---


@pytest.mark.parametrize(
    "payload",
    [
        {"product_id": 1, "quantity": 0},
        {"product_id": 1, "quantity": -1},
        {"product_id": 1, "quantity": "3"},
        {"product_id": 1, "quantity": 1.5},
        {"product_id": 1, "quantity": True},
        {"product_id": 1, "quantity": 1_000_001},
        {"product_id": 0, "quantity": 1},
        {"product_id": 1, "quantity": 1, "unit_price_minor": 0},
        {"product_id": 1, "quantity": 1, "unit_price_minor": -100},
        {"product_id": 1, "quantity": 1, "batch_id": 3},
        {"quantity": 1},
    ],
)
def test_sale_schema_rejects_bad_input(payload: dict) -> None:
    with pytest.raises(ValidationError):
        SaleCreate(**payload)


def test_write_off_schema_defaults_and_reason_cleanup() -> None:
    assert WriteOffCreate(batch_id=1).model_dump() == {"batch_id": 1, "quantity": None, "reason": "expired"}
    assert WriteOffCreate(batch_id=1, reason="  water   damage ").reason == "water damage"
    assert WriteOffCreate(batch_id=1, reason="   ").reason is None
    for bad in ({"batch_id": 1, "quantity": 0}, {"batch_id": 1, "reason": "x" * 65}, {"batch_id": "1"}):
        with pytest.raises(ValidationError):
            WriteOffCreate(**bad)


# --- Database constraints ---


def _raw_movement(db: Session, default_product_id: int, default_batch_id: int, /, **overrides) -> None:
    values = {
        "product_id": default_product_id, "batch_id": default_batch_id, "movement_type": "sale", "quantity": 1,
        "unit_price_minor": 100, "unit_cost_minor": 100, "business_date": TODAY.isoformat(),
        "created_at": "2026-12-01 10:00:00",
    } | overrides
    db.execute(
        text(
            "INSERT INTO stock_movements (product_id, batch_id, movement_type, quantity, unit_price_minor, "
            "unit_cost_minor, business_date, created_at, store_id) VALUES (:product_id, :batch_id, "
            ":movement_type, :quantity, :unit_price_minor, :unit_cost_minor, :business_date, :created_at, "
            "(SELECT MIN(id) FROM stores))"
        ),
        values,
    )


@pytest.mark.parametrize(
    "overrides",
    [
        {"movement_type": "refund"},
        {"quantity": 0},
        {"unit_cost_minor": 0},
        {"unit_price_minor": None},  # a sale needs a price
        {"unit_price_minor": 0},
        {"movement_type": "write_off", "unit_price_minor": 500},  # a write-off has no price
        {"batch_id": 999},  # foreign key
        {"product_id": 999},
    ],
)
def test_database_rejects_invalid_movements(db_session: Session, product_id: int, overrides: dict) -> None:
    batch_id = _batch(db_session, product_id, expires_in=5)

    with pytest.raises(IntegrityError):
        _raw_movement(db_session, product_id, batch_id, **overrides)
    db_session.rollback()


def test_database_accepts_valid_raw_movements(db_session: Session, product_id: int) -> None:
    batch_id = _batch(db_session, product_id, expires_in=5)

    _raw_movement(db_session, product_id, batch_id)
    _raw_movement(db_session, product_id, batch_id, movement_type="write_off", unit_price_minor=None)
    _raw_movement(db_session, product_id, batch_id, movement_type="write_off", unit_price_minor=0)
    db_session.commit()

    assert _movement_count(db_session) == 3


def test_batch_with_movements_cannot_be_deleted(db_session: Session, product_id: int) -> None:
    batch_id = _batch(db_session, product_id, expires_in=5)
    movements.record_sale(db_session, product_id, 1, today=TODAY)

    with pytest.raises(IntegrityError):
        db_session.execute(text("DELETE FROM batches WHERE id = :id"), {"id": batch_id})
    db_session.rollback()
