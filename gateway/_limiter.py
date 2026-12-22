"""
_limiter.py — Rate limiter singleton.

Lives in its own module so both main.py (for the global default limit and
exception handler) and the route modules (for per-endpoint @limiter.limit
decorators) can import the same instance without a circular import.
"""

from slowapi import Limiter
from slowapi.util import get_remote_address

from gateway.config import settings

_CF_HOSTS = {h.strip().lower() for h in settings.CLOUDFLARE_HOSTS.split(",") if h.strip()}


def client_ip(request) -> str:
    """The caller's address; the socket peer is always a platform proxy hop.

    CF-Connecting-IP counts only on hosts Cloudflare fronts: on the direct
    platform hostname the caller could send it. X-Real-IP is set by the
    platform edge and cannot be forged from outside.
    """
    h = request.headers
    host = (h.get("x-forwarded-host") or h.get("host") or "").split(":")[0].lower()
    cf = h.get("cf-connecting-ip") if host in _CF_HOSTS else None
    fwd = (h.get("x-forwarded-for") or "").split(",")[0].strip()
    return cf or h.get("x-real-ip") or fwd or get_remote_address(request)


limiter = Limiter(key_func=client_ip, default_limits=["200/minute"])


def wallet_or_ip(request) -> str:
    """Rate-limit key: the declared agent wallet as seen from this caller.

    The header is self-declared, so the wallet alone cannot be the key: any
    caller could name another wallet and use up its allowance. Keyed on the
    pair, each caller only ever spends its own. Without the header the key is
    the client IP, the same as the IP limit that runs alongside.
    """
    ip = client_ip(request)
    wallet = request.headers.get("x-agent-address")
    return f"{wallet.lower()}|{ip}" if wallet else ip
