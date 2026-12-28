import base64
import hashlib
import logging

from cryptography.fernet import Fernet, InvalidToken

from .config import API_KEY_ENCRYPTION_SECRET, BOT_API_KEY

logger = logging.getLogger(__name__)

_ENCRYPTED_PREFIX = "enc:v1:"
_warned_fallback_secret = False


def _derive_fernet_from_secret(secret: str) -> Fernet:
    """
    Returns a Fernet instance from either a valid 32-byte urlsafe-base64 Fernet key
    or an arbitrary passphrase (derived deterministically via SHA-256).
    """
    raw = secret.strip().encode("utf-8")
    try:
        return Fernet(raw)
    except Exception:
        digest = hashlib.sha256(raw).digest()
        return Fernet(base64.urlsafe_b64encode(digest))


def _get_fallback_fernet() -> Fernet | None:
    """Derives a domain-separated Fernet key from BOT_API_KEY if no explicit secret is set."""
    if not BOT_API_KEY:
        return None
    material = f"gemini-tel-bot:api-key-enc:v1:{BOT_API_KEY.strip()}".encode("utf-8")
    digest = hashlib.sha256(material).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def _get_primary_fernet() -> Fernet | None:
    """Returns the primary Fernet cipher (explicit secret preferred, BOT_API_KEY fallback)."""
    global _warned_fallback_secret
    if API_KEY_ENCRYPTION_SECRET and API_KEY_ENCRYPTION_SECRET.strip():
        return _derive_fernet_from_secret(API_KEY_ENCRYPTION_SECRET)

    fallback = _get_fallback_fernet()
    if fallback is not None and not _warned_fallback_secret:
        logger.warning(
            "API_KEY_ENCRYPTION_SECRET is not set; deriving API key encryption key from BOT_API_KEY. "
            "Set a dedicated API_KEY_ENCRYPTION_SECRET in .env for stronger key separation."
        )
        _warned_fallback_secret = True
    return fallback


def is_encrypted_api_key(value: str | None) -> bool:
    """Returns True if the stored value already carries the encrypted prefix."""
    return bool(value and value.startswith(_ENCRYPTED_PREFIX))


def encrypt_api_key(plaintext: str | None) -> str | None:
    """Encrypts a user Gemini API key with authenticated Fernet encryption before DB storage."""
    if plaintext is None:
        return None
    cleaned = plaintext.strip()
    if not cleaned:
        return None
    if cleaned.startswith(_ENCRYPTED_PREFIX):
        return cleaned

    fernet = _get_primary_fernet()
    if fernet is None:
        raise RuntimeError(
            "Cannot encrypt user API key: neither API_KEY_ENCRYPTION_SECRET nor BOT_API_KEY is configured."
        )
    token = fernet.encrypt(cleaned.encode("utf-8")).decode("ascii")
    return f"{_ENCRYPTED_PREFIX}{token}"


def decrypt_api_key(stored: str | None) -> tuple[str | None, bool]:
    """
    Decrypts a stored API key from Supabase.

    Returns `(plaintext, needs_reencryption)`:
    - Legacy plaintext rows return `(plaintext, True)` so callers can transparently upgrade them.
    - Rows encrypted with the fallback BOT_API_KEY cipher after an explicit secret is added
      also return `(plaintext, True)` so they upgrade seamlessly.
    - Corrupted/unreadable ciphertexts return `(None, False)` without leaking secrets to logs.
    """
    if stored is None:
        return None, False
    cleaned = stored.strip()
    if not cleaned:
        return None, False

    if not cleaned.startswith(_ENCRYPTED_PREFIX):
        # Legacy plaintext value in DB — return plaintext and flag for transparent re-encryption.
        return cleaned, True

    token_bytes = cleaned[len(_ENCRYPTED_PREFIX) :].encode("ascii")
    primary = _get_primary_fernet()
    if primary is not None:
        try:
            plaintext = primary.decrypt(token_bytes).decode("utf-8")
            return plaintext, False
        except InvalidToken:
            pass

    # If an explicit API_KEY_ENCRYPTION_SECRET was added after keys were encrypted with BOT_API_KEY,
    # try the fallback cipher once and flag for transparent re-encryption under the new primary key.
    if API_KEY_ENCRYPTION_SECRET and API_KEY_ENCRYPTION_SECRET.strip():
        fallback = _get_fallback_fernet()
        if fallback is not None:
            try:
                plaintext = fallback.decrypt(token_bytes).decode("utf-8")
                return plaintext, True
            except InvalidToken:
                pass

    logger.error(
        "Failed to decrypt stored user API key (API_KEY_ENCRYPTION_SECRET may have changed)."
    )
    return None, False


def mask_api_key(api_key: str | None) -> str | None:
    """Returns a safe masked preview of an API key (e.g. 'AIza...9xQz')."""
    if not api_key:
        return None
    if len(api_key) >= 8:
        return f"{api_key[:4]}...{api_key[-4:]}"
    return "****"
