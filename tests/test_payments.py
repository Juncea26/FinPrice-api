"""
Pruebas unitarias e integrales (sobre SQLite temporal aislado) para el flujo PCI-DSS safe
de pago del Plan Pro (S/ 30.00 / 30 días) con Mercado Pago Checkout API (Orders API v1):

1. Auto-migración idempotente de columnas e índices en `payment_transactions`.
2. `GET /api/v1/payments/config` (401 sin JWT, flags sandbox/configured, sin exponer secretos).
3. Cobro aprobado con tarjeta (`card`) y Yape (`yape`) mediante mock de `httpx` contra
   `POST /v1/orders` (verificando headers, monto fijo "30.00", activación y extensión +30 días).
4. Rechazos de tarjeta (`cc_rejected_insufficient_amount`, `cc_rejected_bad_filled_security_code`,
   `cc_rejected_call_for_authorize`) y Yape OTP inválido: no activan Pro y devuelven español claro.
5. Rechazo estricto (422) ante campos PCI prohibidos (tarjeta, CVV, OTP, PAN crudo) o monto cliente.
6. Idempotencia ante reintentos con el mismo `idempotency_key` (no vuelve a cobrar ni duplicar días).
7. Rate limit estricto en `POST /api/v1/payments/checkout` (5/usuario/10m y 15/IP/15m -> HTTP 429).
8. Webhook `POST /api/v1/webhooks/mercadopago` con firma HMAC-SHA256 (`x-signature`), verificación
   autoritativa vía `GET /v1/orders/{id}` e idempotencia sin doble extensión.
9. Garantía zero-leak: ningún token, DNI, access token ni webhook secret aparece en logs o BD.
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

from app.core.config import PRO_PLAN_AMOUNT_PEN, PRO_PLAN_DURATION_DAYS, settings
from app.core.database import Base, _ensure_new_columns, get_read_db, get_write_db
from app.core.rate_limiter import reset_rate_limits
from app.core.security import rate_limiter
from app.models.entities import PaymentTransaction, Subscription
from app.services.catalog_service import catalog_service
from main import app

_ORIG_ASYNC_POST = httpx.AsyncClient.post
_ORIG_ASYNC_GET = httpx.AsyncClient.get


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
async def test_payment_transactions_schema_and_indexes_idempotent(payments_test_env):
    _, _, test_engine = payments_test_env
    async with test_engine.begin() as conn:
        pt_cols = await conn.run_sync(
            lambda c: {col["name"] for col in inspect(c).get_columns("payment_transactions")}
        )
        pt_indexes = await conn.run_sync(
            lambda c: {idx["name"] for idx in inspect(c).get_indexes("payment_transactions")}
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

    # Sandbox configurado
    res_sandbox = await client.get(
        "/api/v1/payments/config",
        headers={"Authorization": f"Bearer {jwt_tok}"},
    )
    assert res_sandbox.status_code == 200
    body_sb = res_sandbox.json()
    assert body_sb == {
        "provider": "mercadopago",
        "public_key": "TEST-11111111-2222-3333-4444-555555555555",
        "plan_pro_price": 30.0,
        "currency": "PEN",
        "duration_days": 30,
        "configured": True,
        "is_sandbox": True,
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
async def test_checkout_card_approved_activates_and_extends_pro_30_days(payments_test_env):
    client, SessionMaker, _ = payments_test_env
    jwt_tok, user_id = await _register_user(
        client, full_name="Carlos Card", email="carlos.card@finprice.pe"
    )

    captured_requests: List[Dict[str, Any]] = []

    async def fake_mp_post(self, url, *args, headers=None, json=None, **kwargs):
        if not str(url).startswith("https://api.mercadopago.com/"):
            return await _ORIG_ASYNC_POST(self, url, *args, headers=headers, json=json, **kwargs)
        captured_requests.append({"url": url, "headers": dict(headers or {}), "json": json})
        idx = len(captured_requests)
        return httpx.Response(
            201,
            json={
                "id": f"ORD01CARDAPPROVED000{idx}",
                "status": "processed",
                "status_detail": "accredited",
                "total_amount": "30.00",
                "currency": "PEN",
                "external_reference": (json or {}).get("external_reference"),
                "transactions": {
                    "payments": [
                        {
                            "id": f"PAY01CARD000{idx}",
                            "amount": "30.00",
                            "status": "processed",
                            "status_detail": "accredited",
                            "payment_method": {"id": "visa", "type": "credit_card"},
                        }
                    ]
                },
            },
        )

    idem_1 = str(uuid.uuid4())
    card_token_1 = "tok_card_single_use_alpha_998877"
    dni_secret = "48291037"

    with patch.object(httpx.AsyncClient, "post", new=fake_mp_post):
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
                "idempotency_key": idem_1,
            },
        )
        after = datetime.now(timezone.utc).replace(tzinfo=None)

        assert res1.status_code == 200, res1.text
        data1 = res1.json()
        assert data1["status"] == "approved"
        assert data1["status_detail"] == "accredited"
        assert data1["order_id"] == "ORD01CARDAPPROVED0001"
        assert data1["payment_id"] == "PAY01CARD0001"
        assert data1["payment_method"] == "card"
        assert data1["payment_method_id"] == "visa"
        assert data1["amount_pen"] == 30.0
        assert data1["currency"] == "PEN"
        assert data1["plan"] == "pro"
        assert data1["has_active_pro"] is True
        assert data1["idempotent_replay"] is False
        assert data1["expires_at"] is not None

        exp1 = datetime.fromisoformat(data1["expires_at"])
        assert before + timedelta(days=PRO_PLAN_DURATION_DAYS) - timedelta(seconds=5) <= exp1
        assert exp1 <= after + timedelta(days=PRO_PLAN_DURATION_DAYS) + timedelta(seconds=5)

        # Verificar payload exacto enviado a Mercado Pago Orders API v1
        assert len(captured_requests) == 1
        req1 = captured_requests[0]
        assert req1["url"] == "https://api.mercadopago.com/v1/orders"
        assert req1["headers"]["Authorization"] == f"Bearer {settings.MERCADOPAGO_ACCESS_TOKEN}"
        assert req1["headers"]["X-Idempotency-Key"] == idem_1
        assert req1["headers"]["Content-Type"] == "application/json"

        mp_body = req1["json"]
        assert mp_body["type"] == "online"
        assert mp_body["processing_mode"] == "automatic"
        assert mp_body["total_amount"] == PRO_PLAN_AMOUNT_PEN
        assert mp_body["external_reference"] == f"finprice_pro_{user_id}_{idem_1[:12]}"
        assert mp_body["payer"] == {
            "email": "carlos.card@finprice.pe",
            "identification": {"type": "DNI", "number": dni_secret},
        }
        assert mp_body["transactions"]["payments"] == [
            {
                "amount": "30.00",
                "payment_method": {
                    "id": "visa",
                    "type": "credit_card",
                    "token": card_token_1,
                    "installments": 1,
                },
            }
        ]

        # /auth/me refleja Plan Pro activo
        me_res = await client.get(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {jwt_tok}"},
        )
        assert me_res.status_code == 200
        assert me_res.json()["plan"] == "pro"
        assert me_res.json()["has_active_pro"] is True
        assert me_res.json()["provider"] == "mercadopago"

        # Segunda compra mientras Pro está vigente: debe extender desde exp1 + 30 días
        idem_2 = str(uuid.uuid4())
        res2 = await client.post(
            "/api/v1/payments/checkout",
            headers={"Authorization": f"Bearer {jwt_tok}"},
            json={
                "token": "tok_card_single_use_beta_112233",
                "payment_method": "card",
                "payment_method_id": "master",
                "installments": 1,
                "idempotency_key": idem_2,
            },
        )
        assert res2.status_code == 200
        exp2 = datetime.fromisoformat(res2.json()["expires_at"])
        assert exp2 == exp1 + timedelta(days=PRO_PLAN_DURATION_DAYS)

    # Verificar que BD nunca guardó token ni DNI
    async with SessionMaker() as s:
        txs = list(
            (await s.execute(select(PaymentTransaction).where(PaymentTransaction.user_id == user_id)))
            .scalars()
            .all()
        )
        assert len(txs) == 2
        for tx in txs:
            assert tx.provider == "mercadopago"
            assert tx.amount_pen == 30.0
            assert tx.amount == 30.0
            assert tx.currency == "PEN"
            assert tx.status == "approved"
            assert card_token_1 not in (tx.metadata_json or "")
            assert dni_secret not in (tx.metadata_json or "")
            assert card_token_1 not in (tx.external_reference or "")
            assert dni_secret not in (tx.external_reference or "")


@pytest.mark.asyncio
async def test_checkout_yape_approved_activates_pro_30_days(payments_test_env):
    client, SessionMaker, _ = payments_test_env
    jwt_tok, user_id = await _register_user(
        client, full_name="Lucia Yape", email="lucia.yape@finprice.pe"
    )

    captured: List[Dict[str, Any]] = []

    async def fake_yape_post(self, url, *args, headers=None, json=None, **kwargs):
        if not str(url).startswith("https://api.mercadopago.com/"):
            return await _ORIG_ASYNC_POST(self, url, *args, headers=headers, json=json, **kwargs)
        captured.append({"url": url, "headers": dict(headers or {}), "json": json})
        return httpx.Response(
            201,
            json={
                "id": "ORD01YAPEAPPROVED999",
                "status": "processed",
                "status_detail": "accredited",
                "total_amount": "30.00",
                "external_reference": (json or {}).get("external_reference"),
                "transactions": {
                    "payments": [
                        {
                            "id": "PAY01YAPE999",
                            "amount": "30.00",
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
    assert body["payment_method"] == "yape"
    assert body["payment_method_id"] == "yape"
    assert body["plan"] == "pro"
    assert body["has_active_pro"] is True
    assert body["expires_at"] is not None

    assert len(captured) == 1
    mp_pm = captured[0]["json"]["transactions"]["payments"][0]["payment_method"]
    assert mp_pm == {
        "id": "yape",
        "type": "debit_card",
        "token": yape_token,
        "installments": 1,
    }

    async with SessionMaker() as s:
        sub = (
            await s.execute(select(Subscription).where(Subscription.user_id == user_id))
        ).scalar_one()
        assert sub.plan == "pro"
        assert sub.status == "active"
        assert sub.provider == "mercadopago"
        assert sub.expires_at is not None


@pytest.mark.asyncio
async def test_checkout_rejections_card_and_yape_otp_do_not_activate_pro(payments_test_env):
    client, SessionMaker, _ = payments_test_env
    jwt_tok, user_id = await _register_user(
        client, full_name="Rechazo User", email="rechazo@finprice.pe"
    )

    scenarios = [
        (
            "card",
            "visa",
            201,
            {
                "id": "ORD_REJ_INSUF",
                "status": "failed",
                "status_detail": "cc_rejected_insufficient_amount",
                "transactions": {
                    "payments": [
                        {
                            "id": "PAY_REJ_1",
                            "amount": "30.00",
                            "status": "rejected",
                            "status_detail": "cc_rejected_insufficient_amount",
                        }
                    ]
                },
            },
            "fondos suficientes",
        ),
        (
            "card",
            "master",
            201,
            {
                "id": "ORD_REJ_CVV",
                "status": "failed",
                "status_detail": "cc_rejected_bad_filled_security_code",
                "transactions": {
                    "payments": [
                        {
                            "id": "PAY_REJ_2",
                            "amount": "30.00",
                            "status": "rejected",
                            "status_detail": "cc_rejected_bad_filled_security_code",
                        }
                    ]
                },
            },
            "código de seguridad (CVV)",
        ),
        (
            "card",
            "visa",
            201,
            {
                "id": "ORD_REJ_AUTH",
                "status": "failed",
                "status_detail": "cc_rejected_call_for_authorize",
                "transactions": {
                    "payments": [
                        {
                            "id": "PAY_REJ_3",
                            "amount": "30.00",
                            "status": "rejected",
                            "status_detail": "cc_rejected_call_for_authorize",
                        }
                    ]
                },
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
                            "amount": "30.00",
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

    async def fake_rejected_post(self, url, *args, headers=None, json=None, **kwargs):
        if not str(url).startswith("https://api.mercadopago.com/"):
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
                    "idempotency_key": str(uuid.uuid4()),
                },
            )
            assert res.status_code == 200, res.text
            body = res.json()
            assert body["status"] == "rejected"
            assert body["plan"] == "free"
            assert body["has_active_pro"] is False
            assert body["expires_at"] is None
            assert expected_es_phrase.lower() in body["message"].lower()

    async with SessionMaker() as s:
        sub = (
            await s.execute(select(Subscription).where(Subscription.user_id == user_id))
        ).scalar_one()
        assert sub.plan == "free"
        assert sub.expires_at is None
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
async def test_checkout_idempotency_prevents_double_charge_on_retry(payments_test_env):
    client, SessionMaker, _ = payments_test_env
    jwt_tok, user_id = await _register_user(
        client, full_name="Idem User", email="idem@finprice.pe"
    )

    mp_calls = {"count": 0}

    async def fake_mp_post(self, url, *args, headers=None, json=None, **kwargs):
        if not str(url).startswith("https://api.mercadopago.com/"):
            return await _ORIG_ASYNC_POST(self, url, *args, headers=headers, json=json, **kwargs)
        mp_calls["count"] += 1
        return httpx.Response(
            201,
            json={
                "id": "ORD_IDEMPOTENT_001",
                "status": "processed",
                "status_detail": "accredited",
                "total_amount": "30.00",
                "external_reference": (json or {}).get("external_reference"),
                "transactions": {
                    "payments": [
                        {
                            "id": "PAY_IDEMPOTENT_001",
                            "amount": "30.00",
                            "status": "processed",
                            "status_detail": "accredited",
                        }
                    ]
                },
            },
        )

    idem_key = str(uuid.uuid4())
    req_body = {
        "token": "tok_idem_single_use_001",
        "payment_method": "card",
        "payment_method_id": "visa",
        "installments": 1,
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
        assert mp_calls["count"] == 1

        # Reintento con exactamente el mismo idempotency_key -> NO llama a MP y NO suma 30 días extra
        retry = await client.post(
            "/api/v1/payments/checkout",
            headers={"Authorization": f"Bearer {jwt_tok}"},
            json=req_body,
        )
        assert retry.status_code == 200
        retry_data = retry.json()
        assert retry_data["status"] == "approved"
        assert retry_data["idempotent_replay"] is True
        assert retry_data["order_id"] == "ORD_IDEMPOTENT_001"
        assert retry_data["expires_at"] == first_data["expires_at"]
        assert mp_calls["count"] == 1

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
                    # El intento 16 desde la misma IP (tok_u4 primer intento cuando count == 15) debe dar 429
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
async def test_webhook_hmac_verification_authoritative_get_and_idempotency(payments_test_env):
    client, SessionMaker, _ = payments_test_env
    _, user_id = await _register_user(
        client, full_name="Webhook User", email="webhook@finprice.pe"
    )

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
                "total_amount": "30.00",
                "currency": "PEN",
                "external_reference": ext_ref,
                "transactions": {
                    "payments": [
                        {
                            "id": "PAY01WHK999",
                            "amount": "30.00",
                            "status": mp_order_state["status"],
                            "status_detail": mp_order_state["status_detail"],
                            "payment_method": {"id": "yape", "type": "debit_card"},
                        }
                    ]
                },
            },
        )

    with patch.object(httpx.AsyncClient, "get", new=fake_mp_get):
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

        async with SessionMaker() as s:
            sub = (
                await s.execute(select(Subscription).where(Subscription.user_id == user_id))
            ).scalar_one()
            assert sub.plan == "free"
            assert sub.expires_at is None

        # 4) Ahora MP GET real devuelve processed/accredited (incluso con body diciendo rejected) -> activa Pro +30 días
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

        async with SessionMaker() as s:
            sub_pro = (
                await s.execute(select(Subscription).where(Subscription.user_id == user_id))
            ).scalar_one()
            assert sub_pro.plan == "pro"
            assert sub_pro.status == "active"
            first_expires_at = sub_pro.expires_at
            assert first_expires_at is not None

        # 5) Replay idempotente del webhook -> NO vuelve a extender expires_at
        replay_wh = await client.post(
            f"/api/v1/webhooks/mercadopago?data.id={order_id}&type=order",
            headers={"x-signature": valid_sig, "x-request-id": req_id},
            json={"type": "order", "data": {"id": order_id}},
        )
        assert replay_wh.status_code == 200
        assert replay_wh.json()["already_processed"] is True
        assert replay_wh.json()["subscription_updated"] is False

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
                    "id": "ORD_ZEROLEAK_1",
                    "status": "processed",
                    "status_detail": "accredited",
                    "total_amount": "30.00",
                    "transactions": {"payments": [{"id": "PAY_ZL_1", "status": "processed", "status_detail": "accredited"}]},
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
