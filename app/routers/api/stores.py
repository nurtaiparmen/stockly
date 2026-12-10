from fastapi import APIRouter, Depends, Request, Response, status
from sqlalchemy.orm import Session

from app.auth import request_principal
from app.dependencies import get_current_store, get_db, require_owner
from app.models import Store
from app.schemas.stores import StoreCreate, StoreCredentials, StoreRead
from app.services import stores as stores_service

router = APIRouter(prefix="/stores", tags=["stores"])


@router.get("", response_model=list[StoreRead])
def list_stores(request: Request, db: Session = Depends(get_db)) -> list[Store]:
    """Every store for the owner; a store sign-in sees only its own store."""
    if not request_principal(request).is_owner:
        return [request.state.store]  # set by get_db from the session
    return stores_service.list_stores(db)


@router.post(
    "",
    response_model=StoreRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_owner)],
)
def create_store(data: StoreCreate, db: Session = Depends(get_db)) -> Store:
    """Owner only (403 store_forbidden for a store sign-in)."""
    return stores_service.create_store(db, data)


@router.get("/current", response_model=StoreRead)
def current_store(store: Store = Depends(get_current_store)) -> Store:
    """The store this request works in (a store sign-in: always its own; the owner: X-Store-Id header, else
    the cookie, else the default)."""
    return store


@router.put("/{store_id}/credentials", response_model=StoreRead, dependencies=[Depends(require_owner)])
def set_store_credentials(store_id: int, data: StoreCredentials, db: Session = Depends(get_db)) -> Store:
    """Set or replace the login and password the store signs in with (owner only).

    Devices signed in with the old password are signed out. 409 duplicate_store_login if another store
    already uses the login (case-insensitive).
    """
    return stores_service.set_store_credentials(db, store_id, data)


@router.delete(
    "/{store_id}/credentials",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_owner)],
)
def delete_store_credentials(store_id: int, db: Session = Depends(get_db)) -> Response:
    """Turn store sign-in off (owner only); its devices are signed out."""
    stores_service.clear_store_credentials(db, store_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
