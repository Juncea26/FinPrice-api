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
from typing import Any, Dict, List, Tuple
from unittest.mock import patch

import httpx
from httpx import ASGITransport, AsyncClient
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.v1.assistant import GROQ_CHAT_COMPLETIONS_URL
from app.core.config import Settings, settings
from app.core.database import Base, _ensure_new_columns, get_read_db, get_write_db
from app.core.rate_limiter import reset_rate_limits
from app.core.security import rate_limiter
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
