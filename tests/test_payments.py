"""
Pruebas unitarias e integrales (sobre SQLite temporal aislado) para el flujo PCI-DSS safe
de suscripciones Plan Pro (S/ 10.00 / 30 días) con Mercado Pago (`/preapproval` para tarjeta
recurrente y `/v1/orders` para Yape), Billetera Fin (`saved_card`) y correos vía Brevo:

1. Auto-migración idempotente de columnas e índices en `subscriptions` y `payment_transactions`.
2. `GET /api/v1/payments/config` (401 sin JWT, precio `10.0`, `subscription_status`, `auto_renew`, `saved_card`).
3. Checkout tarjeta (`POST /preapproval`): `auto_renew=True`, `provider_subscription_id`, `saved_card`
   PCI-safe (sin PAN/CVV), extensión +30 días y correo de activación Brevo.
4. Checkout Yape (`POST /v1/orders`): monto fijo `"10.00"`, `auto_renew=False`, sin `saved_card` y correo Brevo.
5. Rechazos de tarjeta y Yape OTP: no activan Pro ni envían correo.
6. Rechazo estricto (422) ante campos PCI prohibidos (PAN, CVV, OTP, montos cliente o last4 inválido).
7. Idempotencia en reintentos sin doble cobro ni doble correo.
8. Rate limit estricto en `POST /api/v1/payments/checkout` (5/usuario/10m y 15/IP/15m -> HTTP 429).
9. Cancelación real (`POST /api/v1/subscriptions/cancel`): `PUT /preapproval/{id}` primero (502 si falla MP),
   `status="cancelled"`, correo Brevo y sin doble cancelación.
10. Borrado de tarjeta (`DELETE /api/v1/payments/saved-card`): corta recurrencia en MP primero (502 si falla),
    limpia `saved_card_*`, envía correo Brevo y expone `saved_card=null`.
11. Webhooks HMAC-SHA256 (`order`, `subscription_preapproval`, `subscription_authorized_payment`) con consulta
    autoritativa, extensión +30 días en renovaciones, correos Brevo e idempotencia.
12. Garantía zero-leak en logs y base de datos.
"""
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import time
from typing import Any, Dict, List, Tuple
from unittest.mock import patch
import uuid

import httpx
from httpx import ASGITransport, AsyncClient
import pytest
import pytest_asyncio
from sqlalchemy import inspect, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import (
    PRO_PLAN_AMOUNT_FLOAT,
    PRO_PLAN_AMOUNT_PEN,
    PRO_PLAN_DURATION_DAYS,
    Settings,
    settings,
)
from app.core.database import Base, _ensure_new_columns, get_read_db, get_write_db
from app.core.rate_limiter import reset_rate_limits
from app.core.security import rate_limiter
from app.models.entities import PaymentTransaction, Subscription, SubscriptionFeedback
from app.services.catalog_service import catalog_service
from app.services.email_service import BREVO_SMTP_EMAIL_URL
from main import app

_ORIG_ASYNC_POST = httpx.AsyncClient.post
_ORIG_ASYNC_GET = httpx.AsyncClient.get
_ORIG_ASYNC_PUT = httpx.AsyncClient.put


def _build_mp_webhook_signature(
    *,
    secret: str,
    data_id: str,
    request_id: str,
    ts: str,
    lowercase_id: bool = True,
) -> str:
    eff_id = data_id.lower() if lowercase_id else data_id
    manifest = f"id:{eff_id};request-id:{request_id};ts:{ts};"
    v1 = hmac.new(
        secret.encode("utf-8"),
        manifest.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"ts={ts},v1={v1}"


async def _register_user(
    client: AsyncClient,
    *,
    full_name: str,
    email: str,
    password: str = "Password123!",
) -> Tuple[str, str]:
    res = await client.post(
        "/api/v1/auth/register",
        json={"full_name": full_name, "email": email, "password": password},
    )
    assert res.status_code == 201, res.text
    data = res.json()
    return data["access_token"], data["user"]["id"]


@pytest_asyncio.fixture
async def payments_test_env(tmp_path, monkeypatch):
    """BD SQLite temporal aislada con dependencias FastAPI sobreescritas y entorno MP de prueba."""
    db_file = tmp_path / "payments_mp.db"
    test_engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}", future=True)
    SessionMaker = async_sessionmaker(
        bind=test_engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )

    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_ensure_new_columns)
        # Segunda ejecución para verificar idempotencia
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_ensure_new_columns)

    async def _override_write_db():
        async with SessionMaker() as s:
            try:
                yield s
            except Exception:
                await s.rollback()
                raise

    async def _override_read_db():
        async with SessionMaker() as s:
            yield s

    monkeypatch.setattr(settings, "JWT_SECRET_KEY", "test_jwt_secret_payments_2026")
    monkeypatch.setattr(settings, "JWT_EXPIRE_DAYS", 30)
    monkeypatch.setattr(settings, "BREVO_API_KEY", None)
    monkeypatch.setattr(settings, "BREVO_SENDER_EMAIL", None)
    monkeypatch.setattr(settings, "BREVO_SENDER_NAME", "FinPrice")
    monkeypatch.setattr(
        settings,
        "MERCADOPAGO_PUBLIC_KEY",
        "TEST-11111111-2222-3333-4444-555555555555",
    )
    monkeypatch.setattr(
        settings,
        "MERCADOPAGO_ACCESS_TOKEN",
        "TEST-ACCESS-SECRET-TOKEN-99999999",
    )
    monkeypatch.setattr(
        settings,
        "MERCADOPAGO_WEBHOOK_SECRET",
        "whsec_super_secret_test_key_2026",
    )
    monkeypatch.setattr(settings, "MERCADOPAGO_SANDBOX", False)

    rate_limiter.reset()
    reset_rate_limits()
    catalog_service.invalidate_cache()

    app.dependency_overrides[get_write_db] = _override_write_db
    app.dependency_overrides[get_read_db] = _override_read_db
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            yield client, SessionMaker, test_engine
    finally:
        app.dependency_overrides.pop(get_write_db, None)
        app.dependency_overrides.pop(get_read_db, None)
        rate_limiter.reset()
        reset_rate_limits()
        catalog_service.invalidate_cache()
        await test_engine.dispose()


@pytest.mark.asyncio
async def test_payment_transactions_and_subscriptions_schema_idempotent(payments_test_env):
    _, _, test_engine = payments_test_env
    assert PRO_PLAN_AMOUNT_PEN == "10.00"
    assert PRO_PLAN_AMOUNT_FLOAT == 10.0

    async with test_engine.begin() as conn:
        pt_cols = await conn.run_sync(
            lambda c: {col["name"] for col in inspect(c).get_columns("payment_transactions")}
        )
        pt_indexes = await conn.run_sync(
            lambda c: {idx["name"] for idx in inspect(c).get_indexes("payment_transactions")}
        )
        sub_cols = await conn.run_sync(
            lambda c: {col["name"] for col in inspect(c).get_columns("subscriptions")}
        )
        sub_indexes = await conn.run_sync(
            lambda c: {idx["name"] for idx in inspect(c).get_indexes("subscriptions")}
        )

    assert {
        "id",
        "user_id",
        "provider",
        "payment_method",
        "amount_pen",
        "currency",
        "status",
        "external_id",
        "external_reference",
        "idempotency_key",
        "metadata_json",
        "created_at",
    }.issubset(pt_cols)
    assert "ix_payment_transactions_external_id" in pt_indexes
    assert "ix_payment_transactions_idempotency_key" in pt_indexes
    assert "ix_payment_transactions_user_idempotency" in pt_indexes

    assert {
        "provider_subscription_id",
        "auto_renew",
        "saved_card_brand",
        "saved_card_last4",
        "saved_card_exp_month",
        "saved_card_exp_year",
        "saved_card_holder",
    }.issubset(sub_cols)
    assert "ix_subscriptions_provider_subscription_id" in sub_indexes


@pytest.mark.asyncio
async def test_payments_config_requires_auth_and_never_exposes_secrets(
    payments_test_env, monkeypatch
):
    client, _, _ = payments_test_env

    # Sin JWT -> 401
    unauth = await client.get("/api/v1/payments/config")
    assert unauth.status_code == 401

    jwt_tok, _ = await _register_user(
        client, full_name="Config User", email="config@finprice.pe"
    )

    # Sandbox configurado (Plan Free inicial -> subscription_status="none", auto_renew=False, saved_card=None)
    res_sandbox = await client.get(
        "/api/v1/payments/config",
        headers={"Authorization": f"Bearer {jwt_tok}"},
    )
    assert res_sandbox.status_code == 200
    body_sb = res_sandbox.json()
    assert body_sb == {
        "provider": "mercadopago",
        "public_key": "TEST-11111111-2222-3333-4444-555555555555",
        "plan_pro_price": 10.0,
        "currency": "PEN",
        "duration_days": 30,
        "configured": True,
        "is_sandbox": True,
        "subscription_status": "none",
        "auto_renew": False,
        "saved_card": None,
    }
    assert settings.MERCADOPAGO_ACCESS_TOKEN not in res_sandbox.text
    assert settings.MERCADOPAGO_WEBHOOK_SECRET not in res_sandbox.text

    # Producción (APP_USR-...)
    monkeypatch.setattr(settings, "MERCADOPAGO_PUBLIC_KEY", "APP_USR-pub-prod-123")
    monkeypatch.setattr(settings, "MERCADOPAGO_ACCESS_TOKEN", "APP_USR-priv-prod-456")
    res_prod = await client.get(
        "/api/v1/payments/config",
        headers={"Authorization": f"Bearer {jwt_tok}"},
    )
    assert res_prod.status_code == 200
    assert res_prod.json()["configured"] is True
    assert res_prod.json()["is_sandbox"] is False
    assert res_prod.json()["plan_pro_price"] == 10.0
    assert "APP_USR-priv-prod-456" not in res_prod.text

    # Sin configurar
    monkeypatch.setattr(settings, "MERCADOPAGO_PUBLIC_KEY", "")
    monkeypatch.setattr(settings, "MERCADOPAGO_ACCESS_TOKEN", "")
    res_empty = await client.get(
        "/api/v1/payments/config",
        headers={"Authorization": f"Bearer {jwt_tok}"},
    )
    assert res_empty.status_code == 200
    assert res_empty.json()["configured"] is False
    assert res_empty.json()["is_sandbox"] is False


@pytest.mark.asyncio
async def test_payments_config_sandbox_flag_with_app_usr_credentials(
    payments_test_env, monkeypatch
):
    client, _, _ = payments_test_env
    jwt_tok, _ = await _register_user(
        client, full_name="Sandbox Config", email="sandbox.config@finprice.pe"
    )

    monkeypatch.setattr(settings, "MERCADOPAGO_PUBLIC_KEY", "APP_USR-pub-sandbox-123")
    monkeypatch.setattr(settings, "MERCADOPAGO_ACCESS_TOKEN", "APP_USR-priv-sandbox-456")
    monkeypatch.setattr(settings, "MERCADOPAGO_SANDBOX", True)

    res = await client.get(
        "/api/v1/payments/config",
        headers={"Authorization": f"Bearer {jwt_tok}"},
    )
    assert res.status_code == 200
    body = res.json()
    assert body["configured"] is True
    assert body["is_sandbox"] is True
    assert body["plan_pro_price"] == 10.0
    assert "APP_USR-priv-sandbox-456" not in res.text

    assert (
        Settings(
            MERCADOPAGO_SANDBOX="true",
            MERCADOPAGO_PUBLIC_KEY="APP_USR-1",
            MERCADOPAGO_ACCESS_TOKEN="APP_USR-2",
        ).mercadopago_is_sandbox
        is True
    )
    assert (
        Settings(
            MERCADOPAGO_SANDBOX=False,
            MERCADOPAGO_PUBLIC_KEY="APP_USR-1",
            MERCADOPAGO_ACCESS_TOKEN="APP_USR-2",
        ).mercadopago_is_sandbox
        is False
    )


@pytest.mark.asyncio
async def test_checkout_card_approved_creates_preapproval_saves_card_and_sends_brevo(
    payments_test_env, monkeypatch
):
    client, SessionMaker, _ = payments_test_env
    jwt_tok, user_id = await _register_user(
        client, full_name="Carlos Card", email="carlos.card@finprice.pe"
    )
    monkeypatch.setattr(settings, "BREVO_API_KEY", "xkeysib-test-payments-key")
    monkeypatch.setattr(settings, "BREVO_SENDER_EMAIL", "no-reply@finprice.pe")

    captured_mp: List[Dict[str, Any]] = []
    captured_brevo: List[Dict[str, Any]] = []

    async def fake_post(self, url, *args, headers=None, json=None, **kwargs):
        url_str = str(url)
        if url_str == BREVO_SMTP_EMAIL_URL:
            captured_brevo.append({"url": url_str, "headers": dict(headers or {}), "json": json})
            return httpx.Response(201, json={"messageId": f"<brevo-{len(captured_brevo)}@finprice>"})
        if not url_str.startswith("https://api.mercadopago.com/"):
            return await _ORIG_ASYNC_POST(self, url, *args, headers=headers, json=json, **kwargs)
        captured_mp.append({"url": url_str, "headers": dict(headers or {}), "json": json})
        idx = len(captured_mp)
        return httpx.Response(
            201,
            json={
                "id": f"preapp_card_000{idx}",
                "status": "authorized",
                "status_detail": "authorized",
                "payment_method_id": "master" if idx == 2 else "visa",
                "external_reference": (json or {}).get("external_reference"),
                "auto_recurring": {
                    "frequency": 1,
                    "frequency_type": "months",
                    "transaction_amount": 10.0,
                    "currency_id": "PEN",
                },
            },
        )

    idem_1 = str(uuid.uuid4())
    card_token_1 = "tok_card_single_use_alpha_998877"
    dni_secret = "48291037"

    with patch.object(httpx.AsyncClient, "post", new=fake_post):
        before = datetime.now(timezone.utc).replace(tzinfo=None)
        res1 = await client.post(
            "/api/v1/payments/checkout",
            headers={"Authorization": f"Bearer {jwt_tok}"},
            json={
                "token": card_token_1,
                "payment_method": "card",
                "payment_method_id": "visa",
                "installments": 1,
                "payer_doc_type": "DNI",
                "payer_doc_number": dni_secret,
                "card_last4": "4242",
                "card_exp_month": 12,
                "card_exp_year": 2029,
                "card_holder": "CARLOS CARD",
                "idempotency_key": idem_1,
            },
        )
        after = datetime.now(timezone.utc).replace(tzinfo=None)

        assert res1.status_code == 200, res1.text
        data1 = res1.json()
        assert data1["status"] == "approved"
        assert data1["preapproval_id"] == "preapp_card_0001"
        assert data1["order_id"] is None
        assert data1["payment_method"] == "card"
        assert data1["payment_method_id"] == "visa"
        assert data1["amount_pen"] == 10.0
        assert data1["currency"] == "PEN"
        assert data1["plan"] == "pro"
        assert data1["subscription_status"] == "active"
        assert data1["has_active_pro"] is True
        assert data1["auto_renew"] is True
        assert data1["idempotent_replay"] is False
        assert data1["expires_at"] is not None
        assert data1["saved_card"] == {
            "brand": "visa",
            "last4": "4242",
            "exp_month": 12,
            "exp_year": 2029,
            "holder": "CARLOS CARD",
        }

        exp1 = datetime.fromisoformat(data1["expires_at"])
        assert before + timedelta(days=PRO_PLAN_DURATION_DAYS) - timedelta(seconds=5) <= exp1
        assert exp1 <= after + timedelta(days=PRO_PLAN_DURATION_DAYS) + timedelta(seconds=5)

        # Verificar payload exacto enviado a Mercado Pago /preapproval
        assert len(captured_mp) == 1
        req1 = captured_mp[0]
        assert req1["url"] == "https://api.mercadopago.com/preapproval"
        assert req1["headers"]["Authorization"] == f"Bearer {settings.MERCADOPAGO_ACCESS_TOKEN}"
        assert req1["headers"]["X-Idempotency-Key"] == idem_1
        assert req1["headers"]["Content-Type"] == "application/json"

        mp_body = req1["json"]
        assert mp_body == {
            "reason": "FinPrice Plan Pro Mensual",
            "external_reference": f"finprice_pro_{user_id}_{idem_1[:12]}",
            "payer_email": "carlos.card@finprice.pe",
            "card_token_id": card_token_1,
            "status": "authorized",
            "auto_recurring": {
                "frequency": 1,
                "frequency_type": "months",
                "transaction_amount": 10.0,
                "currency_id": "PEN",
            },
            "back_url": "https://finprice-api.onrender.com/",
        }

        # Verificar correo de activación enviado vía Brevo
        assert len(captured_brevo) == 1
        brevo_json = captured_brevo[0]["json"]
        assert brevo_json["to"] == [{"email": "carlos.card@finprice.pe"}]
        assert "10.00" in brevo_json["htmlContent"]
        assert "4242" in brevo_json["htmlContent"]
        assert "preapp_card_0001" in brevo_json["htmlContent"]
        assert "recurrente" in brevo_json["htmlContent"].lower()

        # /auth/me y /payments/config reflejan Pro activo, auto_renew=True y saved_card PCI-safe
        me_res = await client.get(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {jwt_tok}"},
        )
        assert me_res.status_code == 200
        me_body = me_res.json()
        assert me_body["plan"] == "pro"
        assert me_body["subscription_status"] == "active"
        assert me_body["has_active_pro"] is True
        assert me_body["auto_renew"] is True
        assert me_body["provider"] == "mercadopago"
        assert me_body["saved_card"] == {
            "brand": "visa",
            "last4": "4242",
            "exp_month": 12,
            "exp_year": 2029,
            "holder": "CARLOS CARD",
        }

        cfg_res = await client.get(
            "/api/v1/payments/config",
            headers={"Authorization": f"Bearer {jwt_tok}"},
        )
        assert cfg_res.status_code == 200
        cfg_body = cfg_res.json()
        assert cfg_body["plan_pro_price"] == 10.0
        assert cfg_body["subscription_status"] == "active"
        assert cfg_body["auto_renew"] is True
        assert cfg_body["saved_card"] == me_body["saved_card"]

        # Segunda compra mientras Pro está vigente: debe extender desde exp1 + 30 días y actualizar tarjeta segura
        idem_2 = str(uuid.uuid4())
        res2 = await client.post(
            "/api/v1/payments/checkout",
            headers={"Authorization": f"Bearer {jwt_tok}"},
            json={
                "token": "tok_card_single_use_beta_112233",
                "payment_method": "card",
                "payment_method_id": "master",
                "installments": 1,
                "card_last4": "8899",
                "card_exp_month": 8,
                "card_exp_year": 2030,
                "card_holder": "CARLOS CARD",
                "idempotency_key": idem_2,
            },
        )
        assert res2.status_code == 200
        exp2 = datetime.fromisoformat(res2.json()["expires_at"])
        assert exp2 == exp1 + timedelta(days=PRO_PLAN_DURATION_DAYS)
        assert res2.json()["saved_card"]["brand"] == "master"
        assert res2.json()["saved_card"]["last4"] == "8899"
        assert len(captured_brevo) == 2

    # Verificar que BD guardó provider_subscription_id y saved_card_* PCI-safe, y nunca token ni DNI
    async with SessionMaker() as s:
        sub = (
            await s.execute(select(Subscription).where(Subscription.user_id == user_id))
        ).scalar_one()
        assert sub.provider_subscription_id == "preapp_card_0002"
        assert sub.auto_renew is True
        assert sub.saved_card_brand == "master"
        assert sub.saved_card_last4 == "8899"
        assert sub.saved_card_exp_month == 8
        assert sub.saved_card_exp_year == 2030
        assert sub.saved_card_holder == "CARLOS CARD"

        txs = list(
            (await s.execute(select(PaymentTransaction).where(PaymentTransaction.user_id == user_id)))
            .scalars()
            .all()
        )
        assert len(txs) == 2
        for tx in txs:
            assert tx.provider == "mercadopago"
            assert tx.amount_pen == 10.0
            assert tx.amount == 10.0
            assert tx.currency == "PEN"
            assert tx.status == "approved"
            assert card_token_1 not in (tx.metadata_json or "")
            assert dni_secret not in (tx.metadata_json or "")
            assert card_token_1 not in (tx.external_reference or "")
            assert dni_secret not in (tx.external_reference or "")


@pytest.mark.asyncio
async def test_checkout_yape_approved_activates_pro_30_days_no_auto_renew_and_sends_brevo(
    payments_test_env, monkeypatch
):
    client, SessionMaker, _ = payments_test_env
    jwt_tok, user_id = await _register_user(
        client, full_name="Lucia Yape", email="lucia.yape@finprice.pe"
    )
    monkeypatch.setattr(settings, "BREVO_API_KEY", "xkeysib-test-yape-key")
    monkeypatch.setattr(settings, "BREVO_SENDER_EMAIL", "no-reply@finprice.pe")

    captured_mp: List[Dict[str, Any]] = []
    captured_brevo: List[Dict[str, Any]] = []

    async def fake_yape_post(self, url, *args, headers=None, json=None, **kwargs):
        url_str = str(url)
        if url_str == BREVO_SMTP_EMAIL_URL:
            captured_brevo.append({"url": url_str, "json": json})
            return httpx.Response(201, json={"messageId": "<brevo-yape@finprice>"})
        if not url_str.startswith("https://api.mercadopago.com/"):
            return await _ORIG_ASYNC_POST(self, url, *args, headers=headers, json=json, **kwargs)
        captured_mp.append({"url": url_str, "headers": dict(headers or {}), "json": json})
        return httpx.Response(
            201,
            json={
                "id": "ORD01YAPEAPPROVED999",
                "status": "processed",
                "status_detail": "accredited",
                "total_amount": "10.00",
                "external_reference": (json or {}).get("external_reference"),
                "transactions": {
                    "payments": [
                        {
                            "id": "PAY01YAPE999",
                            "amount": "10.00",
                            "status": "processed",
                            "status_detail": "accredited",
                            "payment_method": {"id": "yape", "type": "debit_card"},
                        }
                    ]
                },
            },
        )

    yape_token = "tok_yape_one_time_987654321"
    idem_yape = str(uuid.uuid4())

    with patch.object(httpx.AsyncClient, "post", new=fake_yape_post):
        res = await client.post(
            "/api/v1/payments/checkout",
            headers={"Authorization": f"Bearer {jwt_tok}"},
            json={
                "token": yape_token,
                "payment_method": "yape",
                "payment_method_id": "yape",
                "installments": 1,
                "payer_doc_type": "DNI",
                "payer_doc_number": "71234568",
                "idempotency_key": idem_yape,
            },
        )

    assert res.status_code == 200, res.text
    body = res.json()
    assert body["status"] == "approved"
    assert body["order_id"] == "ORD01YAPEAPPROVED999"
    assert body["preapproval_id"] is None
    assert body["payment_method"] == "yape"
    assert body["payment_method_id"] == "yape"
    assert body["amount_pen"] == 10.0
    assert body["plan"] == "pro"
    assert body["subscription_status"] == "active"
    assert body["has_active_pro"] is True
    assert body["auto_renew"] is False
    assert body["saved_card"] is None
    assert body["expires_at"] is not None

    assert len(captured_mp) == 1
    assert captured_mp[0]["url"] == "https://api.mercadopago.com/v1/orders"
    assert captured_mp[0]["json"]["total_amount"] == "10.00"
    mp_pm = captured_mp[0]["json"]["transactions"]["payments"][0]["payment_method"]
    assert mp_pm == {
        "id": "yape",
        "type": "debit_card",
        "token": yape_token,
        "installments": 1,
    }

    assert len(captured_brevo) == 1
    assert "10.00" in captured_brevo[0]["json"]["htmlContent"]
    assert "yape" in captured_brevo[0]["json"]["htmlContent"].lower()
    assert "PAY01YAPE999" in captured_brevo[0]["json"]["htmlContent"]

    async with SessionMaker() as s:
        sub = (
            await s.execute(select(Subscription).where(Subscription.user_id == user_id))
        ).scalar_one()
        assert sub.plan == "pro"
        assert sub.status == "active"
        assert sub.provider == "mercadopago"
        assert sub.auto_renew is False
        assert sub.provider_subscription_id is None
        assert sub.saved_card_last4 is None
        assert sub.expires_at is not None


@pytest.mark.asyncio
async def test_checkout_rejections_card_and_yape_otp_do_not_activate_pro(
    payments_test_env, monkeypatch
):
    client, SessionMaker, _ = payments_test_env
    jwt_tok, user_id = await _register_user(
        client, full_name="Rechazo User", email="rechazo@finprice.pe"
    )
    monkeypatch.setattr(settings, "BREVO_API_KEY", "xkeysib-test-rej-key")
    monkeypatch.setattr(settings, "BREVO_SENDER_EMAIL", "no-reply@finprice.pe")

    scenarios = [
        (
            "card",
            "visa",
            201,
            {
                "id": "PREAPP_REJ_INSUF",
                "status": "rejected",
                "status_detail": "cc_rejected_insufficient_amount",
                "auto_recurring": {"transaction_amount": 10.0, "currency_id": "PEN"},
            },
            "fondos suficientes",
        ),
        (
            "card",
            "master",
            400,
            {
                "status_detail": "cc_rejected_bad_filled_security_code",
                "message": "Invalid security code",
            },
            "código de seguridad (CVV)",
        ),
        (
            "card",
            "visa",
            201,
            {
                "id": "PREAPP_REJ_AUTH",
                "status": "cancelled",
                "status_detail": "cc_rejected_call_for_authorize",
                "auto_recurring": {"transaction_amount": 10.0, "currency_id": "PEN"},
            },
            "autorización previa",
        ),
        (
            "yape",
            "yape",
            201,
            {
                "id": "ORD_REJ_YAPE_OTP",
                "status": "failed",
                "status_detail": "invalid_otp",
                "transactions": {
                    "payments": [
                        {
                            "id": "PAY_REJ_4",
                            "amount": "10.00",
                            "status": "failed",
                            "status_detail": "invalid_otp",
                        }
                    ]
                },
            },
            "código de aprobación de Yape",
        ),
        (
            "yape",
            "yape",
            400,
            {
                "errors": [
                    {"code": "invalid_otp", "message": "Invalid OTP code for yape payment"}
                ]
            },
            "código de aprobación de Yape",
        ),
    ]

    idx = {"n": 0}
    brevo_calls: List[Any] = []

    async def fake_rejected_post(self, url, *args, headers=None, json=None, **kwargs):
        url_str = str(url)
        if url_str == BREVO_SMTP_EMAIL_URL:
            brevo_calls.append(json)
            return httpx.Response(201, json={"messageId": "<err>"})
        if not url_str.startswith("https://api.mercadopago.com/"):
            return await _ORIG_ASYNC_POST(self, url, *args, headers=headers, json=json, **kwargs)
        _, _, http_code, payload_json, _ = scenarios[idx["n"]]
        return httpx.Response(http_code, json=payload_json)

    with patch.object(httpx.AsyncClient, "post", new=fake_rejected_post):
        for i, (pm, pm_id, _, _, expected_es_phrase) in enumerate(scenarios):
            idx["n"] = i
            res = await client.post(
                "/api/v1/payments/checkout",
                headers={"Authorization": f"Bearer {jwt_tok}"},
                json={
                    "token": f"tok_rejected_attempt_{i}_abcdef",
                    "payment_method": pm,
                    "payment_method_id": pm_id,
                    "installments": 1,
                    **(
                        {"card_last4": "4242", "card_exp_month": 12, "card_exp_year": 2029}
                        if pm == "card"
                        else {}
                    ),
                    "idempotency_key": str(uuid.uuid4()),
                },
            )
            assert res.status_code == 200, res.text
            body = res.json()
            assert body["status"] == "rejected"
            assert body["plan"] == "free"
            assert body["has_active_pro"] is False
            assert body["auto_renew"] is False
            assert body["saved_card"] is None
            assert body["expires_at"] is None
            assert expected_es_phrase.lower() in body["message"].lower()

    assert len(brevo_calls) == 0

    async with SessionMaker() as s:
        sub = (
            await s.execute(select(Subscription).where(Subscription.user_id == user_id))
        ).scalar_one()
        assert sub.plan == "free"
        assert sub.expires_at is None
        assert sub.auto_renew is False
        assert sub.saved_card_last4 is None
        txs = list(
            (await s.execute(select(PaymentTransaction).where(PaymentTransaction.user_id == user_id)))
            .scalars()
            .all()
        )
        assert len(txs) == len(scenarios)
        assert all(tx.status == "rejected" for tx in txs)


@pytest.mark.asyncio
async def test_pci_guards_reject_forbidden_fields_raw_pan_and_client_amount(payments_test_env):
    client, _, _ = payments_test_env
    jwt_tok, _ = await _register_user(
        client, full_name="PCI Guard", email="pciguard@finprice.pe"
    )

    called = {"count": 0}

    async def fail_if_called(self, url, *args, **kwargs):
        if not str(url).startswith("https://api.mercadopago.com/"):
            return await _ORIG_ASYNC_POST(self, url, *args, **kwargs)
        called["count"] += 1
        raise AssertionError("No debe llamarse a Mercado Pago ante payloads PCI inválidos.")

    base_payload = {
        "token": "tok_valid_pci_12345678",
        "payment_method": "card",
        "payment_method_id": "visa",
        "installments": 1,
        "idempotency_key": str(uuid.uuid4()),
    }

    bad_payloads = [
        {**base_payload, "amount": 1.00},
        {**base_payload, "total_amount": "0.50"},
        {**base_payload, "card_number": "4111111111111111"},
        {**base_payload, "cvv": "123"},
        {**base_payload, "otp": "123456"},
        {**base_payload, "token": "4111111111111111"},  # PAN crudo en campo token
        {**base_payload, "card_last4": "4111111111111111"},  # PAN en card_last4
        {**base_payload, "card_last4": "123"},
        {**base_payload, "card_last4": "abcd"},
        {**base_payload, "card_exp_month": 13},
        {**base_payload, "card_exp_year": 2020},
        {**base_payload, "card_holder": "CARLOS 4111111111111111"},  # PAN en card_holder
        {**base_payload, "payer_doc_type": "DNI", "payer_doc_number": "123"},  # DNI inválido
        {**base_payload, "idempotency_key": "not-a-valid-uuid"},
    ]

    with patch.object(httpx.AsyncClient, "post", new=fail_if_called):
        for payload in bad_payloads:
            res = await client.post(
                "/api/v1/payments/checkout",
                headers={"Authorization": f"Bearer {jwt_tok}"},
                json=payload,
            )
            assert res.status_code == 422, f"Payload aceptado indebidamente: {payload}"

    assert called["count"] == 0


@pytest.mark.asyncio
async def test_checkout_idempotency_prevents_double_charge_on_retry(
    payments_test_env, monkeypatch
):
    client, SessionMaker, _ = payments_test_env
    jwt_tok, user_id = await _register_user(
        client, full_name="Idem User", email="idem@finprice.pe"
    )
    monkeypatch.setattr(settings, "BREVO_API_KEY", "xkeysib-test-idem-key")
    monkeypatch.setattr(settings, "BREVO_SENDER_EMAIL", "no-reply@finprice.pe")

    mp_calls = {"count": 0}
    brevo_calls = {"count": 0}

    async def fake_mp_post(self, url, *args, headers=None, json=None, **kwargs):
        url_str = str(url)
        if url_str == BREVO_SMTP_EMAIL_URL:
            brevo_calls["count"] += 1
            return httpx.Response(201, json={"messageId": "<idem-mail@finprice>"})
        if not url_str.startswith("https://api.mercadopago.com/"):
            return await _ORIG_ASYNC_POST(self, url, *args, headers=headers, json=json, **kwargs)
        mp_calls["count"] += 1
        return httpx.Response(
            201,
            json={
                "id": "PREAPP_IDEMPOTENT_001",
                "status": "authorized",
                "status_detail": "authorized",
                "payment_method_id": "visa",
                "external_reference": (json or {}).get("external_reference"),
                "auto_recurring": {
                    "frequency": 1,
                    "frequency_type": "months",
                    "transaction_amount": 10.0,
                    "currency_id": "PEN",
                },
            },
        )

    idem_key = str(uuid.uuid4())
    req_body = {
        "token": "tok_idem_single_use_001",
        "payment_method": "card",
        "payment_method_id": "visa",
        "installments": 1,
        "card_last4": "1111",
        "card_exp_month": 10,
        "card_exp_year": 2028,
        "card_holder": "IDEM USER",
        "idempotency_key": idem_key,
    }

    with patch.object(httpx.AsyncClient, "post", new=fake_mp_post):
        first = await client.post(
            "/api/v1/payments/checkout",
            headers={"Authorization": f"Bearer {jwt_tok}"},
            json=req_body,
        )
        assert first.status_code == 200
        first_data = first.json()
        assert first_data["status"] == "approved"
        assert first_data["idempotent_replay"] is False
        assert first_data["preapproval_id"] == "PREAPP_IDEMPOTENT_001"
        assert first_data["auto_renew"] is True
        assert mp_calls["count"] == 1
        assert brevo_calls["count"] == 1

        # Reintento con exactamente el mismo idempotency_key -> NO llama a MP, NO suma 30 días extra, NO reenvía correo
        retry = await client.post(
            "/api/v1/payments/checkout",
            headers={"Authorization": f"Bearer {jwt_tok}"},
            json=req_body,
        )
        assert retry.status_code == 200
        retry_data = retry.json()
        assert retry_data["status"] == "approved"
        assert retry_data["idempotent_replay"] is True
        assert retry_data["preapproval_id"] == "PREAPP_IDEMPOTENT_001"
        assert retry_data["expires_at"] == first_data["expires_at"]
        assert retry_data["auto_renew"] is True
        assert mp_calls["count"] == 1
        assert brevo_calls["count"] == 1

    async with SessionMaker() as s:
        txs = list(
            (await s.execute(select(PaymentTransaction).where(PaymentTransaction.user_id == user_id)))
            .scalars()
            .all()
        )
        assert len(txs) == 1


@pytest.mark.asyncio
async def test_checkout_strict_rate_limit_user_and_ip_returns_429(payments_test_env):
    client, _, _ = payments_test_env
    tok_u1, _ = await _register_user(client, full_name="RL One", email="rl1@finprice.pe")
    tok_u2, _ = await _register_user(client, full_name="RL Two", email="rl2@finprice.pe")
    tok_u3, _ = await _register_user(client, full_name="RL Three", email="rl3@finprice.pe")
    tok_u4, _ = await _register_user(client, full_name="RL Four", email="rl4@finprice.pe")

    mp_calls = {"count": 0}

    async def fake_declined_post(self, url, *args, headers=None, json=None, **kwargs):
        if not str(url).startswith("https://api.mercadopago.com/"):
            return await _ORIG_ASYNC_POST(self, url, *args, headers=headers, json=json, **kwargs)
        mp_calls["count"] += 1
        return httpx.Response(
            201,
            json={
                "id": f"ORD_RL_{mp_calls['count']}",
                "status": "failed",
                "status_detail": "cc_rejected_other_reason",
                "transactions": {"payments": [{"status": "rejected", "status_detail": "cc_rejected_other_reason"}]},
            },
        )

    with patch.object(httpx.AsyncClient, "post", new=fake_declined_post):
        # 5 intentos por usuario en 10 min -> 6to intento da 429
        for i in range(5):
            r = await client.post(
                "/api/v1/payments/checkout",
                headers={"Authorization": f"Bearer {tok_u1}", "X-Forwarded-For": "203.0.113.10"},
                json={
                    "token": f"tok_rl_u1_{i}_abcdef",
                    "payment_method": "yape",
                    "payment_method_id": "yape",
                    "idempotency_key": str(uuid.uuid4()),
                },
            )
            assert r.status_code == 200

        blocked_user = await client.post(
            "/api/v1/payments/checkout",
            headers={"Authorization": f"Bearer {tok_u1}", "X-Forwarded-For": "203.0.113.10"},
            json={
                "token": "tok_rl_u1_6th_blocked",
                "payment_method": "yape",
                "payment_method_id": "yape",
                "idempotency_key": str(uuid.uuid4()),
            },
        )
        assert blocked_user.status_code == 429
        assert "Retry-After" in blocked_user.headers
        assert mp_calls["count"] == 5

        # Completar hasta 15 intentos desde la misma IP entre u2, u3, u4 -> intento 16 por IP da 429
        for tok in (tok_u2, tok_u3, tok_u4):
            for j in range(5):
                if mp_calls["count"] >= 15:
                    blocked_ip = await client.post(
                        "/api/v1/payments/checkout",
                        headers={"Authorization": f"Bearer {tok}", "X-Forwarded-For": "203.0.113.10"},
                        json={
                            "token": f"tok_rl_ip16_{j}_abcdef",
                            "payment_method": "yape",
                            "payment_method_id": "yape",
                            "idempotency_key": str(uuid.uuid4()),
                        },
                    )
                    assert blocked_ip.status_code == 429
                    assert "Retry-After" in blocked_ip.headers
                    return
                ok_ip = await client.post(
                    "/api/v1/payments/checkout",
                    headers={"Authorization": f"Bearer {tok}", "X-Forwarded-For": "203.0.113.10"},
                    json={
                        "token": f"tok_rl_other_{j}_abcdef",
                        "payment_method": "yape",
                        "payment_method_id": "yape",
                        "idempotency_key": str(uuid.uuid4()),
                    },
                )
                assert ok_ip.status_code == 200


@pytest.mark.asyncio
async def test_cancel_subscription_real_mp_preapproval_brevo_and_idempotency(
    payments_test_env, monkeypatch
):
    client, SessionMaker, _ = payments_test_env
    jwt_tok, user_id = await _register_user(
        client, full_name="Valeria Cancel", email="valeria.cancel@finprice.pe"
    )
    monkeypatch.setattr(settings, "BREVO_API_KEY", "xkeysib-test-cancel-key")
    monkeypatch.setattr(settings, "BREVO_SENDER_EMAIL", "no-reply@finprice.pe")

    brevo_emails: List[Dict[str, Any]] = []
    mp_put_calls: List[Dict[str, Any]] = []
    mp_put_mode = {"fail": True}

    async def fake_post(self, url, *args, headers=None, json=None, **kwargs):
        url_str = str(url)
        if url_str == BREVO_SMTP_EMAIL_URL:
            brevo_emails.append({"url": url_str, "json": json})
            return httpx.Response(201, json={"messageId": f"<msg-{len(brevo_emails)}@finprice>"})
        if url_str == "https://api.mercadopago.com/preapproval":
            return httpx.Response(
                201,
                json={
                    "id": "preapp_cancel_999",
                    "status": "authorized",
                    "status_detail": "authorized",
                    "payment_method_id": "visa",
                    "external_reference": (json or {}).get("external_reference"),
                    "auto_recurring": {
                        "frequency": 1,
                        "frequency_type": "months",
                        "transaction_amount": 10.0,
                        "currency_id": "PEN",
                    },
                },
            )
        return await _ORIG_ASYNC_POST(self, url, *args, headers=headers, json=json, **kwargs)

    async def fake_put(self, url, *args, headers=None, json=None, **kwargs):
        url_str = str(url)
        if not url_str.startswith("https://api.mercadopago.com/"):
            return await _ORIG_ASYNC_PUT(self, url, *args, headers=headers, json=json, **kwargs)
        mp_put_calls.append({"url": url_str, "headers": dict(headers or {}), "json": json})
        if mp_put_mode["fail"]:
            return httpx.Response(500, json={"message": "MP upstream failure"})
        return httpx.Response(200, json={"id": "preapp_cancel_999", "status": "cancelled"})

    with patch.object(httpx.AsyncClient, "post", new=fake_post), patch.object(
        httpx.AsyncClient, "put", new=fake_put
    ):
        # 1. Activar suscripción recurrente con tarjeta
        checkout_res = await client.post(
            "/api/v1/payments/checkout",
            headers={"Authorization": f"Bearer {jwt_tok}"},
            json={
                "token": "tok_cancel_flow_123456",
                "payment_method": "card",
                "payment_method_id": "visa",
                "card_last4": "4242",
                "card_exp_month": 11,
                "card_exp_year": 2029,
                "card_holder": "VALERIA CANCEL",
                "idempotency_key": str(uuid.uuid4()),
            },
        )
        assert checkout_res.status_code == 200
        assert checkout_res.json()["auto_renew"] is True
        assert len(brevo_emails) == 1

        # 2. Si MP falla al cancelar -> 502 y BD intacta (sigue active, auto_renew=True)
        fail_cancel = await client.post(
            "/api/v1/subscriptions/cancel",
            headers={"Authorization": f"Bearer {jwt_tok}"},
            json={"reason": "No la necesito este mes"},
        )
        assert fail_cancel.status_code == 502
        assert len(mp_put_calls) == 1
        assert mp_put_calls[0]["url"] == "https://api.mercadopago.com/preapproval/preapp_cancel_999"
        assert mp_put_calls[0]["json"] == {"status": "cancelled"}
        assert len(brevo_emails) == 1

        async with SessionMaker() as s:
            sub_still_active = (
                await s.execute(select(Subscription).where(Subscription.user_id == user_id))
            ).scalar_one()
            assert sub_still_active.status == "active"
            assert sub_still_active.auto_renew is True

        # 3. MP confirma cancelled -> 200, status="cancelled", auto_renew=False, correo Brevo enviado
        mp_put_mode["fail"] = False
        ok_cancel = await client.post(
            "/api/v1/subscriptions/cancel",
            headers={"Authorization": f"Bearer {jwt_tok}"},
            json={"reason": "No la necesito este mes", "comment": "Volveré pronto"},
        )
        assert ok_cancel.status_code == 200, ok_cancel.text
        c_data = ok_cancel.json()
        assert c_data["status"] == "cancelled"
        assert c_data["subscription_status"] == "cancelled"
        assert c_data["plan"] == "pro"
        assert c_data["auto_renew"] is False
        assert c_data["has_active_pro"] is True
        assert c_data["already_cancelled"] is False
        assert len(mp_put_calls) == 2

        assert len(brevo_emails) == 2
        cancel_mail_html = brevo_emails[1]["json"]["htmlContent"]
        assert "no se realizarán más cobros automáticos" in cancel_mail_html.lower()
        assert c_data["expires_at"] is not None

        # 4. /auth/me y /payments/config muestran subscription_status="cancelled" y auto_renew=False
        me_res = await client.get(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {jwt_tok}"},
        )
        assert me_res.status_code == 200
        assert me_res.json()["subscription_status"] == "cancelled"
        assert me_res.json()["auto_renew"] is False
        assert me_res.json()["plan"] == "pro"
        assert me_res.json()["has_active_pro"] is True
        assert me_res.json()["saved_card"]["last4"] == "4242"

        cfg_res = await client.get(
            "/api/v1/payments/config",
            headers={"Authorization": f"Bearer {jwt_tok}"},
        )
        assert cfg_res.status_code == 200
        assert cfg_res.json()["subscription_status"] == "cancelled"
        assert cfg_res.json()["auto_renew"] is False

        # 5. Segunda llamada a /subscriptions/cancel responde limpiamente sin duplicar MP PUT, feedback ni correo
        second_cancel = await client.post(
            "/api/v1/subscriptions/cancel",
            headers={"Authorization": f"Bearer {jwt_tok}"},
            json={"reason": "Intento repetido"},
        )
        assert second_cancel.status_code == 200
        s_data = second_cancel.json()
        assert s_data["status"] == "cancelled"
        assert s_data["subscription_status"] == "cancelled"
        assert s_data["already_cancelled"] is True
        assert len(mp_put_calls) == 2
        assert len(brevo_emails) == 2

    async with SessionMaker() as s:
        fbs = list(
            (await s.execute(select(SubscriptionFeedback).where(SubscriptionFeedback.user_id == user_id)))
            .scalars()
            .all()
        )
        assert len(fbs) == 1


@pytest.mark.asyncio
async def test_delete_saved_card_cancels_preapproval_and_clears_wallet(
    payments_test_env, monkeypatch
):
    client, SessionMaker, _ = payments_test_env
    jwt_tok, user_id = await _register_user(
        client, full_name="Mateo Wallet", email="mateo.wallet@finprice.pe"
    )
    monkeypatch.setattr(settings, "BREVO_API_KEY", "xkeysib-test-delcard-key")
    monkeypatch.setattr(settings, "BREVO_SENDER_EMAIL", "no-reply@finprice.pe")

    brevo_emails: List[Dict[str, Any]] = []
    mp_put_calls: List[Dict[str, Any]] = []
    mp_put_mode = {"fail": True}

    async def fake_post(self, url, *args, headers=None, json=None, **kwargs):
        url_str = str(url)
        if url_str == BREVO_SMTP_EMAIL_URL:
            brevo_emails.append({"url": url_str, "json": json})
            return httpx.Response(201, json={"messageId": f"<msg-{len(brevo_emails)}@finprice>"})
        if url_str == "https://api.mercadopago.com/preapproval":
            return httpx.Response(
                201,
                json={
                    "id": "preapp_wallet_777",
                    "status": "authorized",
                    "status_detail": "authorized",
                    "payment_method_id": "master",
                    "external_reference": (json or {}).get("external_reference"),
                    "auto_recurring": {
                        "frequency": 1,
                        "frequency_type": "months",
                        "transaction_amount": 10.0,
                        "currency_id": "PEN",
                    },
                },
            )
        return await _ORIG_ASYNC_POST(self, url, *args, headers=headers, json=json, **kwargs)

    async def fake_put(self, url, *args, headers=None, json=None, **kwargs):
        url_str = str(url)
        if not url_str.startswith("https://api.mercadopago.com/"):
            return await _ORIG_ASYNC_PUT(self, url, *args, headers=headers, json=json, **kwargs)
        mp_put_calls.append({"url": url_str, "json": json})
        if mp_put_mode["fail"]:
            return httpx.Response(502, json={"message": "MP unreachable"})
        return httpx.Response(200, json={"id": "preapp_wallet_777", "status": "cancelled"})

    # Sin JWT -> 401
    assert (await client.delete("/api/v1/payments/saved-card")).status_code == 401

    with patch.object(httpx.AsyncClient, "post", new=fake_post), patch.object(
        httpx.AsyncClient, "put", new=fake_put
    ):
        co = await client.post(
            "/api/v1/payments/checkout",
            headers={"Authorization": f"Bearer {jwt_tok}"},
            json={
                "token": "tok_wallet_master_123456",
                "payment_method": "card",
                "payment_method_id": "master",
                "card_last4": "5588",
                "card_exp_month": 5,
                "card_exp_year": 2031,
                "card_holder": "MATEO WALLET",
                "idempotency_key": str(uuid.uuid4()),
            },
        )
        assert co.status_code == 200
        assert co.json()["saved_card"]["last4"] == "5588"
        assert len(brevo_emails) == 1

        # 1. Si falla MP al cancelar recurrencia -> 502 y la tarjeta NO se borra ni se cancela
        del_fail = await client.delete(
            "/api/v1/payments/saved-card",
            headers={"Authorization": f"Bearer {jwt_tok}"},
        )
        assert del_fail.status_code == 502
        assert len(mp_put_calls) == 1
        assert mp_put_calls[0]["url"] == "https://api.mercadopago.com/preapproval/preapp_wallet_777"
        assert mp_put_calls[0]["json"] == {"status": "cancelled"}

        async with SessionMaker() as s:
            sub_before = (
                await s.execute(select(Subscription).where(Subscription.user_id == user_id))
            ).scalar_one()
            assert sub_before.saved_card_last4 == "5588"
            assert sub_before.auto_renew is True
            assert sub_before.status == "active"

        # 2. MP confirma cancelled -> corta recurrencia, marca cancelled, borra saved_card_* y envía correo Brevo
        mp_put_mode["fail"] = False
        del_ok = await client.delete(
            "/api/v1/payments/saved-card",
            headers={"Authorization": f"Bearer {jwt_tok}"},
        )
        assert del_ok.status_code == 200, del_ok.text
        d_body = del_ok.json()
        assert d_body["deleted"] is True
        assert d_body["subscription_cancelled"] is True
        assert d_body["plan"] == "pro"
        assert d_body["subscription_status"] == "cancelled"
        assert d_body["has_active_pro"] is True
        assert d_body["auto_renew"] is False
        assert d_body["saved_card"] is None
        assert len(mp_put_calls) == 2
        assert len(brevo_emails) == 2
        assert "no se realizarán más cobros automáticos" in brevo_emails[1]["json"]["htmlContent"].lower()

        # 3. /auth/me y /payments/config ya muestran saved_card=null y subscription_status="cancelled"
        me_res = await client.get(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {jwt_tok}"},
        )
        assert me_res.status_code == 200
        assert me_res.json()["saved_card"] is None
        assert me_res.json()["subscription_status"] == "cancelled"
        assert me_res.json()["auto_renew"] is False

        cfg_res = await client.get(
            "/api/v1/payments/config",
            headers={"Authorization": f"Bearer {jwt_tok}"},
        )
        assert cfg_res.status_code == 200
        assert cfg_res.json()["saved_card"] is None
        assert cfg_res.json()["subscription_status"] == "cancelled"
        assert cfg_res.json()["auto_renew"] is False

    async with SessionMaker() as s:
        sub_after = (
            await s.execute(select(Subscription).where(Subscription.user_id == user_id))
        ).scalar_one()
        assert sub_after.status == "cancelled"
        assert sub_after.auto_renew is False
        assert sub_after.saved_card_brand is None
        assert sub_after.saved_card_last4 is None
        assert sub_after.saved_card_exp_month is None
        assert sub_after.saved_card_exp_year is None
        assert sub_after.saved_card_holder is None


@pytest.mark.asyncio
async def test_webhook_hmac_verification_authoritative_get_and_idempotency(
    payments_test_env, monkeypatch
):
    client, SessionMaker, _ = payments_test_env
    _, user_id = await _register_user(
        client, full_name="Webhook User", email="webhook@finprice.pe"
    )
    monkeypatch.setattr(settings, "BREVO_API_KEY", "xkeysib-test-whk-key")
    monkeypatch.setattr(settings, "BREVO_SENDER_EMAIL", "no-reply@finprice.pe")

    order_id = "ORD01WHKABC12345"
    ext_ref = f"finprice_pro_{user_id}_{uuid.uuid4().hex[:12]}"
    secret = settings.MERCADOPAGO_WEBHOOK_SECRET
    ts_str = str(int(time.time()))
    req_id = "req-mp-webhook-001"
    valid_sig = _build_mp_webhook_signature(
        secret=secret,
        data_id=order_id,
        request_id=req_id,
        ts=ts_str,
        lowercase_id=True,
    )

    mp_get_calls: List[Dict[str, Any]] = []
    brevo_emails: List[Dict[str, Any]] = []
    mp_order_state = {"status": "failed", "status_detail": "cc_rejected_other_reason"}

    async def fake_mp_get(self, url, *args, headers=None, **kwargs):
        if not str(url).startswith("https://api.mercadopago.com/"):
            return await _ORIG_ASYNC_GET(self, url, *args, headers=headers, **kwargs)
        mp_get_calls.append({"url": url, "headers": dict(headers or {})})
        return httpx.Response(
            200,
            json={
                "id": order_id,
                "status": mp_order_state["status"],
                "status_detail": mp_order_state["status_detail"],
                "total_amount": "10.00",
                "currency": "PEN",
                "external_reference": ext_ref,
                "transactions": {
                    "payments": [
                        {
                            "id": "PAY01WHK999",
                            "amount": "10.00",
                            "status": mp_order_state["status"],
                            "status_detail": mp_order_state["status_detail"],
                            "payment_method": {"id": "yape", "type": "debit_card"},
                        }
                    ]
                },
            },
        )

    async def fake_brevo_post(self, url, *args, headers=None, json=None, **kwargs):
        if str(url) == BREVO_SMTP_EMAIL_URL:
            brevo_emails.append(json)
            return httpx.Response(201, json={"messageId": "<whk-order@finprice>"})
        return await _ORIG_ASYNC_POST(self, url, *args, headers=headers, json=json, **kwargs)

    with patch.object(httpx.AsyncClient, "get", new=fake_mp_get), patch.object(
        httpx.AsyncClient, "post", new=fake_brevo_post
    ):
        # 1) Sin firma HMAC -> 401 y sin llamada a MP
        no_sig = await client.post(
            f"/api/v1/webhooks/mercadopago?data.id={order_id}&type=order",
            json={"type": "order", "data": {"id": order_id}},
        )
        assert no_sig.status_code == 401
        assert len(mp_get_calls) == 0

        # 2) Firma HMAC inválida -> 401 y sin llamada a MP
        bad_sig = await client.post(
            f"/api/v1/webhooks/mercadopago?data.id={order_id}&type=order",
            headers={
                "x-signature": f"ts={ts_str},v1={'0' * 64}",
                "x-request-id": req_id,
            },
            json={"type": "order", "data": {"id": order_id}},
        )
        assert bad_sig.status_code == 401
        assert len(mp_get_calls) == 0

        # 3) Firma válida, body falsificado dice "approved", pero GET /v1/orders/{id} real dice "failed" -> NO activa Pro
        forged_body_res = await client.post(
            f"/api/v1/webhooks/mercadopago?data.id={order_id}&type=order",
            headers={"x-signature": valid_sig, "x-request-id": req_id},
            json={"type": "order", "status": "processed", "data": {"id": order_id}},
        )
        assert forged_body_res.status_code == 200
        assert forged_body_res.json()["processed"] is True
        assert forged_body_res.json()["status"] == "rejected"
        assert forged_body_res.json()["subscription_updated"] is False
        assert len(mp_get_calls) == 1
        assert mp_get_calls[0]["url"] == f"https://api.mercadopago.com/v1/orders/{order_id}"
        assert mp_get_calls[0]["headers"]["Authorization"] == f"Bearer {settings.MERCADOPAGO_ACCESS_TOKEN}"
        assert len(brevo_emails) == 0

        async with SessionMaker() as s:
            sub = (
                await s.execute(select(Subscription).where(Subscription.user_id == user_id))
            ).scalar_one()
            assert sub.plan == "free"
            assert sub.expires_at is None

        # 4) Ahora MP GET real devuelve processed/accredited -> activa Pro +30 días y envía correo Brevo
        mp_order_state["status"] = "processed"
        mp_order_state["status_detail"] = "accredited"
        approved_wh = await client.post(
            f"/api/v1/webhooks/mercadopago?data.id={order_id}&type=order",
            headers={"x-signature": valid_sig, "x-request-id": req_id},
            json={"type": "order", "status": "rejected", "data": {"id": order_id}},
        )
        assert approved_wh.status_code == 200
        wh_data = approved_wh.json()
        assert wh_data["processed"] is True
        assert wh_data["status"] == "approved"
        assert wh_data["subscription_updated"] is True
        assert wh_data["already_processed"] is False
        assert len(brevo_emails) == 1

        async with SessionMaker() as s:
            sub_pro = (
                await s.execute(select(Subscription).where(Subscription.user_id == user_id))
            ).scalar_one()
            assert sub_pro.plan == "pro"
            assert sub_pro.status == "active"
            first_expires_at = sub_pro.expires_at
            assert first_expires_at is not None

        # 5) Replay idempotente del webhook -> NO vuelve a extender expires_at ni reenvía correo
        replay_wh = await client.post(
            f"/api/v1/webhooks/mercadopago?data.id={order_id}&type=order",
            headers={"x-signature": valid_sig, "x-request-id": req_id},
            json={"type": "order", "data": {"id": order_id}},
        )
        assert replay_wh.status_code == 200
        assert replay_wh.json()["already_processed"] is True
        assert replay_wh.json()["subscription_updated"] is False
        assert len(brevo_emails) == 1

        async with SessionMaker() as s:
            sub_after = (
                await s.execute(select(Subscription).where(Subscription.user_id == user_id))
            ).scalar_one()
            assert sub_after.expires_at == first_expires_at

        # 6) Evento de otro topic (ej. payment) se ignora limpiamente sin consultar /v1/orders
        ignored_sig = _build_mp_webhook_signature(
            secret=secret,
            data_id="999888777",
            request_id="req-other-01",
            ts=ts_str,
        )
        calls_before_ignore = len(mp_get_calls)
        ignored_res = await client.post(
            "/api/v1/webhooks/mercadopago?data.id=999888777&type=payment",
            headers={"x-signature": ignored_sig, "x-request-id": "req-other-01"},
            json={"type": "payment", "data": {"id": "999888777"}},
        )
        assert ignored_res.status_code == 200
        assert ignored_res.json()["processed"] is False
        assert ignored_res.json()["reason"] == "ignored_event_type"
        assert len(mp_get_calls) == calls_before_ignore


@pytest.mark.asyncio
async def test_webhook_preapproval_and_authorized_payment_renewals(
    payments_test_env, monkeypatch
):
    client, SessionMaker, _ = payments_test_env
    jwt_tok, user_id = await _register_user(
        client, full_name="Renata Renew", email="renata.renew@finprice.pe"
    )
    monkeypatch.setattr(settings, "BREVO_API_KEY", "xkeysib-test-whk-sub-key")
    monkeypatch.setattr(settings, "BREVO_SENDER_EMAIL", "no-reply@finprice.pe")

    preapproval_id = "preapp_sub_whk_100"
    auth_pay_id = "9876543210"
    ext_ref = f"finprice_pro_{user_id}_{uuid.uuid4().hex[:12]}"
    secret = settings.MERCADOPAGO_WEBHOOK_SECRET
    ts_str = str(int(time.time()))

    brevo_emails: List[Dict[str, Any]] = []
    mp_get_calls: List[str] = []

    async def fake_post(self, url, *args, headers=None, json=None, **kwargs):
        url_str = str(url)
        if url_str == BREVO_SMTP_EMAIL_URL:
            brevo_emails.append({"json": json})
            return httpx.Response(201, json={"messageId": f"<whk-sub-{len(brevo_emails)}@finprice>"})
        if url_str == "https://api.mercadopago.com/preapproval":
            return httpx.Response(
                201,
                json={
                    "id": preapproval_id,
                    "status": "authorized",
                    "status_detail": "authorized",
                    "payment_method_id": "visa",
                    "external_reference": ext_ref,
                    "auto_recurring": {
                        "frequency": 1,
                        "frequency_type": "months",
                        "transaction_amount": 10.0,
                        "currency_id": "PEN",
                    },
                },
            )
        return await _ORIG_ASYNC_POST(self, url, *args, headers=headers, json=json, **kwargs)

    async def fake_get(self, url, *args, headers=None, **kwargs):
        url_str = str(url)
        if not url_str.startswith("https://api.mercadopago.com/"):
            return await _ORIG_ASYNC_GET(self, url, *args, headers=headers, **kwargs)
        mp_get_calls.append(url_str)
        if url_str == f"https://api.mercadopago.com/authorized_payments/{auth_pay_id}":
            return httpx.Response(
                200,
                json={
                    "id": auth_pay_id,
                    "preapproval_id": preapproval_id,
                    "external_reference": ext_ref,
                    "status": "processed",
                    "payment": {
                        "id": "PAY_RENEW_100",
                        "status": "approved",
                        "status_detail": "accredited",
                        "transaction_amount": 10.0,
                        "currency_id": "PEN",
                        "payment_method_id": "visa",
                        "payment_type_id": "credit_card",
                    },
                },
            )
        if url_str == f"https://api.mercadopago.com/preapproval/{preapproval_id}":
            return httpx.Response(
                200,
                json={
                    "id": preapproval_id,
                    "status": "cancelled",
                    "external_reference": ext_ref,
                    "auto_recurring": {
                        "frequency": 1,
                        "frequency_type": "months",
                        "transaction_amount": 10.0,
                        "currency_id": "PEN",
                    },
                },
            )
        return httpx.Response(404, json={"message": "not found"})

    with patch.object(httpx.AsyncClient, "post", new=fake_post), patch.object(
        httpx.AsyncClient, "get", new=fake_get
    ):
        # 1. Checkout inicial con tarjeta
        co = await client.post(
            "/api/v1/payments/checkout",
            headers={"Authorization": f"Bearer {jwt_tok}"},
            json={
                "token": "tok_renew_init_123456",
                "payment_method": "card",
                "payment_method_id": "visa",
                "card_last4": "4242",
                "card_exp_month": 12,
                "card_exp_year": 2030,
                "card_holder": "RENATA RENEW",
                "idempotency_key": str(uuid.uuid4()),
            },
        )
        assert co.status_code == 200
        initial_exp = datetime.fromisoformat(co.json()["expires_at"])
        assert len(brevo_emails) == 1

        # 2. Webhook subscription_authorized_payment (renovación mensual) -> extiende +30 días y envía correo renovación
        sig_renew = _build_mp_webhook_signature(
            secret=secret,
            data_id=auth_pay_id,
            request_id="req-renew-1",
            ts=ts_str,
        )
        wh_renew = await client.post(
            f"/api/v1/webhooks/mercadopago?data.id={auth_pay_id}&type=subscription_authorized_payment",
            headers={"x-signature": sig_renew, "x-request-id": "req-renew-1"},
            json={"type": "subscription_authorized_payment", "data": {"id": auth_pay_id}},
        )
        assert wh_renew.status_code == 200, wh_renew.text
        assert wh_renew.json()["processed"] is True
        assert wh_renew.json()["status"] == "approved"
        assert wh_renew.json()["subscription_updated"] is True
        assert wh_renew.json()["already_processed"] is False
        assert f"https://api.mercadopago.com/authorized_payments/{auth_pay_id}" in mp_get_calls

        async with SessionMaker() as s:
            sub_renewed = (
                await s.execute(select(Subscription).where(Subscription.user_id == user_id))
            ).scalar_one()
            assert sub_renewed.expires_at == initial_exp + timedelta(days=PRO_PLAN_DURATION_DAYS)
            assert sub_renewed.auto_renew is True

        assert len(brevo_emails) == 2
        assert "renovado" in brevo_emails[1]["json"]["subject"].lower()
        assert "PAY_RENEW_100" in brevo_emails[1]["json"]["htmlContent"]

        # Replay idempotente del mismo authorized_payment -> no vuelve a extender +30 días ni reenvía correo
        wh_renew_replay = await client.post(
            f"/api/v1/webhooks/mercadopago?data.id={auth_pay_id}&type=subscription_authorized_payment",
            headers={"x-signature": sig_renew, "x-request-id": "req-renew-1"},
            json={"type": "subscription_authorized_payment", "data": {"id": auth_pay_id}},
        )
        assert wh_renew_replay.status_code == 200
        assert wh_renew_replay.json()["already_processed"] is True
        assert wh_renew_replay.json()["subscription_updated"] is False
        assert len(brevo_emails) == 2

        # 3. Webhook subscription_preapproval (cancelación hecha desde Mercado Pago) -> sincroniza cancelled + correo Brevo
        sig_preapp = _build_mp_webhook_signature(
            secret=secret,
            data_id=preapproval_id,
            request_id="req-preapp-cancel-1",
            ts=ts_str,
        )
        wh_cancel = await client.post(
            f"/api/v1/webhooks/mercadopago?data.id={preapproval_id}&type=subscription_preapproval",
            headers={"x-signature": sig_preapp, "x-request-id": "req-preapp-cancel-1"},
            json={"type": "subscription_preapproval", "data": {"id": preapproval_id}},
        )
        assert wh_cancel.status_code == 200, wh_cancel.text
        assert wh_cancel.json()["processed"] is True
        assert wh_cancel.json()["status"] == "cancelled"
        assert wh_cancel.json()["subscription_updated"] is True
        assert wh_cancel.json()["already_processed"] is False

        assert len(brevo_emails) == 3
        assert "no se realizarán más cobros automáticos" in brevo_emails[2]["json"]["htmlContent"].lower()

        me_after = await client.get(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {jwt_tok}"},
        )
        assert me_after.status_code == 200
        assert me_after.json()["subscription_status"] == "cancelled"
        assert me_after.json()["auto_renew"] is False
        assert me_after.json()["has_active_pro"] is True

        # Replay idempotente del webhook subscription_preapproval -> sin correo duplicado
        wh_cancel_replay = await client.post(
            f"/api/v1/webhooks/mercadopago?data.id={preapproval_id}&type=subscription_preapproval",
            headers={"x-signature": sig_preapp, "x-request-id": "req-preapp-cancel-1"},
            json={"type": "subscription_preapproval", "data": {"id": preapproval_id}},
        )
        assert wh_cancel_replay.status_code == 200
        assert wh_cancel_replay.json()["already_processed"] is True
        assert wh_cancel_replay.json()["subscription_updated"] is False
        assert len(brevo_emails) == 3


@pytest.mark.asyncio
async def test_checkout_card_sandbox_fallback_preapproval_to_orders_and_strict_prod(
    payments_test_env, monkeypatch, caplog
):
    client, SessionMaker, _ = payments_test_env
    sb_tok, sb_uid = await _register_user(
        client, full_name="Sandbox Fallback", email="sandbox.fb@finprice.pe"
    )
    prod_tok, prod_uid = await _register_user(
        client, full_name="Prod Strict", email="prod.strict@finprice.pe"
    )

    monkeypatch.setattr(settings, "BREVO_API_KEY", "xkeysib-test-sb-fallback")
    monkeypatch.setattr(settings, "BREVO_SENDER_EMAIL", "no-reply@finprice.pe")
    monkeypatch.setattr(settings, "MERCADOPAGO_PUBLIC_KEY", "APP_USR-pub-sandbox-999")
    monkeypatch.setattr(settings, "MERCADOPAGO_ACCESS_TOKEN", "APP_USR-priv-sandbox-999")
    monkeypatch.setattr(settings, "MERCADOPAGO_SANDBOX", True)

    captured_mp: List[Dict[str, Any]] = []
    captured_brevo: List[Dict[str, Any]] = []
    secret_tok_sb = "tok_sandbox_fallback_12345"
    secret_dni_sb = "44556677"

    async def fake_post(self, url, *args, headers=None, json=None, **kwargs):
        url_str = str(url)
        if url_str == BREVO_SMTP_EMAIL_URL:
            captured_brevo.append({"url": url_str, "json": json})
            return httpx.Response(201, json={"messageId": f"<sb-fb-{len(captured_brevo)}@finprice>"})
        if not url_str.startswith("https://api.mercadopago.com/"):
            return await _ORIG_ASYNC_POST(self, url, *args, headers=headers, json=json, **kwargs)

        captured_mp.append({"url": url_str, "headers": dict(headers or {}), "json": json})
        if url_str == "https://api.mercadopago.com/preapproval":
            return httpx.Response(
                400,
                json={
                    "error": "bad_request",
                    "message": (
                        "Both payer and collector must be real or test users "
                        f"ref={secret_tok_sb} dni={secret_dni_sb} "
                        f"Bearer {settings.MERCADOPAGO_ACCESS_TOKEN}"
                    ),
                },
            )
        if url_str == "https://api.mercadopago.com/v1/orders":
            return httpx.Response(
                201,
                json={
                    "id": "ORD_SANDBOX_FALLBACK_01",
                    "status": "processed",
                    "status_detail": "accredited",
                    "total_amount": "10.00",
                    "currency": "PEN",
                    "external_reference": (json or {}).get("external_reference"),
                    "transactions": {
                        "payments": [
                            {
                                "id": "PAY_SANDBOX_FALLBACK_01",
                                "amount": "10.00",
                                "status": "processed",
                                "status_detail": "accredited",
                                "payment_method": {"id": "visa", "type": "credit_card"},
                            }
                        ]
                    },
                },
            )
        raise AssertionError(f"URL inesperada: {url_str}")

    idem_sb = str(uuid.uuid4())
    sb_payload = {
        "token": secret_tok_sb,
        "payment_method": "card",
        "payment_method_id": "visa",
        "installments": 1,
        "payer_doc_type": "DNI",
        "payer_doc_number": secret_dni_sb,
        "card_last4": "4242",
        "card_exp_month": 12,
        "card_exp_year": 2029,
        "card_holder": "SANDBOX USER",
        "idempotency_key": idem_sb,
    }

    # Parte A: En Sandbox (APP_USR- + MERCADOPAGO_SANDBOX=True), /preapproval 400 -> fallback /v1/orders
    with caplog.at_level("WARNING"), patch.object(httpx.AsyncClient, "post", new=fake_post):
        before = datetime.now(timezone.utc).replace(tzinfo=None)
        res_sb = await client.post(
            "/api/v1/payments/checkout",
            headers={"Authorization": f"Bearer {sb_tok}"},
            json=sb_payload,
        )
        after = datetime.now(timezone.utc).replace(tzinfo=None)

        assert res_sb.status_code == 200, res_sb.text
        data_sb = res_sb.json()
        assert data_sb["status"] == "approved"
        assert data_sb["order_id"] == "ORD_SANDBOX_FALLBACK_01"
        assert data_sb["payment_id"] == "PAY_SANDBOX_FALLBACK_01"
        assert data_sb["preapproval_id"] is None
        assert data_sb["plan"] == "pro"
        assert data_sb["subscription_status"] == "active"
        assert data_sb["has_active_pro"] is True
        assert data_sb["auto_renew"] is False
        assert data_sb["saved_card"] == {
            "brand": "visa",
            "last4": "4242",
            "exp_month": 12,
            "exp_year": 2029,
            "holder": "SANDBOX USER",
        }

        assert len(captured_mp) == 2
        assert captured_mp[0]["url"] == "https://api.mercadopago.com/preapproval"
        assert captured_mp[1]["url"] == "https://api.mercadopago.com/v1/orders"
        orders_json = captured_mp[1]["json"]
        assert orders_json["total_amount"] == "10.00"
        assert orders_json["processing_mode"] == "automatic"
        assert orders_json["transactions"]["payments"][0]["payment_method"]["token"] == secret_tok_sb

        assert len(captured_brevo) == 1
        assert "10.00" in captured_brevo[0]["json"]["htmlContent"]
        assert "4242" in captured_brevo[0]["json"]["htmlContent"]

        # Reintento idempotente no vuelve a llamar MP ni Brevo y conserva order_id
        retry_sb = await client.post(
            "/api/v1/payments/checkout",
            headers={"Authorization": f"Bearer {sb_tok}"},
            json=sb_payload,
        )
        assert retry_sb.status_code == 200
        retry_data = retry_sb.json()
        assert retry_data["idempotent_replay"] is True
        assert retry_data["order_id"] == "ORD_SANDBOX_FALLBACK_01"
        assert retry_data["preapproval_id"] is None
        assert len(captured_mp) == 2
        assert len(captured_brevo) == 1

    # Verificar log diagnóstico sanitizado en WARNING
    mp_warn_records = [
        rec for rec in caplog.records if getattr(rec, "mp_endpoint", None) == "/preapproval"
    ]
    assert len(mp_warn_records) >= 1
    first_warn = mp_warn_records[0]
    assert first_warn.mp_http_status == 400
    assert first_warn.mp_error_code == "bad_request"
    assert len(first_warn.mp_error_message) <= 200
    assert "Both payer and collector" in first_warn.mp_error_message

    full_logs = caplog.text + "\n" + "\n".join(rec.getMessage() for rec in caplog.records)
    for sensitive in (secret_tok_sb, secret_dni_sb, settings.MERCADOPAGO_ACCESS_TOKEN):
        assert sensitive not in full_logs

    async with SessionMaker() as s:
        sub_sb = (
            await s.execute(select(Subscription).where(Subscription.user_id == sb_uid))
        ).scalar_one()
        assert sub_sb.plan == "pro"
        assert sub_sb.status == "active"
        assert sub_sb.saved_card_last4 == "4242"
        assert before + timedelta(days=PRO_PLAN_DURATION_DAYS) - timedelta(seconds=5) <= sub_sb.expires_at
        assert sub_sb.expires_at <= after + timedelta(days=PRO_PLAN_DURATION_DAYS) + timedelta(seconds=5)

        tx_sb = (
            await s.execute(select(PaymentTransaction).where(PaymentTransaction.user_id == sb_uid))
        ).scalar_one()
        assert tx_sb.amount_pen == 10.0
        assert tx_sb.status == "approved"
        assert tx_sb.external_id == "ORD_SANDBOX_FALLBACK_01"

    # Parte B: En Producción (MERCADOPAGO_SANDBOX=False con APP_USR-), NO debe hacer fallback a /v1/orders
    monkeypatch.setattr(settings, "MERCADOPAGO_SANDBOX", False)
    captured_mp.clear()
    captured_brevo.clear()

    with patch.object(httpx.AsyncClient, "post", new=fake_post):
        res_prod = await client.post(
            "/api/v1/payments/checkout",
            headers={"Authorization": f"Bearer {prod_tok}"},
            json={
                "token": "tok_prod_strict_12345",
                "payment_method": "card",
                "payment_method_id": "visa",
                "installments": 1,
                "card_last4": "4242",
                "card_exp_month": 12,
                "card_exp_year": 2029,
                "card_holder": "PROD STRICT",
                "idempotency_key": str(uuid.uuid4()),
            },
        )
        assert res_prod.status_code == 200, res_prod.text
        data_prod = res_prod.json()
        assert data_prod["status"] == "rejected"
        assert data_prod["plan"] == "free"
        assert data_prod["has_active_pro"] is False
        assert data_prod["saved_card"] is None
        assert len(captured_mp) == 1
        assert captured_mp[0]["url"] == "https://api.mercadopago.com/preapproval"
        assert len(captured_brevo) == 0

    async with SessionMaker() as s:
        sub_prod = (
            await s.execute(select(Subscription).where(Subscription.user_id == prod_uid))
        ).scalar_one()
        assert sub_prod.plan == "free"
        assert sub_prod.saved_card_last4 is None


@pytest.mark.asyncio
async def test_zero_sensitive_data_in_logs_and_database(payments_test_env, caplog):
    client, SessionMaker, _ = payments_test_env
    jwt_tok, user_id = await _register_user(
        client, full_name="Zero Leak", email="zeroleak@finprice.pe"
    )

    secret_card_token = "tok_ultra_secret_card_token_xyz_123"
    secret_yape_token = "tok_ultra_secret_yape_token_abc_456"
    secret_dni = "45998877"
    mp_access = settings.MERCADOPAGO_ACCESS_TOKEN
    mp_wh_secret = settings.MERCADOPAGO_WEBHOOK_SECRET

    call_idx = {"n": 0}

    async def fake_mp_post(self, url, *args, headers=None, json=None, **kwargs):
        if not str(url).startswith("https://api.mercadopago.com/"):
            return await _ORIG_ASYNC_POST(self, url, *args, headers=headers, json=json, **kwargs)
        call_idx["n"] += 1
        if call_idx["n"] == 1:
            return httpx.Response(
                201,
                json={
                    "id": "PREAPP_ZEROLEAK_1",
                    "status": "authorized",
                    "status_detail": "authorized",
                    "payment_method_id": "visa",
                    "auto_recurring": {
                        "frequency": 1,
                        "frequency_type": "months",
                        "transaction_amount": 10.0,
                        "currency_id": "PEN",
                    },
                },
            )
        if call_idx["n"] == 2:
            return httpx.Response(
                400,
                json={
                    "errors": [
                        {
                            "code": "invalid_otp",
                            "message": f"Invalid OTP for token {secret_yape_token}",
                        }
                    ]
                },
            )
        return httpx.Response(500, json={"message": f"Internal error {mp_access}"})

    with caplog.at_level("DEBUG"), patch.object(httpx.AsyncClient, "post", new=fake_mp_post):
        r1 = await client.post(
            "/api/v1/payments/checkout",
            headers={"Authorization": f"Bearer {jwt_tok}"},
            json={
                "token": secret_card_token,
                "payment_method": "card",
                "payment_method_id": "visa",
                "payer_doc_type": "DNI",
                "payer_doc_number": secret_dni,
                "card_last4": "4242",
                "card_exp_month": 12,
                "card_exp_year": 2029,
                "card_holder": "ZERO LEAK",
                "idempotency_key": str(uuid.uuid4()),
            },
        )
        assert r1.status_code == 200

        r2 = await client.post(
            "/api/v1/payments/checkout",
            headers={"Authorization": f"Bearer {jwt_tok}"},
            json={
                "token": secret_yape_token,
                "payment_method": "yape",
                "payment_method_id": "yape",
                "payer_doc_type": "DNI",
                "payer_doc_number": secret_dni,
                "idempotency_key": str(uuid.uuid4()),
            },
        )
        assert r2.status_code == 200
        assert r2.json()["status"] == "rejected"
        assert secret_yape_token not in r2.text

        r3 = await client.post(
            "/api/v1/payments/checkout",
            headers={"Authorization": f"Bearer {jwt_tok}"},
            json={
                "token": secret_card_token,
                "payment_method": "card",
                "payment_method_id": "visa",
                "idempotency_key": str(uuid.uuid4()),
            },
        )
        assert r3.status_code == 502
        assert mp_access not in r3.text

    full_logs = caplog.text + "\n" + "\n".join(rec.getMessage() for rec in caplog.records)
    for sensitive in (secret_card_token, secret_yape_token, secret_dni, mp_access, mp_wh_secret):
        assert sensitive not in full_logs

    async with SessionMaker() as s:
        sub = (
            await s.execute(select(Subscription).where(Subscription.user_id == user_id))
        ).scalar_one()
        assert sub.saved_card_last4 == "4242"

        txs = list(
            (await s.execute(select(PaymentTransaction).where(PaymentTransaction.user_id == user_id)))
            .scalars()
            .all()
        )
        assert len(txs) == 2
        for tx in txs:
            serialized = json.dumps(
                {
                    "id": tx.id,
                    "external_id": tx.external_id,
                    "external_reference": tx.external_reference,
                    "idempotency_key": tx.idempotency_key,
                    "metadata_json": tx.metadata_json,
                }
            )
            for sensitive in (secret_card_token, secret_yape_token, secret_dni, mp_access, mp_wh_secret):
                assert sensitive not in serialized
