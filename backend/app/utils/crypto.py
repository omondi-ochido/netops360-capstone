"""Authenticated symmetric encryption (Fernet / MultiFernet) with key rotation support."""
import base64
import hashlib
import logging

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

logger = logging.getLogger(__name__)

_ENC_PREFIX = "enc:v1:"


def _derive_fernet_key(secret: str) -> bytes:
    """Accept either a valid 44-char Fernet key or derive a deterministic 32-byte key from a passphrase."""
    raw = secret.strip().encode("utf-8")
    if len(raw) == 44:
        try:
            Fernet(raw)
            return raw
        except Exception:
            pass
    digest = hashlib.sha256(raw).digest()
    return base64.urlsafe_b64encode(digest)


def build_fernet(keys_csv: str) -> MultiFernet | None:
    """Build a MultiFernet from comma-separated keys (first key encrypts; all keys decrypt for rotation)."""
    if not keys_csv or not keys_csv.strip():
        return None
    parts = [p.strip() for p in keys_csv.split(",") if p.strip()]
    if not parts:
        return None
    return MultiFernet([Fernet(_derive_fernet_key(p)) for p in parts])


def encrypt_text(plaintext: str, keys_csv: str) -> tuple[str, bool]:
    """Encrypt text if keys are configured; returns (ciphertext_or_plaintext, encrypted_bool)."""
    if plaintext is None:
        return "", False
    cipher = build_fernet(keys_csv)
    if cipher is None:
        return plaintext, False
    token = cipher.encrypt(plaintext.encode("utf-8")).decode("ascii")
    return f"{_ENC_PREFIX}{token}", True


def decrypt_text(value: str, keys_csv: str) -> str:
    """Decrypt enc:v1: payloads; passes through unencrypted legacy values untouched."""
    if value is None or not isinstance(value, str):
        return value
    if not value.startswith(_ENC_PREFIX):
        return value
    cipher = build_fernet(keys_csv)
    if cipher is None:
        raise ValueError("Encryption key is required to decrypt protected data.")
    token = value[len(_ENC_PREFIX):].encode("ascii")
    try:
        return cipher.decrypt(token).decode("utf-8")
    except InvalidToken as exc:
        raise ValueError("Decryption failed: invalid encryption key or corrupted data.") from exc


def is_encrypted(value: str | None) -> bool:
    return isinstance(value, str) and value.startswith(_ENC_PREFIX)


def rotate_ciphertext(value: str, keys_csv: str) -> str:
    """Re-encrypt an enc:v1: value under the primary (first) key in keys_csv."""
    if not is_encrypted(value):
        encrypted, _ = encrypt_text(value, keys_csv)
        return encrypted
    cipher = build_fernet(keys_csv)
    if cipher is None:
        raise ValueError("Encryption key is required for rotation.")
    token = value[len(_ENC_PREFIX):].encode("ascii")
    rotated = cipher.rotate(token).decode("ascii")
    return f"{_ENC_PREFIX}{rotated}"
