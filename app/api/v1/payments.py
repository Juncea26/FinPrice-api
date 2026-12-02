"""
Endpoints de pagos PCI-safe para Plan Pro (S/ 30.00 / 30 días) con Mercado Pago Checkout API
y recepción verificada de webhooks (`POST /api/v1/webhooks/mercadopago`).
"""
import json
from typing import Any, Dict

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user
from app.core.database import get_write_db
from app.core.rate_limiter import enforce_payment_checkout_rate_limit, extract_client_ip
from app.models.entities import User
from app.models.schemas import (
    MercadoPagoWebhookResponseSchema,
    PaymentCheckoutRequestSchema,
    PaymentCheckoutResponseSchema,
    PaymentConfigResponseSchema,
)
from app.services.payment_service import (
    get_mercadopago_public_config,
    process_mercadopago_webhook,
    process_pro_checkout,
)

router = APIRouter(prefix="/payments", tags=["Pagos"])
webhooks_router = APIRouter(prefix="/webhooks", tags=["Pagos & Webhooks"])


@router.get(
    "/config",
    response_model=PaymentConfigResponseSchema,
    summary="Configuración pública de pagos Plan Pro (Mercado Pago)",
)
async def get_payment_config(
    current_user: User = Depends(get_current_user),
):
    """
    Devuelve la llave pública, precio oficial fijo en servidor (S/ 30.00) y flags de entorno.
    Requiere autenticación Bearer JWT y nunca expone `MERCADOPAGO_ACCESS_TOKEN`.
    """
    _ = current_user
    return get_mercadopago_public_config()


@router.post(
    "/checkout",
    response_model=PaymentCheckoutResponseSchema,
    summary="Procesar pago de Plan Pro con token de un solo uso (Tarjeta o Yape)",
)
async def checkout_pro_plan(
    request: Request,
    payload: PaymentCheckoutRequestSchema,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_write_db),
):
    """
    Cobra el Plan Pro (S/ 30.00 / 30 días) enviando únicamente el token de un solo uso
    a Mercado Pago Orders API v1, con idempotencia y rate limit estricto.
    """
    client_ip = extract_client_ip(request)
    enforce_payment_checkout_rate_limit(client_ip, str(current_user.id))
    return await process_pro_checkout(session, user=current_user, checkout=payload)


@webhooks_router.post(
    "/mercadopago",
    response_model=MercadoPagoWebhookResponseSchema,
    summary="Webhook de notificaciones Mercado Pago Orders API v1",
)
async def mercadopago_webhook(
    request: Request,
    session: AsyncSession = Depends(get_write_db),
):
    """
    Recibe notificaciones de Mercado Pago, valida firma HMAC (`x-signature`) cuando
    `MERCADOPAGO_WEBHOOK_SECRET` está configurado, consulta la orden real en Mercado Pago
    y actualiza suscripciones de forma idempotente.
    """
    raw_body = await request.body()
    body_dict: Dict[str, Any] = {}
    if raw_body:
        try:
            parsed = json.loads(raw_body.decode("utf-8"))
            if isinstance(parsed, dict):
                body_dict = parsed
        except Exception:
            body_dict = {}

    return await process_mercadopago_webhook(
        session,
        query_params=request.query_params,
        headers=request.headers,
        body=body_dict,
    )
