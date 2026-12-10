from fastapi import APIRouter

from app.routers.api import batches, categories, movements, pricing, products, stores, system

api_router = APIRouter(prefix="/api/v1")
api_router.include_router(system.router)
api_router.include_router(stores.router)
api_router.include_router(categories.router)
api_router.include_router(products.router)
api_router.include_router(pricing.router)
api_router.include_router(batches.router)
api_router.include_router(movements.router)
