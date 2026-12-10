"""PWA (manifest, service worker, icons, offline page), mobile layout hooks and the camera barcode scanner UI."""

import re
import struct
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from tests.conftest import TEST_TODAY

THEME_COLOR = "#198754"
BARCODE = "4870400000063"

# Pages that use the compact navbar lookup (the dashboard and the product list have their own big bar).
NAVBAR_LOOKUP_PAGES = ["/products/new", "/batches", "/batches/new", "/movements"]
OWN_LOOKUP_PAGES = ["/", "/products"]


def _page(client: TestClient, path: str) -> str:
    response = client.get(path)
    assert response.status_code == 200, (path, response.status_code)
    return response.text.replace("http://testserver", "")


def _png_size(content: bytes) -> tuple[int, int]:
    assert content[:8] == b"\x89PNG\r\n\x1a\n"
    return struct.unpack(">II", content[16:24])


def _tag(page: str, pattern: str) -> str:
    """The first HTML start tag matching `pattern` (a regex applied inside the tag)."""
    match = re.search(rf"<[a-z]+\b[^>]*{pattern}[^>]*>", page)
    assert match, pattern
    return match.group(0)


def _scan_buttons(page: str) -> list[str]:
    return re.findall(r"<button\b[^>]*data-scan-target=[^>]*>", page)


def _attr(tag: str, name: str) -> str:
    match = re.search(rf'\b{name}="([^"]*)"', tag)
    assert match, (name, tag)
    return match.group(1)


def _form_containing(page: str, marker: str) -> str:
    """The <form>...</form> block that contains `marker`."""
    for form in re.findall(r"<form\b.*?</form>", page, re.S):
        if marker in form:
            return form
    raise AssertionError(f"no form contains {marker!r}")


@pytest.fixture
def product_id(client: TestClient) -> int:
    """One product with a barcode, an expired and a critical batch and a sale, so every table has rows."""
    category = client.post("/api/v1/categories", json={"name": "Снеки", "max_discount_percent": 30})
    assert category.status_code == 201, category.text
    product = client.post(
        "/api/v1/products",
        json={"sku": "SNACK-1", "name": "Вафли", "category_id": category.json()["id"], "price_minor": 48000,
              "barcode": BARCODE, "market_price_minor": 50000},
    )
    assert product.status_code == 201, product.text
    pid = product.json()["id"]
    for days_left in (-2, 2):
        batch = client.post(
            "/api/v1/batches",
            json={"product_id": pid, "received_date": (TEST_TODAY - timedelta(days=30)).isoformat(),
                  "expiration_date": (TEST_TODAY + timedelta(days=days_left)).isoformat(),
                  "quantity_received": 10, "unit_cost_minor": 32000},
        )
        assert batch.status_code == 201, batch.text
    sale = client.post("/api/v1/movements/sales", json={"product_id": pid, "quantity": 1})
    assert sale.status_code == 201, sale.text
    return pid


# --------------------------------------------------------------------------- manifest


def test_manifest_is_served_as_web_app_manifest(client: TestClient) -> None:
    response = client.get("/manifest.json")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/manifest+json")
    assert response.headers["cache-control"] == "no-cache"


def test_manifest_has_the_fields_needed_to_install(client: TestClient) -> None:
    manifest = client.get("/manifest.json").json()

    assert manifest["name"] == "Stockly"
    assert manifest["short_name"] == "Stockly"
    assert re.search(r"[А-Яа-яЁё]{4,}", manifest["description"])  # Russian
    assert manifest["lang"] == "ru"
    assert manifest["display"] == "standalone"
    assert manifest["start_url"] == "/"
    assert manifest["scope"] == "/"
    assert manifest["theme_color"] == THEME_COLOR
    assert re.fullmatch(r"#[0-9a-f]{6}", manifest["background_color"])


def test_manifest_icons_exist_with_declared_type_and_size(client: TestClient) -> None:
    icons = client.get("/manifest.json").json()["icons"]

    declared = {(icon["sizes"], icon.get("purpose", "any")) for icon in icons}
    assert {("192x192", "any"), ("512x512", "any"), ("512x512", "maskable")} <= declared
    for icon in icons:
        response = client.get(icon["src"])
        assert response.status_code == 200, icon["src"]
        assert response.headers["content-type"].startswith(icon["type"]), icon["src"]
        if icon["type"] == "image/png":
            width, height = _png_size(response.content)
            assert f"{width}x{height}" == icon["sizes"], icon["src"]
        else:
            assert response.content.lstrip().startswith(b"<svg")


def test_apple_touch_icon_and_favicon_are_served(client: TestClient) -> None:
    page = _page(client, "/")

    for rel, size in (("apple-touch-icon", 180), ("icon", 32)):
        href = _attr(_tag(page, rf'rel="{rel}"[^>]*type="image/png"' if rel == "icon" else rf'rel="{rel}"'), "href")
        response = client.get(href)
        assert response.status_code == 200, href
        assert _png_size(response.content) == (size, size)


# --------------------------------------------------------------------------- service worker


def _service_worker(client: TestClient) -> str:
    response = client.get("/sw.js")
    assert response.status_code == 200
    return response.text


def test_service_worker_is_served_from_the_root_as_javascript(client: TestClient) -> None:
    response = client.get("/sw.js")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/javascript")
    assert response.headers["cache-control"] == "no-cache"
    assert "addEventListener(\"fetch\"" in response.text


def test_service_worker_never_touches_mutations_or_api_data(client: TestClient) -> None:
    sw = _service_worker(client)

    fetch_handler = sw.split('addEventListener("fetch"', 1)[1].split("\n});", 1)[0]
    # Before anything else, every non-GET request (sale, write-off, price, receipt) is let through untouched.
    statements = [line.strip() for line in fetch_handler.splitlines() if line.strip()]
    assert statements[1] == "const request = event.request;"
    assert statements[2].startswith('if (request.method !== "GET") return;')
    assert fetch_handler.index('request.method !== "GET"') < fetch_handler.index("respondWith")
    assert 'if (url.pathname.startsWith("/api/")) return;' in fetch_handler
    assert "if (url.origin !== self.location.origin) return;" in fetch_handler


def test_service_worker_caches_only_static_files(client: TestClient) -> None:
    sw = _service_worker(client)

    # Exactly one place writes to the cache, and it is only used for /static/ requests.
    assert sw.count("cache.put(") == 1
    assert sw.count("respondWith(staleWhileRevalidate(") == 1
    assert re.search(r'startsWith\("/static/"\)\) \{\s+event\.respondWith\(staleWhileRevalidate\(event, request\)\)', sw)
    # Pages always come from the network; the cache only supplies the offline notice.
    page_handler = sw.split("async function pageFromNetwork", 1)[1].split("\n}\n", 1)[0]
    assert "return await fetch(request);" in page_handler
    assert "cache.match(OFFLINE_URL)" in page_handler
    assert "cache.put" not in page_handler


def test_service_worker_precaches_only_existing_static_files(client: TestClient) -> None:
    sw = _service_worker(client)

    offline_url = re.search(r'const OFFLINE_URL = "([^"]+)";', sw).group(1)
    block = re.search(r"const PRECACHE_URLS = \[(.*?)\];", sw, re.S).group(1)
    urls = re.findall(r'"([^"]+)"', block)
    assert "OFFLINE_URL" in block and urls
    for url in [offline_url, *urls]:
        assert url.startswith("/static/"), url
        assert client.get(url).status_code == 200, url


def test_offline_page_is_static_and_russian(client: TestClient) -> None:
    response = client.get("/static/offline.html")

    assert response.status_code == 200
    page = response.text
    assert '<html lang="ru">' in page
    assert "Нет соединения с сервером" in page
    assert "Обновить" in page
    assert "₸" not in page  # never shows (stale) prices or stock


# --------------------------------------------------------------------------- PWA tags in every page


@pytest.mark.parametrize("path", [*OWN_LOOKUP_PAGES, *NAVBAR_LOOKUP_PAGES, "card", "edit"])
def test_pages_link_the_manifest_and_mobile_tags(client: TestClient, product_id: int, path: str) -> None:
    path = {"card": f"/products/{product_id}", "edit": f"/products/{product_id}/edit"}.get(path, path)
    page = _page(client, path)

    assert page.startswith("<!doctype html>")
    viewport = _attr(_tag(page, r'name="viewport"'), "content")
    assert "width=device-width" in viewport and "initial-scale=1" in viewport and "viewport-fit=cover" in viewport
    assert _attr(_tag(page, r'rel="manifest"'), "href") == "/manifest.json"
    assert _attr(_tag(page, r'name="theme-color"'), "content") == THEME_COLOR
    assert _attr(_tag(page, r'name="apple-mobile-web-app-capable"'), "content") == "yes"
    assert _attr(_tag(page, r'name="apple-mobile-web-app-title"'), "content") == "Stockly"
    assert 'rel="apple-touch-icon"' in page
    # Service worker registration script, pointing at the root-scoped worker.
    assert _attr(_tag(page, r'src="/static/js/pwa\.js"'), "data-sw-url") == "/sw.js"
    # Scanner script loads after Bootstrap (it uses bootstrap.Modal); the modal is on the page exactly once.
    assert page.index("bootstrap.bundle.min.js") < page.index("/static/js/scanner.js")
    assert page.count('id="scanner-modal"') == 1


def test_theme_color_matches_the_manifest(client: TestClient) -> None:
    manifest = client.get("/manifest.json").json()

    assert _attr(_tag(_page(client, "/"), r'name="theme-color"'), "content") == manifest["theme_color"]


def test_pwa_assets_do_not_shadow_existing_routes(client: TestClient) -> None:
    assert client.get("/").status_code == 200
    assert client.get("/api/v1/health").status_code in (200, 404)  # unaffected either way
    assert client.post("/sw.js").status_code == 405
    assert client.post("/manifest.json").status_code == 405


# --------------------------------------------------------------------------- scanner UI


def test_scanner_modal_has_russian_ui_and_a_manual_fallback(client: TestClient) -> None:
    page = _page(client, "/")
    modal = page.split('id="scanner-modal"', 1)[1].split("</div>\n</div>\n</div>", 1)[0]

    assert "Сканирование штрихкода" in modal
    assert 'id="scanner-region"' in modal
    assert 'id="scanner-error"' in modal and 'role="alert"' in modal
    assert 'id="scanner-manual"' in modal and "Ввести вручную или USB-сканером" in modal
    assert 'aria-label="Закрыть"' in modal


def test_scanner_library_is_vendored_and_served(client: TestClient) -> None:
    page = _page(client, "/")
    library_url = _attr(_tag(page, r'id="scanner-modal"'), "data-library-url")

    assert library_url == "/static/vendor/html5-qrcode/html5-qrcode.min.js"
    response = client.get(library_url)
    assert response.status_code == 200
    assert "__Html5QrcodeLibrary__" in response.text
    assert client.get("/static/vendor/html5-qrcode/LICENSE").status_code == 200
    # Loaded only when the scanner is opened, not on every page load.
    assert f'<script src="{library_url}"' not in page


def test_scanner_script_handles_missing_camera_permission_and_https(client: TestClient) -> None:
    response = client.get("/static/js/scanner.js")

    assert response.status_code == 200
    js = response.text
    assert "window.isSecureContext" in js
    assert "navigator.mediaDevices" in js and "getUserMedia" in js
    assert "useBarCodeDetectorIfSupported: true" in js  # native BarcodeDetector where available
    for key, text in (
        ("insecure", "Камера доступна только по защищённому адресу (https://)"),
        ("unsupported", "Этот браузер не даёт доступ к камере"),
        ("denied", "Нет разрешения на камеру"),
        ("noCamera", "Камера не найдена"),
        ("loadFailed", "Не удалось загрузить модуль сканера"),
    ):
        assert f"{key}: " in js and text in js, key
    assert "requestSubmit" in js  # submits the lookup form like a typed code


@pytest.mark.parametrize("path", OWN_LOOKUP_PAGES)
def test_big_lookup_bars_have_a_scan_button_that_submits_the_lookup(client: TestClient, path: str) -> None:
    page = _page(client, path)
    form = _form_containing(page, 'id="lookup-code"')

    assert 'action="/products/lookup"' in form and 'method="get"' in form
    assert 'name="code"' in _tag(form, r'id="lookup-code"')
    buttons = _scan_buttons(form)
    assert len(buttons) == 1
    assert _attr(buttons[0], "data-scan-target") == "lookup-code"
    assert _attr(buttons[0], "data-scan-submit") == "true"
    assert _attr(buttons[0], "type") == "button"  # never submits the form by itself
    assert "Сканировать штрихкод" in form
    # No duplicate scan button in the header on these pages.
    assert "nav-lookup-code" not in page


@pytest.mark.parametrize("path", NAVBAR_LOOKUP_PAGES)
def test_navbar_lookup_has_scan_buttons_on_other_pages(client: TestClient, path: str) -> None:
    page = _page(client, path)
    form = _form_containing(page, 'id="nav-lookup-code"')

    assert 'action="/products/lookup"' in form
    targets = [(_attr(b, "data-scan-target"), _attr(b, "data-scan-submit")) for b in _scan_buttons(page)
               if "nav-lookup-code" in b]
    # One in the (collapsible) navbar form, one always visible in the header on phones.
    assert targets == [("nav-lookup-code", "true"), ("nav-lookup-code", "true")]
    header_button = [b for b in _scan_buttons(page) if "d-lg-none" in b]
    assert len(header_button) == 1 and 'aria-label="Сканировать штрихкод"' in header_button[0]


@pytest.mark.parametrize("path", ["/products/new", "edit"])
def test_product_form_scan_fills_the_barcode_without_submitting(client: TestClient, product_id: int, path: str) -> None:
    path = f"/products/{product_id}/edit" if path == "edit" else path
    page = _page(client, path)

    buttons = [b for b in _scan_buttons(page) if 'data-scan-target="barcode"' in b]
    assert len(buttons) == 1
    assert _attr(buttons[0], "data-scan-submit") == "false"
    assert 'name="barcode"' in _tag(page, r'id="barcode"')


@pytest.mark.parametrize("path", [*OWN_LOOKUP_PAGES, *NAVBAR_LOOKUP_PAGES, "card", "edit"])
def test_every_scan_button_points_at_an_input_on_the_page(client: TestClient, product_id: int, path: str) -> None:
    path = {"card": f"/products/{product_id}", "edit": f"/products/{product_id}/edit"}.get(path, path)
    page = _page(client, path)

    for button in _scan_buttons(page):
        target = _attr(button, "data-scan-target")
        assert re.search(rf'<input\b[^>]*\bid="{target}"', page), (path, target)
        if _attr(button, "data-scan-submit") == "true":
            assert 'action="/products/lookup"' in _form_containing(page, f'id="{target}"')


def test_scanned_barcode_goes_through_the_existing_lookup(client: TestClient, product_id: int) -> None:
    """What the scanner submits: GET /products/lookup?code=<barcode> — an exact match opens the card."""
    exact = client.get("/products/lookup", params={"code": BARCODE}, follow_redirects=False)
    assert exact.status_code == 303
    assert exact.headers["location"].endswith(f"/products/{product_id}")

    unknown = client.get("/products/lookup", params={"code": "4600000000000"}, follow_redirects=False)
    assert unknown.status_code == 303
    assert "/products?" in unknown.headers["location"] and "q=4600000000000" in unknown.headers["location"]


# --------------------------------------------------------------------------- mobile layout


@pytest.mark.parametrize("path", ["/", "/products", "/batches", "/movements", "card"])
def test_data_tables_stack_on_phones_with_a_label_per_cell(client: TestClient, product_id: int, path: str) -> None:
    path = f"/products/{product_id}" if path == "card" else path
    page = _page(client, path)

    tables = re.findall(r"<table\b.*?</table>", page, re.S)
    assert tables, path
    for table in tables:
        assert "table-stack" in _tag(table, r'class="table')
        headers = [re.sub(r"<[^>]+>", "", th).strip() for th in re.findall(r"<th\b[^>]*>(.*?)</th>", table, re.S)]
        body = table.split("<tbody>", 1)[1]
        cells = re.findall(r"<td\b[^>]*>", body)
        assert cells, path
        for cell in cells:
            assert "data-label=" in cell or "stack-actions" in cell, (path, cell)
            if "data-label=" in cell:
                assert _attr(cell, "data-label") in headers, (path, cell)


def test_mobile_css_is_served(client: TestClient) -> None:
    css = client.get("/static/css/app.css").text

    assert "@media (max-width: 575.98px)" in css
    assert ".table-stack > thead" in css and "content: attr(data-label)" in css
    assert "@media (pointer: coarse)" in css and "min-height: 2.75rem" in css  # ~44 px tap targets
    assert "env(safe-area-inset-top)" in css  # installed app on notched phones
    assert ".form-control-sm" in css and "font-size: 1rem" in css  # no iOS zoom on focus


def test_main_actions_are_on_the_pages_for_the_phone_layout(client: TestClient, product_id: int) -> None:
    card = _page(client, f"/products/{product_id}")
    for form_id in ("sale-form", "write-off-form", "apply-price-form"):
        assert f'id="{form_id}"' in card, form_id
    assert 'id="dashboard-actions"' in _page(client, "/")
    assert 'id="write-off-expired"' in _page(client, "/movements")
    batch_form = _page(client, "/batches/new")
    assert 'class="d-flex flex-column flex-sm-row gap-2"' in batch_form


# --------------------------------------------------------------------------- updates reach the browser


def test_service_worker_cache_name_carries_the_build_version(client: TestClient) -> None:
    sw = _service_worker(client)

    assert "__BUILD_VERSION__" not in sw  # replaced by the server
    version = re.search(r'const CACHE_NAME = CACHE_PREFIX \+ "([0-9a-f]{12})";', sw)
    assert version is not None
    assert client.get("/sw.js").text == sw  # stable between requests of one deploy


def test_service_worker_precaches_fresh_copies_and_revalidates(client: TestClient) -> None:
    sw = _service_worker(client)

    assert 'new Request(url, { cache: "reload" })' in sw  # a new version never precaches HTTP-cached old files
    assert 'fetch(request, { cache: "no-cache" })' in sw  # static files are revalidated, not trusted blindly
    assert 'key.startsWith(CACHE_PREFIX) && key !== CACHE_NAME' in sw  # the previous version's cache is deleted


def test_build_version_changes_when_a_static_file_changes(tmp_path, monkeypatch) -> None:
    from app.routers.web import pwa

    static = tmp_path / "static"
    static.mkdir()
    (static / "app.css").write_text("body { color: black; }")
    monkeypatch.setattr(pwa, "STATIC_DIR", static)

    pwa.build_version.cache_clear()
    before = pwa.build_version()
    assert pwa.build_version() == before

    (static / "app.css").write_text("body { color: green; }")
    pwa.build_version.cache_clear()
    assert pwa.build_version() != before
    pwa.build_version.cache_clear()  # do not leak the temporary directory into other tests


def test_manifest_and_service_worker_are_never_cached_by_the_browser(client: TestClient) -> None:
    for path in ("/manifest.json", "/sw.js"):
        assert client.get(path).headers["cache-control"] == "no-cache", path
