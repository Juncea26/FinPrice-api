"""
FinPrice API - Cloud Standalone Real Retail Service
======================================================
Punto de entrada FastAPI de alto rendimiento optimizado para Render (< 512 MB RAM):
1. Arranque instantáneo (< 2 segundos) no bloqueante con verificación de tablas en Neon PostgreSQL.
2. Si Neon está vacío, inyección de semilla oficial en < 50ms y scraping en segundo plano tras abrir puerto.
3. Endpoints ultraligeros GET y HEAD /ping para keep-alive de UptimeRobot sin tocar Neon.
4. Middlewares de seguridad, CORS y diagnóstico integral en /api/v1/health.
"""
import asyncio
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from typing import List, Optional

from fastapi import Depends, FastAPI, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.router import api_v1_router
from app.core.config import settings
from app.core.database import (
    AsyncSessionLocal,
    WriterSessionLocal,
    get_db,
    get_read_db,
    init_db,
    is_test,
    open_read_db_session,
)
from app.core.logging import get_logger
from app.core.security import (
    RateLimitAndWAFMiddleware,
    check_read_rate_limit,
    sanitize_input_text,
)
from app.core.seed_data import seed_database_fast, sync_and_upsert_catalog
from app.collectors.orchestrator import (
    SCHEDULE_WINDOWS,
    SCHEDULE_WINDOWS_LABELS,
    calculate_seconds_until_next_window,
    orchestrator,
)
from app.models.entities import ProductEntity
from app.models.schemas import ProductResponse
from app.services.catalog_service import catalog_service

logger = get_logger("entrypoint")

_background_task: Optional[asyncio.Task] = None
_keep_alive_task: Optional[asyncio.Task] = None
_warmup_task: Optional[asyncio.Task] = None


async def _background_prewarm_catalog() -> None:
    """Pre-calienta en segundo plano la caché JSON en memoria de `GET /api/v1/products`."""
    try:
        t0 = time.perf_counter()
        payload_bytes = await catalog_service.prewarm_default_products_cache()
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        logger.info(
            f"Pre-calentamiento de caché de catálogo completado en RAM ({payload_bytes} bytes en {elapsed_ms:.1f}ms)."
        )
    except asyncio.CancelledError:
        pass
    except Exception as exc:
        logger.warning(f"No se pudo pre-calentar caché del catálogo en startup: {exc}")


def calculate_seconds_until_target(
    target_hour: int = 0,
    target_minute: int = 59,
    tz_name: str = "America/Lima",
) -> float:
    """Calcula los segundos exactos restantes hasta la próxima hora objetivo en la zona horaria dada."""
    tz = ZoneInfo(tz_name)
    now = datetime.now(tz)
    target = now.replace(hour=target_hour, minute=target_minute, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return max(1.0, (target - now).total_seconds())


async def daily_scheduler_loop():
    """
    Bucle en segundo plano programado para ejecutarse 4 veces al día:
    00:59, 06:59, 12:59 y 18:59 (hora de Perú, America/Lima, UTC-5).
    """
    logger.info(
        f"Programador de 4 cortes diarios activo ({', '.join(SCHEDULE_WINDOWS_LABELS)} America/Lima)."
    )
    while True:
        try:
            sleep_seconds, window_label = calculate_seconds_until_next_window(tz_name="America/Lima")
            hours = int(sleep_seconds // 3600)
            minutes = int((sleep_seconds % 3600) // 60)
            seconds = int(sleep_seconds % 60)
            logger.info(
                f"Programador en reposo. Siguiente corte automático ({window_label} Lima) en {hours}h {minutes}m {seconds}s."
            )
            await asyncio.sleep(sleep_seconds)

            logger.info(
                f"¡Ventana programada alcanzada ({window_label} America/Lima)! Ejecutando actualización de precios..."
            )
            await orchestrator.run_scheduled_price_update(
                on_cache_invalidate=catalog_service.invalidate_cache,
                discover_missing_stores=False,
            )
            await catalog_service.prewarm_default_products_cache()
            # Pausa de seguridad para no disparar dos veces en el mismo minuto
            await asyncio.sleep(65)
        except asyncio.CancelledError:
            logger.info("Programador diario cancelado por apagado del servidor.")
            break
        except Exception as e:
            logger.error(f"Error imprevisto en programador de 4 ventanas diarias: {e}")
            await asyncio.sleep(60)


async def keep_alive_self_ping_loop() -> None:
    """
    Corrutina ligera en background que mientras el contenedor esté activo hace
    self-ping keep-alive cada 12 minutos (720 segundos) a /ping sin gastar cuota de Neon.
    """
    import os
    import httpx

    while True:
        try:
            await asyncio.sleep(720)
            target_base = os.getenv("RENDER_EXTERNAL_URL", f"http://127.0.0.1:{settings.PORT}").rstrip("/")
            async with httpx.AsyncClient(timeout=10.0) as client:
                await client.get(f"{target_base}/ping")
        except asyncio.CancelledError:
            break
        except Exception:
            pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Ciclo de vida de FastAPI optimizado para Render y Neon Serverless:
    1. Crea / verifica el esquema de tablas en Neon PostgreSQL (Base.metadata.create_all).
    2. Sincroniza y hace UPSERT instantáneo de los 25 productos oficiales y sus ofertas (>= 1 tienda por producto).
    3. Verifica Catch-Up on Wakeup: si aún no existe el punto de hoy (today_peru) en price_history, lanza run_daily_price_update().
    4. Inicia el programador diario automático a las 00:59 AM (America/Lima) y el keep-alive cada 12 minutos.
    """
    global _background_task, _keep_alive_task, _warmup_task
    logger.info("Encendiendo FinPrice API Standalone...", extra={"env": settings.ENVIRONMENT})

    # 1. Crear y verificar tablas en Neon PostgreSQL
    await init_db()

    # 2. Sincronización UPSERT instantánea (< 200 ms) y purga de registros fantasma en Neon PostgreSQL
    needs_catchup = False
    async with WriterSessionLocal() as session:
        await catalog_service.purge_ghost_community_data(session)
        synced_count = await sync_and_upsert_catalog(session=session)
        try:
            from app.collectors.catalog_promoter import reclassify_stored_categories

            reclass_stats = await reclassify_stored_categories(session=session)
            if (reclass_stats.get("listings_updated", 0) + reclass_stats.get("products_updated", 0)) > 0:
                logger.info(
                    f"Migración automática de categorías en arranque: "
                    f"listings={reclass_stats.get('listings_updated', 0)}, "
                    f"products={reclass_stats.get('products_updated', 0)}"
                )
        except Exception as reclass_exc:
            logger.warning(f"No se pudo completar reclasificación automática en startup: {reclass_exc}")
        try:
            from app.services.sold_out_alerts_service import (
                backfill_favorite_snapshots,
                cleanup_broken_sold_out_alerts,
            )

            await backfill_favorite_snapshots(session)
            await cleanup_broken_sold_out_alerts(session)
        except Exception as backfill_exc:
            logger.warning(f"No se pudo completar backfill de favoritos en startup: {backfill_exc}")
        catalog_service.invalidate_cache()
        if settings.ENABLE_INTERNAL_SCHEDULER:
            needs_catchup = await orchestrator.needs_scheduled_catchup(session)

    if needs_catchup:
        logger.info("Catch-Up on Wakeup: registrando corte programado pendiente para today_peru...")
        await orchestrator.run_scheduled_price_update(
            on_cache_invalidate=catalog_service.invalidate_cache,
            discover_missing_stores=False,
        )

    logger.info(
        f"Catálogo oficial de FinPrice sincronizado ({synced_count} productos en Neon con >= 1 tienda). Arranque instantáneo listo."
    )
    if not is_test:
        _warmup_task = asyncio.create_task(_background_prewarm_catalog())
    else:
        _warmup_task = None

    if settings.ENABLE_INTERNAL_SCHEDULER:
        logger.info(
            "Scheduler interno ACTIVADO (ENABLE_INTERNAL_SCHEDULER=true): "
            f"ejecutando bucle programado en {', '.join(SCHEDULE_WINDOWS_LABELS)} America/Lima."
        )
        _background_task = asyncio.create_task(daily_scheduler_loop())
    else:
        _background_task = None
        logger.info(
            "Scheduler interno DESACTIVADO (ENABLE_INTERNAL_SCHEDULER=false): "
            "recolección programada de precios delegada a worker externo (python -m app.worker)."
        )
    _keep_alive_task = asyncio.create_task(keep_alive_self_ping_loop())

    logger.info(f"FinPrice API en línea y disponible en puerto {settings.PORT}.")
    yield

    # Apagado limpio
    logger.info("Deteniendo FinPrice API...")
    for task_ref in (_background_task, _keep_alive_task, _warmup_task):
        if task_ref and not task_ref.done():
            task_ref.cancel()
            try:
                await task_ref
            except asyncio.CancelledError:
                pass
    logger.info("FinPrice API apagada correctamente.")


# ==============================================================================
# INSTANCIA FASTAPI Y MIDDLEWARES
# ==============================================================================

app = FastAPI(
    title=settings.PROJECT_NAME,
    version=settings.VERSION,
    description="Servicio Cloud Autónomo 100% Real para recolección de precios retail en el Perú (PEN).",
    lifespan=lifespan,
    docs_url="/docs",
    redoc_url="/redoc",
)


# ==============================================================================
# ENDPOINT ULTRA-LIGERO KEEP-ALIVE ANTI-SUSPENSIÓN (GET y HEAD /ping)
# ==============================================================================

@app.get(
    "/ping",
    tags=["Keep-Alive"],
    summary="Endpoint ultraligero anti-suspensión para UptimeRobot (< 1 ms)",
)
@app.head(
    "/ping",
    tags=["Keep-Alive"],
    include_in_schema=False,
)
def ping():
    """
    Responde en menos de 1 ms con 200 OK sin tocar base de datos ni disparar scraping.
    Mantiene vivo el contenedor de Render sin gastar cuota de cómputo en Neon Serverless.
    """
    return {"status": "alive", "service": "FinPrice-api"}


@app.middleware("http")
async def security_and_logging_middleware(request: Request, call_next):
    """Inyecta cabeceras de seguridad y registra latencia estructurada."""
    start_time = time.time()
    response: Response = await call_next(request)
    latency_ms = (time.time() - start_time) * 1000

    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    response.headers["X-Process-Time"] = f"{latency_ms:.2f}ms"

    if request.method == "GET" and ("/api/v1/products" in request.url.path or "/api/v1/categories" in request.url.path):
        response.headers["Cache-Control"] = f"public, max-age={settings.CACHE_TTL_SECONDS}"

    # No saturar logs con pings de UptimeRobot
    if request.url.path != "/ping":
        logger.info(
            f"{request.method} {request.url.path} - {response.status_code} ({latency_ms:.1f}ms)",
            extra={
                "method": request.method,
                "path": request.url.path,
                "status_code": response.status_code,
                "latency_ms": round(latency_ms, 2),
            },
        )
    return response


app.add_middleware(GZipMiddleware, minimum_size=1000)
app.add_middleware(RateLimitAndWAFMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS", "HEAD"],
    allow_headers=["*"],
)

# Router modular /api/v1
app.include_router(api_v1_router)


@app.get("/", tags=["Root"], summary="Estado general del servicio en la nube")
def root():
    return {
        "message": "FinPrice API está activa en la nube",
        "version": settings.VERSION,
        "status": "healthy",
        "database": "Neon PostgreSQL (US East 2 - Ohio)",
    }


@app.get(
    "/products",
    response_model=List[ProductResponse],
    tags=["Retrocompatibilidad"],
    summary="Endpoint legado de productos (compatibilidad retroactiva)",
    dependencies=[Depends(check_read_rate_limit)],
)
async def legacy_get_products(
    request: Request,
    search: Optional[str] = Query(None, max_length=80),
):
    clean_search = sanitize_input_text(search, max_length=80)
    if catalog_service.has_fresh_base_products_cache():
        return await catalog_service.get_legacy_products(session=None, search=clean_search)
    async with open_read_db_session(request) as session:
        return await catalog_service.get_legacy_products(session=session, search=clean_search)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "main:app",
        host=settings.HOST,
        port=settings.PORT,
        reload=(settings.ENVIRONMENT == "development"),
    )
