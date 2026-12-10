"""Pydantic schemas for stores."""

from datetime import datetime
from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from app.models.stores import STORE_ADDRESS_MAX_LENGTH, STORE_NAME_MAX_LENGTH


def _clean_name(value: str) -> str:
    """Trim and collapse whitespace; reject blank strings."""
    cleaned = " ".join(value.split())
    if not cleaned:
        raise ValueError("must not be blank")
    return cleaned


def _clean_address(value: str) -> str:
    """Trim and collapse whitespace; a blank address is allowed."""
    return " ".join(value.split())


StoreName = Annotated[str, Field(max_length=STORE_NAME_MAX_LENGTH), AfterValidator(_clean_name)]
StoreAddress = Annotated[str, Field(max_length=STORE_ADDRESS_MAX_LENGTH), AfterValidator(_clean_address)]


class StoreCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: StoreName
    address: StoreAddress = ""


class StoreRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    address: str
    created_at: datetime
