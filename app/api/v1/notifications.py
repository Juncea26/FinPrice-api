"""
Endpoints autenticados (Bearer JWT obligatorio) para:
- Registro y desvinculación de tokens FCM por dispositivo (`PUT`/`DELETE /api/v1/users/me/fcm-token`)
- Sincronización de favoritos y precio base en Neon/SQLite (`GET`/`PUT /api/v1/users/me/favorites`)
- Alertas temporales multi-dispositivo de favoritos agotados (`/api/v1/users/me/sold-out-alerts`)
- Envío de notificación push de prueba bajo demanda (`POST /api/v1/users/me/fcm-test`)
"""
from datetime import datetime
import uuid
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, status
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user
from app.core.database import get_write_db, session_factory_from_session
from app.core.logging import get_logger
from app.core.rate_limiter import enforce_fcm_test_rate_limit, extract_client_ip
from app.core.security import CONTROL_CHAR_REGEX
from app.models.entities import (
    User,
    UserDevice,
    UserFavorite,
    UserSoldOutAlertEntity,
    utc_now,
    utc_now_naive,
)
from app.models.schemas import (
    FcmTestResponseSchema,
    FcmTokenDeleteRequestSchema,
    FcmTokenDeleteResponseSchema,
    FcmTokenRegisterRequestSchema,
    FcmTokenResponseSchema,
    MarkSoldOutAlertsSeenRequestSchema,
    MarkSoldOutAlertsSeenResponseSchema,
    SoldOutAlertsDismissResponseSchema,
    SoldOutAlertsResponseSchema,
    SyncFavoritesRequestSchema,
    UserFavoriteItemSchema,
    UserFavoritesResponseSchema,
)
from app.services.fcm_service import is_fcm_configured, send_fcm_push
from app.services.sold_out_alerts_service import (
    backfill_favorite_snapshots,  # noqa: F401 - re-exportado para conveniencia
    ensure_utc,
    fetch_product_snapshots,
    process_sold_out_favorites,  # noqa: F401 - re-exportado para conveniencia
    purge_expired_sold_out_alerts,
    serialize_sold_out_alert,
)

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


def _clean_id_list(
    raw_ids: Optional[List[str]],
    *,
    item_label: str,
    max_length: int,
) -> List[str]:
    if not raw_ids:
        return []
    cleaned: List[str] = []
    seen = set()
    for item in raw_ids:
        if not isinstance(item, str):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Cada {item_label} debe ser una cadena de texto válida.",
            )
        val = item.strip()
        if not val:
            continue
        if len(val) > max_length or CONTROL_CHAR_REGEX.search(val):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Uno de los {item_label} tiene formato o longitud inválida.",
            )
        if val not in seen:
            seen.add(val)
            cleaned.append(val)
    return cleaned


def _clean_product_ids(raw_ids: Optional[List[str]]) -> List[str]:
    return _clean_id_list(raw_ids, item_label="product_id", max_length=80)


def _clean_alert_id(raw_id: Optional[str]) -> str:
    cleaned = (raw_id or "").strip()
    if not cleaned or len(cleaned) > 64 or CONTROL_CHAR_REGEX.search(cleaned):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="El identificador de alerta es inválido.",
        )
    return cleaned


def _clean_alert_ids(raw_ids: Optional[List[str]]) -> List[str]:
    return _clean_id_list(raw_ids, item_label="alertId", max_length=64)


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

    snapshots = await fetch_product_snapshots(session, clean_ids)

    ordered_rows: List[UserFavorite] = []
    for pid in clean_ids:
        snap = snapshots.get(pid) or {}
        snap_name = (snap.get("name") or "").strip()[:300] or None
        snap_image = snap.get("image_url")
        snap_price = snap.get("price")

        existing_fav = existing_by_pid.get(pid)
        if existing_fav is not None:
            touched = False
            if existing_fav.baseline_price is None and snap_price is not None:
                existing_fav.baseline_price = snap_price
                touched = True
            if snap_name and existing_fav.last_product_name != snap_name:
                existing_fav.last_product_name = snap_name
                touched = True
            if snap_image and existing_fav.last_image_url != snap_image:
                existing_fav.last_image_url = snap_image
                touched = True
            if snap_price is not None and existing_fav.last_price != snap_price:
                existing_fav.last_price = snap_price
                touched = True
            if touched:
                existing_fav.updated_at = now
            ordered_rows.append(existing_fav)
        else:
            new_fav = UserFavorite(
                id=str(uuid.uuid4()),
                user_id=current_user.id,
                product_id=pid,
                baseline_price=snap_price,
                last_notified_price=None,
                last_product_name=snap_name,
                last_image_url=snap_image,
                last_price=snap_price,
                updated_at=now,
            )
            session.add(new_fav)
            ordered_rows.append(new_fav)

    await session.commit()
    return _serialize_favorites(ordered_rows)


@router.get(
    "/sold-out-alerts",
    response_model=SoldOutAlertsResponseSchema,
    summary="Listar alertas temporales multi-dispositivo de favoritos agotados del usuario actual",
)
async def get_my_sold_out_alerts(
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_write_db),
):
    user_id = str(current_user.id)
    now = utc_now()

    purged = await purge_expired_sold_out_alerts(session, user_id=user_id, now=now)
    if purged > 0:
        await session.commit()

    rows = list(
        (
            await session.execute(
                select(UserSoldOutAlertEntity)
                .where(UserSoldOutAlertEntity.user_id == user_id)
                .order_by(
                    UserSoldOutAlertEntity.created_at.desc(),
                    UserSoldOutAlertEntity.id.asc(),
                )
            )
        )
        .scalars()
        .all()
    )
    return SoldOutAlertsResponseSchema(
        alerts=[serialize_sold_out_alert(row, now=now) for row in rows]
    )


@router.post(
    "/sold-out-alerts/mark-popup-seen",
    response_model=MarkSoldOutAlertsSeenResponseSchema,
    summary="Marcar alertas de favoritos agotados como vistas en el popup",
)
async def mark_sold_out_alerts_popup_seen(
    payload: Optional[MarkSoldOutAlertsSeenRequestSchema] = Body(default=None),
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_write_db),
):
    user_id = str(current_user.id)
    now = utc_now()
    clean_ids = _clean_alert_ids(payload.alert_ids if payload is not None else None)

    await purge_expired_sold_out_alerts(session, user_id=user_id, now=now)

    stmt = update(UserSoldOutAlertEntity).where(
        UserSoldOutAlertEntity.user_id == user_id,
        UserSoldOutAlertEntity.popup_seen.is_(False),
    )
    if clean_ids:
        stmt = stmt.where(UserSoldOutAlertEntity.id.in_(clean_ids))

    res = await session.execute(stmt.values(popup_seen=True))
    updated = int(res.rowcount or 0)

    # Purgar de inmediato si la campanita ya fue descartada o ya expiró (>= 24h)
    await purge_expired_sold_out_alerts(session, user_id=user_id, now=now)
    await session.commit()

    return MarkSoldOutAlertsSeenResponseSchema(updated=updated)


@router.delete(
    "/sold-out-alerts",
    response_model=SoldOutAlertsDismissResponseSchema,
    summary="Descartar todas las alertas de favoritos agotados en la campanita",
)
async def dismiss_all_sold_out_alerts(
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_write_db),
):
    user_id = str(current_user.id)
    now = utc_now()

    purged_before = await purge_expired_sold_out_alerts(session, user_id=user_id, now=now)

    res = await session.execute(
        update(UserSoldOutAlertEntity)
        .where(
            UserSoldOutAlertEntity.user_id == user_id,
            UserSoldOutAlertEntity.bell_dismissed.is_(False),
        )
        .values(bell_dismissed=True)
    )
    dismissed = int(res.rowcount or 0)

    purged_after = await purge_expired_sold_out_alerts(session, user_id=user_id, now=now)
    total_purged = purged_before + purged_after
    await session.commit()

    return SoldOutAlertsDismissResponseSchema(
        dismissed=dismissed,
        purged=total_purged,
        deleted=(dismissed > 0 or total_purged > 0),
    )


@router.delete(
    "/sold-out-alerts/{alert_id}",
    response_model=SoldOutAlertsDismissResponseSchema,
    summary="Descartar una alerta específica de favorito agotado en la campanita",
)
async def dismiss_sold_out_alert(
    alert_id: str,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_write_db),
):
    user_id = str(current_user.id)
    clean_id = _clean_alert_id(alert_id)
    now = utc_now()

    alert = (
        await session.execute(
            select(UserSoldOutAlertEntity).where(
                UserSoldOutAlertEntity.id == clean_id,
                UserSoldOutAlertEntity.user_id == user_id,
            )
        )
    ).scalar_one_or_none()

    if alert is None:
        purged = await purge_expired_sold_out_alerts(session, user_id=user_id, now=now)
        if purged > 0:
            await session.commit()
        return SoldOutAlertsDismissResponseSchema(
            dismissed=0,
            purged=purged,
            deleted=False,
        )

    dismissed = 0 if alert.bell_dismissed else 1
    alert.bell_dismissed = True
    popup_exp = ensure_utc(alert.popup_expires_at)
    should_delete = bool(alert.popup_seen) or (popup_exp is not None and popup_exp <= now)
    purged_here = 0
    if should_delete:
        await session.delete(alert)
        purged_here = 1

    await session.flush()
    purged_extra = await purge_expired_sold_out_alerts(session, user_id=user_id, now=now)
    await session.commit()

    return SoldOutAlertsDismissResponseSchema(
        dismissed=dismissed,
        purged=purged_here + purged_extra,
        deleted=True,
    )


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
