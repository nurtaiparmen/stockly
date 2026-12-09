from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, Response, status
from sqlalchemy.orm import Session

from app.dependencies import get_db
from app.models import Product
from app.schemas.catalog import MAX_DB_ID, ProductCreate, ProductRead, ProductStatus, ProductUpdate
from app.services import catalog as catalog_service

router = APIRouter(prefix="/products", tags=["products"])

ProductPathId = Annotated[int, Path(ge=1, le=MAX_DB_ID)]


@router.post("", response_model=ProductRead, status_code=status.HTTP_201_CREATED)
def create_product(data: ProductCreate, db: Session = Depends(get_db)) -> Product:
    return catalog_service.create_product(db, data)


@router.get("", response_model=list[ProductRead])
def list_products(
    q: Annotated[str | None, Query(max_length=200)] = None,
    category_id: Annotated[int | None, Query(ge=1, le=MAX_DB_ID)] = None,
    barcode: Annotated[str | None, Query(max_length=64)] = None,
    status_filter: Annotated[ProductStatus, Query(alias="status")] = "active",
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0, le=MAX_DB_ID)] = 0,
    db: Session = Depends(get_db),
) -> list[Product]:
    return catalog_service.list_products(
        db, q=q, category_id=category_id, barcode=barcode, status=status_filter, limit=limit, offset=offset
    )


@router.get("/{product_id}", response_model=ProductRead)
def get_product(product_id: ProductPathId, db: Session = Depends(get_db)) -> Product:
    return catalog_service.get_product(db, product_id)


@router.patch("/{product_id}", response_model=ProductRead)
def update_product(
    product_id: ProductPathId, data: ProductUpdate, db: Session = Depends(get_db)
) -> Product:
    return catalog_service.update_product(db, product_id, data)


@router.delete("/{product_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_product(product_id: ProductPathId, db: Session = Depends(get_db)) -> Response:
    catalog_service.deactivate_product(db, product_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
