"""Optional site password (STOCKLY_PASSWORD): sign-in page, cookie session, HTTP Basic for the API."""

import base64
import time
from collections.abc import Iterator
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from app import auth
from app.config import Settings
from app.main import create_app
from app.routers.web import auth as auth_routes

PASSWORD = "s3cret-пароль"


@pytest.fixture(autouse=True)
def _no_login_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auth_routes, "FAILED_LOGIN_DELAY_SECONDS", 0)


@pytest.fixture
def protected_client() -> Iterator[TestClient]:
    app = create_app(Settings(database_url="sqlite://", password=PASSWORD))
    with TestClient(app, follow_redirects=False) as client:
        yield client


@pytest.fixture
def signed_in(protected_client: TestClient) -> TestClient:
    response = protected_client.post("/login", data={"password": PASSWORD, "next": "/"})
    assert response.status_code == 303
    return protected_client


def _basic(password: str, user: str = "anyone") -> dict[str, str]:
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


# --------------------------------------------------------------------------- no password: nothing changes


def test_without_a_password_everything_is_open(client: TestClient) -> None:
    assert client.get("/").status_code == 200
    assert client.get("/api/v1/stores").status_code == 200
    assert "Выйти" not in client.get("/").text


def test_login_page_without_a_password_just_goes_home(client: TestClient) -> None:
    response = client.get("/login", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/"


# --------------------------------------------------------------------------- everything is locked


@pytest.mark.parametrize("path", ["/", "/products", "/batches", "/movements", "/stores", "/products/1", "/docs", "/openapi.json"])
def test_pages_redirect_to_the_login_page(protected_client: TestClient, path: str) -> None:
    response = protected_client.get(path)

    assert response.status_code == 303
    assert response.headers["location"] == f"/login?next={quote(path, safe='')}"


def test_the_requested_address_with_its_query_is_kept_for_after_signing_in(protected_client: TestClient) -> None:
    response = protected_client.get("/products?q=молоко&active=1")

    assert response.headers["location"].startswith("/login?next=%2Fproducts%3Fq%3D")
    login_page = protected_client.get(response.headers["location"])
    assert login_page.status_code == 200
    # The browser sends the query percent-encoded; it is carried through unchanged (HTML-escaped in the form).
    assert 'name="next" value="/products?q=%D0%BC%D0%BE%D0%BB%D0%BE%D0%BA%D0%BE&amp;active=1"' in login_page.text


@pytest.mark.parametrize("path", ["/api/v1/stores", "/api/v1/products", "/api/v1/batches", "/api/v1/movements"])
def test_api_answers_401_with_a_basic_challenge(protected_client: TestClient, path: str) -> None:
    response = protected_client.get(path)

    assert response.status_code == 401
    assert response.json()["error"] == "unauthorized"
    assert response.headers["www-authenticate"].startswith("Basic")


def test_writes_without_signing_in_change_nothing(protected_client: TestClient) -> None:
    api = protected_client.post("/api/v1/stores", json={"name": "Чужой магазин"})
    form = protected_client.post("/stores", data={"name": "Чужой магазин", "address": ""})
    switch = protected_client.post("/stores/switch", data={"store_id": "1", "next": "/"})

    assert api.status_code == 401
    assert form.status_code == 303 and form.headers["location"] == "/login"
    assert switch.status_code == 303 and switch.headers["location"] == "/login"
    stores = protected_client.get("/api/v1/stores", headers=_basic(PASSWORD)).json()
    assert [store["name"] for store in stores] == ["Демо-магазин"]


def test_store_header_is_not_looked_at_before_signing_in(protected_client: TestClient) -> None:
    response = protected_client.get("/api/v1/products", headers={"X-Store-Id": "999"})

    assert response.status_code == 401  # not 404 store_not_found: nothing is revealed


@pytest.mark.parametrize("path", ["/login", "/static/css/app.css", "/static/offline.html", "/manifest.json", "/sw.js", "/api/v1/health"])
def test_public_paths_stay_open(protected_client: TestClient, path: str) -> None:
    assert protected_client.get(path).status_code == 200


def test_login_page_is_russian_and_not_indexed(protected_client: TestClient) -> None:
    page = protected_client.get("/login").text

    assert '<html lang="ru">' in page
    assert "Пароль" in page and "Войти" in page
    assert 'type="password"' in page and "autocomplete=\"current-password\"" in page
    assert 'name="robots" content="noindex"' in page


# --------------------------------------------------------------------------- signing in and out


def test_wrong_password_is_rejected(protected_client: TestClient) -> None:
    response = protected_client.post("/login", data={"password": "nope", "next": "/products"})

    assert response.status_code == 401
    assert "Неверный логин или пароль." in response.text
    assert auth.AUTH_COOKIE_NAME not in response.cookies
    assert protected_client.get("/products").status_code == 303


def test_empty_password_is_rejected(protected_client: TestClient) -> None:
    assert protected_client.post("/login", data={"password": ""}).status_code == 401
    assert protected_client.post("/login", data={}).status_code == 401


def test_correct_password_opens_the_site_and_goes_to_the_requested_page(protected_client: TestClient) -> None:
    response = protected_client.post("/login", data={"password": PASSWORD, "next": "/products?q=a"})

    assert response.status_code == 303
    assert response.headers["location"] == "/products?q=a"
    cookie = response.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie and "path=/" in cookie
    assert "secure" not in cookie  # plain http, as in local development
    assert protected_client.get("/products").status_code == 200
    assert protected_client.get("/api/v1/stores").status_code == 200
    assert "Выйти" in protected_client.get("/").text


def test_cookie_is_secure_on_https() -> None:
    app = create_app(Settings(database_url="sqlite://", password=PASSWORD))
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as client:
        response = client.post("/login", data={"password": PASSWORD})

    assert "secure" in response.headers["set-cookie"].lower()


@pytest.mark.parametrize(
    "target",
    ["//evil.example/x", "https://evil.example/", "http://evil.example", "/\\evil.example", "javascript:alert(1)", "", "/login", "/login?next=/"],
)
def test_login_never_redirects_to_another_site(protected_client: TestClient, target: str) -> None:
    response = protected_client.post("/login", data={"password": PASSWORD, "next": target})

    assert response.status_code == 303
    assert response.headers["location"] == "/"


def test_already_signed_in_visitor_skips_the_login_page(signed_in: TestClient) -> None:
    response = signed_in.get("/login?next=/batches")

    assert response.status_code == 303 and response.headers["location"] == "/batches"


def test_logout_signs_out(signed_in: TestClient) -> None:
    assert signed_in.get("/products").status_code == 200

    response = signed_in.post("/logout")

    assert response.status_code == 303 and response.headers["location"] == "/login"
    signed_in.cookies.clear()  # the browser drops the expired cookie
    assert signed_in.get("/products").status_code == 303


def test_logout_needs_a_post(signed_in: TestClient) -> None:
    assert signed_in.get("/logout").status_code == 405  # a link or an image tag cannot sign anybody out


# --------------------------------------------------------------------------- HTTP Basic for scripts


def test_basic_auth_works_for_the_api_with_any_user_name(protected_client: TestClient) -> None:
    for user in ("anyone", "", "admin"):
        response = protected_client.get("/api/v1/stores", headers=_basic(PASSWORD, user))
        assert response.status_code == 200, user


def test_basic_auth_allows_writes(protected_client: TestClient) -> None:
    response = protected_client.post("/api/v1/stores", json={"name": "Магазин 2"}, headers=_basic(PASSWORD))

    assert response.status_code == 201


@pytest.mark.parametrize(
    "header",
    ["Basic !!!notbase64", "Basic " + base64.b64encode(b"no-colon").decode(), "Bearer abc", "Basic", ""],
)
def test_malformed_credentials_are_rejected(protected_client: TestClient, header: str) -> None:
    response = protected_client.get("/api/v1/stores", headers={"Authorization": header})

    assert response.status_code == 401


def test_wrong_basic_password_is_rejected(protected_client: TestClient) -> None:
    assert protected_client.get("/api/v1/stores", headers=_basic("wrong")).status_code == 401
    assert protected_client.get("/api/v1/stores", headers=_basic(PASSWORD + "x")).status_code == 401


# --------------------------------------------------------------------------- the session token


def test_token_roundtrip() -> None:
    token = auth.make_session_token("pw")

    assert auth.session_token_valid("pw", token)


def test_token_from_another_password_is_rejected() -> None:
    assert not auth.session_token_valid("new-password", auth.make_session_token("old-password"))


def test_expired_token_is_rejected() -> None:
    token = auth.make_session_token("pw", now=time.time() - auth.SESSION_SECONDS - 10)

    assert not auth.session_token_valid("pw", token)


def test_token_expiry_cannot_be_extended() -> None:
    *payload, expires, signature = auth.make_session_token("pw").split(".")

    assert not auth.session_token_valid("pw", ".".join([*payload, str(int(expires) + 10_000_000), signature]))


def test_tokens_of_the_previous_format_are_not_accepted() -> None:
    expires = int(time.time()) + 1000
    old_style = f"{expires}.{auth.hmac.new(b'pw', f'stockly-session-v1:{expires}'.encode(), 'sha256').hexdigest()}"

    assert not auth.session_token_valid("pw", old_style)


@pytest.mark.parametrize("token", [None, "", "abc", "123.", ".abc", "x.y", "9999999999.deadbeef", "-1.abc"])
def test_garbage_tokens_are_rejected(token: str | None) -> None:
    assert not auth.session_token_valid("pw", token)


def test_forged_cookie_does_not_open_the_site(protected_client: TestClient) -> None:
    protected_client.cookies.set(auth.AUTH_COOKIE_NAME, "9999999999.deadbeef")

    assert protected_client.get("/").status_code == 303


def test_cookie_made_with_another_password_does_not_open_the_site(protected_client: TestClient) -> None:
    protected_client.cookies.set(auth.AUTH_COOKIE_NAME, auth.make_session_token("another"))

    assert protected_client.get("/products").status_code == 303


# --------------------------------------------------------------------------- the app still works when signed in


def test_store_switching_still_works_when_signed_in(signed_in: TestClient) -> None:
    created = signed_in.post("/api/v1/stores", json={"name": "Магазин 2", "address": "ул. Тест"})
    assert created.status_code == 201

    page = signed_in.get("/stores")
    assert page.status_code == 200 and "Магазин 2" in page.text
    switched = signed_in.post("/stores/switch", data={"store_id": str(created.json()["id"]), "next": "/products"})
    assert switched.status_code == 303 and switched.headers["location"].endswith("/products")
