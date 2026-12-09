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
- Batches: http://127.0.0.1:8000/batches (receive a batch: `/batches/new`)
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
## Inventory batches API

| Method | Path | Notes |
|---|---|---|
| POST, GET | `/api/v1/batches` | receive a batch; list filters: `product_id`, `status` (`expired`, `critical`, `warning`, `ok`), `alert` (true = expired or critical), `expiring_within_days`, `in_stock_only`, `limit`, `offset` |
| GET | `/api/v1/batches/{id}` | 404 if the batch does not exist |

A batch is one delivery of a product: optional `batch_code`, `received_date` (default: today), `expiration_date` (not before `received_date`), `quantity_received` (> 0), `quantity_on_hand` (0 to `quantity_received`, default: everything received) and `unit_cost_minor` (cost per unit in tiyn, > 0). Stock can only be received for an existing, active product.
The list is in FEFO order: earliest `expiration_date` first, then earlier `received_date`, then lower id.

Expiry status is never stored. It is calculated from `expiration_date` and today's date (`days_left = expiration_date - today`):

| Status | Rule | Red alert (`is_red_alert`) |
|---|---|---|
| `expired` | `days_left < 0` (a batch expiring today is NOT expired yet) | yes |
| `critical` | `0 <= days_left <= 3` | yes |
| `warning` | `4 <= days_left <= 7` | no |
| `ok` | `days_left > 7` | no |

`expiring_within_days=N` returns batches that are not yet expired and expire within N days (0 = today only).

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
  models/          SQLAlchemy ORM models (catalog, inventory batches)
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
