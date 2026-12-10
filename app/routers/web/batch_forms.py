"""Batch form handling: raw strings -> schema, with Russian error messages."""

from dataclasses import dataclass

from pydantic import ValidationError

from app.schemas.inventory import BatchCreate
from app.schemas.text import field_error_message
from app.services.money import parse_price_to_minor

FIELD_MESSAGES = {
    "product_id": "Выберите товар.",
    "batch_code": "Код партии не должен быть длиннее 64 символов.",
    "received_date": "Укажите дату поступления в формате ГГГГ-ММ-ДД.",
    "expiration_date": "Укажите срок годности в формате ГГГГ-ММ-ДД.",
    "quantity_received": "Введите количество — целое число больше нуля (не более 1 000 000).",
    "quantity_on_hand": "Остаток — целое число от нуля до полученного количества. Можно оставить пустым.",
    "unit_cost_minor": "Введите себестоимость больше нуля, не более двух знаков после запятой (например, 320 или 320,50).",
}
EXPIRATION_BEFORE_RECEIVED_MESSAGE = "Срок годности не может быть раньше даты поступления."


def _parse_int(text: str) -> int | None:
    compact = text.strip()
    if compact.isascii() and compact.isdigit() and len(compact) <= 12:
        return int(compact)
    return None


@dataclass
class BatchForm:
    """Values exactly as typed, so a rejected form can be shown again unchanged."""

    product_id: str = ""
    batch_code: str = ""
    received_date: str = ""
    expiration_date: str = ""
    quantity_received: str = ""
    quantity_on_hand: str = ""
    unit_cost: str = ""

    def validate(self) -> tuple[BatchCreate | None, dict[str, str]]:
        payload: dict = {"batch_code": self.batch_code}
        errors: dict[str, str] = {}

        if self.product_id.isascii() and self.product_id.isdigit() and len(self.product_id) < 19:
            payload["product_id"] = int(self.product_id)
        if self.received_date.strip():
            payload["received_date"] = self.received_date
        if self.expiration_date.strip():
            payload["expiration_date"] = self.expiration_date

        quantity = _parse_int(self.quantity_received)
        if quantity is not None:
            payload["quantity_received"] = quantity
        if self.quantity_on_hand.strip():
            on_hand = _parse_int(self.quantity_on_hand)
            if on_hand is None:
                errors["quantity_on_hand"] = FIELD_MESSAGES["quantity_on_hand"]
            else:
                payload["quantity_on_hand"] = on_hand
        try:
            payload["unit_cost_minor"] = parse_price_to_minor(self.unit_cost)
        except ValueError:
            pass  # reported below as a missing cost

        try:
            data = BatchCreate(**payload)
        except ValidationError as exc:
            for error in exc.errors():
                field = str(error["loc"][0])
                if error["type"] == "expiration_before_received":
                    errors[field] = EXPIRATION_BEFORE_RECEIVED_MESSAGE
                else:
                    errors.setdefault(field, field_error_message(error, FIELD_MESSAGES.get(field, "Проверьте значение.")))
            return None, errors
        return (None, errors) if errors else (data, {})
