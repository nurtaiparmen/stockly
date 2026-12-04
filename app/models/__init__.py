"""SQLAlchemy ORM models. Each model module is imported here so init_db() sees all tables."""

from app.database import Base
from app.models.catalog import Category, Product

__all__ = ["Base", "Category", "Product"]
