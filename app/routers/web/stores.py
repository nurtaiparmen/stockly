"""Store switcher, store profiles and store sign-in. Successful POSTs redirect (Post/Redirect/Get).

Only the owner sees this section. A store sign-in gets a 403 page: it may not list, create or switch to
other stores (switching to its own store is a harmless no-op redirect).
"""

from dataclasses import dataclass
from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.auth import request_principal
from app.dependencies import STORE_COOKIE_NAME, get_db, parse_store_id
from app.errors import render_error_page
from app.exceptions import DuplicateStoreError, DuplicateStoreLoginError, StoreNotFoundError
from app.models import Store
from app.models.stores import (
    STORE_ADDRESS_MAX_LENGTH,
    STORE_LOGIN_MAX_LENGTH,
    STORE_LOGIN_MIN_LENGTH,
    STORE_NAME_MAX_LENGTH,
)
from app.schemas.stores import STORE_PASSWORD_MAX_LENGTH, STORE_PASSWORD_MIN_LENGTH, StoreCreate, StoreCredentials
from app.schemas.text import field_error_message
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
CREDENTIAL_FIELD_MESSAGES = {
    "login": (
        f"Логин: от {STORE_LOGIN_MIN_LENGTH} до {STORE_LOGIN_MAX_LENGTH} символов — буквы, цифры, точка, "
        "дефис или подчёркивание, без пробелов."
    ),
    "password": f"Пароль: от {STORE_PASSWORD_MIN_LENGTH} до {STORE_PASSWORD_MAX_LENGTH} символов.",
}
DUPLICATE_LOGIN_MESSAGE = "Этот логин уже занят другим магазином."
FORBIDDEN_MESSAGE = "Вы вошли как магазин. Другие магазины доступны только владельцу."
PAGE_MESSAGES = {
    "credentials_saved": "Вход для магазина сохранён. Устройства, вошедшие со старым паролем, вышли из него.",
    "credentials_removed": "Вход для магазина отключён. Все его устройства вышли из него.",
}


@dataclass
class StoreForm:
    """Values exactly as typed, so a rejected form can be shown again unchanged."""

    name: str = ""
    address: str = ""

    def validate(self) -> tuple[StoreCreate | None, dict[str, str]]:
        try:
            return StoreCreate(name=self.name, address=self.address), {}
        except ValidationError as exc:
            errors: dict[str, str] = {}
            for error in exc.errors():
                field = str(error["loc"][0])
                errors.setdefault(field, field_error_message(error, FIELD_MESSAGES[field]))
            return None, errors


@dataclass
class CredentialsForm:
    """Login as typed (the password is never shown again) and which store's form it belongs to."""

    store_id: int | None = None
    login: str = ""
    errors: dict[str, str] | None = None
    error_message: str = ""

    def validate(self, password: str) -> StoreCredentials | None:
        try:
            return StoreCredentials(login=self.login, password=password)
        except ValidationError as exc:
            fields = {str(error["loc"][0]) for error in exc.errors()}
            self.errors = {field: CREDENTIAL_FIELD_MESSAGES[field] for field in fields}
            return None


def _is_owner(request: Request) -> bool:
    return request_principal(request).is_owner


def _forbidden(request: Request) -> HTMLResponse:
    """403 page for a store sign-in. Lists nothing: the header shows only the signed-in store."""
    return render_error_page(request, status.HTTP_403_FORBIDDEN, FORBIDDEN_MESSAGE)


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
    credentials: CredentialsForm | None = None,
    message: str = "",
) -> HTMLResponse:
    context = {
        "active_page": "stores",
        "stores": stores_service.list_stores(db),
        "form": form,
        "errors": errors or {},
        "error_message": error_message,
        "credentials": credentials or CredentialsForm(),
        "message": message,
    }
    return templates.TemplateResponse(request, "stores/list.html", context, status_code=status_code)


@router.get("", response_class=HTMLResponse, name="store_list")
def store_list(request: Request, msg: str | None = None, db: Session = Depends(get_db)) -> HTMLResponse:
    if not _is_owner(request):
        return _forbidden(request)
    return _render_page(request, db, StoreForm(), message=PAGE_MESSAGES.get(msg or "", ""))


@router.post("", response_class=HTMLResponse, name="store_create")
def store_create(
    request: Request,
    name: Annotated[str, Form()] = "",
    address: Annotated[str, Form()] = "",
    db: Session = Depends(get_db),
) -> Response:
    """Create a store profile and switch to it, so the next product goes straight into it."""
    if not _is_owner(request):
        return _forbidden(request)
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
    principal = request_principal(request)
    if not principal.is_owner:
        if parsed != principal.store_id:
            return _forbidden(request)  # another store, or one that does not exist: the same answer
        return RedirectResponse(safe_return_path(next), status_code=status.HTTP_303_SEE_OTHER)
    store = stores_service.find_store(db, parsed) if parsed is not None else None
    if store is None:
        return _render_page(
            request, db, StoreForm(), error_message=UNKNOWN_STORE_MESSAGE, status_code=status.HTTP_404_NOT_FOUND
        )
    response = RedirectResponse(safe_return_path(next), status_code=status.HTTP_303_SEE_OTHER)
    remember_store(response, request, store)
    return response


@router.post("/{store_id}/credentials", response_class=HTMLResponse, name="store_credentials_set")
def store_credentials_set(
    request: Request,
    store_id: int,
    login: Annotated[str, Form()] = "",
    password: Annotated[str, Form()] = "",
    db: Session = Depends(get_db),
) -> Response:
    """Set or replace the login and password a store signs in with (owner only)."""
    if not _is_owner(request):
        return _forbidden(request)
    form = CredentialsForm(store_id=store_id, login=login)
    data = form.validate(password)
    if data is None:
        return _render_page(request, db, StoreForm(), credentials=form, status_code=422)
    try:
        stores_service.set_store_credentials(db, store_id, data)
    except StoreNotFoundError:
        return _render_page(
            request, db, StoreForm(), error_message=UNKNOWN_STORE_MESSAGE, status_code=status.HTTP_404_NOT_FOUND
        )
    except DuplicateStoreLoginError:
        form.errors = {"login": DUPLICATE_LOGIN_MESSAGE}
        return _render_page(request, db, StoreForm(), credentials=form, status_code=status.HTTP_409_CONFLICT)
    return RedirectResponse(
        request.url_for("store_list").include_query_params(msg="credentials_saved"),
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/{store_id}/credentials/delete", response_class=HTMLResponse, name="store_credentials_delete")
def store_credentials_delete(request: Request, store_id: int, db: Session = Depends(get_db)) -> Response:
    """Turn store sign-in off (owner only): its devices are signed out at their next request."""
    if not _is_owner(request):
        return _forbidden(request)
    try:
        stores_service.clear_store_credentials(db, store_id)
    except StoreNotFoundError:
        return _render_page(
            request, db, StoreForm(), error_message=UNKNOWN_STORE_MESSAGE, status_code=status.HTTP_404_NOT_FOUND
        )
    return RedirectResponse(
        request.url_for("store_list").include_query_params(msg="credentials_removed"),
        status_code=status.HTTP_303_SEE_OTHER,
    )
