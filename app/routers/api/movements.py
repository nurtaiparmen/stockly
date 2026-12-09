from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.orm import Session

from app.dependencies import get_db, get_today
from app.schemas.catalog import MAX_DB_ID
from app.schemas.movements import (
    ExpiredWriteOffSummary,
    MovementRead,
    MovementType,
    SaleCreate,
    SaleRead,
    WriteOffCreate,
)
from app.services import movements as movement_service
from app.services.movements import ExpiredWriteOffResult, MovementView, SaleResult

router = APIRouter(prefix="/movements", tags=["movements"])


@router.post("/sales", response_model=SaleRead, status_code=status.HTTP_201_CREATED)
def record_sale(
    data: SaleCreate, db: Session = Depends(get_db), today: date = Depends(get_today)
) -> SaleResult:
    return movement_service.record_sale(
        db, data.product_id, data.quantity, unit_price_minor=data.unit_price_minor, today=today
    )


@router.post("/write-offs", response_model=MovementRead, status_code=status.HTTP_201_CREATED)
def record_write_off(
    data: WriteOffCreate, db: Session = Depends(get_db), today: date = Depends(get_today)
) -> MovementView:
    return movement_service.record_write_off(
        db, data.batch_id, quantity=data.quantity, reason=data.reason, today=today
    )


@router.post("/write-offs/expired", response_model=ExpiredWriteOffSummary)
def write_off_all_expired(
    db: Session = Depends(get_db), today: date = Depends(get_today)
) -> ExpiredWriteOffResult:
    return movement_service.write_off_all_expired(db, today=today)


@router.get("", response_model=list[MovementRead])
def list_movements(
    product_id: Annotated[int | None, Query(ge=1, le=MAX_DB_ID)] = None,
    movement_type: MovementType | None = None,
    batch_id: Annotated[int | None, Query(ge=1, le=MAX_DB_ID)] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0, le=MAX_DB_ID)] = 0,
    db: Session = Depends(get_db),
) -> list[MovementView]:
    return movement_service.list_movements(
        db, product_id=product_id, movement_type=movement_type, batch_id=batch_id, limit=limit, offset=offset
    )
