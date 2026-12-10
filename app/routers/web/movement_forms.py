"""Sale and write-off form handling: raw strings -> schemas, with Russian error messages."""

from dataclasses import dataclass

from pydantic import ValidationError

from app.schemas.movements import SaleCreate, WriteOffCreate
from app.schemas.text import field_error_message
from app.services.money import parse_price_to_minor

# Reasons offered on the write-off form: stored value -> Russian label.
WRITE_OFF_REASONS = {
    "expired": "Истёк срок годности",
    "damaged": "Повреждение",
    "other": "Другое",
}

SALE_MESSAGES = {
    "product_id": "Выберите товар.",
    "quantity": "Введите количество — целое число больше нуля (не более 1 000 000).",
    "unit_price_minor": "Введите цену больше нуля, не более двух знаков после запятой. Можно оставить пустой.",
}
WRITE_OFF_MESSAGES = {
    "batch_id": "Выберите партию.",
    "quantity": "Введите количество — целое число больше нуля. Можно оставить пустым: спишется весь остаток.",
    "reason": "Выберите причину списания.",
}


def _parse_int(text: str) -> int | None:
    compact = text.strip()
    if compact.isascii() and compact.isdigit() and len(compact) <= 12:
        return int(compact)
    return None


def _errors(exc: ValidationError, messages: dict[str, str]) -> dict[str, str]:
    errors: dict[str, str] = {}
    for error in exc.errors():
        field = str(error["loc"][0])
        errors.setdefault(field, field_error_message(error, messages.get(field, "Проверьте значение.")))
    return errors


@dataclass
class SaleForm:
    """Values exactly as typed, so a rejected form can be shown again unchanged."""

    product_id: str = ""
    quantity: str = ""
    unit_price: str = ""

    def validate(self) -> tuple[SaleCreate | None, dict[str, str]]:
        payload: dict = {}
        errors: dict[str, str] = {}
        product_id = _parse_int(self.product_id)
        if product_id is not None:
            payload["product_id"] = product_id
        quantity = _parse_int(self.quantity)
        if quantity is not None:
            payload["quantity"] = quantity
        elif self.quantity.strip():
            errors["quantity"] = SALE_MESSAGES["quantity"]
        if self.unit_price.strip():
            try:
                payload["unit_price_minor"] = parse_price_to_minor(self.unit_price)
            except ValueError:
                errors["unit_price_minor"] = SALE_MESSAGES["unit_price_minor"]
        try:
            data = SaleCreate(**payload)
        except ValidationError as exc:
            return None, _errors(exc, SALE_MESSAGES) | errors
        return (None, errors) if errors else (data, {})


@dataclass
class WriteOffForm:
    batch_id: str = ""
    quantity: str = ""
    reason: str = "expired"

    def validate(self) -> tuple[WriteOffCreate | None, dict[str, str]]:
        payload: dict = {}
        errors: dict[str, str] = {}
        batch_id = _parse_int(self.batch_id)
        if batch_id is not None:
            payload["batch_id"] = batch_id
        if self.quantity.strip():
            quantity = _parse_int(self.quantity)
            if quantity is None:
                errors["quantity"] = WRITE_OFF_MESSAGES["quantity"]
            else:
                payload["quantity"] = quantity
        if self.reason in WRITE_OFF_REASONS:
            payload["reason"] = self.reason
        else:
            errors["reason"] = WRITE_OFF_MESSAGES["reason"]
        try:
            data = WriteOffCreate(**payload)
        except ValidationError as exc:
            return None, _errors(exc, WRITE_OFF_MESSAGES) | errors
        return (None, errors) if errors else (data, {})
