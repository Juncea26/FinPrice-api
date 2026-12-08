"""
Pruebas unitarias e integrales (sobre SQLite temporal aislado) para el endpoint proxy
seguro del Asesor de Compras IA (`POST /api/v1/assistant/chat`) con `httpx` puro:

1. Protección con JWT (`401` sin cabecera o con token inválido).
2. Respuesta `503` en español cuando `GROQ_API_KEY` está vacía o solo con espacios.
3. Respuesta `200` exitosa mockeando `httpx`, validando headers, prompt oficial + `systemContext`,
   recorte de contenido y cero filtración de `GROQ_API_KEY` en respuesta o logs.
4. Traducción limpia en español de errores `429`, timeouts (`ReadTimeout`), `401/403` y `5xx` de Groq.
5. Validación estricta `422` de payloads inválidos (longitud, roles, `temperature`, `maxTokens`).
6. Rate limit de `20/min` por usuario protegiendo la cuota de Groq.
"""
import json
from typing import Any, Dict, List, Tuple
from unittest.mock import patch

import httpx
from httpx import ASGITransport, AsyncClient
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.v1.assistant import (
    FINPRICE_ASSISTANT_SYSTEM_PROMPT,
    GROQ_CHAT_COMPLETIONS_URL,
    _extract_assistant_intent,
)
from app.core.config import Settings, settings
from app.core.database import Base, _ensure_new_columns, get_read_db, get_write_db
from app.core.rate_limiter import reset_rate_limits
from app.core.security import rate_limiter
from app.models.entities import PriceHistoryEntity, ProductEntity, StoreOfferEntity
from app.models.schemas import AssistantMessageSchema
from app.services.catalog_service import catalog_service
from main import app

_ORIG_ASYNC_POST = httpx.AsyncClient.post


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


def _collect_caplog_text(caplog) -> str:
    chunks = [caplog.text]
    for rec in caplog.records:
        chunks.append(rec.getMessage())
        for val in rec.__dict__.values():
            chunks.append(str(val))
    return "\n".join(chunks)


@pytest_asyncio.fixture
async def assistant_test_env(tmp_path, monkeypatch):
    """BD SQLite temporal aislada con dependencias FastAPI sobreescritas y settings Groq de prueba."""
    db_file = tmp_path / "assistant_chat.db"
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

    monkeypatch.setattr(settings, "JWT_SECRET_KEY", "test_jwt_secret_assistant_2026")
    monkeypatch.setattr(settings, "JWT_EXPIRE_DAYS", 30)
    monkeypatch.setattr(settings, "BREVO_API_KEY", None)
    monkeypatch.setattr(settings, "BREVO_SENDER_EMAIL", None)
    monkeypatch.setattr(settings, "GROQ_API_KEY", "gsk_test_super_secret_key_99999")
    monkeypatch.setattr(settings, "GROQ_MODEL", "openai/gpt-oss-120b")
    monkeypatch.setattr(settings, "GROQ_TIMEOUT_SECONDS", 35.0)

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


def test_groq_settings_defaults_and_validators(monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_MODEL", raising=False)
    monkeypatch.delenv("GROQ_TIMEOUT_SECONDS", raising=False)

    default_cfg = Settings(_env_file=None)
    assert default_cfg.GROQ_API_KEY == ""
    assert default_cfg.GROQ_MODEL == "openai/gpt-oss-120b"
    assert default_cfg.GROQ_TIMEOUT_SECONDS == 35.0

    custom_cfg = Settings(
        _env_file=None,
        GROQ_API_KEY="  gsk_custom_env_key  ",
        GROQ_MODEL="  llama-3.3-70b-versatile  ",
        GROQ_TIMEOUT_SECONDS="18.5",
    )
    assert custom_cfg.GROQ_API_KEY == "gsk_custom_env_key"
    assert custom_cfg.GROQ_MODEL == "llama-3.3-70b-versatile"
    assert custom_cfg.GROQ_TIMEOUT_SECONDS == 18.5

    blank_cfg = Settings(
        _env_file=None,
        GROQ_API_KEY=None,
        GROQ_MODEL="   ",
        GROQ_TIMEOUT_SECONDS="",
    )
    assert blank_cfg.GROQ_API_KEY == ""
    assert blank_cfg.GROQ_MODEL == "openai/gpt-oss-120b"
    assert blank_cfg.GROQ_TIMEOUT_SECONDS == 35.0


@pytest.mark.asyncio
async def test_assistant_chat_requires_jwt_401(assistant_test_env):
    client = assistant_test_env
    valid_body = {
        "messages": [{"role": "user", "content": "¿Qué celular conviene en Perú por S/ 1500?"}]
    }

    res_missing = await client.post("/api/v1/assistant/chat", json=valid_body)
    assert res_missing.status_code == 401

    res_invalid = await client.post(
        "/api/v1/assistant/chat",
        headers={"Authorization": "Bearer invalid.jwt.token"},
        json=valid_body,
    )
    assert res_invalid.status_code == 401


@pytest.mark.asyncio
async def test_assistant_chat_returns_503_when_groq_api_key_missing(
    assistant_test_env, monkeypatch
):
    client = assistant_test_env
    jwt_tok, _ = await _register_user(
        client,
        full_name="Sin Clave Groq",
        email="nokey@finprice.pe",
    )

    outbound_calls: List[str] = []

    async def spy_post(self, url, *args, headers=None, json=None, **kwargs):
        if str(url) == GROQ_CHAT_COMPLETIONS_URL:
            outbound_calls.append(str(url))
            return httpx.Response(200, json={})
        return await _ORIG_ASYNC_POST(self, url, *args, headers=headers, json=json, **kwargs)

    with patch.object(httpx.AsyncClient, "post", new=spy_post):
        monkeypatch.setattr(settings, "GROQ_API_KEY", "")
        res_empty = await client.post(
            "/api/v1/assistant/chat",
            headers={"Authorization": f"Bearer {jwt_tok}"},
            json={"messages": [{"role": "user", "content": "Recomiéndame una laptop"}]},
        )
        assert res_empty.status_code == 503
        detail_empty = res_empty.json()["detail"].lower()
        assert "no está disponible" in detail_empty or "no está configurado" in detail_empty

        monkeypatch.setattr(settings, "GROQ_API_KEY", "   ")
        res_spaces = await client.post(
            "/api/v1/assistant/chat",
            headers={"Authorization": f"Bearer {jwt_tok}"},
            json={"messages": [{"role": "user", "content": "Recomiéndame una laptop"}]},
        )
        assert res_spaces.status_code == 503

    assert outbound_calls == []


@pytest.mark.asyncio
async def test_assistant_chat_success_200_and_zero_key_leak(assistant_test_env, caplog):
    client = assistant_test_env
    secret_key = settings.GROQ_API_KEY
    jwt_tok, _ = await _register_user(
        client,
        full_name="Usuario Pro",
        email="advisor200@finprice.pe",
    )

    captured_requests: List[Dict[str, Any]] = []

    async def fake_groq_post(self, url, *args, headers=None, json=None, **kwargs):
        if str(url) != GROQ_CHAT_COMPLETIONS_URL:
            return await _ORIG_ASYNC_POST(self, url, *args, headers=headers, json=json, **kwargs)
        captured_requests.append(
            {
                "url": str(url),
                "headers": dict(headers or {}),
                "json": json,
            }
        )
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl_finprice_001",
                "model": "openai/gpt-oss-120b",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": "  Según tu contexto, el mejor precio actual en Falabella es S/ 3,299.  ",
                        },
                    }
                ],
            },
        )

    with caplog.at_level("DEBUG"), patch.object(httpx.AsyncClient, "post", new=fake_groq_post):
        res = await client.post(
            "/api/v1/assistant/chat",
            headers={"Authorization": f"Bearer {jwt_tok}"},
            json={
                "messages": [
                    {"role": "user", "content": "  Hola, busco un iPhone 16  "},
                    {"role": "assistant", "content": "  Claro, dime qué capacidad prefieres.  "},
                    {"role": "user", "content": "  De 128GB, ¿dónde está más barato?\nGracias  "},
                ],
                "systemContext": "  Producto: iPhone 16 128GB | Falabella: S/ 3,299 | Ripley: S/ 3,499  ",
                "temperature": 0.25,
                "maxTokens": 512,
            },
        )

    assert res.status_code == 200, res.text
    data = res.json()
    assert data == {
        "reply": "Según tu contexto, el mejor precio actual en Falabella es S/ 3,299.",
        "model": "openai/gpt-oss-120b",
        "recommendedProducts": [],
    }
    assert secret_key not in res.text
    assert f"Bearer {secret_key}" not in res.text

    assert len(captured_requests) == 1
    req = captured_requests[0]
    assert req["url"] == GROQ_CHAT_COMPLETIONS_URL
    assert req["headers"]["Authorization"] == f"Bearer {secret_key}"
    assert req["json"]["model"] == "openai/gpt-oss-120b"
    assert req["json"]["temperature"] == 0.25
    assert req["json"]["max_tokens"] == 512

    sent_messages = req["json"]["messages"]
    assert len(sent_messages) == 4
    assert sent_messages[0]["role"] == "system"
    assert "FinPrice" in sent_messages[0]["content"]
    assert "Perú" in sent_messages[0]["content"]
    assert "Producto: iPhone 16 128GB | Falabella: S/ 3,299 | Ripley: S/ 3,499" in sent_messages[0]["content"]
    assert sent_messages[1] == {"role": "user", "content": "Hola, busco un iPhone 16"}
    assert sent_messages[2] == {"role": "assistant", "content": "Claro, dime qué capacidad prefieres."}
    assert sent_messages[3] == {"role": "user", "content": "De 128GB, ¿dónde está más barato?\nGracias"}

    full_logs = _collect_caplog_text(caplog)
    assert secret_key not in full_logs
    assert f"Bearer {secret_key}" not in full_logs


@pytest.mark.asyncio
async def test_assistant_chat_groq_429_and_timeout_and_upstream_errors(
    assistant_test_env, caplog
):
    client = assistant_test_env
    secret_key = settings.GROQ_API_KEY
    jwt_tok, _ = await _register_user(
        client,
        full_name="Errores Groq",
        email="errors@finprice.pe",
    )

    scenario = {"mode": "429"}

    async def fake_groq_errors(self, url, *args, headers=None, json=None, **kwargs):
        if str(url) != GROQ_CHAT_COMPLETIONS_URL:
            return await _ORIG_ASYNC_POST(self, url, *args, headers=headers, json=json, **kwargs)
        mode = scenario["mode"]
        if mode == "429":
            return httpx.Response(
                429,
                headers={"Retry-After": "12"},
                json={"error": {"message": f"Rate limit exceeded for key {secret_key}"}},
            )
        if mode == "timeout":
            raise httpx.ReadTimeout(f"Read timed out calling Groq with {secret_key}")
        if mode == "connect_error":
            raise httpx.ConnectError(f"Connection failed with {secret_key}")
        if mode == "401":
            return httpx.Response(
                401,
                json={"error": {"message": f"Invalid API key {secret_key}"}},
            )
        if mode == "403":
            return httpx.Response(
                403,
                json={"error": {"message": f"Forbidden key {secret_key}"}},
            )
        return httpx.Response(
            500,
            json={"error": {"message": f"Upstream crash {secret_key}"}},
        )

    payload = {"messages": [{"role": "user", "content": "Compara precios de tablets"}]}

    with caplog.at_level("DEBUG"), patch.object(httpx.AsyncClient, "post", new=fake_groq_errors):
        scenario["mode"] = "429"
        res_429 = await client.post(
            "/api/v1/assistant/chat",
            headers={"Authorization": f"Bearer {jwt_tok}"},
            json=payload,
        )
        assert res_429.status_code == 429
        assert res_429.headers.get("Retry-After") == "12"
        assert "demasiadas solicitudes" in res_429.json()["detail"].lower()
        assert secret_key not in res_429.text

        scenario["mode"] = "timeout"
        res_timeout = await client.post(
            "/api/v1/assistant/chat",
            headers={"Authorization": f"Bearer {jwt_tok}"},
            json=payload,
        )
        assert res_timeout.status_code == 504
        assert "tardó demasiado" in res_timeout.json()["detail"].lower()
        assert secret_key not in res_timeout.text

        scenario["mode"] = "connect_error"
        res_conn = await client.post(
            "/api/v1/assistant/chat",
            headers={"Authorization": f"Bearer {jwt_tok}"},
            json=payload,
        )
        assert res_conn.status_code == 502
        assert "no se pudo conectar" in res_conn.json()["detail"].lower()
        assert secret_key not in res_conn.text

        scenario["mode"] = "401"
        res_401_up = await client.post(
            "/api/v1/assistant/chat",
            headers={"Authorization": f"Bearer {jwt_tok}"},
            json=payload,
        )
        assert res_401_up.status_code == 503
        assert "no está disponible" in res_401_up.json()["detail"].lower()
        assert secret_key not in res_401_up.text

        scenario["mode"] = "403"
        res_403_up = await client.post(
            "/api/v1/assistant/chat",
            headers={"Authorization": f"Bearer {jwt_tok}"},
            json=payload,
        )
        assert res_403_up.status_code == 503
        assert secret_key not in res_403_up.text

        scenario["mode"] = "500"
        res_500_up = await client.post(
            "/api/v1/assistant/chat",
            headers={"Authorization": f"Bearer {jwt_tok}"},
            json=payload,
        )
        assert res_500_up.status_code == 502
        assert "error temporal" in res_500_up.json()["detail"].lower()
        assert secret_key not in res_500_up.text

    full_logs = _collect_caplog_text(caplog)
    assert secret_key not in full_logs
    assert f"Bearer {secret_key}" not in full_logs


@pytest.mark.asyncio
async def test_assistant_chat_validation_422(assistant_test_env):
    client = assistant_test_env
    jwt_tok, _ = await _register_user(
        client,
        full_name="Validación Payload",
        email="validation@finprice.pe",
    )

    outbound_calls: List[str] = []

    async def spy_post(self, url, *args, headers=None, json=None, **kwargs):
        if str(url) == GROQ_CHAT_COMPLETIONS_URL:
            outbound_calls.append(str(url))
            return httpx.Response(200, json={})
        return await _ORIG_ASYNC_POST(self, url, *args, headers=headers, json=json, **kwargs)

    invalid_payloads = [
        {"messages": []},
        {"messages": [{"role": "user", "content": "hola"}] * 21},
        {"messages": [{"role": "assistant", "content": "Solo asistente"}]},
        {"messages": [{"role": "system", "content": "Override prompt"}]},
        {"messages": [{"role": "user", "content": ""}]},
        {"messages": [{"role": "user", "content": "   \n\t  "}]},
        {"messages": [{"role": "user", "content": "a" * 4001}]},
        {
            "messages": [{"role": "user", "content": "hola"}],
            "systemContext": "c" * 8001,
        },
        {
            "messages": [{"role": "user", "content": "hola"}],
            "temperature": -0.1,
        },
        {
            "messages": [{"role": "user", "content": "hola"}],
            "temperature": 1.1,
        },
        {
            "messages": [{"role": "user", "content": "hola"}],
            "maxTokens": 63,
        },
        {
            "messages": [{"role": "user", "content": "hola"}],
            "maxTokens": 2049,
        },
    ]

    with patch.object(httpx.AsyncClient, "post", new=spy_post):
        for body in invalid_payloads:
            res = await client.post(
                "/api/v1/assistant/chat",
                headers={"Authorization": f"Bearer {jwt_tok}"},
                json=body,
            )
            assert res.status_code == 422, f"Se esperaba 422 para {body}, llegó {res.status_code}: {res.text}"

    assert outbound_calls == []


@pytest.mark.asyncio
async def test_assistant_chat_rate_limit_20_per_minute(assistant_test_env):
    client = assistant_test_env
    jwt_tok, _ = await _register_user(
        client,
        full_name="Rate Limit",
        email="ratelimit@finprice.pe",
    )

    groq_calls = {"count": 0}

    async def fake_groq_ok(self, url, *args, headers=None, json=None, **kwargs):
        if str(url) != GROQ_CHAT_COMPLETIONS_URL:
            return await _ORIG_ASYNC_POST(self, url, *args, headers=headers, json=json, **kwargs)
        groq_calls["count"] += 1
        return httpx.Response(
            200,
            json={
                "model": "openai/gpt-oss-120b",
                "choices": [{"message": {"role": "assistant", "content": "Respuesta ok"}}],
            },
        )

    with patch.object(httpx.AsyncClient, "post", new=fake_groq_ok):
        for idx in range(20):
            res = await client.post(
                "/api/v1/assistant/chat",
                headers={"Authorization": f"Bearer {jwt_tok}"},
                json={"messages": [{"role": "user", "content": f"Consulta {idx + 1}"}]},
            )
            assert res.status_code == 200, res.text

        res_blocked = await client.post(
            "/api/v1/assistant/chat",
            headers={"Authorization": f"Bearer {jwt_tok}"},
            json={"messages": [{"role": "user", "content": "Consulta 21"}]},
        )
        assert res_blocked.status_code == 429
        assert int(res_blocked.headers.get("Retry-After", "0")) >= 1
        assert "demasiados intentos" in res_blocked.json()["detail"].lower()

    assert groq_calls["count"] == 20


@pytest_asyncio.fixture
async def seeded_assistant_env(tmp_path, monkeypatch):
    """BD SQLite temporal con catálogo multi-categoría sembrado para probar búsqueda del asesor."""
    db_file = tmp_path / "assistant_seeded.db"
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

    seeded_rows = [
        {
            "id": "prod_lap_celeron",
            "title": "Laptop Lenovo IdeaPad 1 Intel Celeron N4020 4GB 128GB SSD",
            "category": "Laptops",
            "brand": "Lenovo",
            "best_price": 899.0,
            "original_price": 1099.0,
            "store_id": "falabella",
            "store_name": "Falabella",
            "url": "https://www.falabella.com.pe/falabella-pe/product/1001",
            "specs": {
                "Marca": "Lenovo",
                "Procesador": "Intel Celeron N4020",
                "Memoria RAM": "4 GB",
                "Almacenamiento": "128 GB SSD",
            },
        },
        {
            "id": "prod_lap_i5",
            "title": "Laptop HP Pavilion 15 Intel Core i5 8GB 512GB SSD",
            "category": "Laptops",
            "brand": "HP",
            "best_price": 2199.0,
            "original_price": 2699.0,
            "store_id": "ripley",
            "store_name": "Ripley",
            "url": "https://simple.ripley.com.pe/producto/1002",
            "specs": {
                "Marca": "HP",
                "Procesador": "Intel Core i5",
                "Memoria RAM": "8 GB",
                "Almacenamiento": "512 GB SSD",
            },
        },
        {
            "id": "prod_lap_i7",
            "title": "Laptop Lenovo IdeaPad Slim 5 Intel Core i7 16GB 512GB SSD",
            "category": "Laptops",
            "brand": "Lenovo",
            "best_price": 3299.0,
            "original_price": 3999.0,
            "store_id": "hiraoka",
            "store_name": "Hiraoka",
            "url": "https://hiraoka.com.pe/producto/1003",
            "specs": {
                "Marca": "Lenovo",
                "Procesador": "Intel Core i7",
                "Memoria RAM": "16 GB",
                "Almacenamiento": "512 GB SSD",
            },
        },
        {
            "id": "prod_lap_ryzen7",
            "title": "Laptop ASUS TUF Gaming Ryzen 7 32GB 1TB SSD RTX 4060",
            "category": "Laptops",
            "brand": "Asus",
            "best_price": 5499.0,
            "original_price": 6499.0,
            "store_id": "falabella",
            "store_name": "Falabella",
            "url": "https://www.falabella.com.pe/falabella-pe/product/1004",
            "specs": {
                "Marca": "Asus",
                "Procesador": "AMD Ryzen 7",
                "Memoria RAM": "32 GB",
                "Almacenamiento": "1 TB SSD",
            },
        },
        {
            "id": "prod_lap_trap_funda",
            "title": "Funda protectora acolchada para Laptop 15.6 pulgadas",
            "category": "Laptops",
            "brand": "Targus",
            "best_price": 49.0,
            "original_price": 69.0,
            "store_id": "falabella",
            "store_name": "Falabella",
            "url": "https://www.falabella.com.pe/falabella-pe/product/1005",
            "specs": {"Marca": "Targus"},
        },
        {
            "id": "prod_tab_s9fe",
            "title": "Tablet Samsung Galaxy Tab S9 FE 128GB 6GB RAM",
            "category": "Tablets",
            "brand": "Samsung",
            "best_price": 1699.0,
            "original_price": 1999.0,
            "store_id": "falabella",
            "store_name": "Falabella",
            "url": "https://www.falabella.com.pe/falabella-pe/product/2001",
            "specs": {
                "Marca": "Samsung",
                "Memoria RAM": "6 GB",
                "Almacenamiento": "128 GB",
            },
        },
        {
            "id": "prod_tab_ipad10",
            "title": "Apple iPad 10ma Generación 64GB WiFi",
            "category": "Tablets",
            "brand": "Apple",
            "best_price": 1599.0,
            "original_price": 1899.0,
            "store_id": "ripley",
            "store_name": "Ripley",
            "url": "https://simple.ripley.com.pe/producto/2002",
            "specs": {"Marca": "Apple", "Almacenamiento": "64 GB"},
        },
        {
            "id": "prod_tab_xiaomi6",
            "title": "Tablet Xiaomi Pad 6 256GB 8GB RAM",
            "category": "Tablets",
            "brand": "Xiaomi",
            "best_price": 1399.0,
            "original_price": 1699.0,
            "store_id": "hiraoka",
            "store_name": "Hiraoka",
            "url": "https://hiraoka.com.pe/producto/2003",
            "specs": {
                "Marca": "Xiaomi",
                "Memoria RAM": "8 GB",
                "Almacenamiento": "256 GB",
            },
        },
        {
            "id": "prod_phone_s25",
            "title": "Samsung Galaxy S25 Ultra 256GB 12GB",
            "category": "Smartphones",
            "brand": "Samsung",
            "best_price": 4499.0,
            "original_price": 4999.0,
            "store_id": "falabella",
            "store_name": "Falabella",
            "url": "https://www.falabella.com.pe/falabella-pe/product/3001",
            "specs": {
                "Marca": "Samsung",
                "Memoria RAM": "12 GB",
                "Almacenamiento": "256 GB",
            },
        },
        {
            "id": "prod_phone_a15",
            "title": "Samsung Galaxy A15 128GB 4GB",
            "category": "Smartphones",
            "brand": "Samsung",
            "best_price": 599.0,
            "original_price": 749.0,
            "store_id": "efe",
            "store_name": "Efe",
            "url": "https://www.efe.com.pe/producto/3002",
            "specs": {
                "Marca": "Samsung",
                "Memoria RAM": "4 GB",
                "Almacenamiento": "128 GB",
            },
        },
        {
            "id": "prod_acc_mouse",
            "title": "Mouse Gamer Logitech G203 Lightsync",
            "category": "Accesorios PC",
            "brand": "Logitech",
            "best_price": 79.0,
            "original_price": 119.0,
            "store_id": "hiraoka",
            "store_name": "Hiraoka",
            "url": "https://hiraoka.com.pe/producto/4001",
            "specs": {"Marca": "Logitech"},
        },
        {
            "id": "prod_acc_cable",
            "title": "Cable USB-C carga rápida 2m",
            "category": "Accesorios PC",
            "brand": "Anker",
            "best_price": 29.0,
            "original_price": 45.0,
            "store_id": "falabella",
            "store_name": "Falabella",
            "url": "https://www.falabella.com.pe/falabella-pe/product/4002",
            "specs": {"Marca": "Anker"},
        },
        {
            "id": "prod_acc_base",
            "title": "Base refrigerante para laptop 5 ventiladores",
            "category": "Accesorios PC",
            "brand": "Havit",
            "best_price": 69.0,
            "original_price": 99.0,
            "store_id": "ripley",
            "store_name": "Ripley",
            "url": "https://simple.ripley.com.pe/producto/4003",
            "specs": {"Marca": "Havit"},
        },
        {
            "id": "prod_tv_oled",
            "title": "Smart TV LG OLED 55 pulgadas 4K UHD",
            "category": "TVs",
            "brand": "LG",
            "best_price": 3999.0,
            "original_price": 4999.0,
            "store_id": "falabella",
            "store_name": "Falabella",
            "url": "https://www.falabella.com.pe/falabella-pe/product/5001",
            "specs": {"Marca": "LG", "Pantalla": "55 pulgadas", "Resolución": "4K UHD"},
        },
    ]

    async with SessionMaker() as s:
        for row in seeded_rows:
            discount = round(
                ((row["original_price"] - row["best_price"]) / row["original_price"]) * 100
            )
            s.add(
                ProductEntity(
                    id=row["id"],
                    title=row["title"],
                    category=row["category"],
                    brand=row["brand"],
                    best_price=row["best_price"],
                    original_price=row["original_price"],
                    best_store_name=row["store_name"],
                    best_store_url=row["url"],
                    discount_percentage=discount,
                    available_stores_count=1,
                    image_url="https://media.falabella.com/falabellaPE/20687062_1/public",
                    tech_specs_json=json.dumps(row["specs"], ensure_ascii=False),
                )
            )
            s.add(
                StoreOfferEntity(
                    product_id=row["id"],
                    store_id=row["store_id"],
                    store_name=row["store_name"],
                    price=row["best_price"],
                    original_price=row["original_price"],
                    offer_url=row["url"],
                    is_best_price=True,
                )
            )
            s.add(
                PriceHistoryEntity(
                    product_id=row["id"],
                    day_offset=0,
                    date_label="Hoy",
                    recorded_date="2026-12-07",
                    price=row["best_price"],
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

    monkeypatch.setattr(settings, "JWT_SECRET_KEY", "test_jwt_secret_assistant_seeded_2026")
    monkeypatch.setattr(settings, "JWT_EXPIRE_DAYS", 30)
    monkeypatch.setattr(settings, "BREVO_API_KEY", None)
    monkeypatch.setattr(settings, "BREVO_SENDER_EMAIL", None)
    monkeypatch.setattr(settings, "GROQ_API_KEY", "gsk_test_seeded_key_99999")
    monkeypatch.setattr(settings, "GROQ_MODEL", "openai/gpt-oss-120b")
    monkeypatch.setattr(settings, "GROQ_TIMEOUT_SECONDS", 35.0)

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
async def test_assistant_laptop_for_engineering_injects_only_laptops_and_prioritizes_performance(
    seeded_assistant_env,
):
    client = seeded_assistant_env
    jwt_tok, _ = await _register_user(
        client,
        full_name="Ingeniero FinPrice",
        email="ing@finprice.pe",
    )

    captured_payloads: List[Dict[str, Any]] = []

    async def fake_groq_post(self, url, *args, headers=None, json=None, **kwargs):
        if str(url) != GROQ_CHAT_COMPLETIONS_URL:
            return await _ORIG_ASYNC_POST(self, url, *args, headers=headers, json=json, **kwargs)
        captured_payloads.append(json)
        reply_json = (
            '{"recommendedProductId": "prod_lap_i7", '
            '"message": "Para ingeniería te recomiendo 2 opciones: Lenovo IdeaPad Slim 5 (S/ 3,299) y ASUS TUF Gaming Ryzen 7 (S/ 5,499)."}'
        )
        return httpx.Response(
            200,
            json={
                "model": "openai/gpt-oss-120b",
                "choices": [{"message": {"role": "assistant", "content": reply_json}}],
            },
        )

    android_dirty_context = (
        "Catálogo parcial enviado por Android:\n"
        "- prod_phone_a15: Samsung Galaxy A15 (Smartphones) - S/ 599\n"
        "- prod_acc_cable: Cable USB-C carga rápida 2m (Accesorios PC) - S/ 29\n"
        'Responde únicamente en JSON con {"recommendedProductId": "<id o null>", "message": "<texto>"}.'
    )

    with patch.object(httpx.AsyncClient, "post", new=fake_groq_post):
        res = await client.post(
            "/api/v1/assistant/chat",
            headers={"Authorization": f"Bearer {jwt_tok}"},
            json={
                "messages": [{"role": "user", "content": "Laptop para ingeniería"}],
                "systemContext": android_dirty_context,
            },
        )

    assert res.status_code == 200, res.text
    res_data = res.json()
    assert res_data["model"] == "openai/gpt-oss-120b"
    assert (
        res_data["reply"]
        == "Para ingeniería te recomiendo 2 opciones: Lenovo IdeaPad Slim 5 (S/ 3,299) y ASUS TUF Gaming Ryzen 7 (S/ 5,499)."
    )
    assert "recommendedProductId" not in res_data["reply"]
    assert not res_data["reply"].lstrip().startswith("{")

    rec_products = res_data["recommendedProducts"]
    assert [p["id"] for p in rec_products] == ["prod_lap_i7", "prod_lap_ryzen7"]
    assert rec_products[0] == {
        "id": "prod_lap_i7",
        "title": "Laptop Lenovo IdeaPad Slim 5 Intel Core i7 16GB 512GB SSD",
        "category": "Laptops",
        "imageUrl": "https://media.falabella.com/falabellaPE/20687062_1/public",
        "bestPrice": 3299.0,
        "bestStore": "Hiraoka",
    }
    assert rec_products[1] == {
        "id": "prod_lap_ryzen7",
        "title": "Laptop ASUS TUF Gaming Ryzen 7 32GB 1TB SSD RTX 4060",
        "category": "Laptops",
        "imageUrl": "https://media.falabella.com/falabellaPE/20687062_1/public",
        "bestPrice": 5499.0,
        "bestStore": "Falabella",
    }

    assert len(captured_payloads) == 1
    system_prompt = captured_payloads[0]["messages"][0]["content"]

    assert "CATÁLOGO OFICIAL EN VIVO DE FINPRICE" in system_prompt
    assert "category=Laptops" in system_prompt
    assert "prod_lap_ryzen7" in system_prompt
    assert "prod_lap_i7" in system_prompt
    assert "prod_lap_i5" in system_prompt
    assert "prod_lap_celeron" in system_prompt

    for forbidden in (
        "prod_phone_s25",
        "prod_phone_a15",
        "prod_acc_mouse",
        "prod_acc_cable",
        "prod_acc_base",
        "prod_lap_trap_funda",
        "prod_tab_s9fe",
        "prod_tv_oled",
        "Smartphones",
        "Accesorios PC",
    ):
        assert forbidden not in system_prompt

    # Perfil ingeniería/performance prioriza laptops 32GB/16GB/8GB antes que Celeron 4GB
    assert system_prompt.index("prod_lap_ryzen7") < system_prompt.index("prod_lap_i5")
    assert system_prompt.index("prod_lap_i7") < system_prompt.index("prod_lap_celeron")
    assert system_prompt.index("prod_lap_i5") < system_prompt.index("prod_lap_celeron")

    # Reglas obligatorias de 2 opciones (o 1 si no hay más), sin Markdown y preservación de formato JSON Android
    assert "2 opciones concretas" in FINPRICE_ASSISTANT_SYSTEM_PROMPT
    assert "1 sola opción" in FINPRICE_ASSISTANT_SYSTEM_PROMPT
    assert "NO uses asteriscos ni sintaxis Markdown" in FINPRICE_ASSISTANT_SYSTEM_PROMPT
    assert "1️⃣" in FINPRICE_ASSISTANT_SYSTEM_PROMPT
    assert "2️⃣" in FINPRICE_ASSISTANT_SYSTEM_PROMPT
    assert "2 opciones concretas" in system_prompt
    assert "recommendedProductId" in system_prompt
    assert "message" in system_prompt


@pytest.mark.asyncio
async def test_assistant_tablets_for_university_injects_only_tablets(seeded_assistant_env):
    client = seeded_assistant_env
    jwt_tok, _ = await _register_user(
        client,
        full_name="Estudiante Uni",
        email="tablets@finprice.pe",
    )

    captured_payloads: List[Dict[str, Any]] = []

    async def fake_groq_post(self, url, *args, headers=None, json=None, **kwargs):
        if str(url) != GROQ_CHAT_COMPLETIONS_URL:
            return await _ORIG_ASYNC_POST(self, url, *args, headers=headers, json=json, **kwargs)
        captured_payloads.append(json)
        return httpx.Response(
            200,
            json={
                "model": "openai/gpt-oss-120b",
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "Te recomiendo Xiaomi Pad 6 (S/ 1,399) y Galaxy Tab S9 FE (S/ 1,699).",
                        }
                    }
                ],
            },
        )

    with patch.object(httpx.AsyncClient, "post", new=fake_groq_post):
        res = await client.post(
            "/api/v1/assistant/chat",
            headers={"Authorization": f"Bearer {jwt_tok}"},
            json={"messages": [{"role": "user", "content": "Tablets para universidad"}]},
        )

    assert res.status_code == 200, res.text
    res_data = res.json()
    assert [p["id"] for p in res_data["recommendedProducts"]] == [
        "prod_tab_xiaomi6",
        "prod_tab_s9fe",
    ]
    assert res_data["recommendedProducts"][0]["bestPrice"] == 1399.0
    assert res_data["recommendedProducts"][0]["bestStore"] == "Hiraoka"
    assert res_data["recommendedProducts"][1]["bestPrice"] == 1699.0
    assert res_data["recommendedProducts"][1]["bestStore"] == "Falabella"

    assert len(captured_payloads) == 1
    system_prompt = captured_payloads[0]["messages"][0]["content"]

    assert "category=Tablets" in system_prompt
    assert "prod_tab_s9fe" in system_prompt
    assert "prod_tab_ipad10" in system_prompt
    assert "prod_tab_xiaomi6" in system_prompt
    assert "2 opciones concretas" in system_prompt
    assert "1 sola opción" in system_prompt

    for forbidden in ("prod_lap_", "prod_phone_", "prod_acc_", "prod_tv_"):
        assert forbidden not in system_prompt


@pytest.mark.asyncio
async def test_assistant_budget_followup_single_match_and_empty_category(seeded_assistant_env):
    client = seeded_assistant_env
    jwt_tok, _ = await _register_user(
        client,
        full_name="Seguimiento Presupuesto",
        email="followup@finprice.pe",
    )

    captured_payloads: List[Dict[str, Any]] = []

    async def fake_groq_post(self, url, *args, headers=None, json=None, **kwargs):
        if str(url) != GROQ_CHAT_COMPLETIONS_URL:
            return await _ORIG_ASYNC_POST(self, url, *args, headers=headers, json=json, **kwargs)
        captured_payloads.append(json)
        return httpx.Response(
            200,
            json={
                "model": "openai/gpt-oss-120b",
                "choices": [{"message": {"role": "assistant", "content": "Respuesta de prueba"}}],
            },
        )

    with patch.object(httpx.AsyncClient, "post", new=fake_groq_post):
        # 1. Seguimiento con presupuesto (debe heredar Laptops + performance y excluir Ryzen 7 de S/ 5499)
        res_followup = await client.post(
            "/api/v1/assistant/chat",
            headers={"Authorization": f"Bearer {jwt_tok}"},
            json={
                "messages": [
                    {"role": "user", "content": "Busco laptop para ingeniería"},
                    {"role": "assistant", "content": "¿Cuál es tu presupuesto aproximado en soles?"},
                    {"role": "user", "content": "Mejor por menos de S/ 3500"},
                ]
            },
        )
        assert res_followup.status_code == 200

        # 2. Categoría con un único producto real en catálogo (TVs)
        res_single = await client.post(
            "/api/v1/assistant/chat",
            headers={"Authorization": f"Bearer {jwt_tok}"},
            json={"messages": [{"role": "user", "content": "Busco un Smart TV OLED"}]},
        )
        assert res_single.status_code == 200

        # 3. Categoría sin productos en catálogo (Impresoras)
        res_empty = await client.post(
            "/api/v1/assistant/chat",
            headers={"Authorization": f"Bearer {jwt_tok}"},
            json={"messages": [{"role": "user", "content": "Necesito una impresora EcoTank"}]},
        )
        assert res_empty.status_code == 200

    assert len(captured_payloads) == 3

    prompt_followup = captured_payloads[0]["messages"][0]["content"]
    assert "prod_lap_i7" in prompt_followup
    assert "prod_lap_i5" in prompt_followup
    assert "prod_lap_ryzen7" not in prompt_followup
    assert "prod_phone_" not in prompt_followup
    assert "prod_acc_" not in prompt_followup
    assert prompt_followup.index("prod_lap_i7") < prompt_followup.index("prod_lap_i5")

    prompt_single = captured_payloads[1]["messages"][0]["content"]
    assert "prod_tv_oled" in prompt_single
    assert "Solo existe 1 producto real que cumple" in prompt_single
    assert "prod_lap_" not in prompt_single

    prompt_empty = captured_payloads[2]["messages"][0]["content"]
    assert "0 productos encontrados" in prompt_empty
    assert "Impresoras" in prompt_empty
    for forbidden in ("prod_lap_", "prod_tab_", "prod_phone_", "prod_acc_", "prod_tv_"):
        assert forbidden not in prompt_empty


def test_assistant_intent_detection_all_categories_and_disambiguation():
    category_samples = [
        ("MacBook o laptop para programación", "Laptops"),
        ("iPad o tablet para clases", "Tablets"),
        ("Celular Samsung Galaxy S25 o Xiaomi", "Smartphones"),
        ("Smart TV QLED de 55 pulgadas", "TVs"),
        ("Monitor para programación de 27 pulgadas", "Monitores"),
        ("Impresora multifuncional EcoTank", "Impresoras"),
        ("Consola PS5 o Nintendo Switch", "Consolas"),
        ("Audífonos earbuds o AirPods", "Audífonos"),
        ("Smartwatch o reloj inteligente", "Smartwatches"),
        ("Barra de sonido soundbar JBL", "Audio"),
        ("Cámara GoPro o drone DJI", "Cámaras"),
        ("Router mesh WiFi o disco duro", "Almacenamiento y Redes"),
        ("Mouse para laptop o base refrigerante", "Accesorios PC"),
        ("Cámara de seguridad o foco inteligente Alexa", "Smart Home"),
    ]
    for query, expected_cat in category_samples:
        intent = _extract_assistant_intent(
            [AssistantMessageSchema(role="user", content=query)]
        )
        assert intent.category == expected_cat, f"{query!r} -> {intent.category!r}"

    # Casos de desambiguación y presupuesto/perfil
    tab_intent = _extract_assistant_intent(
        [AssistantMessageSchema(role="user", content="Samsung Galaxy Tab S9")]
    )
    assert tab_intent.category == "Tablets"

    ssd_laptop_intent = _extract_assistant_intent(
        [AssistantMessageSchema(role="user", content="Laptop con SSD 512GB y buena pantalla")]
    )
    assert ssd_laptop_intent.category == "Laptops"

    ssd_only_intent = _extract_assistant_intent(
        [AssistantMessageSchema(role="user", content="SSD para laptop de 1TB")]
    )
    assert ssd_only_intent.category == "Almacenamiento y Redes"

    budget_phone_intent = _extract_assistant_intent(
        [AssistantMessageSchema(role="user", content="Celular económico menos de 1200 soles")]
    )
    assert budget_phone_intent.category == "Smartphones"
    assert budget_phone_intent.max_budget == 1200.0
    assert budget_phone_intent.usage_profile == "budget"

    eng_intent = _extract_assistant_intent(
        [AssistantMessageSchema(role="user", content="PC para AutoCAD y arquitectura hasta S/ 4,500")]
    )
    assert eng_intent.category == "Laptops"
    assert eng_intent.max_budget == 4500.0
    assert eng_intent.usage_profile == "performance"


@pytest.mark.asyncio
async def test_assistant_recommended_products_cards_2_1_0_and_markdown_cleanup(
    seeded_assistant_env,
):
    client = seeded_assistant_env
    jwt_tok, _ = await _register_user(
        client,
        full_name="Tarjetas Recomendadas",
        email="cards@finprice.pe",
    )

    scenario = {"mode": "two_plain_markdown"}

    async def fake_groq_post(self, url, *args, headers=None, json=None, **kwargs):
        if str(url) != GROQ_CHAT_COMPLETIONS_URL:
            return await _ORIG_ASYNC_POST(self, url, *args, headers=headers, json=json, **kwargs)
        mode = scenario["mode"]
        if mode == "two_plain_markdown":
            content = (
                "### Opciones recomendadas\n\n"
                "1️⃣ **Laptop Lenovo IdeaPad Slim 5 Intel Core i7 16GB 512GB SSD**\n"
                "* Precio: S/ 3,299 en Hiraoka\n"
                "* Ideal calidad-precio para ingeniería.\n\n"
                "2️⃣ **Laptop ASUS TUF Gaming Ryzen 7 32GB 1TB SSD RTX 4060**\n"
                "* Precio: S/ 5,499 en Falabella"
            )
        elif mode == "two_json_fenced":
            content = (
                "```json\n"
                '{"recommendedProductIds": ["prod_lap_ryzen7", "prod_lap_i5"], '
                '"message": "1️⃣ **ASUS TUF Gaming Ryzen 7** a S/ 5,499 en Falabella.\\n'
                '2️⃣ **HP Pavilion 15 Core i5** a S/ 2,199 en Ripley."}\n'
                "```"
            )
        elif mode == "one_tv":
            content = (
                "1️⃣ Smart TV LG OLED 55 pulgadas 4K UHD a S/ 3,999 en Falabella. "
                "Es la única opción OLED disponible en el catálogo."
            )
        elif mode == "zero_empty_category":
            content = (
                "Actualmente no tenemos impresoras disponibles en el catálogo de FinPrice."
            )
        else:
            content = (
                "Para elegir una laptop de ingeniería, prioriza al menos 16 GB de RAM, "
                "SSD de 512 GB y un procesador Core i7 o Ryzen 7."
            )

        return httpx.Response(
            200,
            json={
                "model": "openai/gpt-oss-120b",
                "choices": [{"message": {"role": "assistant", "content": content}}],
            },
        )

    with patch.object(httpx.AsyncClient, "post", new=fake_groq_post):
        # (a) 2 laptops en texto plano con Markdown -> limpia Markdown y devuelve 2 tarjetas reales
        scenario["mode"] = "two_plain_markdown"
        res_two_plain = await client.post(
            "/api/v1/assistant/chat",
            headers={"Authorization": f"Bearer {jwt_tok}"},
            json={"messages": [{"role": "user", "content": "Laptop para ingeniería"}]},
        )
        assert res_two_plain.status_code == 200, res_two_plain.text
        d_plain = res_two_plain.json()
        assert "**" not in d_plain["reply"]
        assert "*" not in d_plain["reply"]
        assert "#" not in d_plain["reply"]
        assert "1️⃣" in d_plain["reply"]
        assert "2️⃣" in d_plain["reply"]
        assert "• Precio: S/ 3,299 en Hiraoka" in d_plain["reply"]
        assert [p["id"] for p in d_plain["recommendedProducts"]] == [
            "prod_lap_i7",
            "prod_lap_ryzen7",
        ]
        assert d_plain["recommendedProducts"][0] == {
            "id": "prod_lap_i7",
            "title": "Laptop Lenovo IdeaPad Slim 5 Intel Core i7 16GB 512GB SSD",
            "category": "Laptops",
            "imageUrl": "https://media.falabella.com/falabellaPE/20687062_1/public",
            "bestPrice": 3299.0,
            "bestStore": "Hiraoka",
        }
        assert d_plain["recommendedProducts"][1] == {
            "id": "prod_lap_ryzen7",
            "title": "Laptop ASUS TUF Gaming Ryzen 7 32GB 1TB SSD RTX 4060",
            "category": "Laptops",
            "imageUrl": "https://media.falabella.com/falabellaPE/20687062_1/public",
            "bestPrice": 5499.0,
            "bestStore": "Falabella",
        }

        # (b) JSON con recommendedProductIds en bloque fenced -> extrae mensaje limpio y 2 tarjetas
        scenario["mode"] = "two_json_fenced"
        res_two_json = await client.post(
            "/api/v1/assistant/chat",
            headers={"Authorization": f"Bearer {jwt_tok}"},
            json={"messages": [{"role": "user", "content": "Laptop para programación"}]},
        )
        assert res_two_json.status_code == 200, res_two_json.text
        d_json = res_two_json.json()
        assert "recommendedProductIds" not in d_json["reply"]
        assert not d_json["reply"].lstrip().startswith("{")
        assert "**" not in d_json["reply"]
        assert "*" not in d_json["reply"]
        assert [p["id"] for p in d_json["recommendedProducts"]] == [
            "prod_lap_ryzen7",
            "prod_lap_i5",
        ]
        assert d_json["recommendedProducts"][1]["bestPrice"] == 2199.0
        assert d_json["recommendedProducts"][1]["bestStore"] == "Ripley"

        # (c) Solo 1 producto real disponible (TVs) -> devuelve exactamente 1 tarjeta
        scenario["mode"] = "one_tv"
        res_one = await client.post(
            "/api/v1/assistant/chat",
            headers={"Authorization": f"Bearer {jwt_tok}"},
            json={"messages": [{"role": "user", "content": "Busco un Smart TV OLED"}]},
        )
        assert res_one.status_code == 200, res_one.text
        d_one = res_one.json()
        assert len(d_one["recommendedProducts"]) == 1
        assert d_one["recommendedProducts"][0] == {
            "id": "prod_tv_oled",
            "title": "Smart TV LG OLED 55 pulgadas 4K UHD",
            "category": "TVs",
            "imageUrl": "https://media.falabella.com/falabellaPE/20687062_1/public",
            "bestPrice": 3999.0,
            "bestStore": "Falabella",
        }

        # (d) 0 coincidencias (categoría vacía y texto genérico sin productos) -> lista vacía
        scenario["mode"] = "zero_empty_category"
        res_zero_empty = await client.post(
            "/api/v1/assistant/chat",
            headers={"Authorization": f"Bearer {jwt_tok}"},
            json={"messages": [{"role": "user", "content": "Impresora EcoTank"}]},
        )
        assert res_zero_empty.status_code == 200
        assert res_zero_empty.json()["recommendedProducts"] == []

        scenario["mode"] = "zero_generic_advice"
        res_zero_generic = await client.post(
            "/api/v1/assistant/chat",
            headers={"Authorization": f"Bearer {jwt_tok}"},
            json={"messages": [{"role": "user", "content": "Laptop para ingeniería"}]},
        )
        assert res_zero_generic.status_code == 200
        assert res_zero_generic.json()["recommendedProducts"] == []
