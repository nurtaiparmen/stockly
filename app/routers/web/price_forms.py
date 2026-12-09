"""Custom price form on the product card: raw strings -> schema, with Russian error messages."""

from dataclasses import dataclass

from pydantic import ValidationError

from app.schemas.pricing import PriceUpdate
from app.services.money import parse_price_to_minor

PRICE_MESSAGE = "Введите цену больше нуля, не более двух знаков после запятой (например, 450 или 450,50)."


@dataclass
class PriceForm:
    """Values exactly as typed, so a rejected form can be shown again unchanged."""

    price: str = ""
    allow_below_cost: bool = False

    def validate(self) -> tuple[PriceUpdate | None, dict[str, str]]:
        try:
            price_minor = parse_price_to_minor(self.price)
            return PriceUpdate(price_minor=price_minor, allow_below_cost=self.allow_below_cost), {}
        except (ValueError, ValidationError):
            return None, {"price": PRICE_MESSAGE}
