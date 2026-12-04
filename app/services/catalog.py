"""Catalog business logic: categories and products."""

from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from app.exceptions import (
    ConflictError,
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


def _commit(db: Session, duplicate_error: ConflictError) -> None:
    """Commit; turn a lost uniqueness race into the same error as the pre-check."""
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        if "UNIQUE constraint failed" in str(exc.orig):
            raise duplicate_error from exc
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
    if q and q.strip():
        query = query.where(Category.name_key.contains(q.strip().casefold(), autoescape=True))
    return list(db.scalars(query))


def create_category(db: Session, data: CategoryCreate) -> Category:
    _ensure_category_name_free(db, data.name)
    category = Category(**data.model_dump())
    db.add(category)
    _commit(db, _duplicate_category(data.name))
    return category


def update_category(db: Session, category_id: int, data: CategoryUpdate) -> Category:
    category = get_category(db, category_id)
    changes = data.model_dump(exclude_unset=True)
    if "name" in changes:
        _ensure_category_name_free(db, changes["name"], exclude_id=category.id)
    for field, value in changes.items():
        setattr(category, field, value)
    _commit(db, _duplicate_category(category.name))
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
    status: ProductStatus = "active",
    limit: int | None = None,
    offset: int = 0,
) -> list[Product]:
    query = select(Product).options(joinedload(Product.category)).order_by(Product.name_key, Product.id)
    if status != "all":
        query = query.where(Product.is_active.is_(status == "active"))
    if category_id is not None:
        query = query.where(Product.category_id == category_id)
    if q and q.strip():
        term = q.strip()
        query = query.where(
            or_(
                Product.name_key.contains(term.casefold(), autoescape=True),
                Product.sku.contains(term.upper(), autoescape=True),
            )
        )
    if limit is not None:
        query = query.limit(limit)
    return list(db.scalars(query.offset(offset)))


def create_product(db: Session, data: ProductCreate) -> Product:
    _ensure_sku_free(db, data.sku)
    _ensure_category_exists(db, data.category_id)
    product = Product(**data.model_dump())
    db.add(product)
    _commit(db, _duplicate_sku(data.sku))
    return product


def update_product(db: Session, product_id: int, data: ProductUpdate) -> Product:
    product = get_product(db, product_id)
    changes = data.model_dump(exclude_unset=True)
    if "sku" in changes:
        _ensure_sku_free(db, changes["sku"], exclude_id=product.id)
    if "category_id" in changes:
        _ensure_category_exists(db, changes["category_id"])
    for field, value in changes.items():
        setattr(product, field, value)
    _commit(db, _duplicate_sku(product.sku))
    return product


def deactivate_product(db: Session, product_id: int) -> None:
    """Soft delete. Repeating it is harmless."""
    product = get_product(db, product_id)
    product.is_active = False
    db.commit()
