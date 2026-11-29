"""Application settings.

Plain dataclass read from environment variables — no extra settings library.
"""

import os
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DATABASE_URL = f"sqlite:///{(PROJECT_ROOT / 'freshprice.db').as_posix()}"


@dataclass(frozen=True)
class Settings:
    app_name: str = "FreshPrice"
    database_url: str = DEFAULT_DATABASE_URL
    currency_code: str = "KZT"
    currency_symbol: str = "₸"
    # Prices are stored as integers in minor units (1 KZT = 100 tiyn).
    currency_minor_units: int = 100
    debug: bool = False

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            database_url=os.getenv("FRESHPRICE_DATABASE_URL", DEFAULT_DATABASE_URL),
            debug=os.getenv("FRESHPRICE_DEBUG", "0") == "1",
        )
