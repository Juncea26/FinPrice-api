"""
Pruebas unitarias e integrales (sobre SQLite temporal aislado) para el WAF y Rate Limiter:
1. Ráfagas realistas de lectura móvil en caché RAM (45-60+ GET /api/v1/products/{id}, /categories, /stores)
   desde una misma IP responden 200 OK sin falsos positivos ni baneo en IP_BLACKLIST.
2. Exceder el límite de lectura de catálogo en GET (240/min) devuelve HTTP 429 con Retry-After
   y NUNCA agrega la IP a IP_BLACKLIST ni devuelve 403.
3. Bloqueos dinámicos temporales por ataques reales (SQLi, XSS, path traversal, abuso reiterado en auth)
   expiran automáticamente tras el TTL de 5 minutos (300s), limpiando entradas expiradas, mientras
   STATIC_IP_BLACKLIST permanece bloqueada.
4. Límites estrictos en OTP/auth y pagos siguen devolviendo HTTP 429 normalmente.
"""
from unittest.mock import patch
import uuid

import httpx
from httpx import ASGITransport, AsyncClient
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import settings
from app.core.database import Base, _ensure_new_columns, get_read_db, get_write_db
from app.core.rate_limiter import auth_rate_limiter, reset_rate_limits
from app.core.security import (
    IP_BLACKLIST,
    MAX_VIOLATIONS_BEFORE_BLACKLIST,
    STATIC_IP_BLACKLIST,
    rate_limiter,
)
from app.models.entities import PriceHistoryEntity, ProductEntity, StoreOfferEntity
from app.services.catalog_service import catalog_service
from main import app

_ORIG_ASYNC_POST = httpx.AsyncClient.post


@pytest_asyncio.fixture
async def waf_test_env(tmp_path, monkeypatch):
    """BD SQLite temporal aislada con catálogo mínimo sembrado y estado de seguridad limpio."""
    db_file = tmp_path / "waf_rate_limit.db"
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

    async with SessionMaker() as s:
        s.add(
            ProductEntity(
                id="prod_fav_phone",
                title="Apple iPhone 16 128GB",
                category="Smartphones",
                brand="Apple",
                best_price=3299.0,
                original_price=4499.0,
                best_store_name="Falabella",
                best_store_url="https://www.falabella.com.pe/falabella-pe/product/20687062",
                discount_percentage=27,
                available_stores_count=1,
                image_url="https://media.falabella.com/falabellaPE/20687062_1/public",
            )
        )
        s.add(
            StoreOfferEntity(
                product_id="prod_fav_phone",
                store_id="falabella",
                store_name="Falabella",
                price=3299.0,
                original_price=4499.0,
                offer_url="https://www.falabella.com.pe/falabella-pe/product/20687062",
                is_best_price=True,
            )
        )
        s.add(
            PriceHistoryEntity(
                product_id="prod_fav_phone",
                day_offset=0,
                date_label="Hoy",
                recorded_date="2026-12-02",
                price=3299.0,
            )
        )
        await s.commit()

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

    monkeypatch.setattr(settings, "JWT_SECRET_KEY", "test_jwt_secret_waf_2026")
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
    monkeypatch.setattr(settings, "MERCADOPAGO_WEBHOOK_SECRET", "whsec_waf_test_2026")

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
            yield client
    finally:
        app.dependency_overrides.pop(get_write_db, None)
        app.dependency_overrides.pop(get_read_db, None)
        rate_limiter.reset()
        reset_rate_limits()
        catalog_service.invalidate_cache()
        await test_engine.dispose()


@pytest.mark.asyncio
async def test_catalog_burst_60_product_detail_requests_no_false_positive_ban(waf_test_env):
    """
    Simula una app móvil abriendo con 22+ favoritos: 60 peticiones rápidas GET /api/v1/products/{id}
    (más listado, /categories, /stores y /history) desde la misma IP responden 200 OK sin 403 ni baneo.
    """
    client = waf_test_env
    mobile_ip = "190.236.12.34"
    headers = {"X-Forwarded-For": mobile_ip}

    for path in ("/api/v1/products", "/api/v1/categories", "/api/v1/stores"):
        res = await client.get(path, headers=headers)
        assert res.status_code == 200, f"Fallo en {path}: {res.status_code}"

    for idx in range(60):
        res_detail = await client.get("/api/v1/products/prod_fav_phone", headers=headers)
        assert res_detail.status_code == 200, (
            f"Falso positivo en petición #{idx + 1}: {res_detail.status_code} {res_detail.text}"
        )
        assert res_detail.json()["id"] == "prod_fav_phone"

    res_hist = await client.get("/api/v1/products/prod_fav_phone/history", headers=headers)
    assert res_hist.status_code == 200
    assert mobile_ip not in IP_BLACKLIST


@pytest.mark.asyncio
async def test_catalog_get_rate_limit_returns_429_with_retry_after_and_never_bans(
    waf_test_env, monkeypatch
):
    """
    Exceder el límite realista de lectura en caché RAM (240/min) solo devuelve 429 con Retry-After,
    nunca agrega la IP a IP_BLACKLIST ni devuelve 403, y se recupera tras avanzar 61s.
    """
    client = waf_test_env
    clock_t = [50_000.0]
    monkeypatch.setattr(rate_limiter, "_clock", lambda: clock_t[0])
    monkeypatch.setattr(IP_BLACKLIST, "_clock", lambda: clock_t[0])

    client_ip = "190.236.55.99"
    headers = {"X-Forwarded-For": client_ip}
    limit = settings.RATE_LIMIT_READ_PER_MINUTE
    assert limit >= 240

    catalog_paths = (
        "/api/v1/products/prod_fav_phone",
        "/api/v1/categories",
        "/api/v1/stores",
    )
    for i in range(limit):
        path = catalog_paths[i % len(catalog_paths)]
        r = await client.get(path, headers=headers)
        assert r.status_code == 200, f"Fallo en lectura #{i + 1} ({path}): {r.status_code}"

    # Superar incluso 10 veces seguidas (> MAX_VIOLATIONS_BEFORE_BLACKLIST=5) debe devolver 429, nunca 403
    for j in range(10):
        r_429 = await client.get("/api/v1/products/prod_fav_phone", headers=headers)
        assert r_429.status_code == 429, f"Esperado 429 en exceso #{j + 1}, recibido {r_429.status_code}"
        retry_after = int(r_429.headers.get("Retry-After", "0"))
        assert retry_after >= 1
        assert client_ip not in IP_BLACKLIST

    # Al avanzar fuera de la ventana de 60s, la IP vuelve a operar normalmente
    clock_t[0] += 61.0
    r_recovered = await client.get("/api/v1/products/prod_fav_phone", headers=headers)
    assert r_recovered.status_code == 200
    assert client_ip not in IP_BLACKLIST


@pytest.mark.asyncio
async def test_dynamic_ip_ban_ttl_expires_automatically_for_real_attacks(
    waf_test_env, monkeypatch
):
    """
    Los ataques reales (SQLi, XSS, path traversal) aplican ban temporal de 5 minutos (300s) en
    IP_BLACKLIST, que expira automáticamente al cumplirse el TTL y purga las entradas expiradas.
    """
    client = waf_test_env
    clock_t = [100_000.0]
    monkeypatch.setattr(rate_limiter, "_clock", lambda: clock_t[0])
    monkeypatch.setattr(IP_BLACKLIST, "_clock", lambda: clock_t[0])

    attack_cases = [
        ("198.51.100.201", "/api/v1/products?search=' OR 1=1 --"),
        ("198.51.100.202", "/api/v1/products?search=<script>alert(1)</script>"),
        ("198.51.100.203", "/api/v1/products?search=../../etc/passwd"),
        ("198.51.100.204", "/api/v1/products/%2e%2e%2f%2e%2e%2fetc%2fpasswd"),
    ]

    for ip, attack_url in attack_cases:
        res_attack = await client.get(attack_url, headers={"X-Forwarded-For": ip})
        assert res_attack.status_code == 403, f"Ataque no bloqueado ({attack_url}): {res_attack.status_code}"
        assert int(res_attack.headers.get("Retry-After", "0")) == settings.WAF_DYNAMIC_BAN_TTL_SECONDS
        assert ip in IP_BLACKLIST
        assert IP_BLACKLIST.is_dynamically_banned(ip)

    assert IP_BLACKLIST.dynamic_count() == len(attack_cases)

    # Dentro del TTL (t + 299s): las IPs siguen bloqueadas con 403 incluso en peticiones legítimas
    clock_t[0] += 299.0
    for ip, _ in attack_cases:
        res_still_banned = await client.get("/api/v1/stores", headers={"X-Forwarded-For": ip})
        assert res_still_banned.status_code == 403
        assert ip in IP_BLACKLIST

    # Pasado el TTL de 5 minutos (t + 301s): expira automáticamente y limpia entradas expiradas
    clock_t[0] += 2.0
    assert IP_BLACKLIST.dynamic_count() == 0
    for ip, _ in attack_cases:
        assert ip not in IP_BLACKLIST
        res_unbanned = await client.get("/api/v1/stores", headers={"X-Forwarded-For": ip})
        assert res_unbanned.status_code == 200

    # La lista negra estática permanece protegida incluso después de avanzar mucho tiempo
    clock_t[0] += 10_000.0
    static_ip = next(iter(STATIC_IP_BLACKLIST))
    assert static_ip in IP_BLACKLIST
    res_static = await client.get("/api/v1/stores", headers={"X-Forwarded-For": static_ip})
    assert res_static.status_code == 403


@pytest.mark.asyncio
async def test_repeated_abuse_on_auth_triggers_temp_ban_and_expires_after_ttl(
    waf_test_env, monkeypatch
):
    """
    El abuso repetido (429 consecutivos >= MAX_VIOLATIONS_BEFORE_BLACKLIST) en POST /api/v1/auth/*
    dispara ban temporal 403 en IP_BLACKLIST que expira automáticamente al pasar el TTL de 5 minutos.
    """
    client = waf_test_env
    clock_t = [200_000.0]
    monkeypatch.setattr(rate_limiter, "_clock", lambda: clock_t[0])
    monkeypatch.setattr(IP_BLACKLIST, "_clock", lambda: clock_t[0])
    monkeypatch.setattr(auth_rate_limiter, "_clock", lambda: clock_t[0])

    attacker_ip = "203.0.113.180"
    headers = {"X-Forwarded-For": attacker_ip}

    # 5 registros válidos permitidos por IP cada hora
    for idx in range(5):
        r_ok = await client.post(
            "/api/v1/auth/register",
            headers=headers,
            json={
                "full_name": f"Abuse Tester {idx}",
                "email": f"abuse{idx}@finprice.pe",
                "password": "Password123!",
            },
        )
        assert r_ok.status_code == 201

    # Primeros 4 excesos devuelven 429 sin banear aún la IP
    for extra in range(MAX_VIOLATIONS_BEFORE_BLACKLIST - 1):
        r_429 = await client.post(
            "/api/v1/auth/register",
            headers=headers,
            json={
                "full_name": f"Abuse Over {extra}",
                "email": f"abuseover{extra}@finprice.pe",
                "password": "Password123!",
            },
        )
        assert r_429.status_code == 429
        assert "Retry-After" in r_429.headers
        assert attacker_ip not in IP_BLACKLIST

    # Al alcanzar MAX_VIOLATIONS_BEFORE_BLACKLIST (5ta infracción 429), se activa ban temporal 403
    r_ban = await client.post(
        "/api/v1/auth/register",
        headers=headers,
        json={
            "full_name": "Abuse Trigger Ban",
            "email": "abusetrig@finprice.pe",
            "password": "Password123!",
        },
    )
    assert r_ban.status_code == 403
    assert int(r_ban.headers.get("Retry-After", "0")) == settings.WAF_DYNAMIC_BAN_TTL_SECONDS
    assert attacker_ip in IP_BLACKLIST
    assert IP_BLACKLIST.is_dynamically_banned(attacker_ip)

    # Mientras dure el TTL de 5 min, incluso lecturas quedan bloqueadas con 403
    r_blocked_read = await client.get("/api/v1/stores", headers=headers)
    assert r_blocked_read.status_code == 403

    # Pasado el TTL (301s), la IP se desbloquea automáticamente
    clock_t[0] += settings.WAF_DYNAMIC_BAN_TTL_SECONDS + 1
    assert attacker_ip not in IP_BLACKLIST
    r_restored = await client.get("/api/v1/stores", headers=headers)
    assert r_restored.status_code == 200


@pytest.mark.asyncio
async def test_strict_otp_auth_and_payment_rate_limits_still_return_429(waf_test_env):
    """
    Confirma que los límites estrictos anti-bot en registro, OTP, login y pagos
    siguen devolviendo HTTP 429 con Retry-After normalmente.
    """
    client = waf_test_env

    # 1. Registro: 5/IP/hora -> 6to intento 429
    reg_headers = {"X-Forwarded-For": "198.51.100.31"}
    last_token = None
    for idx in range(5):
        r = await client.post(
            "/api/v1/auth/register",
            headers=reg_headers,
            json={
                "full_name": f"Strict User {idx}",
                "email": f"strict{idx}@finprice.pe",
                "password": "Password123!",
            },
        )
        assert r.status_code == 201
        if idx == 0:
            last_token = r.json()["access_token"]

    r_reg_429 = await client.post(
        "/api/v1/auth/register",
        headers=reg_headers,
        json={
            "full_name": "Strict Blocked",
            "email": "strictblocked@finprice.pe",
            "password": "Password123!",
        },
    )
    assert r_reg_429.status_code == 429
    assert "Retry-After" in r_reg_429.headers

    # 2. Envío OTP (forgot-password): 3/correo/15m -> 4to intento 429
    otp_headers = {"X-Forwarded-For": "198.51.100.32"}
    for _ in range(3):
        r_otp = await client.post(
            "/api/v1/auth/forgot-password",
            headers=otp_headers,
            json={"email": "strict-otp@finprice.pe"},
        )
        assert r_otp.status_code == 200

    r_otp_429 = await client.post(
        "/api/v1/auth/forgot-password",
        headers=otp_headers,
        json={"email": "strict-otp@finprice.pe"},
    )
    assert r_otp_429.status_code == 429
    assert "Retry-After" in r_otp_429.headers

    # 3. Login: 10 fallos por IP/correo en 15m -> 11vo intento 429
    login_headers = {"X-Forwarded-For": "198.51.100.33"}
    for _ in range(10):
        r_bad = await client.post(
            "/api/v1/auth/login",
            headers=login_headers,
            json={"email": "strict0@finprice.pe", "password": "WrongPassword!"},
        )
        assert r_bad.status_code == 401

    r_login_429 = await client.post(
        "/api/v1/auth/login",
        headers=login_headers,
        json={"email": "strict0@finprice.pe", "password": "Password123!"},
    )
    assert r_login_429.status_code == 429
    assert "Retry-After" in r_login_429.headers

    # 4. Pagos checkout: 5 intentos por usuario en 10m -> 6to intento 429
    async def fake_declined_post(self, url, *args, headers=None, json=None, **kwargs):
        if not str(url).startswith("https://api.mercadopago.com/"):
            return await _ORIG_ASYNC_POST(self, url, *args, headers=headers, json=json, **kwargs)
        return httpx.Response(
            201,
            json={
                "id": "ORD_STRICT_TEST",
                "status": "failed",
                "status_detail": "cc_rejected_other_reason",
                "transactions": {
                    "payments": [
                        {"status": "rejected", "status_detail": "cc_rejected_other_reason"}
                    ]
                },
            },
        )

    pay_headers = {
        "Authorization": f"Bearer {last_token}",
        "X-Forwarded-For": "198.51.100.34",
    }
    with patch.object(httpx.AsyncClient, "post", new=fake_declined_post):
        for idx in range(5):
            r_pay = await client.post(
                "/api/v1/payments/checkout",
                headers=pay_headers,
                json={
                    "token": f"tok_strict_{idx}_abcdef",
                    "payment_method": "yape",
                    "payment_method_id": "yape",
                    "idempotency_key": str(uuid.uuid4()),
                },
            )
            assert r_pay.status_code == 200

        r_pay_429 = await client.post(
            "/api/v1/payments/checkout",
            headers=pay_headers,
            json={
                "token": "tok_strict_6_abcdef",
                "payment_method": "yape",
                "payment_method_id": "yape",
                "idempotency_key": str(uuid.uuid4()),
            },
        )
        assert r_pay_429.status_code == 429
        assert "Retry-After" in r_pay_429.headers
