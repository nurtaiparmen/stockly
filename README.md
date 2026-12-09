# Stockly

Stockly (formerly FreshPrice) is an MVP for grocery stores. It helps them cut losses on products that are close to their expiration dates. Store managers track inventory batches and expiry dates and get rule-based, explainable discount recommendations. They also record sales and write-offs and see basic analytics.

**Stack:** Python 3.12+, FastAPI, SQLAlchemy 2.0, SQLite, Pydantic, Jinja2, Bootstrap 5 (vendored locally), pytest, httpx.

## Quick start

Requires Python 3.12 or newer.

### Windows (PowerShell)

```powershell
cd C:\Users\<you>\PycharmProjects\freshprice
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
uvicorn app.main:app --reload
```

- If PowerShell refuses to run `Activate.ps1` ("running scripts is disabled"), allow it for this window only:
  `Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass`, then activate again.
- You can skip activation and call the venv's Python directly:
  `.\.venv\Scripts\python.exe -m uvicorn app.main:app --reload`.
- Stop the server with `Ctrl+C`.

### macOS / Linux (venv)

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload
```

### Pages

- Dashboard: http://127.0.0.1:8000/ (quick lookup, KPIs, "Требует внимания")
- Products: http://127.0.0.1:8000/products (a product card is `/products/{id}`)
- Batches: http://127.0.0.1:8000/batches (receive a batch: `/batches/new`)
- Sales and write-offs: http://127.0.0.1:8000/movements
- API docs: http://127.0.0.1:8000/docs
- Health check: http://127.0.0.1:8000/api/v1/health
- PWA: `/manifest.json`, `/sw.js`

The SQLite database file `freshprice.db` is created in the project root on first start.
To use a different file, set `FRESHPRICE_DATABASE_URL`, for example `sqlite:///./dev.db`
(PowerShell: `$env:FRESHPRICE_DATABASE_URL = "sqlite:///./dev.db"`, set it in the same window before `uvicorn`).
The database file name and the `FRESHPRICE_*` environment variables keep their old names for now, so existing local data keeps working.

## Phones: install as an app and scan with the camera

Stockly is a PWA: open it in Chrome (Android) or Safari (iPhone) and choose
"Установить приложение" / "На экран «Домой»". Next to every lookup bar there is a
"Сканировать штрихкод" button (in the green header on other pages): point the camera at the
barcode and an exact match opens the product card, anything else shows the search results.
On the product form the scan only fills the barcode field.

**HTTPS is required on phones.** Browsers give camera access and allow installing only on
`https://` addresses or on `localhost`. A phone opening `http://192.168.x.x:8000` gets a clear
message and can still type the code or use a USB/Bluetooth scanner. For the pilot, serve Stockly
over HTTPS (a certificate for the store's address, or an HTTPS tunnel/reverse proxy in front of uvicorn).

Data is never cached on the phone: pages and `/api/` always come from the server, sales,
write-offs and prices are never intercepted, and without a network the app shows "Нет соединения
с сервером" instead of old stock or prices. Only static files (CSS, JS, icons) are cached; after
changing them, bump `CACHE_NAME` in `app/pwa/sw.js` so phones pick up the new version at once.

The camera decoder is html5-qrcode 2.3.8 (Apache-2.0, vendored in `app/static/vendor/html5-qrcode/`,
loaded only when the scanner opens); it uses the browser's native BarcodeDetector where available.

## Demo data

`python -m app.seed` fills the database with a realistic small grocery store, so a store owner sees a living catalog right away:

- 35 products in 5 departments (dairy, bread and bakery, beverages, snacks, pantry staples) with valid EAN-13 barcodes, prices, market (competitor) prices and purchase costs. A few prices are set on purpose to trigger every pricing suggestion (discount, match the market, raise to cost).
- About 50 FEFO batches in every state: healthy, warning (4-7 days), critical (0-3 days, one product expires today) and already expired with stock still on the shelf.
- Two weeks of simulated history: roughly 430 sales (strict FEFO, never from expired stock) and a handful of write-offs (expired, damaged, other), so the dashboard shows sales and write-off totals immediately.

The expiry dates are relative to the day you load the data, so reload it on the morning of a demo.

```powershell
# Use a separate file so the demo never mixes with real data (recommended).
$env:FRESHPRICE_DATABASE_URL = "sqlite:///./demo.db"

python -m app.seed                   # add the demo; running it again changes nothing
python -m app.seed --reset           # remove the demo products and add them again with fresh dates
python -m app.seed --reset-all --yes # erase EVERYTHING in this database, then add the demo
python -m app.seed --today 2026-12-24   # pretend today is another date

uvicorn app.main:app --reload        # same window, so it uses the same demo.db
```

You can also pass the file directly instead of the environment variable: `python -m app.seed --database-url sqlite:///./demo.db`.
To go back to your real data, close the window or run `Remove-Item Env:FRESHPRICE_DATABASE_URL`.

How it stays safe:

- Every demo product has a SKU starting with `DEMO-`. `--reset` deletes only those products together with their batches and movements. Your own products, batches and sales are never touched.
- If the database already contains products that are not demo data, the script refuses to add the demo and tells you why. Use a separate file, `--reset-all --yes` to start clean, or `--force` to mix them on purpose.
- Re-running without `--reset` is a no-op: demo products that exist are skipped as a whole, so edits you made to them are kept.
- Categories are shared. An existing category with the same name is reused (with its own discount limit) and is never deleted.
- `--reset-all` is the only command that erases everything, and it does nothing without `--yes`.
- The tests never use these files: every test runs against its own in-memory database.

### 2-minute demo for a pilot store

Load the demo first (`python -m app.seed --reset`), start the server and open http://127.0.0.1:8000/. Say the goal in one line: *"Stockly shows what will expire, what to discount and what to write off, in the order that costs you the most."*

| Time | Where | What to show |
|---|---|---|
| 0:00 | Dashboard `/` | The KPI cards: batches in the red zone, the stock value, the potential loss on expired goods, a week of sales and write-offs. "This is your morning, on one screen." |
| 0:25 | "Требует внимания" | The top rows are sorted by money at risk: expired stock first, then what expires within 3 days. Press **Списать просрочку** on an expired product (confirm): the loss is booked at cost and the row disappears. |
| 0:50 | Product card from the list | Open "Булочка с маком" or "Сметана 20 %" (expires today). Show the suggestion with its plain-language explanation: the discount by days left, never below cost, capped by the category limit, and what you lose if it does not sell. Press the **Применить … ₸** button to put the suggested price on the shelf (the dashboard row has the same action as **Применить цену**). |
| 1:15 | Lookup bar | Type or scan the barcode `4870100000011` (milk): the card opens at once. A name such as `кефир` opens the filtered list; a compact version of the bar sits in the top menu on the other pages. |
| 1:35 | Batches `/batches` | All batches in FEFO order (earliest expiry first), red for expired and critical. Open "Принять партию" to show how a delivery is entered. |
| 1:50 | Sales and write-offs `/movements` | Sell a unit: it comes from the batch that expires first. Expired stock cannot be sold. Go back to the dashboard: the numbers have moved. |

Other good examples: `Творог 5 %` (price above the market, suggestion to match it), `Масло подсолнечное 1 л` (price below cost, suggestion to raise it), `Батон нарезной` (expired yesterday, with a critical batch behind it).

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

## Sales and write-offs API

| Method | Path | Notes |
|---|---|---|
| POST | `/api/v1/movements/sales` | `{product_id, quantity, unit_price_minor?}` → 201 with totals and one movement per batch used |
| POST | `/api/v1/movements/write-offs` | `{batch_id, quantity?, reason?}` → 201; `quantity` defaults to everything on hand, `reason` to `expired` |
| POST | `/api/v1/movements/write-offs/expired` | writes off every expired batch with stock in one transaction → 200 `{batches_count, units_count, loss_minor, movements}` |
| GET | `/api/v1/movements` | newest first; filters: `product_id`, `movement_type` (`sale`, `write_off`), `batch_id`, `limit`, `offset` |

A sale takes units from the product's batches in FEFO order, using only batches that are not expired (`expiration_date >= today`) and have stock. Expired stock is never sold. If there is not enough non-expired stock, nothing changes and the API answers 409 `insufficient_stock`. Without `unit_price_minor` the product's current `price_minor` is used.
Each movement stores `unit_cost_minor` copied from the batch at that moment, so cost of goods sold and write-off losses stay correct later. `revenue_minor` = quantity × price (sales), `cost_minor` = quantity × cost (COGS for a sale, loss for a write-off).
Errors: 404 unknown product or batch; 409 `insufficient_stock` (not enough stock, or writing off more than on hand); 422 inactive product, or `batch_not_expired` (reason `expired` for a batch that is still sellable — use another reason such as `damaged`).
All stock changes run in one database transaction and use a guarded update, so stock never goes below zero.

Categories have no web page yet: create them through http://127.0.0.1:8000/docs.

## Test

Run the tests from the project root with the venv activated (see Quick start).

```powershell
pytest                                  # everything
pytest -q                               # shorter output
pytest tests/test_dashboard_service.py  # one file
pytest -k seed                          # tests whose name contains "seed"
python -m pytest                        # same thing, if `pytest` is not found in your PATH
```

Without activating the venv in PowerShell: `.\.venv\Scripts\python.exe -m pytest`.

Each test runs against its own in-memory SQLite database, with "today" fixed to 2026-12-01, so the suite never touches `freshprice.db` or `demo.db`. The full suite takes a minute or two (the demo seed is simulated day by day, which is the slowest part).

## Project layout

```
app/
  main.py          application factory, routers, error handling
  config.py        settings (env-driven dataclass)
  seed.py          demo data and reset: python -m app.seed
  database.py      engine, sessions, Base, SQLite foreign keys
  dependencies.py  get_db, get_today
  exceptions.py    domain errors -> HTTP status codes
  models/          SQLAlchemy ORM models (catalog, inventory batches, stock movements)
  schemas/         Pydantic models
  services/        all business logic (dashboard.py: KPIs and the attention list)
  routers/api/     JSON API under /api/v1
  routers/web/     HTML pages (Jinja2, Russian UI)
  pwa/sw.js        service worker, served at /sw.js (manifest: routers/web/pwa.py)
  templates/       Jinja2 templates (_scanner.html: scan button + camera modal)
  static/          CSS, JS (scanner.js, pwa.js), icons, offline page, vendored Bootstrap 5 and html5-qrcode
tests/             pytest suite
```

## Conventions

- Code, database columns, API endpoints and tests are in English. UI text in templates is in Russian.
- Business logic lives in `app/services/`. Routers only validate input, call services and return results.
- Money is stored as integers in minor units (KZT → tiyn).
- A batch can be sold through its `expiration_date` and is treated as expired from the next day.
