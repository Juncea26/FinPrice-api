"""
Pruebas integrales (sobre SQLite temporal aislado) para:
1. Registro, correo duplicado (409), login válido e inválido (401).
2. Google Sign-In (`POST /api/v1/auth/google`) con `id_token` mockeado válido e inválido,
   y vinculación automática por correo existente.
3. Perfil y preferencias (`GET /api/v1/auth/me`, `PUT /api/v1/auth/preferences`), JWT HS256
   en Python puro (incluyendo expiración, firma adulterada y uso en `GET /api/v1/products`).
4. Cancelación de suscripción (`POST /api/v1/subscriptions/cancel`) guardando feedback en
   `subscription_feedback` y actualizando estado/auto_renew conservando acceso hasta expiración.
5. Eliminación de cuenta (`DELETE /api/v1/auth/me`): rechazo `409` con
   `requires_second_confirmation=True` si tiene Plan Pro activo sin confirmar, eliminación exitosa
   con `confirm_active_subscription=True` y conservación del feedback anonimizado.
6. Priorización opcional `GET /api/v1/products?preferred_categories=Televisores` (y múltiples
   categorías, paginación y caché en RAM sin romper comportamiento por defecto).
"""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import uuid
from unittest.mock import patch

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import inspect, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.auth import (
    create_access_token,
    hash_password,
    verify_otp_code,
    verify_password,
)
from app.core.config import settings
from app.core.database import Base, _ensure_new_columns, get_read_db, get_write_db
from app.core.email_service import BREVO_SMTP_EMAIL_URL, send_otp_email
from app.core.rate_limiter import (
    SlidingWindowRateLimiter,
    auth_rate_limiter,
    extract_client_ip,
    format_rate_limit_message,
    reset_rate_limits,
)
from app.core.security import rate_limiter
from app.models.entities import (
    EmailOtp,
    PaymentTransaction,
    ProductEntity,
    StoreOfferEntity,
    Subscription,
    SubscriptionFeedback,
    User,
)
from app.services.catalog_service import catalog_service
from main import app


@pytest_asyncio.fixture
async def auth_test_env(tmp_path, monkeypatch):
    """Levanta una BD SQLite temporal aislada y sobreescribe las dependencias de BD en FastAPI."""
    db_file = tmp_path / "auth_subscriptions.db"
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
        # Verificar idempotencia de auto-migración en segunda ejecución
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

    monkeypatch.setattr(settings, "JWT_SECRET_KEY", "test_jwt_secret_key_for_finprice_2026")
    monkeypatch.setattr(settings, "JWT_EXPIRE_DAYS", 30)
    monkeypatch.setattr(settings, "BREVO_API_KEY", None)
    monkeypatch.setattr(settings, "BREVO_SENDER_EMAIL", None)
    monkeypatch.setattr(settings, "OTP_EXPIRE_MINUTES", 10)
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
async def test_init_db_creates_new_tables_idempotently(auth_test_env):
    _, _, test_engine = auth_test_env
    async with test_engine.begin() as conn:
        table_names = await conn.run_sync(lambda c: set(inspect(c).get_table_names()))
        user_cols = await conn.run_sync(
            lambda c: {col["name"] for col in inspect(c).get_columns("users")}
        )

    assert {
        "users",
        "email_otps",
        "subscriptions",
        "payment_transactions",
        "subscription_feedback",
    }.issubset(table_names)
    assert "email_verified" in user_cols


def test_pbkdf2_password_hashing_and_constant_time_verification():
    h1 = hash_password("MiClaveSegura123")
    h2 = hash_password("MiClaveSegura123")
    assert h1 != h2  # salt aleatorio distinto por usuario
    assert h1.startswith("pbkdf2_sha256$")
    assert verify_password("MiClaveSegura123", h1) is True
    assert verify_password("ClaveErronea", h1) is False
    assert verify_password("MiClaveSegura123", None) is False
    assert verify_password("MiClaveSegura123", "formato_corrupto") is False


@pytest.mark.asyncio
async def test_register_duplicate_email_and_login_flow(auth_test_env):
    client, SessionMaker, _ = auth_test_env

    # Contraseña demasiado corta -> 422
    bad_pw = await client.post(
        "/api/v1/auth/register",
        json={
            "full_name": "Junior Sampi",
            "email": "junior@finprice.pe",
            "password": "123",
        },
    )
    assert bad_pw.status_code == 422

    # Correo inválido -> 422
    bad_email = await client.post(
        "/api/v1/auth/register",
        json={
            "full_name": "Junior Sampi",
            "email": "no-es-un-correo",
            "password": "Password123!",
        },
    )
    assert bad_email.status_code == 422

    # Registro válido -> 201 + creación automática de Subscription('free')
    reg_res = await client.post(
        "/api/v1/auth/register",
        json={
            "full_name": "Junior O'Connor",
            "email": "Junior.User@FinPrice.pe",
            "password": "Password123!",
            "preferred_categories": ["Televisores", "Laptops", "Televisores"],
        },
    )
    assert reg_res.status_code == 201
    reg_data = reg_res.json()
    assert reg_data["token_type"] == "bearer"
    assert reg_data["access_token"].count(".") == 2
    user = reg_data["user"]
    assert user["email"] == "junior.user@finprice.pe"
    assert user["full_name"] == "Junior O'Connor"
    assert user["preferred_categories"] == ["Televisores", "Laptops"]
    assert user["plan"] == "free"
    assert user["subscription_status"] == "none"
    assert user["subscription_expires_at"] is None
    assert user["has_active_pro"] is False
    assert user["saved_card"] is None

    # Correo duplicado (case-insensitive) -> 409 Conflict
    dup_res = await client.post(
        "/api/v1/auth/register",
        json={
            "full_name": "Otro Nombre",
            "email": "junior.user@finprice.pe",
            "password": "OtraPassword123!",
        },
    )
    assert dup_res.status_code == 409

    # Login válido -> 200
    login_ok = await client.post(
        "/api/v1/auth/login",
        json={"email": "JUNIOR.USER@FINPRICE.PE", "password": "Password123!"},
    )
    assert login_ok.status_code == 200
    assert login_ok.json()["user"]["id"] == user["id"]
    assert login_ok.json()["access_token"].count(".") == 2

    # Contraseña incorrecta -> 401
    login_bad_pw = await client.post(
        "/api/v1/auth/login",
        json={"email": "junior.user@finprice.pe", "password": "WrongPassword999"},
    )
    assert login_bad_pw.status_code == 401

    # Usuario inexistente -> 401
    login_unknown = await client.post(
        "/api/v1/auth/login",
        json={"email": "nadie@finprice.pe", "password": "Password123!"},
    )
    assert login_unknown.status_code == 401

    # Verificar persistencia real en BD
    async with SessionMaker() as s:
        db_user = (
            await s.execute(select(User).where(User.email == "junior.user@finprice.pe"))
        ).scalar_one()
        assert db_user.password_hash is not None
        assert db_user.password_hash != "Password123!"
        db_sub = (
            await s.execute(select(Subscription).where(Subscription.user_id == db_user.id))
        ).scalar_one()
        assert db_sub.plan == "free"
        assert db_sub.status == "none"


@pytest.mark.asyncio
async def test_google_sign_in_valid_invalid_and_account_linking(auth_test_env, monkeypatch):
    client, SessionMaker, _ = auth_test_env
    monkeypatch.setattr(settings, "GOOGLE_WEB_CLIENT_ID", "finprice-web-client-123.apps.googleusercontent.com")

    async def fake_google_get(self, url, params=None, **kwargs):
        tok = (params or {}).get("id_token")
        if tok == "valid_google_token":
            return httpx.Response(
                200,
                json={
                    "sub": "google_sub_1001",
                    "email": "maria.google@gmail.com",
                    "email_verified": "true",
                    "name": "María Pérez",
                    "picture": "https://lh3.googleusercontent.com/a/avatar.png",
                    "aud": "finprice-web-client-123.apps.googleusercontent.com",
                },
            )
        if tok == "unverified_email_token":
            return httpx.Response(
                200,
                json={
                    "sub": "google_sub_1002",
                    "email": "sinverificar@gmail.com",
                    "email_verified": "false",
                    "aud": "finprice-web-client-123.apps.googleusercontent.com",
                },
            )
        if tok == "wrong_aud_token":
            return httpx.Response(
                200,
                json={
                    "sub": "google_sub_1003",
                    "email": "otro@gmail.com",
                    "email_verified": "true",
                    "aud": "otro-client-id.apps.googleusercontent.com",
                },
            )
        if tok == "link_existing_email_token":
            return httpx.Response(
                200,
                json={
                    "sub": "google_sub_linked_77",
                    "email": "existente@finprice.pe",
                    "email_verified": "true",
                    "name": "Usuario Existente",
                    "picture": "https://lh3.googleusercontent.com/a/linked.png",
                    "aud": "finprice-web-client-123.apps.googleusercontent.com",
                },
            )
        return httpx.Response(400, json={"error_description": "Invalid Value"})

    with patch.object(httpx.AsyncClient, "get", new=fake_google_get):
        # 1. Token inválido -> 401
        r_bad = await client.post("/api/v1/auth/google", json={"id_token": "invalid_google_token"})
        assert r_bad.status_code == 401

        # 2. Email no verificado -> 401
        r_unverified = await client.post("/api/v1/auth/google", json={"id_token": "unverified_email_token"})
        assert r_unverified.status_code == 401

        # 3. aud inválido -> 401
        r_wrong_aud = await client.post("/api/v1/auth/google", json={"id_token": "wrong_aud_token"})
        assert r_wrong_aud.status_code == 401

        # 4. Token Google válido -> crea usuario nuevo + suscripción free
        r_ok = await client.post(
            "/api/v1/auth/google",
            json={
                "id_token": "valid_google_token",
                "preferred_categories": ["Smartphones", "Audífonos"],
            },
        )
        assert r_ok.status_code == 200
        g_data = r_ok.json()
        assert g_data["token_type"] == "bearer"
        assert g_data["user"]["email"] == "maria.google@gmail.com"
        assert g_data["user"]["full_name"] == "María Pérez"
        assert g_data["user"]["avatar_url"] == "https://lh3.googleusercontent.com/a/avatar.png"
        assert g_data["user"]["preferred_categories"] == ["Smartphones", "Audífonos"]
        assert g_data["user"]["plan"] == "free"

        # Verificar que un usuario solo-Google no puede loguearse con contraseña vacía/cualquiera
        async with SessionMaker() as s:
            u_google = (
                await s.execute(select(User).where(User.email == "maria.google@gmail.com"))
            ).scalar_one()
            assert u_google.password_hash is None
            assert u_google.google_sub == "google_sub_1001"
            assert u_google.email_verified is True

        # 5. Vincular google_sub a usuario previamente registrado por correo (incluso si estaba sin verificar)
        r_reg = await client.post(
            "/api/v1/auth/register",
            json={
                "full_name": "Usuario Existente",
                "email": "existente@finprice.pe",
                "password": "PasswordSeguro99",
            },
        )
        assert r_reg.status_code == 201
        existing_id = r_reg.json()["user"]["id"]

        async with SessionMaker() as s:
            u_existing = (
                await s.execute(select(User).where(User.id == existing_id))
            ).scalar_one()
            u_existing.email_verified = False
            await s.commit()

        r_linked = await client.post(
            "/api/v1/auth/google",
            json={"id_token": "link_existing_email_token"},
        )
        assert r_linked.status_code == 200
        assert r_linked.json()["user"]["id"] == existing_id
        assert r_linked.json()["user"]["avatar_url"] == "https://lh3.googleusercontent.com/a/linked.png"
        assert r_linked.json()["user"]["email_verified"] is True

        async with SessionMaker() as s:
            u_linked_db = (
                await s.execute(select(User).where(User.id == existing_id))
            ).scalar_one()
            assert u_linked_db.email_verified is True


@pytest.mark.asyncio
async def test_auth_me_preferences_and_jwt_validation(auth_test_env):
    client, _, _ = auth_test_env

    # Sin token -> 401
    assert (await client.get("/api/v1/auth/me")).status_code == 401
    # Token manipulado -> 401
    assert (
        await client.get(
            "/api/v1/auth/me",
            headers={"Authorization": "Bearer aaa.bbb.ccc"},
        )
    ).status_code == 401

    reg = await client.post(
        "/api/v1/auth/register",
        json={
            "full_name": "Carlos Ramos",
            "email": "carlos@finprice.pe",
            "password": "Password123!",
            "preferred_categories": ["Laptops"],
        },
    )
    assert reg.status_code == 201
    token = reg.json()["access_token"]
    user_id = reg.json()["user"]["id"]

    # Token expirado -> 401 (usando timestamp futuro dentro de rango uint32 para compatibilidad con GZipMiddleware)
    import time as _time

    expired_token = create_access_token(user_id=user_id, email="carlos@finprice.pe", expires_days=1)
    future_ts = _time.time() + 200_000
    with patch("app.core.auth.time.time", return_value=future_ts):
        exp_res = await client.get(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {expired_token}"},
        )
        assert exp_res.status_code == 401

    # GET /api/v1/auth/me válido
    me_res = await client.get(
        "/api/v1/auth/me",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert me_res.status_code == 200
    me_data = me_res.json()
    assert me_data["id"] == user_id
    assert me_data["preferred_categories"] == ["Laptops"]
    assert me_data["plan"] == "free"
    assert me_data["has_active_pro"] is False

    # PUT /api/v1/auth/preferences actualiza categorías y nombre
    pref_res = await client.put(
        "/api/v1/auth/preferences",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "preferred_categories": ["Televisores", "Monitores", "Televisores"],
            "full_name": "Carlos Ramos Perú",
        },
    )
    assert pref_res.status_code == 200
    pref_data = pref_res.json()
    assert pref_data["preferred_categories"] == ["Televisores", "Monitores"]
    assert pref_data["full_name"] == "Carlos Ramos Perú"

    # Re-consultar /auth/me confirma persistencia
    me_after = await client.get(
        "/api/v1/auth/me",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert me_after.status_code == 200
    assert me_after.json()["preferred_categories"] == ["Televisores", "Monitores"]
    assert me_after.json()["full_name"] == "Carlos Ramos Perú"

    # El JWT real de usuario también debe funcionar en GET /api/v1/products
    prod_res = await client.get(
        "/api/v1/products",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert prod_res.status_code == 200


@pytest.mark.asyncio
async def test_cancel_subscription_and_delete_account_pro_vs_free(auth_test_env):
    client, SessionMaker, _ = auth_test_env

    # 1. Crear usuario y actualizarlo a Plan Pro activo en BD
    reg = await client.post(
        "/api/v1/auth/register",
        json={
            "full_name": "Usuario Pro",
            "email": "pro@finprice.pe",
            "password": "PasswordPro123!",
        },
    )
    assert reg.status_code == 201
    pro_token = reg.json()["access_token"]
    pro_user_id = reg.json()["user"]["id"]
    future_exp = (datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=25)).replace(microsecond=0)

    async with SessionMaker() as s:
        sub = (
            await s.execute(select(Subscription).where(Subscription.user_id == pro_user_id))
        ).scalar_one()
        sub.plan = "pro"
        sub.status = "active"
        sub.provider = "mercadopago"
        sub.expires_at = future_exp
        sub.auto_renew = True
        s.add(
            PaymentTransaction(
                id=str(uuid.uuid4()),
                user_id=pro_user_id,
                provider="mercadopago",
                payment_method="yape",
                amount_pen=14.90,
                currency="PEN",
                status="approved",
                external_reference="mp_test_ref_001",
            )
        )
        await s.commit()

    # Verificar /auth/me refleja Pro activo
    me_pro = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {pro_token}"})
    assert me_pro.status_code == 200
    assert me_pro.json()["plan"] == "pro"
    assert me_pro.json()["has_active_pro"] is True
    assert me_pro.json()["auto_renew"] is True

    # 2. DELETE /api/v1/auth/me sin confirmación -> 409 con requires_second_confirmation=True
    del_unconfirmed = await client.delete(
        "/api/v1/auth/me",
        headers={"Authorization": f"Bearer {pro_token}"},
    )
    assert del_unconfirmed.status_code == 409
    err_body = del_unconfirmed.json()
    assert err_body["requires_second_confirmation"] is True
    assert err_body["subscription_expires_at"] == future_exp.isoformat()
    assert "Plan Pro" in err_body["detail"]

    # También con confirm_active_subscription=False explícito -> 409
    del_false = await client.request(
        "DELETE",
        "/api/v1/auth/me",
        headers={"Authorization": f"Bearer {pro_token}"},
        json={"confirm_active_subscription": False},
    )
    assert del_false.status_code == 409
    assert del_false.json()["requires_second_confirmation"] is True

    # 3. POST /api/v1/subscriptions/cancel -> guarda feedback y marca cancelled / auto_renew=False
    cancel_res = await client.post(
        "/api/v1/subscriptions/cancel",
        headers={"Authorization": f"Bearer {pro_token}"},
        json={
            "reason": "Precio muy elevado",
            "comment": "Solo necesito alertas puntuales por temporada.",
        },
    )
    assert cancel_res.status_code == 200
    c_data = cancel_res.json()
    assert c_data["status"] == "cancelled"
    assert c_data["subscription_status"] == "cancelled"
    assert c_data["plan"] == "pro"
    assert c_data["auto_renew"] is False
    assert c_data["has_active_pro"] is True  # conserva acceso hasta expires_at
    assert c_data["already_cancelled"] is False
    assert c_data["expires_at"] == future_exp.isoformat()
    feedback_id = c_data["feedback_id"]

    # /auth/me refleja subscription_status="cancelled" conservando acceso Pro hasta expires_at
    me_cancelled = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {pro_token}"})
    assert me_cancelled.status_code == 200
    assert me_cancelled.json()["subscription_status"] == "cancelled"
    assert me_cancelled.json()["auto_renew"] is False
    assert me_cancelled.json()["has_active_pro"] is True
    assert me_cancelled.json()["plan"] == "pro"

    # Reintento de cancelación -> responde limpiamente sin duplicar feedback
    cancel_again = await client.post(
        "/api/v1/subscriptions/cancel",
        headers={"Authorization": f"Bearer {pro_token}"},
        json={"reason": "Intento repetido"},
    )
    assert cancel_again.status_code == 200
    assert cancel_again.json()["status"] == "cancelled"
    assert cancel_again.json()["subscription_status"] == "cancelled"
    assert cancel_again.json()["already_cancelled"] is True

    async with SessionMaker() as s:
        all_fbs = (
            await s.execute(select(SubscriptionFeedback).where(SubscriptionFeedback.user_id == pro_user_id))
        ).scalars().all()
        assert len(all_fbs) == 1
        fb = all_fbs[0]
        assert fb.user_id == pro_user_id
        assert fb.plan_at_cancel == "pro"
        assert fb.reason == "Precio muy elevado"
        assert fb.comment == "Solo necesito alertas puntuales por temporada."

    # Como aún conserva acceso Pro hasta expires_at, DELETE sin confirmar sigue exigiendo 409
    still_protected = await client.delete(
        "/api/v1/auth/me",
        headers={"Authorization": f"Bearer {pro_token}"},
    )
    assert still_protected.status_code == 409

    # 4. DELETE /api/v1/auth/me con confirm_active_subscription=True -> 200 y conserva feedback
    del_confirmed = await client.request(
        "DELETE",
        "/api/v1/auth/me",
        headers={"Authorization": f"Bearer {pro_token}"},
        json={"confirm_active_subscription": True},
    )
    assert del_confirmed.status_code == 200
    assert del_confirmed.json()["deleted"] is True

    # Token anterior ya no es válido
    assert (
        await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {pro_token}"})
    ).status_code == 401

    async with SessionMaker() as s:
        assert (await s.execute(select(User).where(User.id == pro_user_id))).scalar_one_or_none() is None
        assert (await s.execute(select(Subscription).where(Subscription.user_id == pro_user_id))).scalar_one_or_none() is None
        assert (await s.execute(select(PaymentTransaction).where(PaymentTransaction.user_id == pro_user_id))).scalar_one_or_none() is None
        # Feedback conservado con user_id anonimizado
        fb_after = (
            await s.execute(select(SubscriptionFeedback).where(SubscriptionFeedback.id == feedback_id))
        ).scalar_one_or_none()
        assert fb_after is not None
        assert fb_after.user_id is None
        assert fb_after.reason == "Precio muy elevado"

    # 5. Usuario Plan Free se elimina directamente sin segunda confirmación
    reg_free = await client.post(
        "/api/v1/auth/register",
        json={
            "full_name": "Usuario Free",
            "email": "free@finprice.pe",
            "password": "PasswordFree123!",
        },
    )
    assert reg_free.status_code == 201
    free_token = reg_free.json()["access_token"]
    del_free = await client.delete(
        "/api/v1/auth/me",
        headers={"Authorization": f"Bearer {free_token}"},
    )
    assert del_free.status_code == 200
    assert del_free.json()["deleted"] is True


@pytest.mark.asyncio
async def test_products_preferred_categories_prioritization_and_cache_safety(auth_test_env):
    client, SessionMaker, _ = auth_test_env

    # Sembrar 3 productos: Smartphone barato (2 tiendas), Laptop media (1 tienda) y TV más cara (1 tienda)
    async with SessionMaker() as s:
        s.add_all(
            [
                ProductEntity(
                    id="prod_pref_phone",
                    title="Smartphone Económico Moto G",
                    category="Smartphones",
                    brand="Motorola",
                    best_price=499.0,
                    original_price=699.0,
                    best_store_name="Falabella",
                    best_store_url="https://www.falabella.com.pe/falabella-pe/product/10/moto/10",
                    discount_percentage=29,
                    available_stores_count=2,
                    image_url="https://media.falabella.com.pe/moto.jpg",
                ),
                ProductEntity(
                    id="prod_pref_laptop",
                    title="Laptop Lenovo IdeaPad Slim",
                    category="Laptops",
                    brand="Lenovo",
                    best_price=2499.0,
                    original_price=2899.0,
                    best_store_name="Hiraoka",
                    best_store_url="https://hiraoka.com.pe/laptop-lenovo-ideapad",
                    discount_percentage=14,
                    available_stores_count=1,
                    image_url="https://hiraoka.com.pe/media/lenovo.jpg",
                ),
                ProductEntity(
                    id="prod_pref_tv",
                    title="Televisor LG OLED 55 C6",
                    category="TVs",
                    brand="LG",
                    best_price=3499.0,
                    original_price=3999.0,
                    best_store_name="Hiraoka",
                    best_store_url="https://hiraoka.com.pe/televisor-lg-oled-55-c6",
                    discount_percentage=13,
                    available_stores_count=1,
                    image_url="https://hiraoka.com.pe/media/oled.jpg",
                ),
            ]
        )
        s.add_all(
            [
                StoreOfferEntity(
                    product_id="prod_pref_phone",
                    store_id="falabella",
                    store_name="Falabella",
                    price=499.0,
                    original_price=699.0,
                    offer_url="https://www.falabella.com.pe/falabella-pe/product/10/moto/10",
                    is_best_price=True,
                ),
                StoreOfferEntity(
                    product_id="prod_pref_phone",
                    store_id="hiraoka",
                    store_name="Hiraoka",
                    price=549.0,
                    original_price=699.0,
                    offer_url="https://hiraoka.com.pe/moto-g",
                    is_best_price=False,
                ),
                StoreOfferEntity(
                    product_id="prod_pref_laptop",
                    store_id="hiraoka",
                    store_name="Hiraoka",
                    price=2499.0,
                    original_price=2899.0,
                    offer_url="https://hiraoka.com.pe/laptop-lenovo-ideapad",
                    is_best_price=True,
                ),
                StoreOfferEntity(
                    product_id="prod_pref_tv",
                    store_id="hiraoka",
                    store_name="Hiraoka",
                    price=3499.0,
                    original_price=3999.0,
                    offer_url="https://hiraoka.com.pe/televisor-lg-oled-55-c6",
                    is_best_price=True,
                ),
            ]
        )
        await s.commit()

    # 1. Sin preferred_categories: comportamiento intacto (Smartphone barato con 2 tiendas va primero)
    res_default = await client.get("/api/v1/products")
    assert res_default.status_code == 200
    default_ids = [p["id"] for p in res_default.json()]
    assert default_ids == ["prod_pref_phone", "prod_pref_laptop", "prod_pref_tv"]

    # 2. Con preferred_categories=Televisores (incluso con sort=price_asc): Televisores va primero antes que el teléfono de S/ 499
    res_tv_first = await client.get("/api/v1/products?preferred_categories=Televisores&sort=price_asc")
    assert res_tv_first.status_code == 200
    tv_first_ids = [p["id"] for p in res_tv_first.json()]
    assert tv_first_ids == ["prod_pref_tv", "prod_pref_phone", "prod_pref_laptop"]

    # 3. Múltiples categorías + paginación limit/offset + orden interno respetado dentro de cada grupo
    res_multi_page1 = await client.get(
        "/api/v1/products?preferred_categories=Televisores,Laptops&sort=price_asc&limit=2&offset=0"
    )
    assert res_multi_page1.status_code == 200
    assert [p["id"] for p in res_multi_page1.json()] == ["prod_pref_laptop", "prod_pref_tv"]

    res_multi_page2 = await client.get(
        "/api/v1/products?preferred_categories=Televisores,Laptops&sort=price_asc&limit=2&offset=2"
    )
    assert res_multi_page2.status_code == 200
    assert [p["id"] for p in res_multi_page2.json()] == ["prod_pref_phone"]

    # 4. La caché en RAM para la consulta sin preferred_categories sigue intacta
    res_default_cached = await client.get("/api/v1/products")
    assert res_default_cached.status_code == 200
    assert [p["id"] for p in res_default_cached.json()] == ["prod_pref_phone", "prod_pref_laptop", "prod_pref_tv"]

    # 5. Si hay un filtro único `category` activo, solo filtra esa categoría
    res_single_cat = await client.get("/api/v1/products?category=Smartphones&preferred_categories=Televisores")
    assert res_single_cat.status_code == 200
    assert [p["id"] for p in res_single_cat.json()] == ["prod_pref_phone"]


@pytest.mark.asyncio
async def test_email_service_brevo_http_and_missing_config(monkeypatch, caplog):
    secret_key = "xkeysib-super-secret-value-999"
    monkeypatch.setattr(settings, "BREVO_API_KEY", secret_key)
    monkeypatch.setattr(settings, "BREVO_SENDER_EMAIL", None)
    monkeypatch.setattr(settings, "BREVO_SENDER_NAME", "FinPrice")
    monkeypatch.setattr(settings, "OTP_EXPIRE_MINUTES", 10)

    with caplog.at_level("WARNING"):
        sent_missing = await send_otp_email(
            to_email="usuario@finprice.pe",
            code="123456",
            purpose="verify_email",
            full_name="Ana López",
        )
    assert sent_missing is False
    assert secret_key not in caplog.text
    assert "123456" not in caplog.text
    assert "BREVO_SENDER_EMAIL" in caplog.text

    monkeypatch.setattr(settings, "BREVO_SENDER_EMAIL", "no-reply@finprice.pe")
    captured_requests = []

    async def fake_brevo_post_ok(self, url, headers=None, json=None, **kwargs):
        captured_requests.append({"url": url, "headers": headers, "json": json})
        return httpx.Response(201, json={"messageId": "<msg-123@brevo>"})

    with patch.object(httpx.AsyncClient, "post", new=fake_brevo_post_ok):
        ok = await send_otp_email(
            to_email="usuario@finprice.pe",
            code="654321",
            purpose="verify_email",
            full_name="Ana López",
        )
    assert ok is True
    assert len(captured_requests) == 1
    req = captured_requests[0]
    assert req["url"] == BREVO_SMTP_EMAIL_URL
    assert req["headers"] == {
        "api-key": secret_key,
        "accept": "application/json",
        "content-type": "application/json",
    }
    assert req["json"]["sender"] == {"name": "FinPrice", "email": "no-reply@finprice.pe"}
    assert req["json"]["to"] == [{"email": "usuario@finprice.pe"}]
    assert "verificación" in req["json"]["subject"].lower()
    assert "654321" in req["json"]["htmlContent"]
    assert "10 minutos" in req["json"]["htmlContent"]

    async def fake_brevo_post_500(self, url, headers=None, json=None, **kwargs):
        return httpx.Response(500, json={"message": "Internal Error"})

    with patch.object(httpx.AsyncClient, "post", new=fake_brevo_post_500):
        fail_500 = await send_otp_email(
            to_email="usuario@finprice.pe",
            code="111222",
            purpose="reset_password",
        )
    assert fail_500 is False

    async def fake_brevo_post_net_error(self, url, headers=None, json=None, **kwargs):
        raise httpx.ConnectError("network down")

    with patch.object(httpx.AsyncClient, "post", new=fake_brevo_post_net_error):
        fail_net = await send_otp_email(
            to_email="usuario@finprice.pe",
            code="333444",
            purpose="reset_password",
        )
    assert fail_net is False


@pytest.mark.asyncio
async def test_register_email_otp_verification_flow_with_brevo(auth_test_env, monkeypatch):
    client, SessionMaker, _ = auth_test_env
    monkeypatch.setattr(settings, "BREVO_API_KEY", "xkeysib-test-key")
    monkeypatch.setattr(settings, "BREVO_SENDER_EMAIL", "no-reply@finprice.pe")
    monkeypatch.setattr(settings, "OTP_EXPIRE_MINUTES", 10)

    sent_emails = []

    async def fake_send_otp_email(to_email: str, code: str, purpose: str, full_name=None) -> bool:
        sent_emails.append(
            {
                "to_email": to_email,
                "code": code,
                "purpose": purpose,
                "full_name": full_name,
            }
        )
        return True

    with patch("app.api.v1.auth.send_otp_email", side_effect=fake_send_otp_email):
        # 1. Registro con Brevo activo -> requires_email_verification=True, access_token=None
        reg1 = await client.post(
            "/api/v1/auth/register",
            json={
                "full_name": "Lucía Torres",
                "email": "lucia@finprice.pe",
                "password": "Password123!",
                "preferred_categories": ["Smartphones"],
            },
        )
        assert reg1.status_code == 201
        d1 = reg1.json()
        assert d1["requires_email_verification"] is True
        assert d1["email"] == "lucia@finprice.pe"
        assert d1["message"] == "Te enviamos un código de 6 dígitos a tu correo."
        assert d1["access_token"] is None
        assert d1["user"]["email_verified"] is False
        assert len(sent_emails) == 1
        first_code = sent_emails[-1]["code"]
        assert len(first_code) == 6 and first_code.isdigit()
        assert sent_emails[-1]["purpose"] == "verify_email"

        # Verificar que la BD nunca guarda el código en texto plano
        async with SessionMaker() as s:
            otp_rows = (
                await s.execute(
                    select(EmailOtp)
                    .where(EmailOtp.email == "lucia@finprice.pe")
                    .order_by(EmailOtp.created_at.desc())
                )
            ).scalars().all()
            assert len(otp_rows) == 1
            assert otp_rows[0].code_hash != first_code
            assert verify_otp_code(first_code, otp_rows[0].code_hash) is True

        # 2. Re-registro del mismo correo sin verificar actualiza nombre/clave y reenvía nuevo OTP
        reg2 = await client.post(
            "/api/v1/auth/register",
            json={
                "full_name": "Lucía Torres Mendoza",
                "email": "lucia@finprice.pe",
                "password": "NuevaPassword123!",
            },
        )
        assert reg2.status_code == 201
        assert reg2.json()["requires_email_verification"] is True
        assert reg2.json()["user"]["full_name"] == "Lucía Torres Mendoza"
        assert len(sent_emails) == 2
        second_code = sent_emails[-1]["code"]

        # 3. Login bloqueado con 403 antes de verificar (pero clave incorrecta sigue dando 401)
        login_wrong_pw = await client.post(
            "/api/v1/auth/login",
            json={"email": "lucia@finprice.pe", "password": "Password123!"},
        )
        assert login_wrong_pw.status_code == 401

        login_unverified = await client.post(
            "/api/v1/auth/login",
            json={"email": "lucia@finprice.pe", "password": "NuevaPassword123!"},
        )
        assert login_unverified.status_code == 403
        l_body = login_unverified.json()
        assert l_body["detail"] == "Debes verificar tu correo antes de iniciar sesión."
        assert l_body["requires_email_verification"] is True
        assert l_body["email"] == "lucia@finprice.pe"

        # 4. Reenvío dentro de 60s -> 429; tras pasar 60s -> 200 y nuevo OTP
        resend_too_fast = await client.post(
            "/api/v1/auth/resend-verification",
            json={"email": "lucia@finprice.pe"},
        )
        assert resend_too_fast.status_code == 429

        async with SessionMaker() as s:
            all_otps = (
                await s.execute(
                    select(EmailOtp).where(EmailOtp.email == "lucia@finprice.pe")
                )
            ).scalars().all()
            backdated = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=65)
            for row in all_otps:
                row.created_at = backdated
            await s.commit()

        resend_ok = await client.post(
            "/api/v1/auth/resend-verification",
            json={"email": "lucia@finprice.pe"},
        )
        assert resend_ok.status_code == 200
        assert len(sent_emails) == 3
        active_code = sent_emails[-1]["code"]
        assert second_code != ""

        # 5. Código incorrecto incrementa attempts y falla con 400
        wrong_code = "000000" if active_code != "000000" else "999999"
        verify_bad = await client.post(
            "/api/v1/auth/verify-email",
            json={"email": "lucia@finprice.pe", "code": wrong_code},
        )
        assert verify_bad.status_code == 400

        async with SessionMaker() as s:
            latest_after_bad = (
                await s.execute(
                    select(EmailOtp)
                    .where(
                        EmailOtp.email == "lucia@finprice.pe",
                        EmailOtp.used_at.is_(None),
                    )
                    .order_by(EmailOtp.created_at.desc())
                )
            ).scalar_one()
            assert latest_after_bad.attempts == 1

        # 6. Verificación exitosa con código correcto -> devuelve JWT y desbloquea login
        verify_ok = await client.post(
            "/api/v1/auth/verify-email",
            json={"email": "lucia@finprice.pe", "code": active_code},
        )
        assert verify_ok.status_code == 200
        v_data = verify_ok.json()
        assert v_data["token_type"] == "bearer"
        assert v_data["access_token"].count(".") == 2
        assert v_data["user"]["email_verified"] is True

        async with SessionMaker() as s:
            used_otp = (
                await s.execute(
                    select(EmailOtp)
                    .where(EmailOtp.email == "lucia@finprice.pe")
                    .order_by(EmailOtp.created_at.desc())
                )
            ).scalars().first()
            assert used_otp is not None
            assert used_otp.used_at is not None

        # 7. Reutilizar el mismo OTP ya usado -> 400
        verify_reuse = await client.post(
            "/api/v1/auth/verify-email",
            json={"email": "lucia@finprice.pe", "code": active_code},
        )
        assert verify_reuse.status_code == 400

        # 8. Login ahora funciona -> 200
        login_ok = await client.post(
            "/api/v1/auth/login",
            json={"email": "lucia@finprice.pe", "password": "NuevaPassword123!"},
        )
        assert login_ok.status_code == 200
        assert login_ok.json()["access_token"].count(".") == 2

        # 9. Re-registrar correo ya verificado -> 409 Conflict
        reg_dup = await client.post(
            "/api/v1/auth/register",
            json={
                "full_name": "Lucía Duplicada",
                "email": "lucia@finprice.pe",
                "password": "OtraPassword123!",
            },
        )
        assert reg_dup.status_code == 409

        # 10. Límite de intentos (attempts == 5) y expiración rechazan incluso código válido con 400
        reg_limit = await client.post(
            "/api/v1/auth/register",
            json={
                "full_name": "Usuario Límite",
                "email": "limite@finprice.pe",
                "password": "Password123!",
            },
        )
        assert reg_limit.status_code == 201
        limit_code = sent_emails[-1]["code"]
        bad_limit_code = "000000" if limit_code != "000000" else "999999"
        for _ in range(5):
            r_try = await client.post(
                "/api/v1/auth/verify-email",
                json={"email": "limite@finprice.pe", "code": bad_limit_code},
            )
            assert r_try.status_code == 400

        async with SessionMaker() as s:
            invalidated_otp = (
                await s.execute(
                    select(EmailOtp)
                    .where(EmailOtp.email == "limite@finprice.pe")
                    .order_by(EmailOtp.created_at.desc())
                )
            ).scalars().first()
            assert invalidated_otp is not None
            assert invalidated_otp.attempts == 5
            assert invalidated_otp.used_at is not None

        r_locked = await client.post(
            "/api/v1/auth/verify-email",
            json={"email": "limite@finprice.pe", "code": limit_code},
        )
        assert r_locked.status_code == 400

        reg_exp = await client.post(
            "/api/v1/auth/register",
            json={
                "full_name": "Usuario Expirado",
                "email": "expirado@finprice.pe",
                "password": "Password123!",
            },
        )
        assert reg_exp.status_code == 201
        exp_code = sent_emails[-1]["code"]
        async with SessionMaker() as s:
            exp_otp = (
                await s.execute(
                    select(EmailOtp)
                    .where(
                        EmailOtp.email == "expirado@finprice.pe",
                        EmailOtp.used_at.is_(None),
                    )
                    .order_by(EmailOtp.created_at.desc())
                )
            ).scalar_one()
            exp_otp.expires_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=1)
            await s.commit()

        r_expired = await client.post(
            "/api/v1/auth/verify-email",
            json={"email": "expirado@finprice.pe", "code": exp_code},
        )
        assert r_expired.status_code == 400


@pytest.mark.asyncio
async def test_forgot_and_reset_password_otp_flow(auth_test_env, monkeypatch):
    client, SessionMaker, _ = auth_test_env

    # Crear usuario inicial con el flujo legado (sin Brevo aún)
    reg = await client.post(
        "/api/v1/auth/register",
        json={
            "full_name": "Diego Paredes",
            "email": "diego@finprice.pe",
            "password": "ClaveInicial123!",
        },
    )
    assert reg.status_code == 201

    monkeypatch.setattr(settings, "BREVO_API_KEY", "xkeysib-test-key")
    monkeypatch.setattr(settings, "BREVO_SENDER_EMAIL", "no-reply@finprice.pe")
    monkeypatch.setattr(settings, "OTP_EXPIRE_MINUTES", 10)

    sent_emails = []

    async def fake_send_otp_email(to_email: str, code: str, purpose: str, full_name=None) -> bool:
        sent_emails.append(
            {
                "to_email": to_email,
                "code": code,
                "purpose": purpose,
                "full_name": full_name,
            }
        )
        return True

    generic_msg = "Si el correo está registrado, te enviamos un código de 6 dígitos."

    with patch("app.api.v1.auth.send_otp_email", side_effect=fake_send_otp_email):
        # 1. Correo inexistente responde 200 genérico sin enviar correo
        fp_unknown = await client.post(
            "/api/v1/auth/forgot-password",
            json={"email": "noexiste@finprice.pe"},
        )
        assert fp_unknown.status_code == 200
        assert fp_unknown.json()["message"] == generic_msg
        assert len(sent_emails) == 0

        # 2. Correo registrado responde 200 genérico y envía OTP reset_password
        fp_ok = await client.post(
            "/api/v1/auth/forgot-password",
            json={"email": "diego@finprice.pe"},
        )
        assert fp_ok.status_code == 200
        assert fp_ok.json()["message"] == generic_msg
        assert len(sent_emails) == 1
        assert sent_emails[0]["purpose"] == "reset_password"
        reset_code = sent_emails[0]["code"]
        assert len(reset_code) == 6 and reset_code.isdigit()

        # 3. Segunda solicitud inmediata dentro de 60s respeta cooldown (no envía segundo correo)
        fp_cooldown = await client.post(
            "/api/v1/auth/forgot-password",
            json={"email": "diego@finprice.pe"},
        )
        assert fp_cooldown.status_code == 200
        assert fp_cooldown.json()["message"] == generic_msg
        assert len(sent_emails) == 1

        # 4. Nueva contraseña < 8 caracteres -> 422
        reset_short_pw = await client.post(
            "/api/v1/auth/reset-password",
            json={
                "email": "diego@finprice.pe",
                "code": reset_code,
                "new_password": "123",
            },
        )
        assert reset_short_pw.status_code == 422

        # 5. Código incorrecto -> 400 e incrementa attempts
        bad_code = "000000" if reset_code != "000000" else "999999"
        reset_bad_code = await client.post(
            "/api/v1/auth/reset-password",
            json={
                "email": "diego@finprice.pe",
                "code": bad_code,
                "new_password": "NuevaClaveSegura456!",
            },
        )
        assert reset_bad_code.status_code == 400

        async with SessionMaker() as s:
            otp_row = (
                await s.execute(
                    select(EmailOtp)
                    .where(
                        EmailOtp.email == "diego@finprice.pe",
                        EmailOtp.purpose == "reset_password",
                    )
                )
            ).scalar_one()
            assert otp_row.attempts == 1

        # 6. OTP válido cambia contraseña, marca email_verified=True y used_at
        reset_ok = await client.post(
            "/api/v1/auth/reset-password",
            json={
                "email": "diego@finprice.pe",
                "code": reset_code,
                "new_password": "NuevaClaveSegura456!",
            },
        )
        assert reset_ok.status_code == 200

        async with SessionMaker() as s:
            otp_after = (
                await s.execute(
                    select(EmailOtp)
                    .where(
                        EmailOtp.email == "diego@finprice.pe",
                        EmailOtp.purpose == "reset_password",
                    )
                )
            ).scalar_one()
            assert otp_after.used_at is not None
            user_after = (
                await s.execute(select(User).where(User.email == "diego@finprice.pe"))
            ).scalar_one()
            assert user_after.email_verified is True

        # 7. Rechaza clave anterior (401) y permite login con la nueva clave (200)
        login_old = await client.post(
            "/api/v1/auth/login",
            json={"email": "diego@finprice.pe", "password": "ClaveInicial123!"},
        )
        assert login_old.status_code == 401

        login_new = await client.post(
            "/api/v1/auth/login",
            json={"email": "diego@finprice.pe", "password": "NuevaClaveSegura456!"},
        )
        assert login_new.status_code == 200
        assert login_new.json()["access_token"].count(".") == 2

        # 8. Reutilizar el OTP de reset ya consumido -> 400
        reset_reuse = await client.post(
            "/api/v1/auth/reset-password",
            json={
                "email": "diego@finprice.pe",
                "code": reset_code,
                "new_password": "OtraClaveMas789!",
            },
        )
        assert reset_reuse.status_code == 400


@pytest.mark.asyncio
async def test_otp_failure_rollback_unverified_reset_and_account_cleanup(auth_test_env, monkeypatch):
    client, SessionMaker, _ = auth_test_env
    monkeypatch.setattr(settings, "BREVO_API_KEY", "xkeysib-test-key")
    monkeypatch.setattr(settings, "BREVO_SENDER_EMAIL", "no-reply@finprice.pe")
    monkeypatch.setattr(settings, "OTP_EXPIRE_MINUTES", 10)

    # 1. Si falla Brevo al registrar -> 503 y elimina OTP para no bloquear resend inmediato
    with patch("app.api.v1.auth.send_otp_email", return_value=False):
        r_fail = await client.post(
            "/api/v1/auth/register",
            json={
                "full_name": "Elena Vega",
                "email": "elena@finprice.pe",
                "password": "ClaveElena123!",
            },
        )
        assert r_fail.status_code == 503

    async with SessionMaker() as s:
        otps_after_fail = (
            await s.execute(select(EmailOtp).where(EmailOtp.email == "elena@finprice.pe"))
        ).scalars().all()
        assert len(otps_after_fail) == 0

    sent_emails = []

    async def capture_send(to_email: str, code: str, purpose: str, full_name=None) -> bool:
        sent_emails.append({"to_email": to_email, "code": code, "purpose": purpose})
        return True

    with patch("app.api.v1.auth.send_otp_email", side_effect=capture_send):
        # 2. Reenvío inmediato funciona porque no quedó OTP bloqueando el cooldown
        r_resend = await client.post(
            "/api/v1/auth/resend-verification",
            json={"email": "elena@finprice.pe"},
        )
        assert r_resend.status_code == 200
        assert len(sent_emails) == 1
        assert sent_emails[0]["purpose"] == "verify_email"

        # 3. Cuenta aún sin verificar hace forgot-password + reset-password -> marca email_verified=True
        r_fp = await client.post(
            "/api/v1/auth/forgot-password",
            json={"email": "elena@finprice.pe"},
        )
        assert r_fp.status_code == 200
        assert len(sent_emails) == 2
        assert sent_emails[1]["purpose"] == "reset_password"
        reset_code = sent_emails[1]["code"]

        r_rp = await client.post(
            "/api/v1/auth/reset-password",
            json={
                "email": "elena@finprice.pe",
                "code": reset_code,
                "new_password": "ClaveElenaNueva123!",
            },
        )
        assert r_rp.status_code == 200

        # Verificar que el OTP de verify_email pendiente también quedó invalidado
        async with SessionMaker() as s:
            verify_otps = (
                await s.execute(
                    select(EmailOtp).where(
                        EmailOtp.email == "elena@finprice.pe",
                        EmailOtp.purpose == "verify_email",
                    )
                )
            ).scalars().all()
            assert len(verify_otps) == 1
            assert verify_otps[0].used_at is not None

        # 4. Login funciona con la nueva contraseña y DELETE /me limpia email_otps
        r_login = await client.post(
            "/api/v1/auth/login",
            json={"email": "elena@finprice.pe", "password": "ClaveElenaNueva123!"},
        )
        assert r_login.status_code == 200
        token = r_login.json()["access_token"]

        r_del = await client.delete(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert r_del.status_code == 200

        async with SessionMaker() as s:
            remaining_otps = (
                await s.execute(select(EmailOtp).where(EmailOtp.email == "elena@finprice.pe"))
            ).scalars().all()
            assert len(remaining_otps) == 0


def _assert_429_rate_limit(resp: httpx.Response) -> int:
    assert resp.status_code == 429
    assert "Retry-After" in resp.headers
    retry_after = int(resp.headers["Retry-After"])
    assert retry_after >= 1
    detail = resp.json()["detail"]
    assert detail.startswith("Demasiados intentos. Espera ")
    assert detail.endswith("antes de volver a intentarlo.")
    assert (" minuto " in detail) or (" minutos " in detail)
    return retry_after


@pytest.mark.asyncio
async def test_rate_limiter_extract_client_ip_and_sliding_window_behavior():
    # 1. Extracción de IP real desde X-Forwarded-For / X-Real-IP / client.host
    req_xff = SimpleNamespace(
        headers={"X-Forwarded-For": "203.0.113.45, 10.0.0.1, 172.16.0.2"},
        client=SimpleNamespace(host="127.0.0.1"),
    )
    assert extract_client_ip(req_xff) == "203.0.113.45"

    req_xff_dirty = SimpleNamespace(
        headers={"X-Forwarded-For": "unknown, invalid-ip, 198.51.100.12:443, 10.0.0.1"},
        client=SimpleNamespace(host="127.0.0.1"),
    )
    assert extract_client_ip(req_xff_dirty) == "198.51.100.12"

    req_ipv6 = SimpleNamespace(
        headers={"X-Forwarded-For": "[2001:db8::1]:8443, 10.0.0.1"},
        client=SimpleNamespace(host="127.0.0.1"),
    )
    assert extract_client_ip(req_ipv6) == "2001:db8::1"

    req_real_ip = SimpleNamespace(
        headers={"X-Real-IP": "192.0.2.88"},
        client=SimpleNamespace(host="127.0.0.1"),
    )
    assert extract_client_ip(req_real_ip) == "192.0.2.88"

    req_client = SimpleNamespace(headers={}, client=SimpleNamespace(host="198.51.100.7"))
    assert extract_client_ip(req_client) == "198.51.100.7"

    req_none = SimpleNamespace(headers={}, client=None)
    assert extract_client_ip(req_none) == "127.0.0.1"

    # 2. Mensajes en español y expiración por ventana deslizante
    assert format_rate_limit_message(45) == "Demasiados intentos. Espera 1 minuto antes de volver a intentarlo."
    assert format_rate_limit_message(61) == "Demasiados intentos. Espera 2 minutos antes de volver a intentarlo."

    clock_t = [1000.0]
    limiter = SlidingWindowRateLimiter(clock=lambda: clock_t[0])
    assert limiter.check_and_record_many((("k1", 2, 60),))[0] is True
    clock_t[0] = 1010.0
    assert limiter.check_and_record_many((("k1", 2, 60),))[0] is True
    allowed, retry_after = limiter.check_and_record_many((("k1", 2, 60),))
    assert allowed is False
    assert retry_after == 50

    clock_t[0] = 1060.1
    assert limiter.check_and_record_many((("k1", 2, 60),))[0] is True

    # 3. Seguridad concurrente asyncio + reset_rate_limits()
    async def _hit_once():
        return auth_rate_limiter.check_and_record_many((("concurrent_k", 10, 60),))[0]

    reset_rate_limits()
    results = await asyncio.gather(*[_hit_once() for _ in range(20)])
    assert results.count(True) == 10
    assert results.count(False) == 10
    reset_rate_limits()
    assert auth_rate_limiter.check("concurrent_k", limit=10, window_seconds=60)[0] is True
    reset_rate_limits()


@pytest.mark.asyncio
async def test_otp_send_rate_limits_by_email_and_ip(auth_test_env, monkeypatch):
    client, SessionMaker, _ = auth_test_env
    monkeypatch.setattr(settings, "BREVO_API_KEY", "xkeysib-test-key")
    monkeypatch.setattr(settings, "BREVO_SENDER_EMAIL", "no-reply@finprice.pe")
    monkeypatch.setattr(settings, "OTP_EXPIRE_MINUTES", 10)

    clock_t = [10_000.0]
    monkeypatch.setattr(auth_rate_limiter, "_clock", lambda: clock_t[0])

    sent_emails = []

    async def fake_send_otp(to_email: str, code: str, purpose: str, full_name=None) -> bool:
        sent_emails.append({"to_email": to_email, "code": code, "purpose": purpose})
        return True

    async def _backdate_user_otps(email: str, seconds: int = 65) -> None:
        async with SessionMaker() as s:
            rows = (
                await s.execute(select(EmailOtp).where(EmailOtp.email == email))
            ).scalars().all()
            back = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=seconds)
            for row in rows:
                row.created_at = back
            await s.commit()

    with patch("app.api.v1.auth.send_otp_email", side_effect=fake_send_otp):
        headers_ip_a = {"X-Forwarded-For": "203.0.113.10, 10.0.0.1"}
        reg = await client.post(
            "/api/v1/auth/register",
            headers=headers_ip_a,
            json={
                "full_name": "Usuario Rate",
                "email": "rl-otp@finprice.pe",
                "password": "Password123!",
            },
        )
        assert reg.status_code == 201
        await _backdate_user_otps("rl-otp@finprice.pe")

        # 3 envíos permitidos por correo cada 15 min (mezclando resend-verification y forgot-password)
        r1 = await client.post(
            "/api/v1/auth/resend-verification",
            headers=headers_ip_a,
            json={"email": "rl-otp@finprice.pe"},
        )
        assert r1.status_code == 200

        r2 = await client.post(
            "/api/v1/auth/forgot-password",
            headers=headers_ip_a,
            json={"email": "RL-OTP@FINPRICE.PE"},
        )
        assert r2.status_code == 200

        await _backdate_user_otps("rl-otp@finprice.pe")
        r3 = await client.post(
            "/api/v1/auth/resend-verification",
            headers=headers_ip_a,
            json={"email": "rl-otp@finprice.pe"},
        )
        assert r3.status_code == 200

        # 4to envío por correo en < 15 min -> 429 (incluso desde otra IP)
        await _backdate_user_otps("rl-otp@finprice.pe")
        r4_blocked = await client.post(
            "/api/v1/auth/forgot-password",
            headers={"X-Forwarded-For": "203.0.113.11"},
            json={"email": "rl-otp@finprice.pe"},
        )
        _assert_429_rate_limit(r4_blocked)

        # Avanzar 16 min (expira ventana 15m, sigue dentro de 1h): permite envíos #4 y #5
        clock_t[0] += 16 * 60
        await _backdate_user_otps("rl-otp@finprice.pe")
        r4_ok = await client.post(
            "/api/v1/auth/resend-verification",
            headers=headers_ip_a,
            json={"email": "rl-otp@finprice.pe"},
        )
        assert r4_ok.status_code == 200

        await _backdate_user_otps("rl-otp@finprice.pe")
        r5_ok = await client.post(
            "/api/v1/auth/forgot-password",
            headers=headers_ip_a,
            json={"email": "rl-otp@finprice.pe"},
        )
        assert r5_ok.status_code == 200

        # 6to envío en la misma hora -> 429 (máximo 5 por correo cada hora)
        await _backdate_user_otps("rl-otp@finprice.pe")
        r6_blocked = await client.post(
            "/api/v1/auth/resend-verification",
            headers={"X-Forwarded-For": "203.0.113.12"},
            json={"email": "rl-otp@finprice.pe"},
        )
        _assert_429_rate_limit(r6_blocked)

        # Límite de 10 envíos por IP cada hora (rotando correos distintos)
        headers_ip_flood = {"X-Forwarded-For": "203.0.113.77, 10.0.0.5"}
        for idx in range(10):
            r_ip = await client.post(
                "/api/v1/auth/forgot-password",
                headers=headers_ip_flood,
                json={"email": f"ipflood{idx}@finprice.pe"},
            )
            assert r_ip.status_code == 200

        r_ip_blocked = await client.post(
            "/api/v1/auth/forgot-password",
            headers=headers_ip_flood,
            json={"email": "ipflood10@finprice.pe"},
        )
        _assert_429_rate_limit(r_ip_blocked)

        # Otra IP distinta no queda bloqueada
        r_other_ip = await client.post(
            "/api/v1/auth/forgot-password",
            headers={"X-Forwarded-For": "203.0.113.78"},
            json={"email": "ipflood10@finprice.pe"},
        )
        assert r_other_ip.status_code == 200


@pytest.mark.asyncio
async def test_otp_verify_rate_limits_by_email_ip_and_5th_fail_invalidation(auth_test_env, monkeypatch):
    client, SessionMaker, _ = auth_test_env
    monkeypatch.setattr(settings, "BREVO_API_KEY", "xkeysib-test-key")
    monkeypatch.setattr(settings, "BREVO_SENDER_EMAIL", "no-reply@finprice.pe")
    monkeypatch.setattr(settings, "OTP_EXPIRE_MINUTES", 10)

    sent_emails = []

    async def fake_send_otp(to_email: str, code: str, purpose: str, full_name=None) -> bool:
        sent_emails.append({"to_email": to_email, "code": code, "purpose": purpose})
        return True

    with patch("app.api.v1.auth.send_otp_email", side_effect=fake_send_otp):
        reg = await client.post(
            "/api/v1/auth/register",
            headers={"X-Forwarded-For": "198.51.100.10"},
            json={
                "full_name": "Usuario Verify RL",
                "email": "verify-rl@finprice.pe",
                "password": "Password123!",
            },
        )
        assert reg.status_code == 201
        code1 = sent_emails[-1]["code"]
        wrong1 = "000000" if code1 != "000000" else "999999"

        # 5 fallos invalidan el código 1 explícitamente (used_at != None)
        for _ in range(5):
            r_fail = await client.post(
                "/api/v1/auth/verify-email",
                headers={"X-Forwarded-For": "198.51.100.10"},
                json={"email": "verify-rl@finprice.pe", "code": wrong1},
            )
            assert r_fail.status_code == 400

        async with SessionMaker() as s:
            otp1 = (
                await s.execute(
                    select(EmailOtp).where(EmailOtp.email == "verify-rl@finprice.pe")
                )
            ).scalar_one()
            assert otp1.attempts == 5
            assert otp1.used_at is not None
            otp1.created_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=65)
            await s.commit()

        # Reenviar código 2 y fallar 3 veces más (total 8 fallos por correo en 15 min)
        r_resend = await client.post(
            "/api/v1/auth/resend-verification",
            headers={"X-Forwarded-For": "198.51.100.11"},
            json={"email": "verify-rl@finprice.pe"},
        )
        assert r_resend.status_code == 200
        code2 = sent_emails[-1]["code"]
        wrong2 = "111111" if code2 != "111111" else "888888"

        for _ in range(3):
            r_fail2 = await client.post(
                "/api/v1/auth/verify-email",
                headers={"X-Forwarded-For": "198.51.100.11"},
                json={"email": "verify-rl@finprice.pe", "code": wrong2},
            )
            assert r_fail2.status_code == 400

        # 9no intento por correo en 15m -> 429 incluso con IP nueva y el código 2 correcto
        r_email_blocked = await client.post(
            "/api/v1/auth/verify-email",
            headers={"X-Forwarded-For": "198.51.100.12"},
            json={"email": "VERIFY-RL@FINPRICE.PE", "code": code2},
        )
        _assert_429_rate_limit(r_email_blocked)

        # Límite de 15 intentos por IP cada 15m rotando correos distintos
        ip_rot = {"X-Forwarded-For": "198.51.100.99, 10.0.0.2"}
        for idx in range(15):
            endpoint = "/api/v1/auth/verify-email" if idx % 2 == 0 else "/api/v1/auth/reset-password"
            body = {"email": f"rot{idx}@finprice.pe", "code": "123456"}
            if endpoint.endswith("reset-password"):
                body["new_password"] = "NuevaClave123!"
            r_rot = await client.post(endpoint, headers=ip_rot, json=body)
            assert r_rot.status_code == 400

        r_ip_blocked = await client.post(
            "/api/v1/auth/reset-password",
            headers=ip_rot,
            json={
                "email": "rot15@finprice.pe",
                "code": "123456",
                "new_password": "NuevaClave123!",
            },
        )
        _assert_429_rate_limit(r_ip_blocked)


@pytest.mark.asyncio
async def test_register_and_login_rate_limits(auth_test_env):
    client, _, _ = auth_test_env

    ip_reg = {"X-Forwarded-For": "198.51.100.50, 10.0.0.1"}
    for idx in range(5):
        r_reg = await client.post(
            "/api/v1/auth/register",
            headers=ip_reg,
            json={
                "full_name": f"Usuario Reg {idx}",
                "email": f"reguser{idx}@finprice.pe",
                "password": "Password123!",
            },
        )
        assert r_reg.status_code == 201

    # 6to registro desde la misma IP en la misma hora -> 429
    r_reg_blocked = await client.post(
        "/api/v1/auth/register",
        headers=ip_reg,
        json={
            "full_name": "Usuario Excedido",
            "email": "reguser5@finprice.pe",
            "password": "Password123!",
        },
    )
    _assert_429_rate_limit(r_reg_blocked)

    # Registro desde otra IP sigue funcionando
    r_reg_other_ip = await client.post(
        "/api/v1/auth/register",
        headers={"X-Forwarded-For": "198.51.100.51"},
        json={
            "full_name": "Usuario Otra IP",
            "email": "reguser5@finprice.pe",
            "password": "Password123!",
        },
    )
    assert r_reg_other_ip.status_code == 201

    # Logins exitosos no son penalizados y resetean fallos previos
    ip_login = {"X-Forwarded-For": "198.51.100.60"}
    for _ in range(5):
        r_ok = await client.post(
            "/api/v1/auth/login",
            headers=ip_login,
            json={"email": "reguser0@finprice.pe", "password": "Password123!"},
        )
        assert r_ok.status_code == 200

    for _ in range(4):
        r_fail = await client.post(
            "/api/v1/auth/login",
            headers=ip_login,
            json={"email": "reguser0@finprice.pe", "password": "WrongPassword!"},
        )
        assert r_fail.status_code == 401

    r_reset_ok = await client.post(
        "/api/v1/auth/login",
        headers=ip_login,
        json={"email": "reguser0@finprice.pe", "password": "Password123!"},
    )
    assert r_reset_ok.status_code == 200

    # 10 intentos fallidos por combinación IP/correo cada 15m -> 11vo bloqueado con 429
    for idx in range(10):
        target_email = "REGUSER0@FINPRICE.PE" if idx % 2 == 0 else "reguser0@finprice.pe"
        r_bad = await client.post(
            "/api/v1/auth/login",
            headers=ip_login,
            json={"email": target_email, "password": "WrongPassword!"},
        )
        assert r_bad.status_code == 401

    r_login_blocked = await client.post(
        "/api/v1/auth/login",
        headers=ip_login,
        json={"email": "reguser0@finprice.pe", "password": "Password123!"},
    )
    _assert_429_rate_limit(r_login_blocked)

    # Mismo correo desde otra IP y otro correo desde la misma IP siguen permitidos
    r_diff_ip = await client.post(
        "/api/v1/auth/login",
        headers={"X-Forwarded-For": "198.51.100.61"},
        json={"email": "reguser0@finprice.pe", "password": "Password123!"},
    )
    assert r_diff_ip.status_code == 200

    r_diff_email = await client.post(
        "/api/v1/auth/login",
        headers=ip_login,
        json={"email": "reguser1@finprice.pe", "password": "Password123!"},
    )
    assert r_diff_email.status_code == 200


@pytest.mark.asyncio
async def test_subscription_emails_brevo_activation_and_cancellation(monkeypatch, caplog):
    from app.services.email_service import (
        send_subscription_activated_email,
        send_subscription_cancelled_email,
    )

    secret_key = "xkeysib-sub-email-secret-999"
    monkeypatch.setattr(settings, "BREVO_API_KEY", secret_key)
    monkeypatch.setattr(settings, "BREVO_SENDER_EMAIL", None)
    monkeypatch.setattr(settings, "BREVO_SENDER_NAME", "FinPrice")

    with caplog.at_level("WARNING"):
        missing_ok = await send_subscription_activated_email(
            to_email="sub@finprice.pe",
            full_name="Sofía",
            payment_method="card",
            amount_pen="10.00",
        )
    assert missing_ok is False
    assert secret_key not in caplog.text
    assert "BREVO_SENDER_EMAIL" in caplog.text

    monkeypatch.setattr(settings, "BREVO_SENDER_EMAIL", "no-reply@finprice.pe")
    sent_payloads = []

    async def fake_brevo_post(self, url, headers=None, json=None, **kwargs):
        sent_payloads.append({"url": url, "headers": headers, "json": json})
        return httpx.Response(201, json={"messageId": f"<sub-mail-{len(sent_payloads)}@brevo>"})

    exp_dt = datetime(2027, 1, 15, 17, 30, 0)
    with patch.object(httpx.AsyncClient, "post", new=fake_brevo_post):
        act_card_ok = await send_subscription_activated_email(
            to_email="sofia@finprice.pe",
            full_name="Sofía",
            payment_method="card",
            amount_pen="10.00",
            expires_at=exp_dt,
            operation_id="preapp_sofia_001",
            auto_renew=True,
            is_renewal=False,
            card_brand="visa",
            card_last4="4242",
        )
        act_yape_ok = await send_subscription_activated_email(
            to_email="sofia@finprice.pe",
            full_name="Sofía",
            payment_method="yape",
            amount_pen="10.00",
            expires_at=exp_dt,
            operation_id="PAY_YAPE_001",
            auto_renew=False,
            is_renewal=False,
        )
        cancel_ok = await send_subscription_cancelled_email(
            to_email="sofia@finprice.pe",
            full_name="Sofía",
            expires_at=exp_dt,
            reason="Cambio de planes",
        )

    assert act_card_ok is True
    assert act_yape_ok is True
    assert cancel_ok is True
    assert len(sent_payloads) == 3

    for item in sent_payloads:
        assert item["url"] == BREVO_SMTP_EMAIL_URL
        assert item["headers"]["api-key"] == secret_key
        assert item["json"]["to"] == [{"email": "sofia@finprice.pe"}]

    card_html = sent_payloads[0]["json"]["htmlContent"]
    assert "S/ 10.00" in card_html
    assert "Tarjeta recurrente mensual" in card_html
    assert "4242" in card_html
    assert "preapp_sofia_001" in card_html
    assert "15/01/2027" in card_html

    yape_html = sent_payloads[1]["json"]["htmlContent"]
    assert "S/ 10.00" in yape_html
    assert "Yape (pago único por 30 días)" in yape_html
    assert "PAY_YAPE_001" in yape_html

    cancel_html = sent_payloads[2]["json"]["htmlContent"]
    assert "15/01/2027" in cancel_html
    assert "No se realizarán más cobros automáticos" in cancel_html

