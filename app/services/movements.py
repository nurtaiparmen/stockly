"""Stock movements: sales (strict FEFO across non-expired batches) and write-offs.

Every public function that changes stock runs in one transaction: either all batch
quantities and movement rows are saved, or nothing is (rollback, then a domain error).
Batch quantities are decreased with a guarded UPDATE (`quantity_on_hand >= n`), so a
concurrent change can never push stock below zero.
"""

from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session, joinedload
from sqlalchemy.orm.attributes import set_committed_value

from app.exceptions import (
    BatchNotExpiredError,
    InactiveProductError,
    InsufficientStockError,
    NotFoundError,
)
from app.models import Batch, Product, StockMovement
from app.schemas.movements import DEFAULT_WRITE_OFF_REASON, MovementType

SALE = "sale"
WRITE_OFF = "write_off"


@dataclass(frozen=True)
class MovementView:
    id: int
    product_id: int
    product_sku: str
    product_name: str
    batch_id: int
    batch_code: str | None
    batch_expiration_date: date
    movement_type: MovementType
    quantity: int
    unit_price_minor: int | None
    unit_cost_minor: int
    revenue_minor: int
    cost_minor: int
    reason: str | None
    business_date: date
    created_at: datetime


@dataclass(frozen=True)
class SaleResult:
    product_id: int
    quantity: int
    unit_price_minor: int
    revenue_minor: int
    cost_minor: int
    movements: list[MovementView]


@dataclass(frozen=True)
class ExpiredWriteOffResult:
    batches_count: int
    units_count: int
    loss_minor: int
    movements: list[MovementView]


def _resolve_today(today: date | None) -> date:
    return date.today() if today is None else today


def _to_view(movement: StockMovement, product: Product, batch: Batch) -> MovementView:
    price = movement.unit_price_minor
    return MovementView(
        id=movement.id,
        product_id=movement.product_id,
        product_sku=product.sku,
        product_name=product.name,
        batch_id=movement.batch_id,
        batch_code=batch.batch_code,
        batch_expiration_date=batch.expiration_date,
        movement_type=movement.movement_type,  # type: ignore[arg-type]
        quantity=movement.quantity,
        unit_price_minor=price,
        unit_cost_minor=movement.unit_cost_minor,
        revenue_minor=movement.quantity * price if movement.movement_type == SALE and price else 0,
        cost_minor=movement.quantity * movement.unit_cost_minor,
        reason=movement.reason,
        business_date=movement.business_date,
        created_at=movement.created_at,
    )


def _take_from_batch(db: Session, batch: Batch, quantity: int, sellable_on: date | None = None) -> None:
    """Decrease a batch's stock in the database, refusing to go below zero.

    With `sellable_on`, the batch must also still be sellable on that day (not expired).
    """
    statement = (
        update(Batch)
        .where(Batch.id == batch.id, Batch.quantity_on_hand >= quantity)
        .values(quantity_on_hand=Batch.quantity_on_hand - quantity)
        .execution_options(synchronize_session=False)
    )
    if sellable_on is not None:
        statement = statement.where(Batch.expiration_date >= sellable_on)
    if db.execute(statement).rowcount != 1:
        raise InsufficientStockError(f"Batch {batch.id} no longer has {quantity} unit(s) available")
    # Keep the loaded object in step without marking it dirty (no second, absolute UPDATE).
    set_committed_value(batch, "quantity_on_hand", batch.quantity_on_hand - quantity)


def _new_movement(
    batch: Batch,
    movement_type: str,
    quantity: int,
    today: date,
    unit_price_minor: int | None = None,
    reason: str | None = None,
) -> StockMovement:
    return StockMovement(
        product_id=batch.product_id,
        batch_id=batch.id,
        movement_type=movement_type,
        quantity=quantity,
        unit_price_minor=unit_price_minor,
        unit_cost_minor=batch.unit_cost_minor,  # cost captured now, never looked up later
        reason=reason,
        business_date=today,
    )


def record_sale(
    db: Session,
    product_id: int,
    quantity: int,
    unit_price_minor: int | None = None,
    today: date | None = None,
) -> SaleResult:
    """Sell `quantity` units, taking them from non-expired batches in FEFO order.

    Only batches with `expiration_date >= today` and stock on hand are used: earliest
    expiration first, then earlier received, then lower id. Expired stock is never sold.
    If the non-expired stock is not enough, nothing is changed and
    InsufficientStockError (409) is raised.
    """
    today = _resolve_today(today)
    if quantity <= 0:
        raise ValueError("quantity must be positive")
    try:
        product = db.get(Product, product_id)
        if product is None:
            raise NotFoundError(f"Product {product_id} not found")
        if not product.is_active:
            raise InactiveProductError(f"Product {product_id} is inactive and cannot be sold")
        price = product.price_minor if unit_price_minor is None else unit_price_minor
        if price <= 0:
            raise ValueError("unit_price_minor must be positive")

        sellable = list(
            db.scalars(
                select(Batch)
                .where(
                    Batch.product_id == product_id,
                    Batch.expiration_date >= today,
                    Batch.quantity_on_hand > 0,
                )
                .order_by(Batch.expiration_date, Batch.received_date, Batch.id)
            )
        )
        available = sum(batch.quantity_on_hand for batch in sellable)
        if available < quantity:
            expired_on_hand = db.scalar(
                select(func.coalesce(func.sum(Batch.quantity_on_hand), 0)).where(
                    Batch.product_id == product_id, Batch.expiration_date < today
                )
            )
            raise InsufficientStockError(
                f"Not enough non-expired stock for product {product_id}: requested {quantity}, "
                f"available {available} (expired units on hand that cannot be sold: {expired_on_hand})"
            )

        movements: list[tuple[StockMovement, Batch]] = []
        remaining = quantity
        for batch in sellable:
            if remaining == 0:
                break
            take = min(remaining, batch.quantity_on_hand)
            _take_from_batch(db, batch, take, sellable_on=today)
            movement = _new_movement(batch, SALE, take, today, unit_price_minor=price)
            db.add(movement)
            movements.append((movement, batch))
            remaining -= take
        db.flush()
        db.commit()
    except Exception:
        db.rollback()
        raise

    views = [_to_view(movement, product, batch) for movement, batch in movements]
    return SaleResult(
        product_id=product_id,
        quantity=quantity,
        unit_price_minor=price,
        revenue_minor=sum(view.revenue_minor for view in views),
        cost_minor=sum(view.cost_minor for view in views),
        movements=views,
    )


def record_write_off(
    db: Session,
    batch_id: int,
    quantity: int | None = None,
    reason: str | None = DEFAULT_WRITE_OFF_REASON,
    today: date | None = None,
    product_id: int | None = None,
) -> MovementView:
    """Write off units of one batch (default: everything on hand).

    The reason "expired" is only accepted for a batch that is actually expired
    (`expiration_date < today`); other reasons (e.g. "damaged") work for any batch.
    With `product_id`, the batch must belong to that product (NotFoundError otherwise),
    so a product page can never write off another product's batch.
    """
    today = _resolve_today(today)
    try:
        batch = db.scalar(select(Batch).options(joinedload(Batch.product)).where(Batch.id == batch_id))
        if batch is None or (product_id is not None and batch.product_id != product_id):
            raise NotFoundError(f"Batch {batch_id} not found" + (f" for product {product_id}" if product_id else ""))
        if quantity is None:
            quantity = batch.quantity_on_hand
            if quantity == 0:
                raise InsufficientStockError(f"Batch {batch_id} has no stock on hand to write off")
        if quantity <= 0:
            raise ValueError("quantity must be positive")
        if quantity > batch.quantity_on_hand:
            raise InsufficientStockError(
                f"Cannot write off {quantity} unit(s) from batch {batch_id}: "
                f"only {batch.quantity_on_hand} on hand"
            )
        if reason is not None and reason.casefold() == DEFAULT_WRITE_OFF_REASON and batch.expiration_date >= today:
            raise BatchNotExpiredError(
                f"Batch {batch_id} is not expired yet (sellable through {batch.expiration_date.isoformat()}); "
                "give another reason, for example 'damaged'"
            )

        _take_from_batch(db, batch, quantity)
        movement = _new_movement(batch, WRITE_OFF, quantity, today, reason=reason)
        db.add(movement)
        db.flush()
        db.commit()
    except Exception:
        db.rollback()
        raise
    return _to_view(movement, batch.product, batch)


def write_off_all_expired(
    db: Session, today: date | None = None, product_id: int | None = None
) -> ExpiredWriteOffResult:
    """Write off the whole remaining stock of every expired batch in one transaction.

    With `product_id`, only that product's expired batches are written off (a product that
    does not exist or has nothing expired simply yields an empty result).
    """
    today = _resolve_today(today)
    try:
        query = (
            select(Batch)
            .options(joinedload(Batch.product))
            .where(Batch.expiration_date < today, Batch.quantity_on_hand > 0)
            .order_by(Batch.expiration_date, Batch.received_date, Batch.id)
        )
        if product_id is not None:
            query = query.where(Batch.product_id == product_id)
        expired = list(db.scalars(query))
        movements: list[tuple[StockMovement, Batch]] = []
        for batch in expired:
            quantity = batch.quantity_on_hand
            _take_from_batch(db, batch, quantity)
            movement = _new_movement(batch, WRITE_OFF, quantity, today, reason=DEFAULT_WRITE_OFF_REASON)
            db.add(movement)
            movements.append((movement, batch))
        db.flush()
        db.commit()
    except Exception:
        db.rollback()
        raise

    views = [_to_view(movement, batch.product, batch) for movement, batch in movements]
    return ExpiredWriteOffResult(
        batches_count=len(views),
        units_count=sum(view.quantity for view in views),
        loss_minor=sum(view.cost_minor for view in views),
        movements=views,
    )


def list_movements(
    db: Session,
    *,
    product_id: int | None = None,
    movement_type: MovementType | None = None,
    batch_id: int | None = None,
    limit: int | None = None,
    offset: int = 0,
) -> list[MovementView]:
    """Movement history, newest first. Filters combine with AND."""
    query = (
        select(StockMovement)
        .options(joinedload(StockMovement.product), joinedload(StockMovement.batch))
        .order_by(StockMovement.created_at.desc(), StockMovement.id.desc())
    )
    if product_id is not None:
        query = query.where(StockMovement.product_id == product_id)
    if movement_type is not None:
        query = query.where(StockMovement.movement_type == movement_type)
    if batch_id is not None:
        query = query.where(StockMovement.batch_id == batch_id)
    if limit is not None:
        query = query.limit(limit)
    return [
        _to_view(movement, movement.product, movement.batch) for movement in db.scalars(query.offset(offset))
    ]


def sellable_quantity(db: Session, product_id: int, today: date | None = None) -> int:
    """Units of a product that can still be sold today (non-expired batches only)."""
    today = _resolve_today(today)
    return db.scalar(
        select(func.coalesce(func.sum(Batch.quantity_on_hand), 0)).where(
            Batch.product_id == product_id, Batch.expiration_date >= today
        )
    )


def count_expired_in_stock(db: Session, today: date | None = None) -> int:
    """Number of expired batches that still have stock (what the bulk write-off would touch)."""
    today = _resolve_today(today)
    return db.scalar(
        select(func.count(Batch.id)).where(Batch.expiration_date < today, Batch.quantity_on_hand > 0)
    ) or 0
