from fastapi import APIRouter

from app.routers.web import batches, movements, pages, product_card, products, pwa, stores

web_router = APIRouter(include_in_schema=False)
web_router.include_router(pwa.router)
web_router.include_router(pages.router)
web_router.include_router(stores.router)
web_router.include_router(products.router)
web_router.include_router(product_card.router)
web_router.include_router(batches.router)
web_router.include_router(movements.router)
