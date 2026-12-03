"""
Pruebas unitarias e integrales sobre SQLite temporal aislado para `community-offers`:
1. Creación y listado con `productId="cat_otras"` y `category="Otras"` en camelCase (Android).
2. Creación y listado con categorías futuras arbitrarias (`cat_electrodomesticos`, `cat_ropa`, etc.)
   sin listas cerradas y sin errores 404/422.
3. Manejo seguro de campos opcionales/nullables, sanitización de `category` (trim, <= 80 chars,
   sin caracteres de control), 404 para `productId` no-`cat_` inexistente, y herencia de categoría
   para productos existentes del catálogo.
4. Edición (`PUT`) y eliminación (`DELETE`) en camelCase sobre `/api/v1/community-offers/{id}`.
5. Migración idempotente de esquema legado en SQLite (elimina FK a `products`, convierte `photo_uri`
   a `TEXT`, agrega `category` y `author_user_id`, limpia filas rotas `author_user_id IS NULL` con
   `content://%`) y generación de DDL compatible con Neon PostgreSQL.
6. Soporte de Data URIs base64 (`data:image/jpeg;base64,...`) y URLs `http(s)://` sin recortes.
7. Control estricto de propiedad por usuario (JWT): `GET` público, `POST`/`PUT`/`DELETE` con JWT,
   `authorUserId` en respuestas, resolución de `authorName` real y `403` para usuarios no autores.
8. Preservación de ofertas `cat_*` durante `sync_and_upsert_catalog`.
"""
from typing import Dict, Tuple
from unittest.mock import patch
import uuid

from httpx import ASGITransport, AsyncClient
import pytest
import pytest_asyncio
from sqlalchemy import event, inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.auth import create_access_token, hash_password
from app.core.config import settings
from app.core.database import Base, _ensure_new_columns, get_read_db, get_write_db
from app.core.rate_limiter import reset_rate_limits
from app.core.security import rate_limiter
from app.core.seed_data import sync_and_upsert_catalog
from app.models.entities import CommunityOfferEntity, ProductEntity, User
from app.services.catalog_service import catalog_service
from main import app


async def _register_test_user(
    client: AsyncClient,
    *,
    full_name: str,
    email: str,
    password: str = "Password123!",
) -> Tuple[Dict[str, str], str]:
    """Registra un usuario real en el entorno aislado y retorna `(headers_jwt, user_id)`."""
    res = await client.post(
        "/api/v1/auth/register",
        json={"full_name": full_name, "email": email, "password": password},
    )
    assert res.status_code == 201, res.text
    data = res.json()
    return {"Authorization": f"Bearer {data['access_token']}"}, data["user"]["id"]


@pytest_asyncio.fixture
async def community_test_env(tmp_path, monkeypatch):
    """BD SQLite temporal aislada con PRAGMA foreign_keys = ON y usuario autenticado por defecto."""
    db_file = tmp_path / "community_offers.db"
    test_engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}", future=True)

    @event.listens_for(test_engine.sync_engine, "connect")
    def _enable_sqlite_fk(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys = ON")
        cursor.close()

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

    monkeypatch.setattr(settings, "JWT_SECRET_KEY", "test_jwt_secret_community_2026")
    monkeypatch.setattr(settings, "JWT_EXPIRE_DAYS", 30)
    monkeypatch.setattr(settings, "BREVO_API_KEY", None)
    monkeypatch.setattr(settings, "BREVO_SENDER_EMAIL", None)
    monkeypatch.setattr(settings, "ENABLE_AUTO_CATEGORY_DISCOVERY", False)
    monkeypatch.setattr(settings, "RATE_LIMIT_WRITE_PER_MINUTE", 100)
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
            default_headers, default_user_id = await _register_test_user(
                client,
                full_name="Usuario Prueba",
                email="tester.default@finprice.pe",
            )
            yield client, SessionMaker, test_engine, default_headers, default_user_id
    finally:
        app.dependency_overrides.clear()
        rate_limiter.reset()
        reset_rate_limits()
        catalog_service.invalidate_cache()
        await test_engine.dispose()


@pytest.mark.asyncio
async def test_create_and_get_community_offer_cat_otras(community_test_env):
    """Permite crear con JWT y recuperar públicamente una oferta con productId='cat_otras' y category='Otras'."""
    client, _session_maker, _engine, auth_headers, user_id = community_test_env

    payload = {
        "productId": "cat_otras",
        "productName": "Cafetera Italiana 6 Tazas",
        "physicalStoreName": "Galería Centro Lima",
        "department": "Lima",
        "province": "Lima",
        "district": "Cercado de Lima",
        "priceFound": 89.9,
        "photoUri": "https://cdn.example.com/cafetera.jpg",
        "comment": "Buena oferta vista en vitrina",
        "authorName": "Ana Torres",
        "category": "Otras",
    }
    res_create = await client.post("/api/v1/community-offers", json=payload, headers=auth_headers)
    assert res_create.status_code == 201, res_create.text
    created = res_create.json()
    assert created["id"].startswith("comm_off_")
    assert created["productId"] == "cat_otras"
    assert created["productName"] == "Cafetera Italiana 6 Tazas"
    assert created["category"] == "Otras"
    assert created["physicalStoreName"] == "Galería Centro Lima"
    assert created["department"] == "Lima"
    assert created["province"] == "Lima"
    assert created["district"] == "Cercado de Lima"
    assert created["priceFound"] == 89.9
    assert created["photoUri"] == "https://cdn.example.com/cafetera.jpg"
    assert created["comment"] == "Buena oferta vista en vitrina"
    assert created["authorName"] == "Ana Torres"
    assert created["authorUserId"] == user_id
    assert isinstance(created["timestampMillis"], int)
    assert isinstance(created["formattedDate"], str)

    for url in (
        "/api/v1/community-offers",
        "/api/v1/community-offers?product_id=cat_otras",
        "/api/v1/community-offers?productId=cat_otras",
        "/api/v1/community-offers?category=Otras",
    ):
        res_get = await client.get(url)
        assert res_get.status_code == 200, url
        items = res_get.json()
        assert len(items) == 1
        assert items[0]["id"] == created["id"]
        assert items[0]["productId"] == "cat_otras"
        assert items[0]["category"] == "Otras"
        assert items[0]["authorUserId"] == user_id


@pytest.mark.asyncio
async def test_create_and_get_future_arbitrary_categories(community_test_env):
    """Acepta cualquier categoría futura arbitraria con prefijo cat_* sin listas cerradas."""
    client, _session_maker, _engine, auth_headers, _user_id = community_test_env

    payloads = [
        {
            "productId": "cat_electrodomesticos",
            "productName": "Refrigeradora LG Inverter 395L",
            "physicalStoreName": "Hiraoka Arequipa",
            "department": "Arequipa",
            "province": "Arequipa",
            "district": "Cayma",
            "priceFound": 1899.5,
            "photoUri": "",
            "comment": "Stock disponible en piso 2",
            "authorName": "Carlos Quispe",
            "category": "Electrodomésticos",
        },
        {
            "productId": "cat_ropa",
            "productName": "Casaca Cortaviento Impermeable",
            "physicalStoreName": "Saga Falabella Cusco",
            "department": "Cusco",
            "province": "Cusco",
            "district": "Wanchaq",
            "priceFound": 149.0,
            "photoUri": "",
            "comment": "Etiqueta roja de temporada",
            "authorName": "Lucía Vega",
            "category": "Ropa",
        },
        {
            "productId": "cat_mascotas_2030",
            "productName": "Rascador 3 Niveles",
            "physicalStoreName": "PetShop El Polo",
            "department": "La Libertad",
            "province": "Trujillo",
            "district": "Víctor Larco",
            "priceFound": 219.9,
            "photoUri": "",
            "comment": "Incluye juguete colgante",
            "authorName": "Diego Paredes",
            "category": "  Mascotas & Jardín  ",
        },
    ]

    created_ids = []
    for p in payloads:
        res = await client.post("/api/v1/community-offers", json=p, headers=auth_headers)
        assert res.status_code == 201, res.text
        created_ids.append(res.json()["id"])

    res_all = await client.get("/api/v1/community-offers")
    assert res_all.status_code == 200
    all_items = res_all.json()
    assert len(all_items) == 3

    by_pid = {item["productId"]: item for item in all_items}
    assert by_pid["cat_electrodomesticos"]["category"] == "Electrodomésticos"
    assert by_pid["cat_ropa"]["category"] == "Ropa"
    assert by_pid["cat_mascotas_2030"]["category"] == "Mascotas & Jardín"

    res_electro = await client.get("/api/v1/community-offers?category=Electrodomésticos")
    assert res_electro.status_code == 200
    electro_items = res_electro.json()
    assert len(electro_items) == 1
    assert electro_items[0]["id"] == created_ids[0]
    assert electro_items[0]["productId"] == "cat_electrodomesticos"


@pytest.mark.asyncio
async def test_community_offer_optional_nullable_and_validation_edge_cases(community_test_env):
    """Valida campos opcionales/nullables, sanitización, 404 no-cat_ y herencia desde catálogo."""
    client, session_maker, _engine, auth_headers, user_id = community_test_env

    # 1. Campos opcionales nulos con category=None resuelven autor real desde JWT
    res_null = await client.post(
        "/api/v1/community-offers",
        headers=auth_headers,
        json={
            "productId": "cat_hogar",
            "productName": "Juego de Ollas Acero",
            "physicalStoreName": "Metro Pershing",
            "department": "Lima",
            "province": "Lima",
            "district": "Jesús María",
            "priceFound": 249.0,
            "photoUri": None,
            "comment": None,
            "authorName": None,
            "category": None,
        },
    )
    assert res_null.status_code == 201, res_null.text
    null_data = res_null.json()
    assert "category" in null_data
    assert null_data["category"] is None
    assert null_data["photoUri"] == ""
    assert null_data["comment"] == ""
    assert null_data["authorName"] == "Usuario Prueba"
    assert null_data["authorUserId"] == user_id

    # 2. productName omitido/nulo con category presente
    res_no_name_cat = await client.post(
        "/api/v1/community-offers",
        headers=auth_headers,
        json={
            "productId": "cat_jardineria",
            "productName": None,
            "physicalStoreName": "Sodimac Javier Prado",
            "department": "Lima",
            "province": "Lima",
            "district": "San Borja",
            "priceFound": 69.0,
            "category": "Jardinería",
        },
    )
    assert res_no_name_cat.status_code == 201, res_no_name_cat.text
    assert res_no_name_cat.json()["productName"] == "Oferta en Jardinería"

    # 3. productName y category ambos nulos en cat_*
    res_no_name_no_cat = await client.post(
        "/api/v1/community-offers",
        headers=auth_headers,
        json={
            "productId": "cat_salud_bienestar",
            "physicalStoreName": "Inkafarma Central",
            "department": "Lima",
            "province": "Lima",
            "district": "Miraflores",
            "priceFound": 45.5,
        },
    )
    assert res_no_name_no_cat.status_code == 201, res_no_name_no_cat.text
    assert res_no_name_no_cat.json()["productName"] == "Salud Bienestar"

    # 4. Caracteres de control y longitud > 80 en category => 422
    res_ctrl = await client.post(
        "/api/v1/community-offers",
        headers=auth_headers,
        json={
            "productId": "cat_ropa",
            "physicalStoreName": "Tienda Local",
            "department": "Lima",
            "province": "Lima",
            "district": "Lima",
            "priceFound": 50.0,
            "category": "Ropa\x00Invalida",
        },
    )
    assert res_ctrl.status_code == 422

    res_long = await client.post(
        "/api/v1/community-offers",
        headers=auth_headers,
        json={
            "productId": "cat_ropa",
            "physicalStoreName": "Tienda Local",
            "department": "Lima",
            "province": "Lima",
            "district": "Lima",
            "priceFound": 50.0,
            "category": "X" * 81,
        },
    )
    assert res_long.status_code == 422

    res_get_ctrl = await client.get("/api/v1/community-offers?category=Ropa%00")
    assert res_get_ctrl.status_code == 422

    # 5. Producto real inexistente sin prefijo cat_ => 404
    res_missing = await client.post(
        "/api/v1/community-offers",
        headers=auth_headers,
        json={
            "productId": "prod_inexistente_999",
            "physicalStoreName": "Tienda Demo",
            "department": "Lima",
            "province": "Lima",
            "district": "Miraflores",
            "priceFound": 120.0,
            "category": "Smartphones",
        },
    )
    assert res_missing.status_code == 404

    # 6. Producto real existente hereda su categoría si no se envía category
    async with session_maker() as session:
        session.add(
            ProductEntity(
                id="prod_test_phone",
                title="Teléfono Demo 128GB",
                category="Smartphones",
                brand="DemoBrand",
                best_price=999.0,
                original_price=1199.0,
            )
        )
        await session.commit()

    res_prod = await client.post(
        "/api/v1/community-offers",
        headers=auth_headers,
        json={
            "productId": "prod_test_phone",
            "physicalStoreName": "Ripley San Isidro",
            "department": "Lima",
            "province": "Lima",
            "district": "San Isidro",
            "priceFound": 899.0,
        },
    )
    assert res_prod.status_code == 201, res_prod.text
    prod_offer = res_prod.json()
    assert prod_offer["productId"] == "prod_test_phone"
    assert prod_offer["productName"] == "Teléfono Demo 128GB"
    assert prod_offer["category"] == "Smartphones"


@pytest.mark.asyncio
async def test_update_and_delete_community_offer_camelcase(community_test_env):
    """Valida PUT y DELETE en camelCase sobre /api/v1/community-offers/{id} para su autor."""
    client, _session_maker, _engine, auth_headers, user_id = community_test_env

    res_create = await client.post(
        "/api/v1/community-offers",
        headers=auth_headers,
        json={
            "productId": "cat_otras",
            "productName": "Set de Pesas",
            "physicalStoreName": "Marathon Jockey",
            "department": "Lima",
            "province": "Lima",
            "district": "Santiago de Surco",
            "priceFound": 59.9,
            "category": "Otras",
        },
    )
    assert res_create.status_code == 201
    offer_id = res_create.json()["id"]

    res_put = await client.put(
        f"/api/v1/community-offers/{offer_id}",
        headers=auth_headers,
        json={
            "productId": "cat_deportes",
            "category": "Deportes y Fitness",
            "productName": "Mancuernas 10kg",
            "priceFound": 79.9,
            "comment": "Actualizado con nuevo stock",
        },
    )
    assert res_put.status_code == 200, res_put.text
    updated = res_put.json()
    assert updated["productId"] == "cat_deportes"
    assert updated["category"] == "Deportes y Fitness"
    assert updated["productName"] == "Mancuernas 10kg"
    assert updated["priceFound"] == 79.9
    assert updated["comment"] == "Actualizado con nuevo stock"
    assert updated["authorUserId"] == user_id

    res_clear_cat = await client.put(
        f"/api/v1/community-offers/{offer_id}",
        headers=auth_headers,
        json={"category": None},
    )
    assert res_clear_cat.status_code == 200
    assert res_clear_cat.json()["category"] is None

    res_del = await client.delete(f"/api/v1/community-offers/{offer_id}", headers=auth_headers)
    assert res_del.status_code == 204

    res_after = await client.get("/api/v1/community-offers")
    assert res_after.status_code == 200
    assert all(item["id"] != offer_id for item in res_after.json())


@pytest.mark.asyncio
async def test_community_offer_ownership_and_jwt_authorization(community_test_env):
    """Solo el autor (JWT) puede editar/eliminar; GET es público y devuelve authorUserId."""
    client, session_maker, _engine, _default_headers, _default_uid = community_test_env

    # 1. Sin JWT => 401 en POST, PUT y DELETE
    base_payload = {
        "productId": "cat_otras",
        "productName": "Ventilador Torre",
        "physicalStoreName": "Plaza Vea Miraflores",
        "department": "Lima",
        "province": "Lima",
        "district": "Miraflores",
        "priceFound": 139.0,
        "category": "Otras",
    }
    res_unauth_post = await client.post("/api/v1/community-offers", json=base_payload)
    assert res_unauth_post.status_code == 401
    res_unauth_put = await client.put("/api/v1/community-offers/comm_off_fake", json={"priceFound": 99.0})
    assert res_unauth_put.status_code == 401
    res_unauth_del = await client.delete("/api/v1/community-offers/comm_off_fake")
    assert res_unauth_del.status_code == 401

    # 2. Registrar Usuario A y Usuario B
    headers_a, user_a_id = await _register_test_user(
        client,
        full_name="Ana Torres",
        email="ana.torres@finprice.pe",
    )
    headers_b, user_b_id = await _register_test_user(
        client,
        full_name="Bruno Díaz",
        email="bruno.diaz@finprice.pe",
    )
    assert user_a_id != user_b_id

    # Usuario A publica con authorName="Usuario Comunidad" y luego con "" => usa full_name real
    res_a1 = await client.post(
        "/api/v1/community-offers",
        headers=headers_a,
        json={**base_payload, "authorName": "Usuario Comunidad"},
    )
    assert res_a1.status_code == 201, res_a1.text
    offer_a1 = res_a1.json()
    assert offer_a1["authorUserId"] == user_a_id
    assert offer_a1["authorName"] == "Ana Torres"

    res_a2 = await client.post(
        "/api/v1/community-offers",
        headers=headers_a,
        json={**base_payload, "productName": "Lámpara LED", "authorName": "   "},
    )
    assert res_a2.status_code == 201, res_a2.text
    assert res_a2.json()["authorUserId"] == user_a_id
    assert res_a2.json()["authorName"] == "Ana Torres"

    # Usuario C con full_name vacío => usa prefijo del correo antes de '@'
    user_c_id = str(uuid.uuid4())
    async with session_maker() as session:
        session.add(
            User(
                id=user_c_id,
                email="carlos.mendoza@finprice.pe",
                full_name="",
                password_hash=hash_password("Password123!"),
                is_active=True,
                email_verified=True,
            )
        )
        await session.commit()
    token_c = create_access_token(user_c_id, "carlos.mendoza@finprice.pe")
    headers_c = {"Authorization": f"Bearer {token_c}"}

    res_c = await client.post(
        "/api/v1/community-offers",
        headers=headers_c,
        json={**base_payload, "productName": "Mouse Gamer", "authorName": "Usuario Comunidad"},
    )
    assert res_c.status_code == 201, res_c.text
    assert res_c.json()["authorUserId"] == user_c_id
    assert res_c.json()["authorName"] == "carlos.mendoza"

    # 3. GET sigue siendo público y devuelve authorUserId
    res_public_get = await client.get("/api/v1/community-offers")
    assert res_public_get.status_code == 200
    public_items = {it["id"]: it for it in res_public_get.json()}
    assert public_items[offer_a1["id"]]["authorUserId"] == user_a_id
    assert public_items[res_c.json()["id"]]["authorUserId"] == user_c_id

    # 4. Usuario B recibe 403 al intentar PUT o DELETE sobre la oferta de A
    res_b_put = await client.put(
        f"/api/v1/community-offers/{offer_a1['id']}",
        headers=headers_b,
        json={"priceFound": 1.0},
    )
    assert res_b_put.status_code == 403
    assert "Solo el autor puede modificar o eliminar esta publicación" in res_b_put.json()["detail"]

    res_b_del = await client.delete(
        f"/api/v1/community-offers/{offer_a1['id']}",
        headers=headers_b,
    )
    assert res_b_del.status_code == 403
    assert "Solo el autor puede modificar o eliminar esta publicación" in res_b_del.json()["detail"]

    # Verificar que la oferta de A no fue modificada ni eliminada
    res_check = await client.get("/api/v1/community-offers")
    after_b = {it["id"]: it for it in res_check.json()}
    assert offer_a1["id"] in after_b
    assert after_b[offer_a1["id"]]["priceFound"] == 139.0

    # 5. Publicación heredada con author_user_id=None tampoco puede editarse/eliminarse (403)
    async with session_maker() as session:
        session.add(
            CommunityOfferEntity(
                id="comm_off_legacy_null",
                product_id="cat_otras",
                category="Otras",
                product_name="Oferta Legada",
                physical_store_name="Tienda Centro",
                department="Lima",
                province="Lima",
                district="Lima",
                price_found=99.0,
                photo_uri="",
                comment="",
                timestamp_millis=1700000000000,
                formatted_date="01 Nov 2026, 10:00",
                author_name="Anónimo",
                author_user_id=None,
            )
        )
        await session.commit()

    res_legacy_put = await client.put(
        "/api/v1/community-offers/comm_off_legacy_null",
        headers=headers_a,
        json={"priceFound": 80.0},
    )
    assert res_legacy_put.status_code == 403
    res_legacy_del = await client.delete(
        "/api/v1/community-offers/comm_off_legacy_null",
        headers=headers_a,
    )
    assert res_legacy_del.status_code == 403

    # 6. Usuario A sí puede editar (PUT) y eliminar (DELETE) su propia oferta
    res_a_put = await client.put(
        f"/api/v1/community-offers/{offer_a1['id']}",
        headers=headers_a,
        json={"priceFound": 119.0, "comment": "Precio actualizado por su autor"},
    )
    assert res_a_put.status_code == 200, res_a_put.text
    assert res_a_put.json()["priceFound"] == 119.0
    assert res_a_put.json()["authorUserId"] == user_a_id

    res_a_del = await client.delete(
        f"/api/v1/community-offers/{offer_a1['id']}",
        headers=headers_a,
    )
    assert res_a_del.status_code == 204

    res_final = await client.get("/api/v1/community-offers")
    assert all(it["id"] != offer_a1["id"] for it in res_final.json())


@pytest.mark.asyncio
async def test_legacy_sqlite_migration_drops_fk_and_adds_category(tmp_path):
    """Migra tabla SQLite legada: quita FK, convierte photo_uri a TEXT, agrega author_user_id y limpia content:// rotas."""
    db_file = tmp_path / "legacy_sqlite.db"
    legacy_engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}", future=True)

    @event.listens_for(legacy_engine.sync_engine, "connect")
    def _enable_sqlite_fk(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys = ON")
        cursor.close()

    try:
        async with legacy_engine.begin() as conn:
            await conn.execute(
                text(
                    """
                    CREATE TABLE products (
                        id VARCHAR(80) NOT NULL PRIMARY KEY,
                        title VARCHAR(255) NOT NULL
                    )
                    """
                )
            )
            await conn.execute(
                text(
                    """
                    CREATE TABLE community_offers (
                        id VARCHAR(80) NOT NULL PRIMARY KEY,
                        product_id VARCHAR(80) NOT NULL REFERENCES products(id) ON DELETE CASCADE,
                        product_name VARCHAR(255) NOT NULL,
                        physical_store_name VARCHAR(120) NOT NULL,
                        department VARCHAR(100) NOT NULL,
                        province VARCHAR(100) NOT NULL,
                        district VARCHAR(100) NOT NULL,
                        price_found FLOAT NOT NULL,
                        photo_uri VARCHAR(500),
                        comment TEXT,
                        timestamp_millis BIGINT NOT NULL,
                        formatted_date VARCHAR(100) NOT NULL,
                        author_name VARCHAR(100),
                        created_at DATETIME
                    )
                    """
                )
            )
            await conn.execute(
                text("INSERT INTO products (id, title) VALUES ('prod_legacy_1', 'Producto Legado')")
            )
            await conn.execute(
                text(
                    """
                    INSERT INTO community_offers (
                        id, product_id, product_name, physical_store_name, department,
                        province, district, price_found, photo_uri, comment,
                        timestamp_millis, formatted_date, author_name, created_at
                    ) VALUES (
                        'comm_legacy_1', 'prod_legacy_1', 'Producto Legado', 'Hiraoka Centro',
                        'Lima', 'Lima', 'Lima', 199.0, '', 'Fila previa', 1700000000000,
                        '01 Nov 2026, 10:00', 'Usuario Legado', '2026-11-01 10:00:00'
                    )
                    """
                )
            )
            await conn.execute(
                text(
                    """
                    INSERT INTO community_offers (
                        id, product_id, product_name, physical_store_name, department,
                        province, district, price_found, photo_uri, comment,
                        timestamp_millis, formatted_date, author_name, created_at
                    ) VALUES (
                        'comm_broken_content', 'prod_legacy_1', 'Foto Rota Local', 'Tienda Rota',
                        'Lima', 'Lima', 'Lima', 150.0, 'content://media/external/images/media/42', 'URI local',
                        1700000000001, '01 Nov 2026, 10:01', 'Usuario Legado', '2026-11-01 10:01:00'
                    )
                    """
                )
            )

        # Antes de migrar, la FK rechaza product_id='cat_otras'
        with pytest.raises(IntegrityError):
            async with legacy_engine.begin() as conn:
                await conn.execute(
                    text(
                        """
                        INSERT INTO community_offers (
                            id, product_id, product_name, physical_store_name, department,
                            province, district, price_found, photo_uri, comment,
                            timestamp_millis, formatted_date, author_name
                        ) VALUES (
                            'comm_fail', 'cat_otras', 'Prueba FK', 'Tienda',
                            'Lima', 'Lima', 'Lima', 10.0, '', '', 1700000000002,
                            '01 Nov 2026, 10:02', 'Tester'
                        )
                        """
                    )
                )

        # Ejecutar migración dos veces (idempotente)
        async with legacy_engine.begin() as conn:
            await conn.run_sync(_ensure_new_columns)
            await conn.run_sync(_ensure_new_columns)

        def _inspect_schema(sync_conn):
            insp = inspect(sync_conn)
            col_defs = insp.get_columns("community_offers")
            cols = {c["name"] for c in col_defs}
            col_types = {c["name"]: str(c["type"]).upper() for c in col_defs}
            fks = insp.get_foreign_keys("community_offers")
            idx_names = {idx["name"] for idx in insp.get_indexes("community_offers")}
            return cols, col_types, fks, idx_names

        long_jpeg_data_uri = "data:image/jpeg;base64," + ("/9j/4AAQSkZJRgAB+2=" * 120)
        assert len(long_jpeg_data_uri) > 2000

        async with legacy_engine.begin() as conn:
            cols, col_types, fks, idx_names = await conn.run_sync(_inspect_schema)
            assert "category" in cols
            assert "author_user_id" in cols
            assert "TEXT" in col_types["photo_uri"]
            assert "ix_community_offers_author_user_id" in idx_names
            assert not any(fk.get("referred_table") == "products" for fk in fks)

            await conn.execute(
                text(
                    """
                    INSERT INTO community_offers (
                        id, product_id, category, product_name, physical_store_name, department,
                        province, district, price_found, photo_uri, comment,
                        timestamp_millis, formatted_date, author_name, author_user_id
                    ) VALUES (
                        'comm_cat_1', 'cat_electrodomesticos', 'Electrodomésticos', 'Licuadora Oster',
                        'Plaza Vea', 'Lima', 'Lima', 'Surco', 249.0, :photo_uri, '', 1700000000003,
                        '01 Nov 2026, 10:03', 'Tester', 'user_123'
                    )
                    """
                ),
                {"photo_uri": long_jpeg_data_uri},
            )

            rows = (
                await conn.execute(
                    text(
                        "SELECT id, product_id, category, photo_uri, author_user_id "
                        "FROM community_offers ORDER BY timestamp_millis"
                    )
                )
            ).all()
            assert rows == [
                ("comm_legacy_1", "prod_legacy_1", None, "", None),
                ("comm_cat_1", "cat_electrodomesticos", "Electrodomésticos", long_jpeg_data_uri, "user_123"),
            ]
    finally:
        await legacy_engine.dispose()


def test_legacy_postgres_migration_drops_fk_and_adds_category():
    """Verifica el DDL generado por _ensure_new_columns para Neon PostgreSQL."""
    executed_sql = []

    class _FakeDialect:
        name = "postgresql"

    class _FakeSyncConn:
        dialect = _FakeDialect()

        def execute(self, statement):
            executed_sql.append(str(statement))

    class _FakeInspector:
        def get_table_names(self):
            return ["community_offers"]

        def get_columns(self, table_name):
            assert table_name == "community_offers"
            return [
                {"name": "id", "type": "VARCHAR(80)"},
                {"name": "product_id", "type": "VARCHAR(80)"},
                {"name": "photo_uri", "type": "VARCHAR(500)"},
            ]

        def get_foreign_keys(self, table_name):
            assert table_name == "community_offers"
            return [
                {
                    "name": "community_offers_product_id_fkey",
                    "constrained_columns": ["product_id"],
                    "referred_table": "products",
                    "referred_columns": ["id"],
                }
            ]

    with patch("sqlalchemy.inspect", return_value=_FakeInspector()):
        _ensure_new_columns(_FakeSyncConn())

    assert "ALTER TABLE community_offers ADD COLUMN IF NOT EXISTS category VARCHAR(80)" in executed_sql
    assert "ALTER TABLE community_offers ADD COLUMN IF NOT EXISTS author_user_id VARCHAR(128)" in executed_sql
    assert "ALTER TABLE community_offers ALTER COLUMN photo_uri TYPE TEXT" in executed_sql
    assert (
        'ALTER TABLE community_offers DROP CONSTRAINT IF EXISTS "community_offers_product_id_fkey"'
        in executed_sql
    )
    assert "CREATE INDEX IF NOT EXISTS ix_community_offers_category ON community_offers (category)" in executed_sql
    assert (
        "CREATE INDEX IF NOT EXISTS ix_community_offers_author_user_id ON community_offers (author_user_id)"
        in executed_sql
    )
    assert (
        "DELETE FROM community_offers WHERE author_user_id IS NULL AND photo_uri LIKE 'content://%'"
        in executed_sql
    )

    # Segunda pasada ya migrada: no debe volver a emitir ALTER COLUMN TYPE TEXT
    executed_sql_second = []

    class _FakeMigratedSyncConn:
        dialect = _FakeDialect()

        def execute(self, statement):
            executed_sql_second.append(str(statement))

    class _FakeMigratedInspector:
        def get_table_names(self):
            return ["community_offers"]

        def get_columns(self, table_name):
            return [
                {"name": "id", "type": "VARCHAR(80)"},
                {"name": "product_id", "type": "VARCHAR(80)"},
                {"name": "category", "type": "VARCHAR(80)"},
                {"name": "author_user_id", "type": "VARCHAR(128)"},
                {"name": "photo_uri", "type": "TEXT"},
            ]

        def get_foreign_keys(self, table_name):
            return []

    with patch("sqlalchemy.inspect", return_value=_FakeMigratedInspector()):
        _ensure_new_columns(_FakeMigratedSyncConn())

    assert "ALTER TABLE community_offers ALTER COLUMN photo_uri TYPE TEXT" not in executed_sql_second


@pytest.mark.asyncio
async def test_community_offer_jpeg_data_uri_roundtrip_and_security(community_test_env):
    """Soporta Data URI base64 (JPEG/PNG/WEBP) y URLs http(s) sin recortar ni escapar, rechazando esquemas inseguros."""
    client, _session_maker, _engine, auth_headers, _user_id = community_test_env

    jpeg_data_uri = "data:image/jpeg;base64," + ("/9j/4AAQSkZJRgABAQAAAQABAAD+ab" * 80) + "=="
    assert len(jpeg_data_uri) > 2000

    # 1. Crear y leer oferta con JPEG Data URI > 2,000 caracteres intacto
    res_create = await client.post(
        "/api/v1/community-offers",
        headers=auth_headers,
        json={
            "productId": "cat_otras",
            "productName": "Cafetera Express",
            "physicalStoreName": "Hiraoka Miraflores",
            "department": "Lima",
            "province": "Lima",
            "district": "Miraflores",
            "priceFound": 349.0,
            "photoUri": jpeg_data_uri,
            "category": "Otras",
        },
    )
    assert res_create.status_code == 201, res_create.text
    created = res_create.json()
    assert created["photoUri"] == jpeg_data_uri

    res_get = await client.get("/api/v1/community-offers")
    assert res_get.status_code == 200
    items = res_get.json()
    matched = [it for it in items if it["id"] == created["id"]]
    assert len(matched) == 1
    assert matched[0]["photoUri"] == jpeg_data_uri

    # 2. Aceptar PNG, WEBP y http:// además de actualizar PUT con Data URI > 1,000 chars
    updated_jpeg_uri = "data:image/jpeg;base64," + ("QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVowMTIzNDU2Nzg5+/" * 25) + "="
    assert len(updated_jpeg_uri) > 1000
    res_put = await client.put(
        f"/api/v1/community-offers/{created['id']}",
        headers=auth_headers,
        json={"photoUri": updated_jpeg_uri},
    )
    assert res_put.status_code == 200, res_put.text
    assert res_put.json()["photoUri"] == updated_jpeg_uri

    for valid_uri in (
        "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==",
        "data:image/webp;base64,UklGRh4AAABXRUJQVlA4TBEAAAAvAAAAAAfQ//73v/+BiOh/AAA=",
        "http://cdn.example.com/foto.jpg?w=800&q=85",
        "https://cdn.example.com/foto.jpg?w=800&q=85",
    ):
        res_ok = await client.post(
            "/api/v1/community-offers",
            headers=auth_headers,
            json={
                "productId": "cat_electrodomesticos",
                "productName": "Hervidor Eléctrico",
                "physicalStoreName": "Metro Limatambo",
                "department": "Lima",
                "province": "Lima",
                "district": "San Borja",
                "priceFound": 89.0,
                "photoUri": valid_uri,
                "category": "Electrodomésticos",
            },
        )
        assert res_ok.status_code == 201, f"Falló para {valid_uri}: {res_ok.text}"
        assert res_ok.json()["photoUri"] == valid_uri

    # 3. Rechazar esquemas inseguros y payloads excedidos (> 350 KiB)
    oversized_uri = "data:image/jpeg;base64," + ("A" * 358_401)
    for bad_uri in (
        "javascript:alert(1)",
        "data:text/html;base64,PHNjcmlwdD4=",
        "data:image/svg+xml;base64,PHN2Zz4=",
        "file:///etc/passwd",
        oversized_uri,
    ):
        res_bad = await client.post(
            "/api/v1/community-offers",
            headers=auth_headers,
            json={
                "productId": "cat_otras",
                "productName": "Producto Inválido",
                "physicalStoreName": "Tienda Local",
                "department": "Lima",
                "province": "Lima",
                "district": "Lima",
                "priceFound": 50.0,
                "photoUri": bad_uri,
                "category": "Otras",
            },
        )
        assert res_bad.status_code == 422, f"Debió rechazar {bad_uri[:40]} y devolvió {res_bad.status_code}"


@pytest.mark.asyncio
async def test_seed_sync_preserves_cat_prefix_community_offers(community_test_env):
    """sync_and_upsert_catalog conserva ofertas comunitarias cat_* tras ambas ramas de limpieza."""
    client, session_maker, _engine, auth_headers, _user_id = community_test_env

    for pid, cat, pname in (
        ("cat_otras", "Otras", "Termo Acero 1L"),
        ("cat_electrodomesticos", "Electrodomésticos", "Freidora de Aire 5L"),
    ):
        res = await client.post(
            "/api/v1/community-offers",
            headers=auth_headers,
            json={
                "productId": pid,
                "productName": pname,
                "physicalStoreName": "Tottus Lima Norte",
                "department": "Lima",
                "province": "Lima",
                "district": "Independencia",
                "priceFound": 199.0,
                "category": cat,
            },
        )
        assert res.status_code == 201

    async with session_maker() as session:
        # Primera sincronización (siembra inicial) y segunda sincronización (catálogo ya sembrado)
        await sync_and_upsert_catalog(session=session)
        await sync_and_upsert_catalog(session=session)

        res_rows = await session.execute(
            select(CommunityOfferEntity).order_by(CommunityOfferEntity.product_id)
        )
        offers = res_rows.scalars().all()
        assert [(o.product_id, o.category) for o in offers] == [
            ("cat_electrodomesticos", "Electrodomésticos"),
            ("cat_otras", "Otras"),
        ]
