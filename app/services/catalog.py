"""Catalog business logic: categories and products."""

from collections.abc import Callable

from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from app.exceptions import (
    ConflictError,
    DuplicateBarcodeError,
    DuplicateCategoryNameError,
    DuplicateSkuError,
    NotFoundError,
    UnknownCategoryError,
)
from app.models import Category, Product
from app.schemas.catalog import (
    CategoryCreate,
    CategoryUpdate,
    ProductCreate,
    ProductStatus,
    ProductUpdate,
)
from app.schemas.text import strip_control_characters


def _commit(db: Session, duplicate_error: Callable[[str], ConflictError]) -> None:
    """Commit; turn a lost uniqueness race into the same error as the pre-check.

    `duplicate_error` receives the database message to tell which unique column was hit.
    """
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        message = str(exc.orig)
        if "UNIQUE constraint failed" in message:
            raise duplicate_error(message) from exc
        raise


# --- Categories ---


def _duplicate_category(name: str) -> DuplicateCategoryNameError:
    return DuplicateCategoryNameError(f"Category '{name}' already exists")


def _ensure_category_name_free(db: Session, name: str, exclude_id: int | None = None) -> None:
    query = select(Category.id).where(Category.name_key == name.casefold())
    if exclude_id is not None:
        query = query.where(Category.id != exclude_id)
    if db.scalar(query) is not None:
        raise _duplicate_category(name)


def get_category(db: Session, category_id: int) -> Category:
    category = db.get(Category, category_id)
    if category is None:
        raise NotFoundError(f"Category {category_id} not found")
    return category


def list_categories(db: Session, q: str | None = None) -> list[Category]:
    query = select(Category).order_by(Category.name_key, Category.id)
    term = strip_control_characters(q or "").strip()  # search text is cleaned, never rejected
    if term:
        query = query.where(Category.name_key.contains(term.casefold(), autoescape=True))
    return list(db.scalars(query))


def create_category(db: Session, data: CategoryCreate) -> Category:
    _ensure_category_name_free(db, data.name)
    category = Category(**data.model_dump())
    db.add(category)
    _commit(db, lambda _message: _duplicate_category(data.name))
    return category


def update_category(db: Session, category_id: int, data: CategoryUpdate) -> Category:
    category = get_category(db, category_id)
    changes = data.model_dump(exclude_unset=True)
    if "name" in changes:
        _ensure_category_name_free(db, changes["name"], exclude_id=category.id)
    for field, value in changes.items():
        setattr(category, field, value)
    _commit(db, lambda _message: _duplicate_category(category.name))
    return category


# --- Products ---


def _duplicate_sku(sku: str) -> DuplicateSkuError:
    return DuplicateSkuError(f"Product with SKU '{sku}' already exists")


def _ensure_sku_free(db: Session, sku: str, exclude_id: int | None = None) -> None:
    # Inactive products keep their SKU, so history never becomes ambiguous.
    query = select(Product.id).where(Product.sku == sku)
    if exclude_id is not None:
        query = query.where(Product.id != exclude_id)
    if db.scalar(query) is not None:
        raise _duplicate_sku(sku)


def _duplicate_barcode(barcode: str) -> DuplicateBarcodeError:
    return DuplicateBarcodeError(f"Product with barcode '{barcode}' already exists")


def _ensure_barcode_free(db: Session, barcode: str | None, exclude_id: int | None = None) -> None:
    if barcode is None:
        return
    query = select(Product.id).where(Product.barcode == barcode)
    if exclude_id is not None:
        query = query.where(Product.id != exclude_id)
    if db.scalar(query) is not None:
        raise _duplicate_barcode(barcode)


def _product_duplicate_error(sku: str, barcode: str | None) -> Callable[[str], ConflictError]:
    def resolve(message: str) -> ConflictError:
        if barcode is not None and "products.barcode" in message:
            return _duplicate_barcode(barcode)
        return _duplicate_sku(sku)

    return resolve


def _ensure_category_exists(db: Session, category_id: int) -> None:
    if db.get(Category, category_id) is None:
        raise UnknownCategoryError(f"Category {category_id} does not exist")


def get_product(db: Session, product_id: int) -> Product:
    """Return a product, including a soft-deleted one."""
    product = db.get(Product, product_id)
    if product is None:
        raise NotFoundError(f"Product {product_id} not found")
    return product


def list_products(
    db: Session,
    *,
    q: str | None = None,
    category_id: int | None = None,
    barcode: str | None = None,
    status: ProductStatus = "active",
    limit: int | None = None,
    offset: int = 0,
) -> list[Product]:
    query = select(Product).options(joinedload(Product.category)).order_by(Product.name_key, Product.id)
    if status != "all":
        query = query.where(Product.is_active.is_(status == "active"))
    if category_id is not None:
        query = query.where(Product.category_id == category_id)
    if barcode and barcode.strip():
        # Exact match, e.g. for a scanner. Anything that is not a valid barcode matches nothing.
        compact = "".join(strip_control_characters(barcode).split())
        query = query.where(Product.barcode == compact)
    term = strip_control_characters(q or "").strip()  # PostgreSQL cannot compare text containing NUL
    if term:
        conditions = [
            Product.name_key.contains(term.casefold(), autoescape=True),
            Product.sku.contains(term.upper(), autoescape=True),
        ]
        # Barcodes are stored without spaces, so "4870 0012" must still find "48700012...".
        compact = "".join(term.split())
        if compact.isascii() and compact.isdigit():
            conditions.append(Product.barcode.contains(compact, autoescape=True))
        query = query.where(or_(*conditions))
    if limit is not None:
        query = query.limit(limit)
    return list(db.scalars(query.offset(offset)))


def find_product_by_code(db: Session, code: str) -> Product | None:
    """Exact lookup for a scanner or a typed code: barcode (spaces ignored) first, then SKU.

    Includes inactive products, so an old barcode still opens its product card.
    """
    compact = "".join(strip_control_characters(code).split())
    if not compact:
        return None
    if compact.isascii() and compact.isdigit():
        product = db.scalar(select(Product).where(Product.barcode == compact))
        if product is not None:
            return product
    return db.scalar(select(Product).where(Product.sku == compact.upper()))


def create_product(db: Session, data: ProductCreate) -> Product:
    _ensure_sku_free(db, data.sku)
    _ensure_barcode_free(db, data.barcode)
    _ensure_category_exists(db, data.category_id)
    product = Product(**data.model_dump())
    db.add(product)
    _commit(db, _product_duplicate_error(data.sku, data.barcode))
    return product


def update_product(db: Session, product_id: int, data: ProductUpdate) -> Product:
    product = get_product(db, product_id)
    changes = data.model_dump(exclude_unset=True)
    if "sku" in changes:
        _ensure_sku_free(db, changes["sku"], exclude_id=product.id)
    if "barcode" in changes:
        _ensure_barcode_free(db, changes["barcode"], exclude_id=product.id)
    if "category_id" in changes:
        _ensure_category_exists(db, changes["category_id"])
    for field, value in changes.items():
        setattr(product, field, value)
    _commit(db, _product_duplicate_error(product.sku, product.barcode))
    return product


def deactivate_product(db: Session, product_id: int) -> None:
    """Soft delete. Repeating it is harmless."""
    product = get_product(db, product_id)
    product.is_active = False
    db.commit()
