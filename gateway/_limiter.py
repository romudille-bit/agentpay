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
    """Rate-limit key: the declared agent wallet, falling back to client IP.

    IP-only keying is useless against one wallet rotating IPs (and unfair to
    many agents behind one CGNAT). The header is self-declared, so a spoofer
    rotating fake wallets just falls back to being capped by the IP-keyed
    limit that runs alongside this one.
    """
    return request.headers.get("x-agent-address") or client_ip(request)
