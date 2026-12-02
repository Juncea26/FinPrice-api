"""
Servicio de correos transaccionales de suscripción Plan Pro vía Brevo API v3.
100% Python puro con `httpx` (reutilizando `app.core.email_service`).
"""
from __future__ import annotations

from datetime import datetime, timezone
import html
from typing import Optional
from zoneinfo import ZoneInfo

from app.core.config import PRO_PLAN_AMOUNT_PEN
from app.core.email_service import (
    BREVO_SMTP_EMAIL_URL,
    _send_brevo_html_email,
    is_brevo_configured,
    send_otp_email,
)

__all__ = [
    "BREVO_SMTP_EMAIL_URL",
    "is_brevo_configured",
    "send_otp_email",
    "send_subscription_activated_email",
    "send_subscription_cancelled_email",
]

_LIMA_TZ = ZoneInfo("America/Lima")
_SPANISH_MONTHS = (
    "enero",
    "febrero",
    "marzo",
    "abril",
    "mayo",
    "junio",
    "julio",
    "agosto",
    "septiembre",
    "octubre",
    "noviembre",
    "diciembre",
)
_CARD_BRAND_LABELS = {
    "visa": "Visa",
    "master": "Mastercard",
    "mastercard": "Mastercard",
    "amex": "American Express",
    "diners": "Diners Club",
}


def _format_lima_date(
    dt: Optional[datetime],
    *,
    empty_fallback: str = "Inmediata",
) -> str:
    """Formatea una fecha UTC (naive o aware) en hora de Perú (America/Lima) en español."""
    if dt is None:
        return empty_fallback
    aware_utc = dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    lima_dt = aware_utc.astimezone(_LIMA_TZ)
    month_name = _SPANISH_MONTHS[lima_dt.month - 1]
    return f"{lima_dt.strftime('%d/%m/%Y')} ({lima_dt.day:02d} de {month_name} de {lima_dt.year})"


def _format_payment_method_label(
    *,
    payment_method: str,
    auto_renew: bool,
    card_brand: Optional[str],
    card_last4: Optional[str],
) -> str:
    pm_norm = (payment_method or "card").strip().lower()
    if pm_norm == "yape":
        return "Yape (pago único por 30 días)"

    base = "Tarjeta recurrente mensual" if auto_renew else "Tarjeta"
    clean_last4 = (card_last4 or "").strip()
    if clean_last4:
        brand_key = (card_brand or "card").strip().lower()
        brand_label = _CARD_BRAND_LABELS.get(brand_key, brand_key.capitalize() if brand_key != "card" else "Tarjeta")
        return f"{base} ({brand_label} •••• {clean_last4})"
    return base


async def send_subscription_activated_email(
    to_email: str,
    *,
    full_name: Optional[str] = None,
    payment_method: str = "card",
    amount_pen: str = PRO_PLAN_AMOUNT_PEN,
    expires_at: Optional[datetime] = None,
    operation_id: Optional[str] = None,
    auto_renew: bool = False,
    is_renewal: bool = False,
    card_brand: Optional[str] = None,
    card_last4: Optional[str] = None,
) -> bool:
    """
    Envía el correo HTML de FinPrice confirmando la activación o renovación del Plan Pro.
    Nunca incluye PAN completo, CVV ni tokens sensibles.
    """
    clean_name = (full_name or "").strip()
    greeting = f"Hola, {html.escape(clean_name)}:" if clean_name else "Hola:"

    safe_amount = html.escape(str(amount_pen or PRO_PLAN_AMOUNT_PEN).strip())
    method_label = _format_payment_method_label(
        payment_method=payment_method,
        auto_renew=auto_renew,
        card_brand=card_brand,
        card_last4=card_last4,
    )
    safe_method = html.escape(method_label)
    safe_vigencia = html.escape(
        _format_lima_date(expires_at, empty_fallback="30 días desde la fecha de pago")
    )
    clean_op = (str(operation_id).strip() if operation_id else "") or "Confirmada"
    safe_op = html.escape(clean_op)

    if is_renewal:
        subject = "Tu Plan Pro de FinPrice se ha renovado"
        title = "¡Renovación mensual confirmada!"
        intro = (
            "Tu suscripción a <strong>FinPrice Plan Pro</strong> se ha renovado automáticamente "
            "por un nuevo período de 30 días."
        )
    else:
        subject = "¡Bienvenido a FinPrice Plan Pro!"
        title = "¡Tu Plan Pro está activo!"
        intro = (
            "Gracias por suscribirte a <strong>FinPrice Plan Pro</strong>. Ya tienes acceso completo "
            "a alertas en tiempo real, historial ampliado y comparativas avanzadas."
        )

    renewal_note = (
        "Tu suscripción cuenta con renovación automática mensual con tarjeta. "
        "Puedes cancelarla en cualquier momento desde la app o Tu Billetera Fin."
        if auto_renew
        else "Este pago corresponde a una vigencia de 30 días sin cobros automáticos."
    )

    html_content = f"""<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{html.escape(subject)}</title>
</head>
<body style="margin:0;padding:24px;background-color:#f4f6f9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;color:#1f2937;">
  <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:540px;margin:0 auto;background-color:#ffffff;border-radius:12px;overflow:hidden;border:1px solid #e5e7eb;">
    <tr>
      <td style="background-color:#0f172a;padding:20px 24px;text-align:center;">
        <span style="color:#ffffff;font-size:20px;font-weight:700;letter-spacing:0.5px;">FinPrice</span>
      </td>
    </tr>
    <tr>
      <td style="padding:28px 24px;">
        <h1 style="margin:0 0 12px 0;font-size:20px;line-height:1.3;color:#111827;">{title}</h1>
        <p style="margin:0 0 12px 0;font-size:15px;line-height:1.5;color:#374151;">{greeting}</p>
        <p style="margin:0 0 20px 0;font-size:15px;line-height:1.5;color:#374151;">{intro}</p>
        <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="margin:0 0 20px 0;background-color:#f8fafc;border:1px solid #cbd5e1;border-radius:10px;">
          <tr>
            <td style="padding:14px 16px;font-size:14px;line-height:1.6;color:#1f2937;">
              <div><strong>Plan:</strong> FinPrice Plan Pro</div>
              <div><strong>Monto cobrado:</strong> S/ {safe_amount} (PEN)</div>
              <div><strong>Método de pago:</strong> {safe_method}</div>
              <div><strong>Vigente hasta:</strong> {safe_vigencia}</div>
              <div><strong>ID de operación:</strong> {safe_op}</div>
            </td>
          </tr>
        </table>
        <p style="margin:0;font-size:13px;line-height:1.5;color:#6b7280;">{html.escape(renewal_note)}</p>
      </td>
    </tr>
  </table>
</body>
</html>"""

    return await _send_brevo_html_email(
        to_email=to_email,
        subject=subject,
        html_content=html_content,
        context_label="subscription_activated",
    )


async def send_subscription_cancelled_email(
    to_email: str,
    *,
    full_name: Optional[str] = None,
    expires_at: Optional[datetime] = None,
    reason: Optional[str] = None,
) -> bool:
    """
    Envía el correo HTML de FinPrice confirmando la cancelación de la suscripción
    y asegurando que no se realizarán más cobros automáticos.
    """
    clean_name = (full_name or "").strip()
    greeting = f"Hola, {html.escape(clean_name)}:" if clean_name else "Hola:"
    subject = "Confirmación de cancelación de tu Plan Pro en FinPrice"
    safe_vigencia = html.escape(_format_lima_date(expires_at, empty_fallback="Finalizada"))
    clean_reason = (reason or "").strip()
    reason_block = (
        f'<p style="margin:0 0 12px 0;font-size:14px;line-height:1.5;color:#4b5563;">'
        f"<strong>Motivo registrado:</strong> {html.escape(clean_reason)}</p>"
        if clean_reason
        else ""
    )
    access_text = (
        f"Mantendrás todos los beneficios de tu Plan Pro hasta el <strong>{safe_vigencia}</strong>."
        if expires_at is not None
        else "Tu suscripción ha sido dada de baja."
    )

    html_content = f"""<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{html.escape(subject)}</title>
</head>
<body style="margin:0;padding:24px;background-color:#f4f6f9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;color:#1f2937;">
  <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:540px;margin:0 auto;background-color:#ffffff;border-radius:12px;overflow:hidden;border:1px solid #e5e7eb;">
    <tr>
      <td style="background-color:#0f172a;padding:20px 24px;text-align:center;">
        <span style="color:#ffffff;font-size:20px;font-weight:700;letter-spacing:0.5px;">FinPrice</span>
      </td>
    </tr>
    <tr>
      <td style="padding:28px 24px;">
        <h1 style="margin:0 0 12px 0;font-size:20px;line-height:1.3;color:#111827;">Suscripción cancelada</h1>
        <p style="margin:0 0 12px 0;font-size:15px;line-height:1.5;color:#374151;">{greeting}</p>
        <p style="margin:0 0 14px 0;font-size:15px;line-height:1.5;color:#374151;">
          Confirmamos la cancelación de tu suscripción a <strong>FinPrice Plan Pro</strong>.
        </p>
        <div style="margin:0 0 18px 0;padding:14px 16px;background-color:#f8fafc;border:1px solid #cbd5e1;border-radius:10px;font-size:14px;line-height:1.6;color:#1f2937;">
          <div>{access_text}</div>
          <div style="margin-top:8px;"><strong>No se realizarán más cobros automáticos</strong> a tu medio de pago.</div>
        </div>
        {reason_block}
        <p style="margin:0;font-size:13px;line-height:1.5;color:#6b7280;">
          Puedes volver a activar el Plan Pro cuando lo desees desde la app de FinPrice.
        </p>
      </td>
    </tr>
  </table>
</body>
</html>"""

    return await _send_brevo_html_email(
        to_email=to_email,
        subject=subject,
        html_content=html_content,
        context_label="subscription_cancelled",
    )
