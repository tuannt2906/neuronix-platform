"""API key format, hashing and verification (ADR-0012).

Format: ``nx_<env>_<prefix>_<secret>``. The prefix (10 hex chars) is stored in clear and looks the
key up; the secret (256 random bits, hex) is never stored. The database keeps
``HMAC-SHA256(pepper, full key)``: fast enough for the hot path, and useless without the pepper.
"""

import hashlib
import hmac
import secrets
from dataclasses import dataclass

from neuronix.core.errors import AuthenticationError

_ENV_CODES = {"development": "dev", "staging": "stg", "production": "prod", "test": "test"}
_PREFIX_LEN = 10
_SECRET_HEX_LEN = 64


@dataclass(frozen=True, slots=True)
class GeneratedKey:
    full_key: str  # shown to the user exactly once
    prefix: str
    key_hmac: bytes


@dataclass(frozen=True, slots=True)
class ParsedKey:
    env_code: str
    prefix: str


def hash_key(pepper: str, full_key: str) -> bytes:
    return hmac.new(pepper.encode(), full_key.encode(), hashlib.sha256).digest()


def generate_api_key(env: str, pepper: str) -> GeneratedKey:
    prefix = secrets.token_hex(_PREFIX_LEN // 2)
    secret = secrets.token_hex(_SECRET_HEX_LEN // 2)
    full = f"nx_{_ENV_CODES.get(env, 'dev')}_{prefix}_{secret}"
    return GeneratedKey(full_key=full, prefix=prefix, key_hmac=hash_key(pepper, full))


def parse_api_key(raw: str) -> ParsedKey:
    """Extract the lookup prefix. Any malformed key is a plain authentication failure."""
    parts = raw.split("_")
    if len(parts) != 4 or parts[0] != "nx":
        raise AuthenticationError()
    _, env_code, prefix, secret = parts
    if len(prefix) != _PREFIX_LEN or len(secret) != _SECRET_HEX_LEN:
        raise AuthenticationError()
    if not (_is_hex(prefix) and _is_hex(secret)):
        raise AuthenticationError()
    return ParsedKey(env_code=env_code, prefix=prefix)


def verify_key(pepper: str, full_key: str, stored_hmac: bytes) -> bool:
    return hmac.compare_digest(hash_key(pepper, full_key), stored_hmac)


def extract_bearer(authorization: str | None) -> str:
    if not authorization:
        raise AuthenticationError()
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise AuthenticationError()
    return token.strip()


def _is_hex(value: str) -> bool:
    try:
        int(value, 16)
    except ValueError:
        return False
    return True
