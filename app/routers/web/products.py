"""Product pages. Successful POSTs redirect (Post/Redirect/Get)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Form, Path, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.dependencies import get_db
from app.exceptions import DuplicateBarcodeError, DuplicateSkuError, NotFoundError, UnknownCategoryError
from app.routers.web.forms import FIELD_MESSAGES, ProductForm
from app.schemas.catalog import MAX_DB_ID, ProductCreate, ProductUpdate, normalize_barcode
from app.schemas.text import strip_control_characters
from app.services import catalog as catalog_service
from app.services.money import format_minor
from app.templating import templates

router = APIRouter(prefix="/products")

ProductPathId = Annotated[int, Path(ge=1, le=MAX_DB_ID)]

SUCCESS_MESSAGES = {"created": "Товар добавлен.", "updated": "Изменения сохранены."}
DUPLICATE_SKU_MESSAGE = "Товар с таким артикулом уже есть (в том числе среди неактивных)."
DUPLICATE_BARCODE_MESSAGE = "Товар с таким штрихкодом уже есть (в том числе среди неактивных)."


def _product_form(
    sku: Annotated[str, Form()] = "",
    name: Annotated[str, Form()] = "",
    category_id: Annotated[str, Form()] = "",
    price: Annotated[str, Form()] = "",
    barcode: Annotated[str, Form()] = "",
    market_price: Annotated[str, Form()] = "",
    is_active: Annotated[bool, Form()] = False,
) -> ProductForm:
    return ProductForm(sku, name, category_id, price, barcode, market_price, is_active)


def _render_form(
    request: Request,
    db: Session,
    form: ProductForm,
    product_id: int | None = None,
    errors: dict[str, str] | None = None,
    status_code: int = status.HTTP_200_OK,
) -> HTMLResponse:
    context = {
        "active_page": "products",
        "form": form,
        "product_id": product_id,
        "errors": errors or {},
        "categories": catalog_service.list_categories(db),
    }
    return templates.TemplateResponse(request, "products/form.html", context, status_code=status_code)


def _render_not_found(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(
        request, "products/not_found.html", {"active_page": "products"}, status_code=404
    )


def _redirect_to_list(request: Request, message: str) -> RedirectResponse:
    url = request.url_for("product_list").include_query_params(msg=message)
    return RedirectResponse(url, status_code=status.HTTP_303_SEE_OTHER)


def _save(
    request: Request, db: Session, form: ProductForm, product_id: int | None
) -> HTMLResponse | RedirectResponse:
    data, errors = form.validate()
    if data is not None:
        try:
            if product_id is None:
                catalog_service.create_product(db, data)
                return _redirect_to_list(request, "created")
            changes = ProductUpdate(**data.model_dump(), is_active=form.is_active)
            catalog_service.update_product(db, product_id, changes)
            return _redirect_to_list(request, "updated")
        except DuplicateSkuError:
            errors = {"sku": DUPLICATE_SKU_MESSAGE}
            code = status.HTTP_409_CONFLICT
        except DuplicateBarcodeError:
            errors = {"barcode": DUPLICATE_BARCODE_MESSAGE}
            code = status.HTTP_409_CONFLICT
        except UnknownCategoryError:
            errors = {"category_id": FIELD_MESSAGES["category_id"]}
            code = 422
    else:
        code = 422
    return _render_form(request, db, form, product_id, errors, code)


@router.get("", response_class=HTMLResponse, name="product_list")
def product_list(
    request: Request,
    q: str = "",
    category_id: str = "",
    status_filter: str = "",
    msg: str = "",
    db: Session = Depends(get_db),
) -> HTMLResponse:
    # Filter values come from the address bar, so anything unexpected means "no filter".
    selected_category = (
        int(category_id) if category_id.isdecimal() and len(category_id) < 19 else None
    )
    selected_status = status_filter if status_filter in ("active", "inactive", "all") else "active"
    products = catalog_service.list_products(db, q=q, category_id=selected_category, status=selected_status)
    context = {
        "active_page": "products",
        "products": products,
        # A scanned (or typed) barcode nobody has: offer to add the product with it right away.
        "missing_barcode": None if products else _barcode_or_none(q),
        "categories": catalog_service.list_categories(db),
        "q": q,
        "selected_category": selected_category,
        "selected_status": selected_status,
        "success_message": SUCCESS_MESSAGES.get(msg),
        "format_price": format_minor,
    }
    return templates.TemplateResponse(request, "products/list.html", context)


def _barcode_or_none(text: str) -> str | None:
    """The barcode in `text` (spaces and control characters ignored), or None if it is not one."""
    try:
        return normalize_barcode(strip_control_characters(text[:64]))
    except ValueError:
        return None


@router.get("/new", response_class=HTMLResponse, name="product_new")
def product_new(request: Request, barcode: str = "", db: Session = Depends(get_db)) -> HTMLResponse:
    """`?barcode=` pre-fills the barcode (from "Добавить товар с этим штрихкодом" after a scan)."""
    return _render_form(request, db, ProductForm(barcode=_barcode_or_none(barcode) or ""))


@router.post("/new", response_class=HTMLResponse, name="product_create")
def product_create(
    request: Request,
    form: ProductForm = Depends(_product_form),
    db: Session = Depends(get_db),
):
    return _save(request, db, form, product_id=None)


@router.get("/{product_id}/edit", response_class=HTMLResponse, name="product_edit")
def product_edit(
    request: Request, product_id: ProductPathId, db: Session = Depends(get_db)
) -> HTMLResponse:
    try:
        product = catalog_service.get_product(db, product_id)
    except NotFoundError:
        return _render_not_found(request)
    form = ProductForm(
        sku=product.sku,
        name=product.name,
        category_id=str(product.category_id),
        price=format_minor(product.price_minor),
        barcode=product.barcode or "",
        market_price=(
            format_minor(product.market_price_minor) if product.market_price_minor is not None else ""
        ),
        is_active=product.is_active,
    )
    return _render_form(request, db, form, product_id)


@router.post("/{product_id}/edit", response_class=HTMLResponse, name="product_update")
def product_update(
    request: Request,
    product_id: ProductPathId,
    form: ProductForm = Depends(_product_form),
    db: Session = Depends(get_db),
):
    try:
        catalog_service.get_product(db, product_id)
    except NotFoundError:
        return _render_not_found(request)
    return _save(request, db, form, product_id)
