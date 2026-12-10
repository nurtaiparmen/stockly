"""One place that turns every error into an answer the client understands.

- `/api/...`: JSON, as before (`{"error": ..., "detail": ...}` for business errors, FastAPI's own
  format for validation errors and 404/405, `{"error": "internal_error"}` for an unexpected failure).
- Every other page: a Russian HTML page with a way back, never raw JSON or "Internal Server Error".

An unexpected exception still reaches the server log with its traceback (Starlette re-raises it
after the response is sent).
"""

import logging

from fastapi import FastAPI, Request, status
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.exceptions import DomainError

logger = logging.getLogger("stockly.errors")

API_PREFIX = "/api/"

# status -> (title, explanation) shown on the HTML error page
PAGE_TEXTS: dict[int, tuple[str, str]] = {
    400: ("Неверный запрос", "Сервер не понял запрос. Вернитесь назад и попробуйте ещё раз."),
    403: ("Нет доступа", "У вас нет доступа к этой странице."),
    404: ("Страница не найдена", "Такой страницы нет. Возможно, ссылка устарела или запись удалена."),
    405: (
        "Действие недоступно",
        "Эту страницу нельзя открыть напрямую. Вернитесь назад и воспользуйтесь кнопкой на странице.",
    ),
    409: ("Действие не выполнено", "Данные изменились или противоречат друг другу. Обновите страницу и попробуйте ещё раз."),
    422: (
        "Неверная ссылка или данные",
        "В адресе или в форме неверные данные (например, номер товара). Вернитесь назад и попробуйте ещё раз.",
    ),
    500: (
        "Что-то пошло не так",
        "На сервере произошла ошибка. Попробуйте ещё раз; если повторится — сообщите администратору.",
    ),
}
FALLBACK_TEXT = ("Ошибка", "Не удалось выполнить запрос. Вернитесь назад и попробуйте ещё раз.")


def is_api_request(request: Request) -> bool:
    return request.url.path.startswith(API_PREFIX)


def render_error_page(
    request: Request, status_code: int, message: str | None = None, title: str | None = None
) -> Response:
    """Russian HTML error page. If even that cannot be rendered, a plain-text Russian answer."""
    default_title, default_message = PAGE_TEXTS.get(status_code, FALLBACK_TEXT)
    context = {"title": title or default_title, "message": message or default_message, "status_code": status_code}
    try:
        from app.templating import templates  # late: templating imports the services

        return templates.TemplateResponse(request, "errors/error.html", context, status_code=status_code)
    except Exception:  # noqa: BLE001 - the error page itself must never fail
        logger.exception("Could not render the error page")
        return PlainTextResponse(f"{context['title']}. {context['message']}", status_code=status_code)


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(DomainError)
    async def handle_domain_error(request: Request, exc: DomainError) -> Response:
        if is_api_request(request):
            return JSONResponse(status_code=exc.status_code, content={"error": exc.code, "detail": exc.message})
        return render_error_page(request, exc.status_code)

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_error(request: Request, exc: StarletteHTTPException) -> Response:
        if is_api_request(request):
            return await http_exception_handler(request, exc)
        response = render_error_page(request, exc.status_code)
        for name, value in (exc.headers or {}).items():  # e.g. Allow on 405
            response.headers[name] = value
        return response

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(request: Request, exc: RequestValidationError) -> Response:
        if is_api_request(request):
            return await request_validation_exception_handler(request, exc)
        return render_error_page(request, 422)

    @app.exception_handler(Exception)
    async def handle_unexpected_error(request: Request, exc: Exception) -> Response:
        if is_api_request(request):
            return JSONResponse(
                status_code=500,
                content={"error": "internal_error", "detail": "Unexpected server error."},
            )
        return render_error_page(request, status.HTTP_500_INTERNAL_SERVER_ERROR)

