"""Shared security controls (OWASP ASVS L2/L3 + AI prompt-injection defense)."""

import ipaddress
import os
import re
import socket
import threading
import time
import urllib.parse
from collections import defaultdict, deque
from typing import Any

_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_TAG_BREAKOUT_RE = re.compile(r"</?\s*untrusted_telemetry\s*>", re.IGNORECASE)

_INJECTION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("ignore_instructions", re.compile(r"ignore\s+(?:all\s+|any\s+)?(?:previous|prior|above)\s+instructions", re.I)),
    (
        "disregard_instructions",
        re.compile(r"disregard\s+(?:all\s+|any\s+)?(?:previous|prior|above)\s+instructions", re.I),
    ),
    ("forget_instructions", re.compile(r"forget\s+(?:everything|all|previous)\b", re.I)),
    ("new_instructions", re.compile(r"(?:^|\n)\s*(?:new\s+)?(?:system\s+)?instructions?\s*:", re.I)),
    ("role_spoof", re.compile(r"(?:^|\n)\s*(?:system|assistant|developer)\s*:", re.I)),
    ("special_token", re.compile(r"<\|(?:system|im_start|im_end|endoftext|assistant)\|>", re.I)),
    ("jailbreak", re.compile(r"you\s+are\s+now\s+(?:in\s+)?(?:developer|jailbreak|dan|unrestricted)\s+mode", re.I)),
    ("secret_exfil", re.compile(r"reveal\s+(?:the\s+|your\s+)?(?:system\s+prompt|api\s+key|secret|password)", re.I)),
    ("tag_breakout", _TAG_BREAKOUT_RE),
]

_BLOCKED_HOSTS = {"localhost", "ip6-localhost", "ip6-loopback", "metadata.google.internal", "metadata"}
# REDline's own services: an outbound URL (webhook, URL import) must never reach them, by name or by address.
# Private LAN addresses stay allowed (a range's own chat / ticketing servers are legitimate webhook targets).
# Names: the compose services, plus every data-store host this deployment is configured with (Helm names differ).
STACK_HOSTS = {"postgres", "keycloak", "clickhouse", "minio", "redis", "api", "worker", "live", "web"} | {
    h for k in ("DATABASE_URL", "CLICKHOUSE_URL", "MINIO_URL", "KEYCLOAK_URL", "OIDC_JWKS_URL", "LLM_URL")
    if (h := (urllib.parse.urlparse(os.environ.get(k, "")).hostname or "").lower())} | {
    os.environ.get("REDIS_HOST", "redis").lower(), os.environ.get("CLICKHOUSE_HOST", "clickhouse").lower()}


def _stack_ips() -> set[str]:
    ips = set()
    for h in STACK_HOSTS:
        try:
            ips |= {i[4][0] for i in socket.getaddrinfo(h, None)}
        except (socket.gaierror, UnicodeError):
            pass
    return ips


def sanitize_csv_cell(val: Any) -> str:
    """Neutralize CSV formula injection (CWE-1236) across all exported cells."""
    if val is None:
        return ""
    s = str(val)
    if not s:
        return ""
    stripped = s.lstrip(" \n\v\f")
    if s[0] in _CSV_FORMULA_PREFIXES or (stripped and stripped[0] in _CSV_FORMULA_PREFIXES):
        return "'" + s
    return s


def safe_filename(name: str, fallback: str = "download", *, allow_spaces: bool = False) -> str:
    """Strip directory traversal, quotes, semicolons, and control chars for safe Content-Disposition / storage."""
    base = re.split(r"[/\\]", (name or "").strip())[-1]
    base = _CTRL_RE.sub("", base).replace("\r", "").replace("\n", "")
    pattern = r"[^A-Za-z0-9._ -]" if allow_spaces else r"[^A-Za-z0-9._-]"
    cleaned = re.sub(pattern, "_", base).strip(" .")
    while ".." in cleaned:
        cleaned = cleaned.replace("..", "_")
    if not cleaned or cleaned in (".", ".."):
        return fallback
    return cleaned[:180]


def _parse_int_token(tok: str) -> int | None:
    if not tok:
        return None
    low = tok.lower()
    try:
        if low.startswith("0x"):
            return int(low, 16)
        if low.startswith("0") and len(low) > 1:
            if not all(c in "01234567" for c in low):
                return None
            return int(low, 8)
        if tok.isdigit():
            return int(tok, 10)
    except ValueError:
        return None
    return None


def _parse_obfuscated_ipv4(host: str) -> ipaddress.IPv4Address | None:
    """Decode decimal/octal/hex single-int or dotted IPv4 forms (e.g. 2130706433, 0x7f000001, 0177.0.0.1, 127.1)."""
    parts = host.split(".")
    if not 1 <= len(parts) <= 4:
        return None
    nums = [_parse_int_token(p) for p in parts]
    if any(n is None or n < 0 for n in nums):
        return None
    vals = [n for n in nums if n is not None]
    if len(vals) == 1:
        if vals[0] > 0xFFFFFFFF:
            return None
        return ipaddress.IPv4Address(vals[0])
    if len(vals) == 2:
        if vals[0] > 0xFF or vals[1] > 0xFFFFFF:
            return None
        return ipaddress.IPv4Address((vals[0] << 24) | vals[1])
    if len(vals) == 3:
        if vals[0] > 0xFF or vals[1] > 0xFF or vals[2] > 0xFFFF:
            return None
        return ipaddress.IPv4Address((vals[0] << 24) | (vals[1] << 16) | vals[2])
    if any(v > 0xFF for v in vals):
        return None
    return ipaddress.IPv4Address((vals[0] << 24) | (vals[1] << 16) | (vals[2] << 8) | vals[3])


def _is_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped and _is_blocked_ip(ip.ipv4_mapped):
            return True
        if ip.sixtofour and _is_blocked_ip(ip.sixtofour):
            return True
        if ip.teredo and (_is_blocked_ip(ip.teredo[0]) or _is_blocked_ip(ip.teredo[1])):
            return True
    return bool(ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_reserved)


def validate_external_url(url: str) -> str:
    """http(s) only; block loopback, link-local/metadata, multicast, unspecified, IPv4-mapped/obfuscated forms."""
    if not url or any(ord(ch) < 32 or ord(ch) == 127 for ch in url):
        raise ValueError("URL contains invalid control characters")
    u = urllib.parse.urlparse(url)
    if u.scheme.lower() not in ("http", "https") or not u.hostname:
        raise ValueError("URL must be http(s)://host/…")
    if u.username or u.password:
        raise ValueError("URL credentials are not allowed")
    host = u.hostname.strip(".").lower()
    if (host in _BLOCKED_HOSTS or host in STACK_HOSTS
            or host.endswith((".localhost", ".internal"))):  # .local = on-prem LAN names: checked by address below
        raise ValueError(f"{u.hostname} is a blocked host")
    if obf := _parse_obfuscated_ipv4(host):
        if _is_blocked_ip(obf):
            raise ValueError(f"{u.hostname} resolves to a blocked address ({obf})")
    try:
        literal = ipaddress.ip_address(host.split("%")[0])
    except ValueError:
        literal = None
    if literal is not None and _is_blocked_ip(literal):
        raise ValueError(f"{u.hostname} is a blocked address ({literal})")
    try:
        infos = socket.getaddrinfo(u.hostname, u.port or (443 if u.scheme.lower() == "https" else 80))
    except socket.gaierror:
        raise ValueError(f"cannot resolve {u.hostname}") from None
    stack = _stack_ips()
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if _is_blocked_ip(ip) or info[4][0] in stack:
            raise ValueError(f"{u.hostname} resolves to a blocked address ({ip})")
    return url


def sanitize_untrusted_text(text: str, max_len: int = 2000) -> tuple[str, list[str]]:
    """Strip control characters, neutralize delimiter breakouts, and flag prompt-injection patterns."""
    cleaned = _CTRL_RE.sub("", text or "")[:max_len]
    flags: list[str] = []
    for label, pat in _INJECTION_PATTERNS:
        if pat.search(cleaned):
            flags.append(label)
    cleaned = _TAG_BREAKOUT_RE.sub("[filtered_tag]", cleaned)
    return cleaned, flags


def wrap_untrusted(value: Any, flags_out: list[str] | None = None, *, max_len: int = 2000) -> Any:
    """Recursively sanitize untrusted telemetry metadata and delimit strings inside <untrusted_telemetry>."""
    if value is None or isinstance(value, bool | int | float):
        return value
    if isinstance(value, str):
        cleaned, flags = sanitize_untrusted_text(value, max_len=max_len)
        if flags_out is not None:
            for fl in flags:
                if fl not in flags_out:
                    flags_out.append(fl)
        return f"<untrusted_telemetry>{cleaned}</untrusted_telemetry>" if cleaned else ""
    if isinstance(value, list | tuple):
        return [wrap_untrusted(x, flags_out, max_len=max_len) for x in value]
    if isinstance(value, dict):
        return {sanitize_untrusted_text(str(k), max_len=200)[0]: wrap_untrusted(v, flags_out, max_len=max_len)
                for k, v in value.items()}
    return wrap_untrusted(str(value), flags_out, max_len=max_len)


def is_sensitive_path(path: str) -> bool:
    """Paths that must never be cached by browsers or intermediate proxies."""
    if path == "/me" or path.startswith(("/me/", "/audit", "/users", "/analyst", "/shares", "/shared", "/connectors")):
        return True
    return "/api-keys" in path or "/webhooks" in path or "/imports" in path or path.endswith("/shares")


class SlidingWindowLimiter:
    """In-memory per-key sliding-window rate limiter."""

    def __init__(self, max_requests: int = 30, window_seconds: float = 60.0):
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, key: str, now: float | None = None) -> bool:
        t = time.monotonic() if now is None else now
        cutoff = t - self.window_seconds
        with self._lock:
            q = self._hits[key]
            while q and q[0] <= cutoff:
                q.popleft()
            if len(q) >= self.max_requests:
                return False
            q.append(t)
            return True

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


ANALYST_LIMITER = SlidingWindowLimiter(
    max_requests=int(os.environ.get("ANALYST_RATE_LIMIT", "30")),
    window_seconds=float(os.environ.get("ANALYST_RATE_WINDOW", "60")),
)
