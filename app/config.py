"""Application settings.

Plain dataclass read from environment variables — no extra settings library.
"""

import os
from dataclasses import dataclass, field
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DATABASE_URL = f"sqlite:///{(PROJECT_ROOT / 'freshprice.db').as_posix()}"


@dataclass(frozen=True)
class Settings:
    app_name: str = "Stockly"
    database_url: str = field(default=DEFAULT_DATABASE_URL, repr=False)  # may contain a password
    currency_code: str = "KZT"
    currency_symbol: str = "₸"
    # Prices are stored as integers in minor units (1 KZT = 100 tiyn).
    currency_minor_units: int = 100
    debug: bool = False
    # Site password (STOCKLY_PASSWORD). Empty = no sign-in required (local development, tests).
    password: str = field(default="", repr=False)

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            # An empty or blank variable (common on hosting dashboards) means "use the default".
            database_url=os.getenv("FRESHPRICE_DATABASE_URL", "").strip() or DEFAULT_DATABASE_URL,
            debug=os.getenv("FRESHPRICE_DEBUG", "0") == "1",
            password=os.getenv("STOCKLY_PASSWORD", "").strip(),
        )
