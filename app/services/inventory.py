"""Inventory business logic: receiving batches, FEFO listing and expiry status.

Expiry status is always calculated from `expiration_date` and an injected `today`;
it is never stored, so it cannot go stale.
"""

from dataclasses import dataclass
from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from app.exceptions import (
    InactiveProductError,
    InvalidBatchDatesError,
    NotFoundError,
    UnknownProductError,
)
from app.models import Batch, Product
from app.schemas.inventory import BatchCreate, ExpiryStatus

# Days left until the expiration date (the expiration day itself counts as 0 days left):
#   days_left < 0                      -> expired   (expiration_date < today)
#   0 <= days_left <= CRITICAL_DAYS    -> critical  (includes "expires today")
#   CRITICAL_DAYS < days_left <= WARNING_DAYS -> warning
#   days_left > WARNING_DAYS           -> ok
CRITICAL_DAYS = 3
WARNING_DAYS = 7


@dataclass(frozen=True)
class ExpiryInfo:
    days_left: int  # negative when already expired
    status: ExpiryStatus
    is_red_alert: bool  # expired or critical: the UI shows these in red


def calculate_expiry(expiration_date: date, today: date) -> ExpiryInfo:
    days_left = (expiration_date - today).days
    if days_left < 0:
        status: ExpiryStatus = "expired"
    elif days_left <= CRITICAL_DAYS:
        status = "critical"
    elif days_left <= WARNING_DAYS:
        status = "warning"
    else:
        status = "ok"
    return ExpiryInfo(days_left=days_left, status=status, is_red_alert=status in ("expired", "critical"))


@dataclass(frozen=True)
class BatchView:
    """A batch together with its product name and expiry status as of one `today`."""

    id: int
    product_id: int
    product_sku: str
    product_name: str
    batch_code: str | None
    received_date: date
    expiration_date: date
    quantity_received: int
    quantity_on_hand: int
    unit_cost_minor: int
    created_at: datetime
    days_left: int
    expiry_status: ExpiryStatus
    is_red_alert: bool


def _to_view(batch: Batch, today: date) -> BatchView:
    expiry = calculate_expiry(batch.expiration_date, today)
    return BatchView(
        id=batch.id,
        product_id=batch.product_id,
        product_sku=batch.product.sku,
        product_name=batch.product.name,
        batch_code=batch.batch_code,
        received_date=batch.received_date,
        expiration_date=batch.expiration_date,
        quantity_received=batch.quantity_received,
        quantity_on_hand=batch.quantity_on_hand,
        unit_cost_minor=batch.unit_cost_minor,
        created_at=batch.created_at,
        days_left=expiry.days_left,
        expiry_status=expiry.status,
        is_red_alert=expiry.is_red_alert,
    )


def receive_batch(db: Session, data: BatchCreate, today: date) -> BatchView:
    """Register a delivery. Omitted `received_date` means today; omitted `quantity_on_hand`
    means the whole quantity is in stock."""
    product = db.get(Product, data.product_id)
    if product is None:
        raise UnknownProductError(f"Product {data.product_id} does not exist")
    if not product.is_active:
        raise InactiveProductError(f"Product {data.product_id} is inactive")

    received_date = data.received_date or today
    if data.expiration_date < received_date:
        # Only reachable when received_date was omitted (the schema checks explicit dates).
        raise InvalidBatchDatesError("expiration_date must not be earlier than received_date")

    on_hand = data.quantity_received if data.quantity_on_hand is None else data.quantity_on_hand
    batch = Batch(
        product_id=product.id,
        batch_code=data.batch_code,
        received_date=received_date,
        expiration_date=data.expiration_date,
        quantity_received=data.quantity_received,
        quantity_on_hand=on_hand,
        unit_cost_minor=data.unit_cost_minor,
    )
    batch.product = product
    db.add(batch)
    db.commit()
    return _to_view(batch, today)


def get_batch(db: Session, batch_id: int, today: date) -> BatchView:
    batch = db.scalar(select(Batch).options(joinedload(Batch.product)).where(Batch.id == batch_id))
    if batch is None:
        raise NotFoundError(f"Batch {batch_id} not found")
    return _to_view(batch, today)


def list_batches(
    db: Session,
    today: date,
    *,
    product_id: int | None = None,
    status: ExpiryStatus | None = None,
    alert: bool | None = None,
    expiring_within_days: int | None = None,
    in_stock_only: bool = False,
    limit: int | None = None,
    offset: int = 0,
) -> list[BatchView]:
    """Batches in FEFO order: earliest expiration first, then earlier received, then lower id.

    Filters (all combine with AND):
    - `status`: expiry status as of `today`.
    - `alert`: True -> expired or critical (red), False -> warning or ok.
    - `expiring_within_days`: not yet expired and expiring within N days (0 = today only).
    - `in_stock_only`: hide batches with nothing left on hand.
    """
    critical_until = today + timedelta(days=CRITICAL_DAYS)
    warning_until = today + timedelta(days=WARNING_DAYS)

    query = (
        select(Batch)
        .options(joinedload(Batch.product))
        .order_by(Batch.expiration_date, Batch.received_date, Batch.id)
    )
    if product_id is not None:
        query = query.where(Batch.product_id == product_id)
    if status == "expired":
        query = query.where(Batch.expiration_date < today)
    elif status == "critical":
        query = query.where(Batch.expiration_date >= today, Batch.expiration_date <= critical_until)
    elif status == "warning":
        query = query.where(Batch.expiration_date > critical_until, Batch.expiration_date <= warning_until)
    elif status == "ok":
        query = query.where(Batch.expiration_date > warning_until)
    if alert is not None:
        query = query.where(
            Batch.expiration_date <= critical_until if alert else Batch.expiration_date > critical_until
        )
    if expiring_within_days is not None:
        last_day = today + timedelta(days=expiring_within_days)
        query = query.where(Batch.expiration_date >= today, Batch.expiration_date <= last_day)
    if in_stock_only:
        query = query.where(Batch.quantity_on_hand > 0)
    if limit is not None:
        query = query.limit(limit)
    return [_to_view(batch, today) for batch in db.scalars(query.offset(offset))]
