"""
Endpoints de pagos PCI-safe para Plan Pro (S/ 10.00 / 30 días) con Mercado Pago
(`POST /preapproval` para tarjeta recurrente y `POST /v1/orders` para Yape),
gestión de Tu Billetera Fin y recepción verificada de webhooks (`POST /api/v1/webhooks/mercadopago`).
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
    DeleteSavedCardResponseSchema,
    MercadoPagoWebhookResponseSchema,
    PaymentCheckoutRequestSchema,
    PaymentCheckoutResponseSchema,
    PaymentConfigResponseSchema,
)
from app.services.payment_service import (
    delete_saved_card,
    get_mercadopago_public_config,
    process_mercadopago_webhook,
    process_pro_checkout,
)

router = APIRouter(prefix="/payments", tags=["Pagos"])
webhooks_router = APIRouter(prefix="/webhooks", tags=["Pagos & Webhooks"])


@router.get(
    "/config",
    response_model=PaymentConfigResponseSchema,
    summary="Configuración pública de pagos Plan Pro (Mercado Pago) y Tu Billetera Fin",
)
async def get_payment_config(
    current_user: User = Depends(get_current_user),
):
    """
    Devuelve la llave pública, precio oficial fijo en servidor (S/ 10.00), flags de entorno
    y el estado de suscripción / tarjeta segura guardada (`saved_card`).
    Requiere autenticación Bearer JWT y nunca expone `MERCADOPAGO_ACCESS_TOKEN`.
    """
    return get_mercadopago_public_config(subscription=current_user.subscription)


@router.post(
    "/checkout",
    response_model=PaymentCheckoutResponseSchema,
    summary="Procesar pago de Plan Pro con token de un solo uso (Tarjeta recurrente o Yape)",
)
async def checkout_pro_plan(
    request: Request,
    payload: PaymentCheckoutRequestSchema,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_write_db),
):
    """
    Cobra el Plan Pro (S/ 10.00 / 30 días) enviando únicamente el token de un solo uso:
    - `card`: crea suscripción recurrente mensual en Mercado Pago (`POST /preapproval`).
    - `yape`: cobro único por 30 días vía Orders API v1 (`POST /v1/orders`).
    """
    client_ip = extract_client_ip(request)
    enforce_payment_checkout_rate_limit(client_ip, str(current_user.id))
    return await process_pro_checkout(session, user=current_user, checkout=payload)


@router.delete(
    "/saved-card",
    response_model=DeleteSavedCardResponseSchema,
    summary="Eliminar tarjeta guardada de Tu Billetera Fin",
)
async def remove_saved_card(
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_write_db),
):
    """
    Elimina la tarjeta guardada en Tu Billetera Fin. Si existe una suscripción recurrente
    activa (`provider_subscription_id` y `auto_renew=True`), primero cancela en Mercado Pago
    (`PUT /preapproval/{id}` -> `cancelled`), marca la suscripción como `cancelled` y envía
    correo de confirmación vía Brevo.
    """
    return await delete_saved_card(session, user=current_user)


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
