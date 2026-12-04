"""Conversion between tenge text (as typed by people) and integer tiyn."""

import re

_PRICE_PATTERN = re.compile(r"(\d{1,12})(?:[.,](\d{1,2}))?")


def parse_price_to_minor(text: str) -> int:
    """'1 250,5' -> 125050. Raises ValueError for anything that is not a price."""
    compact = "".join(text.split())
    match = _PRICE_PATTERN.fullmatch(compact)
    if match is None:
        raise ValueError(f"Invalid price: {text!r}")
    tenge, tiyn = match.group(1), match.group(2) or ""
    return int(tenge) * 100 + int(tiyn.ljust(2, "0"))


def format_minor(amount: int) -> str:
    """125050 -> '1 250,50' (non-breaking space between thousands)."""
    tenge, tiyn = divmod(amount, 100)
    grouped = f"{tenge:,}".replace(",", " ")
    return f"{grouped},{tiyn:02d}"
