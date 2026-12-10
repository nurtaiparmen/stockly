"""Dashboard page (`/`) and its quick actions. Successful POSTs redirect (Post/Redirect/Get)."""

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.dependencies import get_db, get_today
from app.schemas.catalog import MAX_DB_ID
from app.services import dashboard as dashboard_service
from app.services import movements as movement_service
from app.services.money import format_minor
from app.services.pricing import format_bp
from app.templating import templates

router = APIRouter()

ProductPathId = Annotated[int, Path(ge=1, le=MAX_DB_ID)]

SUCCESS_MESSAGES = {
    "expired_none": "Просроченных партий с остатком нет — списывать нечего.",
    "store_created": "Магазин создан и выбран: новые товары, партии, продажи и списания пойдут в него.",
}


def _digits(value: str, max_length: int = 18) -> int | None:
    return int(value) if value.isascii() and value.isdigit() and len(value) <= max_length else None


@router.get("/", response_class=HTMLResponse, name="dashboard")
def dashboard(
    request: Request,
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
                f"Просрочка списана: партий — {batches}, единиц — {units_count}, "
                f"убыток по себестоимости — {format_minor(loss_minor)} ₸."  # type: ignore[arg-type]
            )
    context = {
        "active_page": "dashboard",
        "data": dashboard_service.build_dashboard(db, today),
        "success_message": message,
        "format_price": format_minor,
        "format_bp": format_bp,
    }
    return templates.TemplateResponse(request, "index.html", context)


@router.post(
    "/dashboard/write-off-expired/{product_id}", response_class=HTMLResponse, name="dashboard_write_off_expired"
)
def dashboard_write_off_expired(
    request: Request,
    product_id: ProductPathId,
    db: Session = Depends(get_db),
    today: date = Depends(get_today),
) -> RedirectResponse:
    """Quick action: write off all expired stock of one product, then return to the dashboard."""
    result = movement_service.write_off_all_expired(db, today=today, product_id=product_id)
    url = request.url_for("dashboard")
    if result.batches_count == 0:
        url = url.include_query_params(msg="expired_none")
    else:
        url = url.include_query_params(
            msg="expired", n=result.batches_count, units=result.units_count, loss=result.loss_minor
        )
    return RedirectResponse(url, status_code=status.HTTP_303_SEE_OTHER)
