"""
Endpoints de cuentas reales (registro, login, Google Sign-In, perfil, preferencias,
eliminación de cuenta) y cancelación de suscripciones con feedback persistido en Neon.
"""
import json
import uuid
from typing import List, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query, status
from fastapi.responses import JSONResponse
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.auth import (
    compute_subscription_state,
    create_access_token,
    get_current_user,
    hash_password,
    verify_google_id_token,
    verify_password,
)
from app.core.database import get_write_db
from app.core.logging import get_logger
from app.core.security import CONTROL_CHAR_REGEX, HTML_TAG_REGEX
from app.models.entities import (
    PaymentTransaction,
    Subscription,
    SubscriptionFeedback,
    User,
    utc_now_naive,
)
from app.models.schemas import (
    AuthTokenResponseSchema,
    CancelSubscriptionRequestSchema,
    CancelSubscriptionResponseSchema,
    DeleteAccountRequestSchema,
    DeleteAccountResponseSchema,
    GoogleAuthRequestSchema,
    LoginRequestSchema,
    RegisterRequestSchema,
    UpdatePreferencesRequestSchema,
    UserProfileSchema,
)

logger = get_logger("api.auth")

router = APIRouter(prefix="/auth", tags=["Autenticación & Perfil"])
subscriptions_router = APIRouter(prefix="/subscriptions", tags=["Suscripciones"])


def _clean_plain_text(value: str, max_length: int) -> str:
    """Limpia espacios, etiquetas HTML y caracteres de control sin alterar signos válidos en JSON."""
    cleaned = value.strip()
    if len(cleaned) > max_length:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"El campo excede la longitud máxima permitida de {max_length} caracteres.",
        )
    if CONTROL_CHAR_REGEX.search(cleaned):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="El campo contiene caracteres de control no permitidos.",
        )
    return HTML_TAG_REGEX.sub("", cleaned).strip()


def _clean_preferred_categories(raw: Optional[List[str]]) -> List[str]:
    """Limpia y deduplica la lista de categorías preferidas manteniendo el orden elegido."""
    if not raw:
        return []
    cleaned: List[str] = []
    seen = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        val = _clean_plain_text(item, max_length=80)
        if not val:
            continue
        key = val.lower()
        if key not in seen:
            seen.add(key)
            cleaned.append(val)
        if len(cleaned) >= 30:
            break
    return cleaned


def _parse_preferred_categories(raw_json: Optional[str]) -> List[str]:
    if not raw_json:
        return []
    try:
        parsed = json.loads(raw_json)
        if isinstance(parsed, list):
            return [str(x).strip() for x in parsed if isinstance(x, str) and x.strip()]
    except Exception:
        pass
    return []


def _serialize_user(user: User, sub: Optional[Subscription] = None) -> UserProfileSchema:
    effective_sub = sub if sub is not None else getattr(user, "subscription", None)
    sub_state = compute_subscription_state(effective_sub)
    return UserProfileSchema(
        id=user.id,
        email=user.email,
        full_name=user.full_name,
        avatar_url=user.avatar_url,
        preferred_categories=_parse_preferred_categories(user.preferred_categories_json),
        is_active=bool(user.is_active),
        created_at=user.created_at.isoformat() if user.created_at else None,
        plan=sub_state["plan"],
        subscription_status=sub_state["subscription_status"],
        subscription_expires_at=sub_state["subscription_expires_at"],
        has_active_pro=sub_state["has_active_pro"],
        auto_renew=sub_state["auto_renew"],
        provider=sub_state["provider"],
    )


@router.post(
    "/register",
    response_model=AuthTokenResponseSchema,
    status_code=status.HTTP_201_CREATED,
    summary="Registrar nueva cuenta con correo y contraseña",
)
async def register_user(
    payload: RegisterRequestSchema,
    session: AsyncSession = Depends(get_write_db),
):
    clean_full_name = _clean_plain_text(payload.full_name, max_length=150)
    if not clean_full_name or len(clean_full_name) < 2:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="El nombre completo es inválido.",
        )

    existing_res = await session.execute(
        select(User.id).where(User.email == payload.email)
    )
    if existing_res.scalar_one_or_none() is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Ya existe una cuenta registrada con este correo electrónico.",
        )

    prefs = _clean_preferred_categories(payload.preferred_categories)
    now = utc_now_naive()
    user = User(
        id=str(uuid.uuid4()),
        email=payload.email,
        full_name=clean_full_name,
        password_hash=hash_password(payload.password),
        preferred_categories_json=json.dumps(prefs, ensure_ascii=False),
        is_active=True,
        created_at=now,
        updated_at=now,
    )
    subscription = Subscription(
        id=str(uuid.uuid4()),
        user_id=user.id,
        plan="free",
        status="active",
        provider="none",
        expires_at=None,
        auto_renew=False,
        created_at=now,
        updated_at=now,
    )
    session.add(user)
    session.add(subscription)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Ya existe una cuenta registrada con este correo electrónico.",
        )

    token = create_access_token(user_id=user.id, email=user.email)
    return AuthTokenResponseSchema(
        access_token=token,
        token_type="bearer",
        user=_serialize_user(user, sub=subscription),
    )


@router.post(
    "/login",
    response_model=AuthTokenResponseSchema,
    summary="Iniciar sesión con correo y contraseña",
)
async def login_user(
    payload: LoginRequestSchema,
    session: AsyncSession = Depends(get_write_db),
):
    res = await session.execute(
        select(User)
        .options(selectinload(User.subscription))
        .where(User.email == payload.email)
    )
    user = res.scalar_one_or_none()
    if user is None or not verify_password(payload.password, user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Credenciales inválidas: correo o contraseña incorrectos.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="La cuenta se encuentra desactivada.",
        )

    token = create_access_token(user_id=user.id, email=user.email)
    return AuthTokenResponseSchema(
        access_token=token,
        token_type="bearer",
        user=_serialize_user(user),
    )


@router.post(
    "/google",
    response_model=AuthTokenResponseSchema,
    summary="Autenticar o registrar usuario con Google Sign-In (id_token)",
)
async def google_sign_in(
    payload: GoogleAuthRequestSchema,
    session: AsyncSession = Depends(get_write_db),
):
    google_info = await verify_google_id_token(payload.id_token)
    google_sub = google_info["sub"]
    email = google_info["email"]

    res = await session.execute(
        select(User)
        .options(selectinload(User.subscription))
        .where(User.google_sub == google_sub)
    )
    user = res.scalar_one_or_none()

    if user is None:
        res_by_email = await session.execute(
            select(User)
            .options(selectinload(User.subscription))
            .where(User.email == email)
        )
        user = res_by_email.scalar_one_or_none()

    now = utc_now_naive()
    subscription: Optional[Subscription] = None

    if user is not None:
        if not user.is_active:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="La cuenta se encuentra desactivada.",
            )
        if not user.google_sub:
            user.google_sub = google_sub
        if not user.avatar_url and google_info.get("avatar_url"):
            user.avatar_url = google_info["avatar_url"]
        if not user.full_name and google_info.get("full_name"):
            user.full_name = google_info["full_name"]
        if payload.preferred_categories is not None and not _parse_preferred_categories(user.preferred_categories_json):
            prefs = _clean_preferred_categories(payload.preferred_categories)
            user.preferred_categories_json = json.dumps(prefs, ensure_ascii=False)
        user.updated_at = now

        subscription = user.subscription
        if subscription is None:
            subscription = Subscription(
                id=str(uuid.uuid4()),
                user_id=user.id,
                plan="free",
                status="active",
                provider="none",
                expires_at=None,
                auto_renew=False,
                created_at=now,
                updated_at=now,
            )
            session.add(subscription)
    else:
        prefs = _clean_preferred_categories(payload.preferred_categories)
        clean_name = _clean_plain_text(google_info["full_name"], max_length=150) or "Usuario FinPrice"
        user = User(
            id=str(uuid.uuid4()),
            email=email,
            full_name=clean_name,
            password_hash=None,
            google_sub=google_sub,
            avatar_url=google_info.get("avatar_url"),
            preferred_categories_json=json.dumps(prefs, ensure_ascii=False),
            is_active=True,
            created_at=now,
            updated_at=now,
        )
        subscription = Subscription(
            id=str(uuid.uuid4()),
            user_id=user.id,
            plan="free",
            status="active",
            provider="none",
            expires_at=None,
            auto_renew=False,
            created_at=now,
            updated_at=now,
        )
        session.add(user)
        session.add(subscription)

    await session.commit()
    token = create_access_token(user_id=user.id, email=user.email)
    return AuthTokenResponseSchema(
        access_token=token,
        token_type="bearer",
        user=_serialize_user(user, sub=subscription),
    )


@router.get(
    "/me",
    response_model=UserProfileSchema,
    summary="Obtener perfil actual, preferencias y estado de suscripción",
)
async def get_my_profile(
    current_user: User = Depends(get_current_user),
):
    return _serialize_user(current_user)


@router.put(
    "/preferences",
    response_model=UserProfileSchema,
    summary="Actualizar categorías preferidas y/o nombre del usuario",
)
async def update_my_preferences(
    payload: UpdatePreferencesRequestSchema,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_write_db),
):
    if payload.preferred_categories is not None:
        prefs = _clean_preferred_categories(payload.preferred_categories)
        current_user.preferred_categories_json = json.dumps(prefs, ensure_ascii=False)

    if payload.full_name is not None:
        clean_name = _clean_plain_text(payload.full_name, max_length=150)
        if not clean_name or len(clean_name) < 2:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="El nombre completo es inválido.",
            )
        current_user.full_name = clean_name

    current_user.updated_at = utc_now_naive()
    await session.commit()
    return _serialize_user(current_user)


@router.delete(
    "/me",
    response_model=DeleteAccountResponseSchema,
    summary="Eliminar cuenta actual (exige segunda confirmación si tiene Plan Pro activo)",
)
async def delete_my_account(
    payload: Optional[DeleteAccountRequestSchema] = Body(default=None),
    confirm_active_subscription: Optional[bool] = Query(default=None),
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_write_db),
):
    sub_state = compute_subscription_state(current_user.subscription)
    confirmed = bool(
        (payload.confirm_active_subscription if payload is not None else False)
        or (confirm_active_subscription is True)
    )

    if sub_state["has_active_pro"] and not confirmed:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={
                "detail": (
                    "Tienes un Plan Pro activo. Confirma nuevamente para eliminar tu cuenta "
                    "y perder el acceso asociado."
                ),
                "requires_second_confirmation": True,
                "subscription_expires_at": sub_state["subscription_expires_at"],
            },
        )

    user_id = current_user.id
    # Conservar analítica de cancelaciones anonimizando el user_id antes de eliminar la cuenta
    await session.execute(
        update(SubscriptionFeedback)
        .where(SubscriptionFeedback.user_id == user_id)
        .values(user_id=None)
    )
    # Limpieza explícita compatible tanto con PostgreSQL ON DELETE CASCADE como SQLite
    await session.execute(
        delete(PaymentTransaction).where(PaymentTransaction.user_id == user_id)
    )
    await session.execute(
        delete(Subscription).where(Subscription.user_id == user_id)
    )
    await session.execute(delete(User).where(User.id == user_id))
    await session.commit()

    return DeleteAccountResponseSchema(
        deleted=True,
        message="Tu cuenta y datos personales han sido eliminados correctamente.",
    )


@subscriptions_router.post(
    "/cancel",
    response_model=CancelSubscriptionResponseSchema,
    summary="Cancelar suscripción actual registrando motivo de retroalimentación",
)
async def cancel_subscription(
    payload: CancelSubscriptionRequestSchema,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_write_db),
):
    clean_reason = _clean_plain_text(payload.reason, max_length=255)
    if not clean_reason or len(clean_reason) < 2:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Debes indicar un motivo de cancelación válido.",
        )

    clean_comment: Optional[str] = None
    if payload.comment is not None:
        clean_comment = _clean_plain_text(payload.comment, max_length=2000)

    now = utc_now_naive()
    sub = current_user.subscription
    if sub is None:
        sub = Subscription(
            id=str(uuid.uuid4()),
            user_id=current_user.id,
            plan="free",
            status="active",
            provider="none",
            expires_at=None,
            auto_renew=False,
            created_at=now,
            updated_at=now,
        )
        session.add(sub)
        await session.flush()

    feedback = SubscriptionFeedback(
        id=str(uuid.uuid4()),
        user_id=current_user.id,
        plan_at_cancel=sub.plan or "free",
        reason=clean_reason,
        comment=clean_comment,
        created_at=now,
    )
    session.add(feedback)

    sub.status = "canceled"
    sub.auto_renew = False
    sub.updated_at = now
    await session.commit()

    sub_state = compute_subscription_state(sub)
    return CancelSubscriptionResponseSchema(
        status=sub_state["subscription_status"],
        plan=sub_state["plan"],
        provider=sub_state["provider"],
        auto_renew=sub_state["auto_renew"],
        expires_at=sub_state["subscription_expires_at"],
        subscription_status=sub_state["subscription_status"],
        subscription_expires_at=sub_state["subscription_expires_at"],
        has_active_pro=sub_state["has_active_pro"],
        feedback_id=feedback.id,
        message=(
            "Suscripción cancelada. Conservarás tu acceso Pro hasta la fecha de expiración."
            if sub_state["has_active_pro"]
            else "Suscripción cancelada y retroalimentación registrada."
        ),
    )
