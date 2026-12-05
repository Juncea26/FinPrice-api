"""
Pruebas unitarias e integrales (sobre SQLite temporal aislado con `PRAGMA foreign_keys = ON`) para:
1. Migración idempotente de columnas snapshot en `user_favorites` y tabla/índices `user_sold_out_alerts`.
2. Detección y retiro automático de favoritos agotados + creación de alerta con `lastPrice` e `imageUrl`
   cuando el catálogo vivo tiene >= 50 productos activos (`>= 1` oferta con `price > 0`), incluyendo hook post-corte.
3. Candado anti-falsos-positivos: CERO retiros y CERO alertas cuando el catálogo tiene < 50 productos activos.
4. Ventana temporal multi-dispositivo entre 24h y 7 días: `showInBell == False` y `showInPopup == True`.
5. Purga automática definitiva después de 7 días sin verse (`popup_expires_at <= now`).
6. Endpoints JWT `GET /api/v1/users/me/sold-out-alerts`, `POST .../mark-popup-seen` y `DELETE` (individual y masivo),
   validación camelCase, aislamiento entre cuentas y purga inmediata cuando corresponde.
7. Eliminación en cascada (`ON DELETE CASCADE`) en `user_sold_out_alerts` al borrar un usuario.
"""
from datetime import datetime, timedelta, timezone
from typing import List, Tuple
import uuid

from httpx import ASGITransport, AsyncClient
import pytest
import pytest_asyncio
from sqlalchemy import delete, event, inspect, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.collectors import orchestrator as orchestrator_mod
from app.collectors.orchestrator import orchestrator
from app.core.config import settings
from app.core.database import Base, _ensure_new_columns, get_read_db, get_write_db
from app.core.rate_limiter import reset_rate_limits
from app.core.security import rate_limiter
from app.models.entities import (
    ProductEntity,
    StoreOfferEntity,
    User,
    UserFavorite,
    UserSoldOutAlertEntity,
)
from app.services.catalog_service import catalog_service
from app.services.sold_out_alerts_service import (
    FALLBACK_PRODUCT_NAME,
    process_sold_out_favorites,
)
from main import app


def _enable_sqlite_fks(async_engine) -> None:
    @event.listens_for(async_engine.sync_engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys = ON")
        cursor.close()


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


async def _seed_active_catalog(
    session: AsyncSession,
    *,
    count: int,
    prefix: str = "prod_live_",
) -> List[str]:
    """Siembra `count` productos con >= 1 oferta activa (`price > 0`)."""
    product_ids: List[str] = []
    products: List[ProductEntity] = []
    offers: List[StoreOfferEntity] = []
    for idx in range(count):
        pid = f"{prefix}{idx:03d}"
        price = round(500.0 + idx * 10.0, 2)
        product_ids.append(pid)
        products.append(
            ProductEntity(
                id=pid,
                title=f"Producto Tech Activo {idx:03d}",
                category="Laptops",
                brand="Lenovo",
                best_price=price,
                original_price=round(price + 100.0, 2),
                best_store_name="Hiraoka",
                best_store_url=f"https://hiraoka.com.pe/{pid}",
                discount_percentage=15,
                available_stores_count=1,
                image_url=f"https://hiraoka.com.pe/media/{pid}.jpg",
            )
        )
        offers.append(
            StoreOfferEntity(
                product_id=pid,
                store_id="hiraoka",
                store_name="Hiraoka",
                price=price,
                original_price=round(price + 100.0, 2),
                offer_url=f"https://hiraoka.com.pe/{pid}",
                is_best_price=True,
            )
        )
    session.add_all(products)
    session.add_all(offers)
    await session.flush()
    return product_ids


@pytest_asyncio.fixture
async def sold_out_test_env(tmp_path, monkeypatch):
    """BD SQLite temporal aislada con PRAGMA foreign_keys = ON y dependencias FastAPI sobreescritas."""
    db_file = tmp_path / "sold_out_alerts.db"
    test_engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}", future=True)
    _enable_sqlite_fks(test_engine)

    SessionMaker = async_sessionmaker(
        bind=test_engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )

    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_ensure_new_columns)
        # Segunda pasada para garantizar idempotencia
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

    monkeypatch.setattr(settings, "JWT_SECRET_KEY", "test_jwt_secret_sold_out_2026")
    monkeypatch.setattr(settings, "JWT_EXPIRE_DAYS", 30)
    monkeypatch.setattr(settings, "BREVO_API_KEY", None)
    monkeypatch.setattr(settings, "BREVO_SENDER_EMAIL", None)
    monkeypatch.setattr(settings, "FIREBASE_SERVICE_ACCOUNT_JSON", "")
    monkeypatch.setattr(settings, "ENABLE_AUTO_CATEGORY_DISCOVERY", False)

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
async def test_migration_creates_snapshot_columns_and_sold_out_table_idempotently(
    sold_out_test_env, tmp_path
):
    _, _, test_engine = sold_out_test_env
    async with test_engine.begin() as conn:
        tables = await conn.run_sync(lambda c: set(inspect(c).get_table_names()))
        fav_cols = await conn.run_sync(
            lambda c: {col["name"] for col in inspect(c).get_columns("user_favorites")}
        )
        alert_cols = await conn.run_sync(
            lambda c: {col["name"] for col in inspect(c).get_columns("user_sold_out_alerts")}
        )
        alert_indexes = await conn.run_sync(
            lambda c: {idx["name"] for idx in inspect(c).get_indexes("user_sold_out_alerts")}
        )

    assert "user_sold_out_alerts" in tables
    assert {"last_product_name", "last_image_url", "last_price"}.issubset(fav_cols)
    assert {
        "id",
        "user_id",
        "product_id",
        "product_name",
        "image_url",
        "last_price",
        "created_at",
        "bell_expires_at",
        "popup_expires_at",
        "popup_seen",
        "bell_dismissed",
    }.issubset(alert_cols)
    assert {
        "ix_user_sold_out_alerts_user_id",
        "ix_user_sold_out_alerts_product_id",
        "ix_user_sold_out_alerts_popup_expires_at",
        "ix_user_sold_out_alerts_user_product",
        "ix_user_sold_out_alerts_user_popup_expires",
    }.issubset(alert_indexes)

    # Validar migración sobre esquema legado sin las columnas nuevas ni la tabla user_sold_out_alerts
    legacy_db = tmp_path / "legacy_sold_out.db"
    legacy_engine = create_async_engine(f"sqlite+aiosqlite:///{legacy_db}", future=True)
    _enable_sqlite_fks(legacy_engine)
    try:
        async with legacy_engine.begin() as conn:
            await conn.execute(
                text(
                    """
                    CREATE TABLE users (
                        id VARCHAR(36) NOT NULL PRIMARY KEY,
                        email VARCHAR(255) NOT NULL UNIQUE,
                        full_name VARCHAR(150) NOT NULL,
                        preferred_categories_json TEXT NOT NULL DEFAULT '[]',
                        is_active BOOLEAN NOT NULL DEFAULT 1,
                        email_verified BOOLEAN NOT NULL DEFAULT 1,
                        created_at DATETIME NOT NULL,
                        updated_at DATETIME NOT NULL
                    )
                    """
                )
            )
            await conn.execute(
                text(
                    """
                    CREATE TABLE user_favorites (
                        id VARCHAR(36) NOT NULL PRIMARY KEY,
                        user_id VARCHAR(36) NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                        product_id VARCHAR(80) NOT NULL
                    )
                    """
                )
            )
            await conn.run_sync(_ensure_new_columns)
            await conn.run_sync(_ensure_new_columns)

            legacy_tables = await conn.run_sync(lambda c: set(inspect(c).get_table_names()))
            legacy_fav_cols = await conn.run_sync(
                lambda c: {col["name"] for col in inspect(c).get_columns("user_favorites")}
            )
            legacy_alert_cols = await conn.run_sync(
                lambda c: {col["name"] for col in inspect(c).get_columns("user_sold_out_alerts")}
            )

        assert "user_sold_out_alerts" in legacy_tables
        assert {"last_product_name", "last_image_url", "last_price"}.issubset(legacy_fav_cols)
        assert {"id", "user_id", "product_id", "popup_seen", "bell_dismissed"}.issubset(
            legacy_alert_cols
        )
    finally:
        await legacy_engine.dispose()


@pytest.mark.asyncio
async def test_auto_removal_snapshot_and_post_cutoff_hook_when_catalog_ge_50(
    sold_out_test_env, monkeypatch
):
    client, SessionMaker, _ = sold_out_test_env

    # Sembrar 50 productos activos (incluye prod_live_049 que luego se borrará -> quedan 49 + 1 = 50)
    # Sembramos 51 activos para que tras eliminar 1 sigan habiendo 50 productos activos en el catálogo.
    async with SessionMaker() as s:
        await _seed_active_catalog(s, count=51, prefix="prod_live_")
        # Producto aún presente en `products` pero sin ofertas activas (0 ofertas)
        s.add(
            ProductEntity(
                id="prod_zero_offers",
                title="Monitor LG UltraGear 27 Sin Stock",
                category="Monitores",
                brand="LG",
                best_price=1199.0,
                original_price=1499.0,
                best_store_name="Ripley",
                best_store_url="https://simple.ripley.com.pe/monitor-lg",
                discount_percentage=20,
                available_stores_count=0,
                image_url="https://rimage.ripley.com.pe/monitor-lg.jpg",
            )
        )
        await s.commit()

    tok, user_id = await _register_user(
        client,
        full_name="Carlos Favoritos",
        email="carlos@finprice.pe",
    )

    # Sincronizar favoritos vía PUT /api/v1/users/me/favorites (rellena snapshot)
    sync_res = await client.put(
        "/api/v1/users/me/favorites",
        headers={"Authorization": f"Bearer {tok}"},
        json={
            "product_ids": [
                "prod_live_000",
                "prod_live_050",  # Será eliminado de `products` antes del corte
                "prod_zero_offers",
                "prod_missing_no_snap",
            ]
        },
    )
    assert sync_res.status_code == 200, sync_res.text

    # Verificar que PUT guardó snapshot en `user_favorites`
    async with SessionMaker() as s:
        fav_snap = (
            await s.execute(
                select(UserFavorite).where(
                    UserFavorite.user_id == user_id,
                    UserFavorite.product_id == "prod_live_050",
                )
            )
        ).scalar_one()
        assert fav_snap.last_product_name == "Producto Tech Activo 050"
        assert fav_snap.last_image_url == "https://hiraoka.com.pe/media/prod_live_050.jpg"
        assert fav_snap.last_price == 1000.0

        # Simular que prod_live_050 salió completamente del catálogo (`products` + `store_offers`)
        await s.execute(delete(StoreOfferEntity).where(StoreOfferEntity.product_id == "prod_live_050"))
        await s.execute(delete(ProductEntity).where(ProductEntity.id == "prod_live_050"))
        await s.commit()

    # Hook post-corte en orchestrator.run_scheduled_price_update
    async def fake_sync_catalog_products(
        session=None,
        on_cache_invalidate=None,
        only_stores=None,
        discover_missing_stores=False,
        session_factory=None,
    ):
        return {"status": "success", "updated_products": 50}

    monkeypatch.setattr(orchestrator, "sync_all_catalog_products", fake_sync_catalog_products)
    cutoff_res = await orchestrator.run_scheduled_price_update(session_factory=SessionMaker)

    sold_out_summary = cutoff_res["sold_out_favorites"]
    assert sold_out_summary["skipped"] is False
    assert sold_out_summary["live_catalog_count"] == 50
    assert sold_out_summary["favorites_removed"] == 3
    assert sold_out_summary["alerts_created"] == 3

    # Verificar que solo quedó prod_live_000 en `user_favorites`
    async with SessionMaker() as s:
        remaining_favs = list(
            (await s.execute(select(UserFavorite).where(UserFavorite.user_id == user_id)))
            .scalars()
            .all()
        )
        assert [f.product_id for f in remaining_favs] == ["prod_live_000"]

        alerts = list(
            (
                await s.execute(
                    select(UserSoldOutAlertEntity).where(UserSoldOutAlertEntity.user_id == user_id)
                )
            )
            .scalars()
            .all()
        )
        assert len(alerts) == 3
        by_pid = {a.product_id: a for a in alerts}

        # Alerta creada usando snapshot de `user_favorites` tras desaparecer `products`
        a_deleted = by_pid["prod_live_050"]
        assert a_deleted.product_name == "Producto Tech Activo 050"
        assert a_deleted.image_url == "https://hiraoka.com.pe/media/prod_live_050.jpg"
        assert a_deleted.last_price == 1000.0
        assert a_deleted.popup_seen is False
        assert a_deleted.bell_dismissed is False
        assert (a_deleted.bell_expires_at - a_deleted.created_at) == timedelta(hours=24)
        assert (a_deleted.popup_expires_at - a_deleted.created_at) == timedelta(days=7)

        # Alerta creada usando `products` cuando aún existe fila sin ofertas
        a_zero = by_pid["prod_zero_offers"]
        assert a_zero.product_name == "Monitor LG UltraGear 27 Sin Stock"
        assert a_zero.image_url == "https://rimage.ripley.com.pe/monitor-lg.jpg"
        assert a_zero.last_price == 1199.0

        # Fallback cuando no existe producto ni snapshot
        a_missing = by_pid["prod_missing_no_snap"]
        assert a_missing.product_name == FALLBACK_PRODUCT_NAME
        assert a_missing.image_url is None
        assert a_missing.last_price is None

        # Si el producto vuelve al catálogo después, NUNCA se re-agrega a `user_favorites`
        await _seed_active_catalog(s, count=1, prefix="prod_live_readded_")
        # Y si por alguna razón existiera favorito + alerta activa previa, no duplica la alerta
        s.add(
            UserFavorite(
                id=str(uuid.uuid4()),
                user_id=user_id,
                product_id="prod_zero_offers",
                baseline_price=1199.0,
            )
        )
        await s.commit()

        dup_summary = await process_sold_out_favorites(s)
        assert dup_summary["alerts_created"] == 0
        assert dup_summary["alerts_deduplicated"] == 1
        assert dup_summary["favorites_removed"] == 1

        alerts_after = list(
            (
                await s.execute(
                    select(UserSoldOutAlertEntity).where(UserSoldOutAlertEntity.user_id == user_id)
                )
            )
            .scalars()
            .all()
        )
        assert len(alerts_after) == 3
        final_favs = [
            f.product_id
            for f in (
                await s.execute(select(UserFavorite).where(UserFavorite.user_id == user_id))
            )
            .scalars()
            .all()
        ]
        assert final_favs == ["prod_live_000"]


@pytest.mark.asyncio
async def test_safety_lock_prevents_removal_when_live_catalog_below_50(sold_out_test_env):
    client, SessionMaker, _ = sold_out_test_env

    # 49 productos activos + 1 producto con oferta de precio 0 (inactiva) + 1 sin ofertas
    async with SessionMaker() as s:
        await _seed_active_catalog(s, count=49, prefix="prod_small_")
        s.add(
            ProductEntity(
                id="prod_inactive_price_zero",
                title="Tablet Precio Cero",
                category="Tablets",
                brand="Samsung",
                best_price=0.0,
                original_price=800.0,
                best_store_name="Falabella",
                best_store_url="https://www.falabella.com.pe/tablet",
                discount_percentage=0,
                available_stores_count=0,
                image_url="https://media.falabella.com/tablet.jpg",
            )
        )
        s.add(
            StoreOfferEntity(
                product_id="prod_inactive_price_zero",
                store_id="falabella",
                store_name="Falabella",
                price=0.0,
                offer_url="https://www.falabella.com.pe/tablet",
                is_best_price=False,
            )
        )
        await s.commit()

    tok, user_id = await _register_user(client, full_name="Lucia Lock", email="lucia@finprice.pe")
    res = await client.put(
        "/api/v1/users/me/favorites",
        headers={"Authorization": f"Bearer {tok}"},
        json={
            "product_ids": [
                "prod_small_000",
                "prod_inactive_price_zero",
                "prod_nonexistent_x",
            ]
        },
    )
    assert res.status_code == 200

    async with SessionMaker() as s:
        summary = await process_sold_out_favorites(s)
        assert summary["skipped"] is True
        assert summary["reason"] == "catalog_below_safety_threshold"
        assert summary["live_catalog_count"] == 49
        assert summary["favorites_removed"] == 0
        assert summary["alerts_created"] == 0

        favs = list(
            (await s.execute(select(UserFavorite).where(UserFavorite.user_id == user_id)))
            .scalars()
            .all()
        )
        assert {f.product_id for f in favs} == {
            "prod_small_000",
            "prod_inactive_price_zero",
            "prod_nonexistent_x",
        }
        alerts = list((await s.execute(select(UserSoldOutAlertEntity))).scalars().all())
        assert alerts == []


@pytest.mark.asyncio
async def test_ttl_window_between_24h_and_7d_camel_case_and_user_isolation(sold_out_test_env):
    client, SessionMaker, _ = sold_out_test_env

    # Verificar Bearer JWT obligatorio en todos los endpoints
    assert (await client.get("/api/v1/users/me/sold-out-alerts")).status_code == 401
    assert (await client.post("/api/v1/users/me/sold-out-alerts/mark-popup-seen")).status_code == 401
    assert (await client.delete("/api/v1/users/me/sold-out-alerts/some-id")).status_code == 401
    assert (await client.delete("/api/v1/users/me/sold-out-alerts")).status_code == 401

    tok_a, user_a_id = await _register_user(client, full_name="User A", email="usera@finprice.pe")
    tok_b, user_b_id = await _register_user(client, full_name="User B", email="userb@finprice.pe")

    now = datetime.now(timezone.utc)
    recent_id = str(uuid.uuid4())
    mid_id = str(uuid.uuid4())
    other_user_id = str(uuid.uuid4())

    async with SessionMaker() as s:
        s.add_all(
            [
                # < 24h: visible en campanita y en popup
                UserSoldOutAlertEntity(
                    id=recent_id,
                    user_id=user_a_id,
                    product_id="prod_recent",
                    product_name="iPhone 16 Pro Max",
                    image_url="https://img.test/iphone.jpg",
                    last_price=4999.0,
                    created_at=now - timedelta(hours=2),
                    bell_expires_at=now + timedelta(hours=22),
                    popup_expires_at=now + timedelta(days=6, hours=22),
                    popup_seen=False,
                    bell_dismissed=False,
                ),
                # Entre 24h y 7 días: showInBell == False, showInPopup == True
                UserSoldOutAlertEntity(
                    id=mid_id,
                    user_id=user_a_id,
                    product_id="prod_mid_window",
                    product_name="MacBook Air M3",
                    image_url="https://img.test/mac.jpg",
                    last_price=4199.0,
                    created_at=now - timedelta(hours=36),
                    bell_expires_at=now - timedelta(hours=12),
                    popup_expires_at=now + timedelta(days=5, hours=12),
                    popup_seen=False,
                    bell_dismissed=False,
                ),
                # Alerta de User B (no debe filtrarse a User A)
                UserSoldOutAlertEntity(
                    id=other_user_id,
                    user_id=user_b_id,
                    product_id="prod_b_only",
                    product_name="PS5 Slim",
                    image_url=None,
                    last_price=1999.0,
                    created_at=now - timedelta(hours=1),
                    bell_expires_at=now + timedelta(hours=23),
                    popup_expires_at=now + timedelta(days=7),
                    popup_seen=False,
                    bell_dismissed=False,
                ),
            ]
        )
        await s.commit()

    resp = await client.get(
        "/api/v1/users/me/sold-out-alerts",
        headers={"Authorization": f"Bearer {tok_a}"},
    )
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert "alerts" in payload
    assert len(payload["alerts"]) == 2

    expected_keys = {
        "id",
        "productId",
        "productName",
        "imageUrl",
        "lastPrice",
        "createdAt",
        "bellExpiresAt",
        "popupExpiresAt",
        "popupSeen",
        "bellDismissed",
        "showInBell",
        "showInPopup",
    }
    by_id = {item["id"]: item for item in payload["alerts"]}
    assert set(by_id.keys()) == {recent_id, mid_id}
    for item in payload["alerts"]:
        assert expected_keys.issubset(item.keys())

    assert by_id[recent_id]["showInBell"] is True
    assert by_id[recent_id]["showInPopup"] is True
    assert by_id[mid_id]["showInBell"] is False
    assert by_id[mid_id]["showInPopup"] is True
    assert by_id[mid_id]["popupSeen"] is False
    assert by_id[mid_id]["bellDismissed"] is False

    # User B solo ve su propia alerta y no puede afectar alertas de User A
    resp_b = await client.get(
        "/api/v1/users/me/sold-out-alerts",
        headers={"Authorization": f"Bearer {tok_b}"},
    )
    assert resp_b.status_code == 200
    assert [a["id"] for a in resp_b.json()["alerts"]] == [other_user_id]

    cross_seen = await client.post(
        "/api/v1/users/me/sold-out-alerts/mark-popup-seen",
        headers={"Authorization": f"Bearer {tok_b}"},
        json={"alertIds": [recent_id]},
    )
    assert cross_seen.status_code == 200
    assert cross_seen.json()["updated"] == 0

    cross_del = await client.delete(
        f"/api/v1/users/me/sold-out-alerts/{recent_id}",
        headers={"Authorization": f"Bearer {tok_b}"},
    )
    assert cross_del.status_code == 200
    assert cross_del.json()["deleted"] is False


@pytest.mark.asyncio
async def test_auto_purge_after_7_days_on_fetch_and_cutoff(sold_out_test_env):
    client, SessionMaker, _ = sold_out_test_env
    tok_a, user_a_id = await _register_user(client, full_name="Purge A", email="purgea@finprice.pe")
    _, user_b_id = await _register_user(client, full_name="Purge B", email="purgeb@finprice.pe")

    now = datetime.now(timezone.utc)
    expired_a_id = str(uuid.uuid4())
    valid_a_id = str(uuid.uuid4())
    expired_b_id = str(uuid.uuid4())

    async with SessionMaker() as s:
        s.add_all(
            [
                # Pasaron > 7 días sin verse -> debe purgarse al consultar GET
                UserSoldOutAlertEntity(
                    id=expired_a_id,
                    user_id=user_a_id,
                    product_id="prod_exp_a",
                    product_name="TV Expirada A",
                    image_url=None,
                    last_price=1500.0,
                    created_at=now - timedelta(days=8),
                    bell_expires_at=now - timedelta(days=7),
                    popup_expires_at=now - timedelta(seconds=5),
                    popup_seen=False,
                    bell_dismissed=False,
                ),
                # Aún vigente -> debe mantenerse
                UserSoldOutAlertEntity(
                    id=valid_a_id,
                    user_id=user_a_id,
                    product_id="prod_valid_a",
                    product_name="TV Vigente A",
                    image_url=None,
                    last_price=1800.0,
                    created_at=now - timedelta(days=2),
                    bell_expires_at=now - timedelta(days=1),
                    popup_expires_at=now + timedelta(days=5),
                    popup_seen=False,
                    bell_dismissed=False,
                ),
                # Expirada de B -> debe purgarse al ejecutar process_sold_out_favorites
                UserSoldOutAlertEntity(
                    id=expired_b_id,
                    user_id=user_b_id,
                    product_id="prod_exp_b",
                    product_name="TV Expirada B",
                    image_url=None,
                    last_price=1200.0,
                    created_at=now - timedelta(days=7, minutes=5),
                    bell_expires_at=now - timedelta(days=6, minutes=5),
                    popup_expires_at=now - timedelta(minutes=5),
                    popup_seen=False,
                    bell_dismissed=False,
                ),
            ]
        )
        await s.commit()

    res_get = await client.get(
        "/api/v1/users/me/sold-out-alerts",
        headers={"Authorization": f"Bearer {tok_a}"},
    )
    assert res_get.status_code == 200
    assert [a["id"] for a in res_get.json()["alerts"]] == [valid_a_id]

    async with SessionMaker() as s:
        assert (
            await s.execute(
                select(UserSoldOutAlertEntity).where(UserSoldOutAlertEntity.id == expired_a_id)
            )
        ).scalar_one_or_none() is None
        # La de B sigue hasta el barrido de purga
        assert (
            await s.execute(
                select(UserSoldOutAlertEntity).where(UserSoldOutAlertEntity.id == expired_b_id)
            )
        ).scalar_one_or_none() is not None

        # Incluso con < 50 productos, la purga de vencidos sí limpia Neon/SQLite
        summary = await process_sold_out_favorites(s)
        assert summary["alerts_purged"] == 1
        assert (
            await s.execute(
                select(UserSoldOutAlertEntity).where(UserSoldOutAlertEntity.id == expired_b_id)
            )
        ).scalar_one_or_none() is None


@pytest.mark.asyncio
async def test_mark_popup_seen_and_delete_endpoints_with_selective_purge(sold_out_test_env):
    client, SessionMaker, _ = sold_out_test_env
    tok, user_id = await _register_user(client, full_name="Multi Action", email="actions@finprice.pe")

    now = datetime.now(timezone.utc)
    id_bell_active_1 = str(uuid.uuid4())
    id_bell_active_2 = str(uuid.uuid4())
    id_bell_expired = str(uuid.uuid4())

    async with SessionMaker() as s:
        s.add_all(
            [
                UserSoldOutAlertEntity(
                    id=id_bell_active_1,
                    user_id=user_id,
                    product_id="p_act_1",
                    product_name="Producto Activo 1",
                    image_url="https://img.test/1.jpg",
                    last_price=100.0,
                    created_at=now - timedelta(hours=1),
                    bell_expires_at=now + timedelta(hours=23),
                    popup_expires_at=now + timedelta(days=7),
                    popup_seen=False,
                    bell_dismissed=False,
                ),
                UserSoldOutAlertEntity(
                    id=id_bell_active_2,
                    user_id=user_id,
                    product_id="p_act_2",
                    product_name="Producto Activo 2",
                    image_url="https://img.test/2.jpg",
                    last_price=200.0,
                    created_at=now - timedelta(hours=2),
                    bell_expires_at=now + timedelta(hours=22),
                    popup_expires_at=now + timedelta(days=7),
                    popup_seen=False,
                    bell_dismissed=False,
                ),
                # Campanita vencida (>24h), popup aún pendiente (<7d)
                UserSoldOutAlertEntity(
                    id=id_bell_expired,
                    user_id=user_id,
                    product_id="p_exp_bell",
                    product_name="Producto Bell Vencida",
                    image_url=None,
                    last_price=300.0,
                    created_at=now - timedelta(hours=30),
                    bell_expires_at=now - timedelta(hours=6),
                    popup_expires_at=now + timedelta(days=5),
                    popup_seen=False,
                    bell_dismissed=False,
                ),
            ]
        )
        await s.commit()

    # 1) Marcar solo id_bell_active_1 como visto en popup -> permanece porque bell sigue vigente (<24h)
    seen_one = await client.post(
        "/api/v1/users/me/sold-out-alerts/mark-popup-seen",
        headers={"Authorization": f"Bearer {tok}"},
        json={"alertIds": [id_bell_active_1]},
    )
    assert seen_one.status_code == 200
    assert seen_one.json() == {"updated": 1}

    alerts_after_seen_1 = {
        a["id"]: a
        for a in (
            await client.get(
                "/api/v1/users/me/sold-out-alerts",
                headers={"Authorization": f"Bearer {tok}"},
            )
        ).json()["alerts"]
    }
    assert alerts_after_seen_1[id_bell_active_1]["popupSeen"] is True
    assert alerts_after_seen_1[id_bell_active_1]["showInPopup"] is False
    assert alerts_after_seen_1[id_bell_active_1]["showInBell"] is True
    assert alerts_after_seen_1[id_bell_active_2]["popupSeen"] is False

    # 2) DELETE /{id_bell_active_1} cuando popup_seen==True -> descarta Y purga definitivamente
    del_1 = await client.delete(
        f"/api/v1/users/me/sold-out-alerts/{id_bell_active_1}",
        headers={"Authorization": f"Bearer {tok}"},
    )
    assert del_1.status_code == 200
    assert del_1.json()["deleted"] is True
    assert del_1.json()["purged"] >= 1

    async with SessionMaker() as s:
        assert (
            await s.execute(
                select(UserSoldOutAlertEntity).where(UserSoldOutAlertEntity.id == id_bell_active_1)
            )
        ).scalar_one_or_none() is None

    # 3) DELETE /{id_bell_active_2} cuando popup_seen==False -> marca bell_dismissed=True y CONSERVA fila
    del_2 = await client.delete(
        f"/api/v1/users/me/sold-out-alerts/{id_bell_active_2}",
        headers={"Authorization": f"Bearer {tok}"},
    )
    assert del_2.status_code == 200
    assert del_2.json()["dismissed"] == 1
    assert del_2.json()["purged"] == 0
    assert del_2.json()["deleted"] is True

    alerts_after_del_2 = {
        a["id"]: a
        for a in (
            await client.get(
                "/api/v1/users/me/sold-out-alerts",
                headers={"Authorization": f"Bearer {tok}"},
            )
        ).json()["alerts"]
    }
    assert id_bell_active_2 in alerts_after_del_2
    assert alerts_after_del_2[id_bell_active_2]["bellDismissed"] is True
    assert alerts_after_del_2[id_bell_active_2]["showInBell"] is False
    assert alerts_after_del_2[id_bell_active_2]["showInPopup"] is True

    # 4) mark-popup-seen sin body marca todas las restantes (id_bell_active_2 y id_bell_expired)
    #    y las purga definitivamente (una por bell_dismissed=True y otra por bell_expires_at<=now)
    seen_all = await client.post(
        "/api/v1/users/me/sold-out-alerts/mark-popup-seen",
        headers={"Authorization": f"Bearer {tok}"},
    )
    assert seen_all.status_code == 200
    assert seen_all.json() == {"updated": 2}

    async with SessionMaker() as s:
        remaining = list(
            (
                await s.execute(
                    select(UserSoldOutAlertEntity).where(UserSoldOutAlertEntity.user_id == user_id)
                )
            )
            .scalars()
            .all()
        )
        assert remaining == []

        # 5) Probar DELETE masivo (/sold-out-alerts): purga popup_seen=True y conserva popup_seen=False
        id_bulk_seen = str(uuid.uuid4())
        id_bulk_unseen = str(uuid.uuid4())
        s.add_all(
            [
                UserSoldOutAlertEntity(
                    id=id_bulk_seen,
                    user_id=user_id,
                    product_id="p_bulk_seen",
                    product_name="Bulk Seen",
                    last_price=50.0,
                    created_at=now - timedelta(hours=1),
                    bell_expires_at=now + timedelta(hours=23),
                    popup_expires_at=now + timedelta(days=7),
                    popup_seen=True,
                    bell_dismissed=False,
                ),
                UserSoldOutAlertEntity(
                    id=id_bulk_unseen,
                    user_id=user_id,
                    product_id="p_bulk_unseen",
                    product_name="Bulk Unseen",
                    last_price=60.0,
                    created_at=now - timedelta(hours=1),
                    bell_expires_at=now + timedelta(hours=23),
                    popup_expires_at=now + timedelta(days=7),
                    popup_seen=False,
                    bell_dismissed=False,
                ),
            ]
        )
        await s.commit()

    bulk_del = await client.delete(
        "/api/v1/users/me/sold-out-alerts",
        headers={"Authorization": f"Bearer {tok}"},
    )
    assert bulk_del.status_code == 200
    assert bulk_del.json()["dismissed"] == 2
    assert bulk_del.json()["purged"] == 1
    assert bulk_del.json()["deleted"] is True

    async with SessionMaker() as s:
        left_rows = list(
            (
                await s.execute(
                    select(UserSoldOutAlertEntity).where(UserSoldOutAlertEntity.user_id == user_id)
                )
            )
            .scalars()
            .all()
        )
        assert len(left_rows) == 1
        assert left_rows[0].product_id == "p_bulk_unseen"
        assert left_rows[0].bell_dismissed is True


@pytest.mark.asyncio
async def test_user_deletion_cascades_to_sold_out_alerts(sold_out_test_env):
    client, SessionMaker, _ = sold_out_test_env
    _, user_a_id = await _register_user(client, full_name="Cascade A", email="cascadea@finprice.pe")
    tok_b, user_b_id = await _register_user(client, full_name="Cascade B", email="cascadeb@finprice.pe")

    now = datetime.now(timezone.utc)
    async with SessionMaker() as s:
        s.add_all(
            [
                UserSoldOutAlertEntity(
                    id=str(uuid.uuid4()),
                    user_id=user_a_id,
                    product_id="p_casc_a1",
                    product_name="Alerta A1",
                    last_price=199.0,
                    created_at=now,
                    bell_expires_at=now + timedelta(hours=24),
                    popup_expires_at=now + timedelta(days=7),
                ),
                UserSoldOutAlertEntity(
                    id=str(uuid.uuid4()),
                    user_id=user_a_id,
                    product_id="p_casc_a2",
                    product_name="Alerta A2",
                    last_price=299.0,
                    created_at=now,
                    bell_expires_at=now + timedelta(hours=24),
                    popup_expires_at=now + timedelta(days=7),
                ),
                UserSoldOutAlertEntity(
                    id=str(uuid.uuid4()),
                    user_id=user_b_id,
                    product_id="p_casc_b1",
                    product_name="Alerta B1",
                    last_price=399.0,
                    created_at=now,
                    bell_expires_at=now + timedelta(hours=24),
                    popup_expires_at=now + timedelta(days=7),
                ),
            ]
        )
        await s.commit()

        # Eliminación directa por SQL en `users` para comprobar ON DELETE CASCADE en BD
        await s.execute(delete(User).where(User.id == user_a_id))
        await s.commit()

        alerts_a = list(
            (
                await s.execute(
                    select(UserSoldOutAlertEntity).where(UserSoldOutAlertEntity.user_id == user_a_id)
                )
            )
            .scalars()
            .all()
        )
        alerts_b = list(
            (
                await s.execute(
                    select(UserSoldOutAlertEntity).where(UserSoldOutAlertEntity.user_id == user_b_id)
                )
            )
            .scalars()
            .all()
        )
        assert alerts_a == []
        assert len(alerts_b) == 1

    # También comprobar vía endpoint DELETE /api/v1/auth/me
    del_me = await client.delete(
        "/api/v1/auth/me",
        headers={"Authorization": f"Bearer {tok_b}"},
    )
    assert del_me.status_code == 200

    async with SessionMaker() as s:
        assert (await s.execute(select(UserSoldOutAlertEntity))).scalars().all() == []
