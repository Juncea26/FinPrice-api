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
from datetime import datetime, timedelta, timezone
import uuid
from unittest.mock import patch

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import inspect, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.auth import create_access_token, hash_password, verify_password
from app.core.config import settings
from app.core.database import Base, _ensure_new_columns, get_read_db, get_write_db
from app.core.security import rate_limiter
from app.models.entities import (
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
    rate_limiter.reset()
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
        catalog_service.invalidate_cache()
        await test_engine.dispose()


@pytest.mark.asyncio
async def test_init_db_creates_new_tables_idempotently(auth_test_env):
    _, _, test_engine = auth_test_env
    async with test_engine.begin() as conn:
        table_names = await conn.run_sync(lambda c: set(inspect(c).get_table_names()))

    assert {"users", "subscriptions", "payment_transactions", "subscription_feedback"}.issubset(
        table_names
    )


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
    assert user["subscription_status"] == "active"
    assert user["subscription_expires_at"] is None
    assert user["has_active_pro"] is False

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
        assert db_sub.status == "active"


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

        # 5. Vincular google_sub a usuario previamente registrado por correo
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

        r_linked = await client.post(
            "/api/v1/auth/google",
            json={"id_token": "link_existing_email_token"},
        )
        assert r_linked.status_code == 200
        assert r_linked.json()["user"]["id"] == existing_id
        assert r_linked.json()["user"]["avatar_url"] == "https://lh3.googleusercontent.com/a/linked.png"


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

    # 3. POST /api/v1/subscriptions/cancel -> guarda feedback y marca canceled / auto_renew=False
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
    assert c_data["status"] == "canceled"
    assert c_data["subscription_status"] == "canceled"
    assert c_data["plan"] == "pro"
    assert c_data["auto_renew"] is False
    assert c_data["has_active_pro"] is True  # conserva acceso hasta expires_at
    assert c_data["expires_at"] == future_exp.isoformat()
    feedback_id = c_data["feedback_id"]

    async with SessionMaker() as s:
        fb = (
            await s.execute(select(SubscriptionFeedback).where(SubscriptionFeedback.id == feedback_id))
        ).scalar_one()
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
