"""API keys, webhook signatures and outbound-URL safety."""
import hashlib
import hmac
import ipaddress
import secrets
import socket
import time
from urllib.parse import urlparse

KEY_PREFIX = "cpk"


# ── API keys ─────────────────────────────────────────────────────────────────
def generate_api_key() -> tuple[str, str, str]:
    """-> (full_key, prefix, sha256_hex). The full key is shown ONCE; only the hash is stored."""
    prefix = secrets.token_hex(4)
    full = f"{KEY_PREFIX}_{prefix}_{secrets.token_urlsafe(32)}"
    return full, prefix, hash_key(full)


def hash_key(full_key: str) -> str:
    # Keys carry 256 bits of randomness, so a plain SHA-256 is sufficient (no need for a slow KDF).
    return hashlib.sha256(full_key.encode()).hexdigest()


def key_prefix(full_key: str) -> str | None:
    parts = (full_key or "").split("_", 2)
    return parts[1] if len(parts) == 3 and parts[0] == KEY_PREFIX and parts[1] else None


def key_matches(full_key: str, stored_hash: str) -> bool:
    return hmac.compare_digest(hash_key(full_key), stored_hash)


# ── webhook signing ──────────────────────────────────────────────────────────
def generate_webhook_secret() -> str:
    return "whsec_" + secrets.token_urlsafe(32)


def sign(secret: str, timestamp: int, body: bytes) -> str:
    return hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()


def signature_header(secret: str, body: bytes, timestamp: int | None = None) -> str:
    """``t=<unix>,v1=<hex>``: HMAC-SHA256 over ``"<t>.<raw body>"``. Verify against the RAW body bytes."""
    ts = int(timestamp if timestamp is not None else time.time())
    return f"t={ts},v1={sign(secret, ts, body)}"


def verify_signature(secret: str, header: str, body: bytes, *, tolerance: int = 300, now: float | None = None) -> bool:
    """For Python receivers (other languages: see docs/SERVICE.md). Rejects bad signatures and
    timestamps older than ``tolerance`` seconds (replay protection)."""
    try:
        parts = dict(p.split("=", 1) for p in header.split(","))
        ts, sig = int(parts["t"]), parts["v1"]
    except (ValueError, KeyError, AttributeError):
        return False
    if abs((now if now is not None else time.time()) - ts) > tolerance:
        return False
    return hmac.compare_digest(sig, sign(secret, ts, body))


# ── SSRF protection ──────────────────────────────────────────────────────────
def validate_webhook_url(url: str, *, allow_insecure: bool = False, allow_private: bool = False) -> None:
    """Raise ValueError unless ``url`` is a safe place for the SERVICE to send requests.

    The service makes outbound requests to customer-supplied URLs, so without this a caller could aim it at
    ``http://169.254.169.254/`` (cloud metadata), ``localhost`` or your internal network. Every address the
    host resolves to must be a public one. The check runs at registration AND before every delivery
    (a hostname's DNS can change); a determined DNS-rebinding attacker can still race between check and
    connect, so also run the worker in a network that cannot reach your internal services."""
    u = urlparse(url or "")
    if u.scheme not in ("https", "http") or (u.scheme == "http" and not allow_insecure):
        raise ValueError("webhook URL must use https")
    if not u.hostname or u.username or u.password:
        raise ValueError("webhook URL must be a plain host without credentials")
    if allow_private:
        return
    try:
        infos = socket.getaddrinfo(u.hostname, u.port or (443 if u.scheme == "https" else 80), proto=socket.IPPROTO_TCP)
    except OSError:
        raise ValueError("webhook host does not resolve") from None
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            raise ValueError("webhook URL resolves to a private or reserved address")
