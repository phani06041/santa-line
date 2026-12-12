"""Phone hashing and encryption."""
import hashlib
import hmac
import os
import re

from cryptography.fernet import Fernet

_fernet = None
_fernet_key = None


def normalize_phone(phone: str) -> str:
    """Keep a leading + and digits; test handles like 'brain:...' pass through."""
    if phone.startswith("brain:"):
        return phone
    digits = re.sub(r"[^\d]", "", phone)
    return "+" + digits if digits else phone


def _hash_key() -> bytes:
    key = os.environ.get("PHONE_HASH_KEY")
    if not key:
        # Dev-only default so tests run; production must set PHONE_HASH_KEY.
        key = "dev-only-insecure-phone-hash-key"
    return key.encode()


def phone_hash(phone: str) -> str:
    return hmac.new(_hash_key(), normalize_phone(phone).encode(), hashlib.sha256).hexdigest()


def _fernet_key_from(secret: str) -> str:
    """Always derive the Fernet key from the secret (e.g. a value Render
    generated), so any string works. Passing a value straight through crashed
    on Render with "Fernet key must be 32 url-safe base64-encoded bytes"."""
    import base64
    return base64.urlsafe_b64encode(
        hashlib.sha256(b"santa-line-enc:" + secret.strip().encode()).digest()
    ).decode()


def _get_fernet() -> Fernet:
    global _fernet, _fernet_key
    secret = os.environ.get("PHONE_ENC_KEY") or ("dev-only:" + _hash_key().decode())
    key = _fernet_key_from(secret)
    if _fernet is None or key != _fernet_key:
        _fernet = Fernet(key.encode())
        _fernet_key = key
    return _fernet


def encrypt_phone(phone: str) -> str:
    return _get_fernet().encrypt(normalize_phone(phone).encode()).decode()


def decrypt_phone(token: str) -> str:
    return _get_fernet().decrypt(token.encode()).decode()
