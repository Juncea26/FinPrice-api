"""
Servicio de pagos PCI-DSS safe para Plan Pro de FinPrice (S/ 30.00 / 30 días)
integrado con Mercado Pago Checkout API (Orders API v1) en Python puro con `httpx`.

Garantías de seguridad:
- Nunca recibe, procesa, almacena ni loguea datos sensibles de tarjeta (PAN, CVV, fecha),
  OTP de Yape, número de documento del pagador, tokens de un solo uso ni secretos MP.
- Fija el monto ("30.00" PEN) y duración (30 días) exclusivamente en servidor.
- Protege contra doble cobro mediante idempotencia por `(user_id, idempotency_key)` y `external_id`.
- Verifica webhooks mediante firma HMAC-SHA256 (`x-signature`) y consulta autoritativa
  `GET /v1/orders/{order_id}` contra Mercado Pago con el Access Token del servidor.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import hmac
import json
import re
from typing import Any, Dict, Mapping, Optional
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
    MercadoPagoWebhookResponseSchema,
    PaymentCheckoutRequestSchema,
    PaymentCheckoutResponseSchema,
    PaymentConfigResponseSchema,
)

logger = get_logger("services.payments")

MERCADOPAGO_ORDERS_URL = "https://api.mercadopago.com/v1/orders"
MERCADOPAGO_PROVIDER = "mercadopago"

_ORDER_ID_PATTERN = re.compile(r"^[A-Za-z0-9_\-]{4,120}$")
_EXTERNAL_REF_PATTERN = re.compile(
    r"^finprice_pro_([0-9a-fA-F\-]{36})_([A-Za-z0-9\-]+)$"
)
_SAFE_CODE_PATTERN = re.compile(r"^[A-Za-z0-9_\.\-]{2,80}$")
_HEX_SHA256_PATTERN = re.compile(r"^[0-9a-fA-F]{64}$")

_APPROVED_ORDER_OR_PAYMENT_STATUSES = frozenset({"processed", "approved"})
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
    "amount_mismatch": "El monto validado no coincide con el precio oficial del Plan Pro (S/ 30.00).",
    "currency_mismatch": "La moneda validada no coincide con Soles peruanos (PEN).",
}


def get_mercadopago_public_config() -> PaymentConfigResponseSchema:
    """Retorna la configuración pública de pagos para el cliente (nunca expone secretos)."""
    return PaymentConfigResponseSchema(
        provider=MERCADOPAGO_PROVIDER,
        public_key=settings.MERCADOPAGO_PUBLIC_KEY,
        plan_pro_price=PRO_PLAN_AMOUNT_FLOAT,
        currency=PRO_PLAN_CURRENCY,
        duration_days=PRO_PLAN_DURATION_DAYS,
        configured=settings.mercadopago_configured,
        is_sandbox=settings.mercadopago_is_sandbox,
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
) -> str:
    """Traduce códigos de estado/rechazo de Mercado Pago a mensajes claros en español."""
    if normalized_status == "approved":
        return "¡Pago aprobado! Tu Plan Pro está activo por 30 días."
    if normalized_status == "pending":
        return "Tu pago está en proceso de validación. Activaremos tu Plan Pro apenas se confirme."

    code = (status_detail or "").strip().lower()
    if code in _REJECTION_MESSAGES_ES:
        if payment_method == "yape" and code == "insufficient_amount":
            return "Tu cuenta Yape no cuenta con saldo suficiente para completar el pago de S/ 30.00."
        return _REJECTION_MESSAGES_ES[code]

    if "otp" in code:
        return _REJECTION_MESSAGES_ES["invalid_otp"]
    if "insufficient" in code:
        return (
            "Tu cuenta Yape no cuenta con saldo suficiente para completar el pago de S/ 30.00."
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

    # Verificación estricta de moneda y monto si vienen en la respuesta
    raw_currency = (
        order_data.get("currency")
        or order_data.get("currency_id")
        or first_payment.get("currency")
        or first_payment.get("currency_id")
    )
    if raw_currency is not None and str(raw_currency).strip().upper() != PRO_PLAN_CURRENCY:
        return {
            "order_id": order_id,
            "external_reference": external_reference,
            "payment_id": payment_id,
            "normalized_status": "rejected",
            "status_detail": "currency_mismatch",
            "order_status": order_status,
            "payment_method_id": resp_pm_id,
            "payment_type_id": resp_pm_type,
        }

    raw_amount = (
        first_payment.get("paid_amount")
        if first_payment.get("paid_amount") is not None
        else first_payment.get("amount")
        if first_payment.get("amount") is not None
        else order_data.get("total_paid_amount")
        if order_data.get("total_paid_amount") is not None
        else order_data.get("total_amount")
    )
    if raw_amount is not None:
        try:
            paid_dec = Decimal(str(raw_amount))
            if paid_dec < Decimal(PRO_PLAN_AMOUNT_PEN):
                return {
                    "order_id": order_id,
                    "external_reference": external_reference,
                    "payment_id": payment_id,
                    "normalized_status": "rejected",
                    "status_detail": "amount_mismatch",
                    "order_status": order_status,
                    "payment_method_id": resp_pm_id,
                    "payment_type_id": resp_pm_type,
                }
        except (InvalidOperation, ValueError, TypeError):
            return {
                "order_id": order_id,
                "external_reference": external_reference,
                "payment_id": payment_id,
                "normalized_status": "rejected",
                "status_detail": "amount_mismatch",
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
) -> Subscription:
    """Activa o extiende el Plan Pro (+30 días desde max(now, current_expires_at))."""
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
            expires_at=now + timedelta(days=PRO_PLAN_DURATION_DAYS),
            auto_renew=False,
            created_at=now,
            updated_at=now,
        )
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
    sub.auto_renew = False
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
) -> str:
    payload: Dict[str, Any] = {
        "payment_id": payment_id,
        "payment_method_id": payment_method_id,
        "payment_type_id": payment_type_id,
        "installments": installments,
        "status_detail": status_detail,
        "payer_doc_type": payer_doc_type,
        "subscription_granted": bool(subscription_granted),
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
    return PaymentCheckoutResponseSchema(
        status="approved",
        status_detail=str(meta.get("status_detail") or "accredited"),
        message="Pago ya procesado anteriormente. Tu Plan Pro está activo.",
        order_id=tx.external_id,
        payment_id=meta.get("payment_id"),
        payment_method=tx.payment_method,
        payment_method_id=method_id,
        amount_pen=round(float(tx.amount_pen), 2),
        currency=tx.currency,
        plan=sub_state["plan"],
        has_active_pro=sub_state["has_active_pro"],
        expires_at=sub_state["subscription_expires_at"],
        idempotent_replay=True,
    )


async def process_pro_checkout(
    session: AsyncSession,
    *,
    user: User,
    checkout: PaymentCheckoutRequestSchema,
) -> PaymentCheckoutResponseSchema:
    """
    Procesa el cobro del Plan Pro (S/ 30.00 / 30 días) mediante Mercado Pago Orders API v1
    usando exclusivamente un token de un solo uso y monto fijo en servidor.
    """
    user_id = str(user.id)
    user_email = str(user.email)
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
                "order_id": existing_approved.external_id,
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
    payer_payload: Dict[str, Any] = {"email": user_email}
    if checkout.payer_doc_number:
        payer_payload["identification"] = {
            "type": checkout.payer_doc_type or "DNI",
            "number": checkout.payer_doc_number,
        }

    mp_body: Dict[str, Any] = {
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
                        "token": checkout.token,
                        "installments": effective_installments,
                    },
                }
            ]
        },
    }
    mp_headers = {
        "Authorization": f"Bearer {access_token}",
        "X-Idempotency-Key": checkout.idempotency_key,
        "Content-Type": "application/json",
    }

    # Liberar transacción de lectura antes de la llamada HTTP externa
    await session.rollback()

    try:
        timeout = httpx.Timeout(connect=10.0, read=25.0, write=10.0, pool=10.0)
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(
                MERCADOPAGO_ORDERS_URL,
                headers=mp_headers,
                json=mp_body,
            )
    except (httpx.TimeoutException, httpx.RequestError) as exc:
        logger.warning(
            "Error de red invocando Mercado Pago Orders API",
            extra={
                "user_id": user_id,
                "idempotency_key": checkout.idempotency_key,
                "error_type": type(exc).__name__,
            },
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="No pudimos comunicarnos con Mercado Pago en este momento. Intenta nuevamente.",
        )

    if resp.status_code in (401, 403) or resp.status_code >= 500:
        logger.error(
            "Respuesta de error de infraestructura desde Mercado Pago Orders API",
            extra={
                "user_id": user_id,
                "idempotency_key": checkout.idempotency_key,
                "http_status": resp.status_code,
            },
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="La pasarela de pagos respondió con un error temporal. Intenta más tarde.",
        )

    try:
        resp_json = resp.json()
    except Exception:
        resp_json = {}

    if resp.status_code in (400, 402, 422):
        error_detail = _extract_safe_mp_error_code(resp_json)
        order_id = (
            str(resp_json.get("id") or "").strip() or None
            if isinstance(resp_json, dict)
            else None
        )
        classified = {
            "order_id": order_id,
            "external_reference": external_reference,
            "payment_id": None,
            "normalized_status": "rejected",
            "status_detail": error_detail,
            "payment_method_id": payment_method_id,
            "payment_type_id": mp_payment_type,
        }
    elif 200 <= resp.status_code < 300 and isinstance(resp_json, dict):
        classified = classify_mp_order_response(resp_json)
    else:
        logger.warning(
            "Código HTTP inesperado desde Mercado Pago Orders API",
            extra={
                "user_id": user_id,
                "idempotency_key": checkout.idempotency_key,
                "http_status": resp.status_code,
            },
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Respuesta inesperada desde la pasarela de pagos.",
        )

    order_id = classified.get("order_id")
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
    if race_approved is None and order_id:
        race_approved = (
            await session.execute(
                select(PaymentTransaction)
                .where(
                    PaymentTransaction.external_id == order_id,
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

    existing_by_order: Optional[PaymentTransaction] = None
    if order_id:
        existing_by_order = (
            await session.execute(
                select(PaymentTransaction)
                .where(
                    PaymentTransaction.user_id == user_id,
                    PaymentTransaction.external_id == order_id,
                )
                .limit(1)
            )
        ).scalar_one_or_none()

    now = utc_now_naive()
    granted_expires_iso: Optional[str] = None
    subscription_granted = False

    if normalized_status == "approved":
        prev_meta = _safe_load_metadata(existing_by_order.metadata_json) if existing_by_order else {}
        if not prev_meta.get("subscription_granted"):
            sub = await _activate_or_extend_pro_subscription(session, user_id, now)
            if sub.expires_at is not None:
                granted_expires_iso = sub.expires_at.isoformat()
            subscription_granted = True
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
        source="checkout",
    )

    if existing_by_order is not None:
        existing_by_order.status = normalized_status
        existing_by_order.idempotency_key = existing_by_order.idempotency_key or checkout.idempotency_key
        existing_by_order.external_reference = existing_by_order.external_reference or external_reference
        existing_by_order.metadata_json = safe_meta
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
                external_id=order_id,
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

    logger.info(
        "Checkout Plan Pro procesado",
        extra={
            "user_id": user_id,
            "order_id": order_id,
            "payment_id": payment_id,
            "payment_method": payment_method,
            "payment_method_id": resolved_pm_id,
            "status": normalized_status,
            "status_detail": status_detail,
        },
    )

    return PaymentCheckoutResponseSchema(
        status=normalized_status,
        status_detail=status_detail,
        message=translate_mp_status_detail(
            status_detail,
            normalized_status=normalized_status,
            payment_method=payment_method,
        ),
        order_id=order_id,
        payment_id=payment_id,
        payment_method=payment_method,
        payment_method_id=resolved_pm_id,
        amount_pen=PRO_PLAN_AMOUNT_FLOAT,
        currency=PRO_PLAN_CURRENCY,
        plan=sub_state["plan"],
        has_active_pro=sub_state["has_active_pro"],
        expires_at=sub_state["subscription_expires_at"],
        idempotent_replay=False,
    )


async def process_mercadopago_webhook(
    session: AsyncSession,
    *,
    query_params: Mapping[str, str],
    headers: Mapping[str, str],
    body: Dict[str, Any],
) -> MercadoPagoWebhookResponseSchema:
    """
    Procesa notificaciones webhook de Mercado Pago Orders API v1:
    1. Valida firma HMAC (`x-signature`) si `MERCADOPAGO_WEBHOOK_SECRET` está configurado.
    2. Nunca confía en el estado del payload del webhook: consulta `GET /v1/orders/{order_id}`
       usando el Access Token del servidor.
    3. Actualiza `payment_transactions` y activa/extiende `subscriptions` de forma idempotente.
    """
    lower_headers = {str(k).lower(): str(v) for k, v in headers.items()}
    lower_query = {str(k).lower(): str(v) for k, v in query_params.items()}

    body_data = body.get("data") if isinstance(body.get("data"), dict) else {}
    query_data_id = (lower_query.get("data.id") or lower_query.get("id") or "").strip()
    body_data_id = str(body_data.get("id") or "").strip()
    order_id = query_data_id or body_data_id

    webhook_secret = (settings.MERCADOPAGO_WEBHOOK_SECRET or "").strip()
    if webhook_secret:
        is_valid = verify_mercadopago_webhook_signature(
            x_signature=lower_headers.get("x-signature"),
            x_request_id=lower_headers.get("x-request-id"),
            data_id=order_id,
            secret=webhook_secret,
        )
        if not is_valid:
            logger.warning(
                "Webhook Mercado Pago rechazado por firma HMAC inválida",
                extra={"order_id": order_id or None},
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

    is_order_event = (
        event_type in {"order", "orders"}
        or action.startswith("order.")
        or (not event_type and not action)
    )
    if not is_order_event:
        return MercadoPagoWebhookResponseSchema(
            received=True,
            processed=False,
            order_id=order_id or None,
            reason="ignored_event_type",
        )

    if not order_id:
        return MercadoPagoWebhookResponseSchema(
            received=True,
            processed=False,
            reason="missing_order_id",
        )

    if not _ORDER_ID_PATTERN.match(order_id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Identificador de orden inválido en webhook.",
        )

    access_token = (settings.MERCADOPAGO_ACCESS_TOKEN or "").strip()
    if not access_token:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="La pasarela de pagos no está configurada en el servidor.",
        )

    await session.rollback()

    try:
        timeout = httpx.Timeout(connect=10.0, read=20.0, write=10.0, pool=10.0)
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.get(
                f"{MERCADOPAGO_ORDERS_URL}/{order_id}",
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Content-Type": "application/json",
                },
            )
    except (httpx.TimeoutException, httpx.RequestError) as exc:
        logger.warning(
            "Error de red verificando orden en Mercado Pago desde webhook",
            extra={"order_id": order_id, "error_type": type(exc).__name__},
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="No se pudo verificar la orden en Mercado Pago.",
        )

    if resp.status_code == 404:
        return MercadoPagoWebhookResponseSchema(
            received=True,
            processed=False,
            order_id=order_id,
            reason="order_not_found",
        )

    if resp.status_code in (401, 403) or resp.status_code >= 500 or not (200 <= resp.status_code < 300):
        logger.warning(
            "Error HTTP verificando orden en Mercado Pago desde webhook",
            extra={"order_id": order_id, "http_status": resp.status_code},
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Error consultando el estado real de la orden en Mercado Pago.",
        )

    try:
        order_data = resp.json()
    except Exception:
        order_data = {}

    if not isinstance(order_data, dict):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Respuesta inválida al verificar orden en Mercado Pago.",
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

        user_exists = (
            await session.execute(select(User.id).where(User.id == parsed_user_id))
        ).scalar_one_or_none()
        if user_exists is None:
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
            sub = await _activate_or_extend_pro_subscription(session, parsed_user_id, now)
            granted_expires_iso = sub.expires_at.isoformat() if sub.expires_at else None
            subscription_granted = True
            subscription_updated = True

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
                sub = await _activate_or_extend_pro_subscription(session, tx.user_id, now)
                granted_expires_iso = sub.expires_at.isoformat() if sub.expires_at else None
                subscription_granted = True
                subscription_updated = True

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
