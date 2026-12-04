"""Unit tests for the catalog service, schemas and money helpers."""

import pytest
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.exceptions import (
    DuplicateCategoryNameError,
    DuplicateSkuError,
    NotFoundError,
    UnknownCategoryError,
)
from app.schemas.catalog import CategoryCreate, CategoryUpdate, ProductCreate, ProductUpdate
from app.services import catalog
from app.services.money import format_minor, parse_price_to_minor


@pytest.fixture
def dairy(db_session: Session):
    return catalog.create_category(db_session, CategoryCreate(name="Молочные", max_discount_percent=50))


def _milk(category_id: int, **overrides) -> ProductCreate:
    values = {"sku": "milk-1", "name": "Молоко 1 л", "category_id": category_id, "price_minor": 45000}
    return ProductCreate(**(values | overrides))


@pytest.mark.parametrize("name", ["Молочные", "МОЛОЧНЫЕ", "  молочные  "])
def test_category_name_is_unique_ignoring_case_and_spaces(db_session: Session, dairy, name: str) -> None:
    with pytest.raises(DuplicateCategoryNameError):
        catalog.create_category(db_session, CategoryCreate(name=name, max_discount_percent=10))


def test_category_rename_rules(db_session: Session, dairy) -> None:
    bakery = catalog.create_category(db_session, CategoryCreate(name="Выпечка", max_discount_percent=70))

    with pytest.raises(DuplicateCategoryNameError):
        catalog.update_category(db_session, bakery.id, CategoryUpdate(name="молочные"))
    renamed = catalog.update_category(db_session, dairy.id, CategoryUpdate(name="МОЛОЧНЫЕ"))

    assert renamed.name == "МОЛОЧНЫЕ"
    assert renamed.max_discount_percent == 50


def test_sku_is_normalized_and_unique(db_session: Session, dairy) -> None:
    product = catalog.create_product(db_session, _milk(dairy.id, sku="  milk-1 "))

    assert product.sku == "MILK-1"
    with pytest.raises(DuplicateSkuError):
        catalog.create_product(db_session, _milk(dairy.id, sku="Milk-1"))


def test_unknown_category_is_rejected(db_session: Session) -> None:
    with pytest.raises(UnknownCategoryError):
        catalog.create_product(db_session, _milk(999))


def test_soft_delete_keeps_row_and_reserves_sku(db_session: Session, dairy) -> None:
    product = catalog.create_product(db_session, _milk(dairy.id))

    catalog.deactivate_product(db_session, product.id)
    catalog.deactivate_product(db_session, product.id)  # idempotent

    assert catalog.get_product(db_session, product.id).is_active is False
    assert catalog.list_products(db_session) == []
    assert catalog.list_products(db_session, status="inactive") == [product]
    with pytest.raises(DuplicateSkuError):
        catalog.create_product(db_session, _milk(dairy.id))

    restored = catalog.update_product(db_session, product.id, ProductUpdate(is_active=True))
    assert catalog.list_products(db_session) == [restored]


def test_failed_update_changes_nothing(db_session: Session, dairy) -> None:
    product = catalog.create_product(db_session, _milk(dairy.id))

    with pytest.raises(UnknownCategoryError):
        catalog.update_product(db_session, product.id, ProductUpdate(name="Другое", category_id=999))
    db_session.rollback()

    assert catalog.get_product(db_session, product.id).name == "Молоко 1 л"


def test_missing_records_raise_not_found(db_session: Session) -> None:
    with pytest.raises(NotFoundError):
        catalog.get_category(db_session, 1)
    with pytest.raises(NotFoundError):
        catalog.deactivate_product(db_session, 1)


def test_database_constraints_back_up_the_rules(db_session: Session, dairy) -> None:
    catalog.create_product(db_session, _milk(dairy.id))

    for statement in (
        "UPDATE categories SET max_discount_percent = 91",
        "UPDATE products SET price_minor = 0",
        "UPDATE products SET category_id = 999",
        "DELETE FROM categories",
    ):
        with pytest.raises(IntegrityError):
            db_session.execute(text(statement))
        db_session.rollback()


@pytest.mark.parametrize("percent", [-1, 91, 10.5, "10"])
def test_discount_cap_validation(percent) -> None:
    with pytest.raises(ValidationError):
        CategoryCreate(name="x", max_discount_percent=percent)


@pytest.mark.parametrize(
    ("text_value", "minor"),
    [("450", 45000), ("450,5", 45050), ("450.05", 45005), ("1 250,50", 125050), ("1 250", 125000)],
)
def test_parse_price(text_value: str, minor: int) -> None:
    assert parse_price_to_minor(text_value) == minor


@pytest.mark.parametrize("text_value", ["", "abc", "-5", "1,234", "1.2.3", "1e3"])
def test_parse_price_rejects_garbage(text_value: str) -> None:
    with pytest.raises(ValueError):
        parse_price_to_minor(text_value)


def test_format_price_round_trips() -> None:
    assert format_minor(125005) == "1 250,05"
    assert parse_price_to_minor(format_minor(125005)) == 125005
