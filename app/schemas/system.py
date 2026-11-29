from pydantic import BaseModel


class HealthResponse(BaseModel):
    status: str
    database: str
    foreign_keys: bool
