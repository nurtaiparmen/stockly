"""Pricing service: expiry risk, discount table, cost floor, market rule, explanation, price updates."""

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.exceptions import (
    NoPriceChangeSuggestedError,
    NotFoundError,
    PriceBelowCostError,
    SuggestionChangedError,
)
from app.models import Product
from app.services import pricing
from app.services.pricing import (
    ceil_to_step,
    decide_price,
    expiry_discount_percent,
    format_bp,
    ratio_bp,
    round_to_step,
)
from tests.conftest import TEST_TODAY


def _days(offset: int) -> str:
    return (TEST_TODAY + timedelta(days=offset)).isoformat()


def _product(
    client: TestClient,
    price: int = 45000,
    market: int | None = None,
    max_discount: int = 50,
    sku: str = "MILK-1",
) -> int:
    category = client.post("/api/v1/categories", json={"name": f"Кат {sku}", "max_discount_percent": max_discount})
    assert category.status_code == 201, category.text
    payload = {"sku": sku, "name": "Молоко 1 л", "category_id": category.json()["id"], "price_minor": price}
    if market is not None:
        payload["market_price_minor"] = market
    response = client.post("/api/v1/products", json=payload)
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _batch(
    client: TestClient,
    product_id: int,
    expires_in: int,
    quantity: int = 10,
    cost: int = 30000,
    on_hand: int | None = None,
    code: str | None = None,
) -> int:
    payload = {
        "product_id": product_id,
        "batch_code": code,
        "received_date": _days(-30),
        "expiration_date": _days(expires_in),
        "quantity_received": quantity,
        "unit_cost_minor": cost,
    }
    if on_hand is not None:
        payload["quantity_on_hand"] = on_hand
    response = client.post("/api/v1/batches", json=payload)
    assert response.status_code == 201, response.text
    return response.json()["id"]


# --- helpers ---


@pytest.mark.parametrize(
    ("days_left", "percent"),
    [(None, 0), (-1, 0), (-30, 0), (0, 50), (1, 40), (2, 30), (3, 30), (4, 20), (5, 20), (6, 10), (7, 10), (8, 0), (365, 0)],
)
def test_expiry_discount_table_boundaries(days_left: int | None, percent: int) -> None:
    assert expiry_discount_percent(days_left) == percent


def test_ratio_bp_rounds_half_away_from_zero() -> None:
    assert ratio_bp(1, 3) == 3333
    assert ratio_bp(2, 3) == 6667
    assert ratio_bp(1, 8) == 1250
    assert ratio_bp(-1, 3) == -3333
    assert ratio_bp(0, 5) == 0
    with pytest.raises(ValueError):
        ratio_bp(1, 0)


def test_format_bp_one_decimal() -> None:
    assert format_bp(3333) == "33,3"
    assert format_bp(5000) == "50,0"
    assert format_bp(625) == "6,3"
    assert format_bp(-625) == "6,3"
    assert format_bp(0) == "0,0"


def test_price_rounding_to_whole_tenge() -> None:
    assert round_to_step(31549) == 31500
    assert round_to_step(31550) == 31600
    assert round_to_step(99) == 99  # below one tenge: left as is
    assert ceil_to_step(30001) == 30100
    assert ceil_to_step(30000) == 30000


# --- decide_price (pure) ---


def _decide(price=45000, market=None, cost=30000, days_left=10, cap=50):
    return decide_price(
        price, market_price_minor=market, unit_cost_minor=cost, days_left=days_left, max_discount_percent=cap
    )


@pytest.mark.parametrize(
    ("days_left", "expected"),
    [(0, 30000), (1, 30000), (3, 31500), (4, 36000), (7, 40500)],
)
def test_expiry_discount_prices_with_cost_floor(days_left: int, expected: int) -> None:
    # 45000: -50 % = 22500 and -40 % = 27000 are below cost 30000 -> held at cost.
    decision = _decide(days_left=days_left)
    assert decision.action == "discount"
    assert decision.suggested_price_minor == expected
    assert decision.cost_floor_applied is (expected == 30000)


def test_no_discount_when_more_than_seven_days_left() -> None:
    decision = _decide(days_left=8)
    assert decision.action == "keep"
    assert decision.suggested_price_minor == 45000
    assert decision.expiry_discount_percent == 0


def test_category_cap_limits_discount() -> None:
    decision = _decide(cost=10000, days_left=0, cap=20)
    assert decision.action == "discount"
    assert decision.expiry_discount_percent == 50
    assert decision.target_discount_percent == 20
    assert decision.discount_capped is True
    assert decision.suggested_price_minor == 36000


def test_category_with_zero_cap_keeps_price() -> None:
    decision = _decide(days_left=1, cap=0)
    assert decision.action == "keep"
    assert decision.discount_capped is True
    assert decision.suggested_price_minor == 45000


def test_discount_blocked_when_price_already_at_cost() -> None:
    decision = _decide(price=30000, cost=30000, days_left=2)
    assert decision.action == "keep"
    assert decision.cost_floor_applied is True


def test_cost_floor_rounds_up_to_whole_tenge() -> None:
    decision = _decide(price=45000, cost=30001, days_left=0)
    assert decision.suggested_price_minor == 30100
    assert decision.suggested_price_minor >= 30001


def test_urgent_item_already_below_cost_is_not_raised_or_discounted() -> None:
    decision = _decide(price=25000, cost=30000, days_left=2)
    assert decision.action == "keep"
    assert decision.suggested_price_minor == 25000


def test_raise_to_cost_when_not_urgent_and_below_cost() -> None:
    decision = _decide(price=25000, cost=30050, days_left=20)
    assert decision.action == "raise_to_cost"
    assert decision.suggested_price_minor == 30100


@pytest.mark.parametrize(
    ("market", "action", "suggested"),
    [
        (42858, "keep", 45000),  # 45000 is 4.9998 % above: within tolerance
        (42857, "match_market", 42857),  # 5.0004 % above: just over the tolerance
        (42800, "match_market", 42800),  # 5.1 % above
        (40000, "match_market", 40000),
        (25000, "match_market", 30000),  # market below cost -> held at cost
        (46000, "keep", 45000),  # we are cheaper
    ],
)
def test_market_price_rule(market: int, action: str, suggested: int) -> None:
    decision = _decide(market=market, days_left=20)
    assert decision.action == action
    assert decision.suggested_price_minor == suggested


def test_market_rule_without_any_stock_uses_no_cost_floor() -> None:
    decision = _decide(market=20000, cost=None, days_left=None)
    assert decision.action == "match_market"
    assert decision.suggested_price_minor == 20000


def test_expiry_discount_wins_over_market_rule() -> None:
    decision = _decide(market=40000, days_left=6)
    assert decision.action == "discount"
    assert decision.suggested_price_minor == 40500


def test_market_equal_to_cost_floor_after_rounding_keeps_when_not_lower() -> None:
    decision = _decide(price=30050, market=20000, cost=30000, days_left=20)
    assert decision.action == "match_market"
    assert decision.suggested_price_minor == 30000


# --- expiry risk from the database ---


def test_risk_no_stock(client: TestClient, db_session: Session) -> None:
    product_id = _product(client)
    risk = pricing.assess_expiry_risk(db_session, product_id, TEST_TODAY)
    assert risk.level == "no_stock"
    assert risk.is_red_alert is False
    assert risk.earliest_batch_id is None
    assert risk.sellable_units == 0


@pytest.mark.parametrize(
    ("expires_in", "level", "red"),
    [(0, "critical", True), (3, "critical", True), (4, "warning", False), (7, "warning", False), (8, "ok", False)],
)
def test_risk_level_from_earliest_sellable_batch(
    client: TestClient, db_session: Session, expires_in: int, level: str, red: bool
) -> None:
    product_id = _product(client)
    _batch(client, product_id, 30)
    _batch(client, product_id, expires_in)
    risk = pricing.assess_expiry_risk(db_session, product_id, TEST_TODAY)
    assert risk.level == level
    assert risk.is_red_alert is red
    assert risk.days_left == expires_in
    assert risk.sellable_units == 20


def test_risk_expired_stock_dominates_and_is_counted(client: TestClient, db_session: Session) -> None:
    product_id = _product(client)
    _batch(client, product_id, -1, quantity=4)
    _batch(client, product_id, -5, quantity=2)
    ok_batch = _batch(client, product_id, 20, quantity=10, cost=31000)
    risk = pricing.assess_expiry_risk(db_session, product_id, TEST_TODAY)
    assert risk.level == "expired"
    assert risk.is_red_alert is True
    assert risk.expired_units == 6
    assert risk.expired_batches == 2
    assert risk.earliest_batch_id == ok_batch
    assert risk.earliest_unit_cost_minor == 31000


def test_risk_ignores_empty_batches(client: TestClient, db_session: Session) -> None:
    product_id = _product(client)
    _batch(client, product_id, -1, quantity=4, on_hand=0)
    _batch(client, product_id, 1, quantity=4, on_hand=0)
    later = _batch(client, product_id, 10)
    risk = pricing.assess_expiry_risk(db_session, product_id, TEST_TODAY)
    assert risk.level == "ok"
    assert risk.earliest_batch_id == later


def test_fefo_tie_break_by_received_date_then_id(client: TestClient, db_session: Session) -> None:
    product_id = _product(client)
    first = _batch(client, product_id, 5, cost=29000)
    _batch(client, product_id, 5, cost=33000)
    risk = pricing.assess_expiry_risk(db_session, product_id, TEST_TODAY)
    assert risk.earliest_batch_id == first
    assert risk.earliest_unit_cost_minor == 29000


# --- full suggestion ---


def test_suggestion_numbers_and_explanation(client: TestClient, db_session: Session) -> None:
    product_id = _product(client, price=45000, market=48000)
    _batch(client, product_id, 2, quantity=10, cost=30000, code="A-1")
    s = pricing.suggest_price(db_session, product_id, TEST_TODAY)

    assert s.action == "discount"
    assert s.suggested_price_minor == 31500
    assert s.suggested_discount_bp == 3000
    assert s.markup_bp == 5000
    assert s.margin_bp == 3333
    assert s.unit_profit_minor == 15000
    assert s.market_diff_minor == -3000
    assert s.market_diff_bp == -625
    assert s.impact_units == 10
    assert s.revenue_at_current_minor == 450000
    assert s.revenue_at_suggested_minor == 315000
    assert s.profit_at_suggested_minor == 15000
    assert s.write_off_loss_minor == 300000
    assert s.changes_price is True

    text = "\n".join(s.explanation)
    assert "наценка 50,0 %" in text and "маржа 33,3 %" in text
    assert "ниже на 30,00 ₸ (6,3 %)" in text
    assert "«A-1»" in text and "осталось 2 дн." in text and "критично" in text
    assert "315,00 ₸ вместо 450,00 ₸" in text
    assert "списание обойдётся в 3\u00a0000,00 ₸" in text  # thousands separated by NBSP
    assert s.headline.startswith("Скидка 30,0 %")


def test_suggestion_mentions_category_cap(client: TestClient, db_session: Session) -> None:
    product_id = _product(client, price=45000, max_discount=20)
    _batch(client, product_id, 0, cost=10000)
    s = pricing.suggest_price(db_session, product_id, TEST_TODAY)
    assert s.suggested_price_minor == 36000
    assert s.discount_capped is True
    assert any("максимум 20 %" in line for line in s.explanation)
    assert any("истекает сегодня" in line for line in s.explanation)


def test_suggestion_mentions_cost_floor(client: TestClient, db_session: Session) -> None:
    product_id = _product(client, price=45000)
    _batch(client, product_id, 0, cost=30000)
    s = pricing.suggest_price(db_session, product_id, TEST_TODAY)
    assert s.cost_floor_applied is True
    assert s.suggested_price_minor == 30000
    assert any("ниже себестоимости" in line for line in s.explanation)
    assert s.suggested_unit_profit_minor == 0


def test_suggestion_without_stock_or_market(client: TestClient, db_session: Session) -> None:
    product_id = _product(client)
    s = pricing.suggest_price(db_session, product_id, TEST_TODAY)
    assert s.action == "keep"
    assert s.unit_cost_minor is None and s.markup_bp is None and s.impact_units is None
    text = "\n".join(s.explanation)
    assert "себестоимость неизвестна" in text
    assert "Рыночная цена не указана" in text
    assert s.headline == "Цену менять не нужно"


def test_suggestion_warns_price_below_cost(client: TestClient, db_session: Session) -> None:
    product_id = _product(client, price=25000)
    _batch(client, product_id, 20, cost=30000)
    s = pricing.suggest_price(db_session, product_id, TEST_TODAY)
    assert s.price_below_cost is True
    assert s.action == "raise_to_cost"
    assert s.suggested_price_minor == 30000
    assert s.suggested_discount_bp == -2000
    assert any("каждая продажа в убыток" in line for line in s.explanation)


def test_suggestion_mentions_expired_stock(client: TestClient, db_session: Session) -> None:
    product_id = _product(client)
    _batch(client, product_id, -2, quantity=3)
    s = pricing.suggest_price(db_session, product_id, TEST_TODAY)
    assert s.risk.level == "expired"
    assert any("3 шт. просроченного товара" in line for line in s.explanation)
    assert any("Товара с действующим сроком годности нет" in line for line in s.explanation)


def test_suggestion_unknown_product(client: TestClient, db_session: Session) -> None:
    with pytest.raises(NotFoundError):
        pricing.suggest_price(db_session, 999, TEST_TODAY)


def test_suggestion_is_deterministic(client: TestClient, db_session: Session) -> None:
    product_id = _product(client, market=40000)
    _batch(client, product_id, 5)
    first = pricing.suggest_price(db_session, product_id, TEST_TODAY)
    second = pricing.suggest_price(db_session, product_id, TEST_TODAY)
    assert first == second


def test_suggestion_changes_with_today(client: TestClient, db_session: Session) -> None:
    product_id = _product(client)
    _batch(client, product_id, 10)
    assert pricing.suggest_price(db_session, product_id, TEST_TODAY).action == "keep"
    later = pricing.suggest_price(db_session, product_id, TEST_TODAY + timedelta(days=9))
    assert later.action == "discount"
    assert later.risk.days_left == 1


# --- price updates ---


def test_set_price_updates_product(client: TestClient, db_session: Session) -> None:
    product_id = _product(client)
    _batch(client, product_id, 10)
    product = pricing.set_price(db_session, product_id, 39900, TEST_TODAY)
    assert product.price_minor == 39900
    db_session.expire_all()
    assert db_session.get(Product, product_id).price_minor == 39900


def test_set_price_below_cost_needs_confirmation(client: TestClient, db_session: Session) -> None:
    product_id = _product(client)
    _batch(client, product_id, 10, cost=30000)
    with pytest.raises(PriceBelowCostError):
        pricing.set_price(db_session, product_id, 29999, TEST_TODAY)
    db_session.expire_all()
    assert db_session.get(Product, product_id).price_minor == 45000
    assert pricing.set_price(db_session, product_id, 29999, TEST_TODAY, allow_below_cost=True).price_minor == 29999


def test_set_price_exactly_at_cost_is_allowed(client: TestClient, db_session: Session) -> None:
    product_id = _product(client)
    _batch(client, product_id, 10, cost=30000)
    assert pricing.set_price(db_session, product_id, 30000, TEST_TODAY).price_minor == 30000


def test_set_price_ignores_expired_batch_cost(client: TestClient, db_session: Session) -> None:
    product_id = _product(client)
    _batch(client, product_id, -1, cost=40000)
    _batch(client, product_id, 10, cost=20000)
    assert pricing.set_price(db_session, product_id, 35000, TEST_TODAY).price_minor == 35000


def test_set_price_without_stock_has_no_cost_check(client: TestClient, db_session: Session) -> None:
    product_id = _product(client)
    assert pricing.set_price(db_session, product_id, 100, TEST_TODAY).price_minor == 100


@pytest.mark.parametrize("bad", [0, -1, 100_000_000_001])
def test_set_price_rejects_out_of_range(client: TestClient, db_session: Session, bad: int) -> None:
    product_id = _product(client)
    with pytest.raises(ValueError):
        pricing.set_price(db_session, product_id, bad, TEST_TODAY)


def test_set_price_unknown_product(client: TestClient, db_session: Session) -> None:
    with pytest.raises(NotFoundError):
        pricing.set_price(db_session, 999, 100, TEST_TODAY)


def test_apply_suggested_price(client: TestClient, db_session: Session) -> None:
    product_id = _product(client)
    _batch(client, product_id, 2)
    product = pricing.apply_suggested_price(db_session, product_id, 31500, TEST_TODAY)
    assert product.price_minor == 31500


def test_apply_stale_suggestion_changes_nothing(client: TestClient, db_session: Session) -> None:
    product_id = _product(client)
    _batch(client, product_id, 2)
    with pytest.raises(SuggestionChangedError):
        pricing.apply_suggested_price(db_session, product_id, 30000, TEST_TODAY)
    db_session.expire_all()
    assert db_session.get(Product, product_id).price_minor == 45000


def test_apply_when_keep_is_refused(client: TestClient, db_session: Session) -> None:
    product_id = _product(client)
    _batch(client, product_id, 30)
    with pytest.raises(NoPriceChangeSuggestedError):
        pricing.apply_suggested_price(db_session, product_id, 45000, TEST_TODAY)
