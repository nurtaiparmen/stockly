"""Dashboard page (`/`): rendering, KPI cards, "requires attention" list, quick actions, navigation."""

import re
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app.services import movements as movement_service
from app.services.money import format_minor
from tests.conftest import TEST_TODAY

COST = 30000  # 300.00 KZT
PRICE = 50000  # 500.00 KZT


def _days(offset: int) -> str:
    return (TEST_TODAY + timedelta(days=offset)).isoformat()


def _category(client: TestClient) -> int:
    response = client.post("/api/v1/categories", json={"name": "Молочные", "max_discount_percent": 50})
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _product(client: TestClient, category_id: int, sku: str, name: str | None = None, barcode: str | None = None) -> int:
    response = client.post(
        "/api/v1/products",
        json={"sku": sku, "name": name or f"Товар {sku}", "category_id": category_id, "price_minor": PRICE, "barcode": barcode},
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _batch(client: TestClient, product_id: int, days_left: int, quantity: int = 10) -> int:
    response = client.post(
        "/api/v1/batches",
        json={
            "product_id": product_id,
            "received_date": _days(-60),
            "expiration_date": _days(days_left),
            "quantity_received": quantity,
            "unit_cost_minor": COST,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _page(client: TestClient, path: str) -> str:
    """A page's HTML with the absolute `http://testserver` of generated links removed."""
    return client.get(path).text.replace("http://testserver", "")


def _squash(text: str) -> str:
    """Collapse runs of plain whitespace (non-breaking spaces inside amounts stay as they are)."""
    return re.sub(r"[ \t\r\n]+", " ", text).strip()


def _card(page: str, card_id: str) -> str:
    """The text of one KPI card."""
    chunk = page.split(f'id="{card_id}"')[1].split('<div class="col">')[0].split('id="attention"')[0]
    return _squash(re.sub(r"<[^>]*$", "", re.sub(r"<[^>]+>", " ", chunk)))


def _row(page: str, product_id: int) -> str:
    return page.split(f'data-product-id="{product_id}"')[1].split("</tr>")[0]


def _money(amount: int) -> str:
    return f"{format_minor(amount)} ₸"


@pytest.fixture
def category_id(client: TestClient) -> int:
    return _category(client)


# --- Rendering ---


def test_empty_dashboard_renders_in_russian(client: TestClient) -> None:
    response = client.get("/")

    assert response.status_code == 200
    page = response.text.replace("http://testserver", "")
    assert '<html lang="ru">' in page
    assert "Панель управления" in page
    assert "Сегодня: 01.12.2026" in page
    for card_id in ("kpi-active-skus", "kpi-red-batches", "kpi-stock-value", "kpi-expired-loss", "kpi-sales", "kpi-write-offs"):
        assert f'id="{card_id}"' in page
    assert 'id="attention-empty"' in page
    assert "Всё в порядке" in page
    assert 'id="attention-table"' not in page


def test_dashboard_has_the_lookup_bar_pointing_at_the_lookup_route(client: TestClient) -> None:
    page = _page(client, "/")

    form = page.split('id="lookup-form"')[0].rsplit("<form", 1)[1]
    assert 'action="/products/lookup"' in form and 'method="get"' in form
    assert 'name="code"' in page and "autofocus" in page
    assert 'id="nav-lookup-form"' not in page  # the big bar replaces the compact one


def test_pages_never_render_old_brand_or_raw_template_markers(client: TestClient, category_id: int) -> None:
    _batch(client, _product(client, category_id, "MILK-1"), -1)

    page = _page(client, "/")

    assert "FreshPrice" not in page
    assert "{{" not in page and "{%" not in page


# --- KPI cards ---


def test_kpi_cards_show_the_calculated_numbers(client: TestClient, category_id: int, db_session) -> None:
    milk = _product(client, category_id, "MILK-1")
    _product(client, category_id, "KEFIR-1")
    sleeping = _product(client, category_id, "OLD-1")
    client.delete(f"/api/v1/products/{sleeping}")  # inactive: not counted as an SKU
    _batch(client, milk, -1, quantity=4)  # expired
    _batch(client, milk, 2, quantity=10)  # critical
    healthy = _batch(client, milk, 30, quantity=20)
    movement_service.record_sale(db_session, milk, 5, today=TEST_TODAY)
    movement_service.record_write_off(db_session, healthy, quantity=2, reason="damaged", today=TEST_TODAY)

    page = _page(client, "/")

    assert _card(page, "kpi-active-skus").endswith(" 2 в каталоге")
    red = _card(page, "kpi-red-batches")
    assert " 2 " in red and "просрочено: 1" in red and "критично (до 3 дней): 1" in red
    # Stock on hand: expired 4 + critical 10 - 5 sold (FEFO takes it from the critical batch) + healthy 18.
    on_hand = 4 + (10 - 5) + (20 - 2)
    assert _money(on_hand * COST) in _card(page, "kpi-stock-value")
    assert f"{on_hand} шт." in _card(page, "kpi-stock-value")
    loss = _card(page, "kpi-expired-loss")
    assert _money(4 * COST) in loss and "4 шт." in loss
    sales = _card(page, "kpi-sales")
    assert _money(5 * PRICE) in sales and "5 шт." in sales
    assert _money(5 * (PRICE - COST)) in sales  # profit
    writeoffs = _card(page, "kpi-write-offs")
    assert _money(2 * COST) in writeoffs and "2 шт." in writeoffs


def test_red_alert_card_is_highlighted_only_when_there_is_something_to_fix(client: TestClient, category_id: int) -> None:
    assert "kpi-danger" not in _page(client, "/")

    _batch(client, _product(client, category_id, "MILK-1"), -1)

    assert "kpi-danger" in _page(client, "/")


# --- Requires attention ---


def test_attention_table_links_to_cards_and_shows_actions(client: TestClient, category_id: int) -> None:
    expired = _product(client, category_id, "EXP-1", name="Просроченный кефир")
    critical = _product(client, category_id, "CRIT-1", name="Хлеб на последний день")
    _batch(client, expired, -2, quantity=6)
    _batch(client, critical, 0, quantity=12)

    page = _page(client, "/")

    assert 'id="attention-table"' in page
    expired_row, critical_row = _row(page, expired), _row(page, critical)
    # Direct links to the product cards.
    assert f'href="/products/{expired}"' in expired_row and f'href="/products/{critical}"' in critical_row
    # Expired stock: loss shown, write-off quick action available, nothing to discount.
    assert "Просрочено" in expired_row and f"6 шт." in expired_row
    assert f'action="/dashboard/write-off-expired/{expired}"' in expired_row
    assert "Применить цену" not in expired_row
    # Critical stock: expires today, discount suggested and appliable, nothing to write off yet.
    assert "Критично" in critical_row and "истекает сегодня" in critical_row
    assert f'action="/products/{critical}/price/apply"' in critical_row
    # 50 % off would be 250.00, below the 300.00 cost, so the suggestion stops at the cost.
    assert 'name="suggested_price" value="30000"' in critical_row
    assert "Рекомендуем: " + _money(30000) in _squash(critical_row)
    assert "write-off-expired" not in critical_row
    # The expired product comes first.
    assert page.index(f'data-product-id="{expired}"') < page.index(f'data-product-id="{critical}"')


def test_attention_table_is_limited_to_ten_rows(client: TestClient, category_id: int) -> None:
    for number in range(12):
        _batch(client, _product(client, category_id, f"EXP-{number:02d}"), -1, quantity=number + 1)

    page = _page(client, "/")

    assert page.count("data-product-id=") == 10
    assert "Показано 10 из 12" in page
    assert 'id="attention-more"' in page
    assert "/batches?status_filter=alert" in page


def test_write_off_all_button_appears_only_with_expired_stock(client: TestClient, category_id: int) -> None:
    product_id = _product(client, category_id, "MILK-1")
    _batch(client, product_id, 2)
    assert 'id="write-off-all-form"' not in _page(client, "/")

    _batch(client, product_id, -1)

    page = _page(client, "/")
    assert 'id="write-off-all-form"' in page
    assert 'action="/movements/write-off-expired"' in page
    assert "Списать всю просрочку (1)" in page


# --- Quick actions ---


def test_quick_write_off_clears_the_expired_stock_and_returns_to_the_dashboard(
    client: TestClient, category_id: int
) -> None:
    milk = _product(client, category_id, "MILK-1")
    kefir = _product(client, category_id, "KEFIR-1")
    milk_batch = _batch(client, milk, -2, quantity=6)
    kefir_batch = _batch(client, kefir, -2, quantity=9)

    response = client.post(f"/dashboard/write-off-expired/{milk}", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"].endswith(f"/?msg=expired&n=1&units=6&loss={6 * COST}")
    assert client.get(f"/api/v1/batches/{milk_batch}").json()["quantity_on_hand"] == 0
    assert client.get(f"/api/v1/batches/{kefir_batch}").json()["quantity_on_hand"] == 9  # other products untouched
    movements = client.get("/api/v1/movements", params={"product_id": milk}).json()
    assert [(m["movement_type"], m["quantity"], m["reason"]) for m in movements] == [("write_off", 6, "expired")]

    page = _page(client, response.headers["location"])
    assert "Просрочка списана: партий — 1, единиц — 6" in page
    assert _money(6 * COST) in page
    assert f'data-product-id="{milk}"' not in page
    assert f'data-product-id="{kefir}"' in page


def test_quick_write_off_with_nothing_expired_is_harmless(client: TestClient, category_id: int) -> None:
    product_id = _product(client, category_id, "MILK-1")
    batch_id = _batch(client, product_id, 5, quantity=7)

    response = client.post(f"/dashboard/write-off-expired/{product_id}", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"].endswith("/?msg=expired_none")
    assert client.get(f"/api/v1/batches/{batch_id}").json()["quantity_on_hand"] == 7
    assert "списывать нечего" in _page(client, response.headers["location"])
    assert client.post("/dashboard/write-off-expired/987654", follow_redirects=False).status_code == 303
    assert client.post("/dashboard/write-off-expired/0", follow_redirects=False).status_code == 422


def test_quick_apply_price_uses_the_price_shown_on_the_dashboard(client: TestClient, category_id: int) -> None:
    product_id = _product(client, category_id, "CRIT-1")
    _batch(client, product_id, 1, quantity=10)
    page = _page(client, "/")
    row = _row(page, product_id)
    action = re.search(r'action="([^"]+/price/apply)"', row).group(1)
    shown = re.search(r'name="suggested_price" value="(\d+)"', row).group(1)

    response = client.post(action, data={"suggested_price": shown}, follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"].endswith(f"/products/{product_id}?msg=price_applied")
    assert client.get(f"/api/v1/products/{product_id}").json()["price_minor"] == 30000  # 500.00 - 40 %


@pytest.mark.parametrize("query", ["?msg=expired&n=abc&units=1&loss=2", "?msg=expired", "?msg=nope", "?n=1&units=1&loss=1"])
def test_message_parameters_from_the_address_bar_are_validated(client: TestClient, query: str) -> None:
    response = client.get("/" + query)

    assert response.status_code == 200
    assert 'id="dashboard-message"' not in response.text


# --- Lookup bar ---


def test_lookup_bar_opens_the_card_on_an_exact_barcode_or_sku(client: TestClient, category_id: int) -> None:
    product_id = _product(client, category_id, "MILK-1", barcode="4870001234567")

    by_barcode = client.get("/products/lookup", params={"code": "4870001234567"}, follow_redirects=False)
    by_sku = client.get("/products/lookup", params={"code": "milk-1"}, follow_redirects=False)

    assert by_barcode.status_code == by_sku.status_code == 303
    assert by_barcode.headers["location"].endswith(f"/products/{product_id}")
    assert by_sku.headers["location"].endswith(f"/products/{product_id}")


def test_lookup_bar_falls_back_to_the_filtered_product_list(client: TestClient, category_id: int) -> None:
    _product(client, category_id, "MILK-1", name="Молоко пастеризованное")
    _product(client, category_id, "KEFIR-1", name="Кефир")

    response = client.get("/products/lookup", params={"code": "молок"}, follow_redirects=True)

    assert response.status_code == 200
    assert response.url.path == "/products"
    assert "Молоко пастеризованное" in response.text and "Кефир<" not in response.text


# --- Navigation ---


@pytest.mark.parametrize(
    ("path", "active_href"),
    [("/", "/"), ("/products", "/products"), ("/batches", "/batches"), ("/movements", "/movements")],
)
def test_navigation_is_on_every_main_page_and_marks_the_current_one(client: TestClient, path: str, active_href: str) -> None:
    page = _page(client, path)

    nav = page.split('id="main-navbar"')[1].split("</nav>")[0]
    for href in ("/", "/products", "/batches", "/movements"):
        assert f'href="{href}"' in nav
    current = re.findall(r'<a class="nav-link active"\s+aria-current="page"\s+href="([^"]+)"', nav)
    assert current == [active_href]


def test_navigation_is_on_the_product_card_with_products_highlighted(client: TestClient, category_id: int) -> None:
    product_id = _product(client, category_id, "MILK-1")

    page = _page(client, f"/products/{product_id}")

    nav = page.split('id="main-navbar"')[1].split("</nav>")[0]
    for href in ("/", "/products", "/batches", "/movements"):
        assert f'href="{href}"' in nav
    assert re.findall(r'<a class="nav-link active"\s+aria-current="page"\s+href="([^"]+)"', nav) == ["/products"]


def test_compact_lookup_is_in_the_navbar_except_where_a_big_bar_exists(client: TestClient, category_id: int) -> None:
    product_id = _product(client, category_id, "MILK-1")

    for path in ("/batches", "/movements", f"/products/{product_id}", "/products/new"):
        page = _page(client, path)
        assert 'id="nav-lookup-form"' in page, path
        assert 'action="/products/lookup"' in page.split('id="nav-lookup-form"')[0].rsplit("<form", 1)[1], path
    for path in ("/", "/products"):
        page = _page(client, path)
        assert 'id="nav-lookup-form"' not in page, path
        assert page.count('id="lookup-form"') == 1, path
