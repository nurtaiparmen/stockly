from pydantic import BaseModel


class HealthResponse(BaseModel):
    status: str
    database: str
    foreign_keys: bool
    backend: str  # sqlite / postgresql: shows which database the running app really uses
