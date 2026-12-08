"""
Rate limiter en memoria con ventana deslizante (Python puro, thread-safe y asyncio-safe)
para proteger los endpoints de autenticación y envío/verificación de OTP contra abuso y fuerza bruta.
Diseñado para Render Free (sin Redis, memoria acotada) y extracción de IP real detrás de proxy.
"""
from collections import deque
import ipaddress
import math
import threading
import time
from typing import Callable, Deque, Dict, NoReturn, Optional, Sequence, Tuple

from fastapi import HTTPException, Request, status

# Límites de envío de OTP (protege cuota de Brevo)
OTP_SEND_EMAIL_15M_LIMIT = 3
OTP_SEND_EMAIL_15M_WINDOW = 15 * 60
OTP_SEND_EMAIL_1H_LIMIT = 5
OTP_SEND_EMAIL_1H_WINDOW = 60 * 60
OTP_SEND_IP_1H_LIMIT = 10
OTP_SEND_IP_1H_WINDOW = 60 * 60

# Límites de verificación de OTP (anti-fuerza bruta)
OTP_VERIFY_FAIL_EMAIL_15M_LIMIT = 8
OTP_VERIFY_FAIL_EMAIL_15M_WINDOW = 15 * 60
OTP_VERIFY_IP_15M_LIMIT = 15
OTP_VERIFY_IP_15M_WINDOW = 15 * 60

# Límites de registro y login
REGISTER_IP_1H_LIMIT = 5
REGISTER_IP_1H_WINDOW = 60 * 60
LOGIN_FAIL_IP_EMAIL_15M_LIMIT = 10
LOGIN_FAIL_IP_EMAIL_15M_WINDOW = 15 * 60

# Límites de pruebas push FCM por usuario e IP
FCM_TEST_USER_5M_LIMIT = 3
FCM_TEST_USER_5M_WINDOW = 5 * 60
FCM_TEST_IP_15M_LIMIT = 10
FCM_TEST_IP_15M_WINDOW = 15 * 60

# Límites estrictos de intentos de pago Checkout Pro por usuario e IP
PAYMENT_CHECKOUT_USER_10M_LIMIT = 5
PAYMENT_CHECKOUT_USER_10M_WINDOW = 10 * 60
PAYMENT_CHECKOUT_IP_15M_LIMIT = 15
PAYMENT_CHECKOUT_IP_15M_WINDOW = 15 * 60

# Límites del asesor de compras IA (protege cuota de Groq por usuario e IP)
ASSISTANT_CHAT_USER_1M_LIMIT = 20
ASSISTANT_CHAT_USER_1M_WINDOW = 60
ASSISTANT_CHAT_IP_1M_LIMIT = 30
ASSISTANT_CHAT_IP_1M_WINDOW = 60


def _parse_valid_ip(raw: Optional[str]) -> Optional[str]:
    """Valida una IP IPv4/IPv6 (removiendo puerto opcional) y retorna su forma canónica."""
    if not raw:
        return None
    candidate = raw.strip().strip('"').strip("'")
    if not candidate:
        return None

    try:
        return str(ipaddress.ip_address(candidate))
    except ValueError:
        pass

    # Formato [IPv6]:puerto
    if candidate.startswith("[") and "]" in candidate:
        host_part, rest = candidate[1:].split("]", 1)
        if not rest or (rest.startswith(":") and rest[1:].isdigit()):
            try:
                return str(ipaddress.ip_address(host_part))
            except ValueError:
                return None
        return None

    # Formato IPv4:puerto
    if candidate.count(":") == 1:
        host_part, port_part = candidate.split(":", 1)
        if port_part.isdigit():
            try:
                ip_obj = ipaddress.ip_address(host_part)
                if isinstance(ip_obj, ipaddress.IPv4Address):
                    return str(ip_obj)
            except ValueError:
                return None

    return None


def extract_client_ip(request: Request) -> str:
    """
    Extrae la IP real del cliente respetando `X-Forwarded-For` (primer IP válida de Render),
    luego `X-Real-IP`, luego `request.client.host`, con fallback seguro a `127.0.0.1`.
    """
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        for entry in forwarded.split(","):
            parsed = _parse_valid_ip(entry)
            if parsed is not None:
                return parsed

    real_ip = _parse_valid_ip(request.headers.get("X-Real-IP"))
    if real_ip is not None:
        return real_ip

    client_host = request.client.host if request.client else None
    parsed_client = _parse_valid_ip(client_host)
    if parsed_client is not None:
        return parsed_client

    return "127.0.0.1"


def normalize_rate_limit_email(email: Optional[str]) -> str:
    """Normaliza correos en minúsculas y sin espacios extremos para claves de rate limit."""
    return (email or "").strip().lower()


def format_rate_limit_message(retry_after_seconds: int) -> str:
    """Genera el mensaje de bloqueo temporal en español redondeando hacia arriba en minutos."""
    minutes = max(1, math.ceil(max(1, int(retry_after_seconds)) / 60))
    unit = "minuto" if minutes == 1 else "minutos"
    return f"Demasiados intentos. Espera {minutes} {unit} antes de volver a intentarlo."


def raise_rate_limit_exceeded(retry_after_seconds: int) -> NoReturn:
    """Lanza HTTP 429 Too Many Requests con header `Retry-After` y mensaje en español."""
    retry_after = max(1, int(retry_after_seconds))
    raise HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail=format_rate_limit_message(retry_after),
        headers={"Retry-After": str(retry_after)},
    )


class SlidingWindowRateLimiter:
    """
    Limitador de tasa por ventana deslizante en memoria, protegido con `threading.RLock`
    para seguridad concurrente en hilos y tareas `asyncio`.
    """

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        max_buckets: int = 10_000,
    ) -> None:
        self._lock = threading.RLock()
        self._buckets: Dict[str, Deque[float]] = {}
        self._bucket_windows: Dict[str, int] = {}
        self._clock = clock
        self._max_buckets = max(100, int(max_buckets))

    def _prune(self, key: str, window_seconds: int, now: float) -> Deque[float]:
        dq = self._buckets.get(key)
        if dq is None:
            return deque()
        cutoff = now - window_seconds
        while dq and dq[0] <= cutoff:
            dq.popleft()
        if not dq:
            self._buckets.pop(key, None)
            self._bucket_windows.pop(key, None)
            return deque()
        return dq

    def _maybe_evict_stale(self, now: float) -> None:
        if len(self._buckets) < self._max_buckets:
            return
        for key in list(self._buckets.keys()):
            win = self._bucket_windows.get(key, 3600)
            self._prune(key, win, now)
        while len(self._buckets) >= self._max_buckets:
            oldest_key = next(iter(self._buckets))
            self._buckets.pop(oldest_key, None)
            self._bucket_windows.pop(oldest_key, None)

    def check(
        self,
        key: str,
        *,
        limit: int,
        window_seconds: int,
        now: Optional[float] = None,
    ) -> Tuple[bool, int]:
        """Verifica si `key` tiene cupo disponible sin registrar un nuevo evento."""
        with self._lock:
            eff_now = self._clock() if now is None else now
            dq = self._prune(key, window_seconds, eff_now)
            if len(dq) >= limit:
                retry_after = max(1, math.ceil((dq[0] + window_seconds) - eff_now))
                return False, retry_after
            return True, 0

    def record(
        self,
        key: str,
        *,
        window_seconds: int,
        now: Optional[float] = None,
    ) -> int:
        """Registra un evento en la ventana deslizante de `key` y retorna el total vigente."""
        with self._lock:
            eff_now = self._clock() if now is None else now
            self._maybe_evict_stale(eff_now)
            dq = self._prune(key, window_seconds, eff_now)
            dq.append(eff_now)
            self._buckets[key] = dq
            prev_win = self._bucket_windows.get(key, 0)
            if window_seconds > prev_win:
                self._bucket_windows[key] = window_seconds
            return len(dq)

    def check_many(
        self,
        rules: Sequence[Tuple[str, int, int]],
        *,
        now: Optional[float] = None,
    ) -> Tuple[bool, int]:
        """Evalúa atómicamente múltiples reglas `(key, limit, window_seconds)` sin registrar."""
        with self._lock:
            eff_now = self._clock() if now is None else now
            allowed_all = True
            max_retry_after = 0
            for key, limit, window_seconds in rules:
                allowed, retry_after = self.check(
                    key,
                    limit=limit,
                    window_seconds=window_seconds,
                    now=eff_now,
                )
                if not allowed:
                    allowed_all = False
                    if retry_after > max_retry_after:
                        max_retry_after = retry_after
            return allowed_all, max_retry_after

    def record_many(
        self,
        rules: Sequence[Tuple[str, int]],
        *,
        now: Optional[float] = None,
    ) -> None:
        """Registra atómicamente múltiples pares `(key, window_seconds)` en la misma marca temporal."""
        with self._lock:
            eff_now = self._clock() if now is None else now
            for key, window_seconds in rules:
                self.record(key, window_seconds=window_seconds, now=eff_now)

    def check_and_record_many(
        self,
        rules: Sequence[Tuple[str, int, int]],
        *,
        now: Optional[float] = None,
    ) -> Tuple[bool, int]:
        """Evalúa atómicamente múltiples reglas y solo registra si todas pasan."""
        with self._lock:
            eff_now = self._clock() if now is None else now
            allowed, retry_after = self.check_many(rules, now=eff_now)
            if not allowed:
                return False, retry_after
            self.record_many([(key, win) for key, _, win in rules], now=eff_now)
            return True, 0

    def reset_key(self, key: str) -> None:
        """Elimina una clave específica (p.ej. al iniciar sesión exitosamente)."""
        with self._lock:
            self._buckets.pop(key, None)
            self._bucket_windows.pop(key, None)

    def reset(self) -> None:
        """Limpia todos los contadores en memoria (útil entre pruebas)."""
        with self._lock:
            self._buckets.clear()
            self._bucket_windows.clear()


auth_rate_limiter = SlidingWindowRateLimiter()


def reset_rate_limits() -> None:
    """Reinicia todos los contadores del rate limiter de autenticación y OTP."""
    auth_rate_limiter.reset()


def _otp_send_rules(client_ip: str, email: str) -> Tuple[Tuple[str, int, int], ...]:
    norm_email = normalize_rate_limit_email(email)
    return (
        (f"otp_send:email_15m:{norm_email}", OTP_SEND_EMAIL_15M_LIMIT, OTP_SEND_EMAIL_15M_WINDOW),
        (f"otp_send:email_1h:{norm_email}", OTP_SEND_EMAIL_1H_LIMIT, OTP_SEND_EMAIL_1H_WINDOW),
        (f"otp_send:ip_1h:{client_ip}", OTP_SEND_IP_1H_LIMIT, OTP_SEND_IP_1H_WINDOW),
    )


def check_otp_send_rate_limit(client_ip: str, email: str) -> None:
    """Verifica límites duales de envío OTP (3/correo/15m, 5/correo/1h, 10/IP/1h)."""
    allowed, retry_after = auth_rate_limiter.check_many(_otp_send_rules(client_ip, email))
    if not allowed:
        raise_rate_limit_exceeded(retry_after)


def record_otp_send(client_ip: str, email: str) -> None:
    """Registra un envío OTP en las ventanas por correo y por IP."""
    rules = _otp_send_rules(client_ip, email)
    auth_rate_limiter.record_many([(key, win) for key, _, win in rules])


def _otp_verify_fail_email_key(email: str) -> str:
    return f"otp_verify_fail:email_15m:{normalize_rate_limit_email(email)}"


def enforce_otp_verify_rate_limit(client_ip: str, email: str) -> None:
    """
    Evalúa atómicamente los límites de verificación OTP:
    - Máximo 8 intentos fallidos por correo cada 15 min
    - Máximo 15 intentos por IP cada 15 min
    Si ambos pasan, registra el intento de la IP.
    """
    fail_email_key = _otp_verify_fail_email_key(email)
    ip_key = f"otp_verify:ip_15m:{client_ip}"
    rules = (
        (fail_email_key, OTP_VERIFY_FAIL_EMAIL_15M_LIMIT, OTP_VERIFY_FAIL_EMAIL_15M_WINDOW),
        (ip_key, OTP_VERIFY_IP_15M_LIMIT, OTP_VERIFY_IP_15M_WINDOW),
    )
    with auth_rate_limiter._lock:
        allowed, retry_after = auth_rate_limiter.check_many(rules)
        if not allowed:
            raise_rate_limit_exceeded(retry_after)
        auth_rate_limiter.record(ip_key, window_seconds=OTP_VERIFY_IP_15M_WINDOW)


def record_otp_verify_failure(email: str) -> None:
    """Registra un intento fallido de verificación OTP para el correo normalizado."""
    auth_rate_limiter.record(
        _otp_verify_fail_email_key(email),
        window_seconds=OTP_VERIFY_FAIL_EMAIL_15M_WINDOW,
    )


def reset_otp_verify_failures(email: str) -> None:
    """Limpia el contador de intentos fallidos OTP del correo tras verificación exitosa."""
    auth_rate_limiter.reset_key(_otp_verify_fail_email_key(email))


def enforce_register_rate_limit(client_ip: str) -> None:
    """Aplica el límite de máximo 5 registros por IP cada hora."""
    allowed, retry_after = auth_rate_limiter.check_and_record_many(
        ((f"auth_register:ip_1h:{client_ip}", REGISTER_IP_1H_LIMIT, REGISTER_IP_1H_WINDOW),)
    )
    if not allowed:
        raise_rate_limit_exceeded(retry_after)


def _login_fail_key(client_ip: str, email: str) -> str:
    return f"auth_login_fail:ip_email_15m:{client_ip}:{normalize_rate_limit_email(email)}"


def check_login_rate_limit(client_ip: str, email: str) -> None:
    """Verifica máximo 10 intentos fallidos de login por combinación IP/correo cada 15 min."""
    allowed, retry_after = auth_rate_limiter.check(
        _login_fail_key(client_ip, email),
        limit=LOGIN_FAIL_IP_EMAIL_15M_LIMIT,
        window_seconds=LOGIN_FAIL_IP_EMAIL_15M_WINDOW,
    )
    if not allowed:
        raise_rate_limit_exceeded(retry_after)


def record_login_failure(client_ip: str, email: str) -> None:
    """Registra un fallo de credenciales para la combinación IP/correo."""
    auth_rate_limiter.record(
        _login_fail_key(client_ip, email),
        window_seconds=LOGIN_FAIL_IP_EMAIL_15M_WINDOW,
    )


def reset_login_failures(client_ip: str, email: str) -> None:
    """Resetea los fallos de login de la combinación IP/correo tras un login exitoso."""
    auth_rate_limiter.reset_key(_login_fail_key(client_ip, email))


def enforce_fcm_test_rate_limit(client_ip: str, user_id: str) -> None:
    """Aplica límite simple para POST /users/me/fcm-test (3/usuario/5m y 10/IP/15m)."""
    rules = (
        (f"fcm_test:user_5m:{user_id}", FCM_TEST_USER_5M_LIMIT, FCM_TEST_USER_5M_WINDOW),
        (f"fcm_test:ip_15m:{client_ip}", FCM_TEST_IP_15M_LIMIT, FCM_TEST_IP_15M_WINDOW),
    )
    allowed, retry_after = auth_rate_limiter.check_and_record_many(rules)
    if not allowed:
        raise_rate_limit_exceeded(retry_after)


def enforce_payment_checkout_rate_limit(client_ip: str, user_id: str) -> None:
    """Aplica límite estricto para POST /api/v1/payments/checkout (5/usuario/10m y 15/IP/15m)."""
    rules = (
        (
            f"payment_checkout:user_10m:{user_id}",
            PAYMENT_CHECKOUT_USER_10M_LIMIT,
            PAYMENT_CHECKOUT_USER_10M_WINDOW,
        ),
        (
            f"payment_checkout:ip_15m:{client_ip}",
            PAYMENT_CHECKOUT_IP_15M_LIMIT,
            PAYMENT_CHECKOUT_IP_15M_WINDOW,
        ),
    )
    allowed, retry_after = auth_rate_limiter.check_and_record_many(rules)
    if not allowed:
        raise_rate_limit_exceeded(retry_after)


def enforce_assistant_chat_rate_limit(client_ip: str, user_id: str) -> None:
    """Aplica límite para POST /api/v1/assistant/chat (20/usuario/1m y 30/IP/1m)."""
    rules = (
        (
            f"assistant_chat:user_1m:{user_id}",
            ASSISTANT_CHAT_USER_1M_LIMIT,
            ASSISTANT_CHAT_USER_1M_WINDOW,
        ),
        (
            f"assistant_chat:ip_1m:{client_ip}",
            ASSISTANT_CHAT_IP_1M_LIMIT,
            ASSISTANT_CHAT_IP_1M_WINDOW,
        ),
    )
    allowed, retry_after = auth_rate_limiter.check_and_record_many(rules)
    if not allowed:
        raise_rate_limit_exceeded(retry_after)
