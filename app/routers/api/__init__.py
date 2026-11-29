from fastapi import APIRouter

from app.routers.api import system

api_router = APIRouter(prefix="/api/v1")
api_router.include_router(system.router)
