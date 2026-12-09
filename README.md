# Stockly

Stockly (formerly FreshPrice) is an MVP for grocery stores. It helps them cut losses on products that are close to their expiration dates. Store managers track inventory batches and expiry dates and get rule-based, explainable discount recommendations. They also record sales and write-offs and see basic analytics.

**Stack:** Python 3.12+, FastAPI, SQLAlchemy 2.0, SQLite, Pydantic, Jinja2, Bootstrap 5 (vendored locally), pytest, httpx.

## Setup (Windows, PowerShell)

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

## Run

```powershell
uvicorn app.main:app --reload
```

- Web UI: http://127.0.0.1:8000/
- Products: http://127.0.0.1:8000/products
- API docs: http://127.0.0.1:8000/docs
- Health check: http://127.0.0.1:8000/api/v1/health

The SQLite database file `freshprice.db` is created in the project root on first start.
To use a different file, set `FRESHPRICE_DATABASE_URL`, for example `sqlite:///./dev.db`.
The database file name and the `FRESHPRICE_*` environment variables keep their old names for now, so existing local data keeps working.

## Catalog API

| Method | Path | Notes |
|---|---|---|
| POST, GET | `/api/v1/categories` | list filter: `q` |
| GET, PATCH | `/api/v1/categories/{id}` | |
| POST, GET | `/api/v1/products` | list filters: `q` (name, SKU or barcode), `barcode` (exact), `category_id`, `status` (`active` default, `inactive`, `all`), `limit`, `offset` |
| GET, PATCH, DELETE | `/api/v1/products/{id}` | DELETE is a soft delete (`is_active = false`) |

Prices are sent as `price_minor` in tiyn (450 KZT = `45000`). `market_price_minor` is an optional reference (competitor) price in tiyn, positive when set.
A product may have an optional `barcode`: digits only, 8 to 14 of them (spaces are removed), unique across all products including inactive ones. In PATCH, `null` clears `barcode` and `market_price_minor`. A category's `max_discount_percent` is 0–90.
Category names are unique ignoring case; SKUs are stored upper-case and stay reserved after a soft delete.
Categories have no web page yet: create them through http://127.0.0.1:8000/docs.

## Test

```powershell
pytest
```

Each test runs against its own in-memory SQLite database, with "today" fixed to a known date.

## Project layout

```
app/
  main.py          application factory, routers, error handling
  config.py        settings (env-driven dataclass)
  database.py      engine, sessions, Base, SQLite foreign keys
  dependencies.py  get_db, get_today
  exceptions.py    domain errors -> HTTP status codes
  models/          SQLAlchemy ORM models
  schemas/         Pydantic models
  services/        all business logic
  routers/api/     JSON API under /api/v1
  routers/web/     HTML pages (Jinja2, Russian UI)
  templates/       Jinja2 templates
  static/          CSS and vendored Bootstrap 5
tests/             pytest suite
```

## Conventions

- Code, database columns, API endpoints and tests are in English. UI text in templates is in Russian.
- Business logic lives in `app/services/`. Routers only validate input, call services and return results.
- Money is stored as integers in minor units (KZT → tiyn).
- A batch can be sold through its `expiration_date` and is treated as expired from the next day.
