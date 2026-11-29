"""
Pruebas unitarias de resiliencia de base de datos (Neon PostgreSQL / asyncpg) y sesiones cortas:
1. Configuración de `create_async_engine` (pool_pre_ping, pool_recycle=240, pool_timeout=30,
   connect_args asyncpg) sin romper SQLite en pruebas.
2. Detección de desconexiones transitorias (`ConnectionDoesNotExistError`, `DBAPIError`,
   `OperationalError`, `InterfaceError`) y exclusión de errores no transitorios (`IntegrityError`, `ValueError`).
3. Reintento automático (máximo 2 intentos) en `run_with_short_session` con rollback, descarte
   de conexión muerta (`invalidate`) y nueva sesión limpia.
4. Garantía en `CollectorOrchestrator.sync_all_catalog_products` y `crawl_categories` de que:
   - NUNCA hay una `AsyncSession` abierta durante peticiones HTTP.
   - Una desconexión transitoria al persistir se recupera automáticamente sin tumbar el corte.
   - Un fallo imprevisto en un producto individual se registra y continúa con el resto del catálogo.
"""
import json
import logging
from typing import Any, List
from unittest.mock import patch

import asyncpg
import pytest
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError, IntegrityError, InterfaceError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.collectors.category_crawler import crawl_categories
from app.collectors.orchestrator import CATALOG_PRODUCTS, orchestrator
from app.core.database import (
    ASYNCPG_CONNECT_ARGS,
    POOL_RECYCLE_SECONDS,
    POOL_TIMEOUT_SECONDS,
    Base,
    build_async_engine_kwargs,
    is_transient_db_disconnect_error,
    run_with_short_session,
)
from app.models.entities import ProductEntity, StoreListing, StoreOfferEntity


def test_async_engine_kwargs_postgres_and_sqlite(tmp_path):
    """Verifica pool_pre_ping, pool_recycle=240, pool_timeout=30 y connect_args asyncpg sin romper SQLite."""
    assert POOL_RECYCLE_SECONDS == 240
    assert POOL_TIMEOUT_SECONDS == 30
    assert ASYNCPG_CONNECT_ARGS == {"timeout": 30, "command_timeout": 60}

    pg_url = "postgresql+asyncpg://user:pass@ep-demo.us-east-2.aws.neon.tech/neondb?ssl=require"
    pg_kwargs = build_async_engine_kwargs(pg_url, use_null_pool=False)
    assert pg_kwargs["pool_pre_ping"] is True
    assert pg_kwargs["pool_recycle"] == 240
    assert pg_kwargs["pool_timeout"] == 30
    assert pg_kwargs["connect_args"] == {"timeout": 30, "command_timeout": 60}

    pg_engine = create_async_engine(pg_url, **pg_kwargs)
    assert pg_engine.pool._pre_ping is True
    assert pg_engine.pool._recycle == 240
    assert pg_engine.pool._timeout == 30

    sqlite_url = f"sqlite+aiosqlite:///{tmp_path / 'engine_cfg_test.db'}"
    sqlite_kwargs = build_async_engine_kwargs(sqlite_url, use_null_pool=False)
    assert sqlite_kwargs["pool_pre_ping"] is True
    assert sqlite_kwargs["connect_args"] == {"check_same_thread": False}
    assert "pool_timeout" not in sqlite_kwargs
    assert "command_timeout" not in sqlite_kwargs["connect_args"]

    sqlite_engine = create_async_engine(sqlite_url, **sqlite_kwargs)
    assert sqlite_engine.pool._pre_ping is True


def test_is_transient_db_disconnect_error_classification():
    """Clasifica correctamente desconexiones transitorias de Neon/asyncpg frente a errores lógicos."""
    conn_dead = asyncpg.exceptions.ConnectionDoesNotExistError(
        "connection was closed in the middle of operation"
    )
    wrapped_dbapi = DBAPIError("SELECT 1", {}, conn_dead, connection_invalidated=True)
    op_err = OperationalError("UPDATE products SET best_price = 1", {}, RuntimeError("server closed the connection"))
    iface_err = InterfaceError("SELECT 1", {}, RuntimeError("connection is closed"))

    assert is_transient_db_disconnect_error(conn_dead) is True
    assert is_transient_db_disconnect_error(wrapped_dbapi) is True
    assert is_transient_db_disconnect_error(op_err) is True
    assert is_transient_db_disconnect_error(iface_err) is True

    integrity_err = IntegrityError("INSERT INTO products ...", {}, RuntimeError("duplicate key"))
    assert is_transient_db_disconnect_error(integrity_err) is False
    assert is_transient_db_disconnect_error(ValueError("invalid payload")) is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "transient_exc",
    [
        DBAPIError(
            "UPDATE products SET best_price = 1829",
            {},
            asyncpg.exceptions.ConnectionDoesNotExistError(
                "connection was closed in the middle of operation"
            ),
            connection_invalidated=True,
        ),
        OperationalError(
            "SELECT * FROM products",
            {},
            RuntimeError("server closed the connection unexpectedly"),
        ),
    ],
)
async def test_run_with_short_session_retries_on_transient_disconnect_and_discards_connection(
    transient_exc,
):
    """
    Simula una desconexión transitoria en el intento 1 y verifica que `run_with_short_session`
    hace rollback, descarta/invalida la conexión muerta y completa el trabajo en el intento 2
    con una sesión limpia.
    """
    created_sessions: List[Any] = []

    class FakeShortSession:
        def __init__(self, idx: int):
            self.idx = idx
            self.rolled_back = False
            self.invalidated = False
            self.closed = False

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            self.closed = True
            return False

        async def rollback(self):
            self.rolled_back = True

        async def invalidate(self):
            self.invalidated = True

    def factory():
        sess = FakeShortSession(len(created_sessions) + 1)
        created_sessions.append(sess)
        return sess

    seen_session_ids: List[int] = []

    async def flaky_op(sess: FakeShortSession) -> str:
        seen_session_ids.append(sess.idx)
        if sess.idx == 1:
            raise transient_exc
        return "persisted_ok"

    result = await run_with_short_session(
        flaky_op,
        session_factory=factory,
        max_attempts=2,
        operation_name="test_neon_reconnect",
        retry_delay_seconds=0.0,
    )

    assert result == "persisted_ok"
    assert seen_session_ids == [1, 2]
    assert len(created_sessions) == 2
    assert created_sessions[0].rolled_back is True
    assert created_sessions[0].invalidated is True
    assert created_sessions[0].closed is True
    assert created_sessions[1].rolled_back is False
    assert created_sessions[1].closed is True


@pytest.mark.asyncio
async def test_run_with_short_session_stops_after_max_attempts_and_skips_non_transient():
    """Respeta el máximo de 2 intentos ante desconexión persistente y no reintenta errores no transitorios."""
    calls_disconnect = 0

    class MinimalSession:
        def __init__(self):
            self.rolled_back = False
            self.invalidated = False

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def rollback(self):
            self.rolled_back = True

        async def invalidate(self):
            self.invalidated = True

    sessions_disconnect: List[MinimalSession] = []

    def factory_disconnect():
        s = MinimalSession()
        sessions_disconnect.append(s)
        return s

    async def always_dead(_sess):
        nonlocal calls_disconnect
        calls_disconnect += 1
        raise asyncpg.exceptions.ConnectionDoesNotExistError(
            "connection was closed in the middle of operation"
        )

    with pytest.raises(asyncpg.exceptions.ConnectionDoesNotExistError):
        await run_with_short_session(
            always_dead,
            session_factory=factory_disconnect,
            max_attempts=2,
            operation_name="test_max_attempts",
            retry_delay_seconds=0.0,
        )
    assert calls_disconnect == 2
    assert all(s.rolled_back and s.invalidated for s in sessions_disconnect)

    # Error no transitorio -> 1 solo intento, rollback sin invalidar ni reintentar
    sessions_logic: List[MinimalSession] = []

    def factory_logic():
        s = MinimalSession()
        sessions_logic.append(s)
        return s

    async def logic_bug(_sess):
        raise ValueError("dato inválido")

    with pytest.raises(ValueError, match="dato inválido"):
        await run_with_short_session(
            logic_bug,
            session_factory=factory_logic,
            max_attempts=2,
            operation_name="test_no_retry_value_error",
            retry_delay_seconds=0.0,
        )
    assert len(sessions_logic) == 1
    assert sessions_logic[0].rolled_back is True
    assert sessions_logic[0].invalidated is False


@pytest.mark.asyncio
async def test_orchestrator_short_sessions_no_db_during_http_and_recovers_from_disconnect(tmp_path):
    """
    Verifica en un corte completo de `sync_all_catalog_products`:
    1. Mientras se ejecutan peticiones HTTP (`fetch_page`), `open_sessions == 0` (cero sesiones abiertas).
    2. Una desconexión transitoria de Neon (`ConnectionDoesNotExistError` dentro de `DBAPIError`)
       en el `commit` de un producto se reintenta automáticamente con una sesión limpia sin tumbar el corte.
    3. Ambos productos quedan persistidos con sus precios reales e historial diario.
    """
    db_file = tmp_path / "orch_resilience.db"
    test_engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}", future=True)
    BaseSessionMaker = async_sessionmaker(
        bind=test_engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )

    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    subset = [
        p
        for p in CATALOG_PRODUCTS
        if p["id"] in {"prod_xiaomi_redmi_note", "prod_iphone_16"}
    ]
    assert len(subset) == 2

    class TrackingSessionWrapper:
        def __init__(self, inner_cm, tracker, fail_next_commit: bool = False):
            self._inner_cm = inner_cm
            self._tracker = tracker
            self._fail_next_commit = fail_next_commit
            self._inner: Any = None

        async def __aenter__(self):
            self._inner = await self._inner_cm.__aenter__()
            self._tracker.open_sessions += 1
            self._tracker.total_sessions_opened += 1
            return self

        async def __aexit__(self, exc_type, exc, tb):
            self._tracker.open_sessions -= 1
            return await self._inner_cm.__aexit__(exc_type, exc, tb)

        async def commit(self):
            if self._fail_next_commit:
                self._fail_next_commit = False
                self._tracker.disconnects_injected += 1
                raise DBAPIError(
                    "COMMIT",
                    {},
                    asyncpg.exceptions.ConnectionDoesNotExistError(
                        "connection was closed in the middle of operation"
                    ),
                    connection_invalidated=True,
                )
            return await self._inner.commit()

        async def rollback(self):
            self._tracker.rollbacks += 1
            return await self._inner.rollback()

        async def invalidate(self):
            self._tracker.invalidations += 1
            return await self._inner.invalidate()

        def __getattr__(self, name: str):
            return getattr(self._inner, name)

    class TrackingSessionFactory:
        def __init__(self):
            self.open_sessions = 0
            self.total_sessions_opened = 0
            self.disconnects_injected = 0
            self.rollbacks = 0
            self.invalidations = 0
            self.http_open_session_counts: List[int] = []

        def __call__(self):
            # Inyectar caída de conexión en la sesión #2 (primera persistencia de producto tras snapshot inicial)
            should_fail = self.total_sessions_opened == 1
            return TrackingSessionWrapper(BaseSessionMaker(), self, fail_next_commit=should_fail)

    tracker = TrackingSessionFactory()

    def mock_fetch(url: str, *args, **kwargs):
        # REGLA CRÍTICA: Jamás debe haber una AsyncSession abierta durante llamadas HTTP
        tracker.http_open_session_counts.append(tracker.open_sessions)
        assert tracker.open_sessions == 0, f"Se detectó sesión abierta ({tracker.open_sessions}) durante HTTP: {url}"

        if "hiraoka.com.pe" in url and "redmi-note-15-pro" in url:
            return """
            <html><body>
              <div class="product-info-main">
                <h1 class="page-title"><span data-ui-id="page-title-wrapper">Xiaomi Redmi Note 15 Pro+ 5G 512GB 12GB RAM</span></h1>
              </div>
              <script type="application/ld+json">
              {"@type":"Product","name":"Xiaomi Redmi Note 15 Pro+ 5G 512GB 12GB RAM","image":"https://hiraoka.com.pe/pub/media/catalog/product/redmi.jpg","offers":[{"@type":"Offer","price":"1829.00"}]}
              </script>
            </body></html>
            """
        if "hiraoka.com.pe" in url and "iphone-16" in url:
            return """
            <html><body>
              <div class="product-info-main">
                <h1 class="page-title"><span data-ui-id="page-title-wrapper">Apple iPhone 16 128GB</span></h1>
              </div>
              <script type="application/ld+json">
              {"@type":"Product","name":"Apple iPhone 16 128GB","image":"https://hiraoka.com.pe/pub/media/catalog/product/iphone16.jpg","offers":[{"@type":"Offer","price":"3299.00"}]}
              </script>
            </body></html>
            """
        return None

    with patch("app.collectors.orchestrator.CATALOG_PRODUCTS", subset), patch(
        "app.collectors.orchestrator.fetch_page", side_effect=mock_fetch
    ):
        res = await orchestrator.sync_all_catalog_products(session_factory=tracker)

    assert res["status"] == "success"
    assert tracker.open_sessions == 0
    assert len(tracker.http_open_session_counts) >= 2
    assert all(c == 0 for c in tracker.http_open_session_counts)
    assert tracker.disconnects_injected == 1
    assert tracker.rollbacks >= 1
    assert tracker.invalidations >= 1

    async with BaseSessionMaker() as verify_sess:
        prods = {
            p.id: p
            for p in (await verify_sess.execute(select(ProductEntity))).scalars().all()
        }
        assert "prod_xiaomi_redmi_note" in prods
        assert prods["prod_xiaomi_redmi_note"].best_price == 1829.0
        assert "prod_iphone_16" in prods
        assert prods["prod_iphone_16"].best_price == 3299.0

    await test_engine.dispose()


@pytest.mark.asyncio
async def test_orchestrator_isolates_single_product_error_and_continues_rest(tmp_path, caplog):
    """
    Si un producto individual falla por un error imprevisto, el orquestador lo registra en log
    y continúa actualizando el resto del corte en lugar de abortar todo el programador.
    """
    db_file = tmp_path / "orch_isolation.db"
    test_engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}", future=True)
    SessionMaker = async_sessionmaker(
        bind=test_engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )

    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    subset = [
        p
        for p in CATALOG_PRODUCTS
        if p["id"] in {"prod_iphone_16", "prod_xiaomi_redmi_note"}
    ]
    assert len(subset) == 2

    original_execute_state = orchestrator.graph.execute_state

    async def flaky_execute_state(target_product, *args, **kwargs):
        if target_product.get("id") == "prod_iphone_16":
            raise RuntimeError("Fallo imprevisto simulado en producto individual")
        return await original_execute_state(target_product, *args, **kwargs)

    def mock_fetch(url: str, *args, **kwargs):
        if "hiraoka.com.pe" in url and "redmi-note-15-pro" in url:
            return """
            <html><body>
              <div class="product-info-main">
                <h1 class="page-title"><span data-ui-id="page-title-wrapper">Xiaomi Redmi Note 15 Pro+ 5G 512GB 12GB RAM</span></h1>
              </div>
              <script type="application/ld+json">
              {"@type":"Product","name":"Xiaomi Redmi Note 15 Pro+ 5G 512GB 12GB RAM","image":"https://hiraoka.com.pe/pub/media/catalog/product/redmi.jpg","offers":[{"@type":"Offer","price":"1799.00"}]}
              </script>
            </body></html>
            """
        return None

    caplog.set_level(logging.ERROR)
    with patch("app.collectors.orchestrator.CATALOG_PRODUCTS", subset), patch.object(
        orchestrator.graph, "execute_state", side_effect=flaky_execute_state
    ), patch("app.collectors.orchestrator.fetch_page", side_effect=mock_fetch):
        res = await orchestrator.sync_all_catalog_products(session_factory=SessionMaker)

    assert res["status"] == "success"
    assert any("SYNC_PRODUCT_ERROR" in rec.message and "prod_iphone_16" in rec.message for rec in caplog.records)

    async with SessionMaker() as verify_sess:
        redmi = (
            await verify_sess.execute(
                select(ProductEntity).where(ProductEntity.id == "prod_xiaomi_redmi_note")
            )
        ).scalar_one_or_none()
        assert redmi is not None
        assert redmi.best_price == 1799.0

    await test_engine.dispose()


@pytest.mark.asyncio
async def test_crawl_categories_no_session_during_http_and_retries_on_disconnect(tmp_path):
    """
    Verifica que `crawl_categories` no mantiene sesiones abiertas durante HTTP y reintenta
    con sesión limpia ante un `OperationalError` al persistir un lote en `store_listings`.
    """
    db_file = tmp_path / "crawler_resilience.db"
    test_engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}", future=True)
    BaseSessionMaker = async_sessionmaker(
        bind=test_engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )

    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    state = {"open_sessions": 0, "failed_once": False, "attempts": 0, "http_open_counts": []}

    class FlakyCrawlerSession:
        def __init__(self, inner_cm):
            self._inner_cm = inner_cm
            self._inner: Any = None

        async def __aenter__(self):
            self._inner = await self._inner_cm.__aenter__()
            state["open_sessions"] += 1
            state["attempts"] += 1
            return self

        async def __aexit__(self, exc_type, exc, tb):
            state["open_sessions"] -= 1
            return await self._inner_cm.__aexit__(exc_type, exc, tb)

        async def commit(self):
            if not state["failed_once"]:
                state["failed_once"] = True
                raise OperationalError(
                    "INSERT INTO store_listings",
                    {},
                    RuntimeError("connection was closed in the middle of operation"),
                )
            return await self._inner.commit()

        def __getattr__(self, name: str):
            return getattr(self._inner, name)

    def flaky_factory():
        return FlakyCrawlerSession(BaseSessionMaker())

    page1_payload = {
        "props": {
            "pageProps": {
                "results": [
                    {
                        "productId": "5501",
                        "skuId": "5501",
                        "displayName": "Consola PlayStation 5 Slim 1TB",
                        "brand": "SONY",
                        "sellerName": "Falabella",
                        "url": "https://www.falabella.com.pe/falabella-pe/product/5501/ps5-slim",
                        "prices": [
                            {"type": "cmrPrice", "price": ["2,199"], "crossed": False},
                            {"type": "normalPrice", "price": ["2,699"], "crossed": True},
                        ],
                    }
                ]
            }
        }
    }

    async def fake_fetch(url: str):
        state["http_open_counts"].append(state["open_sessions"])
        assert state["open_sessions"] == 0
        if "page=2" in url:
            return '<html><script id="__NEXT_DATA__" type="application/json">{"props":{"pageProps":{"results":[]}}}</script></html>'
        return f'<html><script id="__NEXT_DATA__" type="application/json">{json.dumps(page1_payload)}</script></html>'

    summary = await crawl_categories(
        stores=["falabella"],
        categories=["consolas"],
        max_pages=2,
        dry_run=False,
        session_factory=flaky_factory,
        fetch_fn=fake_fetch,
    )

    assert summary.extracted_1p == 1
    assert summary.inserted == 1
    assert state["open_sessions"] == 0
    assert state["attempts"] == 2
    assert all(c == 0 for c in state["http_open_counts"])

    async with BaseSessionMaker() as verify_sess:
        rows = list((await verify_sess.execute(select(StoreListing))).scalars().all())
        assert len(rows) == 1
        assert rows[0].store_sku == "5501"
        assert rows[0].price == 2199.0

    await test_engine.dispose()
