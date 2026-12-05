"""
Servicio de detección, retiro automático y gestión de alertas temporales multi-dispositivo
(`user_sold_out_alerts`) para productos favoritos que salieron del catálogo o se quedaron sin stock.

Características clave:
- Candado anti-falsos-positivos: exige al menos 50 productos activos (`>= 1` oferta con `price > 0`)
  en el catálogo vivo antes de retirar favoritos.
- Retiro automático definitivo de `user_favorites` + snapshot en `user_sold_out_alerts` con TTL de
  24 horas en campanita (`bell_expires_at`) y 7 días en popup (`popup_expires_at`).
- Purga automática de registros expirados o ya vistos y descartados para evitar saturar Neon/SQLite.
- Compatibilidad estricta de timestamps UTC entre SQLite (naive UTC) y Neon PostgreSQL (aware UTC).
"""
from datetime import datetime, timedelta, timezone
import uuid
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.models.entities import (
    ProductEntity,
    StoreOfferEntity,
    UserFavorite,
    UserSoldOutAlertEntity,
    utc_now,
)
from app.models.schemas import SoldOutAlertItemSchema

logger = get_logger("services.sold_out_alerts")

MIN_LIVE_CATALOG_PRODUCTS: int = 50
BELL_TTL_HOURS: int = 24
POPUP_TTL_DAYS: int = 7
FALLBACK_PRODUCT_NAME: str = "Producto guardado"
_SQL_CHUNK_SIZE: int = 400


def ensure_utc(dt: Optional[datetime]) -> Optional[datetime]:
    """Normaliza un `datetime` (naive de SQLite o aware de PostgreSQL) a UTC con tzinfo."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iter_chunks(items: Sequence[str], size: int = _SQL_CHUNK_SIZE) -> Iterable[List[str]]:
    buf = list(items)
    for idx in range(0, len(buf), size):
        yield buf[idx : idx + size]


def _clean_product_name(raw_name: Optional[str], *, fallback: str = FALLBACK_PRODUCT_NAME) -> str:
    cleaned = (raw_name or "").strip()
    if not cleaned:
        cleaned = fallback
    return cleaned[:300]


def _clean_image_url(raw_url: Optional[str]) -> Optional[str]:
    cleaned = (raw_url or "").strip()
    return cleaned or None


def _normalize_positive_price(raw_price: Optional[float]) -> Optional[float]:
    if raw_price is None:
        return None
    try:
        val = round(float(raw_price), 2)
    except (TypeError, ValueError):
        return None
    return val if val > 0 else None


async def fetch_product_snapshots(
    db: AsyncSession,
    product_ids: Sequence[str],
) -> Dict[str, Dict[str, Any]]:
    """
    Obtiene snapshot (`name`, `image_url`, `price`) desde `products` y `store_offers`
    para los `product_ids` indicados.
    """
    unique_ids = sorted({str(pid).strip() for pid in product_ids if str(pid or "").strip()})
    if not unique_ids:
        return {}

    snapshots: Dict[str, Dict[str, Any]] = {}
    missing_price_ids: List[str] = []

    for chunk in _iter_chunks(unique_ids):
        prod_res = await db.execute(
            select(
                ProductEntity.id,
                ProductEntity.title,
                ProductEntity.image_url,
                ProductEntity.best_price,
            ).where(ProductEntity.id.in_(chunk))
        )
        for pid, title, image_url, best_price in prod_res.all():
            pid_str = str(pid)
            price_val = _normalize_positive_price(best_price)
            snapshots[pid_str] = {
                "name": (title or "").strip() or None,
                "image_url": _clean_image_url(image_url),
                "price": price_val,
            }
            if price_val is None:
                missing_price_ids.append(pid_str)

    # También consultar ofertas para productos cuyo best_price == 0 o sin fila en products
    ids_without_snapshot = [pid for pid in unique_ids if pid not in snapshots]
    offer_lookup_ids = sorted(set(missing_price_ids) | set(ids_without_snapshot))
    for chunk in _iter_chunks(offer_lookup_ids):
        offer_res = await db.execute(
            select(StoreOfferEntity.product_id, func.min(StoreOfferEntity.price))
            .where(
                StoreOfferEntity.product_id.in_(chunk),
                StoreOfferEntity.price > 0,
            )
            .group_by(StoreOfferEntity.product_id)
        )
        for pid, min_price in offer_res.all():
            pid_str = str(pid)
            price_val = _normalize_positive_price(min_price)
            if price_val is None:
                continue
            entry = snapshots.setdefault(
                pid_str,
                {"name": None, "image_url": None, "price": None},
            )
            entry["price"] = price_val

    return snapshots


async def purge_expired_sold_out_alerts(
    db: AsyncSession,
    *,
    user_id: Optional[str] = None,
    now: Optional[datetime] = None,
) -> int:
    """
    Elimina definitivamente de `user_sold_out_alerts` toda fila donde:
    - `popup_expires_at <= now` (pasaron 7 días sin verse), O
    - `popup_seen == True AND (bell_dismissed == True OR bell_expires_at <= now)`.
    """
    eff_now = ensure_utc(now) or utc_now()
    purge_cond = or_(
        UserSoldOutAlertEntity.popup_expires_at <= eff_now,
        and_(
            UserSoldOutAlertEntity.popup_seen.is_(True),
            or_(
                UserSoldOutAlertEntity.bell_dismissed.is_(True),
                UserSoldOutAlertEntity.bell_expires_at <= eff_now,
            ),
        ),
    )

    stmt = delete(UserSoldOutAlertEntity)
    if user_id is not None:
        stmt = stmt.where(UserSoldOutAlertEntity.user_id == str(user_id), purge_cond)
    else:
        stmt = stmt.where(purge_cond)

    stmt = stmt.execution_options(synchronize_session="fetch")
    res = await db.execute(stmt)
    return int(res.rowcount or 0)


def serialize_sold_out_alert(
    alert: UserSoldOutAlertEntity,
    *,
    now: Optional[datetime] = None,
) -> SoldOutAlertItemSchema:
    """Serializa una fila de `user_sold_out_alerts` al contrato camelCase de la API."""
    eff_now = ensure_utc(now) or utc_now()
    created_at = ensure_utc(alert.created_at) or eff_now
    bell_expires_at = ensure_utc(alert.bell_expires_at) or eff_now
    popup_expires_at = ensure_utc(alert.popup_expires_at) or eff_now

    popup_seen = bool(alert.popup_seen)
    bell_dismissed = bool(alert.bell_dismissed)
    show_in_bell = (not bell_dismissed) and (eff_now < bell_expires_at)
    show_in_popup = (not popup_seen) and (eff_now < popup_expires_at)

    last_price = (
        round(float(alert.last_price), 2) if alert.last_price is not None else None
    )

    return SoldOutAlertItemSchema(
        id=str(alert.id),
        product_id=str(alert.product_id),
        product_name=_clean_product_name(alert.product_name),
        image_url=_clean_image_url(alert.image_url),
        last_price=last_price,
        created_at=created_at.isoformat(),
        bell_expires_at=bell_expires_at.isoformat(),
        popup_expires_at=popup_expires_at.isoformat(),
        popup_seen=popup_seen,
        bell_dismissed=bell_dismissed,
        show_in_bell=show_in_bell,
        show_in_popup=show_in_popup,
    )


async def process_sold_out_favorites(
    db: AsyncSession,
    *,
    now: Optional[datetime] = None,
    min_active_products: int = MIN_LIVE_CATALOG_PRODUCTS,
    commit: bool = True,
) -> Dict[str, Any]:
    """
    Detecta favoritos agotados tras cada corte diario, crea alertas temporales en
    `user_sold_out_alerts`, retira definitivamente la fila de `user_favorites` y
    purga alertas expiradas/vistas.

    Regla de seguridad anti-falsos-positivos:
    - Solo evalúa/retira favoritos si el catálogo vivo tiene al menos `min_active_products`
      (50 por defecto) productos con `>= 1` oferta activa (`price > 0`).
    """
    eff_now = ensure_utc(now) or utc_now()

    # 1. Purgar filas vencidas o ya vistas/descartadas primero (siempre seguro aunque catálogo sea chico)
    purged_count = await purge_expired_sold_out_alerts(db, now=eff_now)

    # 2. Consultar productos activos en vivo (>= 1 oferta activa con price > 0)
    live_res = await db.execute(
        select(ProductEntity.id)
        .join(StoreOfferEntity, StoreOfferEntity.product_id == ProductEntity.id)
        .where(StoreOfferEntity.price > 0)
        .distinct()
    )
    live_product_ids: Set[str] = {str(pid) for pid in live_res.scalars().all()}
    live_catalog_count = len(live_product_ids)

    if live_catalog_count < int(min_active_products):
        if commit and purged_count > 0:
            await db.commit()
        logger.warning(
            f"[SOLD_OUT_ALERTS] Candado de seguridad activo: catálogo vivo tiene {live_catalog_count} "
            f"producto(s) activo(s) (< {min_active_products}); NO se retiran favoritos."
        )
        return {
            "skipped": True,
            "reason": "catalog_below_safety_threshold",
            "live_catalog_count": live_catalog_count,
            "min_active_products": int(min_active_products),
            "favorites_checked": 0,
            "favorites_removed": 0,
            "alerts_created": 0,
            "alerts_deduplicated": 0,
            "alerts_purged": purged_count,
        }

    # 3. Cargar favoritos sincronizados
    fav_rows = list((await db.execute(select(UserFavorite))).scalars().all())
    if not fav_rows:
        if commit and purged_count > 0:
            await db.commit()
        return {
            "skipped": False,
            "live_catalog_count": live_catalog_count,
            "min_active_products": int(min_active_products),
            "favorites_checked": 0,
            "favorites_removed": 0,
            "alerts_created": 0,
            "alerts_deduplicated": 0,
            "alerts_purged": purged_count,
        }

    live_favs: List[UserFavorite] = []
    sold_out_favs: List[UserFavorite] = []
    for fav in fav_rows:
        if str(fav.product_id) in live_product_ids:
            live_favs.append(fav)
        else:
            sold_out_favs.append(fav)

    # 4. Refrescar snapshots de favoritos vivos para conservar nombre/imagen/precio actualizados
    snapshots_updated = False
    if live_favs:
        live_snapshots = await fetch_product_snapshots(
            db, [str(fav.product_id) for fav in live_favs]
        )
        for fav in live_favs:
            snap = live_snapshots.get(str(fav.product_id))
            if not snap:
                continue
            if snap.get("name"):
                trimmed_name = str(snap["name"])[:300]
                if fav.last_product_name != trimmed_name:
                    fav.last_product_name = trimmed_name
                    snapshots_updated = True
            if snap.get("image_url") and fav.last_image_url != snap["image_url"]:
                fav.last_image_url = snap["image_url"]
                snapshots_updated = True
            if snap.get("price") is not None and fav.last_price != snap["price"]:
                fav.last_price = snap["price"]
                snapshots_updated = True

    alerts_created = 0
    alerts_deduplicated = 0
    favorites_removed = 0

    if sold_out_favs:
        sold_out_pids = sorted({str(fav.product_id) for fav in sold_out_favs})
        sold_out_uids = sorted({str(fav.user_id) for fav in sold_out_favs})
        sold_out_snapshots = await fetch_product_snapshots(db, sold_out_pids)

        # Buscar alertas activas existentes para evitar duplicados por (user_id, product_id)
        existing_active_keys: Set[Tuple[str, str]] = set()
        for uid_chunk in _iter_chunks(sold_out_uids):
            active_res = await db.execute(
                select(UserSoldOutAlertEntity.user_id, UserSoldOutAlertEntity.product_id).where(
                    UserSoldOutAlertEntity.user_id.in_(uid_chunk),
                    UserSoldOutAlertEntity.popup_expires_at > eff_now,
                )
            )
            for uid, pid in active_res.all():
                existing_active_keys.add((str(uid), str(pid)))

        bell_expires_at = eff_now + timedelta(hours=BELL_TTL_HOURS)
        popup_expires_at = eff_now + timedelta(days=POPUP_TTL_DAYS)
        fav_ids_to_delete: List[str] = []

        for fav in sold_out_favs:
            uid_str = str(fav.user_id)
            pid_str = str(fav.product_id)
            snap = sold_out_snapshots.get(pid_str) or {}

            resolved_name = _clean_product_name(
                snap.get("name") or fav.last_product_name,
                fallback=FALLBACK_PRODUCT_NAME,
            )
            resolved_image = _clean_image_url(
                snap.get("image_url") or fav.last_image_url
            )
            resolved_price = (
                _normalize_positive_price(snap.get("price"))
                or _normalize_positive_price(fav.last_price)
                or _normalize_positive_price(fav.baseline_price)
            )

            key = (uid_str, pid_str)
            if key not in existing_active_keys:
                db.add(
                    UserSoldOutAlertEntity(
                        id=str(uuid.uuid4()),
                        user_id=uid_str,
                        product_id=pid_str,
                        product_name=resolved_name,
                        image_url=resolved_image,
                        last_price=resolved_price,
                        created_at=eff_now,
                        bell_expires_at=bell_expires_at,
                        popup_expires_at=popup_expires_at,
                        popup_seen=False,
                        bell_dismissed=False,
                    )
                )
                existing_active_keys.add(key)
                alerts_created += 1
            else:
                alerts_deduplicated += 1

            fav_ids_to_delete.append(str(fav.id))

        for chunk in _iter_chunks(fav_ids_to_delete):
            del_res = await db.execute(
                delete(UserFavorite).where(UserFavorite.id.in_(chunk))
            )
            favorites_removed += int(del_res.rowcount or 0)

    if commit and (purged_count > 0 or snapshots_updated or sold_out_favs):
        await db.commit()

    summary = {
        "skipped": False,
        "live_catalog_count": live_catalog_count,
        "min_active_products": int(min_active_products),
        "favorites_checked": len(fav_rows),
        "favorites_removed": favorites_removed,
        "alerts_created": alerts_created,
        "alerts_deduplicated": alerts_deduplicated,
        "alerts_purged": purged_count,
    }
    if favorites_removed or alerts_created or purged_count:
        logger.info(f"[SOLD_OUT_ALERTS] Resumen post-corte: {summary}")
    return summary
