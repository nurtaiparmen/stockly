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
- Stores: http://127.0.0.1:8000/stores (the active store is chosen in the page header on every page)
- API docs: http://127.0.0.1:8000/docs
- Health check: http://127.0.0.1:8000/api/v1/health
- PWA: `/manifest.json`, `/sw.js`

The SQLite database file `freshprice.db` is created in the project root on first start.
To use a different file, set `FRESHPRICE_DATABASE_URL`, for example `sqlite:///./dev.db`
(PowerShell: `$env:FRESHPRICE_DATABASE_URL = "sqlite:///./dev.db"`, set it in the same window before `uvicorn`).
The database file name and the `FRESHPRICE_*` environment variables keep their old names for now, so existing local data keeps working.

### Errors and odd input

- Pages (everything outside `/api/`) never answer raw JSON or "Internal Server Error": a wrong or outdated link, an id that does not exist, opening a form action directly or an unexpected failure shows a short Russian page with links back (404 «Страница не найдена», 422 «Неверная ссылка или данные», 405 «Действие недоступно», 500 «Что-то пошло не так»). The API keeps answering JSON (`{"error": "internal_error"}` for an unexpected failure); the traceback still goes to the server log.
- Form mistakes (empty fields, letters in a quantity, a date like `01.12.2026`, too much to sell) re-show the form with a message next to the field.
- Control characters (for example NUL pasted from another program) are refused in saved text with 422 «Уберите служебные (непечатаемые) символы…»; in searches and barcode/SKU lookups they are simply dropped. PostgreSQL cannot store NUL, so before this such input answered 500 on Neon.

## Several stores (pilot)

One database can serve several stores. Every product, batch, sale and write-off belongs to exactly one store, and everything you do (barcode scan, adding products, receiving batches, FEFO sales, markdowns, write-offs, the dashboard) happens strictly inside the **active store**.

- **Default store.** On start-up, if there are no stores yet, Stockly creates «Демо-магазин». A database from an earlier version is upgraded automatically: all existing products, batches and movements are attached to this store (see "Upgrading an existing database" below).
- **Switching.** The store dropdown in the page header lists all stores; picking one reloads the same list page in that store. «+ Новый магазин» opens a small form (name and address), creates the store and switches to it at once. `/stores` lists the stores too. The choice is remembered per browser in the `stockly_store_id` cookie (one year); without a choice, or with a stale cookie, the oldest store is used. Product, batch and movement ids are never shared between stores, so a page left open in another tab for a different store cannot change the wrong store: its forms simply answer "not found".
- **What is per store:** products (SKU and barcode are unique *inside* a store, so two stores may sell the same barcode at their own prices), batches, sales, write-offs, the dashboard, FEFO and the pricing assistant. **Categories are shared** by all stores (they only carry the discount limit).
- **API.** Send `X-Store-Id: <id>` to work in a store (an invalid or unknown id is an error, never a silent fallback to another store). Without the header the API uses the cookie, then the oldest store, so scripts that serve several stores should always send it. `GET/POST /api/v1/stores` list and create stores, `GET /api/v1/stores/current` shows the one in use.
- **How it is enforced.** A request's database session is bound to its store (`app/store_scope.py`): every query on products, batches or movements gets the store filter automatically, new rows are stamped with the store, and a session without a store cannot read these tables at all. The database backs this up too: a batch or movement can only reference a product (or batch) of its own store (composite foreign keys).
- **Demo data per store:** `python -m app.seed --store-id 2` (see "Demo data").

### Store sign-in (one session = one store)

With `STOCKLY_PASSWORD` set there are two kinds of sign-in on `/login`:

| Who | Login field | Password | Sees |
| --- | --- | --- | --- |
| Owner | empty | `STOCKLY_PASSWORD` | every store: switcher, `/stores`, creating stores, setting store sign-in |
| Store staff | the store's login (e.g. `abay-12`, case-insensitive) | that store's password | **only that store** |

- **Setting it up.** The owner opens `/stores`, expands «Вход для магазина» under a store and saves a login (3-64 letters, digits, `.`, `-`, `_`) and a password (8-128 characters). A login belongs to one store only. «Отключить вход» turns it off. API: `PUT /api/v1/stores/{id}/credentials` (`{"login": ..., "password": ...}`) and `DELETE /api/v1/stores/{id}/credentials`, owner only. Passwords are stored as salted scrypt hashes (standard library).
- **What a store session can do.** Its store id comes from the session only: the `stockly_store_id` cookie is ignored, the header shows the store name instead of the switcher, and no other store name appears on any page or in `GET /api/v1/stores`. `/stores`, creating stores, switching to another store and changing sign-in answer **403**; an `X-Store-Id` header naming any store but its own (another store or one that does not exist: the same answer, so nothing is revealed) is **403 `store_forbidden`**; a product, batch or movement id of another store is **404**, as before.
- **Signing out.** «Выйти» (on phones: in the ☰ menu) deletes the session cookie and the store choice. Signed-in pages are sent with `Cache-Control: no-store`, so the Back button cannot show them after signing out.
- **Who gets signed out when.** A new password for a store (or «Отключить вход») signs every device of that store out at its next request. A new `STOCKLY_PASSWORD` signs everyone out (owner and all stores). Sessions last 30 days.
- **Scripts.** HTTP Basic: a store login with its password (bound to that store), or any user name with `STOCKLY_PASSWORD` (owner).
- Without `STOCKLY_PASSWORD` (local development) nobody signs in and everybody works as the owner; store logins can still be prepared on `/stores`.

### Upgrading an existing database

Nothing to do by hand: the first start with the new code upgrades the database. A database from the multi-store version (SQLite or PostgreSQL/Neon) gets three empty columns in `stores` (`login`, `login_key`, `password_hash`) and the unique index `uq_stores_login_key`; this check runs at every start, adds only what is missing (`ADD COLUMN IF NOT EXISTS` on PostgreSQL, `CREATE UNIQUE INDEX IF NOT EXISTS`, one transaction, under the start-up lock on PostgreSQL) and issues no schema statements at all once the columns and the index exist. For a single-store file from an earlier version: SQLite cannot change the SKU and barcode uniqueness rules in place, so the `products`, `batches` and `stock_movements` tables are rebuilt in **one transaction** with ids and values unchanged, then checked with `PRAGMA foreign_key_check`. If anything is wrong the whole upgrade is rolled back and the app refuses to start (the data stays as it was). **Copy the database file before the first start anyway** (for example `Copy-Item freshprice.db freshprice.backup.db`); once stores are in use, back the file up regularly.

### Before a real pilot

- The pilot server must be served over **HTTPS** (phones need it for the camera and for installing the app).
- **Set `STOCKLY_PASSWORD`** (see "Deploy to Render with Neon") and give each store **its own login** (see "Store sign-in"). Without the password anyone who can open the address can read and change every store's data. Only the owner should know `STOCKLY_PASSWORD`: with it the store choice is not a permission.
- SQLite handles a few stores with a few cashiers well, but it allows one writer at a time. For a cloud pilot use PostgreSQL (Neon).

## Deploy to Render with Neon (PostgreSQL)

Stockly runs on SQLite (local files, the default) or PostgreSQL, chosen by `FRESHPRICE_DATABASE_URL`:

| `FRESHPRICE_DATABASE_URL` | Database |
| --- | --- |
| empty / not set | SQLite file `freshprice.db` in the project folder |
| `sqlite:///./demo.db` | another SQLite file |
| `postgresql://user:password@host/db?sslmode=require` | PostgreSQL (Neon). `postgres://...` is accepted and rewritten to `postgresql://` |

On start-up the tables and the default store «Демо-магазин» are created automatically (on a clean PostgreSQL database too). Two instances starting at once (a Render deploy) are serialised by a database lock. Money columns are `BIGINT` on PostgreSQL, so amounts up to 1 billion KZT fit.

**Site password.** If `STOCKLY_PASSWORD` is set, every page and the whole API require a sign-in: the owner with this password, a store with its own login (see "Store sign-in"). Browsers get a sign-in page (a cookie keeps the device signed in for 30 days; «Выйти» is in the header), scripts can use HTTP Basic. Open without signing in: the sign-in page, static files, the PWA manifest and service worker, and `/api/v1/health` (Render's health check). Changing the password signs every device out. If the variable is empty, nothing is required (local development, tests).

**Render + Neon, step by step**

1. Neon: create a project and copy the connection string (Dashboard → Connect). Prefer the *direct* (non-pooled) one; add `?sslmode=require` if it is missing.
2. `git push` the repository to GitHub.
3. Render: **New → Blueprint** and pick the repository (it reads `render.yaml`), or create a Web Service by hand: build command `pip install -r requirements.txt`, start command `uvicorn app.main:app --host 0.0.0.0 --port $PORT`, health check path `/api/v1/health`.
4. Environment variables:

   | Variable | Value |
   | --- | --- |
   | `FRESHPRICE_DATABASE_URL` | the Neon connection string |
   | `STOCKLY_PASSWORD` | a long password for the owner only (stores get their own logins) |
   | `FORWARDED_ALLOW_IPS` | `*` (already in `render.yaml`; makes redirects and cookies use https) |
   | `PYTHON_VERSION` | `3.12.8` (already in `render.yaml`) |

5. Open the service URL, sign in as the owner (empty login), create the shops with «+ Новый магазин», and give each one a login and password on `/stores`. Add demo data to one store only if you want it: `python -m app.seed --database-url "<neon url>" --store-id 1`.

The free Render plan sleeps after about 15 minutes without requests (the first request afterwards takes up to a minute) and Neon scales to zero too; use a paid Render instance for a real pilot. Back up the Neon database (Neon branches / `pg_dump`) before a release that changes the schema.

## Phones: install as an app and scan with the camera

Stockly is a PWA: open it in Chrome (Android) or Safari (iPhone) and choose
"Установить приложение" / "На экран «Домой»". Next to every lookup bar there is a
"Сканировать штрихкод" button (in the green header on other pages): point the camera at the
barcode and an exact match opens the product card. A barcode the store does not have shows
«Товар со штрихкодом … не найден» with **«Добавить товар с этим штрихкодом»**, which opens the
new-product form with the barcode already filled in. On the product form the scan only fills the barcode field.
If the camera cannot start (no permission, no camera, camera busy) the scanner says why and offers
«Попробовать снова» and «Ввести вручную или USB-сканером».

On a phone the product card starts with «Продать» / «Списать» buttons that jump to those forms
(the cursor lands in the first field), and «Продажи и списания» shows the last 50 movements with
«Показать ещё» (up to 200). All pages were checked at 360-430 px: no sideways scrolling, buttons and
fields at least 44 px tall on touch screens.

**HTTPS is required on phones.** Browsers give camera access and allow installing only on
`https://` addresses or on `localhost`. A phone opening `http://192.168.x.x:8000` gets a clear
message and can still type the code or use a USB/Bluetooth scanner. For the pilot, serve Stockly
over HTTPS (a certificate for the store's address, or an HTTPS tunnel/reverse proxy in front of uvicorn).

**Data is never cached on the phone:** pages and `/api/` always come from the server, sales,
write-offs and prices are never intercepted, and old stock or prices are never shown.

**After a deploy phones get the new interface at once** (nothing to bump by hand):

- every page links static files as `/static/...?v=<build version>`, a hash of every static file and
  of the service worker (`app/assets.py`); a deploy that changes any of them changes every address,
  so neither the browser nor the service worker can reuse an old script or stylesheet;
- the current version is sent with `Cache-Control: public, max-age=31536000, immutable`; anything else
  (no version, an old version, the offline page) with `no-cache` (re-checked every time, a cheap 304);
- `/sw.js` and `/manifest.json` are `no-cache`; each deploy gives phones a new service worker, which
  precaches the new files and deletes the previous version's cache.

**Slow or no connection, no blank screen:** if a page does not answer within **10 seconds**
(weak signal, or a free Render instance waking up, which can take about a minute), the app shows
«Нет соединения с сервером — Подключаемся к серверу…»; it checks `/api/v1/health` every 3 seconds and
opens the page by itself as soon as the server answers (that second load waits without a time limit,
so a page that is merely slow still opens). With no network at all it says «Нет подключения к
интернету» and reopens the page when the connection comes back. This page is self-contained
(`app/static/offline.html`, no other files needed).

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
python -m app.seed --reset-all --yes # erase EVERYTHING in the chosen store, then add the demo
python -m app.seed --today 2026-12-24   # pretend today is another date
python -m app.seed --store-id 2      # load the demo into store 2 (default: the oldest store, «Демо-магазин»)
python -m app.seed --list-stores     # which store ids exist (with their logins and product counts)
python -m app.seed --history-days 0  # deliveries only, no sales history: fastest (see "Demo on Neon")

uvicorn app.main:app --reload        # same window, so it uses the same demo.db
```

You can also pass the file directly instead of the environment variable: `python -m app.seed --database-url sqlite:///./demo.db`.
To go back to your real data, close the window or run `Remove-Item Env:FRESHPRICE_DATABASE_URL`.

After loading, the script prints a short check of what the store will show, for example:

```
Store on 2026-12-24: 35 active products, 48 batches with stock (ok 25, warning 9, critical 10, expired 4).
Red zone (expired + expiring within 3 days): 14 batches, 337 units.
Stock value at cost: 720 695 KZT; potential loss on expired stock: 15 600 KZT.
```

`--history-days N` (0-14, default 14) keeps sales and write-offs to the last N days plus today. With `0` only the deliveries are loaded: the batches are still healthy, expiring and expired, but the dashboard shows no sales yet.

### Demo for a store or a pitch on Neon (one command)

The full two-week history is about 3000 small database round trips: a few seconds locally, but a few minutes from a laptop to Neon. Pick the store, then load it (PowerShell, in the project folder with the venv active):

```powershell
# Single quotes, and the exact value from Render -> Environment (the same string the site uses).
$env:FRESHPRICE_DATABASE_URL = 'postgresql://...neon connection string...'
python -m app.seed --list-stores
python -m app.seed --store-id 2 --today 2026-12-24 --reset          # full history (a few minutes)
python -m app.seed --store-id 2 --today 2026-12-24 --reset --history-days 0   # about half a minute, no sales history
Remove-Item Env:FRESHPRICE_DATABASE_URL
```

Run it the evening before or the morning of the demo: expiry statuses are counted from `--today`, while the site always uses the real date, so a demo seeded for a later day shows its 35 products but an empty red zone until that day (the seed prints a `Note:` about it). A store that already has real products is refused unless you pass `--force` (better: use a separate demo store, created on `/stores`).

How it stays safe:

- Every demo product has a SKU starting with `DEMO-`. `--reset` deletes only those products together with their batches and movements. Your own products, batches and sales are never touched.
- If the store already contains products that are not demo data, the script refuses to add the demo and tells you why. Use a separate file, another store (`--store-id`), `--reset-all --yes` to start clean, or `--force` to mix them on purpose.
- The demo goes into ONE store (`--store-id`, default the oldest one); other stores are never read or changed.
- Re-running without `--reset` is a no-op: demo products that exist are skipped as a whole, so edits you made to them are kept.
- Categories are shared. An existing category with the same name is reused (with its own discount limit) and is never deleted while any product of any store still uses it.
- `--reset-all` is the only command that erases a whole store (its products, batches and movements; other stores stay), and it does nothing without `--yes`.
- The tests never use these files: every test runs against its own in-memory database.

### The site shows «Активных товаров (SKU): 0»

The dashboard counts the active products of the store you are signed in to. Zero means that store of that database has no products yet:

1. `https://<your-service>.onrender.com/api/v1/health` must say `"backend": "postgresql"`. On Render the app refuses to start without a PostgreSQL `FRESHPRICE_DATABASE_URL` (it would otherwise run on a throw-away SQLite file), and the Render log shows `Stockly database: postgresql://user:***@host/db` at every start.
2. `python -m app.seed --list-stores` prints `Database: ...` (password hidden): the host and database must be the same as in that Render log line. `password authentication failed` means the local string is not the one Render uses: copy it again from Render (or reset the role's password in Neon and update both places).
3. The store you see on the site must have products in the `--list-stores` table; load the demo into exactly that id with `--store-id N`.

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
| POST, GET | `/api/v1/stores` | create (`name`, optional `address`) and list stores; `GET /api/v1/stores/current` is the store of this request |
| POST, GET | `/api/v1/products` | list filters: `q` (name, SKU or barcode), `barcode` (exact), `category_id`, `status` (`active` default, `inactive`, `all`), `limit`, `offset` |
| GET, PATCH, DELETE | `/api/v1/products/{id}` | DELETE is a soft delete (`is_active = false`) |

Prices are sent as `price_minor` in tiyn (450 KZT = `45000`). `market_price_minor` is an optional reference (competitor) price in tiyn, positive when set.
A product may have an optional `barcode`: digits only, 8 to 14 of them (spaces are removed), unique inside the store, including inactive products. In PATCH, `null` clears `barcode` and `market_price_minor`. A category's `max_discount_percent` is 0–90.
Category names are unique ignoring case; SKUs are stored upper-case and stay reserved (inside their store) after a soft delete.
Catalog, batch, movement and pricing endpoints work in one store: send `X-Store-Id` (see "Several stores").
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

`tests/test_postgres.py` runs the main flows on a real PostgreSQL and is skipped unless `TEST_POSTGRES_URL` is set. **It drops the `public` schema of that database**, so point it at an empty throwaway database: `$env:TEST_POSTGRES_URL="postgresql://postgres:password@localhost:5432/stockly_test"; pytest tests/test_postgres.py`.

## Project layout

```
app/
  main.py          application factory, routers, error handling
  config.py        settings (env-driven dataclass)
  seed.py          demo data, reset and store list: python -m app.seed
  errors.py        error answers: Russian pages outside /api/, JSON in the API
  assets.py        versioned static addresses and their caching headers (build version)
  database.py      engine (SQLite or PostgreSQL), sessions, Base, init_db
  auth.py          optional sign-in: owner (STOCKLY_PASSWORD) or one store (its login)
  migrations.py    upgrade of older databases (stores, store sign-in columns), default store
  store_scope.py   per-store isolation of every session (see "Several stores")
  dependencies.py  get_db (binds the request's store; a store sign-in only its own), get_today
  exceptions.py    domain errors -> HTTP status codes
  models/          SQLAlchemy ORM models (stores, catalog, inventory batches, stock movements)
  schemas/         Pydantic models
  services/        all business logic (dashboard.py: KPIs and the attention list)
  routers/api/     JSON API under /api/v1
  routers/web/     HTML pages (Jinja2, Russian UI)
  pwa/sw.js        service worker, served at /sw.js (manifest: routers/web/pwa.py)
  templates/       Jinja2 templates (_scanner.html: scan button + camera modal)
  static/          CSS, JS (scanner.js, pwa.js), icons, offline page, vendored Bootstrap 5 and html5-qrcode
tests/             pytest suite (test_postgres.py needs TEST_POSTGRES_URL)
render.yaml        Render Blueprint (web service; the database is on Neon)
```

## Conventions

- Code, database columns, API endpoints and tests are in English. UI text in templates is in Russian.
- Business logic lives in `app/services/`. Routers only validate input, call services and return results.
- Store-owned models (`Product`, `Batch`, `StockMovement`) use the `StoreScoped` mixin; never query them through a session that is not bound to a store, and never write raw SQL against them in application code.
- Money is stored as integers in minor units (KZT → tiyn), `BIGINT` on PostgreSQL.
- A batch can be sold through its `expiration_date` and is treated as expired from the next day.
