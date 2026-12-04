"""Pydantic schemas for categories and products. Prices are integers in tiyn."""

from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from app.models.catalog import MAX_DISCOUNT_CAP_PERCENT

MAX_PRICE_MINOR = 100_000_000_000  # 1 billion KZT
MAX_DB_ID = 2**63 - 1


def _clean_text(value: str) -> str:
    """Trim and collapse whitespace; reject blank strings."""
    cleaned = " ".join(value.split())
    if not cleaned:
        raise ValueError("must not be blank")
    return cleaned


def _clean_sku(value: str) -> str:
    cleaned = value.strip().upper()
    if not cleaned:
        raise ValueError("must not be blank")
    if any(char.isspace() for char in cleaned):
        raise ValueError("must not contain spaces")
    return cleaned


CategoryName = Annotated[str, Field(max_length=100), AfterValidator(_clean_text)]
ProductName = Annotated[str, Field(max_length=200), AfterValidator(_clean_text)]
Sku = Annotated[str, Field(max_length=64), AfterValidator(_clean_sku)]
DiscountCap = Annotated[int, Field(strict=True, ge=0, le=MAX_DISCOUNT_CAP_PERCENT)]
PriceMinor = Annotated[int, Field(strict=True, gt=0, le=MAX_PRICE_MINOR)]
CategoryId = Annotated[int, Field(strict=True, ge=1, le=MAX_DB_ID)]
ProductStatus = Literal["active", "inactive", "all"]


class _InputModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _PatchModel(_InputModel):
    """Partial update: omitted fields stay unchanged, explicit nulls are rejected."""

    @model_validator(mode="after")
    def _reject_nulls(self) -> "_PatchModel":
        nulls = sorted(name for name in self.model_fields_set if getattr(self, name) is None)
        if nulls:
            raise ValueError(f"fields cannot be null: {', '.join(nulls)}")
        return self


class CategoryCreate(_InputModel):
    name: CategoryName
    max_discount_percent: DiscountCap


class CategoryUpdate(_PatchModel):
    name: CategoryName | None = None
    max_discount_percent: DiscountCap | None = None


class CategoryRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    max_discount_percent: int


class ProductCreate(_InputModel):
    sku: Sku
    name: ProductName
    category_id: CategoryId
    price_minor: PriceMinor


class ProductUpdate(_PatchModel):
    sku: Sku | None = None
    name: ProductName | None = None
    category_id: CategoryId | None = None
    price_minor: PriceMinor | None = None
    is_active: Annotated[bool, Field(strict=True)] | None = None


class ProductRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    sku: str
    name: str
    category_id: int
    price_minor: int
    is_active: bool
