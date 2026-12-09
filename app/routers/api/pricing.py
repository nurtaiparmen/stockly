from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Path
from sqlalchemy.orm import Session

from app.dependencies import get_db, get_today
from app.models import Product
from app.schemas.catalog import MAX_DB_ID, ProductRead
from app.schemas.pricing import PriceUpdate, PricingRead, SuggestedPriceApply
from app.services import pricing as pricing_service
from app.services.pricing import PricingSuggestion

router = APIRouter(prefix="/products", tags=["pricing"])

ProductPathId = Annotated[int, Path(ge=1, le=MAX_DB_ID)]


@router.get("/{product_id}/pricing", response_model=PricingRead)
def get_pricing(
    product_id: ProductPathId, db: Session = Depends(get_db), today: date = Depends(get_today)
) -> PricingSuggestion:
    return pricing_service.suggest_price(db, product_id, today)


@router.post("/{product_id}/price", response_model=ProductRead)
def set_price(
    product_id: ProductPathId,
    data: PriceUpdate,
    db: Session = Depends(get_db),
    today: date = Depends(get_today),
) -> Product:
    return pricing_service.set_price(
        db, product_id, data.price_minor, today, allow_below_cost=data.allow_below_cost
    )


@router.post("/{product_id}/pricing/apply", response_model=ProductRead)
def apply_suggested_price(
    product_id: ProductPathId,
    data: SuggestedPriceApply,
    db: Session = Depends(get_db),
    today: date = Depends(get_today),
) -> Product:
    return pricing_service.apply_suggested_price(db, product_id, data.suggested_price_minor, today)
