"""Demo seed and reset (app/seed.py): data quality, idempotency, safety and the command line."""

from collections.abc import Iterator
from datetime import date, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app import seed
from app.config import Settings
from app.database import create_db_engine, create_session_factory, init_db
from app.dependencies import get_today
from app.main import create_app
from app.models import Batch, Category, Product, StockMovement
from app.schemas.catalog import CategoryCreate, ProductCreate
from app.schemas.inventory import BatchCreate
from app.services import catalog as catalog_service
from app.services import dashboard as dashboard_service
from app.services import inventory as inventory_service
from app.services import movements as movement_service
from app.services import stores as stores_service
from tests.conftest import TEST_TODAY as TODAY

CATALOG = seed.numbered_catalog()
DEMO_PRODUCT_COUNT = len(CATALOG)


def _session(url: str = "sqlite://") -> Iterator[Session]:
    engine = create_db_engine(url)
    init_db(engine)
    session = create_session_factory(engine)()
    stores_service.use_default_store(session)
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


@pytest.fixture
def empty_db() -> Iterator[Session]:
    yield from _session()


@pytest.fixture(scope="module")
def seeded_db() -> Iterator[Session]:
    """One seeded database shared by the read-only tests (seeding takes a couple of seconds)."""
    for session in _session():
        seed.seed_demo(session, TODAY)
        yield session


def _count(db: Session, model) -> int:
    return db.scalar(select(func.count()).select_from(model))


def _real_product(db: Session, sku: str = "REAL-1", barcode: str | None = None, with_stock: bool = True) -> int:
    category = catalog_service.create_category(db, CategoryCreate(name="Моя категория", max_discount_percent=10))
    product = catalog_service.create_product(
        db, ProductCreate(sku=sku, name="Мой товар", category_id=category.id, price_minor=10000, barcode=barcode)
    )
    if with_stock:
        inventory_service.receive_batch(
            db,
            BatchCreate(product_id=product.id, received_date=TODAY, expiration_date=date(2027, 1, 1),
                        quantity_received=10, unit_cost_minor=5000),
            TODAY,
        )
        movement_service.record_sale(db, product.id, 2, today=TODAY)
    return product.id


# --- Barcodes ---


def test_ean13_check_digit_matches_known_codes() -> None:
    assert seed.ean13_check_digit("400638133393") == 1  # 4006381333931
    assert seed.is_valid_ean13("4006381333931")
    assert not seed.is_valid_ean13("4006381333932")
    assert not seed.is_valid_ean13("400638133393")  # too short
    assert not seed.is_valid_ean13("40063813339A1")
    with pytest.raises(ValueError):
        seed.ean13_check_digit("123")


# --- The catalog definition (no database) ---


def test_demo_catalog_definition_is_consistent() -> None:
    skus = [sku for _, sku, _ in CATALOG]
    barcodes = [barcode for _, _, barcode in CATALOG]
    names = [product.name for product, _, _ in CATALOG]

    assert DEMO_PRODUCT_COUNT >= 30
    assert len(set(skus)) == len(set(barcodes)) == len(set(names)) == DEMO_PRODUCT_COUNT
    assert all(sku.startswith(seed.DEMO_SKU_PREFIX) and sku == sku.upper() for sku in skus)
    assert all(seed.is_valid_ean13(barcode) for barcode in barcodes)
    for product, _, _ in CATALOG:
        assert product.category in seed.DEMO_CATEGORIES
        assert product.price > 0 and product.cost > 0 and product.daily_sales > 0
        assert product.market_price is None or product.market_price > 0
        assert product.batches
        assert all(w.batch_index < len(product.batches) for w in product.write_offs)
        assert all(w.reason in ("expired", "damaged", "other") for w in product.write_offs)


def test_demo_catalog_covers_the_requested_departments() -> None:
    assert set(seed.DEMO_CATEGORIES) == {"Молочные продукты", "Хлеб и выпечка", "Напитки", "Снеки", "Бакалея"}
    per_category = {name: sum(1 for p, _, _ in CATALOG if p.category == name) for name in seed.DEMO_CATEGORIES}
    assert all(count >= 5 for count in per_category.values()), per_category


def test_a_batch_cannot_be_defined_as_expiring_before_it_was_received() -> None:
    with pytest.raises(ValueError):
        seed.DemoBatch(received_days_ago=3, days_left=-4, quantity=10)


# --- A seeded database ---


def test_seed_creates_the_catalog_with_valid_barcodes_and_market_prices(seeded_db: Session) -> None:
    products = list(seeded_db.scalars(select(Product)))

    assert len(products) == DEMO_PRODUCT_COUNT
    assert all(product.is_active for product in products)
    assert all(product.barcode and seed.is_valid_ean13(product.barcode) for product in products)
    assert sum(product.market_price_minor is not None for product in products) >= DEMO_PRODUCT_COUNT - 6
    assert _count(seeded_db, Category) == len(seed.DEMO_CATEGORIES)
    discounts = {c.name: c.max_discount_percent for c in seeded_db.scalars(select(Category))}
    assert discounts == seed.DEMO_CATEGORIES


def test_seed_covers_healthy_expiring_and_expired_batches(seeded_db: Session) -> None:
    batches = inventory_service.list_batches(seeded_db, TODAY, in_stock_only=True)
    by_status: dict[str, int] = {}
    for batch in batches:
        by_status[batch.expiry_status] = by_status.get(batch.expiry_status, 0) + 1

    assert by_status["expired"] >= 3
    assert by_status["critical"] >= 5
    assert by_status["warning"] >= 3
    assert by_status["ok"] >= 10
    assert any(batch.days_left == 0 for batch in batches)  # something expires today


def test_seed_stock_is_consistent_with_the_movements(seeded_db: Session) -> None:
    movement_totals = dict(
        seeded_db.execute(select(StockMovement.batch_id, func.sum(StockMovement.quantity)).group_by(StockMovement.batch_id)).all()
    )
    for batch in seeded_db.scalars(select(Batch)):
        assert 0 <= batch.quantity_on_hand <= batch.quantity_received
        assert batch.quantity_received - movement_totals.get(batch.id, 0) == batch.quantity_on_hand
        assert batch.received_date <= batch.expiration_date
        assert batch.received_date <= TODAY


def test_seed_records_sales_and_write_offs_over_the_last_two_weeks(seeded_db: Session) -> None:
    movements = list(seeded_db.scalars(select(StockMovement)))
    reasons = {m.reason for m in movements if m.movement_type == "write_off"}
    dates = {m.business_date for m in movements}

    assert sum(m.movement_type == "sale" for m in movements) >= 300
    assert {"expired", "damaged"} <= reasons
    assert max(dates) == TODAY and min(dates) <= TODAY - timedelta(days=10) and all(d <= TODAY for d in dates)
    assert all(m.unit_price_minor and m.unit_price_minor > 0 for m in movements if m.movement_type == "sale")


def test_seed_never_sells_expired_stock(seeded_db: Session) -> None:
    for movement in seeded_db.scalars(select(StockMovement).where(StockMovement.movement_type == "sale")):
        assert movement.batch.expiration_date >= movement.business_date


def test_dashboard_on_seeded_data_has_a_story_to_tell(seeded_db: Session) -> None:
    data = dashboard_service.build_dashboard(seeded_db, TODAY)

    assert data.active_skus == DEMO_PRODUCT_COUNT
    assert data.stock.expired_batches >= 3 and data.stock.expired_loss_minor > 0
    assert data.stock.critical_batches >= 5
    assert data.attention_total > len(data.attention) == dashboard_service.ATTENTION_LIMIT
    assert data.attention[0].level == "expired"
    assert any(item.suggested_price_minor for item in data.attention)  # discounts to show
    assert data.period_totals.revenue_minor > data.today_totals.revenue_minor > 0
    assert data.period_totals.write_off_loss_minor > 0


def test_seeded_prices_are_realistic_for_the_pricing_assistant(seeded_db: Session) -> None:
    from app.services import pricing as pricing_service

    actions = {
        pricing_service.suggest_price(seeded_db, product.id, TODAY).action for product in seeded_db.scalars(select(Product))
    }

    assert {"discount", "match_market", "raise_to_cost", "keep"} <= actions


def test_seeding_is_deterministic(seeded_db: Session, empty_db: Session) -> None:
    seed.seed_demo(empty_db, TODAY)

    assert dashboard_service.stock_summary(empty_db, TODAY) == dashboard_service.stock_summary(seeded_db, TODAY)
    assert _count(empty_db, StockMovement) == _count(seeded_db, StockMovement)
    assert dashboard_service.period_totals(empty_db, TODAY, TODAY) == dashboard_service.period_totals(seeded_db, TODAY, TODAY)


# --- Idempotency and reset ---


def test_running_the_seed_twice_changes_nothing(empty_db: Session) -> None:
    first = seed.seed_demo(empty_db, TODAY)
    counts = [_count(empty_db, model) for model in (Category, Product, Batch, StockMovement)]

    second = seed.seed_demo(empty_db, TODAY)

    assert first.products_created == DEMO_PRODUCT_COUNT and first.categories_created == len(seed.DEMO_CATEGORIES)
    assert (second.products_created, second.batches_created, second.sales_recorded, second.write_offs_recorded) == (0, 0, 0, 0)
    assert second.products_skipped == DEMO_PRODUCT_COUNT and second.categories_created == 0
    assert [_count(empty_db, model) for model in (Category, Product, Batch, StockMovement)] == counts


def test_rerun_does_not_touch_demo_products_that_changed_since(empty_db: Session) -> None:
    seed.seed_demo(empty_db, TODAY)
    sku, product_id = CATALOG[0][1], empty_db.scalar(select(Product.id).where(Product.sku == CATALOG[0][1]))
    product = empty_db.get(Product, product_id)
    product.price_minor = 99900
    empty_db.commit()

    seed.seed_demo(empty_db, TODAY)

    assert empty_db.scalar(select(Product.price_minor).where(Product.sku == sku)) == 99900


def test_a_missing_demo_product_is_added_back_on_rerun(empty_db: Session) -> None:
    seed.seed_demo(empty_db, TODAY)
    victim = CATALOG[3][1]
    product_id = empty_db.scalar(select(Product.id).where(Product.sku == victim))
    empty_db.execute(text("DELETE FROM stock_movements WHERE product_id = :id"), {"id": product_id})
    empty_db.execute(text("DELETE FROM batches WHERE product_id = :id"), {"id": product_id})
    empty_db.execute(text("DELETE FROM products WHERE id = :id"), {"id": product_id})
    empty_db.commit()

    report = seed.seed_demo(empty_db, TODAY)

    assert report.products_created == 1 and report.products_skipped == DEMO_PRODUCT_COUNT - 1
    assert _count(empty_db, Product) == DEMO_PRODUCT_COUNT


def test_reset_demo_removes_only_demo_rows(empty_db: Session) -> None:
    real_id = _real_product(empty_db)
    seed.seed_demo(empty_db, TODAY)
    categories_before = _count(empty_db, Category)

    removed = seed.reset_demo(empty_db)

    assert removed.products_deleted == DEMO_PRODUCT_COUNT
    assert removed.batches_deleted > DEMO_PRODUCT_COUNT and removed.movements_deleted > 100
    assert [p.id for p in empty_db.scalars(select(Product))] == [real_id]
    assert _count(empty_db, Batch) == 1
    assert _count(empty_db, StockMovement) == 1  # the real sale survives
    assert _count(empty_db, Category) == categories_before  # categories are never deleted
    assert seed.has_non_demo_products(empty_db)


def test_reset_then_seed_rebuilds_the_same_demo(empty_db: Session) -> None:
    seed.seed_demo(empty_db, TODAY)
    counts = [_count(empty_db, model) for model in (Category, Product, Batch, StockMovement)]
    stock = dashboard_service.stock_summary(empty_db, TODAY)

    seed.reset_demo(empty_db)
    assert _count(empty_db, Product) == _count(empty_db, Batch) == _count(empty_db, StockMovement) == 0
    report = seed.seed_demo(empty_db, TODAY)

    assert report.products_created == DEMO_PRODUCT_COUNT and report.categories_created == 0
    assert [_count(empty_db, model) for model in (Category, Product, Batch, StockMovement)] == counts
    assert dashboard_service.stock_summary(empty_db, TODAY) == stock


def test_reset_on_an_empty_database_is_harmless(empty_db: Session) -> None:
    removed = seed.reset_demo(empty_db)

    assert (removed.products_deleted, removed.batches_deleted, removed.movements_deleted) == (0, 0, 0)


def test_reset_all_erases_everything_but_keeps_the_tables(empty_db: Session) -> None:
    _real_product(empty_db)
    seed.seed_demo(empty_db, TODAY)

    seed.reset_all(empty_db)

    assert [_count(empty_db, model) for model in (Category, Product, Batch, StockMovement)] == [0, 0, 0, 0]
    assert seed.seed_demo(empty_db, TODAY).products_created == DEMO_PRODUCT_COUNT  # still usable


def test_seed_dates_follow_the_given_today(empty_db: Session) -> None:
    later = date(2027, 6, 15)

    seed.seed_demo(empty_db, later)

    assert dashboard_service.stock_summary(empty_db, later).expired_batches >= 3
    assert max(empty_db.scalars(select(StockMovement.business_date))) == later


# --- Coexisting with real data ---


def test_a_real_barcode_is_never_taken_over(empty_db: Session) -> None:
    taken = CATALOG[0][2]
    real_id = _real_product(empty_db, barcode=taken, with_stock=False)

    report = seed.seed_demo(empty_db, TODAY)

    assert report.products_created == DEMO_PRODUCT_COUNT
    assert empty_db.get(Product, real_id).barcode == taken
    assert empty_db.scalar(select(Product.barcode).where(Product.sku == CATALOG[0][1])) is None
    assert empty_db.scalar(select(func.count(Product.barcode))) == DEMO_PRODUCT_COUNT  # all others keep theirs


def test_an_existing_category_is_reused_with_its_own_settings(empty_db: Session) -> None:
    mine = catalog_service.create_category(empty_db, CategoryCreate(name="напитки", max_discount_percent=5))

    report = seed.seed_demo(empty_db, TODAY)

    assert report.categories_created == len(seed.DEMO_CATEGORIES) - 1
    assert _count(empty_db, Category) == len(seed.DEMO_CATEGORIES)
    assert empty_db.get(Category, mine.id).max_discount_percent == 5
    drinks = [p for p, _, _ in CATALOG if p.category == "Напитки"]
    assert _count(empty_db, Product) == DEMO_PRODUCT_COUNT
    assert empty_db.scalar(select(func.count(Product.id)).where(Product.category_id == mine.id)) == len(drinks)


# --- Command line ---


def _file_db(tmp_path: Path) -> str:
    return f"sqlite:///{(tmp_path / 'demo.db').as_posix()}"


def _count_in(url: str, model) -> int:
    engine = create_db_engine(url)
    try:
        with create_session_factory(engine)() as session:
            stores_service.use_default_store(session)
            return _count(session, model)
    finally:
        engine.dispose()


def test_cli_seeds_a_new_database_and_is_idempotent(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    url = _file_db(tmp_path)
    args = ["--database-url", url, "--today", TODAY.isoformat()]

    assert seed.main(args) == 0
    first = capsys.readouterr().out
    products, batches, movements = (_count_in(url, model) for model in (Product, Batch, StockMovement))
    assert seed.main(args) == 0
    second = capsys.readouterr().out

    assert f"Demo data ready for {TODAY.isoformat()}: {DEMO_PRODUCT_COUNT} products" in first
    assert "already in place" in second
    assert products == DEMO_PRODUCT_COUNT
    assert (_count_in(url, Product), _count_in(url, Batch), _count_in(url, StockMovement)) == (products, batches, movements)
    assert first.isascii() and second.isascii()  # safe for any Windows console code page


def test_cli_reset_rebuilds_the_demo(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    url = _file_db(tmp_path)
    base = ["--database-url", url, "--today", TODAY.isoformat()]
    seed.main(base)
    movements = _count_in(url, StockMovement)
    capsys.readouterr()

    assert seed.main([*base, "--reset"]) == 0

    out = capsys.readouterr().out
    assert f"Removed demo data: {DEMO_PRODUCT_COUNT} products" in out and "Demo data ready" in out
    assert (_count_in(url, Product), _count_in(url, StockMovement)) == (DEMO_PRODUCT_COUNT, movements)


def test_cli_refuses_to_mix_the_demo_into_real_data_unless_forced(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    url = _file_db(tmp_path)
    engine = create_db_engine(url)
    init_db(engine)
    with create_session_factory(engine)() as session:
        stores_service.use_default_store(session)
        _real_product(session)
    engine.dispose()
    base = ["--database-url", url, "--today", TODAY.isoformat()]

    assert seed.main(base) == 2
    assert seed.main([*base, "--reset"]) == 2
    assert "not demo data" in capsys.readouterr().out
    assert _count_in(url, Product) == 1  # untouched, nothing added

    assert seed.main([*base, "--force"]) == 0
    assert _count_in(url, Product) == DEMO_PRODUCT_COUNT + 1
    assert seed.main([*base, "--force", "--reset"]) == 0  # only the demo rows are rebuilt
    assert _count_in(url, Product) == DEMO_PRODUCT_COUNT + 1
    engine = create_db_engine(url)
    with create_session_factory(engine)() as session:
        stores_service.use_default_store(session)
        assert session.scalar(select(func.count(Product.id)).where(Product.sku == "REAL-1")) == 1
    engine.dispose()


def test_cli_reset_all_needs_confirmation_and_starts_clean(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    url = _file_db(tmp_path)
    engine = create_db_engine(url)
    init_db(engine)
    with create_session_factory(engine)() as session:
        stores_service.use_default_store(session)
        _real_product(session)
    engine.dispose()
    base = ["--database-url", url, "--today", TODAY.isoformat(), "--reset-all"]

    assert seed.main(base) == 2
    assert "--yes" in capsys.readouterr().out
    assert _count_in(url, Product) == 1

    assert seed.main([*base, "--yes"]) == 0
    assert "Erased everything" in capsys.readouterr().out
    assert _count_in(url, Product) == DEMO_PRODUCT_COUNT
    engine = create_db_engine(url)
    with create_session_factory(engine)() as session:
        stores_service.use_default_store(session)
        assert session.scalar(select(func.count(Product.id)).where(Product.sku == "REAL-1")) == 0
    engine.dispose()


def test_cli_rejects_bad_arguments(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as bad_date:
        seed.main(["--database-url", "sqlite://", "--today", "24.12.2026"])
    assert bad_date.value.code == 2

    assert seed.main(["--database-url", "mysql://localhost/stockly"]) == 2  # only SQLite and PostgreSQL are supported
    assert "Unsupported database URL" in capsys.readouterr().out


def test_cli_uses_the_application_database_setting_by_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    url = _file_db(tmp_path)
    monkeypatch.setenv("FRESHPRICE_DATABASE_URL", url)

    assert seed.main(["--today", TODAY.isoformat()]) == 0
    assert _count_in(url, Product) == DEMO_PRODUCT_COUNT


def test_seeded_file_database_works_end_to_end_in_the_web_app(tmp_path: Path) -> None:
    url = _file_db(tmp_path)
    assert seed.main(["--database-url", url, "--today", TODAY.isoformat()]) == 0
    application = create_app(Settings(database_url=url))
    application.dependency_overrides[get_today] = lambda: TODAY
    barcode = CATALOG[0][2]

    with TestClient(application) as client:
        dashboard = client.get("/")
        lookup = client.get("/products/lookup", params={"code": barcode}, follow_redirects=False)
        card = client.get(lookup.headers["location"])
        products = client.get("/products", params={"q": "молоко"})
        batches = client.get("/batches", params={"status_filter": "alert"})
        movements = client.get("/movements")

    assert dashboard.status_code == 200
    assert "Требует внимания" in dashboard.text and "Просрочено" in dashboard.text and "Критично" in dashboard.text
    assert "Показано 10 из " in dashboard.text
    assert lookup.status_code == 303 and card.status_code == 200 and CATALOG[0][0].name in card.text
    assert products.status_code == batches.status_code == movements.status_code == 200
    assert "Молоко" in products.text


# --- History length, progress, summary and the store list (pitch helpers) ---


def _statuses_on_hand(db: Session, today: date) -> set[str]:
    return {batch.expiry_status for batch in inventory_service.list_batches(db, today, in_stock_only=True)}


def test_without_history_the_demo_still_shows_every_expiry_status(empty_db: Session) -> None:
    report = seed.seed_demo(empty_db, TODAY, history_days=0)

    assert (report.products_created, report.batches_created) == (DEMO_PRODUCT_COUNT, 50)
    assert (report.sales_recorded, report.write_offs_recorded) == (0, 0)
    assert _count(empty_db, StockMovement) == 0
    assert _statuses_on_hand(empty_db, TODAY) == {"ok", "warning", "critical", "expired"}
    assert dashboard_service.stock_summary(empty_db, TODAY).red_alert_batches > 0


def test_a_short_history_only_has_movements_in_its_window(empty_db: Session) -> None:
    report = seed.seed_demo(empty_db, TODAY, history_days=3)

    dates = set(empty_db.scalars(select(StockMovement.business_date)))
    assert report.sales_recorded > 0
    assert dates and min(dates) >= TODAY - timedelta(days=3) and max(dates) == TODAY
    assert _statuses_on_hand(empty_db, TODAY) == {"ok", "warning", "critical", "expired"}


def test_the_default_history_is_the_full_two_weeks(seeded_db: Session) -> None:
    dates = set(seeded_db.scalars(select(StockMovement.business_date)))

    assert seed.MAX_HISTORY_DAYS == 14
    assert min(dates) == TODAY - timedelta(days=14)


@pytest.mark.parametrize("days", [-1, 15, 100])
def test_history_days_outside_the_demo_window_are_refused(empty_db: Session, days: int) -> None:
    with pytest.raises(ValueError):
        seed.seed_demo(empty_db, TODAY, history_days=days)
    assert _count(empty_db, Product) == 0


def test_progress_reports_every_simulated_day(empty_db: Session) -> None:
    lines: list[str] = []

    seed.seed_demo(empty_db, TODAY, progress=lines.append)

    assert lines[0] == f"Catalog: {DEMO_PRODUCT_COUNT} products added, 0 already there."
    assert lines[-1] == f"Day 15/15: {TODAY.isoformat()}"
    assert all(line.isascii() for line in lines)


def test_the_summary_matches_the_dashboard(seeded_db: Session) -> None:
    summary = seed.summarize_store(seeded_db, TODAY)
    stock = dashboard_service.stock_summary(seeded_db, TODAY)

    assert summary.active_products == DEMO_PRODUCT_COUNT
    assert sum(summary.by_status.values()) == summary.batches_on_hand > 0
    assert set(summary.by_status) == {"ok", "warning", "critical", "expired"}
    assert summary.red_zone_batches == stock.red_alert_batches == summary.by_status["critical"] + summary.by_status["expired"]
    assert summary.stock_value_minor == stock.total_value_minor
    assert all(line.isascii() for line in summary.lines(TODAY))


def test_cli_prints_progress_and_a_pitch_ready_summary(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    url = _file_db(tmp_path)

    assert seed.main(["--database-url", url, "--today", TODAY.isoformat()]) == 0

    out = capsys.readouterr().out
    assert "Day 15/15" in out and "Red zone (expired + expiring within 3 days):" in out
    assert f"{DEMO_PRODUCT_COUNT} active products" in out and "expired " in out
    assert out.isascii()


def test_cli_history_days_zero_loads_deliveries_only(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    url = _file_db(tmp_path)

    assert seed.main(["--database-url", url, "--today", TODAY.isoformat(), "--history-days", "0"]) == 0

    assert "0 sales, 0 write-offs" in capsys.readouterr().out
    assert (_count_in(url, Batch), _count_in(url, StockMovement)) == (50, 0)


@pytest.mark.parametrize("value", ["15", "-1", "abc"])
def test_cli_rejects_a_bad_history_length(value: str) -> None:
    with pytest.raises(SystemExit) as error:
        seed.main(["--database-url", "sqlite://", "--history-days", value])
    assert error.value.code == 2


def test_cli_lists_the_stores_with_logins_and_product_counts(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from app.schemas.stores import StoreCreate, StoreCredentials

    url = _file_db(tmp_path)
    assert seed.main(["--database-url", url, "--today", TODAY.isoformat(), "--history-days", "0"]) == 0
    engine = create_db_engine(url)
    with create_session_factory(engine)() as session:
        store = stores_service.create_store(session, StoreCreate(name="Магнум Алмалы", address="ул. Фурманова, 10"))
        stores_service.set_store_credentials(session, store.id, StoreCredentials(login="magnum", password="12345678"))
    engine.dispose()
    capsys.readouterr()

    assert seed.main(["--database-url", url, "--list-stores"]) == 0

    lines = capsys.readouterr().out.splitlines()
    assert lines.pop(0) == f"Database: {url}"  # no password in a SQLite URL
    assert lines[0].split() == ["id", "products", "login", "store"]
    assert lines[1].split()[:3] == ["1", str(DEMO_PRODUCT_COUNT), "-"]
    assert lines[2].split()[:3] == ["2", "0", "magnum"] and "Магнум Алмалы — ул. Фурманова, 10" in lines[2]
    assert _count_in(url, Product) == DEMO_PRODUCT_COUNT  # listing changes nothing


def test_cli_seeds_the_chosen_store_only(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from app.schemas.stores import StoreCreate

    url = _file_db(tmp_path)
    engine = create_db_engine(url)
    init_db(engine)
    with create_session_factory(engine)() as session:
        second = stores_service.create_store(session, StoreCreate(name="Второй")).id
    engine.dispose()

    assert seed.main(["--database-url", url, "--today", TODAY.isoformat(), "--store-id", str(second), "--history-days", "1"]) == 0
    assert f"Store id {second}" in capsys.readouterr().out

    seed.main(["--database-url", url, "--list-stores"])
    rows = {line.split()[0]: line.split()[1] for line in capsys.readouterr().out.splitlines()[2:]}  # after "Database:" and the header
    assert rows == {"1": "0", str(second): str(DEMO_PRODUCT_COUNT)}


def test_cli_names_the_database_without_its_password(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    url = f"sqlite:///{(tmp_path / 'named.db').as_posix()}"

    assert seed.main(["--database-url", url, "--history-days", "0"]) == 0

    assert capsys.readouterr().out.splitlines()[0] == f"Database: {url}"


def test_cli_explains_a_database_it_cannot_open_instead_of_a_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    url = f"sqlite:///{(tmp_path / 'missing-folder' / 'x.db').as_posix()}"

    assert seed.main(["--database-url", url, "--list-stores"]) == 2

    out = capsys.readouterr().out
    assert "Error: cannot connect to the database: unable to open database file" in out
    assert out.isascii()


def test_password_failure_hint_tells_where_to_copy_the_url() -> None:
    from sqlalchemy.exc import OperationalError

    error = OperationalError("SELECT 1", {}, Exception('FATAL:  password authentication failed for user "neondb_owner"'))

    hint = seed._connection_hint(error)

    assert 'password authentication failed for user "neondb_owner"' in hint
    assert "Render" in hint and "$env:FRESHPRICE_DATABASE_URL = 'postgresql://" in hint
    assert hint.isascii()


def test_cli_warns_when_the_demo_date_is_not_today(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    url = f"sqlite:///{(tmp_path / 'future.db').as_posix()}"
    future = date.today() + timedelta(days=13)

    assert seed.main(["--database-url", url, "--history-days", "0", "--today", future.isoformat()]) == 0
    assert f"Note: the demo dates are relative to {future.isoformat()}" in capsys.readouterr().out

    assert seed.main(["--database-url", url, "--history-days", "0", "--reset"]) == 0  # real date: no note
    assert "Note:" not in capsys.readouterr().out
