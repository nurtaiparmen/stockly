"""Sign-in page for the optional site protection (see app/auth.py): the owner or one store."""

import asyncio
from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy.orm import Session

from app.auth import (
    AUTH_COOKIE_NAME,
    LOGIN_PATH,
    OWNER,
    Principal,
    authenticate,
    password_matches,
    safe_next_path,
    set_session_cookie,
)
from app.dependencies import STORE_COOKIE_NAME, get_unscoped_db
from app.services import stores as stores_service
from app.templating import templates

router = APIRouter()

WRONG_CREDENTIALS_MESSAGE = "Неверный логин или пароль."
FAILED_LOGIN_DELAY_SECONDS = 1.0  # slows down guessing; tests set it to 0


def _password(request: Request) -> str:
    return request.app.state.settings.password


def _render(
    request: Request, next_path: str, login: str = "", error: str = "", status_code: int = status.HTTP_200_OK
) -> HTMLResponse:
    context = {"next_path": next_path, "login": login, "error": error}
    response = templates.TemplateResponse(request, "auth/login.html", context, status_code=status_code)
    response.headers["Cache-Control"] = "no-store"
    return response


def _clear_session(response: Response) -> None:
    response.delete_cookie(AUTH_COOKIE_NAME, path="/")
    # The store choice of the previous person on this device must not carry over to the next sign-in.
    response.delete_cookie(STORE_COOKIE_NAME, path="/")


@router.get(LOGIN_PATH, name="login")
def login_page(request: Request, next: str | None = None) -> Response:  # noqa: A002
    target = safe_next_path(next)
    if not _password(request) or authenticate(request) is not None:
        return RedirectResponse(target, status_code=status.HTTP_303_SEE_OTHER)
    return _render(request, target)


@router.post(LOGIN_PATH)
async def login_submit(
    request: Request,
    login: Annotated[str, Form()] = "",
    password: Annotated[str, Form()] = "",
    next: Annotated[str, Form()] = "/",  # noqa: A002
    db: Session = Depends(get_unscoped_db),
) -> Response:
    """Empty login: the owner's password (STOCKLY_PASSWORD). Otherwise a store's login and password."""
    expected = _password(request)
    target = safe_next_path(next)
    if not expected:
        return RedirectResponse(target, status_code=status.HTTP_303_SEE_OTHER)

    principal: Principal | None = None
    fingerprint: str | None = None
    if not login.strip():
        if password_matches(expected, password):
            principal = OWNER
    else:
        store = await run_in_threadpool(stores_service.authenticate_store, db, login, password)
        if store is not None:
            principal, fingerprint = Principal(store.id), stores_service.credentials_fingerprint(store)

    if principal is None:
        await asyncio.sleep(FAILED_LOGIN_DELAY_SECONDS)
        # The same answer whether the login, the password or both are wrong.
        return _render(request, target, login.strip(), WRONG_CREDENTIALS_MESSAGE, status.HTTP_401_UNAUTHORIZED)

    response = RedirectResponse(target, status_code=status.HTTP_303_SEE_OTHER)
    response.delete_cookie(STORE_COOKIE_NAME, path="/")  # the previous person's store choice does not carry over
    set_session_cookie(response, request, expected, principal, fingerprint)
    return response


@router.post("/logout", name="logout")
def logout() -> Response:
    response = RedirectResponse(LOGIN_PATH, status_code=status.HTTP_303_SEE_OTHER)
    _clear_session(response)
    response.headers["Cache-Control"] = "no-store"
    return response
