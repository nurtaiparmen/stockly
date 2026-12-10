from fastapi import APIRouter, Depends, status
from sqlalchemy.orm import Session

from app.dependencies import get_current_store, get_db
from app.models import Store
from app.schemas.stores import StoreCreate, StoreRead
from app.services import stores as stores_service

router = APIRouter(prefix="/stores", tags=["stores"])


@router.get("", response_model=list[StoreRead])
def list_stores(db: Session = Depends(get_db)) -> list[Store]:
    return stores_service.list_stores(db)


@router.post("", response_model=StoreRead, status_code=status.HTTP_201_CREATED)
def create_store(data: StoreCreate, db: Session = Depends(get_db)) -> Store:
    return stores_service.create_store(db, data)


@router.get("/current", response_model=StoreRead)
def current_store(store: Store = Depends(get_current_store)) -> Store:
    """The store this request works in (X-Store-Id header, else the cookie, else the default)."""
    return store
