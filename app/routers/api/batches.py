from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, status
from sqlalchemy.orm import Session

from app.dependencies import get_db, get_today
from app.schemas.catalog import MAX_DB_ID
from app.schemas.inventory import BatchCreate, BatchRead, ExpiryStatus
from app.services import inventory as inventory_service
from app.services.inventory import BatchView

router = APIRouter(prefix="/batches", tags=["batches"])

BatchPathId = Annotated[int, Path(ge=1, le=MAX_DB_ID)]


@router.post("", response_model=BatchRead, status_code=status.HTTP_201_CREATED)
def receive_batch(
    data: BatchCreate, db: Session = Depends(get_db), today: date = Depends(get_today)
) -> BatchView:
    return inventory_service.receive_batch(db, data, today)


@router.get("", response_model=list[BatchRead])
def list_batches(
    product_id: Annotated[int | None, Query(ge=1, le=MAX_DB_ID)] = None,
    status_filter: Annotated[ExpiryStatus | None, Query(alias="status")] = None,
    alert: bool | None = None,
    expiring_within_days: Annotated[int | None, Query(ge=0, le=3650)] = None,
    in_stock_only: bool = False,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0, le=MAX_DB_ID)] = 0,
    db: Session = Depends(get_db),
    today: date = Depends(get_today),
) -> list[BatchView]:
    return inventory_service.list_batches(
        db,
        today,
        product_id=product_id,
        status=status_filter,
        alert=alert,
        expiring_within_days=expiring_within_days,
        in_stock_only=in_stock_only,
        limit=limit,
        offset=offset,
    )


@router.get("/{batch_id}", response_model=BatchRead)
def get_batch(
    batch_id: BatchPathId, db: Session = Depends(get_db), today: date = Depends(get_today)
) -> BatchView:
    return inventory_service.get_batch(db, batch_id, today)
