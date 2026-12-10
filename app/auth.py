"""Optional password protection of the whole site.

Set STOCKLY_PASSWORD to turn it on; leave it empty (local development, tests) and nothing is required.

- Browsers sign in on the /login page and receive a signed, expiring cookie.
- Scripts that call /api/ can instead send HTTP Basic credentials (any user name, the password).
- Left open on purpose: the login page, static files, the PWA manifest and service worker, and the health
  check (Render pings it). None of them shows store data.

The cookie is an HMAC of its expiry time keyed with the password: nothing is stored on the server, and
changing the password signs every device out.
"""

import base64
import binascii
import hashlib
import hmac
import time
from urllib.parse import quote

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

AUTH_COOKIE_NAME = "stockly_auth"
SESSION_SECONDS = 30 * 24 * 3600  # a phone stays signed in for 30 days

LOGIN_PATH = "/login"
PUBLIC_PATHS = frozenset({LOGIN_PATH, "/manifest.json", "/sw.js", "/api/v1/health"})
PUBLIC_PREFIXES = ("/static/",)


def _signature(password: str, expires: int) -> str:
    return hmac.new(password.encode(), f"stockly-session-v1:{expires}".encode(), hashlib.sha256).hexdigest()


def make_session_token(password: str, now: float | None = None) -> str:
    expires = int((time.time() if now is None else now) + SESSION_SECONDS)
    return f"{expires}.{_signature(password, expires)}"


def session_token_valid(password: str, token: str | None, now: float | None = None) -> bool:
    if not token or "." not in token:
        return False
    expires_text, signature = token.split(".", 1)
    if not expires_text.isdigit():
        return False
    expires = int(expires_text)
    if expires < (time.time() if now is None else now):
        return False
    return hmac.compare_digest(signature.encode(), _signature(password, expires).encode())


def password_matches(password: str, candidate: str) -> bool:
    """Constant-time comparison that also copes with non-ASCII text."""
    return hmac.compare_digest(
        hashlib.sha256(password.encode()).digest(), hashlib.sha256(candidate.encode()).digest()
    )


def basic_auth_password(header: str | None) -> str | None:
    """Password from an `Authorization: Basic ...` header (the user name is ignored), or None."""
    if not header:
        return None
    scheme, _, value = header.partition(" ")
    if scheme.lower() != "basic":
        return None
    try:
        decoded = base64.b64decode(value.strip(), validate=True).decode()
    except (binascii.Error, UnicodeDecodeError):
        return None
    _, separator, secret = decoded.partition(":")
    return secret if separator else None


def safe_next_path(value: str | None) -> str:
    """Where to go after signing in: a path on this site, never another address."""
    path = value or ""
    if not path.startswith("/") or path.startswith("//") or "\\" in path or path.startswith(LOGIN_PATH):
        return "/"
    return path


def is_public(path: str) -> bool:
    return path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES)


def is_authenticated(password: str, request: Request) -> bool:
    if session_token_valid(password, request.cookies.get(AUTH_COOKIE_NAME)):
        return True
    supplied = basic_auth_password(request.headers.get("authorization"))
    return supplied is not None and password_matches(password, supplied)


def set_session_cookie(response: Response, request: Request, password: str) -> None:
    response.set_cookie(
        AUTH_COOKIE_NAME,
        make_session_token(password),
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
        if is_public(path) or is_authenticated(password, request):
            return await call_next(request)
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
