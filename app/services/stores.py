"""Store business logic: listing, creating and choosing the active store, and store sign-in.

`Store` itself is not store-owned, so these functions work on any session, bound or not.

Store passwords are hashed with scrypt from the standard library (no extra dependency). The hash text
is `scrypt$<n>$<r>$<p>$<salt hex>$<hash hex>`, so the cost can be raised later without breaking old hashes.
"""

import hashlib
import hmac
import secrets

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.exceptions import DuplicateStoreError, DuplicateStoreLoginError, StoreNotFoundError
from app.models import Store
from app.schemas.stores import StoreCreate, StoreCredentials
from app.schemas.text import strip_control_characters
from app.store_scope import bind_session_to_store


def list_stores(db: Session) -> list[Store]:
    return list(db.scalars(select(Store).order_by(Store.name_key, Store.address_key, Store.id)))


def get_store(db: Session, store_id: int) -> Store:
    store = db.get(Store, store_id)
    if store is None:
        raise StoreNotFoundError(f"Store {store_id} not found")
    return store


def find_store(db: Session, store_id: int) -> Store | None:
    return db.get(Store, store_id)


def get_default_store(db: Session) -> Store | None:
    """The store used when none was chosen: the oldest one."""
    return db.scalar(select(Store).order_by(Store.id).limit(1))


def use_default_store(db: Session) -> Store:
    """Bind a session to the default store (scripts and tests; web requests use the chosen store)."""
    store = get_default_store(db)
    if store is None:
        raise StoreNotFoundError("There are no stores yet")
    bind_session_to_store(db, store.id)
    return store


def _duplicate(data: StoreCreate) -> DuplicateStoreError:
    where = f" at '{data.address}'" if data.address else ""
    return DuplicateStoreError(f"Store '{data.name}'{where} already exists")


def create_store(db: Session, data: StoreCreate) -> Store:
    taken = db.scalar(
        select(Store.id).where(
            Store.name_key == data.name.casefold(), Store.address_key == data.address.casefold()
        )
    )
    if taken is not None:
        raise _duplicate(data)
    store = Store(name=data.name, address=data.address)
    db.add(store)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        if "UNIQUE constraint failed" in str(exc.orig):
            raise _duplicate(data) from exc
        raise
    return store


# --------------------------------------------------------------------------- store sign-in

_SCRYPT_N = 2**14  # ~16 MB and a few tens of milliseconds per check: cheap for a sign-in, slow for guessing
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_KEY_BYTES = 32
_SALT_BYTES = 16
_FINGERPRINT_CHARS = 16


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(_SALT_BYTES)
    key = hashlib.scrypt(
        password.encode(), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P, dklen=_SCRYPT_KEY_BYTES
    )
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt.hex()}${key.hex()}"


def verify_password(password_hash: str, password: str) -> bool:
    """Constant-time check of `password` against a stored hash; False for anything malformed."""
    try:
        scheme, n, r, p, salt_hex, key_hex = password_hash.split("$")
        if scheme != "scrypt":
            return False
        salt, expected = bytes.fromhex(salt_hex), bytes.fromhex(key_hex)
        key = hashlib.scrypt(
            password.encode(), salt=salt, n=int(n), r=int(r), p=int(p), dklen=len(expected), maxmem=64 * 1024 * 1024
        )
    except (ValueError, OverflowError):
        return False
    return hmac.compare_digest(key, expected)


# Checked when the login is unknown, so a wrong login takes as long as a wrong password.
_DUMMY_HASH = hash_password(secrets.token_hex(16))


def credentials_fingerprint(store: Store) -> str | None:
    """Short digest of the store's current password hash, kept inside its session cookies.

    A new password (or a removed login) changes it, which signs every device of that store out.
    """
    if not store.can_sign_in:
        return None
    return hashlib.sha256(f"{store.login_key}:{store.password_hash}".encode()).hexdigest()[:_FINGERPRINT_CHARS]


def set_store_credentials(db: Session, store_id: int, data: StoreCredentials) -> Store:
    """Set (or replace) the login and password of a store. Devices signed in with the old ones are signed out."""
    store = get_store(db, store_id)
    taken = db.scalar(select(Store.id).where(Store.login_key == data.login.casefold(), Store.id != store.id))
    if taken is not None:
        raise DuplicateStoreLoginError(f"Login '{data.login}' is already used by another store")
    store.login = data.login
    store.password_hash = hash_password(data.password)
    try:
        db.commit()
    except IntegrityError as exc:  # another request took the login at the same moment
        db.rollback()
        raise DuplicateStoreLoginError(f"Login '{data.login}' is already used by another store") from exc
    return store


def clear_store_credentials(db: Session, store_id: int) -> Store:
    """Turn store sign-in off: nobody can sign in as this store, and its devices are signed out."""
    store = get_store(db, store_id)
    store.login = None
    store.password_hash = None
    db.commit()
    return store


def authenticate_store(db: Session, login: str, password: str) -> Store | None:
    """The store that signs in with this login and password, or None (same answer for every kind of mistake)."""
    key = strip_control_characters(login).strip().casefold()
    store = db.scalar(select(Store).where(Store.login_key == key)) if key else None
    if store is None or store.password_hash is None:
        verify_password(_DUMMY_HASH, password)
        return None
    return store if verify_password(store.password_hash, password) else None


def find_signed_in_store(db: Session, store_id: int, fingerprint: str) -> Store | None:
    """The store of a session cookie, if that session is still valid (store exists, same credentials)."""
    store = find_store(db, store_id)
    if store is None:
        return None
    current = credentials_fingerprint(store)
    if current is None or not hmac.compare_digest(current, fingerprint):
        return None
    return store
