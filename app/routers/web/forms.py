"""HTML form handling: raw strings -> schema, with Russian error messages."""

from dataclasses import dataclass

from pydantic import ValidationError

from app.schemas.catalog import ProductCreate
from app.services.money import parse_price_to_minor

FIELD_MESSAGES = {
    "sku": "Введите артикул без пробелов, не длиннее 64 символов.",
    "name": "Введите название не длиннее 200 символов.",
    "category_id": "Выберите категорию.",
    "price_minor": "Введите цену больше нуля, не более двух знаков после запятой (например, 450 или 450,50).",
}


@dataclass
class ProductForm:
    """Values exactly as typed, so a rejected form can be shown again unchanged."""

    sku: str = ""
    name: str = ""
    category_id: str = ""
    price: str = ""
    is_active: bool = True

    def validate(self) -> tuple[ProductCreate | None, dict[str, str]]:
        payload: dict = {"sku": self.sku, "name": self.name}
        if self.category_id.isdecimal() and len(self.category_id) < 19:
            payload["category_id"] = int(self.category_id)
        try:
            payload["price_minor"] = parse_price_to_minor(self.price)
        except ValueError:
            pass  # reported below as a missing price
        try:
            return ProductCreate(**payload), {}
        except ValidationError as exc:
            fields = [str(error["loc"][0]) for error in exc.errors()]
            return None, {field: FIELD_MESSAGES[field] for field in fields}
