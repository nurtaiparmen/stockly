"""Store sign-in: a session bound to one store_id.

The owner signs in with STOCKLY_PASSWORD and sees every store. A store signs in with its own login and
password: every request then works in that store only, other stores are refused (403) or not found (404),
and their names never appear anywhere.
"""

import base64
import time
from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import auth
from app.config import Settings
from app.dependencies import STORE_COOKIE_NAME, get_today
from app.main import create_app
from app.models import Store
from app.routers.web import auth as auth_routes
from app.schemas.stores import StoreCredentials
from app.services import stores as stores_service
from tests.conftest import TEST_TODAY

OWNER_PASSWORD = "owner-пароль-1"
LOGIN_A = "abay-12"
PASSWORD_A = "магазин-А-2026"
LOGIN_B = "magnum"
PASSWORD_B = "магазин-Б-2026"
STORE_A = "Магазин Абая"
STORE_B = "Магнум Алмалы"


@pytest.fixture(autouse=True)
def _no_login_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auth_routes, "FAILED_LOGIN_DELAY_SECONDS", 0)


def _basic(user: str, password: str) -> dict[str, str]:
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()}


OWNER = _basic("owner", OWNER_PASSWORD)


@pytest.fixture
def protected_app() -> FastAPI:
    application = create_app(Settings(database_url="sqlite://", password=OWNER_PASSWORD))
    application.dependency_overrides[get_today] = lambda: TEST_TODAY
    return application


@pytest.fixture
def owner(protected_app: FastAPI) -> Iterator[TestClient]:
    """Owner's client (HTTP Basic); the only one that runs the app's startup."""
    with TestClient(protected_app, follow_redirects=False) as client:
        yield client


@pytest.fixture
def stores(owner: TestClient) -> dict[str, int]:
    """Two stores with sign-in and one product each, plus the default «Демо-магазин» without sign-in."""
    ids = {}
    for name, login, password, product in (
        (STORE_A, LOGIN_A, PASSWORD_A, "Кефир Абая"),
        (STORE_B, LOGIN_B, PASSWORD_B, "Кефир Магнума"),
    ):
        store_id = owner.post("/api/v1/stores", json={"name": name}, headers=OWNER).json()["id"]
        response = owner.put(
            f"/api/v1/stores/{store_id}/credentials", json={"login": login, "password": password}, headers=OWNER
        )
        assert response.status_code == 200, response.text
        ids[name] = store_id
        header = {**OWNER, "X-Store-Id": str(store_id)}
        category = owner.post("/api/v1/categories", json={"name": "Молочные", "max_discount_percent": 50}, headers=header)
        category_id = category.json()["id"] if category.status_code == 201 else 1
        created = owner.post(
            "/api/v1/products",
            json={"sku": "KEF-1", "name": product, "category_id": category_id, "price_minor": 45000},
            headers=header,
        )
        assert created.status_code == 201, created.text
        ids[product] = created.json()["id"]
        batch = owner.post(
            "/api/v1/batches",
            json={
                "product_id": created.json()["id"], "received_date": "2026-11-25", "expiration_date": "2026-12-20",
                "quantity_received": 10, "unit_cost_minor": 30000,
            },
            headers=header,
        )
        assert batch.status_code == 201, batch.text
        ids[f"batch:{product}"] = batch.json()["id"]
    return ids


def _sign_in(protected_app: FastAPI, login: str, password: str) -> TestClient:
    client = TestClient(protected_app, follow_redirects=False)
    response = client.post("/login", data={"login": login, "password": password, "next": "/"})
    assert response.status_code == 303, response.text
    return client


@pytest.fixture
def store_a(protected_app: FastAPI, stores: dict[str, int]) -> TestClient:
    return _sign_in(protected_app, LOGIN_A, PASSWORD_A)


# --------------------------------------------------------------------------- signing in


def test_login_page_asks_for_a_store_login_and_a_password(owner: TestClient) -> None:
    page = owner.get("/login").text

    assert 'name="login"' in page and 'autocomplete="username"' in page
    assert 'name="password"' in page and 'autocomplete="current-password"' in page
    assert "Логин магазина" in page and "Владелец оставляет поле пустым." in page


def test_a_store_signs_in_and_lands_in_its_own_store(protected_app: FastAPI, stores: dict[str, int]) -> None:
    client = TestClient(protected_app, follow_redirects=False)
    client.cookies.set(STORE_COOKIE_NAME, str(stores[STORE_B]))  # someone else's choice left on the device

    response = client.post("/login", data={"login": LOGIN_A, "password": PASSWORD_A, "next": "/products"})

    assert response.status_code == 303 and response.headers["location"] == "/products"
    cookies = response.headers.get_list("set-cookie")
    assert any(c.startswith(f"{auth.AUTH_COOKIE_NAME}=v2.store.{stores[STORE_A]}.") for c in cookies)
    assert any(c.startswith(f"{STORE_COOKIE_NAME}=") and "Max-Age=0" in c for c in cookies)
    assert client.get("/api/v1/stores/current").json()["id"] == stores[STORE_A]


def test_the_store_login_ignores_case_and_surrounding_spaces(protected_app: FastAPI, stores: dict[str, int]) -> None:
    client = _sign_in(protected_app, "  ABAY-12 ", PASSWORD_A)

    assert client.get("/api/v1/stores/current").json()["name"] == STORE_A


@pytest.mark.parametrize(
    ("login", "password"),
    [(LOGIN_A, "wrong-password"), (LOGIN_A, PASSWORD_B), ("nobody", PASSWORD_A), (LOGIN_A, ""), (LOGIN_A, OWNER_PASSWORD)],
)
def test_wrong_store_credentials_get_one_and_the_same_answer(
    protected_app: FastAPI, stores: dict[str, int], login: str, password: str
) -> None:
    client = TestClient(protected_app, follow_redirects=False)

    response = client.post("/login", data={"login": login, "password": password, "next": "/"})

    assert response.status_code == 401
    assert "Неверный логин или пароль." in response.text
    assert f'value="{login}"' in response.text  # the login is kept, the password never is
    assert password not in response.text or not password
    assert auth.AUTH_COOKIE_NAME not in response.cookies
    assert client.get("/").status_code == 303


def test_a_store_without_sign_in_cannot_be_entered(protected_app: FastAPI, owner: TestClient, stores: dict[str, int]) -> None:
    owner.delete(f"/api/v1/stores/{stores[STORE_B]}/credentials", headers=OWNER)

    response = TestClient(protected_app).post("/login", data={"login": LOGIN_B, "password": PASSWORD_B})

    assert response.status_code == 401


def test_the_owner_still_signs_in_with_an_empty_login(protected_app: FastAPI, stores: dict[str, int]) -> None:
    client = _sign_in(protected_app, "", OWNER_PASSWORD)

    assert len(client.get("/api/v1/stores").json()) == 3
    assert 'id="store-switcher"' in client.get("/").text


def test_store_sign_in_cookie_is_secure_on_https(protected_app: FastAPI, stores: dict[str, int]) -> None:
    client = TestClient(protected_app, base_url="https://testserver", follow_redirects=False)

    response = client.post("/login", data={"login": LOGIN_A, "password": PASSWORD_A})

    cookie = next(c for c in response.headers.get_list("set-cookie") if c.startswith(auth.AUTH_COOKIE_NAME))
    assert "secure" in cookie.lower() and "httponly" in cookie.lower() and "samesite=lax" in cookie.lower()


def test_without_site_protection_store_logins_do_nothing(client: TestClient, db_session) -> None:  # noqa: ANN001
    stores_service.set_store_credentials(db_session, 1, StoreCredentials(login=LOGIN_A, password=PASSWORD_A))

    response = client.post("/login", data={"login": LOGIN_A, "password": PASSWORD_A}, follow_redirects=False)

    assert response.status_code == 303 and auth.AUTH_COOKIE_NAME not in response.cookies
    assert client.get("/stores").status_code == 200  # still everybody is the owner, as before


# --------------------------------------------------------------------------- one store only


def test_other_stores_never_appear_on_any_page(store_a: TestClient, stores: dict[str, int]) -> None:
    pages = ["/", "/products", "/batches", "/batches/new", "/movements", f"/products/{stores['Кефир Абая']}"]
    for path in pages:
        page = store_a.get(path)
        assert page.status_code == 200, path
        assert STORE_A in page.text, path
        for hidden in (STORE_B, "Демо-магазин", "Кефир Магнума"):
            assert hidden not in page.text, (path, hidden)
        assert 'id="store-switcher"' not in page.text and 'id="store-badge"' in page.text, path
        assert "Новый магазин" not in page.text and "Все магазины" not in page.text, path
        assert 'id="logout-form"' in page.text, path


def test_the_api_lists_only_the_signed_in_store(store_a: TestClient, stores: dict[str, int]) -> None:
    listed = store_a.get("/api/v1/stores").json()

    assert [store["name"] for store in listed] == [STORE_A]
    assert store_a.get("/api/v1/stores/current").json()["id"] == stores[STORE_A]
    assert [p["name"] for p in store_a.get("/api/v1/products").json()] == ["Кефир Абая"]


def test_the_store_cookie_cannot_move_a_store_sign_in(store_a: TestClient, stores: dict[str, int]) -> None:
    store_a.cookies.set(STORE_COOKIE_NAME, str(stores[STORE_B]))

    assert store_a.get("/api/v1/stores/current").json()["id"] == stores[STORE_A]
    assert "Кефир Магнума" not in store_a.get("/products").text


def test_the_store_header_may_only_name_the_own_store(store_a: TestClient, stores: dict[str, int]) -> None:
    own = store_a.get("/api/v1/products", headers={"X-Store-Id": str(stores[STORE_A])})
    assert own.status_code == 200

    for other in (str(stores[STORE_B]), "1", "999"):  # another store, the demo store, no store at all: the same 403
        response = store_a.get("/api/v1/products", headers={"X-Store-Id": other})
        assert response.status_code == 403 and response.json()["error"] == "store_forbidden", other
        write = store_a.post(
            "/api/v1/movements/sales", json={"product_id": stores["Кефир Магнума"], "quantity": 1}, headers={"X-Store-Id": other}
        )
        assert write.status_code == 403, other
    bad = store_a.get("/api/v1/products", headers={"X-Store-Id": "abc"})
    assert bad.status_code == 422 and bad.json()["error"] == "invalid_store_id"


def test_records_of_another_store_are_not_found(store_a: TestClient, owner: TestClient, stores: dict[str, int]) -> None:
    product_b = stores["Кефир Магнума"]
    batch_b = stores["batch:Кефир Магнума"]

    assert store_a.get(f"/products/{product_b}").status_code == 404
    assert store_a.get(f"/products/{product_b}/edit").status_code == 404
    assert store_a.get(f"/api/v1/products/{product_b}").status_code == 404
    assert store_a.get(f"/api/v1/products/{product_b}/pricing").status_code == 404
    assert store_a.get(f"/api/v1/batches/{batch_b}").status_code == 404
    assert store_a.post("/api/v1/movements/sales", json={"product_id": product_b, "quantity": 1}).status_code == 404
    assert store_a.post(f"/products/{product_b}/sale", data={"quantity": "1"}).status_code == 404
    assert store_a.post("/movements/write-off", data={"batch_id": str(batch_b), "reason": "damaged"}).status_code == 404
    store_b_batch = owner.get(f"/api/v1/batches/{batch_b}", headers={**OWNER, "X-Store-Id": str(stores[STORE_B])})
    assert store_b_batch.json()["quantity_on_hand"] == 10  # nothing was sold or written off


def test_what_a_store_records_stays_in_that_store(store_a: TestClient, owner: TestClient, stores: dict[str, int]) -> None:
    sale = store_a.post("/movements/sale", data={"product_id": str(stores["Кефир Абая"]), "quantity": "2"})
    assert sale.status_code == 303

    as_store_a = owner.get("/api/v1/movements", headers={**OWNER, "X-Store-Id": str(stores[STORE_A])}).json()
    as_store_b = owner.get("/api/v1/movements", headers={**OWNER, "X-Store-Id": str(stores[STORE_B])}).json()
    assert [m["quantity"] for m in as_store_a] == [2] and as_store_b == []


def test_the_stores_section_is_closed_to_a_store(store_a: TestClient, owner: TestClient, stores: dict[str, int]) -> None:
    page = store_a.get("/stores")
    assert page.status_code == 403
    assert "Нет доступа" in page.text and STORE_B not in page.text and "Демо-магазин" not in page.text

    assert store_a.post("/stores", data={"name": "Мой новый", "address": ""}).status_code == 403
    assert store_a.post("/api/v1/stores", json={"name": "Мой новый"}).json()["error"] == "store_forbidden"
    assert store_a.post(
        f"/stores/{stores[STORE_A]}/credentials", data={"login": "hijack", "password": "12345678"}
    ).status_code == 403
    assert store_a.post(f"/stores/{stores[STORE_B]}/credentials/delete").status_code == 403
    assert store_a.put(
        f"/api/v1/stores/{stores[STORE_B]}/credentials", json={"login": "hijack", "password": "12345678"}
    ).status_code == 403
    assert store_a.delete(f"/api/v1/stores/{stores[STORE_B]}/credentials").status_code == 403
    names = [store["name"] for store in owner.get("/api/v1/stores", headers=OWNER).json()]
    assert "Мой новый" not in names
    assert {s["login"] for s in owner.get("/api/v1/stores", headers=OWNER).json()} == {None, LOGIN_A, LOGIN_B}


@pytest.mark.parametrize("target", ["other", "demo", "999", "abc", ""])
def test_switching_to_another_store_is_forbidden(store_a: TestClient, stores: dict[str, int], target: str) -> None:
    store_id = {"other": str(stores[STORE_B]), "demo": "1"}.get(target, target)

    response = store_a.post("/stores/switch", data={"store_id": store_id, "next": "/products"})

    assert response.status_code == 403
    assert STORE_B not in response.text
    assert store_a.get("/api/v1/stores/current").json()["id"] == stores[STORE_A]


def test_switching_to_the_own_store_is_a_harmless_redirect(store_a: TestClient, stores: dict[str, int]) -> None:
    response = store_a.post("/stores/switch", data={"store_id": str(stores[STORE_A]), "next": "/products"})

    assert response.status_code == 303 and response.headers["location"] == "/products"


# --------------------------------------------------------------------------- HTTP Basic for scripts


def test_basic_auth_with_a_store_login_is_bound_to_that_store(owner: TestClient, stores: dict[str, int]) -> None:
    headers = _basic(LOGIN_B, PASSWORD_B)
    bare = TestClient(owner.app)

    assert [s["name"] for s in bare.get("/api/v1/stores", headers=headers).json()] == [STORE_B]
    assert [p["name"] for p in bare.get("/api/v1/products", headers=headers).json()] == ["Кефир Магнума"]
    forbidden = bare.get("/api/v1/products", headers={**headers, "X-Store-Id": str(stores[STORE_A])})
    assert forbidden.status_code == 403
    assert bare.get("/api/v1/products", headers=_basic(LOGIN_B, PASSWORD_A)).status_code == 401
    assert bare.get("/api/v1/products", headers=_basic("", PASSWORD_B)).status_code == 401


def test_owner_basic_auth_still_works_with_any_user_name(owner: TestClient, stores: dict[str, int]) -> None:
    bare = TestClient(owner.app)
    for user in ("", "anyone", LOGIN_A):  # even a store's login: the owner's password wins
        assert len(bare.get("/api/v1/stores", headers=_basic(user, OWNER_PASSWORD)).json()) == 3, user


# --------------------------------------------------------------------------- signing out


def test_logout_clears_the_session_and_the_store_choice(store_a: TestClient) -> None:
    response = store_a.post("/logout")

    assert response.status_code == 303 and response.headers["location"] == "/login"
    assert response.headers["cache-control"] == "no-store"
    cookies = response.headers.get_list("set-cookie")
    for name in (auth.AUTH_COOKIE_NAME, STORE_COOKIE_NAME):
        assert any(c.startswith(f"{name}=") and "Max-Age=0" in c and "Path=/" in c for c in cookies), name
    assert auth.AUTH_COOKIE_NAME not in store_a.cookies  # the client applied the deletion
    assert store_a.get("/products").status_code == 303
    assert store_a.get("/api/v1/products").status_code == 401


def test_signed_in_pages_are_never_cached(store_a: TestClient) -> None:
    for path in ("/", "/products", "/api/v1/products", "/api/v1/stores/current"):
        assert store_a.get(path).headers["cache-control"] == "no-store", path
    assert "no-cache" in store_a.get("/sw.js").headers["cache-control"]  # public files keep their own rules


def test_a_new_store_password_signs_the_old_devices_out(protected_app: FastAPI, owner: TestClient, store_a: TestClient, stores: dict[str, int]) -> None:
    assert store_a.get("/products").status_code == 200

    owner.post(
        f"/stores/{stores[STORE_A]}/credentials", data={"login": LOGIN_A, "password": "новый-пароль-1"}, headers=OWNER
    )

    assert store_a.get("/products").status_code == 303
    assert store_a.get("/api/v1/products").status_code == 401
    assert TestClient(protected_app).post("/login", data={"login": LOGIN_A, "password": PASSWORD_A}).status_code == 401
    assert _sign_in(protected_app, LOGIN_A, "новый-пароль-1").get("/products").status_code == 200


def test_turning_store_sign_in_off_signs_the_store_out(owner: TestClient, store_a: TestClient, stores: dict[str, int]) -> None:
    removed = owner.post(f"/stores/{stores[STORE_A]}/credentials/delete", headers=OWNER)

    assert removed.status_code == 303 and removed.headers["location"].endswith("/stores?msg=credentials_removed")
    assert store_a.get("/").status_code == 303


def test_a_changed_owner_password_signs_every_store_out(stores: dict[str, int], store_a: TestClient) -> None:
    cookie = store_a.cookies[auth.AUTH_COOKIE_NAME]

    assert auth.read_session_token("another-owner-password", cookie) is None
    assert auth.read_session_token(OWNER_PASSWORD, cookie) is not None


# --------------------------------------------------------------------------- forged and stale cookies


def test_a_store_cookie_cannot_be_pointed_at_another_store(protected_app: FastAPI, store_a: TestClient, stores: dict[str, int]) -> None:
    version, role, store_id, fingerprint, expires, signature = store_a.cookies[auth.AUTH_COOKIE_NAME].split(".")
    forged = ".".join([version, role, str(stores[STORE_B]), fingerprint, expires, signature])
    client = TestClient(protected_app, follow_redirects=False)
    client.cookies.set(auth.AUTH_COOKIE_NAME, forged)

    assert client.get("/products").status_code == 303


def test_a_store_cookie_cannot_be_turned_into_an_owner_cookie(protected_app: FastAPI, store_a: TestClient) -> None:
    version, _role, _store, _fingerprint, expires, signature = store_a.cookies[auth.AUTH_COOKIE_NAME].split(".")
    client = TestClient(protected_app, follow_redirects=False)
    client.cookies.set(auth.AUTH_COOKIE_NAME, ".".join([version, "owner", "0", "-", expires, signature]))

    assert client.get("/stores").status_code == 303


def test_a_genuine_cookie_with_an_old_fingerprint_is_refused(protected_app: FastAPI, stores: dict[str, int]) -> None:
    token = auth.make_session_token(OWNER_PASSWORD, auth.Principal(stores[STORE_A]), fingerprint="0123456789abcdef")
    client = TestClient(protected_app, follow_redirects=False)
    client.cookies.set(auth.AUTH_COOKIE_NAME, token)

    assert client.get("/products").status_code == 303


def test_a_genuine_cookie_for_a_store_that_does_not_exist_is_refused(protected_app: FastAPI, stores: dict[str, int]) -> None:
    token = auth.make_session_token(OWNER_PASSWORD, auth.Principal(999), fingerprint="0123456789abcdef")
    client = TestClient(protected_app, follow_redirects=False)
    client.cookies.set(auth.AUTH_COOKIE_NAME, token)

    assert client.get("/").status_code == 303
    assert client.get("/api/v1/products").status_code == 401


def test_store_tokens_round_trip_and_expire() -> None:
    principal = auth.Principal(7)
    token = auth.make_session_token("pw", principal, fingerprint="abc123")

    assert auth.read_session_token("pw", token) == auth.SessionToken(7, "abc123", int(token.split(".")[4]))
    assert auth.read_session_token("pw", auth.make_session_token("pw", principal, "abc123", now=time.time() - auth.SESSION_SECONDS - 5)) is None
    with pytest.raises(ValueError):
        auth.make_session_token("pw", principal)  # a store session always carries the fingerprint


# --------------------------------------------------------------------------- the owner manages store sign-in


def test_the_owner_sees_and_sets_store_sign_in_on_the_stores_page(owner: TestClient, stores: dict[str, int]) -> None:
    page = owner.get("/stores", headers=OWNER).text
    assert f'id="store-credentials-{stores[STORE_A]}"' in page and LOGIN_A in page
    assert "Вход для магазина не настроен" in page  # the demo store

    saved = owner.post("/stores/1/credentials", data={"login": "demo-shop", "password": "12345678"}, headers=OWNER)

    assert saved.status_code == 303 and saved.headers["location"].endswith("/stores?msg=credentials_saved")
    assert "Вход для магазина сохранён." in owner.get("/stores?msg=credentials_saved", headers=OWNER).text
    assert _sign_in(owner.app, "demo-shop", "12345678").get("/api/v1/stores/current").json()["id"] == 1


@pytest.mark.parametrize(
    ("login", "password", "field"),
    [("ab", "12345678", "login"), ("with space", "12345678", "login"), ("x" * 65, "12345678", "login"),
     ("good-login", "short", "password"), ("good-login", "", "password")],
)
def test_store_sign_in_form_errors(owner: TestClient, stores: dict[str, int], login: str, password: str, field: str) -> None:
    response = owner.post(f"/stores/{stores[STORE_A]}/credentials", data={"login": login, "password": password}, headers=OWNER)

    assert response.status_code == 422
    assert f'id="cred-{field}-{stores[STORE_A]}"' in response.text and "is-invalid" in response.text
    assert f'id="store-credentials-{stores[STORE_A]}" open' in response.text
    assert _sign_in(owner.app, LOGIN_A, PASSWORD_A)  # the old sign-in still works


def test_a_login_cannot_be_used_by_two_stores(owner: TestClient, stores: dict[str, int]) -> None:
    web = owner.post(f"/stores/{stores[STORE_B]}/credentials", data={"login": "ABAY-12", "password": "12345678"}, headers=OWNER)
    api = owner.put(f"/api/v1/stores/1/credentials", json={"login": LOGIN_A, "password": "12345678"}, headers=OWNER)

    assert web.status_code == 409 and "Этот логин уже занят другим магазином." in web.text
    assert api.status_code == 409 and api.json()["error"] == "duplicate_store_login"
    assert _sign_in(owner.app, LOGIN_B, PASSWORD_B)  # store B kept its own sign-in


def test_a_store_may_keep_its_login_with_a_new_password(owner: TestClient, stores: dict[str, int]) -> None:
    response = owner.put(
        f"/api/v1/stores/{stores[STORE_A]}/credentials", json={"login": "Abay-12", "password": "другой-пароль"}, headers=OWNER
    )

    assert response.status_code == 200 and response.json()["login"] == "Abay-12"


def test_sign_in_of_an_unknown_store_is_not_found(owner: TestClient) -> None:
    assert owner.post("/stores/999/credentials", data={"login": "x-shop", "password": "12345678"}, headers=OWNER).status_code == 404
    assert owner.post("/stores/999/credentials/delete", headers=OWNER).status_code == 404
    api = owner.put("/api/v1/stores/999/credentials", json={"login": "x-shop", "password": "12345678"}, headers=OWNER)
    assert api.status_code == 404 and api.json()["error"] == "store_not_found"
    assert owner.delete("/api/v1/stores/999/credentials", headers=OWNER).status_code == 404


def test_api_rejects_bad_credentials_payloads(owner: TestClient, stores: dict[str, int]) -> None:
    for payload in ({"login": "ab", "password": "12345678"}, {"login": "abc"}, {"login": "abc", "password": "1234567"},
                    {"login": "abc", "password": "12345678", "extra": 1}):
        assert owner.put(f"/api/v1/stores/{stores[STORE_A]}/credentials", json=payload, headers=OWNER).status_code == 422


def test_the_stores_page_explains_when_store_sign_in_is_off(client: TestClient) -> None:
    assert 'id="store-login-off"' in client.get("/stores").text


# --------------------------------------------------------------------------- the service


def test_passwords_are_stored_as_salted_scrypt_hashes(protected_app: FastAPI, owner: TestClient, stores: dict[str, int]) -> None:
    with protected_app.state.session_factory() as db:
        store = db.get(Store, stores[STORE_A])
        assert store.password_hash.startswith("scrypt$") and PASSWORD_A not in store.password_hash
        assert store.login_key == LOGIN_A
        hashes = {stores_service.hash_password("same") for _ in range(2)}
    assert len(hashes) == 2  # a new salt every time


def test_verify_password_rejects_anything_malformed() -> None:
    good = stores_service.hash_password("secret-1")

    assert stores_service.verify_password(good, "secret-1")
    assert not stores_service.verify_password(good, "secret-2")
    for broken in ("", "plain", "bcrypt$1$2$3$aa$bb", "scrypt$x$8$1$aa$bb", "scrypt$16384$8$1$zz$bb", good + "$extra"):
        assert not stores_service.verify_password(broken, "secret-1"), broken


def test_the_fingerprint_follows_the_credentials(protected_app: FastAPI, owner: TestClient, stores: dict[str, int]) -> None:
    with protected_app.state.session_factory() as db:
        store = db.get(Store, stores[STORE_A])
        before = stores_service.credentials_fingerprint(store)
        stores_service.set_store_credentials(db, store.id, StoreCredentials(login=LOGIN_A, password=PASSWORD_A))
        after = stores_service.credentials_fingerprint(store)
        stores_service.clear_store_credentials(db, store.id)

        assert before and after and before != after  # same password, new salt: old devices are still signed out
        assert stores_service.credentials_fingerprint(store) is None
        assert stores_service.authenticate_store(db, LOGIN_A, PASSWORD_A) is None
        assert db.scalar(select(Store.login).where(Store.id == store.id)) is None
