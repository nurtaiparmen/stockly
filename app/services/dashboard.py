"""Store dashboard: KPIs and the "requires attention" list.

Everything is calculated per request from the batches and movements tables and an injected
`today` (same rule as the rest of the app), so nothing here is stored or can go stale.
Money is integer tiyn (1 KZT = 100 tiyn).

Definitions:
- Only batches with stock on hand (`quantity_on_hand > 0`) count; empty batches are history.
- Red alert batch = in stock and expired (`days_left < 0`) or critical (`0 <= days_left <= 3`),
  the same thresholds as `app/services/inventory.py`.
- Stock value and potential loss are valued at purchase cost (`unit_cost_minor`).
- Sales / write-off totals use the movement's `business_date`: today, and a trailing window
  of `period_days` days that ends on `today` (inclusive).
"""

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Literal

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session, joinedload

from app.models import Batch, Product, StockMovement
from app.services import pricing as pricing_service
from app.services.inventory import CRITICAL_DAYS, WARNING_DAYS

PERIOD_DAYS = 7
ATTENTION_LIMIT = 10

AttentionLevel = Literal["expired", "critical"]


@dataclass(frozen=True)
class StockSummary:
    """Stock on hand, valued at cost, split by expiry status as of `today`."""

    total_units: int
    total_value_minor: int
    expired_batches: int
    expired_units: int
    expired_loss_minor: int  # potential loss: expired stock at cost
    critical_batches: int
    critical_units: int
    critical_value_minor: int
    warning_batches: int

    @property
    def red_alert_batches(self) -> int:
        return self.expired_batches + self.critical_batches


@dataclass(frozen=True)
class PeriodTotals:
    """Sales and write-offs recorded on business dates `start..end` (both inclusive)."""

    start: date
    end: date
    sales_units: int
    revenue_minor: int
    sales_cost_minor: int  # cost of goods sold
    write_off_units: int
    write_off_loss_minor: int  # written-off stock at cost

    @property
    def profit_minor(self) -> int:
        return self.revenue_minor - self.sales_cost_minor


@dataclass(frozen=True)
class AttentionItem:
    """One product that needs action today: expired stock to write off and/or critical batches."""

    product_id: int
    sku: str
    name: str
    is_active: bool
    level: AttentionLevel  # "expired" if any expired stock is on hand, else "critical"
    expired_batches: int
    expired_units: int
    expired_loss_minor: int
    critical_units: int  # sellable units in batches expiring within CRITICAL_DAYS
    critical_value_minor: int  # the same units at cost: what is lost if they do not sell
    nearest_expiration_date: date | None  # earliest critical batch
    days_left: int | None
    current_price_minor: int
    suggested_price_minor: int | None  # None when the assistant suggests keeping the price
    suggested_discount_bp: int | None
    pricing_headline: str

    @property
    def at_risk_minor(self) -> int:
        """Everything that will be lost at cost if nothing is done."""
        return self.expired_loss_minor + self.critical_value_minor


@dataclass(frozen=True)
class DashboardData:
    today: date
    period_days: int
    active_skus: int
    stock: StockSummary
    today_totals: PeriodTotals
    period_totals: PeriodTotals
    attention: list[AttentionItem]  # at most `attention_limit` items, most urgent first
    attention_total: int  # how many products need attention in all


# --- KPI pieces ---


def count_active_skus(db: Session) -> int:
    return db.scalar(select(func.count(Product.id)).where(Product.is_active.is_(True))) or 0


def stock_summary(db: Session, today: date) -> StockSummary:
    """One aggregate query over the batches that still have stock."""
    critical_until = today + timedelta(days=CRITICAL_DAYS)
    warning_until = today + timedelta(days=WARNING_DAYS)
    value = Batch.quantity_on_hand * Batch.unit_cost_minor
    is_expired = Batch.expiration_date < today
    is_critical = (Batch.expiration_date >= today) & (Batch.expiration_date <= critical_until)
    is_warning = (Batch.expiration_date > critical_until) & (Batch.expiration_date <= warning_until)

    def total(expression, condition=None):  # noqa: ANN001, ANN202
        picked = expression if condition is None else case((condition, expression), else_=0)
        return func.coalesce(func.sum(picked), 0)

    row = db.execute(
        select(
            total(Batch.quantity_on_hand),
            total(value),
            total(1, is_expired),
            total(Batch.quantity_on_hand, is_expired),
            total(value, is_expired),
            total(1, is_critical),
            total(Batch.quantity_on_hand, is_critical),
            total(value, is_critical),
            total(1, is_warning),
        ).where(Batch.quantity_on_hand > 0)
    ).one()
    return StockSummary(*(int(number) for number in row))


def period_totals(db: Session, start: date, end: date) -> PeriodTotals:
    """Sales and write-off totals for business dates `start..end` inclusive."""
    is_sale = StockMovement.movement_type == "sale"
    is_write_off = StockMovement.movement_type == "write_off"
    cost = StockMovement.quantity * StockMovement.unit_cost_minor
    revenue = StockMovement.quantity * func.coalesce(StockMovement.unit_price_minor, 0)

    def total(expression, condition):  # noqa: ANN001, ANN202
        return func.coalesce(func.sum(case((condition, expression), else_=0)), 0)

    row = db.execute(
        select(
            total(StockMovement.quantity, is_sale),
            total(revenue, is_sale),
            total(cost, is_sale),
            total(StockMovement.quantity, is_write_off),
            total(cost, is_write_off),
        ).where(StockMovement.business_date >= start, StockMovement.business_date <= end)
    ).one()
    return PeriodTotals(start, end, *(int(number) for number in row))


# --- Requires attention ---


def _attention_sort_key(item: AttentionItem) -> tuple:
    # Expired stock first (biggest loss first); then the batches closest to expiry.
    if item.level == "expired":
        return (0, -item.expired_loss_minor, item.product_id)
    return (1, item.days_left if item.days_left is not None else 0, -item.at_risk_minor, item.product_id)


def attention_items(db: Session, today: date) -> list[AttentionItem]:
    """Every product with expired or critical stock on hand, most urgent first.

    Pricing comes from the same assistant as the product card, so the dashboard and the card
    can never disagree about the suggested price.
    """
    critical_until = today + timedelta(days=CRITICAL_DAYS)
    red_batches = list(
        db.scalars(
            select(Batch)
            .where(Batch.quantity_on_hand > 0, Batch.expiration_date <= critical_until)
            .order_by(Batch.expiration_date, Batch.received_date, Batch.id)
        )
    )
    if not red_batches:
        return []

    by_product: dict[int, list[Batch]] = {}
    for batch in red_batches:
        by_product.setdefault(batch.product_id, []).append(batch)
    products = db.scalars(
        select(Product).options(joinedload(Product.category)).where(Product.id.in_(by_product))
    )

    items: list[AttentionItem] = []
    for product in products:
        batches = by_product[product.id]
        expired = [batch for batch in batches if batch.expiration_date < today]
        critical = [batch for batch in batches if batch.expiration_date >= today]
        suggestion = pricing_service.build_suggestion(
            product, pricing_service.assess_expiry_risk(db, product.id, today)
        )
        nearest = critical[0].expiration_date if critical else None
        items.append(
            AttentionItem(
                product_id=product.id,
                sku=product.sku,
                name=product.name,
                is_active=product.is_active,
                level="expired" if expired else "critical",
                expired_batches=len(expired),
                expired_units=sum(batch.quantity_on_hand for batch in expired),
                expired_loss_minor=sum(batch.quantity_on_hand * batch.unit_cost_minor for batch in expired),
                critical_units=sum(batch.quantity_on_hand for batch in critical),
                critical_value_minor=sum(batch.quantity_on_hand * batch.unit_cost_minor for batch in critical),
                nearest_expiration_date=nearest,
                days_left=None if nearest is None else (nearest - today).days,
                current_price_minor=product.price_minor,
                suggested_price_minor=suggestion.suggested_price_minor if suggestion.changes_price else None,
                suggested_discount_bp=suggestion.suggested_discount_bp if suggestion.changes_price else None,
                pricing_headline=suggestion.headline,
            )
        )
    items.sort(key=_attention_sort_key)
    return items


# --- Everything the page needs ---


def build_dashboard(
    db: Session,
    today: date,
    *,
    period_days: int = PERIOD_DAYS,
    attention_limit: int = ATTENTION_LIMIT,
) -> DashboardData:
    if period_days < 1:
        raise ValueError("period_days must be at least 1")
    items = attention_items(db, today)
    return DashboardData(
        today=today,
        period_days=period_days,
        active_skus=count_active_skus(db),
        stock=stock_summary(db, today),
        today_totals=period_totals(db, today, today),
        period_totals=period_totals(db, today - timedelta(days=period_days - 1), today),
        attention=items[:attention_limit],
        attention_total=len(items),
    )
