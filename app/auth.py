"""Optional password protection of the whole site, with two kinds of sign-in.

Set STOCKLY_PASSWORD to turn it on; leave it empty (local development, tests) and nothing is required
(everybody then works as the owner, as before).

- The owner signs in with STOCKLY_PASSWORD: every store, the store switcher, creating stores and setting
  their sign-in.
- A store signs in with its own login and password (set by the owner): the session is bound to that one
  store. Its store id comes from the session only; the store cookie is ignored, an `X-Store-Id` header
  naming any other store is refused (403), and other stores are never listed.
- Browsers sign in on the /login page and receive a signed, expiring cookie.
- Scripts that call /api/ can instead send HTTP Basic credentials: any user name with the owner password,
  or a store login with that store's password.
- Left open on purpose: the login page, static files, the PWA manifest and service worker, and the health
  check (Render pings it). None of them shows store data.

The cookie is `v2.<role>.<store id>.<credentials fingerprint>.<expiry>.<HMAC>`, keyed with STOCKLY_PASSWORD:
nothing is stored on the server. Changing STOCKLY_PASSWORD signs every device out; changing (or removing)
a store's password signs that store's devices out, because the fingerprint no longer matches.
"""

import base64
import binascii
import hashlib
import hmac
import time
from dataclasses import dataclass
from urllib.parse import quote

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, RedirectResponse, Response

from app.services import stores as stores_service

AUTH_COOKIE_NAME = "stockly_auth"
SESSION_SECONDS = 30 * 24 * 3600  # a phone stays signed in for 30 days

LOGIN_PATH = "/login"
PUBLIC_PATHS = frozenset({LOGIN_PATH, "/manifest.json", "/sw.js", "/api/v1/health"})
PUBLIC_PREFIXES = ("/static/",)

_TOKEN_VERSION = "v2"
_OWNER_ROLE = "owner"
_STORE_ROLE = "store"
_NO_FINGERPRINT = "-"
_MAX_STORE_ID_DIGITS = 18


@dataclass(frozen=True)
class Principal:
    """Who is signed in: the owner (`store_id` None) or one store."""

    store_id: int | None = None

    @property
    def is_owner(self) -> bool:
        return self.store_id is None


OWNER = Principal()


@dataclass(frozen=True)
class SessionToken:
    store_id: int | None
    fingerprint: str | None
    expires: int


def _signature(password: str, payload: str) -> str:
    return hmac.new(password.encode(), f"stockly-session:{payload}".encode(), hashlib.sha256).hexdigest()


def make_session_token(
    password: str, principal: Principal = OWNER, fingerprint: str | None = None, now: float | None = None
) -> str:
    expires = int((time.time() if now is None else now) + SESSION_SECONDS)
    if principal.is_owner:
        payload = f"{_TOKEN_VERSION}.{_OWNER_ROLE}.0.{_NO_FINGERPRINT}.{expires}"
    else:
        if not fingerprint or not fingerprint.isalnum():
            raise ValueError("a store session needs the store's credentials fingerprint")
        payload = f"{_TOKEN_VERSION}.{_STORE_ROLE}.{principal.store_id}.{fingerprint}.{expires}"
    return f"{payload}.{_signature(password, payload)}"


def read_session_token(password: str, token: str | None, now: float | None = None) -> SessionToken | None:
    """The contents of a cookie that is genuine and not expired, else None. Does not look at the database."""
    if not token:
        return None
    parts = token.split(".")
    if len(parts) != 6:
        return None
    version, role, store_text, fingerprint, expires_text, signature = parts
    if version != _TOKEN_VERSION or not expires_text.isdigit():
        return None
    payload = ".".join(parts[:5])
    if not hmac.compare_digest(signature.encode(), _signature(password, payload).encode()):
        return None
    expires = int(expires_text)
    if expires < (time.time() if now is None else now):
        return None
    if role == _OWNER_ROLE and store_text == "0" and fingerprint == _NO_FINGERPRINT:
        return SessionToken(None, None, expires)
    if (
        role == _STORE_ROLE
        and store_text.isdigit()
        and len(store_text) <= _MAX_STORE_ID_DIGITS
        and int(store_text) >= 1
        and fingerprint.isalnum()
    ):
        return SessionToken(int(store_text), fingerprint, expires)
    return None


def session_token_valid(password: str, token: str | None, now: float | None = None) -> bool:
    """Genuine and not expired (signature and expiry only; a store token is also checked against the database)."""
    return read_session_token(password, token, now) is not None


def password_matches(password: str, candidate: str) -> bool:
    """Constant-time comparison that also copes with non-ASCII text."""
    return hmac.compare_digest(
        hashlib.sha256(password.encode()).digest(), hashlib.sha256(candidate.encode()).digest()
    )


def basic_auth_credentials(header: str | None) -> tuple[str, str] | None:
    """(user name, password) from an `Authorization: Basic ...` header, or None."""
    if not header:
        return None
    scheme, _, value = header.partition(" ")
    if scheme.lower() != "basic":
        return None
    try:
        decoded = base64.b64decode(value.strip(), validate=True).decode()
    except (binascii.Error, UnicodeDecodeError):
        return None
    user, separator, secret = decoded.partition(":")
    return (user, secret) if separator else None


def basic_auth_password(header: str | None) -> str | None:
    """Password from an `Authorization: Basic ...` header (the user name is ignored), or None."""
    credentials = basic_auth_credentials(header)
    return credentials[1] if credentials else None


def safe_next_path(value: str | None) -> str:
    """Where to go after signing in: a path on this site, never another address."""
    path = value or ""
    if not path.startswith("/") or path.startswith("//") or "\\" in path or path.startswith(LOGIN_PATH):
        return "/"
    return path


def is_public(path: str) -> bool:
    return path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES)


def authenticate(request: Request) -> Principal | None:
    """Who sent this request (cookie first, then HTTP Basic), or None. Needs protection to be on.

    A store cookie is only accepted while that store exists and still has the same login and password.
    Runs blocking database work: call it from a worker thread (sync endpoints already are).
    """
    password: str = request.app.state.settings.password
    token = read_session_token(password, request.cookies.get(AUTH_COOKIE_NAME))
    if token is not None:
        if token.store_id is None:
            return OWNER
        with request.app.state.session_factory() as db:
            if stores_service.find_signed_in_store(db, token.store_id, token.fingerprint or "") is not None:
                return Principal(token.store_id)
    credentials = basic_auth_credentials(request.headers.get("authorization"))
    if credentials is None:
        return None
    user, secret = credentials
    if password_matches(password, secret):
        return OWNER
    if user.strip():
        with request.app.state.session_factory() as db:
            store = stores_service.authenticate_store(db, user, secret)
            if store is not None:
                return Principal(store.id)
    return None


def request_principal(request: Request) -> Principal:
    """Who this request acts as. Without site protection everybody is the owner (local development, tests)."""
    principal = getattr(request.state, "principal", None)
    return principal if isinstance(principal, Principal) else OWNER


def set_session_cookie(
    response: Response,
    request: Request,
    password: str,
    principal: Principal = OWNER,
    fingerprint: str | None = None,
) -> None:
    response.set_cookie(
        AUTH_COOKIE_NAME,
        make_session_token(password, principal, fingerprint),
        max_age=SESSION_SECONDS,
        path="/",
        httponly=True,
        samesite="lax",
        secure=request.url.scheme == "https",
    )


def install_auth(app: FastAPI, password: str) -> None:
    """Require a sign-in for everything except the public paths. Does nothing when `password` is empty."""
    if not password:
        return

    @app.middleware("http")
    async def require_password(request: Request, call_next):  # noqa: ANN001, ANN202
        path = request.url.path
        if is_public(path):
            return await call_next(request)
        principal = await run_in_threadpool(authenticate, request)
        if principal is not None:
            request.state.principal = principal  # read by get_db: binds the request to the signed-in store
            response = await call_next(request)
            # Store data must not stay in the browser cache: after "Выйти" the Back button would show it.
            response.headers.setdefault("Cache-Control", "no-store")
            return response
        if path.startswith("/api/"):
            return JSONResponse(
                status_code=401,
                content={"error": "unauthorized", "detail": "Authentication required."},
                headers={"WWW-Authenticate": 'Basic realm="Stockly"'},
            )
        if request.method in ("GET", "HEAD"):
            query = f"?{request.url.query}" if request.url.query else ""
            return RedirectResponse(f"{LOGIN_PATH}?next={quote(path + query, safe='')}", status_code=303)
        return RedirectResponse(LOGIN_PATH, status_code=303)
