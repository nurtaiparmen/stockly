"""Store switcher and store profiles. Successful POSTs redirect (Post/Redirect/Get)."""

from dataclasses import dataclass
from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.dependencies import STORE_COOKIE_NAME, get_db, parse_store_id
from app.exceptions import DuplicateStoreError
from app.models import Store
from app.models.stores import STORE_ADDRESS_MAX_LENGTH, STORE_NAME_MAX_LENGTH
from app.schemas.stores import StoreCreate
from app.services import stores as stores_service
from app.templating import safe_return_path, templates

router = APIRouter(prefix="/stores")

COOKIE_MAX_AGE = 365 * 24 * 3600  # the choice is remembered on this device for a year

FIELD_MESSAGES = {
    "name": f"Введите название магазина не длиннее {STORE_NAME_MAX_LENGTH} символов.",
    "address": f"Адрес должен быть не длиннее {STORE_ADDRESS_MAX_LENGTH} символов.",
}
DUPLICATE_MESSAGE = "Магазин с таким названием и адресом уже есть."
UNKNOWN_STORE_MESSAGE = "Такого магазина нет. Выберите магазин из списка."


@dataclass
class StoreForm:
    """Values exactly as typed, so a rejected form can be shown again unchanged."""

    name: str = ""
    address: str = ""

    def validate(self) -> tuple[StoreCreate | None, dict[str, str]]:
        try:
            return StoreCreate(name=self.name, address=self.address), {}
        except ValidationError as exc:
            fields = {str(error["loc"][0]) for error in exc.errors()}
            return None, {field: FIELD_MESSAGES[field] for field in fields}


def remember_store(response: Response, request: Request, store: Store) -> None:
    """Make `store` the active store of this browser: every later request works inside it."""
    response.set_cookie(
        STORE_COOKIE_NAME,
        str(store.id),
        max_age=COOKIE_MAX_AGE,
        path="/",
        httponly=True,
        samesite="lax",
        secure=request.url.scheme == "https",
    )


def _render_page(
    request: Request,
    db: Session,
    form: StoreForm,
    errors: dict[str, str] | None = None,
    error_message: str = "",
    status_code: int = status.HTTP_200_OK,
) -> HTMLResponse:
    context = {
        "active_page": "stores",
        "stores": stores_service.list_stores(db),
        "form": form,
        "errors": errors or {},
        "error_message": error_message,
    }
    return templates.TemplateResponse(request, "stores/list.html", context, status_code=status_code)


@router.get("", response_class=HTMLResponse, name="store_list")
def store_list(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    return _render_page(request, db, StoreForm())


@router.post("", response_class=HTMLResponse, name="store_create")
def store_create(
    request: Request,
    name: Annotated[str, Form()] = "",
    address: Annotated[str, Form()] = "",
    db: Session = Depends(get_db),
) -> Response:
    """Create a store profile and switch to it, so the next product goes straight into it."""
    form = StoreForm(name, address)
    data, errors = form.validate()
    if data is None:
        return _render_page(request, db, form, errors, status_code=422)
    try:
        store = stores_service.create_store(db, data)
    except DuplicateStoreError:
        return _render_page(request, db, form, error_message=DUPLICATE_MESSAGE, status_code=status.HTTP_409_CONFLICT)
    response = RedirectResponse(
        request.url_for("dashboard").include_query_params(msg="store_created"),
        status_code=status.HTTP_303_SEE_OTHER,
    )
    remember_store(response, request, store)
    return response


@router.post("/switch", response_class=HTMLResponse, name="store_switch")
def store_switch(
    request: Request,
    store_id: Annotated[str, Form()] = "",
    next: Annotated[str, Form()] = "",
    db: Session = Depends(get_db),
) -> Response:
    """Choose the active store. Afterwards the user lands on the same list page (or the dashboard)."""
    parsed = parse_store_id(store_id)
    store = stores_service.find_store(db, parsed) if parsed is not None else None
    if store is None:
        return _render_page(
            request, db, StoreForm(), error_message=UNKNOWN_STORE_MESSAGE, status_code=status.HTTP_404_NOT_FOUND
        )
    response = RedirectResponse(safe_return_path(next), status_code=status.HTTP_303_SEE_OTHER)
    remember_store(response, request, store)
    return response
