"""
Servicio de pagos PCI-DSS safe para Plan Pro de FinPrice (S/ 10.00 / 30 días)
integrado con Mercado Pago (`POST /preapproval` para tarjeta recurrente y
`POST /v1/orders` para Yape pago único de 30 días) en Python puro con `httpx`.

Garantías de seguridad:
- Nunca recibe, procesa, almacena ni loguea datos sensibles de tarjeta (PAN, CVV),
  OTP de Yape, número de documento del pagador, tokens de un solo uso ni secretos MP.
- Fija el monto ("10.00" PEN / 10.0) y duración (30 días) exclusivamente en servidor.
- Protege contra doble cobro mediante idempotencia por `(user_id, idempotency_key)` y `external_id`.
- Verifica webhooks mediante firma HMAC-SHA256 (`x-signature`) y consulta autoritativa
  contra Mercado Pago (`/v1/orders/{id}`, `/preapproval/{id}`, `/authorized_payments/{id}`)
  con el Access Token del servidor.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import hmac
import json
import re
from typing import Any, Dict, Mapping, Optional, Sequence
import uuid

from fastapi import HTTPException, status
import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import compute_subscription_state
from app.core.config import (
    PRO_PLAN_AMOUNT_FLOAT,
    PRO_PLAN_AMOUNT_PEN,
    PRO_PLAN_CURRENCY,
    PRO_PLAN_DURATION_DAYS,
    settings,
)
from app.core.logging import get_logger
from app.models.entities import PaymentTransaction, Subscription, User, utc_now_naive
from app.models.schemas import (
    DeleteSavedCardResponseSchema,
    MercadoPagoWebhookResponseSchema,
    PaymentCheckoutRequestSchema,
    PaymentCheckoutResponseSchema,
    PaymentConfigResponseSchema,
    SavedCardSchema,
)
from app.services.email_service import (
    send_subscription_activated_email,
    send_subscription_cancelled_email,
)

logger = get_logger("services.payments")

MERCADOPAGO_ORDERS_URL = "https://api.mercadopago.com/v1/orders"
MERCADOPAGO_PREAPPROVAL_URL = "https://api.mercadopago.com/preapproval"
MERCADOPAGO_AUTHORIZED_PAYMENTS_URL = "https://api.mercadopago.com/authorized_payments"
MERCADOPAGO_BACK_URL = "https://finprice-api.onrender.com/"
MERCADOPAGO_PROVIDER = "mercadopago"

_ORDER_ID_PATTERN = re.compile(r"^[A-Za-z0-9_\-]{1,120}$")
_EXTERNAL_REF_PATTERN = re.compile(
    r"^finprice_pro_([0-9a-fA-F\-]{36})_([A-Za-z0-9\-]+)$"
)
_SAFE_CODE_PATTERN = re.compile(r"^[A-Za-z0-9_\.\-]{2,80}$")
_HEX_SHA256_PATTERN = re.compile(r"^[0-9a-fA-F]{64}$")
_LAST4_PATTERN = re.compile(r"^\d{4}$")
_REDACT_BEARER_PATTERN = re.compile(r"(?i)\bBearer\s+\S+")
_REDACT_MP_KEY_PATTERN = re.compile(r"\b(?:APP_USR|TEST)-[A-Za-z0-9_\-]{6,}\b", re.IGNORECASE)
_REDACT_TOK_PATTERN = re.compile(r"\btok_[A-Za-z0-9_\-]{6,}\b", re.IGNORECASE)
_REDACT_PAN_PATTERN = re.compile(r"(?<!\d)(?:\d[\s\-]?){13,19}(?!\d)")
_REDACT_CVV_PATTERN = re.compile(r"(?i)\b(cvv|cvc|security[_ ]?code)\b(\s*[:=]\s*)\d{3,4}\b")
_REDACT_DOC_PATTERN = re.compile(r"(?i)\b(dni|ruc|doc(?:ument)?[_ ]?number)\b(\s*[:=]\s*)\d{8,11}\b")

_EXPLICIT_CARD_REJECTION_CODES = frozenset(
    {
        "cc_rejected_insufficient_amount",
        "insufficient_amount",
        "cc_rejected_bad_filled_security_code",
        "bad_filled_security_code",
        "cc_rejected_bad_filled_date",
        "bad_filled_date",
        "cc_rejected_bad_filled_card_number",
        "cc_rejected_bad_filled_other",
        "bad_filled_card_data",
        "expired_card",
        "cc_rejected_call_for_authorize",
        "required_call_for_authorize",
        "call_for_authorize",
        "cc_rejected_card_disabled",
        "card_disabled",
        "cc_rejected_duplicated_payment",
        "duplicated_payment",
        "cc_rejected_high_risk",
        "high_risk",
        "cc_rejected_blacklist",
        "blacklist",
        "cc_rejected_max_attempts",
        "max_attempts_exceeded",
        "cc_rejected_invalid_installments",
    }
)

_APPROVED_ORDER_OR_PAYMENT_STATUSES = frozenset({"processed", "approved", "accredited"})
_APPROVED_PREAPPROVAL_STATUSES = frozenset({"authorized", "active", "approved", "processed"})
_REJECTED_ORDER_STATUSES = frozenset(
    {"failed", "rejected", "canceled", "cancelled", "expired", "refunded", "charged_back"}
)
_PENDING_STATUSES = frozenset(
    {"pending", "in_process", "action_required", "waiting_payment", "authorized", "created"}
)

_REJECTION_MESSAGES_ES: Dict[str, str] = {
    "cc_rejected_insufficient_amount": "Tu tarjeta no cuenta con fondos suficientes para completar el pago.",
    "insufficient_amount": "Tu cuenta o medio de pago no tiene saldo suficiente para completar la compra.",
    "cc_rejected_bad_filled_security_code": "El código de seguridad (CVV) de la tarjeta es incorrecto.",
    "bad_filled_security_code": "El código de seguridad (CVV) de la tarjeta es incorrecto.",
    "cc_rejected_bad_filled_date": "La fecha de vencimiento de la tarjeta es incorrecta.",
    "bad_filled_date": "La fecha de vencimiento de la tarjeta es incorrecta.",
    "cc_rejected_bad_filled_card_number": "Revisa el número de tarjeta ingresado.",
    "cc_rejected_bad_filled_other": "Revisa los datos ingresados del medio de pago.",
    "bad_filled_card_data": "Los datos del medio de pago son incorrectos. Verifica e inténtalo de nuevo.",
    "expired_card": "La tarjeta ingresada se encuentra vencida.",
    "cc_rejected_call_for_authorize": "Tu banco requiere autorización previa para aprobar este cobro. Comunícate con tu entidad emisora.",
    "required_call_for_authorize": "Tu banco o entidad requiere autorización previa para aprobar el pago.",
    "call_for_authorize": "Tu banco requiere autorización previa para aprobar este cobro.",
    "cc_rejected_card_disabled": "Tu tarjeta no está habilitada para compras por internet. Actívala en la app de tu banco.",
    "card_disabled": "Tu tarjeta o medio de pago se encuentra deshabilitado para compras en línea.",
    "cc_rejected_duplicated_payment": "Ya registraste un pago similar hace unos instantes. Verifica tu suscripción antes de reintentar.",
    "duplicated_payment": "Pago duplicado detectado. Espera un momento o verifica el estado de tu Plan Pro.",
    "cc_rejected_high_risk": "El pago fue rechazado por las validaciones de seguridad antifraude.",
    "high_risk": "El pago fue rechazado por las validaciones de seguridad antifraude.",
    "cc_rejected_blacklist": "No pudimos procesar el pago con este medio de pago por políticas de seguridad.",
    "blacklist": "No pudimos procesar el pago con este medio de pago por políticas de seguridad.",
    "cc_rejected_max_attempts": "Superaste el número máximo de intentos permitidos. Intenta más tarde o usa otro medio de pago.",
    "max_attempts_exceeded": "Superaste el límite de intentos permitidos. Genera un nuevo intento más tarde.",
    "cc_rejected_invalid_installments": "La cantidad de cuotas seleccionada no es válida para esta tarjeta.",
    "invalid_otp": "El código de aprobación de Yape es inválido o ha expirado. Genera un nuevo código en tu app Yape.",
    "otp_invalid": "El código de aprobación de Yape es inválido o ha expirado. Genera un nuevo código en tu app Yape.",
    "yape_invalid_otp": "El código de aprobación de Yape es inválido o ha expirado. Genera un nuevo código en tu app Yape.",
    "invalid_yape_otp": "El código de aprobación de Yape es inválido o ha expirado. Genera un nuevo código en tu app Yape.",
    "expired_otp": "El código de aprobación de Yape expiró. Genera un nuevo código e inténtalo nuevamente.",
    "otp_expired": "El código de aprobación de Yape expiró. Genera un nuevo código e inténtalo nuevamente.",
    "invalid_card_token": "El token de pago expiró o es inválido. Vuelve a generar los datos desde la app.",
    "invalid_token": "El token de pago expiró o es inválido. Vuelve a intentarlo.",
    "token_expired": "El token de pago expiró. Vuelve a intentarlo.",
    "processing_error": "Mercado Pago presentó un error temporal al procesar el cobro. Inténtalo nuevamente.",
    "cc_rejected_other_reason": "Tu entidad financiera no autorizó el pago. Intenta con otro medio de pago.",
    "other_reason": "No se pudo completar el cobro con este medio de pago. Intenta con otro método.",
    "amount_mismatch": f"El monto validado no coincide con el precio oficial del Plan Pro (S/ {PRO_PLAN_AMOUNT_PEN}).",
    "currency_mismatch": "La moneda validada no coincide con Soles peruanos (PEN).",
}


def _to_saved_card_schema(raw: Optional[Dict[str, Any]]) -> Optional[SavedCardSchema]:
    if not isinstance(raw, dict):
        return None
    if not (raw.get("last4") or "").strip():
        return None
    return SavedCardSchema(**raw)


def get_mercadopago_public_config(
    subscription: Optional[Subscription] = None,
) -> PaymentConfigResponseSchema:
    """Retorna la configuración pública de pagos y estado de Billetera Fin (nunca expone secretos)."""
    sub_state = compute_subscription_state(subscription)
    return PaymentConfigResponseSchema(
        provider=MERCADOPAGO_PROVIDER,
        public_key=settings.MERCADOPAGO_PUBLIC_KEY,
        plan_pro_price=PRO_PLAN_AMOUNT_FLOAT,
        currency=PRO_PLAN_CURRENCY,
        duration_days=PRO_PLAN_DURATION_DAYS,
        configured=settings.mercadopago_configured,
        is_sandbox=settings.mercadopago_is_sandbox,
        subscription_status=sub_state["subscription_status"],
        auto_renew=sub_state["auto_renew"],
        saved_card=_to_saved_card_schema(sub_state.get("saved_card")),
    )


def build_external_reference(user_id: str, idempotency_key: str) -> str:
    """Construye una referencia externa determinística <= 64 caracteres."""
    prefix = f"finprice_pro_{user_id}_{idempotency_key[:12]}"
    return prefix[:64]


def parse_user_id_from_external_reference(external_reference: Optional[str]) -> Optional[str]:
    """Extrae el `user_id` UUID desde `external_reference` si coincide con el formato de FinPrice."""
    if not external_reference:
        return None
    match = _EXTERNAL_REF_PATTERN.match(str(external_reference).strip())
    if not match:
        return None
    return match.group(1)


def resolve_mp_payment_method_type(
    payment_method: str,
    payment_method_id: str,
    payment_type_id: Optional[str] = None,
) -> str:
    """Determina el `payment_method.type` esperado por Mercado Pago Orders API v1."""
    if payment_method == "yape" or payment_method_id == "yape":
        return "debit_card"
    if payment_type_id in {"credit_card", "debit_card", "prepaid_card"}:
        return payment_type_id
    if payment_method_id.startswith("deb"):
        return "debit_card"
    return "credit_card"


def translate_mp_status_detail(
    status_detail: Optional[str],
    *,
    normalized_status: str,
    payment_method: str = "card",
    auto_renew: bool = False,
) -> str:
    """Traduce códigos de estado/rechazo de Mercado Pago a mensajes claros en español."""
    if normalized_status == "approved":
        if payment_method == "card" and auto_renew:
            return "¡Suscripción activada! Tu Plan Pro mensual está activo con renovación automática."
        return "¡Pago aprobado! Tu Plan Pro está activo por 30 días."
    if normalized_status == "pending":
        return "Tu pago está en proceso de validación. Activaremos tu Plan Pro apenas se confirme."

    code = (status_detail or "").strip().lower()
    if code in _REJECTION_MESSAGES_ES:
        if payment_method == "yape" and code == "insufficient_amount":
            return f"Tu cuenta Yape no cuenta con saldo suficiente para completar el pago de S/ {PRO_PLAN_AMOUNT_PEN}."
        return _REJECTION_MESSAGES_ES[code]

    if "otp" in code:
        return _REJECTION_MESSAGES_ES["invalid_otp"]
    if "insufficient" in code:
        return (
            f"Tu cuenta Yape no cuenta con saldo suficiente para completar el pago de S/ {PRO_PLAN_AMOUNT_PEN}."
            if payment_method == "yape"
            else _REJECTION_MESSAGES_ES["cc_rejected_insufficient_amount"]
        )
    if "security_code" in code or "cvv" in code:
        return _REJECTION_MESSAGES_ES["cc_rejected_bad_filled_security_code"]
    if "authorize" in code:
        return _REJECTION_MESSAGES_ES["cc_rejected_call_for_authorize"]
    if "token" in code:
        return _REJECTION_MESSAGES_ES["invalid_card_token"]

    if payment_method == "yape":
        return "No pudimos completar el cobro con Yape. Verifica tu código de aprobación o saldo e inténtalo nuevamente."
    return "Tu pago fue rechazado por la entidad financiera. Verifica los datos o intenta con otro medio de pago."


def _safe_load_metadata(raw_json: Optional[str]) -> Dict[str, Any]:
    if not raw_json:
        return {}
    try:
        parsed = json.loads(raw_json)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass
    return {}


def _sanitize_code(raw: Any) -> Optional[str]:
    if raw is None:
        return None
    cleaned = str(raw).strip().lower()
    if _SAFE_CODE_PATTERN.match(cleaned):
        return cleaned
    return None


def _sanitize_last4(raw: Any) -> Optional[str]:
    if raw is None:
        return None
    cleaned = str(raw).strip()
    if _LAST4_PATTERN.match(cleaned):
        return cleaned
    return None


def _extract_safe_mp_error_code(resp_json: Any) -> str:
    """Extrae únicamente un código de error seguro desde una respuesta 4xx de Mercado Pago."""
    if not isinstance(resp_json, dict):
        return "processing_error"

    direct_detail = _sanitize_code(resp_json.get("status_detail"))
    if direct_detail:
        return direct_detail

    for container_key in ("errors", "cause"):
        items = resp_json.get(container_key)
        if isinstance(items, list):
            for item in items:
                if not isinstance(item, dict):
                    continue
                code = _sanitize_code(item.get("code"))
                if code:
                    return _map_mp_api_error_code(code, item.get("message") or item.get("description"))
                msg_hint = _infer_error_code_from_message(item.get("message") or item.get("description"))
                if msg_hint:
                    return msg_hint

    msg_hint = _infer_error_code_from_message(resp_json.get("message") or resp_json.get("error"))
    if msg_hint:
        return msg_hint

    direct_code = _sanitize_code(resp_json.get("code") or resp_json.get("error"))
    if direct_code:
        return direct_code

    return "processing_error"


def _infer_error_code_from_message(raw_msg: Any) -> Optional[str]:
    if not raw_msg:
        return None
    msg = str(raw_msg).lower()
    if "otp" in msg:
        return "invalid_otp"
    if "insufficient" in msg:
        return "insufficient_amount"
    if "security_code" in msg or "security code" in msg or "cvv" in msg:
        return "cc_rejected_bad_filled_security_code"
    if "token" in msg:
        return "invalid_card_token"
    if "authorize" in msg:
        return "cc_rejected_call_for_authorize"
    return None


def _map_mp_api_error_code(code: str, message: Any) -> str:
    inferred = _infer_error_code_from_message(message)
    if inferred:
        return inferred
    if code in _REJECTION_MESSAGES_ES:
        return code
    if "token" in code:
        return "invalid_card_token"
    if "otp" in code:
        return "invalid_otp"
    return code


def _extract_raw_mp_error_message(resp_json: Any, fallback_text: str = "") -> str:
    """Extrae texto legible de error desde la respuesta JSON de Mercado Pago (o fallback)."""
    if isinstance(resp_json, dict):
        parts = []
        for key in ("message", "error_description", "error", "status_detail"):
            val = resp_json.get(key)
            if isinstance(val, str) and val.strip():
                parts.append(val.strip())
        for container_key in ("errors", "cause"):
            items = resp_json.get(container_key)
            if isinstance(items, list):
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    for subkey in ("message", "description", "code"):
                        subval = item.get(subkey)
                        if isinstance(subval, str) and subval.strip():
                            parts.append(subval.strip())
        if parts:
            return " | ".join(dict.fromkeys(parts))
    return (fallback_text or "").strip()


def _sanitize_mp_error_message(
    raw_message: Any,
    *,
    sensitive_values: Sequence[Optional[str]] = (),
    max_len: int = 200,
) -> str:
    """Sanitiza y trunca un mensaje de error de Mercado Pago garantizando cero fuga de secretos/PCI."""
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", str(raw_message or "")).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    if not cleaned:
        return ""

    for secret_val in sensitive_values:
        if isinstance(secret_val, str):
            trimmed = secret_val.strip()
            if len(trimmed) >= 4 and trimmed in cleaned:
                cleaned = cleaned.replace(trimmed, "[REDACTED]")

    cleaned = _REDACT_BEARER_PATTERN.sub("Bearer [REDACTED]", cleaned)
    cleaned = _REDACT_MP_KEY_PATTERN.sub("[REDACTED]", cleaned)
    cleaned = _REDACT_TOK_PATTERN.sub("[REDACTED]", cleaned)
    cleaned = _REDACT_PAN_PATTERN.sub("[REDACTED]", cleaned)
    cleaned = _REDACT_CVV_PATTERN.sub(r"\1\2[REDACTED]", cleaned)
    cleaned = _REDACT_DOC_PATTERN.sub(r"\1\2[REDACTED]", cleaned)

    if len(cleaned) > max_len:
        return cleaned[: max(0, max_len - 3)].rstrip() + "..."
    return cleaned


def _log_mp_http_error(
    *,
    endpoint: str,
    http_status: int,
    resp_json: Any,
    resp_text: str,
    user_id: str,
    idempotency_key: str = "",
    sensitive_values: Sequence[Optional[str]] = (),
) -> str:
    """Registra en WARNING metadatos sanitizados de error HTTP de Mercado Pago y retorna `mp_error_code`."""
    mp_error_code = _extract_safe_mp_error_code(resp_json)
    raw_msg = _extract_raw_mp_error_message(resp_json, fallback_text=resp_text)
    mp_error_message = _sanitize_mp_error_message(
        raw_msg,
        sensitive_values=sensitive_values,
        max_len=200,
    )
    logger.warning(
        f"Mercado Pago respondió HTTP {http_status} en {endpoint} ({mp_error_code}): {mp_error_message}",
        extra={
            "user_id": user_id,
            "idempotency_key": idempotency_key,
            "mp_endpoint": endpoint,
            "mp_http_status": http_status,
            "mp_error_code": mp_error_code,
            "mp_error_message": mp_error_message,
        },
    )
    return mp_error_code


def _should_fallback_preapproval_to_orders_in_sandbox(
    *,
    is_sandbox: bool,
    http_status: int,
    mp_error_code: str,
) -> bool:
    """
    Habilita fallback automático `/preapproval` -> `/v1/orders` únicamente en Sandbox
    cuando `/preapproval` falla con 4xx (excepto 401 o rechazos explícitos de tarjeta/CVV/fondos).
    """
    if not is_sandbox:
        return False
    if not (400 <= http_status < 500) or http_status == 401:
        return False
    if mp_error_code in _EXPLICIT_CARD_REJECTION_CODES:
        return False
    return True


def _build_mp_orders_body(
    *,
    user_email: str,
    external_reference: str,
    payment_method_id: str,
    mp_payment_type: str,
    token: str,
    installments: int,
    payer_doc_type: Optional[str],
    payer_doc_number: Optional[str],
) -> Dict[str, Any]:
    payer_payload: Dict[str, Any] = {"email": user_email}
    if payer_doc_number:
        payer_payload["identification"] = {
            "type": payer_doc_type or "DNI",
            "number": payer_doc_number,
        }
    return {
        "type": "online",
        "processing_mode": "automatic",
        "total_amount": PRO_PLAN_AMOUNT_PEN,
        "external_reference": external_reference,
        "description": "FinPrice Plan Pro (30 días)",
        "payer": payer_payload,
        "transactions": {
            "payments": [
                {
                    "amount": PRO_PLAN_AMOUNT_PEN,
                    "payment_method": {
                        "id": payment_method_id,
                        "type": mp_payment_type,
                        "token": token,
                        "installments": installments,
                    },
                }
            ]
        },
    }


def _validate_currency_and_amount(
    raw_currency: Any,
    raw_amount: Any,
) -> Optional[str]:
    """Valida moneda PEN y monto >= PRO_PLAN_AMOUNT_PEN. Retorna código de error o None si válido."""
    if raw_currency is not None and str(raw_currency).strip().upper() != PRO_PLAN_CURRENCY:
        return "currency_mismatch"
    if raw_amount is not None:
        try:
            paid_dec = Decimal(str(raw_amount))
            if paid_dec < Decimal(PRO_PLAN_AMOUNT_PEN):
                return "amount_mismatch"
        except (InvalidOperation, ValueError, TypeError):
            return "amount_mismatch"
    return None


def classify_mp_order_response(order_data: Dict[str, Any]) -> Dict[str, Any]:
    """
    Evalúa la respuesta oficial de Mercado Pago Orders API v1 y valida monto/moneda.
    """
    order_id = str(order_data.get("id") or "").strip() or None
    external_reference = str(order_data.get("external_reference") or "").strip() or None
    order_status = str(order_data.get("status") or "").strip().lower()
    order_status_detail = str(order_data.get("status_detail") or "").strip().lower()

    transactions = order_data.get("transactions")
    payments = transactions.get("payments") if isinstance(transactions, dict) else None
    first_payment: Dict[str, Any] = (
        payments[0] if isinstance(payments, list) and payments and isinstance(payments[0], dict) else {}
    )

    payment_id = str(first_payment.get("id") or "").strip() or None
    payment_status = str(first_payment.get("status") or "").strip().lower()
    payment_status_detail = str(first_payment.get("status_detail") or "").strip().lower()

    pm_obj = first_payment.get("payment_method") if isinstance(first_payment.get("payment_method"), dict) else {}
    resp_pm_id = _sanitize_code(pm_obj.get("id"))
    resp_pm_type = _sanitize_code(pm_obj.get("type"))

    effective_detail = payment_status_detail or order_status_detail or None

    raw_currency = (
        order_data.get("currency")
        or order_data.get("currency_id")
        or first_payment.get("currency")
        or first_payment.get("currency_id")
    )
    raw_amount = (
        first_payment.get("paid_amount")
        if first_payment.get("paid_amount") is not None
        else first_payment.get("amount")
        if first_payment.get("amount") is not None
        else order_data.get("total_paid_amount")
        if order_data.get("total_paid_amount") is not None
        else order_data.get("total_amount")
    )
    mismatch = _validate_currency_and_amount(raw_currency, raw_amount)
    if mismatch:
        return {
            "order_id": order_id,
            "external_reference": external_reference,
            "payment_id": payment_id,
            "normalized_status": "rejected",
            "status_detail": mismatch,
            "order_status": order_status,
            "payment_method_id": resp_pm_id,
            "payment_type_id": resp_pm_type,
        }

    order_approved = (
        order_status in _APPROVED_ORDER_OR_PAYMENT_STATUSES
        and order_status_detail == "accredited"
    )
    payment_approved = (
        payment_status in _APPROVED_ORDER_OR_PAYMENT_STATUSES
        and payment_status_detail == "accredited"
        and order_status not in _REJECTED_ORDER_STATUSES
    )

    if order_approved or payment_approved:
        normalized_status = "approved"
        effective_detail = effective_detail or "accredited"
    elif (
        order_status in _REJECTED_ORDER_STATUSES
        or payment_status in _REJECTED_ORDER_STATUSES
    ):
        normalized_status = "rejected"
    elif (
        order_status in _PENDING_STATUSES
        or payment_status in _PENDING_STATUSES
    ):
        normalized_status = "pending"
    else:
        normalized_status = "rejected"

    return {
        "order_id": order_id,
        "external_reference": external_reference,
        "payment_id": payment_id,
        "normalized_status": normalized_status,
        "status_detail": effective_detail,
        "order_status": order_status,
        "payment_method_id": resp_pm_id,
        "payment_type_id": resp_pm_type,
    }


def classify_mp_preapproval_response(preapproval_data: Dict[str, Any]) -> Dict[str, Any]:
    """
    Evalúa la respuesta oficial de Mercado Pago `/preapproval` (suscripción recurrente mensual)
    y valida monto/moneda.
    """
    preapproval_id = str(preapproval_data.get("id") or "").strip() or None
    external_reference = str(preapproval_data.get("external_reference") or "").strip() or None
    raw_status = str(preapproval_data.get("status") or "").strip().lower()
    raw_detail = str(preapproval_data.get("status_detail") or "").strip().lower() or None
    resp_pm_id = _sanitize_code(preapproval_data.get("payment_method_id"))

    card_obj = preapproval_data.get("card") if isinstance(preapproval_data.get("card"), dict) else {}
    last_four_digits = _sanitize_last4(
        preapproval_data.get("last_four_digits") or card_obj.get("last_four_digits")
    )

    auto_recurring = (
        preapproval_data.get("auto_recurring")
        if isinstance(preapproval_data.get("auto_recurring"), dict)
        else {}
    )
    raw_currency = (
        auto_recurring.get("currency_id")
        or preapproval_data.get("currency_id")
        or preapproval_data.get("currency")
    )
    raw_amount = (
        auto_recurring.get("transaction_amount")
        if auto_recurring.get("transaction_amount") is not None
        else preapproval_data.get("transaction_amount")
    )
    mismatch = _validate_currency_and_amount(raw_currency, raw_amount)
    if mismatch:
        return {
            "preapproval_id": preapproval_id,
            "external_reference": external_reference,
            "raw_status": raw_status,
            "normalized_status": "rejected",
            "status_detail": mismatch,
            "payment_method_id": resp_pm_id,
            "last_four_digits": last_four_digits,
        }

    if raw_status in _APPROVED_PREAPPROVAL_STATUSES:
        normalized_status = "approved"
        effective_detail = raw_detail or "authorized"
    elif raw_status in {"pending", "in_process", "waiting_payment", "created"}:
        normalized_status = "pending"
        effective_detail = raw_detail or raw_status
    else:
        normalized_status = "rejected"
        effective_detail = raw_detail or raw_status or "cc_rejected_other_reason"

    return {
        "preapproval_id": preapproval_id,
        "external_reference": external_reference,
        "raw_status": raw_status,
        "normalized_status": normalized_status,
        "status_detail": effective_detail,
        "payment_method_id": resp_pm_id,
        "last_four_digits": last_four_digits,
    }


def classify_mp_authorized_payment_response(auth_pay_data: Dict[str, Any]) -> Dict[str, Any]:
    """
    Evalúa la respuesta de Mercado Pago `/authorized_payments/{id}` para cobros de renovación mensual.
    """
    auth_payment_id = str(auth_pay_data.get("id") or "").strip() or None
    preapproval_id = str(auth_pay_data.get("preapproval_id") or "").strip() or None
    external_reference = str(auth_pay_data.get("external_reference") or "").strip() or None

    payment_obj = (
        auth_pay_data.get("payment")
        if isinstance(auth_pay_data.get("payment"), dict)
        else {}
    )
    payment_id = str(payment_obj.get("id") or auth_pay_data.get("payment_id") or "").strip() or None
    top_status = str(auth_pay_data.get("status") or "").strip().lower()
    payment_status = str(payment_obj.get("status") or "").strip().lower()
    payment_detail = (
        str(payment_obj.get("status_detail") or auth_pay_data.get("status_detail") or "")
        .strip()
        .lower()
        or None
    )
    pm_id = _sanitize_code(payment_obj.get("payment_method_id") or auth_pay_data.get("payment_method_id"))
    pm_type = _sanitize_code(payment_obj.get("payment_type_id") or auth_pay_data.get("payment_type_id"))

    raw_currency = (
        payment_obj.get("currency_id")
        or auth_pay_data.get("currency_id")
        or auth_pay_data.get("currency")
    )
    raw_amount = (
        payment_obj.get("transaction_amount")
        if payment_obj.get("transaction_amount") is not None
        else auth_pay_data.get("transaction_amount")
    )
    mismatch = _validate_currency_and_amount(raw_currency, raw_amount)
    if mismatch:
        return {
            "auth_payment_id": auth_payment_id,
            "preapproval_id": preapproval_id,
            "external_reference": external_reference,
            "payment_id": payment_id,
            "raw_status": payment_status or top_status,
            "normalized_status": "rejected",
            "status_detail": mismatch,
            "payment_method_id": pm_id,
            "payment_type_id": pm_type,
        }

    if top_status in _REJECTED_ORDER_STATUSES or payment_status in _REJECTED_ORDER_STATUSES:
        normalized_status = "rejected"
    elif (
        payment_status in _APPROVED_ORDER_OR_PAYMENT_STATUSES
        or top_status in {"processed", "approved", "authorized", "accredited"}
    ):
        normalized_status = "approved"
        payment_detail = payment_detail or "accredited"
    elif top_status in _PENDING_STATUSES or payment_status in _PENDING_STATUSES:
        normalized_status = "pending"
    else:
        normalized_status = "rejected"

    return {
        "auth_payment_id": auth_payment_id,
        "preapproval_id": preapproval_id,
        "external_reference": external_reference,
        "payment_id": payment_id,
        "raw_status": payment_status or top_status,
        "normalized_status": normalized_status,
        "status_detail": payment_detail,
        "payment_method_id": pm_id,
        "payment_type_id": pm_type,
    }


def verify_mercadopago_webhook_signature(
    *,
    x_signature: Optional[str],
    x_request_id: Optional[str],
    data_id: Optional[str],
    secret: str,
) -> bool:
    """
    Valida la firma HMAC-SHA256 del webhook de Mercado Pago (`x-signature: ts=...,v1=...`)
    sobre el manifest `id:<data.id>;request-id:<x-request-id>;ts:<ts>;`.
    """
    clean_secret = (secret or "").strip()
    if not clean_secret:
        return True
    if not x_signature:
        return False

    parts_map: Dict[str, str] = {}
    for segment in str(x_signature).split(","):
        if "=" not in segment:
            continue
        k, v = segment.split("=", 1)
        key = k.strip().lower()
        val = v.strip()
        if key and val:
            parts_map[key] = val

    ts_val = parts_map.get("ts")
    v1_val = parts_map.get("v1")
    if not ts_val or not v1_val or not _HEX_SHA256_PATTERN.match(v1_val):
        return False

    v1_lower = v1_val.lower()
    clean_req_id = (x_request_id or "").strip()
    clean_data_id = (data_id or "").strip()

    candidate_ids = []
    if clean_data_id:
        lowered = clean_data_id.lower()
        candidate_ids.append(lowered)
        if lowered != clean_data_id:
            candidate_ids.append(clean_data_id)
    else:
        candidate_ids.append("")

    secret_bytes = clean_secret.encode("utf-8")
    for cand_id in candidate_ids:
        manifest_parts = []
        if cand_id:
            manifest_parts.append(f"id:{cand_id};")
        if clean_req_id:
            manifest_parts.append(f"request-id:{clean_req_id};")
        manifest_parts.append(f"ts:{ts_val};")
        manifest = "".join(manifest_parts)
        expected_sig = hmac.new(
            secret_bytes,
            manifest.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        if hmac.compare_digest(expected_sig, v1_lower):
            return True

    return False


async def _activate_or_extend_pro_subscription(
    session: AsyncSession,
    user_id: str,
    now: datetime,
    *,
    auto_renew: bool = False,
    provider_subscription_id: Optional[str] = None,
    saved_card: Optional[Dict[str, Any]] = None,
) -> Subscription:
    """
    Activa o extiende el Plan Pro (+30 días desde max(now, current_expires_at)),
    configura `auto_renew`, `provider_subscription_id` y metadatos PCI-safe de tarjeta.
    """
    sub = (
        await session.execute(
            select(Subscription).where(Subscription.user_id == user_id)
        )
    ).scalar_one_or_none()

    if sub is None:
        sub = Subscription(
            id=str(uuid.uuid4()),
            user_id=user_id,
            plan="pro",
            status="active",
            provider=MERCADOPAGO_PROVIDER,
            provider_subscription_id=provider_subscription_id,
            expires_at=now + timedelta(days=PRO_PLAN_DURATION_DAYS),
            auto_renew=bool(auto_renew),
            created_at=now,
            updated_at=now,
        )
        if isinstance(saved_card, dict) and (saved_card.get("last4") or "").strip():
            sub.saved_card_brand = (saved_card.get("brand") or "card").strip().lower() or "card"
            sub.saved_card_last4 = str(saved_card["last4"]).strip()
            sub.saved_card_exp_month = saved_card.get("exp_month")
            sub.saved_card_exp_year = saved_card.get("exp_year")
            sub.saved_card_holder = saved_card.get("holder")
        session.add(sub)
        return sub

    current_exp = sub.expires_at
    if current_exp is not None and current_exp.tzinfo is not None:
        current_exp = current_exp.astimezone(timezone.utc).replace(tzinfo=None)

    base_dt = current_exp if (current_exp is not None and current_exp > now) else now
    sub.plan = "pro"
    sub.status = "active"
    sub.provider = MERCADOPAGO_PROVIDER
    sub.expires_at = base_dt + timedelta(days=PRO_PLAN_DURATION_DAYS)
    sub.auto_renew = bool(auto_renew)
    if provider_subscription_id:
        sub.provider_subscription_id = provider_subscription_id
    if isinstance(saved_card, dict) and (saved_card.get("last4") or "").strip():
        sub.saved_card_brand = (saved_card.get("brand") or "card").strip().lower() or "card"
        sub.saved_card_last4 = str(saved_card["last4"]).strip()
        sub.saved_card_exp_month = saved_card.get("exp_month")
        sub.saved_card_exp_year = saved_card.get("exp_year")
        sub.saved_card_holder = saved_card.get("holder")
    sub.updated_at = now
    return sub


def _build_safe_metadata(
    *,
    payment_id: Optional[str],
    payment_method_id: Optional[str],
    payment_type_id: Optional[str],
    installments: int,
    status_detail: Optional[str],
    payer_doc_type: Optional[str],
    subscription_granted: bool,
    expires_at: Optional[str],
    source: str,
    preapproval_id: Optional[str] = None,
    order_id: Optional[str] = None,
    sandbox_orders_fallback: bool = False,
    auto_renew: bool = False,
    is_renewal: bool = False,
) -> str:
    payload: Dict[str, Any] = {
        "payment_id": payment_id,
        "preapproval_id": preapproval_id,
        "order_id": order_id,
        "sandbox_orders_fallback": bool(sandbox_orders_fallback),
        "payment_method_id": payment_method_id,
        "payment_type_id": payment_type_id,
        "installments": installments,
        "status_detail": status_detail,
        "payer_doc_type": payer_doc_type,
        "subscription_granted": bool(subscription_granted),
        "auto_renew": bool(auto_renew),
        "is_renewal": bool(is_renewal),
        "expires_at": expires_at,
        "source": source,
    }
    return json.dumps(payload, ensure_ascii=False)


async def _build_idempotent_checkout_response(
    session: AsyncSession,
    *,
    user_id: str,
    tx: PaymentTransaction,
    fallback_method_id: str,
) -> PaymentCheckoutResponseSchema:
    meta = _safe_load_metadata(tx.metadata_json)
    sub = (
        await session.execute(
            select(Subscription).where(Subscription.user_id == user_id)
        )
    ).scalar_one_or_none()
    sub_state = compute_subscription_state(sub)
    method_id = str(meta.get("payment_method_id") or fallback_method_id or tx.payment_method)
    is_card = tx.payment_method == "card"
    used_orders_fallback = bool(meta.get("sandbox_orders_fallback")) or (
        is_card and bool(meta.get("order_id")) and not meta.get("preapproval_id")
    )
    is_preapproval = is_card and not used_orders_fallback
    preapproval_id = (meta.get("preapproval_id") or tx.external_id) if is_preapproval else None
    order_id = meta.get("order_id") if is_preapproval else (meta.get("order_id") or tx.external_id)
    return PaymentCheckoutResponseSchema(
        status="approved",
        status_detail=str(meta.get("status_detail") or ("authorized" if is_preapproval else "accredited")),
        message="Pago ya procesado anteriormente. Tu Plan Pro está activo.",
        order_id=order_id,
        payment_id=meta.get("payment_id"),
        preapproval_id=preapproval_id,
        payment_method=tx.payment_method,
        payment_method_id=method_id,
        amount_pen=round(float(tx.amount_pen), 2),
        currency=tx.currency,
        plan=sub_state["plan"],
        subscription_status=sub_state["subscription_status"],
        has_active_pro=sub_state["has_active_pro"],
        auto_renew=sub_state["auto_renew"],
        expires_at=sub_state["subscription_expires_at"],
        saved_card=_to_saved_card_schema(sub_state.get("saved_card")),
        idempotent_replay=True,
    )


async def _send_activation_email_safe(
    *,
    to_email: str,
    full_name: Optional[str],
    payment_method: str,
    expires_at: Optional[datetime],
    operation_id: Optional[str],
    auto_renew: bool,
    is_renewal: bool,
    card_brand: Optional[str],
    card_last4: Optional[str],
) -> None:
    try:
        await send_subscription_activated_email(
            to_email=to_email,
            full_name=full_name,
            payment_method=payment_method,
            amount_pen=PRO_PLAN_AMOUNT_PEN,
            expires_at=expires_at,
            operation_id=operation_id,
            auto_renew=auto_renew,
            is_renewal=is_renewal,
            card_brand=card_brand,
            card_last4=card_last4,
        )
    except Exception as exc:
        logger.warning(f"No se pudo enviar correo de activación Plan Pro vía Brevo: {type(exc).__name__}")


async def _send_cancellation_email_safe(
    *,
    to_email: str,
    full_name: Optional[str],
    expires_at: Optional[datetime],
    reason: Optional[str] = None,
) -> None:
    try:
        await send_subscription_cancelled_email(
            to_email=to_email,
            full_name=full_name,
            expires_at=expires_at,
            reason=reason,
        )
    except Exception as exc:
        logger.warning(f"No se pudo enviar correo de cancelación Plan Pro vía Brevo: {type(exc).__name__}")


async def cancel_mercadopago_preapproval(preapproval_id: str) -> Dict[str, Any]:
    """
    Cancela realmente una suscripción recurrente en Mercado Pago invocando:
    `PUT https://api.mercadopago.com/preapproval/{preapproval_id}` con `{"status": "cancelled"}`.
    Lanza HTTP 502 si Mercado Pago falla o no confirma la cancelación.
    """
    clean_id = (preapproval_id or "").strip()
    if not clean_id or not _ORDER_ID_PATTERN.match(clean_id):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="El identificador de suscripción recurrente es inválido.",
        )

    access_token = (settings.MERCADOPAGO_ACCESS_TOKEN or "").strip()
    if not access_token:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="La pasarela de pagos no está configurada para cancelar la suscripción recurrente.",
        )

    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
    }
    try:
        timeout = httpx.Timeout(connect=10.0, read=20.0, write=10.0, pool=10.0)
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.put(
                f"{MERCADOPAGO_PREAPPROVAL_URL}/{clean_id}",
                headers=headers,
                json={"status": "cancelled"},
            )
    except (httpx.TimeoutException, httpx.RequestError) as exc:
        logger.warning(
            "Error de red cancelando preapproval en Mercado Pago",
            extra={"preapproval_id": clean_id, "error_type": type(exc).__name__},
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="No pudimos comunicarnos con Mercado Pago para cancelar la suscripción recurrente. Intenta nuevamente.",
        )

    if not (200 <= resp.status_code < 300):
        try:
            err_json = resp.json()
        except Exception:
            err_json = {}
        _log_mp_http_error(
            endpoint=f"/preapproval/{clean_id}",
            http_status=resp.status_code,
            resp_json=err_json,
            resp_text=getattr(resp, "text", "") or "",
            user_id="",
            sensitive_values=(access_token, settings.MERCADOPAGO_WEBHOOK_SECRET, settings.BREVO_API_KEY),
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="No pudimos cancelar la suscripción recurrente en Mercado Pago. Intenta nuevamente.",
        )

    try:
        resp_json = resp.json()
    except Exception:
        resp_json = None

    if not isinstance(resp_json, dict):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Respuesta inválida de Mercado Pago al cancelar la suscripción recurrente.",
        )

    mp_status = str(resp_json.get("status") or "").strip().lower()
    if mp_status not in {"cancelled", "canceled"}:
        logger.warning(
            "Mercado Pago no confirmó estado cancelled en preapproval",
            extra={"preapproval_id": clean_id, "mp_status": mp_status},
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Mercado Pago no confirmó la cancelación automática. Intenta nuevamente.",
        )

    return resp_json


async def delete_saved_card(
    session: AsyncSession,
    *,
    user: User,
) -> DeleteSavedCardResponseSchema:
    """
    Elimina la tarjeta guardada de Tu Billetera Fin:
    - Si tiene `provider_subscription_id` con `auto_renew == True`, cancela primero en Mercado Pago
      (`PUT /preapproval/{id}` -> `cancelled`), marca `status="cancelled"`, `auto_renew=False` y
      envía correo de cancelación vía Brevo.
    - Limpia todos los campos `saved_card_*` en BD.
    """
    user_id = str(user.id)
    user_email = str(user.email)
    user_full_name = str(getattr(user, "full_name", "") or "")
    sub = getattr(user, "subscription", None)
    if sub is None:
        sub = (
            await session.execute(
                select(Subscription).where(Subscription.user_id == user_id)
            )
        ).scalar_one_or_none()

    if sub is None:
        return DeleteSavedCardResponseSchema(
            deleted=True,
            subscription_cancelled=False,
            plan="free",
            subscription_status="none",
            subscription_expires_at=None,
            has_active_pro=False,
            auto_renew=False,
            saved_card=None,
            message="No tienes ninguna tarjeta guardada en Tu Billetera Fin.",
        )

    preapproval_id = (sub.provider_subscription_id or "").strip() or None
    had_active_recurring = bool(preapproval_id and sub.auto_renew)

    if had_active_recurring and preapproval_id is not None:
        await session.rollback()
        await cancel_mercadopago_preapproval(preapproval_id)
        sub = (
            await session.execute(
                select(Subscription).where(Subscription.user_id == user_id)
            )
        ).scalar_one_or_none()
        if sub is None:
            return DeleteSavedCardResponseSchema(
                deleted=True,
                subscription_cancelled=True,
                plan="free",
                subscription_status="cancelled",
                subscription_expires_at=None,
                has_active_pro=False,
                auto_renew=False,
                saved_card=None,
                message="Tarjeta eliminada y suscripción recurrente cancelada.",
            )
        sub.status = "cancelled"
        sub.auto_renew = False

    sub.saved_card_brand = None
    sub.saved_card_last4 = None
    sub.saved_card_exp_month = None
    sub.saved_card_exp_year = None
    sub.saved_card_holder = None
    sub.updated_at = utc_now_naive()
    await session.commit()

    if had_active_recurring:
        await _send_cancellation_email_safe(
            to_email=user_email,
            full_name=user_full_name,
            expires_at=sub.expires_at,
            reason="Tarjeta eliminada de Tu Billetera Fin",
        )

    sub_state = compute_subscription_state(sub)
    message = (
        "Tarjeta eliminada de Tu Billetera Fin y cobro automático cancelado. "
        "Conservarás tu Plan Pro hasta la fecha de vencimiento."
        if had_active_recurring
        else "Tarjeta eliminada de Tu Billetera Fin."
    )
    return DeleteSavedCardResponseSchema(
        deleted=True,
        subscription_cancelled=had_active_recurring,
        plan=sub_state["plan"],
        subscription_status=sub_state["subscription_status"],
        subscription_expires_at=sub_state["subscription_expires_at"],
        has_active_pro=sub_state["has_active_pro"],
        auto_renew=sub_state["auto_renew"],
        saved_card=None,
        message=message,
    )


async def process_pro_checkout(
    session: AsyncSession,
    *,
    user: User,
    checkout: PaymentCheckoutRequestSchema,
) -> PaymentCheckoutResponseSchema:
    """
    Procesa el cobro del Plan Pro (S/ 10.00 / 30 días):
    - `card`: crea suscripción recurrente real vía `POST https://api.mercadopago.com/preapproval`
      (`auto_renew=True`, guarda metadatos seguros `saved_card_*` sin PAN/CVV).
    - `yape`: pago único de 30 días vía `POST https://api.mercadopago.com/v1/orders`
      (`auto_renew=False`, sin guardar tarjeta).
    """
    user_id = str(user.id)
    user_email = str(user.email)
    user_full_name = str(getattr(user, "full_name", "") or "")
    payment_method = checkout.payment_method
    payment_method_id = checkout.payment_method_id or ("yape" if payment_method == "yape" else "card")
    effective_installments = 1 if payment_method == "yape" else int(checkout.installments or 1)
    mp_payment_type = resolve_mp_payment_method_type(
        payment_method,
        payment_method_id,
        checkout.payment_type_id,
    )

    # 1. Idempotencia previa: si ya existe una transacción aprobada con este idempotency_key, no volver a cobrar
    existing_approved = (
        await session.execute(
            select(PaymentTransaction)
            .where(
                PaymentTransaction.user_id == user_id,
                PaymentTransaction.idempotency_key == checkout.idempotency_key,
                PaymentTransaction.status == "approved",
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if existing_approved is not None:
        logger.info(
            "Reintento idempotente de checkout Plan Pro sin nuevo cobro",
            extra={
                "user_id": user_id,
                "idempotency_key": checkout.idempotency_key,
                "external_id": existing_approved.external_id,
            },
        )
        return await _build_idempotent_checkout_response(
            session,
            user_id=user_id,
            tx=existing_approved,
            fallback_method_id=payment_method_id,
        )

    access_token = (settings.MERCADOPAGO_ACCESS_TOKEN or "").strip()
    if not access_token:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="La pasarela de pagos aún no está configurada en el servidor.",
        )

    external_reference = build_external_reference(user_id, checkout.idempotency_key)
    mp_headers = {
        "Authorization": f"Bearer {access_token}",
        "X-Idempotency-Key": checkout.idempotency_key,
        "Content-Type": "application/json",
    }

    if payment_method == "card":
        target_url = MERCADOPAGO_PREAPPROVAL_URL
        mp_body: Dict[str, Any] = {
            "reason": "FinPrice Plan Pro Mensual",
            "external_reference": external_reference,
            "payer_email": user_email,
            "card_token_id": checkout.token,
            "status": "authorized",
            "auto_recurring": {
                "frequency": 1,
                "frequency_type": "months",
                "transaction_amount": PRO_PLAN_AMOUNT_FLOAT,
                "currency_id": PRO_PLAN_CURRENCY,
            },
            "back_url": MERCADOPAGO_BACK_URL,
        }
        mp_endpoint = "/preapproval"
        api_label = "Mercado Pago Preapproval API"
    else:
        target_url = MERCADOPAGO_ORDERS_URL
        mp_body = _build_mp_orders_body(
            user_email=user_email,
            external_reference=external_reference,
            payment_method_id=payment_method_id,
            mp_payment_type=mp_payment_type,
            token=checkout.token,
            installments=effective_installments,
            payer_doc_type=checkout.payer_doc_type,
            payer_doc_number=checkout.payer_doc_number,
        )
        mp_endpoint = "/v1/orders"
        api_label = "Mercado Pago Orders API"

    sensitive_values = (
        checkout.token,
        checkout.payer_doc_number,
        access_token,
        settings.MERCADOPAGO_WEBHOOK_SECRET,
        settings.BREVO_API_KEY,
    )

    # Liberar transacción de lectura antes de la llamada HTTP externa
    await session.rollback()

    try:
        timeout = httpx.Timeout(connect=10.0, read=25.0, write=10.0, pool=10.0)
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(
                target_url,
                headers=mp_headers,
                json=mp_body,
            )
    except (httpx.TimeoutException, httpx.RequestError) as exc:
        logger.warning(
            f"Error de red invocando {api_label}",
            extra={
                "user_id": user_id,
                "idempotency_key": checkout.idempotency_key,
                "mp_endpoint": mp_endpoint,
                "error_type": type(exc).__name__,
            },
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="No pudimos comunicarnos con Mercado Pago en este momento. Intenta nuevamente.",
        )

    try:
        resp_json = resp.json()
    except Exception:
        resp_json = {}

    mp_error_code = "processing_error"
    if resp.status_code >= 400:
        mp_error_code = _log_mp_http_error(
            endpoint=mp_endpoint,
            http_status=resp.status_code,
            resp_json=resp_json,
            resp_text=getattr(resp, "text", "") or "",
            user_id=user_id,
            idempotency_key=checkout.idempotency_key,
            sensitive_values=sensitive_values,
        )

    used_orders_fallback = False
    if payment_method == "card" and _should_fallback_preapproval_to_orders_in_sandbox(
        is_sandbox=settings.mercadopago_is_sandbox,
        http_status=resp.status_code,
        mp_error_code=mp_error_code,
    ):
        logger.warning(
            "Sandbox: /preapproval rechazado por restricción de pruebas; ejecutando fallback automático a /v1/orders",
            extra={
                "user_id": user_id,
                "idempotency_key": checkout.idempotency_key,
                "mp_endpoint": "/preapproval",
                "mp_http_status": resp.status_code,
                "mp_error_code": mp_error_code,
            },
        )
        orders_body = _build_mp_orders_body(
            user_email=user_email,
            external_reference=external_reference,
            payment_method_id=payment_method_id,
            mp_payment_type=mp_payment_type,
            token=checkout.token,
            installments=effective_installments,
            payer_doc_type=checkout.payer_doc_type,
            payer_doc_number=checkout.payer_doc_number,
        )
        try:
            timeout = httpx.Timeout(connect=10.0, read=25.0, write=10.0, pool=10.0)
            async with httpx.AsyncClient(timeout=timeout) as client:
                fb_resp = await client.post(
                    MERCADOPAGO_ORDERS_URL,
                    headers=mp_headers,
                    json=orders_body,
                )
        except (httpx.TimeoutException, httpx.RequestError) as exc:
            logger.warning(
                "Error de red invocando Mercado Pago Orders API (Sandbox fallback)",
                extra={
                    "user_id": user_id,
                    "idempotency_key": checkout.idempotency_key,
                    "mp_endpoint": "/v1/orders",
                    "error_type": type(exc).__name__,
                },
            )
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="No pudimos comunicarnos con Mercado Pago en este momento. Intenta nuevamente.",
            )

        try:
            fb_json = fb_resp.json()
        except Exception:
            fb_json = {}

        if fb_resp.status_code >= 400:
            mp_error_code = _log_mp_http_error(
                endpoint="/v1/orders",
                http_status=fb_resp.status_code,
                resp_json=fb_json,
                resp_text=getattr(fb_resp, "text", "") or "",
                user_id=user_id,
                idempotency_key=checkout.idempotency_key,
                sensitive_values=sensitive_values,
            )

        used_orders_fallback = True
        resp = fb_resp
        resp_json = fb_json
        mp_endpoint = "/v1/orders"
        api_label = "Mercado Pago Orders API (Sandbox fallback)"

    if resp.status_code in (401, 403) or resp.status_code >= 500:
        logger.error(
            f"Respuesta de error de infraestructura desde {api_label}",
            extra={
                "user_id": user_id,
                "idempotency_key": checkout.idempotency_key,
                "mp_endpoint": mp_endpoint,
                "http_status": resp.status_code,
            },
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="La pasarela de pagos respondió con un error temporal. Intenta más tarde.",
        )

    is_preapproval_flow = payment_method == "card" and not used_orders_fallback
    if resp.status_code in (400, 402, 422):
        error_detail = mp_error_code
        mp_obj_id = (
            str(resp_json.get("id") or "").strip() or None
            if isinstance(resp_json, dict)
            else None
        )
        classified: Dict[str, Any] = {
            "order_id": None if is_preapproval_flow else mp_obj_id,
            "preapproval_id": mp_obj_id if is_preapproval_flow else None,
            "external_reference": external_reference,
            "payment_id": None,
            "normalized_status": "rejected",
            "status_detail": error_detail,
            "payment_method_id": payment_method_id,
            "payment_type_id": mp_payment_type,
            "last_four_digits": None,
        }
    elif 200 <= resp.status_code < 300 and isinstance(resp_json, dict):
        if is_preapproval_flow:
            classified = classify_mp_preapproval_response(resp_json)
        else:
            classified = classify_mp_order_response(resp_json)
    else:
        logger.warning(
            f"Código HTTP inesperado desde {api_label}",
            extra={
                "user_id": user_id,
                "idempotency_key": checkout.idempotency_key,
                "mp_endpoint": mp_endpoint,
                "http_status": resp.status_code,
            },
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Respuesta inesperada desde la pasarela de pagos.",
        )

    order_id = None if is_preapproval_flow else classified.get("order_id")
    preapproval_id = classified.get("preapproval_id") if is_preapproval_flow else None
    external_tx_id = preapproval_id if is_preapproval_flow else order_id
    payment_id = classified.get("payment_id")
    normalized_status = classified["normalized_status"]
    status_detail = classified.get("status_detail")
    resolved_pm_id = classified.get("payment_method_id") or payment_method_id
    resolved_pm_type = classified.get("payment_type_id") or mp_payment_type

    # 2. Re-verificar idempotencia tras el HTTP POST (por concurrencia o webhook anticipado)
    race_approved = (
        await session.execute(
            select(PaymentTransaction)
            .where(
                PaymentTransaction.user_id == user_id,
                PaymentTransaction.idempotency_key == checkout.idempotency_key,
                PaymentTransaction.status == "approved",
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if race_approved is None and external_tx_id:
        race_approved = (
            await session.execute(
                select(PaymentTransaction)
                .where(
                    PaymentTransaction.external_id == external_tx_id,
                    PaymentTransaction.status == "approved",
                )
                .limit(1)
            )
        ).scalar_one_or_none()

    if race_approved is not None:
        return await _build_idempotent_checkout_response(
            session,
            user_id=user_id,
            tx=race_approved,
            fallback_method_id=resolved_pm_id,
        )

    existing_by_ext: Optional[PaymentTransaction] = None
    if external_tx_id:
        existing_by_ext = (
            await session.execute(
                select(PaymentTransaction)
                .where(
                    PaymentTransaction.user_id == user_id,
                    PaymentTransaction.external_id == external_tx_id,
                )
                .limit(1)
            )
        ).scalar_one_or_none()

    now = utc_now_naive()
    granted_expires_iso: Optional[str] = None
    granted_expires_dt: Optional[datetime] = None
    subscription_granted = False
    should_send_email = False
    effective_auto_renew = is_preapproval_flow and normalized_status == "approved"

    if normalized_status == "approved":
        prev_meta = _safe_load_metadata(existing_by_ext.metadata_json) if existing_by_ext else {}
        if not prev_meta.get("subscription_granted"):
            saved_card_payload: Optional[Dict[str, Any]] = None
            if payment_method == "card":
                effective_last4 = checkout.card_last4 or classified.get("last_four_digits")
                if effective_last4:
                    saved_card_payload = {
                        "brand": resolved_pm_id or "card",
                        "last4": effective_last4,
                        "exp_month": checkout.card_exp_month,
                        "exp_year": checkout.card_exp_year,
                        "holder": checkout.card_holder,
                    }

            sub = await _activate_or_extend_pro_subscription(
                session,
                user_id,
                now,
                auto_renew=effective_auto_renew,
                provider_subscription_id=preapproval_id,
                saved_card=saved_card_payload,
            )
            granted_expires_dt = sub.expires_at
            if sub.expires_at is not None:
                granted_expires_iso = sub.expires_at.isoformat()
            subscription_granted = True
            should_send_email = True
        else:
            granted_expires_iso = prev_meta.get("expires_at")
            subscription_granted = True

    safe_meta = _build_safe_metadata(
        payment_id=payment_id,
        payment_method_id=resolved_pm_id,
        payment_type_id=resolved_pm_type,
        installments=effective_installments,
        status_detail=status_detail,
        payer_doc_type=checkout.payer_doc_type if checkout.payer_doc_number else None,
        subscription_granted=subscription_granted,
        expires_at=granted_expires_iso,
        source="checkout_sandbox_orders" if used_orders_fallback else "checkout",
        preapproval_id=preapproval_id,
        order_id=order_id,
        sandbox_orders_fallback=used_orders_fallback,
        auto_renew=effective_auto_renew,
        is_renewal=False,
    )

    if existing_by_ext is not None:
        existing_by_ext.status = normalized_status
        existing_by_ext.idempotency_key = existing_by_ext.idempotency_key or checkout.idempotency_key
        existing_by_ext.external_reference = existing_by_ext.external_reference or external_reference
        existing_by_ext.metadata_json = safe_meta
    else:
        session.add(
            PaymentTransaction(
                id=str(uuid.uuid4()),
                user_id=user_id,
                provider=MERCADOPAGO_PROVIDER,
                payment_method=payment_method,
                amount_pen=PRO_PLAN_AMOUNT_FLOAT,
                currency=PRO_PLAN_CURRENCY,
                status=normalized_status,
                external_id=external_tx_id,
                external_reference=external_reference,
                idempotency_key=checkout.idempotency_key,
                metadata_json=safe_meta,
                created_at=now,
            )
        )

    await session.commit()

    sub = (
        await session.execute(
            select(Subscription).where(Subscription.user_id == user_id)
        )
    ).scalar_one_or_none()
    sub_state = compute_subscription_state(sub)

    if should_send_email:
        card_info = sub_state.get("saved_card") or {}
        await _send_activation_email_safe(
            to_email=user_email,
            full_name=user_full_name,
            payment_method=payment_method,
            expires_at=(sub.expires_at if sub is not None else granted_expires_dt),
            operation_id=payment_id or preapproval_id or order_id,
            auto_renew=sub_state["auto_renew"],
            is_renewal=False,
            card_brand=card_info.get("brand") or resolved_pm_id,
            card_last4=card_info.get("last4"),
        )

    logger.info(
        "Checkout Plan Pro procesado",
        extra={
            "user_id": user_id,
            "order_id": order_id,
            "preapproval_id": preapproval_id,
            "payment_id": payment_id,
            "payment_method": payment_method,
            "payment_method_id": resolved_pm_id,
            "status": normalized_status,
            "status_detail": status_detail,
            "auto_renew": sub_state["auto_renew"],
        },
    )

    return PaymentCheckoutResponseSchema(
        status=normalized_status,
        status_detail=status_detail,
        message=translate_mp_status_detail(
            status_detail,
            normalized_status=normalized_status,
            payment_method=payment_method,
            auto_renew=sub_state["auto_renew"],
        ),
        order_id=order_id,
        payment_id=payment_id,
        preapproval_id=preapproval_id,
        payment_method=payment_method,
        payment_method_id=resolved_pm_id,
        amount_pen=PRO_PLAN_AMOUNT_FLOAT,
        currency=PRO_PLAN_CURRENCY,
        plan=sub_state["plan"],
        subscription_status=sub_state["subscription_status"],
        has_active_pro=sub_state["has_active_pro"],
        auto_renew=sub_state["auto_renew"],
        expires_at=sub_state["subscription_expires_at"],
        saved_card=_to_saved_card_schema(sub_state.get("saved_card")),
        idempotent_replay=False,
    )


async def _fetch_mercadopago_resource(
    url: str,
    *,
    access_token: str,
    resource_id: str,
    resource_label: str,
) -> Optional[Dict[str, Any]]:
    """Consulta autoritativa GET contra Mercado Pago desde webhook; retorna None si HTTP 404."""
    try:
        timeout = httpx.Timeout(connect=10.0, read=20.0, write=10.0, pool=10.0)
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.get(
                url,
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Content-Type": "application/json",
                },
            )
    except (httpx.TimeoutException, httpx.RequestError) as exc:
        logger.warning(
            f"Error de red verificando {resource_label} en Mercado Pago desde webhook",
            extra={"resource_id": resource_id, "error_type": type(exc).__name__},
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"No se pudo verificar {resource_label} en Mercado Pago.",
        )

    if resp.status_code == 404:
        return None

    if resp.status_code in (401, 403) or resp.status_code >= 500 or not (200 <= resp.status_code < 300):
        logger.warning(
            f"Error HTTP verificando {resource_label} en Mercado Pago desde webhook",
            extra={"resource_id": resource_id, "http_status": resp.status_code},
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Error consultando el estado real de {resource_label} en Mercado Pago.",
        )

    try:
        data = resp.json()
    except Exception:
        data = {}

    if not isinstance(data, dict):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Respuesta inválida al verificar {resource_label} en Mercado Pago.",
        )
    return data


async def _process_preapproval_webhook(
    session: AsyncSession,
    *,
    preapproval_id: str,
    access_token: str,
) -> MercadoPagoWebhookResponseSchema:
    await session.rollback()
    preapproval_data = await _fetch_mercadopago_resource(
        f"{MERCADOPAGO_PREAPPROVAL_URL}/{preapproval_id}",
        access_token=access_token,
        resource_id=preapproval_id,
        resource_label="la suscripción",
    )
    if preapproval_data is None:
        return MercadoPagoWebhookResponseSchema(
            received=True,
            processed=False,
            order_id=preapproval_id,
            reason="preapproval_not_found",
        )

    classified = classify_mp_preapproval_response(preapproval_data)
    mp_raw_status = classified["raw_status"]
    normalized_status = classified["normalized_status"]
    status_detail = classified.get("status_detail")
    ext_ref = classified.get("external_reference")
    resolved_pm_id = classified.get("payment_method_id") or "card"

    sub = (
        await session.execute(
            select(Subscription).where(Subscription.provider_subscription_id == preapproval_id)
        )
    ).scalar_one_or_none()

    parsed_user_id: Optional[str] = str(sub.user_id) if sub is not None else parse_user_id_from_external_reference(ext_ref)
    if sub is None and parsed_user_id:
        sub = (
            await session.execute(
                select(Subscription).where(Subscription.user_id == parsed_user_id)
            )
        ).scalar_one_or_none()

    if not parsed_user_id:
        return MercadoPagoWebhookResponseSchema(
            received=True,
            processed=False,
            order_id=preapproval_id,
            status=normalized_status,
            reason="unknown_preapproval_reference",
        )

    user_row = (
        await session.execute(select(User).where(User.id == parsed_user_id))
    ).scalar_one_or_none()
    if user_row is None:
        return MercadoPagoWebhookResponseSchema(
            received=True,
            processed=False,
            order_id=preapproval_id,
            status=normalized_status,
            reason="unknown_preapproval_reference",
        )

    now = utc_now_naive()
    if mp_raw_status in {"cancelled", "canceled"}:
        if sub is None:
            return MercadoPagoWebhookResponseSchema(
                received=True,
                processed=False,
                order_id=preapproval_id,
                status="cancelled",
                reason="subscription_not_found",
            )
        if sub.provider_subscription_id and sub.provider_subscription_id != preapproval_id:
            return MercadoPagoWebhookResponseSchema(
                received=True,
                processed=True,
                order_id=preapproval_id,
                status="cancelled",
                subscription_updated=False,
                already_processed=True,
                reason="superseded_preapproval",
            )
        current_norm_status = (sub.status or "").strip().lower()
        if current_norm_status in {"cancelled", "canceled"} and not bool(sub.auto_renew):
            return MercadoPagoWebhookResponseSchema(
                received=True,
                processed=True,
                order_id=preapproval_id,
                status="cancelled",
                subscription_updated=False,
                already_processed=True,
            )
        sub.status = "cancelled"
        sub.auto_renew = False
        sub.updated_at = now
        await session.commit()

        await _send_cancellation_email_safe(
            to_email=user_row.email,
            full_name=user_row.full_name,
            expires_at=sub.expires_at,
            reason="Cancelación sincronizada desde Mercado Pago",
        )
        return MercadoPagoWebhookResponseSchema(
            received=True,
            processed=True,
            order_id=preapproval_id,
            status="cancelled",
            subscription_updated=True,
            already_processed=False,
        )

    if mp_raw_status == "paused":
        if sub is not None and bool(sub.auto_renew):
            sub.auto_renew = False
            sub.updated_at = now
            await session.commit()
            return MercadoPagoWebhookResponseSchema(
                received=True,
                processed=True,
                order_id=preapproval_id,
                status="paused",
                subscription_updated=True,
                already_processed=False,
            )
        return MercadoPagoWebhookResponseSchema(
            received=True,
            processed=True,
            order_id=preapproval_id,
            status="paused",
            subscription_updated=False,
            already_processed=True,
        )

    if normalized_status == "approved":
        existing_tx = (
            await session.execute(
                select(PaymentTransaction)
                .where(
                    PaymentTransaction.external_id == preapproval_id,
                    PaymentTransaction.status == "approved",
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if existing_tx is not None:
            return MercadoPagoWebhookResponseSchema(
                received=True,
                processed=True,
                order_id=preapproval_id,
                status="approved",
                subscription_updated=False,
                already_processed=True,
            )

        last4 = classified.get("last_four_digits")
        saved_card_payload = (
            {"brand": resolved_pm_id, "last4": last4} if last4 else None
        )
        sub = await _activate_or_extend_pro_subscription(
            session,
            parsed_user_id,
            now,
            auto_renew=True,
            provider_subscription_id=preapproval_id,
            saved_card=saved_card_payload,
        )
        session.add(
            PaymentTransaction(
                id=str(uuid.uuid4()),
                user_id=parsed_user_id,
                provider=MERCADOPAGO_PROVIDER,
                payment_method="card",
                amount_pen=PRO_PLAN_AMOUNT_FLOAT,
                currency=PRO_PLAN_CURRENCY,
                status="approved",
                external_id=preapproval_id,
                external_reference=ext_ref,
                idempotency_key=None,
                metadata_json=_build_safe_metadata(
                    payment_id=None,
                    payment_method_id=resolved_pm_id,
                    payment_type_id="credit_card",
                    installments=1,
                    status_detail=status_detail,
                    payer_doc_type=None,
                    subscription_granted=True,
                    expires_at=sub.expires_at.isoformat() if sub.expires_at else None,
                    source="webhook",
                    preapproval_id=preapproval_id,
                    auto_renew=True,
                    is_renewal=False,
                ),
                created_at=now,
            )
        )
        await session.commit()

        await _send_activation_email_safe(
            to_email=user_row.email,
            full_name=user_row.full_name,
            payment_method="card",
            expires_at=sub.expires_at,
            operation_id=preapproval_id,
            auto_renew=True,
            is_renewal=False,
            card_brand=sub.saved_card_brand or resolved_pm_id,
            card_last4=sub.saved_card_last4,
        )
        return MercadoPagoWebhookResponseSchema(
            received=True,
            processed=True,
            order_id=preapproval_id,
            status="approved",
            subscription_updated=True,
            already_processed=False,
        )

    return MercadoPagoWebhookResponseSchema(
        received=True,
        processed=True,
        order_id=preapproval_id,
        status=normalized_status,
        subscription_updated=False,
        already_processed=False,
    )


async def _process_authorized_payment_webhook(
    session: AsyncSession,
    *,
    auth_payment_id: str,
    access_token: str,
) -> MercadoPagoWebhookResponseSchema:
    await session.rollback()
    auth_pay_data = await _fetch_mercadopago_resource(
        f"{MERCADOPAGO_AUTHORIZED_PAYMENTS_URL}/{auth_payment_id}",
        access_token=access_token,
        resource_id=auth_payment_id,
        resource_label="el pago recurrente",
    )
    if auth_pay_data is None:
        return MercadoPagoWebhookResponseSchema(
            received=True,
            processed=False,
            order_id=auth_payment_id,
            reason="authorized_payment_not_found",
        )

    classified = classify_mp_authorized_payment_response(auth_pay_data)
    normalized_status = classified["normalized_status"]
    status_detail = classified.get("status_detail")
    preapproval_id = classified.get("preapproval_id")
    ext_ref = classified.get("external_reference")
    payment_id = classified.get("payment_id")
    resolved_pm_id = classified.get("payment_method_id") or "card"
    resolved_pm_type = classified.get("payment_type_id") or "credit_card"

    existing_tx = (
        await session.execute(
            select(PaymentTransaction)
            .where(PaymentTransaction.external_id == auth_payment_id)
            .limit(1)
        )
    ).scalar_one_or_none()

    if existing_tx is not None:
        meta = _safe_load_metadata(existing_tx.metadata_json)
        already_granted = bool(meta.get("subscription_granted")) or (existing_tx.status == "approved")
        if already_granted and normalized_status == "approved":
            return MercadoPagoWebhookResponseSchema(
                received=True,
                processed=True,
                order_id=auth_payment_id,
                status="approved",
                subscription_updated=False,
                already_processed=True,
            )

    sub: Optional[Subscription] = None
    target_user_id: Optional[str] = str(existing_tx.user_id) if existing_tx is not None else None
    if preapproval_id:
        sub = (
            await session.execute(
                select(Subscription).where(Subscription.provider_subscription_id == preapproval_id)
            )
        ).scalar_one_or_none()
        if sub is not None and target_user_id is None:
            target_user_id = str(sub.user_id)

    if target_user_id is None:
        target_user_id = parse_user_id_from_external_reference(ext_ref)

    if not target_user_id:
        return MercadoPagoWebhookResponseSchema(
            received=True,
            processed=False,
            order_id=auth_payment_id,
            status=normalized_status,
            reason="unknown_authorized_payment_reference",
        )

    user_row = (
        await session.execute(select(User).where(User.id == target_user_id))
    ).scalar_one_or_none()
    if user_row is None:
        return MercadoPagoWebhookResponseSchema(
            received=True,
            processed=False,
            order_id=auth_payment_id,
            status=normalized_status,
            reason="unknown_authorized_payment_reference",
        )

    now = utc_now_naive()
    subscription_updated = False
    granted_expires_iso: Optional[str] = None
    granted_expires_dt: Optional[datetime] = None

    if normalized_status == "approved":
        sub = await _activate_or_extend_pro_subscription(
            session,
            target_user_id,
            now,
            auto_renew=True,
            provider_subscription_id=preapproval_id,
            saved_card=None,
        )
        granted_expires_dt = sub.expires_at
        granted_expires_iso = sub.expires_at.isoformat() if sub.expires_at else None
        subscription_updated = True

    safe_meta = _build_safe_metadata(
        payment_id=payment_id,
        payment_method_id=resolved_pm_id,
        payment_type_id=resolved_pm_type,
        installments=1,
        status_detail=status_detail,
        payer_doc_type=None,
        subscription_granted=subscription_updated,
        expires_at=granted_expires_iso,
        source="webhook_renewal",
        preapproval_id=preapproval_id,
        auto_renew=True if subscription_updated else False,
        is_renewal=True,
    )

    if existing_tx is not None:
        existing_tx.status = normalized_status
        existing_tx.external_reference = existing_tx.external_reference or ext_ref
        existing_tx.metadata_json = safe_meta
    else:
        session.add(
            PaymentTransaction(
                id=str(uuid.uuid4()),
                user_id=target_user_id,
                provider=MERCADOPAGO_PROVIDER,
                payment_method="card",
                amount_pen=PRO_PLAN_AMOUNT_FLOAT,
                currency=PRO_PLAN_CURRENCY,
                status=normalized_status,
                external_id=auth_payment_id,
                external_reference=ext_ref,
                idempotency_key=None,
                metadata_json=safe_meta,
                created_at=now,
            )
        )

    await session.commit()

    if subscription_updated and sub is not None:
        await _send_activation_email_safe(
            to_email=user_row.email,
            full_name=user_row.full_name,
            payment_method="card",
            expires_at=granted_expires_dt,
            operation_id=payment_id or auth_payment_id,
            auto_renew=True,
            is_renewal=True,
            card_brand=sub.saved_card_brand or resolved_pm_id,
            card_last4=sub.saved_card_last4,
        )

    return MercadoPagoWebhookResponseSchema(
        received=True,
        processed=True,
        order_id=auth_payment_id,
        status=normalized_status,
        subscription_updated=subscription_updated,
        already_processed=False,
    )


async def process_mercadopago_webhook(
    session: AsyncSession,
    *,
    query_params: Mapping[str, str],
    headers: Mapping[str, str],
    body: Dict[str, Any],
) -> MercadoPagoWebhookResponseSchema:
    """
    Procesa notificaciones webhook de Mercado Pago:
    - `order` / `orders`: consulta autoritativa `GET /v1/orders/{order_id}`
    - `subscription_preapproval`: sincroniza cancelaciones / pausas / autorizaciones (`GET /preapproval/{id}`)
    - `subscription_authorized_payment`: renueva Plan Pro +30 días (`GET /authorized_payments/{id}`)
    Valida firma HMAC (`x-signature`) cuando `MERCADOPAGO_WEBHOOK_SECRET` está configurado.
    """
    lower_headers = {str(k).lower(): str(v) for k, v in headers.items()}
    lower_query = {str(k).lower(): str(v) for k, v in query_params.items()}

    body_data = body.get("data") if isinstance(body.get("data"), dict) else {}
    query_data_id = (lower_query.get("data.id") or lower_query.get("id") or "").strip()
    body_data_id = str(body_data.get("id") or body.get("id") or "").strip()
    resource_id = query_data_id or body_data_id

    webhook_secret = (settings.MERCADOPAGO_WEBHOOK_SECRET or "").strip()
    if webhook_secret:
        is_valid = verify_mercadopago_webhook_signature(
            x_signature=lower_headers.get("x-signature"),
            x_request_id=lower_headers.get("x-request-id"),
            data_id=resource_id,
            secret=webhook_secret,
        )
        if not is_valid:
            logger.warning(
                "Webhook Mercado Pago rechazado por firma HMAC inválida",
                extra={"resource_id": resource_id or None},
            )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Firma de webhook inválida.",
            )

    event_type = (
        lower_query.get("type")
        or lower_query.get("topic")
        or str(body.get("type") or body.get("topic") or "")
    ).strip().lower()
    action = str(body.get("action") or "").strip().lower()

    is_preapproval_event = (
        event_type in {"subscription_preapproval", "preapproval"}
        or action.startswith("subscription_preapproval")
    )
    is_authorized_payment_event = (
        event_type in {"subscription_authorized_payment", "authorized_payment"}
        or action.startswith("subscription_authorized_payment")
    )
    is_order_event = (
        event_type in {"order", "orders"}
        or action.startswith("order.")
        or (not event_type and not action)
    )

    if not (is_preapproval_event or is_authorized_payment_event or is_order_event):
        return MercadoPagoWebhookResponseSchema(
            received=True,
            processed=False,
            order_id=resource_id or None,
            reason="ignored_event_type",
        )

    if not resource_id:
        return MercadoPagoWebhookResponseSchema(
            received=True,
            processed=False,
            reason="missing_order_id",
        )

    if not _ORDER_ID_PATTERN.match(resource_id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Identificador inválido en webhook de Mercado Pago.",
        )

    access_token = (settings.MERCADOPAGO_ACCESS_TOKEN or "").strip()
    if not access_token:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="La pasarela de pagos no está configurada en el servidor.",
        )

    if is_preapproval_event:
        return await _process_preapproval_webhook(
            session,
            preapproval_id=resource_id,
            access_token=access_token,
        )

    if is_authorized_payment_event:
        return await _process_authorized_payment_webhook(
            session,
            auth_payment_id=resource_id,
            access_token=access_token,
        )

    # Flujo Orders API v1 (pagos Yape / órdenes)
    order_id = resource_id
    await session.rollback()
    order_data = await _fetch_mercadopago_resource(
        f"{MERCADOPAGO_ORDERS_URL}/{order_id}",
        access_token=access_token,
        resource_id=order_id,
        resource_label="la orden",
    )
    if order_data is None:
        return MercadoPagoWebhookResponseSchema(
            received=True,
            processed=False,
            order_id=order_id,
            reason="order_not_found",
        )

    classified = classify_mp_order_response(order_data)
    normalized_status = classified["normalized_status"]
    status_detail = classified.get("status_detail")
    order_ext_ref = classified.get("external_reference")
    payment_id = classified.get("payment_id")
    resolved_pm_id = classified.get("payment_method_id")
    resolved_pm_type = classified.get("payment_type_id")

    tx = (
        await session.execute(
            select(PaymentTransaction)
            .where(PaymentTransaction.external_id == order_id)
            .limit(1)
        )
    ).scalar_one_or_none()

    if tx is None and order_ext_ref:
        tx = (
            await session.execute(
                select(PaymentTransaction)
                .where(PaymentTransaction.external_reference == order_ext_ref)
                .limit(1)
            )
        ).scalar_one_or_none()

    now = utc_now_naive()
    subscription_updated = False
    already_processed = False
    email_context: Optional[Dict[str, Any]] = None

    if tx is None:
        parsed_user_id = parse_user_id_from_external_reference(order_ext_ref)
        if not parsed_user_id:
            return MercadoPagoWebhookResponseSchema(
                received=True,
                processed=False,
                order_id=order_id,
                status=normalized_status,
                reason="unknown_order_reference",
            )

        user_row = (
            await session.execute(select(User).where(User.id == parsed_user_id))
        ).scalar_one_or_none()
        if user_row is None:
            return MercadoPagoWebhookResponseSchema(
                received=True,
                processed=False,
                order_id=order_id,
                status=normalized_status,
                reason="unknown_order_reference",
            )

        inferred_method = "yape" if resolved_pm_id == "yape" else "card"
        granted_expires_iso: Optional[str] = None
        subscription_granted = False
        if normalized_status == "approved":
            sub = await _activate_or_extend_pro_subscription(
                session,
                parsed_user_id,
                now,
                auto_renew=False,
            )
            granted_expires_iso = sub.expires_at.isoformat() if sub.expires_at else None
            subscription_granted = True
            subscription_updated = True
            email_context = {
                "to_email": user_row.email,
                "full_name": user_row.full_name,
                "payment_method": inferred_method,
                "expires_at": sub.expires_at,
                "operation_id": payment_id or order_id,
                "card_brand": resolved_pm_id,
            }

        tx = PaymentTransaction(
            id=str(uuid.uuid4()),
            user_id=parsed_user_id,
            provider=MERCADOPAGO_PROVIDER,
            payment_method=inferred_method,
            amount_pen=PRO_PLAN_AMOUNT_FLOAT,
            currency=PRO_PLAN_CURRENCY,
            status=normalized_status,
            external_id=order_id,
            external_reference=order_ext_ref,
            idempotency_key=None,
            metadata_json=_build_safe_metadata(
                payment_id=payment_id,
                payment_method_id=resolved_pm_id or inferred_method,
                payment_type_id=resolved_pm_type,
                installments=1,
                status_detail=status_detail,
                payer_doc_type=None,
                subscription_granted=subscription_granted,
                expires_at=granted_expires_iso,
                source="webhook",
            ),
            created_at=now,
        )
        session.add(tx)
        await session.commit()
    else:
        meta = _safe_load_metadata(tx.metadata_json)
        already_granted = bool(meta.get("subscription_granted")) or (tx.status == "approved")

        if already_granted and normalized_status == "approved":
            already_processed = True
            if not tx.external_id:
                tx.external_id = order_id
                await session.commit()
        else:
            granted_expires_iso = meta.get("expires_at")
            subscription_granted = bool(meta.get("subscription_granted"))

            if normalized_status == "approved" and not already_granted:
                sub = await _activate_or_extend_pro_subscription(
                    session,
                    tx.user_id,
                    now,
                    auto_renew=False,
                )
                granted_expires_iso = sub.expires_at.isoformat() if sub.expires_at else None
                subscription_granted = True
                subscription_updated = True
                user_row = (
                    await session.execute(select(User).where(User.id == tx.user_id))
                ).scalar_one_or_none()
                if user_row is not None:
                    email_context = {
                        "to_email": user_row.email,
                        "full_name": user_row.full_name,
                        "payment_method": tx.payment_method,
                        "expires_at": sub.expires_at,
                        "operation_id": payment_id or order_id,
                        "card_brand": resolved_pm_id or meta.get("payment_method_id"),
                    }

            # Preservar estado aprobado previo salvo reembolso/contracargo explícito
            order_status_raw = str(classified.get("order_status") or "").lower()
            if tx.status == "approved" and order_status_raw not in {"refunded", "charged_back"}:
                tx.status = "approved"
            else:
                tx.status = normalized_status

            tx.external_id = tx.external_id or order_id
            tx.external_reference = tx.external_reference or order_ext_ref
            tx.metadata_json = _build_safe_metadata(
                payment_id=payment_id or meta.get("payment_id"),
                payment_method_id=resolved_pm_id or meta.get("payment_method_id") or tx.payment_method,
                payment_type_id=resolved_pm_type or meta.get("payment_type_id"),
                installments=int(meta.get("installments") or 1),
                status_detail=status_detail or meta.get("status_detail"),
                payer_doc_type=meta.get("payer_doc_type"),
                subscription_granted=subscription_granted,
                expires_at=granted_expires_iso,
                source="webhook",
            )
            await session.commit()

    if email_context is not None:
        await _send_activation_email_safe(
            to_email=email_context["to_email"],
            full_name=email_context["full_name"],
            payment_method=email_context["payment_method"],
            expires_at=email_context["expires_at"],
            operation_id=email_context["operation_id"],
            auto_renew=False,
            is_renewal=False,
            card_brand=email_context.get("card_brand"),
            card_last4=None,
        )

    logger.info(
        "Webhook Mercado Pago procesado",
        extra={
            "order_id": order_id,
            "payment_id": payment_id,
            "status": normalized_status,
            "status_detail": status_detail,
            "subscription_updated": subscription_updated,
            "already_processed": already_processed,
        },
    )

    return MercadoPagoWebhookResponseSchema(
        received=True,
        processed=True,
        order_id=order_id,
        status=normalized_status,
        subscription_updated=subscription_updated,
        already_processed=already_processed,
        reason=None,
    )
