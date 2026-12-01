"""
Servicio de notificaciones push reales mediante Firebase Cloud Messaging (FCM HTTP v1 API).

Características clave para Render Free (512 MB RAM) y Neon PostgreSQL:
- Firma OAuth2 ligera con `google-auth` + transporte `httpx` (sin `firebase-admin` ni `requests`).
- No-op limpio cuando `FIREBASE_SERVICE_ACCOUNT_JSON` está vacío o no configurado.
- Limpieza automática en `user_devices` cuando FCM responde `UNREGISTERED` / `404`.
- Evaluación post-corte de favoritos con sesiones cortas de BD (sin retener sesiones durante HTTP).
"""
import asyncio
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import threading
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple
from zoneinfo import ZoneInfo

import google.auth.exceptions
import google.auth.transport
from google.oauth2 import service_account
import httpx
from sqlalchemy import delete, select

from app.core.config import settings
from app.core.database import run_with_short_session
from app.core.logging import get_logger
from app.models.entities import ProductEntity, UserDevice, UserFavorite, utc_now_naive

logger = get_logger("services.fcm")

FCM_OAUTH_SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
FCM_SEND_URL_TEMPLATE = "https://fcm.googleapis.com/v1/projects/{project_id}/messages:send"
FCM_ANDROID_CHANNEL_ID = "finprice_price_drops"

PRICE_DROP_MIN_AMOUNT_PEN = 20.0
PRICE_DROP_MIN_PERCENT = 3.0

_CREDS_LOCK = threading.Lock()
_CREDS_CACHE: Dict[str, Any] = {
    "fingerprint": None,
    "project_id": None,
    "credentials": None,
}


@dataclass
class FcmSendResult:
    ok: bool
    status_code: Optional[int] = None
    unregistered: bool = False
    skipped: bool = False
    message_id: Optional[str] = None
    error: Optional[str] = None


class _HttpxAuthTransportResponse(google.auth.transport.Response):
    """Adaptador mínimo de respuesta HTTP para `google-auth` usando `httpx`."""

    def __init__(self, response: httpx.Response) -> None:
        self._status = int(response.status_code)
        self._headers: Dict[str, str] = {
            str(k).lower(): str(v) for k, v in response.headers.items()
        }
        self._data = bytes(response.content)

    @property
    def status(self) -> int:
        return self._status

    @property
    def headers(self) -> Mapping[str, str]:
        return self._headers

    @property
    def data(self) -> bytes:
        return self._data


class _HttpxAuthTransportRequest(google.auth.transport.Request):
    """Adaptador de transporte HTTP síncrono para `google-auth` respaldado por `httpx`."""

    def __init__(self, timeout: float = 10.0) -> None:
        self._timeout = float(timeout)

    def __call__(
        self,
        url: str,
        method: str = "GET",
        body: Optional[bytes] = None,
        headers: Optional[Mapping[str, str]] = None,
        timeout: Optional[float] = None,
        **kwargs: Any,
    ) -> google.auth.transport.Response:
        req_timeout = float(timeout) if timeout is not None else self._timeout
        req_headers = dict(headers) if headers else None
        try:
            with httpx.Client(timeout=req_timeout) as client:
                resp = client.request(
                    method=method,
                    url=url,
                    content=body,
                    headers=req_headers,
                )
            return _HttpxAuthTransportResponse(resp)
        except Exception as exc:
            raise google.auth.exceptions.TransportError(
                f"Error de transporte OAuth2 con httpx: {type(exc).__name__}"
            ) from exc


def reset_fcm_credentials_cache() -> None:
    """Reinicia la caché en memoria de credenciales OAuth2 FCM (útil entre tests)."""
    with _CREDS_LOCK:
        _CREDS_CACHE["fingerprint"] = None
        _CREDS_CACHE["project_id"] = None
        _CREDS_CACHE["credentials"] = None


def parse_firebase_service_account(raw_json: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """
    Parsea y valida el JSON de la cuenta de servicio de Firebase sin exponer secretos en logs.
    Retorna `None` si está vacío o incompleto.
    """
    raw = settings.FIREBASE_SERVICE_ACCOUNT_JSON if raw_json is None else raw_json
    cleaned = (raw or "").strip()
    if not cleaned:
        return None

    try:
        parsed = json.loads(cleaned)
    except Exception:
        logger.warning("FIREBASE_SERVICE_ACCOUNT_JSON no contiene un JSON válido; FCM deshabilitado.")
        return None

    if not isinstance(parsed, dict):
        logger.warning("FIREBASE_SERVICE_ACCOUNT_JSON debe ser un objeto JSON; FCM deshabilitado.")
        return None

    project_id = str(parsed.get("project_id") or "").strip()
    client_email = str(parsed.get("client_email") or "").strip()
    private_key = str(parsed.get("private_key") or "").strip()
    if not project_id or not client_email or not private_key:
        logger.warning(
            "FIREBASE_SERVICE_ACCOUNT_JSON incompleto (requiere project_id, client_email y private_key)."
        )
        return None

    if "\\n" in private_key and "\n" not in private_key:
        private_key = private_key.replace("\\n", "\n")

    normalized = dict(parsed)
    normalized["project_id"] = project_id
    normalized["client_email"] = client_email
    normalized["private_key"] = private_key
    return normalized


def is_fcm_configured() -> bool:
    """Retorna True si FIREBASE_SERVICE_ACCOUNT_JSON está configurado y válido."""
    return parse_firebase_service_account() is not None


def _refresh_fcm_token_sync(raw_json: str) -> Optional[Tuple[str, str]]:
    """Obtiene o refresca sincrónicamente el access token OAuth2 usando `google-auth`."""
    fingerprint = hashlib.sha256(raw_json.encode("utf-8")).hexdigest()
    info = parse_firebase_service_account(raw_json)
    if info is None:
        return None

    project_id = info["project_id"]
    with _CREDS_LOCK:
        cached_fp = _CREDS_CACHE.get("fingerprint")
        creds = _CREDS_CACHE.get("credentials")
        if creds is None or cached_fp != fingerprint:
            creds = service_account.Credentials.from_service_account_info(
                info,
                scopes=[FCM_OAUTH_SCOPE],
            )
            _CREDS_CACHE["fingerprint"] = fingerprint
            _CREDS_CACHE["project_id"] = project_id
            _CREDS_CACHE["credentials"] = creds

        if not creds.valid or not creds.token:
            creds.refresh(_HttpxAuthTransportRequest())

        if not creds.token:
            return None
        return project_id, str(creds.token)


async def get_fcm_access_token() -> Optional[Tuple[str, str]]:
    """
    Retorna `(project_id, oauth2_access_token)` sin bloquear el event loop,
    o `None` si FCM no está configurado.
    """
    raw_json = (settings.FIREBASE_SERVICE_ACCOUNT_JSON or "").strip()
    if not raw_json:
        return None
    try:
        return await asyncio.to_thread(_refresh_fcm_token_sync, raw_json)
    except Exception as exc:
        logger.warning(
            f"No se pudo obtener access token OAuth2 para FCM ({type(exc).__name__}); push omitido."
        )
        return None


def _stringify_fcm_data(data: Optional[Dict[str, Any]]) -> Dict[str, str]:
    """FCM HTTP v1 exige que todos los valores dentro de `message.data` sean strings."""
    if not data:
        return {}
    result: Dict[str, str] = {}
    for key, val in data.items():
        k_str = str(key)
        if val is None:
            result[k_str] = ""
        elif isinstance(val, bool):
            result[k_str] = "true" if val else "false"
        elif isinstance(val, float):
            result[k_str] = f"{val:.2f}"
        else:
            result[k_str] = str(val)
    return result


def _is_unregistered_fcm_response(
    status_code: int,
    body_data: Any,
    raw_text: str,
) -> bool:
    """Detecta respuestas `UNREGISTERED` o `404` de FCM HTTP v1 para depurar tokens obsoletos."""
    if status_code == 404:
        return True

    if isinstance(body_data, dict):
        err = body_data.get("error")
        if isinstance(err, dict):
            if str(err.get("status") or "").strip().upper() == "UNREGISTERED":
                return True
            if str(err.get("errorCode") or "").strip().upper() == "UNREGISTERED":
                return True
            for detail in err.get("details") or []:
                if isinstance(detail, dict):
                    if str(detail.get("errorCode") or "").strip().upper() == "UNREGISTERED":
                        return True

    if status_code in (400, 404, 410) and "UNREGISTERED" in (raw_text or "").upper():
        return True
    return False


async def delete_unregistered_fcm_tokens(
    tokens: Sequence[str],
    *,
    session_factory: Optional[Callable[[], Any]] = None,
) -> int:
    """Elimina de `user_devices` los tokens obsoletos reportados por FCM usando una sesión corta."""
    clean_tokens = sorted({str(t).strip() for t in tokens if str(t or "").strip()})
    if not clean_tokens:
        return 0

    async def _delete_op(short_session: Any) -> int:
        res = await short_session.execute(
            delete(UserDevice).where(UserDevice.fcm_token.in_(clean_tokens))
        )
        await short_session.commit()
        return int(res.rowcount or 0)

    removed = await run_with_short_session(
        _delete_op,
        session_factory=session_factory,
        max_attempts=2,
        operation_name="fcm_delete_unregistered_tokens",
    )
    if removed > 0:
        logger.info(f"FCM cleanup: {removed} token(s) UNREGISTERED eliminados de user_devices.")
    return removed


async def send_fcm_push(
    token: str,
    title: str,
    body: str,
    data: Optional[Dict[str, Any]] = None,
    *,
    session_factory: Optional[Callable[[], Any]] = None,
    client: Optional[httpx.AsyncClient] = None,
    cleanup_unregistered: bool = True,
) -> FcmSendResult:
    """
    Envía una notificación push mediante FCM HTTP v1 API.
    - Si `FIREBASE_SERVICE_ACCOUNT_JSON` está vacío o inválido, hace no-op limpio.
    - Si FCM responde `UNREGISTERED` / `404` y `cleanup_unregistered=True`, elimina el token de `user_devices`.
    """
    clean_token = (token or "").strip()
    if not clean_token:
        return FcmSendResult(ok=False, skipped=True, error="empty_token")

    creds_pair = await get_fcm_access_token()
    if creds_pair is None:
        return FcmSendResult(ok=False, skipped=True, error="fcm_not_configured")

    project_id, access_token = creds_pair
    url = FCM_SEND_URL_TEMPLATE.format(project_id=project_id)
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json; charset=utf-8",
    }
    payload = {
        "message": {
            "token": clean_token,
            "notification": {
                "title": str(title),
                "body": str(body),
            },
            "data": _stringify_fcm_data(data),
            "android": {
                "priority": "HIGH",
                "notification": {
                    "channel_id": FCM_ANDROID_CHANNEL_ID,
                },
            },
        }
    }

    try:
        if client is not None:
            resp = await client.post(url, headers=headers, json=payload)
        else:
            async with httpx.AsyncClient(timeout=10.0) as local_client:
                resp = await local_client.post(url, headers=headers, json=payload)
    except Exception as exc:
        logger.warning(f"Error de red enviando push FCM v1: {type(exc).__name__}")
        return FcmSendResult(ok=False, error=type(exc).__name__)

    body_data: Any = None
    try:
        body_data = resp.json()
    except Exception:
        body_data = None

    if 200 <= resp.status_code < 300:
        msg_id = body_data.get("name") if isinstance(body_data, dict) else None
        return FcmSendResult(
            ok=True,
            status_code=resp.status_code,
            message_id=str(msg_id) if msg_id else None,
        )

    raw_text = ""
    try:
        raw_text = resp.text or ""
    except Exception:
        raw_text = ""

    if _is_unregistered_fcm_response(resp.status_code, body_data, raw_text):
        if cleanup_unregistered:
            try:
                await delete_unregistered_fcm_tokens(
                    [clean_token],
                    session_factory=session_factory,
                )
            except Exception as cleanup_exc:
                logger.warning(
                    f"No se pudo eliminar token UNREGISTERED de user_devices: {type(cleanup_exc).__name__}"
                )
        return FcmSendResult(
            ok=False,
            status_code=resp.status_code,
            unregistered=True,
            error="UNREGISTERED",
        )

    logger.warning(f"FCM HTTP v1 rechazó push con status HTTP {resp.status_code}.")
    return FcmSendResult(
        ok=False,
        status_code=resp.status_code,
        error=f"http_{resp.status_code}",
    )


def evaluate_price_drop_decision(
    baseline_price: Optional[float],
    current_price: float,
) -> Tuple[str, float, float]:
    """
    Evalúa la regla determinista de alertas por favorito:
    - Si `current_price > baseline_price` -> `raise_baseline` (actualiza silencioso sin push).
    - Si `current_price < baseline_price` con `drop_amount >= 20.0` Y `drop_percent >= 3.0` -> `notify`.
    - Si bajó menos del umbral -> `accumulate` (no notifica y mantiene `baseline_price` intacto).
    """
    if current_price is None or float(current_price) <= 0:
        return "noop", 0.0, 0.0

    cur = round(float(current_price), 2)
    if baseline_price is None or float(baseline_price) <= 0:
        return "init_baseline", 0.0, 0.0

    base = round(float(baseline_price), 2)
    if cur > base:
        return "raise_baseline", 0.0, 0.0
    if cur == base:
        return "noop", 0.0, 0.0

    drop_amount = round(base - cur, 2)
    drop_percent = (drop_amount / base) * 100.0
    if (drop_amount + 1e-9) >= PRICE_DROP_MIN_AMOUNT_PEN and (
        drop_percent + 1e-9
    ) >= PRICE_DROP_MIN_PERCENT:
        return "notify", drop_amount, drop_percent
    return "accumulate", drop_amount, drop_percent


def build_price_drop_push_payload(
    *,
    product_id: str,
    product_name: str,
    store_name: str,
    old_price: float,
    new_price: float,
    drop_amount: float,
    drop_percent: float,
    image_url: str,
    timestamp: str,
) -> Tuple[str, str, Dict[str, str]]:
    """Construye título, cuerpo y payload `data` stringificado para FCM HTTP v1."""
    clean_title = (product_name or product_id).strip()
    clean_store = (store_name or "Tienda oficial").strip()
    title = f"¡Bajó de precio! {clean_title}"
    body = (
        f"Ahora S/ {new_price:,.2f} en {clean_store} "
        f"(antes S/ {old_price:,.2f}, ahorra S/ {drop_amount:,.2f} / -{drop_percent:.0f}%)"
    )
    data = _stringify_fcm_data(
        {
            "product_id": product_id,
            "product_name": clean_title,
            "store_name": clean_store,
            "old_price": round(float(old_price), 2),
            "new_price": round(float(new_price), 2),
            "drop_amount": round(float(drop_amount), 2),
            "image_url": image_url or "",
            "timestamp": timestamp,
        }
    )
    return title, body, data


async def evaluate_and_send_favorite_price_drops(
    *,
    session_factory: Optional[Callable[[], Any]] = None,
) -> Dict[str, Any]:
    """
    Evalúa todos los `user_favorites` de usuarios con al menos un dispositivo activo
    (`notifications_enabled=True`) al finalizar un corte programado.
    Usa sesiones cortas de BD y nunca retiene una sesión abierta durante llamadas HTTP a FCM.
    """
    async def _load_snapshot(short_session: Any) -> Dict[str, Any]:
        devices_res = await short_session.execute(
            select(UserDevice).where(UserDevice.notifications_enabled.is_(True))
        )
        tokens_by_user: Dict[str, List[str]] = {}
        for dev in devices_res.scalars().all():
            tok = (dev.fcm_token or "").strip()
            if tok:
                tokens_by_user.setdefault(dev.user_id, []).append(tok)

        if not tokens_by_user:
            return {"tokens_by_user": {}, "favorites": [], "products": {}}

        favs_res = await short_session.execute(
            select(UserFavorite).where(UserFavorite.user_id.in_(list(tokens_by_user.keys())))
        )
        fav_rows = [
            {
                "id": fav.id,
                "user_id": fav.user_id,
                "product_id": fav.product_id,
                "baseline_price": fav.baseline_price,
                "last_notified_price": fav.last_notified_price,
            }
            for fav in favs_res.scalars().all()
        ]
        if not fav_rows:
            return {"tokens_by_user": tokens_by_user, "favorites": [], "products": {}}

        prod_ids = sorted({f["product_id"] for f in fav_rows if f.get("product_id")})
        products_map: Dict[str, Dict[str, Any]] = {}
        if prod_ids:
            prods_res = await short_session.execute(
                select(ProductEntity).where(ProductEntity.id.in_(prod_ids))
            )
            for prod in prods_res.scalars().all():
                products_map[prod.id] = {
                    "id": prod.id,
                    "title": prod.title,
                    "best_price": float(prod.best_price or 0.0),
                    "best_store_name": prod.best_store_name or "Tienda oficial",
                    "image_url": prod.image_url or "",
                }

        return {
            "tokens_by_user": tokens_by_user,
            "favorites": fav_rows,
            "products": products_map,
        }

    snapshot = await run_with_short_session(
        _load_snapshot,
        session_factory=session_factory,
        max_attempts=2,
        operation_name="fcm_load_favorites_snapshot",
    )

    tokens_by_user: Dict[str, List[str]] = snapshot["tokens_by_user"]
    favorites: List[Dict[str, Any]] = snapshot["favorites"]
    products_map: Dict[str, Dict[str, Any]] = snapshot["products"]

    summary: Dict[str, Any] = {
        "evaluated_favorites": 0,
        "pushes_sent": 0,
        "pushes_failed": 0,
        "pushes_skipped": 0,
        "baselines_raised": 0,
        "baselines_initialized": 0,
        "accumulated_below_threshold": 0,
        "unregistered_removed": 0,
    }

    if not tokens_by_user or not favorites:
        return summary

    now_lima_iso = datetime.now(ZoneInfo("America/Lima")).isoformat()
    favorite_updates: Dict[str, Dict[str, Any]] = {}
    pending_notifications: List[Dict[str, Any]] = []

    for fav in favorites:
        prod = products_map.get(fav["product_id"])
        if not prod:
            continue
        current_price = round(float(prod.get("best_price") or 0.0), 2)
        if current_price <= 0:
            continue

        summary["evaluated_favorites"] += 1
        decision, drop_amount, drop_percent = evaluate_price_drop_decision(
            fav.get("baseline_price"),
            current_price,
        )

        if decision == "init_baseline":
            favorite_updates[fav["id"]] = {"baseline_price": current_price}
            summary["baselines_initialized"] += 1
        elif decision == "raise_baseline":
            favorite_updates[fav["id"]] = {"baseline_price": current_price}
            summary["baselines_raised"] += 1
        elif decision == "accumulate":
            summary["accumulated_below_threshold"] += 1
        elif decision == "notify":
            user_tokens = tokens_by_user.get(fav["user_id"], [])
            if not user_tokens:
                continue
            old_price = round(float(fav["baseline_price"]), 2)
            title, body, data = build_price_drop_push_payload(
                product_id=prod["id"],
                product_name=prod["title"],
                store_name=prod["best_store_name"],
                old_price=old_price,
                new_price=current_price,
                drop_amount=drop_amount,
                drop_percent=drop_percent,
                image_url=prod["image_url"],
                timestamp=now_lima_iso,
            )
            pending_notifications.append(
                {
                    "favorite_id": fav["id"],
                    "tokens": user_tokens,
                    "new_price": current_price,
                    "title": title,
                    "body": body,
                    "data": data,
                }
            )

    unregistered_tokens: Set[str] = set()
    if pending_notifications:
        semaphore = asyncio.Semaphore(5)

        async def _dispatch_for_favorite(
            http_client: httpx.AsyncClient,
            notif: Dict[str, Any],
        ) -> Tuple[str, float, int, int, int, List[str]]:
            sent_here = 0
            failed_here = 0
            skipped_here = 0
            unreg_here: List[str] = []

            for tok in notif["tokens"]:
                if tok in unregistered_tokens:
                    continue
                async with semaphore:
                    res = await send_fcm_push(
                        token=tok,
                        title=notif["title"],
                        body=notif["body"],
                        data=notif["data"],
                        session_factory=session_factory,
                        client=http_client,
                        cleanup_unregistered=False,
                    )
                if res.ok:
                    sent_here += 1
                elif res.skipped:
                    skipped_here += 1
                else:
                    failed_here += 1
                    if res.unregistered:
                        unreg_here.append(tok)

            return (
                notif["favorite_id"],
                notif["new_price"],
                sent_here,
                failed_here,
                skipped_here,
                unreg_here,
            )

        async with httpx.AsyncClient(timeout=10.0) as http_client:
            results = await asyncio.gather(
                *[_dispatch_for_favorite(http_client, n) for n in pending_notifications]
            )

        for fav_id, new_price, sent_here, failed_here, skipped_here, unreg_here in results:
            summary["pushes_sent"] += sent_here
            summary["pushes_failed"] += failed_here
            summary["pushes_skipped"] += skipped_here
            unregistered_tokens.update(unreg_here)
            if sent_here > 0:
                favorite_updates[fav_id] = {
                    "baseline_price": new_price,
                    "last_notified_price": new_price,
                }

    if favorite_updates or unregistered_tokens:
        unreg_list = sorted(unregistered_tokens)

        async def _persist_updates(short_session: Any) -> int:
            now_dt = utc_now_naive()
            if favorite_updates:
                favs_q = await short_session.execute(
                    select(UserFavorite).where(
                        UserFavorite.id.in_(list(favorite_updates.keys()))
                    )
                )
                for fav_entity in favs_q.scalars().all():
                    upd = favorite_updates.get(fav_entity.id)
                    if not upd:
                        continue
                    if "baseline_price" in upd:
                        fav_entity.baseline_price = upd["baseline_price"]
                    if "last_notified_price" in upd:
                        fav_entity.last_notified_price = upd["last_notified_price"]
                    fav_entity.updated_at = now_dt

            removed_count = 0
            if unreg_list:
                del_res = await short_session.execute(
                    delete(UserDevice).where(UserDevice.fcm_token.in_(unreg_list))
                )
                removed_count = int(del_res.rowcount or 0)

            await short_session.commit()
            return removed_count

        summary["unregistered_removed"] = await run_with_short_session(
            _persist_updates,
            session_factory=session_factory,
            max_attempts=2,
            operation_name="fcm_persist_evaluation_results",
        )

    return summary
