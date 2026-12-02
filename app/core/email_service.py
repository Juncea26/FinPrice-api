"""
Servicio de envío de correos transaccionales OTP mediante Brevo API v3 (`POST https://api.brevo.com/v3/smtp/email`).
Usa exclusivamente `httpx.AsyncClient` y librería estándar de Python sin dependencias externas adicionales.
"""
from __future__ import annotations

import html
import httpx

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger("core.email_service")

BREVO_SMTP_EMAIL_URL = "https://api.brevo.com/v3/smtp/email"


def is_brevo_configured() -> bool:
    """Retorna True si BREVO_API_KEY y BREVO_SENDER_EMAIL están configurados."""
    return bool(
        (settings.BREVO_API_KEY or "").strip()
        and (settings.BREVO_SENDER_EMAIL or "").strip()
    )


def _build_otp_email_content(
    code: str,
    purpose: str,
    full_name: str | None,
    expire_minutes: int,
) -> tuple[str, str]:
    """Construye asunto y plantilla HTML limpia en español para el correo OTP."""
    safe_code = html.escape(code.strip())
    clean_name = (full_name or "").strip()
    greeting = f"Hola, {html.escape(clean_name)}:" if clean_name else "Hola:"

    if purpose == "reset_password":
        subject = "Código para restablecer tu contraseña en FinPrice"
        title = "Recupera el acceso a tu cuenta"
        intro = (
            "Recibimos una solicitud para restablecer la contraseña de tu cuenta en "
            "<strong>FinPrice</strong>. Ingresa el siguiente código de 6 dígitos en la aplicación:"
        )
        footnote = "Si no solicitaste este cambio, puedes ignorar este correo de forma segura."
    elif purpose == "verify_email":
        subject = "Tu código de verificación de FinPrice"
        title = "Verifica tu correo electrónico"
        intro = (
            "Gracias por registrarte en <strong>FinPrice</strong>. Para activar tu cuenta, "
            "ingresa el siguiente código de verificación de 6 dígitos:"
        )
        footnote = "Si no creaste una cuenta en FinPrice, puedes ignorar este mensaje."
    else:
        subject = "Tu código de seguridad de FinPrice"
        title = "Código de verificación"
        intro = "Usa el siguiente código de 6 dígitos para continuar en <strong>FinPrice</strong>:"
        footnote = "Si no reconoces esta solicitud, ignora este mensaje."

    html_content = f"""<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{html.escape(subject)}</title>
</head>
<body style="margin:0;padding:24px;background-color:#f4f6f9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;color:#1f2937;">
  <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:520px;margin:0 auto;background-color:#ffffff;border-radius:12px;overflow:hidden;border:1px solid #e5e7eb;">
    <tr>
      <td style="background-color:#0f172a;padding:20px 24px;text-align:center;">
        <span style="color:#ffffff;font-size:20px;font-weight:700;letter-spacing:0.5px;">FinPrice</span>
      </td>
    </tr>
    <tr>
      <td style="padding:28px 24px;">
        <h1 style="margin:0 0 12px 0;font-size:20px;line-height:1.3;color:#111827;">{title}</h1>
        <p style="margin:0 0 12px 0;font-size:15px;line-height:1.5;color:#374151;">{greeting}</p>
        <p style="margin:0 0 22px 0;font-size:15px;line-height:1.5;color:#374151;">{intro}</p>
        <div style="margin:0 0 22px 0;padding:18px 16px;background-color:#f8fafc;border:1px solid #cbd5e1;border-radius:10px;text-align:center;">
          <span style="display:inline-block;font-size:32px;line-height:1.2;letter-spacing:8px;font-weight:700;color:#0f172a;font-family:'Courier New',Courier,monospace;">{safe_code}</span>
        </div>
        <p style="margin:0 0 12px 0;font-size:14px;line-height:1.5;color:#b45309;font-weight:600;">
          Este código vence en {expire_minutes} minutos.
        </p>
        <p style="margin:0;font-size:13px;line-height:1.5;color:#6b7280;">{footnote}</p>
      </td>
    </tr>
  </table>
</body>
</html>"""
    return subject, html_content


async def _send_brevo_html_email(
    to_email: str,
    subject: str,
    html_content: str,
    *,
    context_label: str = "transactional",
) -> bool:
    """
    Envía un correo HTML transaccional usando Brevo API v3 (`httpx.AsyncClient`).
    Retorna `True` si Brevo aceptó el envío (HTTP 2xx), o `False` si faltan credenciales o falla la API.
    """
    api_key = (settings.BREVO_API_KEY or "").strip()
    sender_email = (settings.BREVO_SENDER_EMAIL or "").strip()
    sender_name = (settings.BREVO_SENDER_NAME or "FinPrice").strip() or "FinPrice"

    if not api_key or not sender_email:
        missing = []
        if not api_key:
            missing.append("BREVO_API_KEY")
        if not sender_email:
            missing.append("BREVO_SENDER_EMAIL")
        logger.warning(
            f"Brevo no configurado ({', '.join(missing)} ausente); no se envió el correo {context_label}."
        )
        return False

    headers = {
        "api-key": api_key,
        "accept": "application/json",
        "content-type": "application/json",
    }
    payload = {
        "sender": {"name": sender_name, "email": sender_email},
        "to": [{"email": to_email}],
        "subject": subject,
        "htmlContent": html_content,
    }

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                BREVO_SMTP_EMAIL_URL,
                headers=headers,
                json=payload,
            )
    except Exception as exc:
        logger.warning(
            f"Error de red al enviar correo {context_label} vía Brevo: {type(exc).__name__}"
        )
        return False

    if 200 <= resp.status_code < 300:
        return True

    logger.warning(
        f"Brevo API rechazó envío de correo {context_label} con status HTTP {resp.status_code}."
    )
    return False


async def send_otp_email(
    to_email: str,
    code: str,
    purpose: str,
    full_name: str | None = None,
) -> bool:
    """
    Envía un correo transaccional con un código OTP de 6 dígitos usando Brevo API v3.
    Retorna `True` si Brevo aceptó el envío (HTTP 2xx), o `False` si faltan credenciales o falla la API.
    """
    expire_minutes = max(1, int(settings.OTP_EXPIRE_MINUTES or 10))
    subject, html_content = _build_otp_email_content(
        code=code,
        purpose=purpose,
        full_name=full_name,
        expire_minutes=expire_minutes,
    )
    return await _send_brevo_html_email(
        to_email=to_email,
        subject=subject,
        html_content=html_content,
        context_label=f"OTP ({purpose})",
    )
