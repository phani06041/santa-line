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


def _get_fernet() -> Fernet:
    global _fernet, _fernet_key
    key = os.environ.get("PHONE_ENC_KEY")
    if not key:
        # Dev-only: derive a stable key from the hash key. Set PHONE_ENC_KEY in prod.
        import base64
        key = base64.urlsafe_b64encode(hashlib.sha256(b"enc:" + _hash_key()).digest()).decode()
    if _fernet is None or key != _fernet_key:
        _fernet = Fernet(key.encode())
        _fernet_key = key
    return _fernet


def encrypt_phone(phone: str) -> str:
    return _get_fernet().encrypt(normalize_phone(phone).encode()).decode()


def decrypt_phone(token: str) -> str:
    return _get_fernet().decrypt(token.encode()).decode()
