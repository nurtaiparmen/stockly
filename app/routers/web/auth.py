"""Sign-in page for the optional site password (see app/auth.py)."""

import asyncio
from typing import Annotated

from fastapi import APIRouter, Form, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from app.auth import (
    AUTH_COOKIE_NAME,
    LOGIN_PATH,
    is_authenticated,
    password_matches,
    safe_next_path,
    set_session_cookie,
)
from app.templating import templates

router = APIRouter()

WRONG_PASSWORD_MESSAGE = "Неверный пароль."
FAILED_LOGIN_DELAY_SECONDS = 1.0  # slows down guessing; tests set it to 0


def _password(request: Request) -> str:
    return request.app.state.settings.password


def _render(request: Request, next_path: str, error: str = "", status_code: int = status.HTTP_200_OK) -> HTMLResponse:
    context = {"next_path": next_path, "error": error}
    return templates.TemplateResponse(request, "auth/login.html", context, status_code=status_code)


@router.get(LOGIN_PATH, name="login")
def login_page(request: Request, next: str | None = None) -> Response:  # noqa: A002
    target = safe_next_path(next)
    password = _password(request)
    if not password or is_authenticated(password, request):
        return RedirectResponse(target, status_code=status.HTTP_303_SEE_OTHER)
    return _render(request, target)


@router.post(LOGIN_PATH)
async def login_submit(
    request: Request,
    password: Annotated[str, Form()] = "",
    next: Annotated[str, Form()] = "/",  # noqa: A002
) -> Response:
    expected = _password(request)
    target = safe_next_path(next)
    if not expected:
        return RedirectResponse(target, status_code=status.HTTP_303_SEE_OTHER)
    if not password_matches(expected, password):
        await asyncio.sleep(FAILED_LOGIN_DELAY_SECONDS)
        return _render(request, target, WRONG_PASSWORD_MESSAGE, status.HTTP_401_UNAUTHORIZED)
    response = RedirectResponse(target, status_code=status.HTTP_303_SEE_OTHER)
    set_session_cookie(response, request, expected)
    return response


@router.post("/logout", name="logout")
def logout() -> Response:
    response = RedirectResponse(LOGIN_PATH, status_code=status.HTTP_303_SEE_OTHER)
    response.delete_cookie(AUTH_COOKIE_NAME, path="/")
    return response
