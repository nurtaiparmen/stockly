from fastapi import APIRouter

from app.routers.api import categories, products, system

api_router = APIRouter(prefix="/api/v1")
api_router.include_router(system.router)
api_router.include_router(categories.router)
api_router.include_router(products.router)
