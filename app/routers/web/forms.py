"""HTML form handling: raw strings -> schema, with Russian error messages."""

from dataclasses import dataclass

from pydantic import ValidationError

from app.schemas.catalog import ProductCreate
from app.schemas.text import field_error_message
from app.services.money import parse_price_to_minor

FIELD_MESSAGES = {
    "sku": "Введите артикул без пробелов, не длиннее 64 символов.",
    "name": "Введите название не длиннее 200 символов.",
    "category_id": "Выберите категорию.",
    "price_minor": "Введите цену больше нуля, не более двух знаков после запятой (например, 450 или 450,50).",
    "barcode": "Штрихкод должен состоять только из цифр (от 8 до 14). Можно оставить поле пустым.",
    "market_price_minor": "Введите рыночную цену больше нуля, не более двух знаков после запятой, или оставьте поле пустым.",
}


@dataclass
class ProductForm:
    """Values exactly as typed, so a rejected form can be shown again unchanged."""

    sku: str = ""
    name: str = ""
    category_id: str = ""
    price: str = ""
    barcode: str = ""
    market_price: str = ""
    is_active: bool = True

    def validate(self) -> tuple[ProductCreate | None, dict[str, str]]:
        payload: dict = {"sku": self.sku, "name": self.name}
        if self.category_id.isdecimal() and len(self.category_id) < 19:
            payload["category_id"] = int(self.category_id)
        errors: dict[str, str] = {}
        try:
            payload["price_minor"] = parse_price_to_minor(self.price)
        except ValueError:
            pass  # reported below as a missing price
        if self.barcode.strip():
            payload["barcode"] = self.barcode
        if self.market_price.strip():
            try:
                payload["market_price_minor"] = parse_price_to_minor(self.market_price)
            except ValueError:
                errors["market_price_minor"] = FIELD_MESSAGES["market_price_minor"]
        try:
            data = ProductCreate(**payload)
        except ValidationError as exc:
            for error in exc.errors():
                field = str(error["loc"][0])
                errors.setdefault(field, field_error_message(error, FIELD_MESSAGES[field]))
            return None, errors
        return (None, errors) if errors else (data, {})
