"""Pricing, expiry risk and discount suggestions.

Everything here is deterministic integer arithmetic on tiyn (1 KZT = 100 tiyn) and on an
injected `today`. Nothing is stored except an applied price: the risk level, the suggested
price and the Russian explanation are recalculated on every request, so they cannot go stale.

How a suggestion is made (see `decide_price`):
1. Expiry discount: the earliest sellable (non-expired, in stock) FEFO batch decides the
   urgency. Days left -> discount: 0 -> 50 %, 1 -> 40 %, 2-3 -> 30 %, 4-5 -> 20 %,
   6-7 -> 10 %, more than 7 -> no discount. The category's `max_discount_percent` caps it.
2. Cost floor: a suggested price never goes below that batch's unit cost (rounded up to
   whole tenge). If the discount would cross it, the floor is used and this is flagged.
3. Market price: with no expiry discount, a price more than 5 % above the market
   (competitor) price is suggested down to the market price (again never below cost).
4. Below cost: with no expiry urgency, a price below unit cost is suggested up to cost.
5. Otherwise: keep the current price.
Suggested prices are rounded to whole tenge (half up); the actual discount is reported.
"""

from dataclasses import dataclass, replace
from datetime import date
from typing import Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.exceptions import (
    NoPriceChangeSuggestedError,
    PriceBelowCostError,
    SuggestionChangedError,
)
from app.models import Batch, Product
from app.schemas.catalog import MAX_PRICE_MINOR
from app.services import catalog as catalog_service
from app.services.inventory import calculate_expiry
from app.services.money import format_minor

RiskLevel = Literal["expired", "critical", "warning", "ok", "no_stock"]
PricingAction = Literal["discount", "match_market", "raise_to_cost", "keep"]

# (largest days_left for the step, discount percent). Steps line up with the expiry statuses
# in app/services/inventory.py: critical = 0..3 days, warning = 4..7 days.
EXPIRY_DISCOUNT_STEPS: tuple[tuple[int, int], ...] = ((0, 50), (1, 40), (3, 30), (5, 20), (7, 10))
# A price is "above market" only when it is more than this many percent over the market price.
MARKET_TOLERANCE_PERCENT = 5
# Suggested prices are whole tenge.
PRICE_STEP_MINOR = 100

RISK_LABELS: dict[str, str] = {
    "expired": "есть просрочка",
    "critical": "критично",
    "warning": "скоро истекает",
    "ok": "срок в норме",
    "no_stock": "нет товара в продаже",
}


# --- Small integer helpers ---


def ratio_bp(numerator: int, denominator: int) -> int:
    """numerator / denominator in basis points (1 bp = 0.01 %), rounded half away from zero."""
    if denominator <= 0:
        raise ValueError("denominator must be positive")
    scaled = abs(numerator) * 10_000
    value = (2 * scaled + denominator) // (2 * denominator)
    return -value if numerator < 0 else value


def format_bp(bp: int) -> str:
    """1234 -> '12,3' (percent with one decimal, half up). Sign is not shown: wording carries it."""
    tenths = (abs(bp) + 5) // 10
    return f"{tenths // 10},{tenths % 10}"


def round_to_step(amount: int) -> int:
    """Round tiyn to whole tenge, half up. Amounts below one step are left as they are."""
    if amount < PRICE_STEP_MINOR:
        return amount
    return (amount + PRICE_STEP_MINOR // 2) // PRICE_STEP_MINOR * PRICE_STEP_MINOR


def ceil_to_step(amount: int) -> int:
    return -(-amount // PRICE_STEP_MINOR) * PRICE_STEP_MINOR


def expiry_discount_percent(days_left: int | None) -> int:
    """Discount suggested by the days left in the earliest sellable batch (0 when not urgent)."""
    if days_left is None or days_left < 0:
        return 0
    for max_days, percent in EXPIRY_DISCOUNT_STEPS:
        if days_left <= max_days:
            return percent
    return 0


def _days_text(days: int) -> str:
    return "истекает сегодня" if days == 0 else f"осталось {days} дн."


def _money(amount: int) -> str:
    return f"{format_minor(amount)} ₸"


# --- Expiry risk ---


@dataclass(frozen=True)
class ExpiryRisk:
    """Expiry risk of one product as of `today`, from its batches that still have stock."""

    level: RiskLevel
    is_red_alert: bool  # expired stock on hand, or the earliest sellable batch is critical
    sellable_units: int  # non-expired units on hand
    expired_units: int  # expired units on hand (cannot be sold, must be written off)
    expired_batches: int
    # The earliest sellable batch in FEFO order (None when nothing can be sold).
    earliest_batch_id: int | None
    earliest_batch_code: str | None
    earliest_expiration_date: date | None
    days_left: int | None
    earliest_status: str | None
    earliest_quantity: int | None
    earliest_unit_cost_minor: int | None


def assess_expiry_risk(db: Session, product_id: int, today: date) -> ExpiryRisk:
    batches = list(
        db.scalars(
            select(Batch)
            .where(Batch.product_id == product_id, Batch.quantity_on_hand > 0)
            .order_by(Batch.expiration_date, Batch.received_date, Batch.id)
        )
    )
    expired = [batch for batch in batches if batch.expiration_date < today]
    sellable = [batch for batch in batches if batch.expiration_date >= today]
    earliest = sellable[0] if sellable else None
    expiry = calculate_expiry(earliest.expiration_date, today) if earliest else None

    level: RiskLevel
    if expired:
        level = "expired"
    elif expiry is not None:
        level = expiry.status
    else:
        level = "no_stock"
    return ExpiryRisk(
        level=level,
        is_red_alert=bool(expired) or (expiry is not None and expiry.is_red_alert),
        sellable_units=sum(batch.quantity_on_hand for batch in sellable),
        expired_units=sum(batch.quantity_on_hand for batch in expired),
        expired_batches=len(expired),
        earliest_batch_id=earliest.id if earliest else None,
        earliest_batch_code=earliest.batch_code if earliest else None,
        earliest_expiration_date=earliest.expiration_date if earliest else None,
        days_left=expiry.days_left if expiry else None,
        earliest_status=expiry.status if expiry else None,
        earliest_quantity=earliest.quantity_on_hand if earliest else None,
        earliest_unit_cost_minor=earliest.unit_cost_minor if earliest else None,
    )


# --- Price decision (pure function, no database) ---


@dataclass(frozen=True)
class PriceDecision:
    action: PricingAction
    suggested_price_minor: int
    expiry_discount_percent: int  # from the days-left table, before the category cap
    target_discount_percent: int  # after the category cap
    discount_capped: bool  # the category cap lowered (or blocked) the expiry discount
    cost_floor_applied: bool  # the suggestion was held at the unit cost


def decide_price(
    price_minor: int,
    *,
    market_price_minor: int | None,
    unit_cost_minor: int | None,
    days_left: int | None,
    max_discount_percent: int,
) -> PriceDecision:
    """Pick the suggested price. `days_left`/`unit_cost_minor` describe the earliest sellable
    batch (None when there is none)."""
    expiry_pct = expiry_discount_percent(days_left)
    target_pct = min(expiry_pct, max(max_discount_percent, 0))
    capped = target_pct < expiry_pct
    floor = ceil_to_step(unit_cost_minor) if unit_cost_minor is not None else None

    def keep(floor_applied: bool = False) -> PriceDecision:
        return PriceDecision("keep", price_minor, expiry_pct, target_pct, capped, floor_applied)

    if expiry_pct > 0:
        if target_pct == 0:
            return keep()  # the category does not allow discounts
        candidate = round_to_step(price_minor * (100 - target_pct) // 100)
        floor_applied = False
        if floor is not None and candidate < floor:
            candidate, floor_applied = floor, True
        if 0 < candidate < price_minor:
            return PriceDecision("discount", candidate, expiry_pct, target_pct, capped, floor_applied)
        return keep(floor_applied)

    if unit_cost_minor is not None and floor is not None and price_minor < unit_cost_minor:
        return PriceDecision("raise_to_cost", min(floor, MAX_PRICE_MINOR), 0, 0, False, True)

    if market_price_minor is not None and price_minor * 100 > market_price_minor * (100 + MARKET_TOLERANCE_PERCENT):
        candidate, floor_applied = market_price_minor, False
        if floor is not None and unit_cost_minor is not None and candidate < unit_cost_minor:
            candidate, floor_applied = floor, True
        if candidate < price_minor:
            return PriceDecision("match_market", candidate, 0, 0, False, floor_applied)
        return keep(floor_applied)

    return keep()


# --- Full suggestion with explanation ---


@dataclass(frozen=True)
class PricingSuggestion:
    product_id: int
    product_sku: str
    product_name: str
    is_active: bool
    category_max_discount_percent: int
    current_price_minor: int
    market_price_minor: int | None
    unit_cost_minor: int | None  # earliest sellable FEFO batch
    # Current price vs cost (None without a cost).
    unit_profit_minor: int | None
    markup_bp: int | None  # (price - cost) / cost
    margin_bp: int | None  # (price - cost) / price
    price_below_cost: bool
    # Current price vs market (positive: we are more expensive). None without a market price.
    market_diff_minor: int | None
    market_diff_bp: int | None
    risk: ExpiryRisk
    # The suggestion.
    action: PricingAction
    suggested_price_minor: int
    expiry_discount_percent: int
    target_discount_percent: int
    suggested_discount_bp: int  # actual reduction from the current price (negative = increase)
    discount_capped: bool
    cost_floor_applied: bool
    suggested_unit_profit_minor: int | None
    suggested_margin_bp: int | None
    # Financial impact for the earliest sellable batch (None without one).
    impact_units: int | None
    revenue_at_current_minor: int | None
    revenue_at_suggested_minor: int | None
    profit_at_suggested_minor: int | None
    write_off_loss_minor: int | None  # cost of the batch if it is not sold in time
    headline: str
    explanation: list[str]

    @property
    def changes_price(self) -> bool:
        return self.action != "keep" and self.suggested_price_minor != self.current_price_minor


def suggest_price(db: Session, product_id: int, today: date) -> PricingSuggestion:
    """Expiry risk + recommended price + Russian explanation for one product (404 if unknown)."""
    product = catalog_service.get_product(db, product_id)
    risk = assess_expiry_risk(db, product_id, today)
    return build_suggestion(product, risk)


def build_suggestion(product: Product, risk: ExpiryRisk) -> PricingSuggestion:
    price = product.price_minor
    market = product.market_price_minor
    cost = risk.earliest_unit_cost_minor
    max_discount = product.category.max_discount_percent
    decision = decide_price(
        price,
        market_price_minor=market,
        unit_cost_minor=cost,
        days_left=risk.days_left,
        max_discount_percent=max_discount,
    )
    suggested = decision.suggested_price_minor
    units = risk.earliest_quantity

    suggestion = PricingSuggestion(
        product_id=product.id,
        product_sku=product.sku,
        product_name=product.name,
        is_active=product.is_active,
        category_max_discount_percent=max_discount,
        current_price_minor=price,
        market_price_minor=market,
        unit_cost_minor=cost,
        unit_profit_minor=None if cost is None else price - cost,
        markup_bp=None if cost is None else ratio_bp(price - cost, cost),
        margin_bp=None if cost is None else ratio_bp(price - cost, price),
        price_below_cost=cost is not None and price < cost,
        market_diff_minor=None if market is None else price - market,
        market_diff_bp=None if market is None else ratio_bp(price - market, market),
        risk=risk,
        action=decision.action,
        suggested_price_minor=suggested,
        expiry_discount_percent=decision.expiry_discount_percent,
        target_discount_percent=decision.target_discount_percent,
        suggested_discount_bp=ratio_bp(price - suggested, price),
        discount_capped=decision.discount_capped,
        cost_floor_applied=decision.cost_floor_applied,
        suggested_unit_profit_minor=None if cost is None else suggested - cost,
        suggested_margin_bp=None if cost is None else ratio_bp(suggested - cost, suggested),
        impact_units=units,
        revenue_at_current_minor=None if units is None else units * price,
        revenue_at_suggested_minor=None if units is None else units * suggested,
        profit_at_suggested_minor=None if units is None or cost is None else units * (suggested - cost),
        write_off_loss_minor=None if units is None or cost is None else units * cost,
        headline="",
        explanation=[],
    )
    headline, explanation = _explain(suggestion)
    # The text needs every number above, so it is added last.
    return replace(suggestion, headline=headline, explanation=explanation)


def _explain(s: PricingSuggestion) -> tuple[str, list[str]]:
    """Russian explanation built only from the numbers in the suggestion."""
    risk = s.risk
    lines: list[str] = []

    # 1. Margin and markup.
    if s.unit_cost_minor is None:
        lines.append(
            f"Текущая цена {_money(s.current_price_minor)}. Партий в продаже нет — себестоимость неизвестна, "
            "наценку и маржу посчитать нельзя."
        )
    elif s.price_below_cost:
        lines.append(
            f"Текущая цена {_money(s.current_price_minor)} ниже себестоимости ближайшей партии "
            f"{_money(s.unit_cost_minor)} на {_money(-s.unit_profit_minor)} — каждая продажа в убыток."  # type: ignore[operator]
        )
    else:
        lines.append(
            f"Текущая цена {_money(s.current_price_minor)}, себестоимость ближайшей партии "
            f"{_money(s.unit_cost_minor)}: наценка {format_bp(s.markup_bp)} %, маржа {format_bp(s.margin_bp)} % "  # type: ignore[arg-type]
            f"({_money(s.unit_profit_minor)} с единицы)."  # type: ignore[arg-type]
        )

    # 2. Market (competitor) price.
    if s.market_price_minor is None:
        lines.append("Рыночная цена не указана — сравнить с конкурентами нельзя.")
    elif s.market_diff_minor == 0:
        lines.append(f"Цена совпадает с рыночной ({_money(s.market_price_minor)}).")
    else:
        direction = "выше" if s.market_diff_minor > 0 else "ниже"  # type: ignore[operator]
        lines.append(
            f"Рыночная цена {_money(s.market_price_minor)}: наша цена {direction} на "
            f"{_money(abs(s.market_diff_minor))} ({format_bp(s.market_diff_bp)} %)."  # type: ignore[arg-type]
        )

    # 3. Expiry.
    if risk.expired_units:
        lines.append(
            f"На складе {risk.expired_units} шт. просроченного товара (партий: {risk.expired_batches}) — "
            "продавать нельзя, нужно списать."
        )
    if risk.earliest_batch_id is None:
        lines.append("Товара с действующим сроком годности нет — скидка по сроку не нужна.")
    else:
        batch_name = f"«{risk.earliest_batch_code}»" if risk.earliest_batch_code else f"№ {risk.earliest_batch_id}"
        lines.append(
            f"Ближайшая партия {batch_name} ({risk.earliest_quantity} шт.) годна до "
            f"{risk.earliest_expiration_date.strftime('%d.%m.%Y')} — {_days_text(risk.days_left)} "  # type: ignore[union-attr, arg-type]
            f"({RISK_LABELS[risk.earliest_status]})."  # type: ignore[index]
        )

    # 4. Decision.
    if s.action == "discount":
        line = (
            f"Рекомендуем скидку по сроку годности: {_money(s.suggested_price_minor)} вместо "
            f"{_money(s.current_price_minor)} (−{format_bp(s.suggested_discount_bp)} %, округлено до целых тенге)."
        )
        lines.append(line)
        if s.discount_capped:
            lines.append(
                f"По сроку положена скидка {s.expiry_discount_percent} %, но в категории максимум "
                f"{s.category_max_discount_percent} %."
            )
        if s.cost_floor_applied:
            lines.append(
                f"Скидка {s.target_discount_percent} % опустила бы цену ниже себестоимости, поэтому цена "
                f"остановлена на себестоимости (округлённой вверх): {_money(s.suggested_price_minor)}."
            )
        headline = (
            f"Скидка {format_bp(s.suggested_discount_bp)} %: {_money(s.suggested_price_minor)} "
            f"вместо {_money(s.current_price_minor)}"
        )
    elif s.action == "match_market":
        lines.append(
            f"Цена выше рыночной более чем на {MARKET_TOLERANCE_PERCENT} % — рекомендуем снизить до "
            f"{_money(s.suggested_price_minor)} (−{format_bp(s.suggested_discount_bp)} %)."
        )
        if s.cost_floor_applied:
            lines.append("Рыночная цена ниже себестоимости, поэтому рекомендуем цену на уровне себестоимости.")
        headline = f"Снизить до {_money(s.suggested_price_minor)} (ближе к рынку)"
    elif s.action == "raise_to_cost":
        lines.append(
            f"Рекомендуем поднять цену до себестоимости (округлённой вверх): {_money(s.suggested_price_minor)}."
        )
        headline = f"Поднять до {_money(s.suggested_price_minor)} (не ниже себестоимости)"
    else:
        if s.expiry_discount_percent and s.target_discount_percent == 0:
            lines.append(
                f"По сроку положена скидка {s.expiry_discount_percent} %, но скидки в этой категории запрещены "
                "(максимум 0 %). Цену не меняем."
            )
        elif s.expiry_discount_percent and s.cost_floor_applied:
            lines.append(
                "Скидка по сроку невозможна без продажи ниже себестоимости. Цену не меняем; "
                "при необходимости задайте свою цену вручную."
            )
        else:
            lines.append("Менять цену не нужно.")
        headline = "Цену менять не нужно"

    # 5. Financial impact for the earliest batch.
    if s.impact_units is not None and s.unit_cost_minor is not None:
        if s.action == "keep":
            profit = s.impact_units * (s.current_price_minor - s.unit_cost_minor)
            word = "прибыль" if profit >= 0 else "убыток"
            lines.append(
                f"Продажа ближайшей партии ({s.impact_units} шт.) по текущей цене: выручка "
                f"{_money(s.revenue_at_current_minor)}, {word} {_money(abs(profit))}."  # type: ignore[arg-type]
            )
        else:
            profit = s.profit_at_suggested_minor or 0
            word = "прибыль" if profit >= 0 else "убыток"
            lines.append(
                f"Продажа ближайшей партии ({s.impact_units} шт.) по новой цене: выручка "
                f"{_money(s.revenue_at_suggested_minor)} вместо {_money(s.revenue_at_current_minor)}, "  # type: ignore[arg-type]
                f"{word} {_money(abs(profit))}."
            )
        if s.risk.earliest_status in ("critical", "warning"):
            lines.append(
                f"Если партия не продастся до конца срока, списание обойдётся в "
                f"{_money(s.write_off_loss_minor)} по себестоимости."  # type: ignore[arg-type]
            )
    return headline, lines


# --- Applying a price ---


def _earliest_sellable_cost(db: Session, product_id: int, today: date) -> int | None:
    return db.scalar(
        select(Batch.unit_cost_minor)
        .where(Batch.product_id == product_id, Batch.quantity_on_hand > 0, Batch.expiration_date >= today)
        .order_by(Batch.expiration_date, Batch.received_date, Batch.id)
        .limit(1)
    )


def set_price(
    db: Session, product_id: int, price_minor: int, today: date, *, allow_below_cost: bool = False
) -> Product:
    """Set a custom price. A new price below the unit cost of the earliest sellable batch is
    refused (PriceBelowCostError, 422) unless `allow_below_cost` is True."""
    if not 0 < price_minor <= MAX_PRICE_MINOR:
        raise ValueError("price_minor out of range")
    try:
        product = catalog_service.get_product(db, product_id)
        if price_minor != product.price_minor and not allow_below_cost:
            cost = _earliest_sellable_cost(db, product_id, today)
            if cost is not None and price_minor < cost:
                raise PriceBelowCostError(
                    f"Price {price_minor} is below the unit cost {cost} of the earliest sellable batch; "
                    "pass allow_below_cost=true to confirm"
                )
        product.price_minor = price_minor
        db.commit()
    except Exception:
        db.rollback()
        raise
    return product


def apply_suggested_price(db: Session, product_id: int, expected_price_minor: int, today: date) -> Product:
    """Apply the current suggestion. `expected_price_minor` is the suggested price the user saw;
    if the suggestion has changed since, nothing is changed (SuggestionChangedError, 409)."""
    try:
        suggestion = suggest_price(db, product_id, today)
        if not suggestion.changes_price:
            raise NoPriceChangeSuggestedError(f"No price change is suggested for product {product_id}")
        if suggestion.suggested_price_minor != expected_price_minor:
            raise SuggestionChangedError(
                f"The suggested price is now {suggestion.suggested_price_minor}, not {expected_price_minor}"
            )
        product = catalog_service.get_product(db, product_id)
        product.price_minor = suggestion.suggested_price_minor
        db.commit()
    except Exception:
        db.rollback()
        raise
    return product
