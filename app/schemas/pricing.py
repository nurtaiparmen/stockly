"""Pydantic schemas for pricing suggestions and price updates.

Money is an integer in tiyn. Percentages are integers in basis points (1 bp = 0.01 %),
so the API never carries floating-point numbers.
"""

from datetime import date
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.catalog import PriceMinor

RiskLevel = Literal["expired", "critical", "warning", "ok", "no_stock"]
PricingAction = Literal["discount", "match_market", "raise_to_cost", "keep"]


class ExpiryRiskRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    level: RiskLevel
    is_red_alert: bool
    sellable_units: int
    expired_units: int
    expired_batches: int
    earliest_batch_id: int | None
    earliest_batch_code: str | None
    earliest_expiration_date: date | None
    days_left: int | None
    earliest_status: Literal["expired", "critical", "warning", "ok"] | None
    earliest_quantity: int | None
    earliest_unit_cost_minor: int | None


class PricingRead(BaseModel):
    """Recommended price for a product as of the requested "today" (never stored)."""

    model_config = ConfigDict(from_attributes=True)

    product_id: int
    product_sku: str
    product_name: str
    is_active: bool
    category_max_discount_percent: int
    current_price_minor: int
    market_price_minor: int | None
    unit_cost_minor: int | None
    unit_profit_minor: int | None
    markup_bp: int | None
    margin_bp: int | None
    price_below_cost: bool
    market_diff_minor: int | None
    market_diff_bp: int | None
    risk: ExpiryRiskRead
    action: PricingAction
    changes_price: bool
    suggested_price_minor: int
    expiry_discount_percent: int
    target_discount_percent: int
    suggested_discount_bp: int
    discount_capped: bool
    cost_floor_applied: bool
    suggested_unit_profit_minor: int | None
    suggested_margin_bp: int | None
    impact_units: int | None
    revenue_at_current_minor: int | None
    revenue_at_suggested_minor: int | None
    profit_at_suggested_minor: int | None
    write_off_loss_minor: int | None
    headline: str
    explanation: list[str]


class PriceUpdate(BaseModel):
    """Set a custom price. A price below the unit cost needs `allow_below_cost: true`."""

    model_config = ConfigDict(extra="forbid")

    price_minor: PriceMinor
    allow_below_cost: Annotated[bool, Field(strict=True)] = False


class SuggestedPriceApply(BaseModel):
    """Apply the current suggestion. `suggested_price_minor` must equal the price shown to the
    user, so a suggestion that changed in the meantime is never applied blindly."""

    model_config = ConfigDict(extra="forbid")

    suggested_price_minor: PriceMinor
