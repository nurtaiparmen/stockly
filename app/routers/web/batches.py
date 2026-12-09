"""Batch pages. Successful POSTs redirect (Post/Redirect/Get)."""

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.dependencies import get_db, get_today
from app.exceptions import InactiveProductError, InvalidBatchDatesError, UnknownProductError
from app.routers.web.batch_forms import EXPIRATION_BEFORE_RECEIVED_MESSAGE, BatchForm
from app.services import catalog as catalog_service
from app.services import inventory as inventory_service
from app.services.money import format_minor
from app.templating import templates

router = APIRouter(prefix="/batches")

SUCCESS_MESSAGES = {"created": "Партия принята на склад."}
UNKNOWN_PRODUCT_MESSAGE = "Выберите товар."
INACTIVE_PRODUCT_MESSAGE = "Товар неактивен: сначала включите его в каталоге."

# Web filter values for the expiry select; "alert" means "red": expired or critical.
STATUS_FILTERS = ("expired", "critical", "warning", "ok")


def _batch_form(
    product_id: Annotated[str, Form()] = "",
    batch_code: Annotated[str, Form()] = "",
    received_date: Annotated[str, Form()] = "",
    expiration_date: Annotated[str, Form()] = "",
    quantity_received: Annotated[str, Form()] = "",
    quantity_on_hand: Annotated[str, Form()] = "",
    unit_cost: Annotated[str, Form()] = "",
) -> BatchForm:
    return BatchForm(
        product_id, batch_code, received_date, expiration_date, quantity_received, quantity_on_hand, unit_cost
    )


def _render_form(
    request: Request,
    db: Session,
    form: BatchForm,
    errors: dict[str, str] | None = None,
    status_code: int = status.HTTP_200_OK,
) -> HTMLResponse:
    context = {
        "active_page": "batches",
        "form": form,
        "errors": errors or {},
        "products": catalog_service.list_products(db, status="active"),
    }
    return templates.TemplateResponse(request, "batches/form.html", context, status_code=status_code)


@router.get("", response_class=HTMLResponse, name="batch_list")
def batch_list(
    request: Request,
    product_id: str = "",
    status_filter: str = "",
    within_days: str = "",
    stock: str = "in_stock",
    msg: str = "",
    db: Session = Depends(get_db),
    today: date = Depends(get_today),
) -> HTMLResponse:
    # Filter values come from the address bar, so anything unexpected means "no filter".
    selected_product = int(product_id) if product_id.isascii() and product_id.isdigit() and len(product_id) < 19 else None
    selected_status = status_filter if status_filter in (*STATUS_FILTERS, "alert") else ""
    selected_within = int(within_days) if within_days.isascii() and within_days.isdigit() and len(within_days) <= 4 else None
    selected_stock = stock if stock in ("in_stock", "all") else "in_stock"
    context = {
        "active_page": "batches",
        "batches": inventory_service.list_batches(
            db,
            today,
            product_id=selected_product,
            status=selected_status if selected_status in STATUS_FILTERS else None,
            alert=True if selected_status == "alert" else None,
            expiring_within_days=selected_within,
            in_stock_only=selected_stock == "in_stock",
        ),
        "products": catalog_service.list_products(db, status="all"),
        "selected_product": selected_product,
        "selected_status": selected_status,
        "within_days": "" if selected_within is None else str(selected_within),
        "selected_stock": selected_stock,
        "success_message": SUCCESS_MESSAGES.get(msg),
        "format_price": format_minor,
        "today": today,
    }
    return templates.TemplateResponse(request, "batches/list.html", context)


@router.get("/new", response_class=HTMLResponse, name="batch_new")
def batch_new(
    request: Request,
    product_id: str = "",
    db: Session = Depends(get_db),
    today: date = Depends(get_today),
) -> HTMLResponse:
    # `product_id` pre-selects the product (link from the product card); junk is ignored.
    selected = product_id if product_id.isascii() and product_id.isdigit() and len(product_id) < 19 else ""
    return _render_form(request, db, BatchForm(product_id=selected, received_date=today.isoformat()))


@router.post("/new", response_class=HTMLResponse, name="batch_create")
def batch_create(
    request: Request,
    form: BatchForm = Depends(_batch_form),
    db: Session = Depends(get_db),
    today: date = Depends(get_today),
):
    data, errors = form.validate()
    if data is not None:
        try:
            inventory_service.receive_batch(db, data, today)
        except UnknownProductError:
            errors = {"product_id": UNKNOWN_PRODUCT_MESSAGE}
        except InactiveProductError:
            errors = {"product_id": INACTIVE_PRODUCT_MESSAGE}
        except InvalidBatchDatesError:
            errors = {"expiration_date": EXPIRATION_BEFORE_RECEIVED_MESSAGE}
        else:
            url = request.url_for("batch_list").include_query_params(msg="created")
            return RedirectResponse(url, status_code=status.HTTP_303_SEE_OTHER)
    return _render_form(request, db, form, errors, 422)
