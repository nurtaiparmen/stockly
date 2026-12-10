"""Shared rules for text that is stored or searched.

PostgreSQL cannot store the NUL character (0x00) and answers such a statement with an error, so a
stray control character pasted into a form must never reach the database:

- text that is saved (names, SKU, batch code, reason, store name and address) is REJECTED with a
  validation error of type `control_characters` (422 in the API, a Russian message in web forms);
- text that is only searched for (product search, barcode/SKU lookup, store login at sign-in) is
  CLEANED with `strip_control_characters`: the request then simply finds nothing, or finds what the
  visible characters match.

Whitespace control characters (tab, line breaks) are not rejected: the existing cleaners already
collapse them into single spaces.
"""

import unicodedata

from pydantic_core import PydanticCustomError

CONTROL_CHARACTERS_ERROR = "control_characters"
CONTROL_CHARACTERS_MESSAGE = (
    "Уберите служебные (непечатаемые) символы — они могли попасть сюда при копировании из другой программы."
)


def _is_forbidden(char: str) -> bool:
    return unicodedata.category(char) == "Cc" and not char.isspace()


def has_control_characters(value: str) -> bool:
    return any(_is_forbidden(char) for char in value)


def reject_control_characters(value: str | None) -> str | None:
    """Pydantic validator: raise `control_characters` if the text contains a non-whitespace control character."""
    if value is not None and has_control_characters(value):
        raise PydanticCustomError(CONTROL_CHARACTERS_ERROR, "must not contain control characters")
    return value


def strip_control_characters(value: str) -> str:
    """Drop non-whitespace control characters (for search terms only, never for saved text)."""
    return "".join(char for char in value if not _is_forbidden(char))


def field_error_message(error: dict, fallback: str) -> str:
    """Russian message for one pydantic error of a web form field."""
    return CONTROL_CHARACTERS_MESSAGE if error.get("type") == CONTROL_CHARACTERS_ERROR else fallback
