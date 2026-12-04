from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, status
from sqlalchemy.orm import Session

from app.dependencies import get_db
from app.models import Category
from app.schemas.catalog import MAX_DB_ID, CategoryCreate, CategoryRead, CategoryUpdate
from app.services import catalog as catalog_service

router = APIRouter(prefix="/categories", tags=["categories"])

CategoryPathId = Annotated[int, Path(ge=1, le=MAX_DB_ID)]


@router.post("", response_model=CategoryRead, status_code=status.HTTP_201_CREATED)
def create_category(data: CategoryCreate, db: Session = Depends(get_db)) -> Category:
    return catalog_service.create_category(db, data)


@router.get("", response_model=list[CategoryRead])
def list_categories(
    q: Annotated[str | None, Query(max_length=100)] = None,
    db: Session = Depends(get_db),
) -> list[Category]:
    return catalog_service.list_categories(db, q=q)


@router.get("/{category_id}", response_model=CategoryRead)
def get_category(category_id: CategoryPathId, db: Session = Depends(get_db)) -> Category:
    return catalog_service.get_category(db, category_id)


@router.patch("/{category_id}", response_model=CategoryRead)
def update_category(
    category_id: CategoryPathId, data: CategoryUpdate, db: Session = Depends(get_db)
) -> Category:
    return catalog_service.update_category(db, category_id, data)
