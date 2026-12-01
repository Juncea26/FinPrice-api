"""
Pruebas unitarias e integrales (sobre SQLite temporal aislado) para:
1. Creación idempotente de tablas `user_devices` y `user_favorites` y sus índices/restricciones.
2. Endpoints autenticados `/api/v1/users/me/*` (401 sin JWT, registro/reasignación de token FCM
   entre Cuenta A y Cuenta B, borrado al logout por query y body, limpieza al eliminar cuenta).
3. Sincronización de favoritos (`PUT`/`GET /api/v1/users/me/favorites`) con inicialización de
   `baseline_price` desde el mejor precio en vivo y preservación de baseline existente.
4. Ciclo completo de precios en `orchestrator.run_scheduled_price_update` con FCM HTTP v1 mockeado:
   - `499 -> 399`: envía push FCM v1 con `android.priority=HIGH`, canal y payload `data` completo.
   - `399 -> 459`: sube `baseline_price` silenciosamente sin push.
   - `459 -> 429`: envía push FCM v1 (`old_price=459`, `new_price=429`, `drop_amount=30`).
   - `429 -> 419`: bajada de S/ 10 (< S/ 20 y < 3%) acumula sin push manteniendo `baseline_price=429`;
     luego `419 -> 404` acumula S/ 25 (5.83%) y envía push.
   - `2000 -> 1970`: bajada de S/ 30 pero 1.5% (< 3%) no envía push.
5. Limpieza automática de tokens `UNREGISTERED` / `404` en `user_devices`.
6. No-op limpio cuando `FIREBASE_SERVICE_ACCOUNT_JSON` está vacío o malformado.
7. Endpoint `POST /api/v1/users/me/fcm-test` (404 sin dispositivo, 200 no-op, 200 push y rate limit 429).
8. Firma OAuth2 ligera con `google-auth` + transporte `httpx` (sin `requests`).
"""
import json
from typing import Any, Dict, List, Tuple
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
import httpx
from httpx import ASGITransport, AsyncClient
import pytest
import pytest_asyncio
from sqlalchemy import inspect, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.collectors import orchestrator as orchestrator_mod
from app.collectors.orchestrator import orchestrator
from app.core.config import settings
from app.core.database import Base, _ensure_new_columns, get_read_db, get_write_db
from app.core.rate_limiter import reset_rate_limits
from app.core.security import rate_limiter
from app.models.entities import ProductEntity, StoreOfferEntity, UserDevice, UserFavorite
from app.services.catalog_service import catalog_service
from app.services.fcm_service import (
    FCM_ANDROID_CHANNEL_ID,
    evaluate_and_send_favorite_price_drops,
    get_fcm_access_token,
    is_fcm_configured,
    reset_fcm_credentials_cache,
    send_fcm_push,
)
from main import app


def _build_test_service_account_json(project_id: str = "finprice-test-project") -> str:
    """Genera una clave privada RSA efímera y un JSON de cuenta de servicio válido para pruebas."""
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    return json.dumps(
        {
            "type": "service_account",
            "project_id": project_id,
            "private_key_id": "test-key-id-001",
            "private_key": pem,
            "client_email": f"fcm-sender@{project_id}.iam.gserviceaccount.com",
            "client_id": "123456789012345678901",
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
        }
    )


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
async def fcm_test_env(tmp_path, monkeypatch):
    """BD SQLite temporal aislada con dependencias FastAPI sobreescritas y caché limpia."""
    db_file = tmp_path / "fcm_notifications.db"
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
        # Idempotencia de migración en segunda pasada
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

    monkeypatch.setattr(settings, "JWT_SECRET_KEY", "test_jwt_secret_fcm_2026")
    monkeypatch.setattr(settings, "JWT_EXPIRE_DAYS", 30)
    monkeypatch.setattr(settings, "BREVO_API_KEY", None)
    monkeypatch.setattr(settings, "BREVO_SENDER_EMAIL", None)
    monkeypatch.setattr(settings, "FIREBASE_SERVICE_ACCOUNT_JSON", "")
    monkeypatch.setattr(settings, "ENABLE_AUTO_CATEGORY_DISCOVERY", False)

    rate_limiter.reset()
    reset_rate_limits()
    reset_fcm_credentials_cache()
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
        reset_fcm_credentials_cache()
        catalog_service.invalidate_cache()
        await test_engine.dispose()


@pytest.mark.asyncio
async def test_fcm_tables_and_indexes_created_idempotently(fcm_test_env):
    _, _, test_engine = fcm_test_env
    async with test_engine.begin() as conn:
        tables = await conn.run_sync(lambda c: set(inspect(c).get_table_names()))
        dev_cols = await conn.run_sync(
            lambda c: {col["name"] for col in inspect(c).get_columns("user_devices")}
        )
        fav_cols = await conn.run_sync(
            lambda c: {col["name"] for col in inspect(c).get_columns("user_favorites")}
        )
        dev_indexes = await conn.run_sync(
            lambda c: {idx["name"] for idx in inspect(c).get_indexes("user_devices")}
        )
        fav_indexes = await conn.run_sync(
            lambda c: {idx["name"] for idx in inspect(c).get_indexes("user_favorites")}
        )

    assert {"user_devices", "user_favorites"}.issubset(tables)
    assert {"id", "user_id", "fcm_token", "platform", "notifications_enabled", "updated_at"}.issubset(dev_cols)
    assert {"id", "user_id", "product_id", "baseline_price", "last_notified_price", "updated_at"}.issubset(fav_cols)
    assert "ix_user_devices_fcm_token" in dev_indexes
    assert "uq_user_favorites_user_product" in fav_indexes


@pytest.mark.asyncio
async def test_fcm_token_registration_reassignment_isolation_and_logout_delete(fcm_test_env):
    client, SessionMaker, _ = fcm_test_env

    # Todos los endpoints exigen Bearer JWT
    assert (await client.put("/api/v1/users/me/fcm-token", json={"fcm_token": "tok"})).status_code == 401
    assert (await client.delete("/api/v1/users/me/fcm-token?fcm_token=tok")).status_code == 401
    assert (await client.get("/api/v1/users/me/favorites")).status_code == 401
    assert (await client.put("/api/v1/users/me/favorites", json={"product_ids": []})).status_code == 401
    assert (await client.post("/api/v1/users/me/fcm-test")).status_code == 401

    tok_a, user_a_id = await _register_user(client, full_name="Cuenta A", email="cuentaa@finprice.pe")
    tok_b, user_b_id = await _register_user(client, full_name="Cuenta B", email="cuentab@finprice.pe")

    # Cuenta A registra el dispositivo
    shared_fcm_token = "fcm_device_pixel9_shared_001"
    res_a = await client.put(
        "/api/v1/users/me/fcm-token",
        headers={"Authorization": f"Bearer {tok_a}"},
        json={"fcm_token": shared_fcm_token, "notifications_enabled": True},
    )
    assert res_a.status_code == 200
    body_a = res_a.json()
    assert body_a["fcm_token"] == shared_fcm_token
    assert body_a["platform"] == "android"
    assert body_a["notifications_enabled"] is True

    async with SessionMaker() as s:
        devs = list((await s.execute(select(UserDevice))).scalars().all())
        assert len(devs) == 1
        assert devs[0].user_id == user_a_id

    # Cuenta B inicia sesión en el mismo celular y registra el mismo token -> reasignación estricta
    res_b = await client.put(
        "/api/v1/users/me/fcm-token",
        headers={"Authorization": f"Bearer {tok_b}"},
        json={"fcm_token": shared_fcm_token, "notifications_enabled": True},
    )
    assert res_b.status_code == 200

    async with SessionMaker() as s:
        devs = list((await s.execute(select(UserDevice))).scalars().all())
        assert len(devs) == 1
        assert devs[0].user_id == user_b_id
        assert devs[0].fcm_token == shared_fcm_token

    # Cuenta A NO puede borrar el token ahora asignado a Cuenta B
    del_by_a = await client.delete(
        f"/api/v1/users/me/fcm-token?fcm_token={shared_fcm_token}",
        headers={"Authorization": f"Bearer {tok_a}"},
    )
    assert del_by_a.status_code == 200
    assert del_by_a.json()["deleted"] is False

    async with SessionMaker() as s:
        assert len((await s.execute(select(UserDevice))).scalars().all()) == 1

    # Cuenta B cierra sesión y elimina el token vía query param
    del_by_b = await client.delete(
        f"/api/v1/users/me/fcm-token?fcm_token={shared_fcm_token}",
        headers={"Authorization": f"Bearer {tok_b}"},
    )
    assert del_by_b.status_code == 200
    assert del_by_b.json()["deleted"] is True

    async with SessionMaker() as s:
        assert (await s.execute(select(UserDevice))).scalars().all() == []

    # También soporta DELETE con body JSON
    second_token = "fcm_device_body_delete_002"
    assert (
        await client.put(
            "/api/v1/users/me/fcm-token",
            headers={"Authorization": f"Bearer {tok_a}"},
            json={"fcm_token": second_token, "notifications_enabled": False},
        )
    ).status_code == 200

    del_body_res = await client.request(
        "DELETE",
        "/api/v1/users/me/fcm-token",
        headers={"Authorization": f"Bearer {tok_a}"},
        json={"fcm_token": second_token},
    )
    assert del_body_res.status_code == 200
    assert del_body_res.json()["deleted"] is True

    # Al eliminar cuenta, también limpia UserDevice y UserFavorite residuales
    assert (
        await client.put(
            "/api/v1/users/me/fcm-token",
            headers={"Authorization": f"Bearer {tok_a}"},
            json={"fcm_token": "fcm_cleanup_on_delete_acct"},
        )
    ).status_code == 200
    assert (
        await client.put(
            "/api/v1/users/me/favorites",
            headers={"Authorization": f"Bearer {tok_a}"},
            json={"product_ids": ["prod_cleanup_x"]},
        )
    ).status_code == 200
    assert (
        await client.delete(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {tok_a}"},
        )
    ).status_code == 200

    async with SessionMaker() as s:
        assert (await s.execute(select(UserDevice).where(UserDevice.user_id == user_a_id))).scalars().all() == []
        assert (await s.execute(select(UserFavorite).where(UserFavorite.user_id == user_a_id))).scalars().all() == []


@pytest.mark.asyncio
async def test_favorites_sync_initializes_and_preserves_baseline_and_isolates_users(fcm_test_env):
    client, SessionMaker, _ = fcm_test_env

    # Sembrar productos reales con mejor precio en vivo
    async with SessionMaker() as s:
        s.add_all(
            [
                ProductEntity(
                    id="prod_fav_tab",
                    title="Samsung Galaxy Tab A11 64GB",
                    category="Tablets",
                    brand="Samsung",
                    best_price=499.0,
                    original_price=699.0,
                    best_store_name="Falabella",
                    best_store_url="https://www.falabella.com.pe/falabella-pe/product/1/tab/1",
                    discount_percentage=29,
                    available_stores_count=1,
                    image_url="https://media.falabella.com/tab.jpg",
                ),
                ProductEntity(
                    id="prod_fav_tv",
                    title="LG OLED evo 55 C6",
                    category="TVs",
                    brand="LG",
                    best_price=0.0,
                    original_price=4999.0,
                    best_store_name="Hiraoka",
                    best_store_url="https://hiraoka.com.pe/lg-oled-c6",
                    discount_percentage=0,
                    available_stores_count=1,
                    image_url="https://hiraoka.com.pe/lg.jpg",
                ),
                ProductEntity(
                    id="prod_fav_phone",
                    title="Apple iPhone 16 128GB",
                    category="Smartphones",
                    brand="Apple",
                    best_price=3299.0,
                    original_price=3999.0,
                    best_store_name="Falabella",
                    best_store_url="https://www.falabella.com.pe/falabella-pe/product/2/iphone/2",
                    discount_percentage=18,
                    available_stores_count=1,
                    image_url="https://media.falabella.com/iphone.jpg",
                ),
            ]
        )
        # Fallback a store_offers cuando best_price == 0
        s.add(
            StoreOfferEntity(
                product_id="prod_fav_tv",
                store_id="hiraoka",
                store_name="Hiraoka",
                price=4299.0,
                original_price=4999.0,
                offer_url="https://hiraoka.com.pe/lg-oled-c6",
                is_best_price=True,
            )
        )
        await s.commit()

    tok_a, _ = await _register_user(client, full_name="Ana", email="ana@finprice.pe")
    tok_b, _ = await _register_user(client, full_name="Bruno", email="bruno@finprice.pe")

    # Sincronización inicial (deduplica ids)
    sync_res = await client.put(
        "/api/v1/users/me/favorites",
        headers={"Authorization": f"Bearer {tok_a}"},
        json={"product_ids": ["prod_fav_tab", "prod_fav_tv", "prod_fav_tab"]},
    )
    assert sync_res.status_code == 200
    sync_data = sync_res.json()
    assert sync_data["product_ids"] == ["prod_fav_tab", "prod_fav_tv"]
    assert sync_data["count"] == 2
    by_id = {item["product_id"]: item for item in sync_data["favorites"]}
    assert by_id["prod_fav_tab"]["baseline_price"] == 499.0
    assert by_id["prod_fav_tv"]["baseline_price"] == 4299.0

    # El precio en BD de prod_fav_tab baja a 489, pero al re-sincronizar se preserva su baseline_price=499
    async with SessionMaker() as s:
        tab = (await s.execute(select(ProductEntity).where(ProductEntity.id == "prod_fav_tab"))).scalar_one()
        tab.best_price = 489.0
        await s.commit()

    resync = await client.put(
        "/api/v1/users/me/favorites",
        headers={"Authorization": f"Bearer {tok_a}"},
        json={"product_ids": ["prod_fav_tab", "prod_fav_phone"]},
    )
    assert resync.status_code == 200
    resync_data = resync.json()
    assert resync_data["product_ids"] == ["prod_fav_tab", "prod_fav_phone"]
    resync_by_id = {item["product_id"]: item for item in resync_data["favorites"]}
    assert resync_by_id["prod_fav_tab"]["baseline_price"] == 499.0
    assert resync_by_id["prod_fav_phone"]["baseline_price"] == 3299.0

    # GET devuelve los favoritos de A
    get_a = await client.get(
        "/api/v1/users/me/favorites",
        headers={"Authorization": f"Bearer {tok_a}"},
    )
    assert get_a.status_code == 200
    assert set(get_a.json()["product_ids"]) == {"prod_fav_tab", "prod_fav_phone"}

    # Cuenta B está aislada (vacía)
    get_b = await client.get(
        "/api/v1/users/me/favorites",
        headers={"Authorization": f"Bearer {tok_b}"},
    )
    assert get_b.status_code == 200
    assert get_b.json()["product_ids"] == []
    assert get_b.json()["count"] == 0


@pytest.mark.asyncio
async def test_post_cutoff_price_cycle_and_cumulative_threshold_via_orchestrator(
    fcm_test_env, monkeypatch
):
    client, SessionMaker, _ = fcm_test_env
    sa_json = _build_test_service_account_json(project_id="finprice-test-project")
    monkeypatch.setattr(settings, "FIREBASE_SERVICE_ACCOUNT_JSON", sa_json)

    # Sembrar producto de ciclo (499) y producto de precio alto (2000) para probar regla >= 3%
    async with SessionMaker() as s:
        s.add_all(
            [
                ProductEntity(
                    id="prod_cycle",
                    title="Audífonos Sony WH-1000XM5",
                    category="Audífonos",
                    brand="Sony",
                    best_price=499.0,
                    original_price=799.0,
                    best_store_name="Hiraoka",
                    best_store_url="https://hiraoka.com.pe/sony-xm5",
                    discount_percentage=38,
                    available_stores_count=1,
                    image_url="https://hiraoka.com.pe/media/xm5.jpg",
                ),
                ProductEntity(
                    id="prod_high",
                    title="Laptop Lenovo IdeaPad Slim 5",
                    category="Laptops",
                    brand="Lenovo",
                    best_price=2000.0,
                    original_price=2499.0,
                    best_store_name="Falabella",
                    best_store_url="https://www.falabella.com.pe/falabella-pe/product/9/lenovo/9",
                    discount_percentage=20,
                    available_stores_count=1,
                    image_url="https://media.falabella.com/lenovo.jpg",
                ),
            ]
        )
        await s.commit()

    tok_a, user_a_id = await _register_user(client, full_name="Usuario Activo", email="activo@finprice.pe")
    tok_c, _ = await _register_user(client, full_name="Usuario Silenciado", email="silenciado@finprice.pe")

    # Registrar dispositivos: A habilitado, C deshabilitado
    assert (
        await client.put(
            "/api/v1/users/me/fcm-token",
            headers={"Authorization": f"Bearer {tok_a}"},
            json={"fcm_token": "tok_user_a", "notifications_enabled": True},
        )
    ).status_code == 200
    assert (
        await client.put(
            "/api/v1/users/me/fcm-token",
            headers={"Authorization": f"Bearer {tok_c}"},
            json={"fcm_token": "tok_user_c_disabled", "notifications_enabled": False},
        )
    ).status_code == 200

    # Sincronizar favoritos
    assert (
        await client.put(
            "/api/v1/users/me/favorites",
            headers={"Authorization": f"Bearer {tok_a}"},
            json={"product_ids": ["prod_cycle", "prod_high"]},
        )
    ).status_code == 200
    assert (
        await client.put(
            "/api/v1/users/me/favorites",
            headers={"Authorization": f"Bearer {tok_c}"},
            json={"product_ids": ["prod_cycle"]},
        )
    ).status_code == 200

    sent_calls: List[Dict[str, Any]] = []
    oauth_calls: List[str] = []

    def fake_sync_oauth_request(self, method, url, **kwargs):
        oauth_calls.append(f"{method} {url}")
        return httpx.Response(
            200,
            json={"access_token": "ya29.mock_fcm_oauth_token", "expires_in": 3600, "token_type": "Bearer"},
        )

    async def fake_fcm_post(self, url, headers=None, json=None, **kwargs):
        sent_calls.append({"url": url, "headers": dict(headers or {}), "json": json})
        return httpx.Response(200, json={"name": f"projects/finprice-test-project/messages/msg_{len(sent_calls)}"})

    next_prices = {"prod_cycle": 499.0, "prod_high": 2000.0}

    async def fake_sync_catalog_products(
        session=None,
        on_cache_invalidate=None,
        only_stores=None,
        discover_missing_stores=False,
        session_factory=None,
    ):
        eff_factory = session_factory or orchestrator_mod.session_factory_from_session(session)
        async with eff_factory() as s:
            for pid, price_val in next_prices.items():
                p = (await s.execute(select(ProductEntity).where(ProductEntity.id == pid))).scalar_one()
                p.best_price = price_val
            await s.commit()
        return {"status": "success", "updated_products": len(next_prices)}

    monkeypatch.setattr(orchestrator, "sync_all_catalog_products", fake_sync_catalog_products)

    with patch.object(httpx.Client, "request", new=fake_sync_oauth_request), patch.object(
        httpx.AsyncClient, "post", new=fake_fcm_post
    ):
        # 1) Corte 1: 499 -> 399 (baja S/ 100 / 20.04% -> envía push FCM v1 solo a Cuenta A)
        next_prices["prod_cycle"] = 399.0
        res1 = await orchestrator.run_scheduled_price_update(session_factory=SessionMaker)
        assert res1["fcm_notifications"]["pushes_sent"] == 1
        assert len(sent_calls) == 1
        assert len(oauth_calls) == 1  # OAuth token se cachea entre llamadas

        req1 = sent_calls[0]
        assert req1["url"] == "https://fcm.googleapis.com/v1/projects/finprice-test-project/messages:send"
        assert req1["headers"]["Authorization"] == "Bearer ya29.mock_fcm_oauth_token"
        msg1 = req1["json"]["message"]
        assert msg1["token"] == "tok_user_a"
        assert msg1["android"]["priority"] == "HIGH"
        assert msg1["android"]["notification"]["channel_id"] == FCM_ANDROID_CHANNEL_ID
        assert "Sony WH-1000XM5" in msg1["notification"]["title"]
        assert msg1["data"]["product_id"] == "prod_cycle"
        assert msg1["data"]["product_name"] == "Audífonos Sony WH-1000XM5"
        assert msg1["data"]["store_name"] == "Hiraoka"
        assert msg1["data"]["old_price"] == "499.00"
        assert msg1["data"]["new_price"] == "399.00"
        assert msg1["data"]["drop_amount"] == "100.00"
        assert msg1["data"]["image_url"] == "https://hiraoka.com.pe/media/xm5.jpg"
        assert msg1["data"]["timestamp"]
        assert all(isinstance(v, str) for v in msg1["data"].values())

        async with SessionMaker() as s:
            fav1 = (
                await s.execute(
                    select(UserFavorite).where(
                        UserFavorite.user_id == user_a_id,
                        UserFavorite.product_id == "prod_cycle",
                    )
                )
            ).scalar_one()
            assert fav1.baseline_price == 399.0
            assert fav1.last_notified_price == 399.0

        # 2) Corte 2: sube a 459 -> actualiza baseline_price=459 silenciosamente sin push
        next_prices["prod_cycle"] = 459.0
        res2 = await orchestrator.run_scheduled_price_update(session_factory=SessionMaker)
        assert res2["fcm_notifications"]["pushes_sent"] == 0
        assert res2["fcm_notifications"]["baselines_raised"] == 1
        assert len(sent_calls) == 1

        async with SessionMaker() as s:
            fav2 = (
                await s.execute(
                    select(UserFavorite).where(
                        UserFavorite.user_id == user_a_id,
                        UserFavorite.product_id == "prod_cycle",
                    )
                )
            ).scalar_one()
            assert fav2.baseline_price == 459.0
            assert fav2.last_notified_price == 399.0

        # 3) Corte 3: baja a 429 (S/ 30 y 6.54% >= 3%) -> envía push
        next_prices["prod_cycle"] = 429.0
        res3 = await orchestrator.run_scheduled_price_update(session_factory=SessionMaker)
        assert res3["fcm_notifications"]["pushes_sent"] == 1
        assert len(sent_calls) == 2
        assert sent_calls[1]["json"]["message"]["data"]["old_price"] == "459.00"
        assert sent_calls[1]["json"]["message"]["data"]["new_price"] == "429.00"
        assert sent_calls[1]["json"]["message"]["data"]["drop_amount"] == "30.00"

        # 4) Corte 4: baja S/ 10 (429 -> 419) -> NO envía push, mantiene baseline=429
        #    También prod_high baja S/ 30 (2000 -> 1970, pero 1.5% < 3%) -> NO envía push
        next_prices["prod_cycle"] = 419.0
        next_prices["prod_high"] = 1970.0
        res4 = await orchestrator.run_scheduled_price_update(session_factory=SessionMaker)
        assert res4["fcm_notifications"]["pushes_sent"] == 0
        assert res4["fcm_notifications"]["accumulated_below_threshold"] == 2
        assert len(sent_calls) == 2

        async with SessionMaker() as s:
            fav4 = (
                await s.execute(
                    select(UserFavorite).where(
                        UserFavorite.user_id == user_a_id,
                        UserFavorite.product_id == "prod_cycle",
                    )
                )
            ).scalar_one()
            fav_high = (
                await s.execute(
                    select(UserFavorite).where(
                        UserFavorite.user_id == user_a_id,
                        UserFavorite.product_id == "prod_high",
                    )
                )
            ).scalar_one()
            assert fav4.baseline_price == 429.0
            assert fav_high.baseline_price == 2000.0

        # 5) Corte 5: baja adicional a 404 -> acumula S/ 25 (429 -> 404, 5.83% >= 3%) -> envía push
        next_prices["prod_cycle"] = 404.0
        res5 = await orchestrator.run_scheduled_price_update(session_factory=SessionMaker)
        assert res5["fcm_notifications"]["pushes_sent"] == 1
        assert len(sent_calls) == 3
        assert sent_calls[2]["json"]["message"]["data"]["old_price"] == "429.00"
        assert sent_calls[2]["json"]["message"]["data"]["new_price"] == "404.00"
        assert sent_calls[2]["json"]["message"]["data"]["drop_amount"] == "25.00"


@pytest.mark.asyncio
async def test_unregistered_fcm_tokens_auto_deleted_in_direct_and_batch_flows(
    fcm_test_env, monkeypatch
):
    client, SessionMaker, _ = fcm_test_env
    monkeypatch.setattr(settings, "FIREBASE_SERVICE_ACCOUNT_JSON", _build_test_service_account_json())

    async with SessionMaker() as s:
        s.add(
            ProductEntity(
                id="prod_unreg",
                title="Nintendo Switch OLED",
                category="Consolas",
                brand="Nintendo",
                best_price=999.0,
                original_price=1299.0,
                best_store_name="Ripley",
                best_store_url="https://simple.ripley.com.pe/switch-oled",
                discount_percentage=23,
                available_stores_count=1,
                image_url="https://rimage.ripley.com.pe/switch.jpg",
            )
        )
        await s.commit()

    tok_u, user_id = await _register_user(client, full_name="Unreg User", email="unreg@finprice.pe")
    assert (
        await client.put(
            "/api/v1/users/me/fcm-token",
            headers={"Authorization": f"Bearer {tok_u}"},
            json={"fcm_token": "tok_unreg_404"},
        )
    ).status_code == 200
    assert (
        await client.put(
            "/api/v1/users/me/fcm-token",
            headers={"Authorization": f"Bearer {tok_u}"},
            json={"fcm_token": "tok_valid_keep"},
        )
    ).status_code == 200
    assert (
        await client.put(
            "/api/v1/users/me/favorites",
            headers={"Authorization": f"Bearer {tok_u}"},
            json={"product_ids": ["prod_unreg"]},
        )
    ).status_code == 200

    # Establecer baseline más alto para disparar push en batch
    async with SessionMaker() as s:
        fav = (
            await s.execute(select(UserFavorite).where(UserFavorite.user_id == user_id))
        ).scalar_one()
        fav.baseline_price = 1200.0
        await s.commit()

    async def fake_fcm_post(self, url, headers=None, json=None, **kwargs):
        tok = (json or {}).get("message", {}).get("token")
        if tok == "tok_unreg_404":
            return httpx.Response(
                404,
                json={
                    "error": {
                        "code": 404,
                        "message": "Requested entity was not found.",
                        "status": "NOT_FOUND",
                        "details": [
                            {
                                "@type": "type.googleapis.com/google.firebase.fcm.v1.FcmError",
                                "errorCode": "UNREGISTERED",
                            }
                        ],
                    }
                },
            )
        if tok == "tok_unreg_direct_400":
            return httpx.Response(
                400,
                json={"error": {"code": 400, "status": "UNREGISTERED", "message": "Token expired"}},
            )
        return httpx.Response(200, json={"name": "projects/finprice-test-project/messages/ok_1"})

    with patch("app.services.fcm_service.get_fcm_access_token", return_value=("finprice-test-project", "mock_tok")), patch.object(
        httpx.AsyncClient, "post", new=fake_fcm_post
    ):
        batch_summary = await evaluate_and_send_favorite_price_drops(session_factory=SessionMaker)
        assert batch_summary["pushes_sent"] == 1
        assert batch_summary["pushes_failed"] == 1
        assert batch_summary["unregistered_removed"] == 1

        async with SessionMaker() as s:
            remaining = [
                d.fcm_token
                for d in (await s.execute(select(UserDevice).where(UserDevice.user_id == user_id))).scalars().all()
            ]
            assert remaining == ["tok_valid_keep"]

        # También probar limpieza directa en send_fcm_push
        assert (
            await client.put(
                "/api/v1/users/me/fcm-token",
                headers={"Authorization": f"Bearer {tok_u}"},
                json={"fcm_token": "tok_unreg_direct_400"},
            )
        ).status_code == 200

        direct_res = await send_fcm_push(
            token="tok_unreg_direct_400",
            title="Prueba",
            body="Cuerpo",
            data={"product_id": "prod_unreg"},
            session_factory=SessionMaker,
        )
        assert direct_res.ok is False
        assert direct_res.unregistered is True

        async with SessionMaker() as s:
            remaining_after = [
                d.fcm_token
                for d in (await s.execute(select(UserDevice).where(UserDevice.user_id == user_id))).scalars().all()
            ]
            assert remaining_after == ["tok_valid_keep"]


@pytest.mark.asyncio
async def test_fcm_empty_or_invalid_config_is_clean_noop(fcm_test_env, monkeypatch, caplog):
    _, SessionMaker, _ = fcm_test_env
    called = {"count": 0}

    async def fail_if_called(*args, **kwargs):
        called["count"] += 1
        raise AssertionError("No debe realizarse ninguna llamada HTTP cuando FCM está deshabilitado.")

    with patch.object(httpx.AsyncClient, "post", new=fail_if_called):
        # Caso 1: vacío
        monkeypatch.setattr(settings, "FIREBASE_SERVICE_ACCOUNT_JSON", "")
        reset_fcm_credentials_cache()
        assert is_fcm_configured() is False
        res_empty = await send_fcm_push("tok_123", "Título", "Cuerpo", {"product_id": "p1"})
        assert res_empty.ok is False
        assert res_empty.skipped is True

        # Caso 2: JSON inválido con secreto que NO debe filtrarse a logs
        secret_marker = "SUPER_PRIVATE_KEY_DO_NOT_LOG"
        monkeypatch.setattr(settings, "FIREBASE_SERVICE_ACCOUNT_JSON", f"{{invalid:{secret_marker}")
        reset_fcm_credentials_cache()
        with caplog.at_level("WARNING"):
            assert is_fcm_configured() is False
            res_bad = await send_fcm_push("tok_123", "Título", "Cuerpo", {"product_id": "p1"})
        assert res_bad.ok is False
        assert res_bad.skipped is True
        assert secret_marker not in caplog.text

        # Caso 3: batch post-corte sin errores
        summary = await evaluate_and_send_favorite_price_drops(session_factory=SessionMaker)
        assert summary["pushes_sent"] == 0

    assert called["count"] == 0


@pytest.mark.asyncio
async def test_fcm_test_endpoint_and_rate_limit(fcm_test_env, monkeypatch):
    client, _, _ = fcm_test_env
    tok, user_id = await _register_user(client, full_name="Tester Push", email="testerpush@finprice.pe")

    # Sin dispositivo registrado -> 404
    no_dev = await client.post(
        "/api/v1/users/me/fcm-test",
        headers={"Authorization": f"Bearer {tok}"},
    )
    assert no_dev.status_code == 404

    # Registrar dispositivo
    assert (
        await client.put(
            "/api/v1/users/me/fcm-token",
            headers={"Authorization": f"Bearer {tok}"},
            json={"fcm_token": "tok_test_endpoint_001"},
        )
    ).status_code == 200

    # Sin configurar FCM -> 200 no-op seguro
    noop_res = await client.post(
        "/api/v1/users/me/fcm-test",
        headers={"Authorization": f"Bearer {tok}"},
    )
    assert noop_res.status_code == 200
    noop_data = noop_res.json()
    assert noop_data["sent"] is False
    assert noop_data["fcm_configured"] is False
    assert noop_data["targeted_devices"] == 1

    # Con FCM configurado y mockeado -> 200 envía push
    monkeypatch.setattr(settings, "FIREBASE_SERVICE_ACCOUNT_JSON", _build_test_service_account_json())
    captured_test_pushes: List[Dict[str, Any]] = []
    orig_async_post = httpx.AsyncClient.post

    async def fake_fcm_post(self, url, headers=None, json=None, **kwargs):
        if str(url).startswith("https://fcm.googleapis.com/"):
            captured_test_pushes.append(json)
            return httpx.Response(200, json={"name": "projects/finprice-test-project/messages/test_1"})
        return await orig_async_post(self, url, headers=headers, json=json, **kwargs)

    with patch("app.services.fcm_service.get_fcm_access_token", return_value=("finprice-test-project", "mock_tok")), patch.object(
        httpx.AsyncClient, "post", new=fake_fcm_post
    ):
        # Llamada 3 permitida (1=404 sin dispositivo, 2=200 no-op, 3=200 push real; límite=3/usuario/5m)
        ok_res1 = await client.post(
            "/api/v1/users/me/fcm-test",
            headers={"Authorization": f"Bearer {tok}"},
        )
        assert ok_res1.status_code == 200
        ok_data = ok_res1.json()
        assert ok_data["sent"] is True
        assert ok_data["fcm_configured"] is True
        assert ok_data["sent_count"] == 1
        assert len(captured_test_pushes) == 1
        assert captured_test_pushes[0]["message"]["token"] == "tok_test_endpoint_001"
        assert captured_test_pushes[0]["message"]["data"]["type"] == "fcm_test"
        assert captured_test_pushes[0]["message"]["data"]["user_id"] == user_id

        # Llamada 4 supera el límite de 3 en 5 minutos -> 429 con Retry-After
        rate_limited = await client.post(
            "/api/v1/users/me/fcm-test",
            headers={"Authorization": f"Bearer {tok}"},
        )
        assert rate_limited.status_code == 429
        assert "Retry-After" in rate_limited.headers


@pytest.mark.asyncio
async def test_google_auth_oauth2_httpx_transport_and_token_cache(monkeypatch):
    sa_json = _build_test_service_account_json(project_id="finprice-oauth-proj")
    monkeypatch.setattr(settings, "FIREBASE_SERVICE_ACCOUNT_JSON", sa_json)
    reset_fcm_credentials_cache()

    calls: List[Dict[str, Any]] = []

    def fake_request(self, method, url, content=None, headers=None, **kwargs):
        calls.append({"method": method, "url": url, "content": content})
        return httpx.Response(
            200,
            json={"access_token": "ya29.signed_via_httpx", "expires_in": 3600, "token_type": "Bearer"},
        )

    with patch.object(httpx.Client, "request", new=fake_request):
        res1 = await get_fcm_access_token()
        res2 = await get_fcm_access_token()

    assert res1 == ("finprice-oauth-proj", "ya29.signed_via_httpx")
    assert res2 == ("finprice-oauth-proj", "ya29.signed_via_httpx")
    assert len(calls) == 1
    assert calls[0]["method"] == "POST"
    assert "oauth2.googleapis.com/token" in calls[0]["url"]
    assert b"assertion=" in (calls[0]["content"] or b"")
