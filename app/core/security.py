"""
Módulo de seguridad:
1. Rate Limiting diferenciado por IP con ventana deslizante de 60s (240 req/min en lectura de catálogo en RAM, 120 req/min lectura general, 30 req/min endpoints sensibles)
2. WAF + Lista Negra de IPs Maliciosas (IP_BLACKLIST) con bloqueo dinámico temporal (TTL 5 min) ante ataques reales (SQLi/XSS/path traversal/scanners/abuso repetido auth-pagos)
3. Autenticación por Token firmada con HMAC-SHA256 (Bearer / X-FinPrice-Token) para la App Android
4. Validación administrativa X-API-Key con secrets.compare_digest
5. Prevención de SSRF (allowlist retail) y sanitización de entradas
"""
import base64
import hashlib
import hmac
import html
import ipaddress
import json
import math
import re
import secrets
import threading
import time
from collections import defaultdict
from typing import Any, Callable, Dict, FrozenSet, Iterable, Iterator, List, Optional, Set, Tuple
from urllib.parse import unquote, urlparse

from fastapi import Header, HTTPException, Request, status
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger("core.security")

MAX_REQUESTS_PER_MINUTE_PER_IP: int = 240
CATALOG_READ_RATE_LIMIT_PER_MINUTE: int = 240
GENERAL_READ_RATE_LIMIT_PER_MINUTE: int = 120
SENSITIVE_RATE_LIMIT_PER_MINUTE: int = 30
MAX_VIOLATIONS_BEFORE_BLACKLIST: int = 5
DYNAMIC_IP_BAN_TTL_SECONDS: int = 300  # 5 minutos
SENSITIVE_ABUSE_WINDOW_SECONDS: int = 300  # 5 minutos

# Conjunto precargado de IPs maliciosas / escáneres conocidos (bloqueo estático permanente)
STATIC_IP_BLACKLIST: Set[str] = {
    "185.220.101.1",
    "45.155.205.233",
    "194.165.16.11",
    "89.248.165.50",
    "91.240.118.172",
}


class ExpiringIPBlacklist:
    """
    Lista negra thread-safe en memoria que combina:
    - IPs estáticas conocidas (`STATIC_IP_BLACKLIST`) sin expiración.
    - Bloqueos dinámicos temporales con TTL automático (por defecto 5 minutos) y limpieza
      de entradas expiradas, evitando baneos permanentes por falsos positivos.
    """

    def __init__(
        self,
        static_ips: Iterable[str] = (),
        default_ttl_seconds: int = DYNAMIC_IP_BAN_TTL_SECONDS,
        max_dynamic_entries: int = 10_000,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self._lock = threading.RLock()
        self._static_ips: Set[str] = set(static_ips)
        self._dynamic_bans: Dict[str, float] = {}
        self._dynamic_reasons: Dict[str, str] = {}
        self._default_ttl_seconds: int = max(1, int(default_ttl_seconds))
        self._max_dynamic_entries: int = max(100, int(max_dynamic_entries))
        self._clock: Optional[Callable[[], float]] = clock

    def _now(self) -> float:
        return self._clock() if self._clock is not None else time.time()

    def prune_expired(self, now: Optional[float] = None) -> int:
        """Elimina todas las entradas dinámicas cuyo TTL expiró y retorna cuántas se limpiaron."""
        with self._lock:
            eff_now = self._now() if now is None else now
            expired = [ip for ip, exp in self._dynamic_bans.items() if exp <= eff_now]
            for ip in expired:
                self._dynamic_bans.pop(ip, None)
                self._dynamic_reasons.pop(ip, None)
            return len(expired)

    def _evict_if_full(self, now: float) -> None:
        self.prune_expired(now=now)
        while len(self._dynamic_bans) >= self._max_dynamic_entries:
            oldest_ip = min(self._dynamic_bans, key=lambda k: self._dynamic_bans[k])
            self._dynamic_bans.pop(oldest_ip, None)
            self._dynamic_reasons.pop(oldest_ip, None)

    def ban(
        self,
        ip: str,
        ttl_seconds: Optional[float] = None,
        reason: str = "",
    ) -> float:
        """Bloquea temporalmente una IP por `ttl_seconds` (o el TTL por defecto) y retorna su expiración."""
        with self._lock:
            eff_now = self._now()
            self.prune_expired(now=eff_now)
            if ip in self._static_ips:
                return float("inf")
            eff_ttl = float(self._default_ttl_seconds if ttl_seconds is None else ttl_seconds)
            if ip not in self._dynamic_bans:
                self._evict_if_full(eff_now)
            expires_at = eff_now + max(0.0, eff_ttl)
            self._dynamic_bans[ip] = expires_at
            if reason:
                self._dynamic_reasons[ip] = reason
            return expires_at

    def add(self, ip: str) -> None:
        """Compatibilidad tipo Set: agrega una IP como bloqueo temporal con TTL por defecto."""
        self.ban(ip)

    def discard(self, ip: str) -> None:
        with self._lock:
            self._static_ips.discard(ip)
            self._dynamic_bans.pop(ip, None)
            self._dynamic_reasons.pop(ip, None)

    def remove(self, ip: str) -> None:
        with self._lock:
            self.prune_expired()
            if ip not in self._static_ips and ip not in self._dynamic_bans:
                raise KeyError(ip)
            self.discard(ip)

    def clear(self) -> None:
        with self._lock:
            self._static_ips.clear()
            self._dynamic_bans.clear()
            self._dynamic_reasons.clear()

    def update(self, ips: Iterable[str]) -> None:
        with self._lock:
            for ip in ips:
                if ip in STATIC_IP_BLACKLIST:
                    self._static_ips.add(ip)
                else:
                    self.ban(ip)

    def reset(self) -> None:
        """Limpia los bloqueos dinámicos y restaura `STATIC_IP_BLACKLIST`."""
        with self._lock:
            self._dynamic_bans.clear()
            self._dynamic_reasons.clear()
            self._static_ips = set(STATIC_IP_BLACKLIST)

    def is_static(self, ip: str) -> bool:
        with self._lock:
            return ip in self._static_ips

    def is_dynamically_banned(self, ip: str, now: Optional[float] = None) -> bool:
        with self._lock:
            eff_now = self._now() if now is None else now
            self.prune_expired(now=eff_now)
            return ip in self._dynamic_bans and ip not in self._static_ips

    def remaining_ttl(self, ip: str, now: Optional[float] = None) -> int:
        with self._lock:
            eff_now = self._now() if now is None else now
            self.prune_expired(now=eff_now)
            if ip in self._static_ips:
                return -1
            exp = self._dynamic_bans.get(ip)
            if exp is None:
                return 0
            return max(1, math.ceil(exp - eff_now))

    def dynamic_count(self, now: Optional[float] = None) -> int:
        with self._lock:
            eff_now = self._now() if now is None else now
            self.prune_expired(now=eff_now)
            return len(self._dynamic_bans)

    def active_dynamic_bans(self, now: Optional[float] = None) -> Dict[str, float]:
        with self._lock:
            eff_now = self._now() if now is None else now
            self.prune_expired(now=eff_now)
            return dict(self._dynamic_bans)

    def __contains__(self, ip: object) -> bool:
        if not isinstance(ip, str):
            return False
        with self._lock:
            self.prune_expired()
            return ip in self._static_ips or ip in self._dynamic_bans

    def __iter__(self) -> Iterator[str]:
        with self._lock:
            self.prune_expired()
            return iter(list(self._static_ips | set(self._dynamic_bans.keys())))

    def __len__(self) -> int:
        with self._lock:
            self.prune_expired()
            return len(self._static_ips | set(self._dynamic_bans.keys()))


# Lista negra activa en memoria (estática + autobloqueos dinámicos con TTL de 5 minutos)
IP_BLACKLIST = ExpiringIPBlacklist(
    static_ips=STATIC_IP_BLACKLIST,
    default_ttl_seconds=DYNAMIC_IP_BAN_TTL_SECONDS,
)


def ban_ip_temporarily(
    ip: str,
    ttl_seconds: Optional[float] = None,
    reason: str = "",
) -> float:
    """Agrega una IP a `IP_BLACKLIST` de forma temporal con el TTL configurado (5 min por defecto)."""
    eff_ttl = settings.WAF_DYNAMIC_BAN_TTL_SECONDS if ttl_seconds is None else ttl_seconds
    return IP_BLACKLIST.ban(ip, ttl_seconds=eff_ttl, reason=reason)


# Patrones de ataque WAF (SQL Injection y Cross-Site Scripting)
WAF_MALICIOUS_PATTERNS = re.compile(
    r"(?:"
    r"'\s*or\s+['\"]?1['\"]?\s*=\s*['\"]?1"
    r"|\"\s*or\s+['\"]?1['\"]?\s*=\s*['\"]?1"
    r"|\bor\s+1\s*=\s*1\b"
    r"|\bdrop\s+table\b"
    r"|\bunion\s+(?:all\s+)?select\b"
    r"|;\s*delete\s+from\b"
    r"|;\s*update\s+\w+\s+set\b"
    r"|<script\b"
    r"|javascript\s*:"
    r"|\bsleep\s*\(\s*\d+\s*\)"
    r"|\bbenchmark\s*\("
    r")",
    re.IGNORECASE,
)

# Patrones de Path Traversal (incluye variantes decodificadas de %2e%2e%2f / %252e%252e%252f)
WAF_PATH_TRAVERSAL_PATTERNS = re.compile(
    r"(?:"
    r"(?:^|[/\\?&=;\s])\.\.[/\\]"
    r"|/etc/(?:passwd|shadow|hosts)\b"
    r"|/proc/self/"
    r"|(?:^|[/\\])(?:boot\.ini|win\.ini)\b"
    r")",
    re.IGNORECASE,
)

# Herramientas de ataque automatizado bloqueadas en capa de API / WAF
BLOCKED_ATTACK_USER_AGENTS = (
    "sqlmap",
    "nikto",
    "masscan",
    "acunetix",
    "nmap",
    "dirbuster",
    "havij",
    "zgrab",
    "nuclei",
)

CATALOG_READ_EXACT_PATHS: FrozenSet[str] = frozenset(
    {
        "/api/v1/products",
        "/api/v1/categories",
        "/api/v1/stores",
        "/api/v1/filters",
        "/api/v1/notifications/price-drops",
        "/api/v1/image-proxy",
        "/products",
    }
)
CATALOG_READ_PREFIXES: Tuple[str, ...] = (
    "/api/v1/products/",
    "/api/v1/categories/",
    "/api/v1/stores/",
    "/api/v1/filters/",
)
SENSITIVE_ABUSE_PREFIXES: Tuple[str, ...] = (
    "/api/v1/auth/",
    "/api/v1/payments/",
)


def is_catalog_read_endpoint(method: str, path: str) -> bool:
    """Identifica rutas de lectura de catálogo servidas desde caché RAM."""
    if (method or "GET").upper() not in {"GET", "HEAD"}:
        return False
    norm_path = (path or "").rstrip("/") or "/"
    return norm_path in CATALOG_READ_EXACT_PATHS or norm_path.startswith(CATALOG_READ_PREFIXES)


def is_sensitive_auth_or_payment_endpoint(method: str, path: str) -> bool:
    """Identifica endpoints mutantes sensibles de autenticación/OTP y pagos."""
    if (method or "GET").upper() not in {"POST", "PUT", "PATCH", "DELETE"}:
        return False
    norm_path = (path or "").rstrip("/") or "/"
    return norm_path.startswith(SENSITIVE_ABUSE_PREFIXES)


def classify_rate_limit_policy(method: str, path: str) -> Tuple[str, int, bool]:
    """
    Determina `(scope, max_requests_per_minute, allow_temp_ban_on_abuse)` según el endpoint:
    - Lecturas de catálogo en caché RAM (`GET /products*`, `/categories`, `/stores`, etc.):
      mínimo 240/min por IP y NUNCA banea en `IP_BLACKLIST`.
    - Endpoints sensibles de auth/pagos (`POST /auth/*`, `POST /payments/*`):
      30/min por IP y permite ban temporal (TTL) ante abuso reiterado.
    - Lecturas generales: 120/min por IP sin ban.
    - Escrituras generales: 120/min por IP en middleware (el detalle usa `check_write_rate_limit`).
    """
    if is_catalog_read_endpoint(method, path):
        return ("catalog_read", max(1, int(settings.RATE_LIMIT_READ_PER_MINUTE)), False)
    if is_sensitive_auth_or_payment_endpoint(method, path):
        return ("sensitive", max(1, int(settings.RATE_LIMIT_SENSITIVE_PER_MINUTE)), True)
    if (method or "GET").upper() in {"GET", "HEAD", "OPTIONS"}:
        return ("read", max(1, int(settings.RATE_LIMIT_GENERAL_READ_PER_MINUTE)), False)
    return ("general_write", max(1, int(settings.RATE_LIMIT_GENERAL_READ_PER_MINUTE)), False)

# Dominios retail verificados permitidos
ALLOWED_RETAIL_DOMAINS = {
    "falabella.com.pe",
    "www.falabella.com.pe",
    "simple.ripley.com.pe",
    "ripley.com.pe",
    "www.ripley.com.pe",
    "hiraoka.com.pe",
    "www.hiraoka.com.pe",
    "efe.com.pe",
    "www.efe.com.pe",
    "lacuracao.pe",
    "www.lacuracao.pe",
    "tottus.com.pe",
    "www.tottus.com.pe",
    "metro.pe",
    "www.metro.pe",
    "wong.pe",
    "www.wong.pe",
    "images.samsung.com",
    "store.storeimages.cdn-apple.com",
    "media.falabella.com",
    "rimage.ripley.com.pe",
    "dlcdnwebimgs.asus.com",
    "i02.appmifile.com",
    "www.lg.com",
}

CONTROL_CHAR_REGEX = re.compile(r"[\x00-\x1f\x7f]")
HTML_TAG_REGEX = re.compile(r"<[^>]+>")


# ==============================================================================
# 1. AUTENTICACIÓN ADMINISTRATIVA (X-API-Key con secrets.compare_digest)
# ==============================================================================

async def verify_admin_api_key(
    x_api_key: Optional[str] = Header(None, alias="X-API-Key")
) -> str:
    """Valida la cabecera X-API-Key usando secrets.compare_digest contra ataques de timing."""
    if not x_api_key:
        logger.warning("Intento de acceso administrativo sin cabecera X-API-Key")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Autenticación requerida: Cabecera 'X-API-Key' ausente.",
            headers={"WWW-Authenticate": "ApiKey"},
        )

    expected_key = settings.FINPRICE_ADMIN_API_KEY
    if not secrets.compare_digest(x_api_key, expected_key):
        logger.warning("Intento de acceso administrativo con X-API-Key inválida")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Acceso denegado: 'X-API-Key' inválida.",
        )

    return x_api_key


# ==============================================================================
# 2. RATE LIMITER POR IP CON VENTANA DESLIZANTE Y SCOPES
# ==============================================================================

class InMemoryRateLimiter:
    """Ventana deslizante de 60s por IP, thread-safe, sin autobloqueo por lectura de catálogo."""

    def __init__(
        self,
        clock: Optional[Callable[[], float]] = None,
        max_keys: int = 20_000,
    ) -> None:
        self._lock = threading.RLock()
        self._requests: Dict[str, List[float]] = defaultdict(list)
        self._violation_counts: Dict[str, int] = defaultdict(int)
        self._sensitive_abuse_hits: Dict[str, List[float]] = defaultdict(list)
        self._clock: Optional[Callable[[], float]] = clock
        self._max_keys: int = max(100, int(max_keys))

    def _now(self) -> float:
        return self._clock() if self._clock is not None else time.time()

    def _evict_stale_keys(self, now: float, window_seconds: int) -> None:
        if len(self._requests) < self._max_keys:
            return
        cutoff = now - window_seconds
        for k in list(self._requests.keys()):
            kept = [ts for ts in self._requests[k] if ts > cutoff]
            if kept:
                self._requests[k] = kept
            else:
                self._requests.pop(k, None)
                self._violation_counts.pop(k, None)
        while len(self._requests) >= self._max_keys:
            oldest_key = next(iter(self._requests))
            self._requests.pop(oldest_key, None)
            self._violation_counts.pop(oldest_key, None)

    def is_allowed(
        self,
        client_ip: str,
        max_requests: int = MAX_REQUESTS_PER_MINUTE_PER_IP,
        window_seconds: int = 60,
        scope: str = "default",
    ) -> Tuple[bool, int]:
        with self._lock:
            now = self._now()
            window_start = now - window_seconds
            key = f"{scope}:{client_ip}"

            timestamps = [ts for ts in self._requests.get(key, ()) if ts > window_start]
            if timestamps:
                self._requests[key] = timestamps
            else:
                self._requests.pop(key, None)

            if len(timestamps) >= max_requests:
                self._violation_counts[key] += 1
                earliest = timestamps[0]
                retry_after = max(1, math.ceil((earliest + window_seconds) - now))
                return False, retry_after

            if key not in self._requests:
                self._evict_stale_keys(now, window_seconds)
            self._violation_counts[key] = 0
            self._requests[key].append(now)
            return True, 0

    def record_sensitive_abuse(
        self,
        client_ip: str,
        window_seconds: int = SENSITIVE_ABUSE_WINDOW_SECONDS,
    ) -> int:
        """Registra un rechazo 429 en endpoints sensibles (auth/pagos) dentro de la ventana deslizante."""
        with self._lock:
            now = self._now()
            window_start = now - window_seconds
            hits = [ts for ts in self._sensitive_abuse_hits.get(client_ip, ()) if ts > window_start]
            hits.append(now)
            self._sensitive_abuse_hits[client_ip] = hits
            return len(hits)

    def clear_sensitive_abuse(self, client_ip: str) -> None:
        """Limpia el contador de abuso en endpoints sensibles para la IP dada."""
        with self._lock:
            self._sensitive_abuse_hits.pop(client_ip, None)

    def reset(self) -> None:
        """Reinicia los contadores y restaura IP_BLACKLIST a su estado base para pruebas automatizadas."""
        with self._lock:
            self._requests.clear()
            self._violation_counts.clear()
            self._sensitive_abuse_hits.clear()
            IP_BLACKLIST.reset()


rate_limiter = InMemoryRateLimiter()


def get_client_ip(request: Request) -> str:
    """Obtiene la IP real del cliente considerando cabeceras de proxy inverso (X-Forwarded-For / X-Real-IP)."""
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        return forwarded.split(",")[0].strip()
    real_ip = request.headers.get("X-Real-IP")
    if real_ip:
        return real_ip.strip()
    return request.client.host if request.client else "127.0.0.1"


def _multi_unquote(value: str, rounds: int = 2) -> str:
    decoded = value
    for _ in range(rounds):
        nxt = unquote(decoded)
        if nxt == decoded:
            break
        decoded = nxt
    return decoded


def inspect_request_for_waf_threats(request: Request) -> Optional[str]:
    """
    Inspecciona URL, query params y cabeceras en busca de payloads SQLi/XSS, path traversal
    o herramientas de ataque automatizado (sqlmap, nikto, masscan, etc.).
    """
    ua = (request.headers.get("User-Agent") or "").lower()
    for tool in BLOCKED_ATTACK_USER_AGENTS:
        if tool in ua:
            return f"Blocked automated attack scanner User-Agent: {tool}"

    raw_path_bytes = request.scope.get("raw_path")
    raw_path_str = (
        raw_path_bytes.decode("latin-1", errors="ignore")
        if isinstance(raw_path_bytes, (bytes, bytearray))
        else ""
    )
    decoded_raw_path = _multi_unquote(raw_path_str)
    decoded_path = _multi_unquote(request.url.path or "")
    decoded_query = _multi_unquote(request.url.query or "")
    combined = f"{decoded_raw_path} {decoded_path} {decoded_query}"

    if WAF_MALICIOUS_PATTERNS.search(combined):
        return "Blocked SQLi/XSS payload in URL/query"
    if WAF_PATH_TRAVERSAL_PATTERNS.search(combined):
        return "Blocked path traversal payload in URL/query"

    for hdr_name in ("X-Search", "Referer", "X-Custom-Payload"):
        hdr_val = request.headers.get(hdr_name)
        if hdr_val:
            decoded_hdr = _multi_unquote(hdr_val)
            if WAF_MALICIOUS_PATTERNS.search(decoded_hdr):
                return f"Blocked SQLi/XSS payload in header {hdr_name}"
            if WAF_PATH_TRAVERSAL_PATTERNS.search(decoded_hdr):
                return f"Blocked path traversal payload in header {hdr_name}"

    return None


class RateLimitAndWAFMiddleware(BaseHTTPMiddleware):
    """
    Middleware de Seguridad Integral (WAF + Blacklist con TTL + Rate Limiting diferenciado por IP):
    1. Excluye /ping (para UptimeRobot).
    2. Rechaza con HTTP 403 Forbidden cualquier IP en IP_BLACKLIST (estática o con ban temporal vigente).
    3. Inspecciona payloads SQLi/XSS, path traversal y escáneres de ataque: si detecta ataque real,
       agrega la IP a IP_BLACKLIST de forma temporal (TTL 5 min) y responde HTTP 403 Forbidden.
    4. Aplica límites diferenciados (240/min en lectura de catálogo en RAM, 120/min lectura general,
       30/min en rutas sensibles auth/pagos). Exceder el límite en lecturas devuelve HTTP 429 con
       Retry-After sin banear la IP; solo abuso reiterado en rutas sensibles activa ban temporal 403.
    """

    async def dispatch(self, request: Request, call_next):
        if request.url.path == "/ping":
            return await call_next(request)

        client_ip = get_client_ip(request)

        # 1. Verificar si la IP está en la lista negra (estática o ban dinámico vigente)
        if client_ip in IP_BLACKLIST:
            remaining = IP_BLACKLIST.remaining_ttl(client_ip)
            headers = {"Retry-After": str(remaining)} if remaining > 0 else None
            logger.warning(f"WAF 403: Petición rechazada para IP en lista negra {client_ip}")
            return JSONResponse(
                status_code=status.HTTP_403_FORBIDDEN,
                headers=headers,
                content={
                    "detail": f"Acceso bloqueado por WAF: La IP {client_ip} se encuentra en IP_BLACKLIST."
                },
            )

        # 2. Inspección WAF Anti-SQLi / Anti-XSS / Path Traversal / Anti-Scanner
        threat = inspect_request_for_waf_threats(request)
        if threat:
            ttl_seconds = max(1, int(settings.WAF_DYNAMIC_BAN_TTL_SECONDS))
            ban_ip_temporarily(client_ip, ttl_seconds=ttl_seconds, reason=threat)
            logger.warning(f"WAF Auto-Blacklist temporal ({ttl_seconds}s) para IP {client_ip}: {threat}")
            return JSONResponse(
                status_code=status.HTTP_403_FORBIDDEN,
                headers={"Retry-After": str(ttl_seconds)},
                content={
                    "detail": f"Acceso denegado por WAF ({threat}). IP {client_ip} agregada temporalmente a IP_BLACKLIST."
                },
            )

        # 3. Rate Limiting diferenciado por tipo de endpoint
        scope, max_req, allow_temp_ban_on_abuse = classify_rate_limit_policy(
            request.method, request.url.path
        )
        allowed, retry_after = rate_limiter.is_allowed(
            client_ip, max_requests=max_req, window_seconds=60, scope=scope
        )
        if not allowed:
            if allow_temp_ban_on_abuse:
                abuse_count = rate_limiter.record_sensitive_abuse(client_ip)
                if abuse_count >= MAX_VIOLATIONS_BEFORE_BLACKLIST:
                    ttl_seconds = max(1, int(settings.WAF_DYNAMIC_BAN_TTL_SECONDS))
                    ban_ip_temporarily(
                        client_ip,
                        ttl_seconds=ttl_seconds,
                        reason=f"Abuso reiterado de Rate Limit en {request.method} {request.url.path}",
                    )
                    rate_limiter.clear_sensitive_abuse(client_ip)
                    logger.warning(
                        f"IP {client_ip} bloqueada temporalmente ({ttl_seconds}s) en IP_BLACKLIST por abuso reiterado en {request.url.path}"
                    )
                    return JSONResponse(
                        status_code=status.HTTP_403_FORBIDDEN,
                        headers={"Retry-After": str(ttl_seconds)},
                        content={
                            "detail": f"IP {client_ip} bloqueada temporalmente en IP_BLACKLIST por abuso reiterado en endpoints sensibles."
                        },
                    )
            return JSONResponse(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                headers={"Retry-After": str(max(1, int(retry_after)))},
                content={
                    "detail": f"Rate limit exceeded: máximo {max_req} consultas por minuto por IP."
                },
            )

        request.state.rate_limit_checked = True
        response = await call_next(request)

        # 4. Abuso reiterado en endpoints sensibles de auth/pagos (429 emitidos por la ruta)
        if allow_temp_ban_on_abuse and response.status_code == status.HTTP_429_TOO_MANY_REQUESTS:
            abuse_count = rate_limiter.record_sensitive_abuse(client_ip)
            if abuse_count >= MAX_VIOLATIONS_BEFORE_BLACKLIST:
                ttl_seconds = max(1, int(settings.WAF_DYNAMIC_BAN_TTL_SECONDS))
                ban_ip_temporarily(
                    client_ip,
                    ttl_seconds=ttl_seconds,
                    reason=f"Abuso reiterado en {request.method} {request.url.path}",
                )
                rate_limiter.clear_sensitive_abuse(client_ip)
                logger.warning(
                    f"IP {client_ip} bloqueada temporalmente ({ttl_seconds}s) tras {abuse_count} respuestas 429 en {request.url.path}"
                )
                return JSONResponse(
                    status_code=status.HTTP_403_FORBIDDEN,
                    headers={"Retry-After": str(ttl_seconds)},
                    content={
                        "detail": f"IP {client_ip} bloqueada temporalmente en IP_BLACKLIST por abuso reiterado en endpoints sensibles."
                    },
                )

        return response


async def check_read_rate_limit(request: Request) -> None:
    """Limita lecturas según la política del endpoint (240/min catálogo en RAM, 120/min general)."""
    if getattr(request.state, "rate_limit_checked", False):
        return
    ip = get_client_ip(request)
    if ip in IP_BLACKLIST:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Acceso bloqueado: IP {ip} en lista negra.",
        )
    scope, max_req, _ = classify_rate_limit_policy(request.method, request.url.path)
    allowed, retry_after = rate_limiter.is_allowed(
        ip, max_requests=max_req, window_seconds=60, scope=scope
    )
    if not allowed:
        logger.warning("Rate limit de lectura excedido", extra={"client_ip": ip})
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Rate limit exceeded: máximo {max_req} consultas por minuto por IP.",
            headers={"Retry-After": str(max(1, int(retry_after)))},
        )


async def check_write_rate_limit(request: Request) -> None:
    """Limita escrituras a RATE_LIMIT_WRITE_PER_MINUTE."""
    ip = get_client_ip(request)
    if ip in IP_BLACKLIST:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Acceso bloqueado: IP {ip} en lista negra.",
        )
    allowed, retry_after = rate_limiter.is_allowed(
        ip, max_requests=settings.RATE_LIMIT_WRITE_PER_MINUTE, window_seconds=60, scope="write"
    )
    if not allowed:
        logger.warning("Rate limit de escritura excedido", extra={"client_ip": ip})
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Límite de peticiones de escritura excedido. Intenta más tarde.",
            headers={"Retry-After": str(retry_after)},
        )


# ==============================================================================
# 2.5 AUTENTICACIÓN POR TOKEN FIRMADO (HMAC-SHA256 / Bearer / X-FinPrice-Token)
# ==============================================================================

def create_api_access_token(
    client_id: str = "finprice-android-app",
    expires_in_seconds: int = 86400,
) -> Dict[str, Any]:
    """
    Genera un token firmado criptográficamente con HMAC-SHA256 para la App Android
    o clientes autorizados de FinPrice API.
    """
    now_ts = int(time.time())
    exp_ts = now_ts + expires_in_seconds
    payload = {
        "sub": client_id,
        "iat": now_ts,
        "exp": exp_ts,
        "scope": "read:catalog write:community",
        "iss": "FinPrice-api",
    }
    payload_bytes = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    b64_payload = base64.urlsafe_b64encode(payload_bytes).decode("ascii").rstrip("=")
    sig = hmac.new(
        settings.FINPRICE_TOKEN_SECRET.encode("utf-8"),
        b64_payload.encode("ascii"),
        hashlib.sha256,
    ).hexdigest()
    token = f"fp_tok_{b64_payload}.{sig}"
    return {
        "access_token": token,
        "token_type": "Bearer",
        "expires_in": expires_in_seconds,
        "client_id": client_id,
        "scope": payload["scope"],
    }


def verify_signed_token(token: str) -> Dict[str, Any]:
    """Verifica la firma HMAC-SHA256 y vigencia de un token emitido por FinPrice API."""
    raw = token.strip()
    if raw.lower().startswith("bearer "):
        raw = raw[7:].strip()
    if not raw.startswith("fp_tok_") or "." not in raw:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token de acceso inválido o con formato incorrecto.",
        )
    body_part = raw[len("fp_tok_"):]
    b64_payload, provided_sig = body_part.rsplit(".", 1)
    expected_sig = hmac.new(
        settings.FINPRICE_TOKEN_SECRET.encode("utf-8"),
        b64_payload.encode("ascii"),
        hashlib.sha256,
    ).hexdigest()
    if not secrets.compare_digest(provided_sig, expected_sig):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Firma criptográfica del token inválida.",
        )
    pad = "=" * ((4 - len(b64_payload) % 4) % 4)
    try:
        payload = json.loads(base64.urlsafe_b64decode(b64_payload + pad).decode("utf-8"))
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Payload del token corrupto.",
        )
    if int(payload.get("exp", 0)) < int(time.time()):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="El token de acceso ha expirado.",
        )
    return payload


async def verify_api_token_or_client(
    request: Request,
    authorization: Optional[str] = Header(None, alias="Authorization"),
    x_finprice_token: Optional[str] = Header(None, alias="X-FinPrice-Token"),
) -> Dict[str, Any]:
    """
    Valida el token firmado (Bearer o X-FinPrice-Token) si es enviado por el cliente,
    y bloquea herramientas de ataque automatizado (sqlmap, nikto, masscan, etc.).
    """
    ua = (request.headers.get("User-Agent") or "").lower()
    for blocked in BLOCKED_ATTACK_USER_AGENTS:
        if blocked in ua:
            ip = get_client_ip(request)
            ban_ip_temporarily(ip, reason=f"Blocked attack scanner User-Agent: {blocked}")
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Cliente bloqueado por seguridad: {blocked}",
            )
    raw_tok = x_finprice_token or authorization
    if raw_tok:
        tok_stripped = raw_tok.strip()
        if tok_stripped.lower().startswith("bearer "):
            tok_stripped = tok_stripped[7:].strip()
        if tok_stripped.startswith("fp_tok_"):
            return verify_signed_token(raw_tok)
        if tok_stripped.count(".") == 2:
            from app.core.auth import decode_access_token

            return decode_access_token(tok_stripped)
        return verify_signed_token(raw_tok)
    return {"sub": "android-public-client", "scope": "read:catalog"}


# ==============================================================================
# 3. PREVENCIÓN DE SSRF, XSS Y CARACTERES DE CONTROL
# ==============================================================================

def sanitize_input_text(text: Optional[str], max_length: int = 80) -> Optional[str]:
    """Sanitiza parámetros de consulta rechazando caracteres de control e inyecciones."""
    if text is None:
        return None

    cleaned = text.strip()
    if len(cleaned) > max_length:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"El parámetro excede la longitud máxima permitida de {max_length} caracteres.",
        )

    if CONTROL_CHAR_REGEX.search(cleaned):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="El parámetro contiene caracteres de control no permitidos.",
        )

    cleaned = HTML_TAG_REGEX.sub("", cleaned)
    return html.escape(cleaned)


def validate_safe_url(url: str, check_allowlist: bool = False) -> str:
    """
    Valida estrictamente que una URL:
    - Utilice el esquema seguro 'https://'
    - No apunte a rangos de IP privados, loopback o metadata de cloud
    - Opcionalmente pertenezca a la allowlist de retailers peruanos
    """
    if not url.startswith("https://"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="La URL debe utilizar obligatoriamente el protocolo seguro 'https://'.",
        )

    parsed = urlparse(url)
    hostname = parsed.hostname
    if not hostname:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="URL inválida: no contiene un nombre de host válido.",
        )

    if hostname.lower() in {"localhost", "127.0.0.1", "0.0.0.0"}:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Destino host no permitido por políticas de seguridad.",
        )

    try:
        ip = ipaddress.ip_address(hostname)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="No se permiten destinos en redes privadas o reservadas.",
            )
    except ValueError:
        pass

    if check_allowlist and hostname.lower() not in ALLOWED_RETAIL_DOMAINS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Dominio no autorizado en la lista blanca de retail: {hostname}",
        )

    return url
