"""Pydantic schemas for stores."""

import re
from datetime import datetime
from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from app.models.stores import (
    STORE_ADDRESS_MAX_LENGTH,
    STORE_LOGIN_MAX_LENGTH,
    STORE_LOGIN_MIN_LENGTH,
    STORE_NAME_MAX_LENGTH,
)

from app.schemas.text import reject_control_characters

STORE_PASSWORD_MIN_LENGTH = 8
STORE_PASSWORD_MAX_LENGTH = 128

# Letters (any alphabet), digits, dot, dash and underscore; no spaces, so it is easy to type on a phone.
_LOGIN_PATTERN = re.compile(r"[\w.-]+")


def _clean_name(value: str) -> str:
    """Trim and collapse whitespace; reject blank strings."""
    cleaned = " ".join(value.split())
    if not cleaned:
        raise ValueError("must not be blank")
    return cleaned


def _clean_address(value: str) -> str:
    """Trim and collapse whitespace; a blank address is allowed."""
    return " ".join(value.split())


def _clean_login(value: str) -> str:
    """Trim; then check the length and characters of what is left (so "  ab  " is too short)."""
    cleaned = value.strip()
    if not STORE_LOGIN_MIN_LENGTH <= len(cleaned) <= STORE_LOGIN_MAX_LENGTH:
        raise ValueError(f"must be {STORE_LOGIN_MIN_LENGTH} to {STORE_LOGIN_MAX_LENGTH} characters long")
    if not _LOGIN_PATTERN.fullmatch(cleaned):
        raise ValueError("may contain only letters, digits, '.', '-' and '_'")
    return cleaned


_NoControl = AfterValidator(reject_control_characters)  # checked first: PostgreSQL cannot store NUL

StoreName = Annotated[str, Field(max_length=STORE_NAME_MAX_LENGTH), _NoControl, AfterValidator(_clean_name)]
StoreAddress = Annotated[str, Field(max_length=STORE_ADDRESS_MAX_LENGTH), _NoControl, AfterValidator(_clean_address)]


class StoreCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: StoreName
    address: StoreAddress = ""


StoreLogin = Annotated[str, Field(max_length=STORE_LOGIN_MAX_LENGTH * 4), AfterValidator(_clean_login)]


class StoreCredentials(BaseModel):
    """Login and password the staff of one store sign in with (set by the owner)."""

    model_config = ConfigDict(extra="forbid")

    login: StoreLogin
    # Kept exactly as typed (no trimming): it is a secret.
    password: Annotated[str, Field(min_length=STORE_PASSWORD_MIN_LENGTH, max_length=STORE_PASSWORD_MAX_LENGTH)]


class StoreRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    address: str
    created_at: datetime
    login: str | None = None
