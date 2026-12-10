"""Pydantic schemas for categories and products. Prices are integers in tiyn."""

from typing import Annotated, ClassVar, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from app.models.catalog import BARCODE_MAX_LENGTH, BARCODE_MIN_LENGTH, MAX_DISCOUNT_CAP_PERCENT
from app.schemas.text import reject_control_characters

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


def normalize_barcode(value: str | None) -> str | None:
    """Drop all whitespace; a blank value means "no barcode". Digits only, EAN-8 to GTIN-14."""
    if value is None:
        return None
    compact = "".join(value.split())
    if not compact:
        return None
    if not (compact.isascii() and compact.isdigit()):
        raise ValueError("must contain digits only")
    if not BARCODE_MIN_LENGTH <= len(compact) <= BARCODE_MAX_LENGTH:
        raise ValueError(f"must be {BARCODE_MIN_LENGTH} to {BARCODE_MAX_LENGTH} digits")
    return compact


_NoControl = AfterValidator(reject_control_characters)  # checked first: PostgreSQL cannot store NUL

CategoryName = Annotated[str, Field(max_length=100), _NoControl, AfterValidator(_clean_text)]
ProductName = Annotated[str, Field(max_length=200), _NoControl, AfterValidator(_clean_text)]
Sku = Annotated[str, Field(max_length=64), _NoControl, AfterValidator(_clean_sku)]
DiscountCap = Annotated[int, Field(strict=True, ge=0, le=MAX_DISCOUNT_CAP_PERCENT)]
PriceMinor = Annotated[int, Field(strict=True, gt=0, le=MAX_PRICE_MINOR)]
Barcode = Annotated[str | None, Field(max_length=64), AfterValidator(normalize_barcode)]
CategoryId = Annotated[int, Field(strict=True, ge=1, le=MAX_DB_ID)]
ProductStatus = Literal["active", "inactive", "all"]


class _InputModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _PatchModel(_InputModel):
    """Partial update: omitted fields stay unchanged; explicit nulls are rejected
    except for the fields listed in `nullable_fields`, where null clears the value."""

    nullable_fields: ClassVar[frozenset[str]] = frozenset()

    @model_validator(mode="after")
    def _reject_nulls(self) -> "_PatchModel":
        nulls = sorted(
            name
            for name in self.model_fields_set - self.nullable_fields
            if getattr(self, name) is None
        )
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
    barcode: Barcode = None
    market_price_minor: PriceMinor | None = None


class ProductUpdate(_PatchModel):
    nullable_fields = frozenset({"barcode", "market_price_minor"})

    sku: Sku | None = None
    name: ProductName | None = None
    category_id: CategoryId | None = None
    price_minor: PriceMinor | None = None
    barcode: Barcode = None
    market_price_minor: PriceMinor | None = None
    is_active: Annotated[bool, Field(strict=True)] | None = None


class ProductRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    sku: str
    name: str
    category_id: int
    barcode: str | None
    price_minor: int
    market_price_minor: int | None
    is_active: bool
