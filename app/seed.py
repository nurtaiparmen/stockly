"""Realistic grocery demo data for Stockly, and a safe CLI to load or rebuild it.

    python -m app.seed                     add the demo catalog (does nothing if it is already there)
    python -m app.seed --reset             remove the demo rows, then add them again with fresh dates
    python -m app.seed --reset-all --yes   erase EVERYTHING in the chosen store, then add the demo data
    python -m app.seed --list-stores       show the stores (id, login, products) and exit
    python -m app.seed --store-id 2 --history-days 0   a quick demo without sales history (~300 round trips instead of ~3000)

The data always goes into ONE store: `--store-id N`, or the default store (the oldest one) when omitted.
Other stores are never touched. Use `--database-url sqlite:///./demo.db` (or FRESHPRICE_DATABASE_URL)
to keep the demo in its own file.

How it stays safe:
- Every demo product has a SKU starting with `DEMO-`. `--reset` deletes only those products with
  their batches and movements (in the chosen store); your own products are never touched.
- By default the script refuses to add demo data to a store that already holds non-demo
  products (pass `--force` to mix them anyway).
- Categories are shared by all stores: an existing category with the same name is reused and is
  never deleted while any product of any store still uses it.
- Re-running without `--reset` is a no-op: a demo product that already exists is skipped whole.
- Dates are relative to `--today` (default: the real date), so run `--reset` before each demo day
  to keep the expiry statuses fresh.

The history is simulated day by day with the real services (receiving, strict FEFO sales,
write-offs), so every stock level, movement and cost in the demo is consistent. `--history-days N`
(0-14, default 14) limits sales and write-offs to the last N days plus today; 0 means deliveries only.
The full history is ~3000 small database round trips: seconds locally, a few minutes against a
remote PostgreSQL (Neon) from a laptop. After loading, a summary shows the batches on hand by expiry
status, so you can check the demo is ready to show.
"""

import argparse
import random
import sys
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta

from sqlalchemy import delete, event, func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.config import Settings
from app.database import create_db_engine, create_session_factory, describe_database_url, init_db
from app.exceptions import DuplicateBarcodeError
from app.models import Batch, Category, Product, StockMovement, Store
from app.schemas.catalog import CategoryCreate, ProductCreate
from app.schemas.inventory import BatchCreate
from app.services import catalog as catalog_service
from app.services import dashboard as dashboard_service
from app.services import inventory as inventory_service
from app.services import movements as movement_service
from app.services import stores as stores_service
from app.store_scope import bind_session_to_store

DEMO_SKU_PREFIX = "DEMO-"
HALF_DAY_FACTOR = 0.5  # today's sales are counted for half a trading day
MAX_HISTORY_DAYS = 14  # the demo batches were received at most 14 days ago


# --- Barcodes ---


def ean13_check_digit(body: str) -> int:
    """Check digit for the first 12 digits of an EAN-13 (weights 1, 3, 1, 3, ...)."""
    if len(body) != 12 or not body.isdigit():
        raise ValueError("an EAN-13 body is exactly 12 digits")
    total = sum(int(digit) * (3 if index % 2 else 1) for index, digit in enumerate(body))
    return (10 - total % 10) % 10


def make_ean13(body: str) -> str:
    return body + str(ean13_check_digit(body))


def is_valid_ean13(code: str) -> bool:
    return len(code) == 13 and code.isascii() and code.isdigit() and ean13_check_digit(code[:12]) == int(code[12])


# --- The demo catalog ---


@dataclass(frozen=True)
class DemoBatch:
    received_days_ago: int
    days_left: int  # as of the seed date: negative = already expired
    quantity: int  # received

    def __post_init__(self) -> None:
        if self.received_days_ago < 0 or self.days_left < -self.received_days_ago:
            raise ValueError("a batch cannot expire before it was received")


@dataclass(frozen=True)
class DemoWriteOff:
    days_ago: int
    batch_index: int  # position in the product's `batches`
    quantity: int | None  # None = everything left in the batch at that time
    reason: str  # expired / damaged / other


@dataclass(frozen=True)
class DemoProduct:
    category: str
    name: str
    price: int  # whole tenge
    market_price: int | None
    cost: int  # whole tenge, per unit
    daily_sales: int  # typical units sold per day
    batches: tuple[DemoBatch, ...]
    write_offs: tuple[DemoWriteOff, ...] = ()


DEMO_CATEGORIES: dict[str, int] = {  # name -> max discount, %
    "Молочные продукты": 50,
    "Хлеб и выпечка": 60,
    "Напитки": 30,
    "Снеки": 30,
    "Бакалея": 20,
}

_B = DemoBatch
_W = DemoWriteOff

DEMO_PRODUCTS: tuple[DemoProduct, ...] = (
    # --- Dairy ---
    DemoProduct("Молочные продукты", "Молоко пастеризованное 3,2 % 1 л", 520, 540, 390, 8,
                (_B(12, -2, 110), _B(4, 3, 60), _B(1, 9, 80))),
    DemoProduct("Молочные продукты", "Молоко 2,5 % 900 мл", 470, 480, 340, 4,
                (_B(8, 6, 50), _B(2, 12, 40))),
    DemoProduct("Молочные продукты", "Кефир 2,5 % 900 мл", 480, 470, 350, 5,
                (_B(7, 1, 55), _B(1, 10, 40))),
    DemoProduct("Молочные продукты", "Йогурт питьевой клубничный 450 г", 390, 420, 280, 3,
                (_B(10, 5, 40), _B(3, 14, 30))),
    DemoProduct("Молочные продукты", "Сметана 20 % 400 г", 650, 690, 480, 2,
                (_B(14, -8, 20), _B(6, 0, 24)), (_W(6, 0, None, "expired"),)),
    DemoProduct("Молочные продукты", "Творог 5 % 200 г", 590, 540, 430, 3,
                (_B(14, -7, 30), _B(3, 9, 30)), (_W(5, 0, None, "expired"),)),
    DemoProduct("Молочные продукты", "Сыр «Голландский» 200 г", 1850, 1900, 1400, 2,
                (_B(14, 25, 40),)),
    DemoProduct("Молочные продукты", "Масло сливочное 82,5 % 180 г", 1650, 1600, 1250, 2,
                (_B(14, 40, 40),)),
    # --- Bread and bakery ---
    DemoProduct("Хлеб и выпечка", "Хлеб пшеничный формовой 500 г", 160, 170, 135, 25,
                (_B(3, 1, 100), _B(0, 4, 120))),
    DemoProduct("Хлеб и выпечка", "Батон нарезной 400 г", 190, 200, 130, 18,
                (_B(4, -1, 100), _B(1, 3, 90))),
    DemoProduct("Хлеб и выпечка", "Хлеб «Бородинский» 400 г", 230, 230, 150, 8,
                (_B(3, 3, 40), _B(0, 5, 40))),
    DemoProduct("Хлеб и выпечка", "Лаваш тонкий, 3 шт.", 280, 300, 190, 6,
                (_B(5, 7, 50),)),
    DemoProduct("Хлеб и выпечка", "Булочка с маком 100 г", 140, 150, 90, 15,
                (_B(2, 0, 60),)),
    DemoProduct("Хлеб и выпечка", "Баурсаки домашние 300 г", 450, None, 300, 4,
                (_B(3, 2, 40), _B(0, 6, 30))),
    # --- Beverages ---
    DemoProduct("Напитки", "Вода питьевая негазированная 1,5 л", 220, 230, 140, 20,
                (_B(14, 180, 400),), (_W(3, 0, 3, "damaged"),)),
    DemoProduct("Напитки", "Вода газированная 1,5 л", 240, 250, 150, 12,
                (_B(14, 120, 260),), (_W(4, 0, 2, "damaged"),)),
    DemoProduct("Напитки", "Сок яблочный 1 л", 690, 720, 480, 6,
                (_B(12, 6, 120), _B(3, 90, 60))),
    DemoProduct("Напитки", "Чай холодный «Лимон» 1 л", 560, 590, 380, 5,
                (_B(14, 60, 100),)),
    DemoProduct("Напитки", "Лимонад «Дюшес» 1,5 л", 470, 480, 310, 7,
                (_B(14, -3, 100), _B(2, 120, 120))),
    DemoProduct("Напитки", "Квас хлебный 1,5 л", 420, None, 270, 5,
                (_B(10, 2, 80),)),
    DemoProduct("Напитки", "Энергетический напиток 450 мл", 690, 700, 480, 4,
                (_B(14, 200, 120),)),
    # --- Snacks ---
    DemoProduct("Снеки", "Чипсы картофельные сметана и зелень 90 г", 750, 790, 520, 10,
                (_B(14, 90, 200), _B(3, 120, 150))),
    DemoProduct("Снеки", "Сухарики ржаные со вкусом бекона 100 г", 390, 400, 250, 8,
                (_B(14, 5, 150),)),
    DemoProduct("Снеки", "Печенье овсяное 250 г", 520, 540, 340, 4,
                (_B(14, 20, 100),), (_W(6, 0, 5, "other"),)),
    DemoProduct("Снеки", "Шоколад молочный 90 г", 780, 800, 540, 9,
                (_B(14, 150, 180),)),
    DemoProduct("Снеки", "Арахис солёный 150 г", 620, None, 420, 3,
                (_B(14, 2, 60),)),
    DemoProduct("Снеки", "Вафли с орехом 200 г", 480, 500, 320, 4,
                (_B(14, -5, 60), _B(2, 60, 60))),
    # --- Pantry staples ---
    DemoProduct("Бакалея", "Крупа гречневая 800 г", 690, 700, 470, 9,
                (_B(14, 300, 200),)),
    DemoProduct("Бакалея", "Рис длиннозёрный 900 г", 780, 800, 540, 7,
                (_B(14, 250, 150),)),
    DemoProduct("Бакалея", "Макароны спагетти 400 г", 360, 370, 230, 10,
                (_B(14, 400, 180),)),
    DemoProduct("Бакалея", "Сахар-песок 1 кг", 560, 580, 400, 12,
                (_B(14, 500, 220),)),
    # Price below cost on purpose: the assistant suggests raising it.
    DemoProduct("Бакалея", "Масло подсолнечное 1 л", 1100, 1200, 1180, 6,
                (_B(14, 180, 120),)),
    DemoProduct("Бакалея", "Мука пшеничная высший сорт 2 кг", 720, 740, 520, 5,
                (_B(14, 6, 100),)),
    DemoProduct("Бакалея", "Чай чёрный в пакетиках, 100 шт.", 1350, 1400, 950, 3,
                (_B(14, 300, 70),)),
    DemoProduct("Бакалея", "Соль поваренная 1 кг", 160, 170, 100, 6,
                (_B(14, 700, 100),)),
)

_CATEGORY_CODES = {"Молочные продукты": "DAIRY", "Хлеб и выпечка": "BREAD", "Напитки": "DRINK", "Снеки": "SNACK", "Бакалея": "PANTRY"}
_CATEGORY_BARCODE_INDEX = {name: index for index, name in enumerate(DEMO_CATEGORIES, start=1)}
BARCODE_PREFIX = "487"  # Kazakhstan


def demo_identifiers(product: DemoProduct, ordinal: int) -> tuple[str, str]:
    """(SKU, EAN-13) of the `ordinal`-th (1-based) demo product of its category."""
    sku = f"{DEMO_SKU_PREFIX}{_CATEGORY_CODES[product.category]}-{ordinal:03d}"
    body = f"{BARCODE_PREFIX}{_CATEGORY_BARCODE_INDEX[product.category]:02d}{ordinal:07d}"
    return sku, make_ean13(body)


def numbered_catalog() -> list[tuple[DemoProduct, str, str]]:
    counters: dict[str, int] = {}
    numbered = []
    for product in DEMO_PRODUCTS:
        counters[product.category] = counters.get(product.category, 0) + 1
        sku, barcode = demo_identifiers(product, counters[product.category])
        numbered.append((product, sku, barcode))
    return numbered


# --- Seeding ---


@dataclass(frozen=True)
class SeedReport:
    categories_created: int
    products_created: int
    products_skipped: int
    batches_created: int
    sales_recorded: int
    write_offs_recorded: int


@dataclass(frozen=True)
class ResetReport:
    products_deleted: int
    batches_deleted: int
    movements_deleted: int


def _get_or_create_category(db: Session, name: str, max_discount_percent: int) -> tuple[Category, bool]:
    existing = db.scalar(select(Category).where(Category.name_key == name.casefold()))
    if existing is not None:
        return existing, False
    return catalog_service.create_category(db, CategoryCreate(name=name, max_discount_percent=max_discount_percent)), True


def has_non_demo_products(db: Session) -> bool:
    return db.scalar(select(func.count(Product.id)).where(~Product.sku.like(f"{DEMO_SKU_PREFIX}%"))) > 0


def _daily_quantity(rng: random.Random, daily_sales: int, days_ago: int) -> int:
    quantity = daily_sales * rng.uniform(0.6, 1.4)
    if days_ago == 0:
        quantity *= HALF_DAY_FACTOR
    return round(quantity)


def seed_demo(
    db: Session,
    today: date,
    history_days: int = MAX_HISTORY_DAYS,
    progress: Callable[[str], None] | None = None,
) -> SeedReport:
    """Add the demo catalog with a simulated history ending on `today`.

    Sales and write-offs are simulated for the last `history_days` days plus today (0 = none:
    only the deliveries, which still leaves healthy, expiring and expired batches on hand).
    A demo product that already exists is skipped completely (its batches and movements are
    left as they are), so running this twice changes nothing the second time.
    `progress` receives short ASCII status lines (the CLI prints them).
    """
    if not 0 <= history_days <= MAX_HISTORY_DAYS:
        raise ValueError(f"history_days must be 0 to {MAX_HISTORY_DAYS}")
    report = progress or (lambda _line: None)
    categories_created = 0
    categories: dict[str, Category] = {}
    for name, max_discount in DEMO_CATEGORIES.items():
        categories[name], created = _get_or_create_category(db, name, max_discount)
        categories_created += int(created)

    existing_skus = set(db.scalars(select(Product.sku).where(Product.sku.like(f"{DEMO_SKU_PREFIX}%"))))
    products: list[tuple[DemoProduct, int]] = []  # created now: (spec, product id)
    skipped = 0
    for spec, sku, barcode in numbered_catalog():
        if sku in existing_skus:
            skipped += 1
            continue
        data = dict(
            sku=sku,
            name=spec.name,
            category_id=categories[spec.category].id,
            price_minor=spec.price * 100,
            market_price_minor=None if spec.market_price is None else spec.market_price * 100,
        )
        try:
            product = catalog_service.create_product(db, ProductCreate(barcode=barcode, **data))
        except DuplicateBarcodeError:
            # A real product already owns this barcode: keep the demo product without one.
            product = catalog_service.create_product(db, ProductCreate(**data))
        products.append((spec, product.id))
    report(f"Catalog: {len(products)} products added, {skipped} already there.")

    batch_ids: dict[int, list[int | None]] = {product_id: [None] * len(spec.batches) for spec, product_id in products}
    # Seeded by the product name, so the same catalog always gets the same history.
    rngs = {product_id: random.Random(spec.name) for spec, product_id in products}
    batches_created = sales_recorded = write_offs_recorded = 0
    oldest = max((batch.received_days_ago for spec, _ in products for batch in spec.batches), default=0)

    for step, days_ago in enumerate(range(oldest, -1, -1), start=1):  # oldest day first
        day = today - timedelta(days=days_ago)
        with_history = 0 < history_days and days_ago <= history_days
        if products:
            report(f"Day {step}/{oldest + 1}: {day.isoformat()}")
        for spec, product_id in products:
            # 1. Deliveries of the day.
            for index, batch in enumerate(spec.batches):
                if batch.received_days_ago != days_ago:
                    continue
                received = inventory_service.receive_batch(
                    db,
                    BatchCreate(
                        product_id=product_id,
                        batch_code=f"L{day:%y%m%d}",
                        received_date=day,
                        expiration_date=today + timedelta(days=batch.days_left),
                        quantity_received=batch.quantity,
                        unit_cost_minor=spec.cost * 100,
                    ),
                    today=day,
                )
                batch_ids[product_id][index] = received.id
                batches_created += 1
            if not with_history:
                continue
            # 2. Sales of the day, strict FEFO as of that day, never more than is on the shelf.
            quantity = min(
                _daily_quantity(rngs[product_id], spec.daily_sales, days_ago),
                movement_service.sellable_quantity(db, product_id, day),
            )
            if quantity > 0:
                movement_service.record_sale(db, product_id, quantity, today=day)
                sales_recorded += 1
            # 3. Write-offs of the day.
            for write_off in spec.write_offs:
                batch_id = batch_ids[product_id][write_off.batch_index]
                if write_off.days_ago != days_ago or batch_id is None:
                    continue
                if db.get(Batch, batch_id).quantity_on_hand == 0:
                    continue
                movement_service.record_write_off(
                    db, batch_id, quantity=write_off.quantity, reason=write_off.reason, today=day
                )
                write_offs_recorded += 1

    return SeedReport(
        categories_created=categories_created,
        products_created=len(products),
        products_skipped=skipped,
        batches_created=batches_created,
        sales_recorded=sales_recorded,
        write_offs_recorded=write_offs_recorded,
    )


# --- What the demo looks like ---


@dataclass(frozen=True)
class DemoSummary:
    """The chosen store's stock as of `today`: what the dashboard and the red zone will show."""

    active_products: int
    batches_on_hand: int
    by_status: dict[str, int]  # ok / warning / critical / expired -> batches with stock on hand
    red_zone_batches: int
    red_zone_units: int
    stock_value_minor: int
    expired_loss_minor: int

    def lines(self, today: date) -> list[str]:
        """ASCII only (any Windows console)."""
        statuses = ", ".join(f"{name} {self.by_status.get(name, 0)}" for name in ("ok", "warning", "critical", "expired"))
        return [
            f"Store on {today.isoformat()}: {self.active_products} active products, "
            f"{self.batches_on_hand} batches with stock ({statuses}).",
            f"Red zone (expired + expiring within 3 days): {self.red_zone_batches} batches, {self.red_zone_units} units.",
            f"Stock value at cost: {_tenge(self.stock_value_minor)} KZT; "
            f"potential loss on expired stock: {_tenge(self.expired_loss_minor)} KZT.",
        ]


def _tenge(minor: int) -> str:
    return f"{minor // 100:,}".replace(",", " ")


def summarize_store(db: Session, today: date) -> DemoSummary:
    on_hand = inventory_service.list_batches(db, today, in_stock_only=True)
    stock = dashboard_service.stock_summary(db, today)
    active = db.scalar(select(func.count(Product.id)).where(Product.is_active.is_(True)))
    return DemoSummary(
        active_products=active,
        batches_on_hand=len(on_hand),
        by_status=dict(Counter(batch.expiry_status for batch in on_hand)),
        red_zone_batches=stock.red_alert_batches,
        red_zone_units=stock.expired_units + stock.critical_units,
        stock_value_minor=stock.total_value_minor,
        expired_loss_minor=stock.expired_loss_minor,
    )


def list_stores(engine) -> list[tuple[int, str, str | None, int]]:  # noqa: ANN001
    """(id, label, login, products) of every store. Plain Core queries: no store binding needed."""
    stores, products = Store.__table__, Product.__table__
    counts = select(products.c.store_id, func.count().label("n")).group_by(products.c.store_id).subquery()
    query = (
        select(stores.c.id, stores.c.name, stores.c.address, stores.c.login, func.coalesce(counts.c.n, 0))
        .outerjoin(counts, counts.c.store_id == stores.c.id)
        .order_by(stores.c.id)
    )
    with engine.connect() as connection:
        rows = connection.execute(query).all()
    return [(id_, f"{name} — {address}" if address else name, login, n) for id_, name, address, login, n in rows]


# --- Reset ---


def reset_demo(db: Session) -> ResetReport:
    """Delete the demo products with their batches and movements, in one transaction.

    Other products and all categories are left alone.
    """
    demo_products = select(Product.id).where(Product.sku.like(f"{DEMO_SKU_PREFIX}%"))
    try:
        movements = db.execute(delete(StockMovement).where(StockMovement.product_id.in_(demo_products))).rowcount
        batches = db.execute(delete(Batch).where(Batch.product_id.in_(demo_products))).rowcount
        products = db.execute(delete(Product).where(Product.id.in_(demo_products))).rowcount
        db.commit()
    except Exception:
        db.rollback()
        raise
    return ResetReport(products_deleted=products, batches_deleted=batches, movements_deleted=movements)


def reset_all(db: Session) -> ResetReport:
    """Erase every movement, batch and product of the session's store (the tables stay), in one
    transaction. Other stores are untouched; categories nobody uses any more are removed too."""
    try:
        movements = db.execute(delete(StockMovement)).rowcount
        batches = db.execute(delete(Batch)).rowcount
        products = db.execute(delete(Product)).rowcount
        # Deliberately on the bare table, so products of OTHER stores still count as "in use".
        used_by_any_store = select(Product.__table__.c.category_id)
        db.execute(delete(Category).where(Category.id.not_in(used_by_any_store)))
        db.commit()
    except Exception:
        db.rollback()
        raise
    return ResetReport(products_deleted=products, batches_deleted=batches, movements_deleted=movements)


# --- Command line ---


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.seed",
        description="Load realistic grocery demo data into the Stockly database.",
    )
    parser.add_argument(
        "--reset", action="store_true", help="remove the demo products (SKU DEMO-*) first, then add them again"
    )
    parser.add_argument(
        "--reset-all",
        action="store_true",
        help="erase ALL data of the chosen store first (needs --yes; other stores are kept), then add the demo",
    )
    parser.add_argument("--yes", action="store_true", help="confirm --reset-all")
    parser.add_argument(
        "--force", action="store_true", help="add demo data even if the database already has non-demo products"
    )
    parser.add_argument(
        "--database-url",
        help="SQLite or PostgreSQL URL, default: FRESHPRICE_DATABASE_URL or the project's freshprice.db",
    )
    parser.add_argument("--today", help="seed date as YYYY-MM-DD (default: today)")
    parser.add_argument(
        "--store-id", type=int, help="store to load the demo into (default: the default, i.e. oldest, store)"
    )
    parser.add_argument(
        "--history-days",
        type=int,
        default=MAX_HISTORY_DAYS,
        choices=range(0, MAX_HISTORY_DAYS + 1),
        metavar=f"0-{MAX_HISTORY_DAYS}",
        help=f"days of simulated sales and write-offs before today (default {MAX_HISTORY_DAYS}; 0 = deliveries only, fastest)",
    )
    parser.add_argument("--list-stores", action="store_true", help="list the stores (id, login, products) and exit")
    return parser


def _print_stores(engine) -> None:  # noqa: ANN001
    # Store names are Cyrillic: never crash on a console or file that cannot show a character.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    rows = list_stores(engine)
    print(f"{'id':>4}  {'products':>8}  {'login':<20}  store")
    for store_id, label, login, products in rows:
        print(f"{store_id:>4}  {products:>8}  {(login or '-'):<20}  {label}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        today = date.fromisoformat(args.today) if args.today else date.today()
    except ValueError:
        parser.error("--today must be a date like 2026-12-24")
    if args.reset_all and not args.yes:
        print("Refusing to erase the whole database without --yes.")
        return 2

    database_url = args.database_url or Settings.from_env().database_url
    try:
        engine = create_db_engine(database_url)
    except ValueError as error:
        print(f"Error: {error}")
        return 2
    # Which database (password hidden): compare it with FRESHPRICE_DATABASE_URL on Render.
    print(f"Database: {describe_database_url(database_url)}")
    # The history is hundreds of small transactions; skipping fsync makes loading a demo file take
    # seconds instead of minutes. Only an operating-system crash mid-load could hurt it (just reload).
    if engine.dialect.name == "sqlite":
        event.listen(engine, "connect", lambda connection, _record: connection.execute("PRAGMA synchronous=OFF"))
    try:
        return _run(args, engine, today)
    except OperationalError as error:
        print(_connection_hint(error))
        return 2
    finally:
        engine.dispose()


def _connection_hint(error: OperationalError) -> str:
    """A short ASCII explanation instead of a traceback when the database cannot be reached."""
    reason = str(error.orig).strip().splitlines()[0] if error.orig is not None else str(error)
    hint = f"Error: cannot connect to the database: {reason}"
    if "password authentication failed" in reason:
        hint += (
            "\nThe user name or password in the URL is not the one the database expects. Copy the exact value of "
            "FRESHPRICE_DATABASE_URL from Render (Dashboard -> Environment) and set it in single quotes:\n"
            "  $env:FRESHPRICE_DATABASE_URL = 'postgresql://...'"
        )
    return hint.encode("ascii", "replace").decode("ascii")


def _run(args: argparse.Namespace, engine, today: date) -> int:  # noqa: ANN001
    if args.list_stores:
        init_db(engine)
        _print_stores(engine)
        return 0
    session = create_session_factory(engine)()
    try:
        init_db(engine)
        if args.store_id is None:
            store = stores_service.use_default_store(session)
        else:
            store = stores_service.find_store(session, args.store_id)
            if store is None:
                print(f"Error: store {args.store_id} does not exist.")
                return 2
            bind_session_to_store(session, store.id)
        print(f"Store id {store.id}")  # ASCII only: safe for any Windows console
        if args.reset_all:
            erased = reset_all(session)
            print(f"Erased everything in this store: {erased.products_deleted} products, {erased.batches_deleted} batches, "
                  f"{erased.movements_deleted} movements.")
        elif args.reset:
            removed = reset_demo(session)
            print(f"Removed demo data: {removed.products_deleted} products, {removed.batches_deleted} batches, "
                  f"{removed.movements_deleted} movements.")
        if has_non_demo_products(session) and not args.force:
            print(
                "This store already has products that are not demo data, so nothing was added.\n"
                "Use a separate file (--database-url sqlite:///./demo.db) or another store (--store-id), "
                "--reset-all --yes to start clean, or --force to mix the demo in."
            )
            return 2
        report = seed_demo(session, today, history_days=args.history_days, progress=lambda line: print(line, flush=True))
        summary = summarize_store(session, today)
    finally:
        session.close()

    if report.products_created == 0:
        print(f"Demo data is already in place ({report.products_skipped} products); nothing changed. "
              "Use --reset to rebuild it with fresh dates.")
    else:
        print(
            f"Demo data ready for {today.isoformat()}: {report.products_created} products, "
            f"{report.batches_created} batches, {report.sales_recorded} sales, "
            f"{report.write_offs_recorded} write-offs"
            + (f" ({report.products_skipped} products already existed and were skipped)." if report.products_skipped else ".")
        )
    for line in summary.lines(today):
        print(line)
    if today != date.today():
        print(f"Note: the demo dates are relative to {today.isoformat()}. The site uses the real date, so until then "
              "its red zone and expiry statuses differ from this summary; run --reset on the day to refresh them.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
