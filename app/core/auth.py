"""
Módulo de autenticación, contraseñas PBKDF2-SHA256, JWT (HS256, RFC 7519) en Python puro,
verificación de Google Sign-In (`id_token`) y cálculo de estado de suscripciones.
Sin dependencias C externas adicionales ni cambios sobre el catálogo público.
"""
import base64
import hashlib
import hmac
import json
import secrets
import time
from datetime import datetime, timezone
from typing import Any, Dict, Optional

import httpx
from fastapi import Depends, Header, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import settings
from app.core.database import get_write_db
from app.core.logging import get_logger
from app.models.entities import Subscription, User

logger = get_logger("core.auth")

_PBKDF2_ITERATIONS = 260_000
_PBKDF2_PREFIX = "pbkdf2_sha256"
_GOOGLE_TOKENINFO_URL = "https://oauth2.googleapis.com/tokeninfo"

_EPHEMERAL_FALLBACK_JWT_SECRET: Optional[str] = None
_WARNED_MISSING_JWT_SECRET: bool = False


def get_jwt_secret() -> str:
    """
    Obtiene la clave secreta JWT desde `settings.JWT_SECRET_KEY`.
    Si no está configurada (p.ej. desarrollo/tests), genera una clave segura en memoria
    y emite una advertencia en el log una única vez.
    """
    global _EPHEMERAL_FALLBACK_JWT_SECRET, _WARNED_MISSING_JWT_SECRET
    configured = (settings.JWT_SECRET_KEY or "").strip()
    if configured:
        return configured

    if _EPHEMERAL_FALLBACK_JWT_SECRET is None:
        _EPHEMERAL_FALLBACK_JWT_SECRET = secrets.token_urlsafe(48)
    if not _WARNED_MISSING_JWT_SECRET:
        _WARNED_MISSING_JWT_SECRET = True
        logger.warning(
            "JWT_SECRET_KEY no está configurada en el entorno; usando clave efímera segura "
            "en memoria (en producción defina JWT_SECRET_KEY en Render)."
        )
    return _EPHEMERAL_FALLBACK_JWT_SECRET


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64url_decode(encoded: str) -> bytes:
    pad = "=" * ((4 - len(encoded) % 4) % 4)
    return base64.urlsafe_b64decode(encoded + pad)


def hash_password(password: str) -> str:
    """Hashea una contraseña usando PBKDF2-HMAC-SHA256 con salt aleatorio de 16 bytes."""
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, _PBKDF2_ITERATIONS)
    return f"{_PBKDF2_PREFIX}${_PBKDF2_ITERATIONS}${_b64url_encode(salt)}${_b64url_encode(dk)}"


def verify_password(password: str, password_hash: Optional[str]) -> bool:
    """Verifica una contraseña en tiempo constante con `hmac.compare_digest`."""
    if not password or not password_hash:
        return False
    parts = password_hash.split("$")
    if len(parts) != 4 or parts[0] != _PBKDF2_PREFIX:
        return False
    try:
        iterations = int(parts[1])
        salt = _b64url_decode(parts[2])
        expected_dk = _b64url_decode(parts[3])
    except Exception:
        return False
    if iterations <= 0 or not salt or not expected_dk:
        return False

    derived = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(derived, expected_dk)


def generate_otp_code() -> str:
    """Genera un código OTP numérico de 6 dígitos usando un CSPRNG."""
    return f"{secrets.randbelow(1_000_000):06d}"


def hash_otp_code(code: str) -> str:
    """Hashea un código OTP con SHA-256 y salt aleatorio de 16 bytes en formato `sha256$<salt>$<digest>`."""
    salt = secrets.token_hex(16)
    digest = hashlib.sha256(f"{salt}:{code.strip()}".encode("utf-8")).hexdigest()
    return f"sha256${salt}${digest}"


def verify_otp_code(code: str, code_hash: Optional[str]) -> bool:
    """Verifica un código OTP en tiempo constante contra su hash SHA-256 con salt."""
    cleaned_code = (code or "").strip()
    if not cleaned_code or not code_hash:
        return False
    parts = code_hash.split("$")
    if len(parts) != 3 or parts[0] != "sha256":
        return False
    salt, expected_digest = parts[1], parts[2]
    if not salt or not expected_digest:
        return False
    computed_digest = hashlib.sha256(f"{salt}:{cleaned_code}".encode("utf-8")).hexdigest()
    return hmac.compare_digest(computed_digest, expected_digest)


def create_access_token(
    user_id: str,
    email: str,
    expires_days: Optional[int] = None,
) -> str:
    """Genera un JWT HS256 (RFC 7519) en Python puro."""
    days = int(expires_days if expires_days is not None else settings.JWT_EXPIRE_DAYS)
    days = max(1, days)
    now_ts = int(time.time())
    exp_ts = now_ts + (days * 86400)

    header = {"alg": "HS256", "typ": "JWT"}
    payload = {
        "sub": str(user_id),
        "email": str(email).lower(),
        "iat": now_ts,
        "exp": exp_ts,
        "iss": "FinPrice-api",
    }

    header_b64 = _b64url_encode(json.dumps(header, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    payload_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    signing_input = f"{header_b64}.{payload_b64}"
    signature = hmac.new(
        get_jwt_secret().encode("utf-8"),
        signing_input.encode("ascii"),
        hashlib.sha256,
    ).digest()
    return f"{signing_input}.{_b64url_encode(signature)}"


def decode_access_token(token: str) -> Dict[str, Any]:
    """Valida firma HS256, estructura y expiración de un JWT en Python puro."""
    raw = (token or "").strip()
    if raw.lower().startswith("bearer "):
        raw = raw[7:].strip()

    parts = raw.split(".")
    if len(parts) != 3 or not all(parts):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token JWT inválido o con formato incorrecto.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    header_b64, payload_b64, sig_b64 = parts
    try:
        header = json.loads(_b64url_decode(header_b64).decode("utf-8"))
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Cabecera del token JWT corrupta.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if not isinstance(header, dict) or header.get("alg") != "HS256":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Algoritmo JWT no soportado.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    signing_input = f"{header_b64}.{payload_b64}"
    expected_sig = hmac.new(
        get_jwt_secret().encode("utf-8"),
        signing_input.encode("ascii"),
        hashlib.sha256,
    ).digest()
    try:
        provided_sig = _b64url_decode(sig_b64)
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Firma del token JWT inválida.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if not hmac.compare_digest(provided_sig, expected_sig):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Firma criptográfica del token JWT inválida.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    try:
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Payload del token JWT corrupto.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if not isinstance(payload, dict) or not payload.get("sub"):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token JWT sin sujeto válido.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    try:
        exp_ts = int(payload.get("exp", 0))
    except (TypeError, ValueError):
        exp_ts = 0

    if exp_ts <= int(time.time()):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="El token de acceso ha expirado.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return payload


async def verify_google_id_token(id_token: str) -> Dict[str, Any]:
    """
    Verifica un `id_token` de Google Sign-In consultando el endpoint `tokeninfo` de Google.
    Valida `email_verified == "true"` y que `aud` coincida con `GOOGLE_WEB_CLIENT_ID` si está configurado.
    """
    clean_token = (id_token or "").strip()
    if not clean_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="id_token de Google requerido.",
        )

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(
                _GOOGLE_TOKENINFO_URL,
                params={"id_token": clean_token},
            )
    except Exception as exc:
        logger.warning(f"Error de red verificando id_token con Google: {exc}")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="No se pudo verificar el token de Google en este momento.",
        )

    if resp.status_code != 200:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token de Google inválido o expirado.",
        )

    try:
        data = resp.json()
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Respuesta inválida al verificar token de Google.",
        )

    if not isinstance(data, dict):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token de Google inválido.",
        )

    email_verified = str(data.get("email_verified", "")).strip().lower()
    if email_verified != "true":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="La cuenta de Google no tiene el correo verificado.",
        )

    expected_aud = (settings.GOOGLE_WEB_CLIENT_ID or "").strip()
    if expected_aud and str(data.get("aud") or "").strip() != expected_aud:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="El token de Google no pertenece a esta aplicación (aud inválido).",
        )

    if data.get("exp") is not None:
        try:
            if int(data["exp"]) <= int(time.time()):
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="El token de Google ha expirado.",
                )
        except (TypeError, ValueError):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="El token de Google tiene expiración inválida.",
            )

    google_sub = str(data.get("sub") or "").strip()
    email = str(data.get("email") or "").strip().lower()
    if not google_sub or not email:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="El token de Google no contiene identificador o correo válido.",
        )

    full_name = str(
        data.get("name") or data.get("given_name") or email.split("@", 1)[0]
    ).strip()
    avatar_url = str(data.get("picture") or "").strip() or None

    return {
        "sub": google_sub,
        "email": email,
        "full_name": full_name or "Usuario FinPrice",
        "avatar_url": avatar_url,
    }


def extract_saved_card(sub: Optional[Subscription]) -> Optional[Dict[str, Any]]:
    """Extrae los metadatos PCI-safe de la tarjeta guardada (sin PAN ni CVV) para Tu Billetera Fin."""
    if sub is None:
        return None
    last4 = (getattr(sub, "saved_card_last4", None) or "").strip()
    if not last4:
        return None
    brand = (getattr(sub, "saved_card_brand", None) or "card").strip().lower() or "card"
    holder = getattr(sub, "saved_card_holder", None)
    clean_holder = holder.strip() if isinstance(holder, str) and holder.strip() else None
    return {
        "brand": brand,
        "last4": last4,
        "exp_month": getattr(sub, "saved_card_exp_month", None),
        "exp_year": getattr(sub, "saved_card_exp_year", None),
        "holder": clean_holder,
    }


def compute_subscription_state(
    sub: Optional[Subscription],
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Calcula el estado efectivo de la suscripción (plan, status, expiración, tarjeta segura y acceso Pro activo)."""
    ref_now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    if sub is None:
        return {
            "plan": "free",
            "subscription_status": "none",
            "subscription_expires_at": None,
            "has_active_pro": False,
            "auto_renew": False,
            "provider": "none",
            "saved_card": None,
        }

    plan = (sub.plan or "free").strip().lower()
    raw_status = (sub.status or "none").strip().lower()
    if raw_status == "canceled":
        raw_status = "cancelled"

    expires_at = sub.expires_at
    if expires_at is not None and expires_at.tzinfo is not None:
        expires_at = expires_at.astimezone(timezone.utc).replace(tzinfo=None)

    effective_status = "none"
    has_active_pro = False
    effective_auto_renew = False

    if plan == "pro":
        if expires_at is not None and expires_at <= ref_now:
            effective_status = "expired"
            has_active_pro = False
            effective_auto_renew = False
        elif raw_status == "active":
            effective_status = "active"
            has_active_pro = True
            effective_auto_renew = bool(sub.auto_renew)
        elif raw_status == "cancelled":
            effective_status = "cancelled"
            has_active_pro = bool(expires_at is not None and expires_at > ref_now)
            effective_auto_renew = False
        else:
            effective_status = "none"
            has_active_pro = False
            effective_auto_renew = False
    else:
        effective_status = "cancelled" if raw_status == "cancelled" else "none"
        has_active_pro = False
        effective_auto_renew = False

    return {
        "plan": plan,
        "subscription_status": effective_status,
        "subscription_expires_at": expires_at.isoformat() if expires_at else None,
        "has_active_pro": has_active_pro,
        "auto_renew": effective_auto_renew,
        "provider": (sub.provider or "none").strip().lower(),
        "saved_card": extract_saved_card(sub),
    }


async def get_current_user(
    authorization: Optional[str] = Header(None, alias="Authorization"),
    session: AsyncSession = Depends(get_write_db),
) -> User:
    """Dependencia FastAPI que autentica al usuario mediante `Authorization: Bearer <jwt>`."""
    if not authorization or not authorization.strip().lower().startswith("bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Autenticación requerida: cabecera 'Authorization: Bearer <token>' ausente.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    payload = decode_access_token(authorization)
    user_id = str(payload["sub"])

    res = await session.execute(
        select(User)
        .options(selectinload(User.subscription))
        .where(User.id == user_id)
    )
    user = res.scalar_one_or_none()
    if user is None or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Usuario no encontrado o cuenta desactivada.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user
