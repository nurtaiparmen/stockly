"""Sales and write-offs page: quick forms plus movement history. POSTs redirect on success (PRG)."""

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.dependencies import get_db, get_today
from app.exceptions import (
    BatchNotExpiredError,
    DomainError,
    InactiveProductError,
    InsufficientStockError,
    NotFoundError,
)
from app.routers.web.movement_forms import WRITE_OFF_REASONS, SaleForm, WriteOffForm
from app.services import catalog as catalog_service
from app.services import inventory as inventory_service
from app.services import movements as movement_service
from app.services.money import format_minor
from app.templating import templates

router = APIRouter(prefix="/movements")

HISTORY_LIMIT = 200  # the most the history ever shows
HISTORY_STEP = 50  # shown at first and added by «Показать ещё» (a phone page stays short)
MOVEMENT_TYPES = ("sale", "write_off")
SUCCESS_MESSAGES = {
    "sale": "Продажа проведена.",
    "write_off": "Списание проведено.",
    "expired_none": "Просроченных партий с остатком нет — списывать нечего.",
}


def _digits(value: str, max_length: int = 18) -> int | None:
    return int(value) if value.isascii() and value.isdigit() and len(value) <= max_length else None


def _history_size(value: str) -> int:
    """How many history rows to show: HISTORY_STEP by default, then up to HISTORY_LIMIT in steps."""
    wanted = _digits(value, max_length=6) or HISTORY_STEP
    return max(HISTORY_STEP, min(HISTORY_LIMIT, wanted))


def _render(
    request: Request,
    db: Session,
    today: date,
    *,
    sale_form: SaleForm | None = None,
    sale_errors: dict[str, str] | None = None,
    write_off_form: WriteOffForm | None = None,
    write_off_errors: dict[str, str] | None = None,
    product_id: str = "",
    movement_type: str = "",
    show: str = "",
    success_message: str | None = None,
    status_code: int = status.HTTP_200_OK,
) -> HTMLResponse:
    # Filter values come from the address bar, so anything unexpected means "no filter".
    selected_product = _digits(product_id)
    selected_type = movement_type if movement_type in MOVEMENT_TYPES else ""
    shown = _history_size(show)
    history = movement_service.list_movements(
        db,
        product_id=selected_product,
        movement_type=selected_type or None,  # type: ignore[arg-type]
        limit=shown + 1,  # one extra row tells whether «Показать ещё» has anything to show
    )
    more = len(history) > shown and shown < HISTORY_LIMIT
    context = {
        "active_page": "movements",
        "today": today,
        "movements": history[:shown],
        "more_history_url": (
            request.url_for("movement_list").include_query_params(
                **{k: v for k, v in (("product_id", product_id), ("movement_type", selected_type)) if v},
                show=min(shown + HISTORY_STEP, HISTORY_LIMIT),
            )
            if more
            else None
        ),
        "history_limit": HISTORY_LIMIT,
        "all_products": catalog_service.list_products(db, status="all"),
        "active_products": catalog_service.list_products(db, status="active"),
        "batches": inventory_service.list_batches(db, today, in_stock_only=True),
        "expired_count": movement_service.count_expired_in_stock(db, today),
        "selected_product": selected_product,
        "selected_type": selected_type,
        "sale_form": sale_form or SaleForm(),
        "sale_errors": sale_errors or {},
        "write_off_form": write_off_form or WriteOffForm(),
        "write_off_errors": write_off_errors or {},
        "reasons": WRITE_OFF_REASONS,
        "success_message": success_message,
        "format_price": format_minor,
    }
    return templates.TemplateResponse(request, "movements/list.html", context, status_code=status_code)


def _redirect(request: Request, **params: str | int) -> RedirectResponse:
    url = request.url_for("movement_list").include_query_params(**params)
    return RedirectResponse(url, status_code=status.HTTP_303_SEE_OTHER)


@router.get("", response_class=HTMLResponse, name="movement_list")
def movement_list(
    request: Request,
    product_id: str = "",
    movement_type: str = "",
    show: str = "",
    msg: str = "",
    n: str = "",
    units: str = "",
    loss: str = "",
    db: Session = Depends(get_db),
    today: date = Depends(get_today),
) -> HTMLResponse:
    message = SUCCESS_MESSAGES.get(msg)
    if msg == "expired":
        batches, units_count, loss_minor = _digits(n), _digits(units), _digits(loss)
        if None not in (batches, units_count, loss_minor):
            message = (
                f"Списана вся просрочка: партий — {batches}, единиц — {units_count}, "
                f"убыток по себестоимости — {format_minor(loss_minor)} ₸."  # type: ignore[arg-type]
            )
    return _render(
        request, db, today, product_id=product_id, movement_type=movement_type, show=show, success_message=message
    )


@router.post("/sale", response_class=HTMLResponse, name="movement_sale")
def movement_sale(
    request: Request,
    product_id: Annotated[str, Form()] = "",
    quantity: Annotated[str, Form()] = "",
    unit_price: Annotated[str, Form()] = "",
    db: Session = Depends(get_db),
    today: date = Depends(get_today),
):
    form = SaleForm(product_id, quantity, unit_price)
    data, errors = form.validate()
    status_code = 422
    if data is not None:
        try:
            movement_service.record_sale(
                db, data.product_id, data.quantity, unit_price_minor=data.unit_price_minor, today=today
            )
        except NotFoundError as exc:
            errors, status_code = {"product_id": "Товар не найден."}, exc.status_code
        except InactiveProductError as exc:
            errors, status_code = {"product_id": "Товар неактивен: его нельзя продать."}, exc.status_code
        except InsufficientStockError as exc:
            available = movement_service.sellable_quantity(db, data.product_id, today)
            errors = {
                "quantity": f"Недостаточно товара с действующим сроком годности: можно продать {available} шт. "
                "Просроченные партии не продаются."
            }
            status_code = exc.status_code
        else:
            return _redirect(request, msg="sale")
    return _render(request, db, today, sale_form=form, sale_errors=errors, status_code=status_code)


@router.post("/write-off", response_class=HTMLResponse, name="movement_write_off")
def movement_write_off(
    request: Request,
    batch_id: Annotated[str, Form()] = "",
    quantity: Annotated[str, Form()] = "",
    reason: Annotated[str, Form()] = "",
    db: Session = Depends(get_db),
    today: date = Depends(get_today),
):
    form = WriteOffForm(batch_id, quantity, reason)
    data, errors = form.validate()
    status_code = 422
    if data is not None:
        try:
            movement_service.record_write_off(
                db, data.batch_id, quantity=data.quantity, reason=data.reason, today=today
            )
        except NotFoundError as exc:
            errors, status_code = {"batch_id": "Партия не найдена."}, exc.status_code
        except InsufficientStockError as exc:
            errors = {"quantity": "Нельзя списать больше, чем осталось в партии."}
            status_code = exc.status_code
        except BatchNotExpiredError as exc:
            errors = {"reason": "Партия ещё не просрочена — выберите другую причину."}
            status_code = exc.status_code
        except DomainError as exc:
            errors, status_code = {"batch_id": "Списание не выполнено."}, exc.status_code
        else:
            return _redirect(request, msg="write_off")
    return _render(
        request, db, today, write_off_form=form, write_off_errors=errors, status_code=status_code
    )


@router.post("/write-off-expired", name="movement_write_off_expired")
def movement_write_off_expired(
    request: Request, db: Session = Depends(get_db), today: date = Depends(get_today)
) -> RedirectResponse:
    result = movement_service.write_off_all_expired(db, today=today)
    if result.batches_count == 0:
        return _redirect(request, msg="expired_none")
    return _redirect(
        request, msg="expired", n=result.batches_count, units=result.units_count, loss=result.loss_minor
    )
