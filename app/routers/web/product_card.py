"""Unified product card: details, FEFO batches, price/expiry assistant and quick actions.

All POSTs redirect back to the card on success (Post/Redirect/Get); on failure the card is
shown again with the form's errors and the service's status code.
"""

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Form, Path, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.dependencies import get_db, get_today
from app.exceptions import (
    BatchNotExpiredError,
    DomainError,
    InactiveProductError,
    InsufficientStockError,
    NoPriceChangeSuggestedError,
    NotFoundError,
    PriceBelowCostError,
    SuggestionChangedError,
)
from app.routers.web.movement_forms import WRITE_OFF_REASONS, SaleForm, WriteOffForm
from app.routers.web.price_forms import PriceForm
from app.schemas.catalog import MAX_DB_ID
from app.services import catalog as catalog_service
from app.services import inventory as inventory_service
from app.services import movements as movement_service
from app.services import pricing as pricing_service
from app.services.money import format_minor
from app.services.pricing import RISK_LABELS, format_bp
from app.templating import templates

router = APIRouter(prefix="/products")

ProductPathId = Annotated[int, Path(ge=1, le=MAX_DB_ID)]

RECENT_MOVEMENTS_LIMIT = 10
SUCCESS_MESSAGES = {
    "price_applied": "Рекомендованная цена применена.",
    "price_updated": "Цена обновлена.",
    "sale": "Продажа проведена.",
    "write_off": "Списание проведено.",
}


def _render_not_found(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(
        request, "products/not_found.html", {"active_page": "products"}, status_code=404
    )


def _render_card(
    request: Request,
    db: Session,
    today: date,
    product_id: int,
    *,
    show_all_batches: bool = False,
    price_form: PriceForm | None = None,
    price_errors: dict[str, str] | None = None,
    assistant_error: str | None = None,
    sale_form: SaleForm | None = None,
    sale_errors: dict[str, str] | None = None,
    write_off_form: WriteOffForm | None = None,
    write_off_errors: dict[str, str] | None = None,
    success_message: str | None = None,
    status_code: int = status.HTTP_200_OK,
) -> HTMLResponse:
    try:
        product = catalog_service.get_product(db, product_id)
    except NotFoundError:
        return _render_not_found(request)
    suggestion = pricing_service.suggest_price(db, product_id, today)
    context = {
        "active_page": "products",
        "today": today,
        "product": product,
        "s": suggestion,
        "risk": suggestion.risk,
        "risk_labels": RISK_LABELS,
        "batches": inventory_service.list_batches(
            db, today, product_id=product_id, in_stock_only=not show_all_batches
        ),
        "show_all_batches": show_all_batches,
        "movements": movement_service.list_movements(db, product_id=product_id, limit=RECENT_MOVEMENTS_LIMIT),
        "price_form": price_form or PriceForm(),
        "price_errors": price_errors or {},
        "assistant_error": assistant_error,
        "sale_form": sale_form or SaleForm(product_id=str(product_id)),
        "sale_errors": sale_errors or {},
        "write_off_form": write_off_form or WriteOffForm(),
        "write_off_errors": write_off_errors or {},
        "reasons": WRITE_OFF_REASONS,
        "success_message": success_message,
        "format_price": format_minor,
        "format_bp": format_bp,
    }
    return templates.TemplateResponse(request, "products/card.html", context, status_code=status_code)


def _redirect_to_card(request: Request, product_id: int, message: str) -> RedirectResponse:
    url = request.url_for("product_card", product_id=product_id).include_query_params(msg=message)
    return RedirectResponse(url, status_code=status.HTTP_303_SEE_OTHER)


def _ensure_product(db: Session, product_id: int) -> bool:
    try:
        catalog_service.get_product(db, product_id)
    except NotFoundError:
        return False
    return True


@router.get("/lookup", name="product_lookup")
def product_lookup(request: Request, code: str = "", db: Session = Depends(get_db)) -> RedirectResponse:
    """Scanner / quick search: an exact barcode or SKU opens the card, anything else the list search."""
    product = catalog_service.find_product_by_code(db, code[:200])
    if product is not None:
        url = request.url_for("product_card", product_id=product.id)
    else:
        url = request.url_for("product_list").include_query_params(q=code[:200], status_filter="all")
    return RedirectResponse(url, status_code=status.HTTP_303_SEE_OTHER)


@router.get("/{product_id}", response_class=HTMLResponse, name="product_card")
def product_card(
    request: Request,
    product_id: ProductPathId,
    msg: str = "",
    batches: str = "",
    db: Session = Depends(get_db),
    today: date = Depends(get_today),
) -> HTMLResponse:
    return _render_card(
        request,
        db,
        today,
        product_id,
        show_all_batches=batches == "all",
        success_message=SUCCESS_MESSAGES.get(msg),
    )


@router.post("/{product_id}/price/apply", response_class=HTMLResponse, name="product_apply_price")
def product_apply_price(
    request: Request,
    product_id: ProductPathId,
    suggested_price: Annotated[str, Form()] = "",
    db: Session = Depends(get_db),
    today: date = Depends(get_today),
):
    if not _ensure_product(db, product_id):
        return _render_not_found(request)
    compact = suggested_price.strip()
    if not (compact.isascii() and compact.isdigit() and 0 < len(compact) <= 12):
        return _render_card(
            request, db, today, product_id,
            assistant_error="Рекомендация не применена: неверные данные формы.", status_code=422,
        )
    try:
        pricing_service.apply_suggested_price(db, product_id, int(compact), today)
    except SuggestionChangedError as exc:
        return _render_card(
            request, db, today, product_id,
            assistant_error="Рекомендация изменилась, пока страница была открыта. Проверьте новую цену и примените ещё раз.",
            status_code=exc.status_code,
        )
    except NoPriceChangeSuggestedError as exc:
        return _render_card(
            request, db, today, product_id,
            assistant_error="Сейчас менять цену не рекомендуется — применять нечего.",
            status_code=exc.status_code,
        )
    return _redirect_to_card(request, product_id, "price_applied")


@router.post("/{product_id}/price", response_class=HTMLResponse, name="product_set_price")
def product_set_price(
    request: Request,
    product_id: ProductPathId,
    price: Annotated[str, Form()] = "",
    allow_below_cost: Annotated[bool, Form()] = False,
    db: Session = Depends(get_db),
    today: date = Depends(get_today),
):
    if not _ensure_product(db, product_id):
        return _render_not_found(request)
    form = PriceForm(price, allow_below_cost)
    data, errors = form.validate()
    if data is None:
        return _render_card(request, db, today, product_id, price_form=form, price_errors=errors, status_code=422)
    try:
        pricing_service.set_price(db, product_id, data.price_minor, today, allow_below_cost=data.allow_below_cost)
    except PriceBelowCostError as exc:
        cost = pricing_service.suggest_price(db, product_id, today).unit_cost_minor or 0
        errors = {
            "price": f"Цена ниже себестоимости ближайшей партии ({format_minor(cost)} ₸). "
            "Если это осознанно, отметьте «Разрешить цену ниже себестоимости»."
        }
        return _render_card(
            request, db, today, product_id, price_form=form, price_errors=errors, status_code=exc.status_code
        )
    return _redirect_to_card(request, product_id, "price_updated")


@router.post("/{product_id}/sale", response_class=HTMLResponse, name="product_sale")
def product_sale(
    request: Request,
    product_id: ProductPathId,
    quantity: Annotated[str, Form()] = "",
    unit_price: Annotated[str, Form()] = "",
    db: Session = Depends(get_db),
    today: date = Depends(get_today),
):
    if not _ensure_product(db, product_id):
        return _render_not_found(request)
    form = SaleForm(str(product_id), quantity, unit_price)
    data, errors = form.validate()
    status_code = 422
    if data is not None:
        try:
            movement_service.record_sale(
                db, product_id, data.quantity, unit_price_minor=data.unit_price_minor, today=today
            )
        except InactiveProductError as exc:
            errors, status_code = {"quantity": "Товар неактивен: его нельзя продать."}, exc.status_code
        except InsufficientStockError as exc:
            available = movement_service.sellable_quantity(db, product_id, today)
            errors = {
                "quantity": f"Недостаточно товара с действующим сроком годности: можно продать {available} шт. "
                "Просроченные партии не продаются."
            }
            status_code = exc.status_code
        else:
            return _redirect_to_card(request, product_id, "sale")
    return _render_card(
        request, db, today, product_id, sale_form=form, sale_errors=errors, status_code=status_code
    )


@router.post("/{product_id}/write-off", response_class=HTMLResponse, name="product_write_off")
def product_write_off(
    request: Request,
    product_id: ProductPathId,
    batch_id: Annotated[str, Form()] = "",
    quantity: Annotated[str, Form()] = "",
    reason: Annotated[str, Form()] = "",
    db: Session = Depends(get_db),
    today: date = Depends(get_today),
):
    if not _ensure_product(db, product_id):
        return _render_not_found(request)
    form = WriteOffForm(batch_id, quantity, reason)
    data, errors = form.validate()
    status_code = 422
    if data is not None:
        try:
            movement_service.record_write_off(
                db, data.batch_id, quantity=data.quantity, reason=data.reason, today=today, product_id=product_id
            )
        except NotFoundError as exc:
            errors, status_code = {"batch_id": "Партия этого товара не найдена."}, exc.status_code
        except InsufficientStockError as exc:
            errors = {"quantity": "Нельзя списать больше, чем осталось в партии."}
            status_code = exc.status_code
        except BatchNotExpiredError as exc:
            errors = {"reason": "Партия ещё не просрочена — выберите другую причину."}
            status_code = exc.status_code
        except DomainError as exc:
            errors, status_code = {"batch_id": "Списание не выполнено."}, exc.status_code
        else:
            return _redirect_to_card(request, product_id, "write_off")
    return _render_card(
        request, db, today, product_id, write_off_form=form, write_off_errors=errors, status_code=status_code
    )
