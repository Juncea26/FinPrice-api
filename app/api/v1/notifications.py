"""
Endpoints autenticados (Bearer JWT obligatorio) para:
- Registro y desvinculación de tokens FCM por dispositivo (`PUT`/`DELETE /api/v1/users/me/fcm-token`)
- Sincronización de favoritos y precio base en Neon/SQLite (`GET`/`PUT /api/v1/users/me/favorites`)
- Envío de notificación push de prueba bajo demanda (`POST /api/v1/users/me/fcm-test`)
"""
from datetime import datetime
import uuid
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, status
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user
from app.core.database import get_write_db, session_factory_from_session
from app.core.logging import get_logger
from app.core.rate_limiter import enforce_fcm_test_rate_limit, extract_client_ip
from app.core.security import CONTROL_CHAR_REGEX
from app.models.entities import (
    ProductEntity,
    StoreOfferEntity,
    User,
    UserDevice,
    UserFavorite,
    utc_now_naive,
)
from app.models.schemas import (
    FcmTestResponseSchema,
    FcmTokenDeleteRequestSchema,
    FcmTokenDeleteResponseSchema,
    FcmTokenRegisterRequestSchema,
    FcmTokenResponseSchema,
    SyncFavoritesRequestSchema,
    UserFavoriteItemSchema,
    UserFavoritesResponseSchema,
)
from app.services.fcm_service import is_fcm_configured, send_fcm_push

logger = get_logger("api.notifications")

router = APIRouter(prefix="/users/me", tags=["Notificaciones & Favoritos"])


def _clean_fcm_token(raw: Optional[str]) -> str:
    cleaned = (raw or "").strip()
    if not cleaned:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="El campo 'fcm_token' es requerido.",
        )
    if len(cleaned) > 512:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="El campo 'fcm_token' excede la longitud máxima de 512 caracteres.",
        )
    if CONTROL_CHAR_REGEX.search(cleaned):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="El campo 'fcm_token' contiene caracteres de control no permitidos.",
        )
    return cleaned


def _clean_platform(raw: Optional[str]) -> str:
    cleaned = (raw or "android").strip().lower()
    if not cleaned:
        return "android"
    if len(cleaned) > 32 or CONTROL_CHAR_REGEX.search(cleaned):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="El campo 'platform' es inválido.",
        )
    return cleaned


def _clean_product_ids(raw_ids: Optional[List[str]]) -> List[str]:
    if not raw_ids:
        return []
    cleaned: List[str] = []
    seen = set()
    for item in raw_ids:
        if not isinstance(item, str):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Cada product_id debe ser una cadena de texto válida.",
            )
        pid = item.strip()
        if not pid:
            continue
        if len(pid) > 80 or CONTROL_CHAR_REGEX.search(pid):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Uno de los product_id tiene formato o longitud inválida.",
            )
        if pid not in seen:
            seen.add(pid)
            cleaned.append(pid)
    return cleaned


def _serialize_favorites(rows: List[UserFavorite]) -> UserFavoritesResponseSchema:
    items = [
        UserFavoriteItemSchema(
            product_id=row.product_id,
            baseline_price=round(float(row.baseline_price), 2)
            if row.baseline_price is not None
            else None,
            last_notified_price=round(float(row.last_notified_price), 2)
            if row.last_notified_price is not None
            else None,
            updated_at=row.updated_at.isoformat() if row.updated_at else None,
        )
        for row in rows
    ]
    return UserFavoritesResponseSchema(
        product_ids=[item.product_id for item in items],
        favorites=items,
        count=len(items),
    )


async def _fetch_live_best_prices(
    session: AsyncSession,
    product_ids: List[str],
) -> Dict[str, float]:
    """Obtiene el mejor precio actual en vivo por product_id desde `products` / `store_offers`."""
    if not product_ids:
        return {}

    prices: Dict[str, float] = {}
    prod_res = await session.execute(
        select(ProductEntity.id, ProductEntity.best_price).where(
            ProductEntity.id.in_(product_ids)
        )
    )
    for pid, best_p in prod_res.all():
        if best_p is not None and float(best_p) > 0:
            prices[str(pid)] = round(float(best_p), 2)

    missing_ids = [pid for pid in product_ids if pid not in prices]
    if missing_ids:
        offer_res = await session.execute(
            select(StoreOfferEntity.product_id, func.min(StoreOfferEntity.price))
            .where(
                StoreOfferEntity.product_id.in_(missing_ids),
                StoreOfferEntity.price > 0,
            )
            .group_by(StoreOfferEntity.product_id)
        )
        for pid, min_p in offer_res.all():
            if min_p is not None and float(min_p) > 0:
                prices[str(pid)] = round(float(min_p), 2)

    return prices


@router.put(
    "/fcm-token",
    response_model=FcmTokenResponseSchema,
    summary="Registrar o reasignar token FCM del dispositivo para el usuario actual",
)
async def register_or_update_fcm_token(
    payload: FcmTokenRegisterRequestSchema,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_write_db),
):
    user_id = str(current_user.id)
    clean_token = _clean_fcm_token(payload.fcm_token)
    clean_platform = _clean_platform(payload.platform)
    enabled = bool(payload.notifications_enabled)
    now = utc_now_naive()

    existing = (
        await session.execute(
            select(UserDevice).where(UserDevice.fcm_token == clean_token)
        )
    ).scalar_one_or_none()

    if existing is not None:
        # Reasigna el dispositivo al usuario actual para aislamiento estricto entre cuentas
        existing.user_id = user_id
        existing.platform = clean_platform
        existing.notifications_enabled = enabled
        existing.updated_at = now
        device = existing
    else:
        device = UserDevice(
            id=str(uuid.uuid4()),
            user_id=user_id,
            fcm_token=clean_token,
            platform=clean_platform,
            notifications_enabled=enabled,
            updated_at=now,
        )
        session.add(device)

    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        device = (
            await session.execute(
                select(UserDevice).where(UserDevice.fcm_token == clean_token)
            )
        ).scalar_one()
        device.user_id = user_id
        device.platform = clean_platform
        device.notifications_enabled = enabled
        device.updated_at = now
        await session.commit()

    return FcmTokenResponseSchema(
        status="ok",
        fcm_token=device.fcm_token,
        platform=device.platform,
        notifications_enabled=bool(device.notifications_enabled),
        updated_at=device.updated_at.isoformat() if device.updated_at else now.isoformat(),
    )


@router.delete(
    "/fcm-token",
    response_model=FcmTokenDeleteResponseSchema,
    summary="Eliminar token FCM del dispositivo perteneciente al usuario actual (logout)",
)
async def delete_fcm_token(
    fcm_token: Optional[str] = Query(default=None, max_length=512),
    payload: Optional[FcmTokenDeleteRequestSchema] = Body(default=None),
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_write_db),
):
    raw_token = fcm_token
    if (raw_token is None or not raw_token.strip()) and payload is not None:
        raw_token = payload.fcm_token
    clean_token = _clean_fcm_token(raw_token)

    res = await session.execute(
        delete(UserDevice).where(
            UserDevice.user_id == current_user.id,
            UserDevice.fcm_token == clean_token,
        )
    )
    await session.commit()
    deleted = int(res.rowcount or 0) > 0
    return FcmTokenDeleteResponseSchema(
        deleted=deleted,
        message=(
            "Token FCM desvinculado de tu cuenta correctamente."
            if deleted
            else "No se encontró ese token FCM asociado a tu cuenta."
        ),
    )


@router.get(
    "/favorites",
    response_model=UserFavoritesResponseSchema,
    summary="Listar productos favoritos sincronizados del usuario actual con baseline_price",
)
async def get_my_favorites(
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_write_db),
):
    rows = list(
        (
            await session.execute(
                select(UserFavorite)
                .where(UserFavorite.user_id == current_user.id)
                .order_by(UserFavorite.updated_at.desc(), UserFavorite.product_id.asc())
            )
        )
        .scalars()
        .all()
    )
    return _serialize_favorites(rows)


@router.put(
    "/favorites",
    response_model=UserFavoritesResponseSchema,
    summary="Sincronizar favoritos del usuario actual e inicializar baseline_price en vivo",
)
async def sync_my_favorites(
    payload: SyncFavoritesRequestSchema,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_write_db),
):
    clean_ids = _clean_product_ids(payload.product_ids)
    target_set = set(clean_ids)
    now = utc_now_naive()

    existing_rows = list(
        (
            await session.execute(
                select(UserFavorite).where(UserFavorite.user_id == current_user.id)
            )
        )
        .scalars()
        .all()
    )
    existing_by_pid: Dict[str, UserFavorite] = {
        row.product_id: row for row in existing_rows
    }

    removed_pids = [pid for pid in existing_by_pid if pid not in target_set]
    if removed_pids:
        await session.execute(
            delete(UserFavorite).where(
                UserFavorite.user_id == current_user.id,
                UserFavorite.product_id.in_(removed_pids),
            )
        )

    ids_needing_baseline = [
        pid
        for pid in clean_ids
        if pid not in existing_by_pid or existing_by_pid[pid].baseline_price is None
    ]
    live_prices = await _fetch_live_best_prices(session, ids_needing_baseline)

    ordered_rows: List[UserFavorite] = []
    for pid in clean_ids:
        existing_fav = existing_by_pid.get(pid)
        if existing_fav is not None:
            if existing_fav.baseline_price is None and pid in live_prices:
                existing_fav.baseline_price = live_prices[pid]
                existing_fav.updated_at = now
            ordered_rows.append(existing_fav)
        else:
            new_fav = UserFavorite(
                id=str(uuid.uuid4()),
                user_id=current_user.id,
                product_id=pid,
                baseline_price=live_prices.get(pid),
                last_notified_price=None,
                updated_at=now,
            )
            session.add(new_fav)
            ordered_rows.append(new_fav)

    await session.commit()
    return _serialize_favorites(ordered_rows)


@router.post(
    "/fcm-test",
    response_model=FcmTestResponseSchema,
    summary="Enviar notificación push de prueba al dispositivo registrado del usuario actual",
)
async def send_test_fcm_notification(
    request: Request,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_write_db),
):
    user_id = str(current_user.id)
    enforce_fcm_test_rate_limit(extract_client_ip(request), user_id)

    devices = list(
        (
            await session.execute(
                select(UserDevice).where(
                    UserDevice.user_id == user_id,
                    UserDevice.notifications_enabled.is_(True),
                )
            )
        )
        .scalars()
        .all()
    )
    tokens = [(d.fcm_token or "").strip() for d in devices if (d.fcm_token or "").strip()]
    if not tokens:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No tienes ningún dispositivo registrado con notificaciones activas.",
        )

    sess_factory = session_factory_from_session(session)
    # Liberar cualquier transacción de lectura abierta antes de llamadas HTTP externas
    await session.rollback()

    now_iso = datetime.now(ZoneInfo("America/Lima")).isoformat()
    sent_count = 0
    failed_count = 0
    skipped_count = 0
    unregistered_removed = 0

    for token in tokens:
        res = await send_fcm_push(
            token=token,
            title="Notificación de prueba FinPrice",
            body="Las alertas de bajada de precio están activas en este dispositivo.",
            data={
                "type": "fcm_test",
                "user_id": user_id,
                "timestamp": now_iso,
            },
            session_factory=sess_factory,
        )
        if res.ok:
            sent_count += 1
        elif res.skipped:
            skipped_count += 1
        else:
            failed_count += 1
            if res.unregistered:
                unregistered_removed += 1

    fcm_configured = is_fcm_configured() or sent_count > 0 or failed_count > 0
    if not fcm_configured and skipped_count == len(tokens):
        return FcmTestResponseSchema(
            sent=False,
            fcm_configured=False,
            targeted_devices=len(tokens),
            sent_count=0,
            failed_count=0,
            unregistered_removed=0,
            message="FCM no está configurado en el entorno (FIREBASE_SERVICE_ACCOUNT_JSON vacío); operación omitida de forma segura.",
        )

    return FcmTestResponseSchema(
        sent=sent_count > 0,
        fcm_configured=fcm_configured,
        targeted_devices=len(tokens),
        sent_count=sent_count,
        failed_count=failed_count,
        unregistered_removed=unregistered_removed,
        message=(
            f"Notificación de prueba enviada a {sent_count} dispositivo(s)."
            if sent_count > 0
            else "No se pudo entregar la notificación de prueba a los dispositivos registrados."
        ),
    )
