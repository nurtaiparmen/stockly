"""Dashboard aggregations (app/services/dashboard.py), always against an explicit `today`."""

from datetime import timedelta

import pytest
from sqlalchemy.orm import Session

from app.schemas.catalog import CategoryCreate, ProductCreate
from app.schemas.inventory import BatchCreate
from app.services import catalog as catalog_service
from app.services import dashboard as dashboard_service
from app.services import inventory as inventory_service
from app.services import movements as movement_service
from app.services import pricing as pricing_service
from tests.conftest import TEST_TODAY as TODAY

PRICE = 50000  # 500.00 KZT
COST = 30000  # 300.00 KZT


def _category(db: Session, name: str = "Молочные", max_discount: int = 50) -> int:
    return catalog_service.create_category(db, CategoryCreate(name=name, max_discount_percent=max_discount)).id


def _product(db: Session, category_id: int, sku: str, price: int = PRICE) -> int:
    product = catalog_service.create_product(
        db, ProductCreate(sku=sku, name=f"Товар {sku}", category_id=category_id, price_minor=price)
    )
    return product.id


def _batch(db: Session, product_id: int, days_left: int, quantity: int = 10, cost: int = COST, on_hand: int | None = None) -> int:
    return inventory_service.receive_batch(
        db,
        BatchCreate(
            product_id=product_id,
            received_date=TODAY - timedelta(days=60),
            expiration_date=TODAY + timedelta(days=days_left),
            quantity_received=quantity,
            quantity_on_hand=on_hand,
            unit_cost_minor=cost,
        ),
        TODAY,
    ).id


@pytest.fixture
def category_id(db_session: Session) -> int:
    return _category(db_session)


# --- Empty database ---


def test_empty_database_gives_zeros_and_no_attention(db_session: Session) -> None:
    data = dashboard_service.build_dashboard(db_session, TODAY)

    assert data.today == TODAY
    assert data.active_skus == 0
    assert data.stock.total_units == 0
    assert data.stock.total_value_minor == 0
    assert data.stock.red_alert_batches == 0
    assert data.stock.expired_loss_minor == 0
    assert data.today_totals.revenue_minor == 0
    assert data.period_totals.write_off_loss_minor == 0
    assert data.attention == []
    assert data.attention_total == 0


def test_period_days_must_be_positive(db_session: Session) -> None:
    with pytest.raises(ValueError):
        dashboard_service.build_dashboard(db_session, TODAY, period_days=0)


# --- KPI: SKUs ---


def test_active_skus_ignore_deactivated_products(db_session: Session, category_id: int) -> None:
    _product(db_session, category_id, "A-1")
    _product(db_session, category_id, "A-2")
    catalog_service.deactivate_product(db_session, _product(db_session, category_id, "A-3"))

    assert dashboard_service.count_active_skus(db_session) == 2


# --- KPI: stock and red alert ---


def test_stock_summary_buckets_follow_the_expiry_thresholds(db_session: Session, category_id: int) -> None:
    product_id = _product(db_session, category_id, "MILK-1")
    for days_left in (-1, 0, 3, 4, 7, 8):  # expired, critical, critical, warning, warning, ok
        _batch(db_session, product_id, days_left, quantity=10)

    stock = dashboard_service.stock_summary(db_session, TODAY)

    assert (stock.expired_batches, stock.critical_batches, stock.warning_batches) == (1, 2, 2)
    assert stock.red_alert_batches == 3
    assert stock.total_units == 60
    assert stock.total_value_minor == 60 * COST
    assert stock.expired_units == 10
    assert stock.expired_loss_minor == 10 * COST  # potential loss: expired stock at cost
    assert stock.critical_units == 20
    assert stock.critical_value_minor == 20 * COST


def test_batches_without_stock_are_ignored(db_session: Session, category_id: int) -> None:
    product_id = _product(db_session, category_id, "MILK-1")
    _batch(db_session, product_id, -5, quantity=10, on_hand=0)  # expired but empty
    _batch(db_session, product_id, 1, quantity=10, on_hand=0)  # critical but empty
    _batch(db_session, product_id, 20, quantity=10, on_hand=4)

    stock = dashboard_service.stock_summary(db_session, TODAY)

    assert stock.red_alert_batches == 0
    assert stock.total_units == 4
    assert stock.total_value_minor == 4 * COST
    assert dashboard_service.attention_items(db_session, TODAY) == []


def test_stock_of_inactive_products_still_counts(db_session: Session, category_id: int) -> None:
    product_id = _product(db_session, category_id, "OLD-1")
    _batch(db_session, product_id, -2, quantity=5)
    catalog_service.deactivate_product(db_session, product_id)  # stock can only be received while active

    stock = dashboard_service.stock_summary(db_session, TODAY)

    assert stock.expired_batches == 1
    assert stock.expired_loss_minor == 5 * COST


# --- KPI: sales and write-offs ---


def test_sales_and_write_off_totals_for_today_and_the_week(db_session: Session, category_id: int) -> None:
    product_id = _product(db_session, category_id, "MILK-1")
    batch_id = _batch(db_session, product_id, 30, quantity=200)

    movement_service.record_sale(db_session, product_id, 3, today=TODAY)  # today
    movement_service.record_sale(db_session, product_id, 5, unit_price_minor=40000, today=TODAY - timedelta(days=6))  # first day of the window
    movement_service.record_sale(db_session, product_id, 7, today=TODAY - timedelta(days=7))  # just outside
    movement_service.record_sale(db_session, product_id, 11, today=TODAY + timedelta(days=1))  # in the "future"
    movement_service.record_write_off(db_session, batch_id, quantity=2, reason="damaged", today=TODAY)
    movement_service.record_write_off(db_session, batch_id, quantity=4, reason="damaged", today=TODAY - timedelta(days=3))
    movement_service.record_write_off(db_session, batch_id, quantity=8, reason="damaged", today=TODAY - timedelta(days=9))

    data = dashboard_service.build_dashboard(db_session, TODAY)

    assert data.today_totals.sales_units == 3
    assert data.today_totals.revenue_minor == 3 * PRICE
    assert data.today_totals.sales_cost_minor == 3 * COST
    assert data.today_totals.profit_minor == 3 * (PRICE - COST)
    assert data.today_totals.write_off_units == 2
    assert data.today_totals.write_off_loss_minor == 2 * COST

    week = data.period_totals
    assert (week.start, week.end) == (TODAY - timedelta(days=6), TODAY)
    assert week.sales_units == 3 + 5
    assert week.revenue_minor == 3 * PRICE + 5 * 40000  # the custom sale price is what counts
    assert week.sales_cost_minor == 8 * COST
    assert week.profit_minor == week.revenue_minor - week.sales_cost_minor
    assert week.write_off_units == 2 + 4
    assert week.write_off_loss_minor == 6 * COST


def test_totals_are_separate_for_sales_and_write_offs(db_session: Session, category_id: int) -> None:
    product_id = _product(db_session, category_id, "MILK-1")
    batch_id = _batch(db_session, product_id, 30, quantity=50)
    movement_service.record_write_off(db_session, batch_id, quantity=6, reason="damaged", today=TODAY)

    week = dashboard_service.build_dashboard(db_session, TODAY).period_totals

    assert (week.sales_units, week.revenue_minor, week.sales_cost_minor) == (0, 0, 0)
    assert (week.write_off_units, week.write_off_loss_minor) == (6, 6 * COST)


def test_today_is_injectable_and_moves_statuses_and_windows(db_session: Session, category_id: int) -> None:
    product_id = _product(db_session, category_id, "MILK-1")
    _batch(db_session, product_id, 5, quantity=100)  # warning today
    movement_service.record_sale(db_session, product_id, 4, today=TODAY)

    now = dashboard_service.build_dashboard(db_session, TODAY)
    later = dashboard_service.build_dashboard(db_session, TODAY + timedelta(days=10))

    assert now.stock.warning_batches == 1 and now.stock.expired_batches == 0
    assert now.period_totals.sales_units == 4 and now.today_totals.sales_units == 4
    # Ten days later the batch is long expired and that sale is outside the 7-day window.
    assert later.stock.expired_batches == 1 and later.stock.warning_batches == 0
    assert later.stock.expired_units == 96
    assert later.period_totals.sales_units == 0 and later.today_totals.sales_units == 0
    assert later.attention[0].level == "expired"


def test_period_days_is_configurable(db_session: Session, category_id: int) -> None:
    product_id = _product(db_session, category_id, "MILK-1")
    _batch(db_session, product_id, 60, quantity=100)
    movement_service.record_sale(db_session, product_id, 1, today=TODAY - timedelta(days=20))

    assert dashboard_service.build_dashboard(db_session, TODAY).period_totals.sales_units == 0
    assert dashboard_service.build_dashboard(db_session, TODAY, period_days=30).period_totals.sales_units == 1


# --- Requires attention ---


def test_attention_lists_only_expired_and_critical_stock(db_session: Session, category_id: int) -> None:
    expired = _product(db_session, category_id, "EXP-1")
    critical = _product(db_session, category_id, "CRIT-1")
    warning = _product(db_session, category_id, "WARN-1")
    healthy = _product(db_session, category_id, "OK-1")
    _batch(db_session, expired, -1)
    _batch(db_session, critical, 3)
    _batch(db_session, warning, 4)
    _batch(db_session, healthy, 30)

    items = dashboard_service.attention_items(db_session, TODAY)

    assert [item.product_id for item in items] == [expired, critical]
    assert [item.level for item in items] == ["expired", "critical"]


def test_attention_is_ordered_by_urgency(db_session: Session, category_id: int) -> None:
    small_loss = _product(db_session, category_id, "EXP-SMALL")
    big_loss = _product(db_session, category_id, "EXP-BIG")
    one_day = _product(db_session, category_id, "CRIT-1D")
    three_days = _product(db_session, category_id, "CRIT-3D")
    today = _product(db_session, category_id, "CRIT-0D")
    _batch(db_session, small_loss, -2, quantity=2)
    _batch(db_session, big_loss, -9, quantity=50)
    _batch(db_session, three_days, 3, quantity=100)
    _batch(db_session, one_day, 1, quantity=5)
    _batch(db_session, today, 0, quantity=1)

    items = dashboard_service.attention_items(db_session, TODAY)

    # Expired first (largest loss first), then the batches that run out soonest.
    assert [item.product_id for item in items] == [big_loss, small_loss, today, one_day, three_days]


def test_attention_limit_and_total(db_session: Session, category_id: int) -> None:
    for number in range(5):
        _batch(db_session, _product(db_session, category_id, f"EXP-{number}"), -1, quantity=number + 1)

    data = dashboard_service.build_dashboard(db_session, TODAY, attention_limit=3)

    assert len(data.attention) == 3
    assert data.attention_total == 5
    assert [item.expired_units for item in data.attention] == [5, 4, 3]  # biggest losses kept


def test_attention_item_details_and_pricing_suggestion(db_session: Session, category_id: int) -> None:
    product_id = _product(db_session, category_id, "MILK-1")
    _batch(db_session, product_id, -3, quantity=4, cost=20000)  # expired
    _batch(db_session, product_id, 1, quantity=10, cost=20000)  # critical: 1 day left -> 40 % off
    _batch(db_session, product_id, 40, quantity=99, cost=20000)  # healthy, not part of the alert

    (item,) = dashboard_service.attention_items(db_session, TODAY)

    assert item.level == "expired"
    assert (item.expired_batches, item.expired_units, item.expired_loss_minor) == (1, 4, 4 * 20000)
    assert (item.critical_units, item.critical_value_minor) == (10, 10 * 20000)
    assert item.nearest_expiration_date == TODAY + timedelta(days=1)
    assert item.days_left == 1
    assert item.at_risk_minor == 14 * 20000
    assert item.current_price_minor == PRICE
    assert item.suggested_price_minor == 30000  # 500.00 - 40 %
    assert item.suggested_discount_bp == 4000
    assert item.pricing_headline


def test_attention_suggestion_matches_the_product_card(db_session: Session, category_id: int) -> None:
    product_id = _product(db_session, category_id, "BREAD-1", price=16000)
    _batch(db_session, product_id, 0, quantity=20, cost=13500)  # discount would cross the cost floor

    (item,) = dashboard_service.attention_items(db_session, TODAY)
    suggestion = pricing_service.suggest_price(db_session, product_id, TODAY)

    assert item.suggested_price_minor == suggestion.suggested_price_minor == 13500
    assert item.pricing_headline == suggestion.headline


def test_expired_only_product_has_no_price_suggestion(db_session: Session, category_id: int) -> None:
    product_id = _product(db_session, category_id, "MILK-1")
    _batch(db_session, product_id, -1, quantity=5)

    (item,) = dashboard_service.attention_items(db_session, TODAY)

    assert item.suggested_price_minor is None
    assert item.suggested_discount_bp is None
    assert item.critical_units == 0 and item.days_left is None and item.nearest_expiration_date is None


def test_inactive_product_with_expired_stock_still_needs_attention(db_session: Session, category_id: int) -> None:
    product_id = _product(db_session, category_id, "OLD-1")
    _batch(db_session, product_id, -4, quantity=3)
    catalog_service.deactivate_product(db_session, product_id)

    (item,) = dashboard_service.attention_items(db_session, TODAY)

    assert item.product_id == product_id
    assert item.is_active is False


def test_attention_disappears_once_the_expired_stock_is_written_off(db_session: Session, category_id: int) -> None:
    product_id = _product(db_session, category_id, "MILK-1")
    _batch(db_session, product_id, -1, quantity=5)
    assert dashboard_service.build_dashboard(db_session, TODAY).attention_total == 1

    movement_service.write_off_all_expired(db_session, today=TODAY)

    data = dashboard_service.build_dashboard(db_session, TODAY)
    assert data.attention_total == 0
    assert data.stock.expired_loss_minor == 0
    assert data.period_totals.write_off_loss_minor == 5 * COST


# --- Per-product bulk write-off (the dashboard's quick action) ---


def test_write_off_all_expired_can_be_limited_to_one_product(db_session: Session, category_id: int) -> None:
    first = _product(db_session, category_id, "MILK-1")
    second = _product(db_session, category_id, "KEFIR-1")
    first_batch = _batch(db_session, first, -2, quantity=6)
    second_batch = _batch(db_session, second, -2, quantity=7)

    result = movement_service.write_off_all_expired(db_session, today=TODAY, product_id=first)

    assert (result.batches_count, result.units_count, result.loss_minor) == (1, 6, 6 * COST)
    assert inventory_service.get_batch(db_session, first_batch, TODAY).quantity_on_hand == 0
    assert inventory_service.get_batch(db_session, second_batch, TODAY).quantity_on_hand == 7


def test_write_off_all_expired_for_a_product_without_expired_stock_does_nothing(
    db_session: Session, category_id: int
) -> None:
    product_id = _product(db_session, category_id, "MILK-1")
    batch_id = _batch(db_session, product_id, 5, quantity=6)

    result = movement_service.write_off_all_expired(db_session, today=TODAY, product_id=product_id)
    unknown = movement_service.write_off_all_expired(db_session, today=TODAY, product_id=999)

    assert result.batches_count == 0 and unknown.batches_count == 0
    assert inventory_service.get_batch(db_session, batch_id, TODAY).quantity_on_hand == 6
