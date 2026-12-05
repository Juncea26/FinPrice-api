"""
Endpoints de cuentas reales (registro, verificación OTP, login, recuperación de contraseña,
Google Sign-In, perfil, preferencias, eliminación de cuenta) y cancelación de suscripciones.
"""
from datetime import datetime, timedelta, timezone
import json
import uuid
from typing import List, Optional, Tuple

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.auth import (
    compute_subscription_state,
    create_access_token,
    generate_otp_code,
    get_current_user,
    hash_otp_code,
    hash_password,
    verify_google_id_token,
    verify_otp_code,
    verify_password,
)
from app.core.config import settings
from app.core.database import get_write_db
from app.core.email_service import is_brevo_configured, send_otp_email
from app.core.logging import get_logger
from app.core.rate_limiter import (
    check_login_rate_limit,
    check_otp_send_rate_limit,
    enforce_otp_verify_rate_limit,
    enforce_register_rate_limit,
    extract_client_ip,
    record_login_failure,
    record_otp_send,
    record_otp_verify_failure,
    reset_login_failures,
    reset_otp_verify_failures,
)
from app.core.security import CONTROL_CHAR_REGEX, HTML_TAG_REGEX
from app.models.entities import (
    EmailOtp,
    PaymentTransaction,
    Subscription,
    SubscriptionFeedback,
    User,
    UserDevice,
    UserFavorite,
    UserSoldOutAlertEntity,
    utc_now_naive,
)
from app.models.schemas import (
    AuthTokenResponseSchema,
    CancelSubscriptionRequestSchema,
    CancelSubscriptionResponseSchema,
    DeleteAccountRequestSchema,
    DeleteAccountResponseSchema,
    ForgotPasswordRequestSchema,
    GoogleAuthRequestSchema,
    LoginRequestSchema,
    MessageResponseSchema,
    RegisterRequestSchema,
    RegisterResponseSchema,
    ResendVerificationRequestSchema,
    ResetPasswordRequestSchema,
    SavedCardSchema,
    UpdatePreferencesRequestSchema,
    UserProfileSchema,
    VerifyEmailRequestSchema,
)
from app.services.email_service import send_subscription_cancelled_email
from app.services.payment_service import cancel_mercadopago_preapproval

logger = get_logger("api.auth")

router = APIRouter(prefix="/auth", tags=["Autenticación & Perfil"])
subscriptions_router = APIRouter(prefix="/subscriptions", tags=["Suscripciones"])

_OTP_PURPOSE_VERIFY_EMAIL = "verify_email"
_OTP_PURPOSE_RESET_PASSWORD = "reset_password"
_OTP_MAX_ATTEMPTS = 5
_OTP_RESEND_COOLDOWN_SECONDS = 60
_FORGOT_PASSWORD_GENERIC_MESSAGE = (
    "Si el correo está registrado, te enviamos un código de 6 dígitos."
)


def _to_naive_utc(dt: datetime) -> datetime:
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _otp_expire_minutes() -> int:
    return max(1, int(settings.OTP_EXPIRE_MINUTES or 10))


async def _get_latest_otp(
    session: AsyncSession,
    email: str,
    purpose: str,
    *,
    unused_only: bool = False,
) -> Optional[EmailOtp]:
    stmt = (
        select(EmailOtp)
        .where(EmailOtp.email == email, EmailOtp.purpose == purpose)
        .order_by(EmailOtp.created_at.desc(), EmailOtp.id.desc())
        .limit(1)
    )
    if unused_only:
        stmt = stmt.where(EmailOtp.used_at.is_(None))
    return (await session.execute(stmt)).scalar_one_or_none()


async def _create_fresh_otp(
    session: AsyncSession,
    email: str,
    purpose: str,
    now: datetime,
) -> Tuple[EmailOtp, str]:
    await session.execute(
        update(EmailOtp)
        .where(
            EmailOtp.email == email,
            EmailOtp.purpose == purpose,
            EmailOtp.used_at.is_(None),
        )
        .values(used_at=now)
    )
    code = generate_otp_code()
    otp = EmailOtp(
        id=str(uuid.uuid4()),
        email=email,
        purpose=purpose,
        code_hash=hash_otp_code(code),
        attempts=0,
        expires_at=now + timedelta(minutes=_otp_expire_minutes()),
        used_at=None,
        created_at=now,
    )
    session.add(otp)
    return otp, code


async def _verify_user_otp(
    session: AsyncSession,
    *,
    email: str,
    code: str,
    purpose: str,
    now: datetime,
    load_subscription: bool = False,
) -> Tuple[User, EmailOtp]:
    user_stmt = select(User).where(User.email == email)
    if load_subscription:
        user_stmt = user_stmt.options(selectinload(User.subscription))
    user = (await session.execute(user_stmt)).scalar_one_or_none()

    if user is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Código de verificación inválido o expirado.",
        )
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="La cuenta se encuentra desactivada.",
        )

    otp = await _get_latest_otp(session, email, purpose, unused_only=True)
    if otp is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No hay un código activo para esta cuenta. Solicita uno nuevo.",
        )

    if _to_naive_utc(otp.expires_at) <= now:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="El código de verificación ha expirado. Solicita uno nuevo.",
        )

    if (otp.attempts or 0) >= _OTP_MAX_ATTEMPTS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Superaste el límite de intentos permitidos. Solicita un nuevo código.",
        )

    if not verify_otp_code(code, otp.code_hash):
        otp.attempts = (otp.attempts or 0) + 1
        if otp.attempts >= _OTP_MAX_ATTEMPTS:
            otp.used_at = now
        await session.commit()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="El código de verificación es incorrecto.",
        )

    return user, otp


async def _verify_user_otp_with_rate_limit(
    session: AsyncSession,
    *,
    client_ip: str,
    email: str,
    code: str,
    purpose: str,
    now: datetime,
    load_subscription: bool = False,
) -> Tuple[User, EmailOtp]:
    enforce_otp_verify_rate_limit(client_ip, email)
    try:
        return await _verify_user_otp(
            session,
            email=email,
            code=code,
            purpose=purpose,
            now=now,
            load_subscription=load_subscription,
        )
    except HTTPException as exc:
        if exc.status_code == status.HTTP_400_BAD_REQUEST:
            record_otp_verify_failure(email)
        raise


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
    raw_card = sub_state.get("saved_card")
    saved_card = SavedCardSchema(**raw_card) if isinstance(raw_card, dict) else None
    return UserProfileSchema(
        id=user.id,
        email=user.email,
        full_name=user.full_name,
        avatar_url=user.avatar_url,
        preferred_categories=_parse_preferred_categories(user.preferred_categories_json),
        is_active=bool(user.is_active),
        email_verified=bool(getattr(user, "email_verified", True)),
        created_at=user.created_at.isoformat() if user.created_at else None,
        plan=sub_state["plan"],
        subscription_status=sub_state["subscription_status"],
        subscription_expires_at=sub_state["subscription_expires_at"],
        has_active_pro=sub_state["has_active_pro"],
        auto_renew=sub_state["auto_renew"],
        provider=sub_state["provider"],
        saved_card=saved_card,
    )


def _cooldown_remaining_seconds(latest_otp: Optional[EmailOtp], now: datetime) -> int:
    if latest_otp is None or latest_otp.created_at is None:
        return 0
    elapsed = (now - _to_naive_utc(latest_otp.created_at)).total_seconds()
    if elapsed < _OTP_RESEND_COOLDOWN_SECONDS:
        return max(1, int(_OTP_RESEND_COOLDOWN_SECONDS - elapsed))
    return 0


async def _deliver_otp_or_503(
    session: AsyncSession,
    *,
    otp: EmailOtp,
    to_email: str,
    code: str,
    purpose: str,
    full_name: Optional[str],
) -> None:
    sent = await send_otp_email(
        to_email=to_email,
        code=code,
        purpose=purpose,
        full_name=full_name,
    )
    if not sent:
        await session.delete(otp)
        await session.commit()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="No pudimos enviar el código de verificación en este momento. Intenta nuevamente.",
        )


def _build_free_subscription(user_id: str, now: datetime) -> Subscription:
    return Subscription(
        id=str(uuid.uuid4()),
        user_id=user_id,
        plan="free",
        status="none",
        provider="none",
        expires_at=None,
        auto_renew=False,
        created_at=now,
        updated_at=now,
    )


def _ensure_free_subscription(
    session: AsyncSession,
    user: User,
    now: datetime,
) -> Subscription:
    if user.subscription is not None:
        return user.subscription
    subscription = _build_free_subscription(user.id, now)
    session.add(subscription)
    return subscription


@router.post(
    "/register",
    response_model=RegisterResponseSchema,
    status_code=status.HTTP_201_CREATED,
    summary="Registrar nueva cuenta con correo y contraseña",
)
async def register_user(
    request: Request,
    payload: RegisterRequestSchema,
    session: AsyncSession = Depends(get_write_db),
):
    enforce_register_rate_limit(extract_client_ip(request))

    clean_full_name = _clean_plain_text(payload.full_name, max_length=150)
    if not clean_full_name or len(clean_full_name) < 2:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="El nombre completo es inválido.",
        )

    existing_user = (
        await session.execute(
            select(User)
            .options(selectinload(User.subscription))
            .where(User.email == payload.email)
        )
    ).scalar_one_or_none()

    brevo_enabled = is_brevo_configured()
    prefs = _clean_preferred_categories(payload.preferred_categories)
    now = utc_now_naive()

    if existing_user is not None:
        if existing_user.email_verified or not existing_user.is_active or not brevo_enabled:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Ya existe una cuenta registrada con este correo electrónico.",
            )

        existing_user.full_name = clean_full_name
        existing_user.password_hash = hash_password(payload.password)
        existing_user.preferred_categories_json = json.dumps(prefs, ensure_ascii=False)
        existing_user.updated_at = now
        subscription = _ensure_free_subscription(session, existing_user, now)
        otp, code = await _create_fresh_otp(
            session, existing_user.email, _OTP_PURPOSE_VERIFY_EMAIL, now
        )
        await session.commit()
        await _deliver_otp_or_503(
            session,
            otp=otp,
            to_email=existing_user.email,
            code=code,
            purpose=_OTP_PURPOSE_VERIFY_EMAIL,
            full_name=existing_user.full_name,
        )
        return RegisterResponseSchema(
            requires_email_verification=True,
            email=existing_user.email,
            message="Te enviamos un código de 6 dígitos a tu correo.",
            access_token=None,
            token_type="bearer",
            user=_serialize_user(existing_user, sub=subscription),
        )

    user = User(
        id=str(uuid.uuid4()),
        email=payload.email,
        full_name=clean_full_name,
        password_hash=hash_password(payload.password),
        preferred_categories_json=json.dumps(prefs, ensure_ascii=False),
        is_active=True,
        email_verified=not brevo_enabled,
        created_at=now,
        updated_at=now,
    )
    subscription = _build_free_subscription(user.id, now)
    session.add(user)
    session.add(subscription)

    otp: Optional[EmailOtp] = None
    code: Optional[str] = None
    if brevo_enabled:
        otp, code = await _create_fresh_otp(
            session, user.email, _OTP_PURPOSE_VERIFY_EMAIL, now
        )

    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Ya existe una cuenta registrada con este correo electrónico.",
        )

    if brevo_enabled and otp is not None and code is not None:
        await _deliver_otp_or_503(
            session,
            otp=otp,
            to_email=user.email,
            code=code,
            purpose=_OTP_PURPOSE_VERIFY_EMAIL,
            full_name=user.full_name,
        )
        return RegisterResponseSchema(
            requires_email_verification=True,
            email=user.email,
            message="Te enviamos un código de 6 dígitos a tu correo.",
            access_token=None,
            token_type="bearer",
            user=_serialize_user(user, sub=subscription),
        )

    token = create_access_token(user_id=user.id, email=user.email)
    return RegisterResponseSchema(
        access_token=token,
        token_type="bearer",
        user=_serialize_user(user, sub=subscription),
        requires_email_verification=False,
        email=user.email,
        message=None,
    )


@router.post(
    "/verify-email",
    response_model=AuthTokenResponseSchema,
    summary="Verificar correo electrónico con código OTP de 6 dígitos",
)
async def verify_email_otp(
    request: Request,
    payload: VerifyEmailRequestSchema,
    session: AsyncSession = Depends(get_write_db),
):
    client_ip = extract_client_ip(request)
    now = utc_now_naive()
    user, otp = await _verify_user_otp_with_rate_limit(
        session,
        client_ip=client_ip,
        email=payload.email,
        code=payload.code,
        purpose=_OTP_PURPOSE_VERIFY_EMAIL,
        now=now,
        load_subscription=True,
    )
    otp.used_at = now
    user.email_verified = True
    user.updated_at = now
    await session.commit()
    reset_otp_verify_failures(payload.email)

    token = create_access_token(user_id=user.id, email=user.email)
    return AuthTokenResponseSchema(
        access_token=token,
        token_type="bearer",
        user=_serialize_user(user),
    )


@router.post(
    "/resend-verification",
    response_model=MessageResponseSchema,
    summary="Reenviar código OTP de verificación de correo (cooldown 60s)",
)
async def resend_verification_otp(
    request: Request,
    payload: ResendVerificationRequestSchema,
    session: AsyncSession = Depends(get_write_db),
):
    client_ip = extract_client_ip(request)
    check_otp_send_rate_limit(client_ip, payload.email)

    user = (
        await session.execute(select(User).where(User.email == payload.email))
    ).scalar_one_or_none()

    if user is None or not user.is_active:
        record_otp_send(client_ip, payload.email)
        return MessageResponseSchema(
            message="Si la cuenta existe y está pendiente de verificación, enviamos un nuevo código."
        )

    if user.email_verified:
        record_otp_send(client_ip, payload.email)
        return MessageResponseSchema(
            message="Tu correo electrónico ya está verificado. Puedes iniciar sesión."
        )

    now = utc_now_naive()
    latest = await _get_latest_otp(
        session, user.email, _OTP_PURPOSE_VERIFY_EMAIL, unused_only=False
    )
    retry_after = _cooldown_remaining_seconds(latest, now)
    if retry_after > 0:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Espera {retry_after} segundos antes de solicitar un nuevo código.",
            headers={"Retry-After": str(retry_after)},
        )

    otp, code = await _create_fresh_otp(
        session, user.email, _OTP_PURPOSE_VERIFY_EMAIL, now
    )
    await session.commit()
    await _deliver_otp_or_503(
        session,
        otp=otp,
        to_email=user.email,
        code=code,
        purpose=_OTP_PURPOSE_VERIFY_EMAIL,
        full_name=user.full_name,
    )
    record_otp_send(client_ip, user.email)
    return MessageResponseSchema(
        message="Te enviamos un nuevo código de 6 dígitos a tu correo."
    )


@router.post(
    "/login",
    response_model=AuthTokenResponseSchema,
    summary="Iniciar sesión con correo y contraseña",
)
async def login_user(
    request: Request,
    payload: LoginRequestSchema,
    session: AsyncSession = Depends(get_write_db),
):
    client_ip = extract_client_ip(request)
    check_login_rate_limit(client_ip, payload.email)

    res = await session.execute(
        select(User)
        .options(selectinload(User.subscription))
        .where(User.email == payload.email)
    )
    user = res.scalar_one_or_none()
    if user is None or not verify_password(payload.password, user.password_hash):
        record_login_failure(client_ip, payload.email)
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
    if not user.email_verified:
        return JSONResponse(
            status_code=status.HTTP_403_FORBIDDEN,
            content={
                "detail": "Debes verificar tu correo antes de iniciar sesión.",
                "requires_email_verification": True,
                "email": user.email,
            },
        )

    reset_login_failures(client_ip, payload.email)
    token = create_access_token(user_id=user.id, email=user.email)
    return AuthTokenResponseSchema(
        access_token=token,
        token_type="bearer",
        user=_serialize_user(user),
    )


@router.post(
    "/forgot-password",
    response_model=MessageResponseSchema,
    summary="Solicitar código OTP de 6 dígitos para recuperar contraseña",
)
async def forgot_password(
    request: Request,
    payload: ForgotPasswordRequestSchema,
    session: AsyncSession = Depends(get_write_db),
):
    client_ip = extract_client_ip(request)
    check_otp_send_rate_limit(client_ip, payload.email)

    user = (
        await session.execute(select(User).where(User.email == payload.email))
    ).scalar_one_or_none()

    if user is not None and user.is_active:
        now = utc_now_naive()
        latest = await _get_latest_otp(
            session, user.email, _OTP_PURPOSE_RESET_PASSWORD, unused_only=False
        )
        if _cooldown_remaining_seconds(latest, now) == 0:
            otp, code = await _create_fresh_otp(
                session, user.email, _OTP_PURPOSE_RESET_PASSWORD, now
            )
            await session.commit()
            sent = await send_otp_email(
                to_email=user.email,
                code=code,
                purpose=_OTP_PURPOSE_RESET_PASSWORD,
                full_name=user.full_name,
            )
            if sent:
                record_otp_send(client_ip, user.email)
            else:
                await session.delete(otp)
                await session.commit()
    else:
        record_otp_send(client_ip, payload.email)

    return MessageResponseSchema(message=_FORGOT_PASSWORD_GENERIC_MESSAGE)


@router.post(
    "/reset-password",
    response_model=MessageResponseSchema,
    summary="Restablecer contraseña validando código OTP de 6 dígitos",
)
async def reset_password(
    request: Request,
    payload: ResetPasswordRequestSchema,
    session: AsyncSession = Depends(get_write_db),
):
    if len(payload.new_password) < 8:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="La nueva contraseña debe tener al menos 8 caracteres.",
        )

    client_ip = extract_client_ip(request)
    now = utc_now_naive()
    user, otp = await _verify_user_otp_with_rate_limit(
        session,
        client_ip=client_ip,
        email=payload.email,
        code=payload.code,
        purpose=_OTP_PURPOSE_RESET_PASSWORD,
        now=now,
        load_subscription=False,
    )

    user.password_hash = hash_password(payload.new_password)
    user.email_verified = True
    user.updated_at = now
    otp.used_at = now

    await session.execute(
        update(EmailOtp)
        .where(
            EmailOtp.email == user.email,
            EmailOtp.purpose == _OTP_PURPOSE_VERIFY_EMAIL,
            EmailOtp.used_at.is_(None),
        )
        .values(used_at=now)
    )
    await session.commit()
    reset_otp_verify_failures(payload.email)

    return MessageResponseSchema(
        message="Tu contraseña ha sido restablecida correctamente. Ya puedes iniciar sesión."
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
        user.email_verified = True
        user.updated_at = now

        subscription = _ensure_free_subscription(session, user, now)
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
            email_verified=True,
            created_at=now,
            updated_at=now,
        )
        subscription = _build_free_subscription(user.id, now)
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
        delete(EmailOtp).where(EmailOtp.email == current_user.email)
    )
    await session.execute(
        delete(UserDevice).where(UserDevice.user_id == user_id)
    )
    await session.execute(
        delete(UserFavorite).where(UserFavorite.user_id == user_id)
    )
    await session.execute(
        delete(UserSoldOutAlertEntity).where(UserSoldOutAlertEntity.user_id == user_id)
    )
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

    user_id = str(current_user.id)
    user_email = str(current_user.email)
    user_full_name = str(current_user.full_name or "")
    now = utc_now_naive()
    sub = current_user.subscription

    # Idempotencia: si ya estaba cancelada y sin renovación automática, responder limpiamente sin duplicar
    if sub is not None:
        current_status = (sub.status or "").strip().lower()
        if current_status in {"cancelled", "canceled"} and not bool(sub.auto_renew):
            if current_status == "canceled":
                sub.status = "cancelled"
                sub.updated_at = now
                await session.commit()
            latest_fb_id = (
                await session.execute(
                    select(SubscriptionFeedback.id)
                    .where(SubscriptionFeedback.user_id == user_id)
                    .order_by(SubscriptionFeedback.created_at.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            sub_state = compute_subscription_state(sub)
            raw_card = sub_state.get("saved_card")
            return CancelSubscriptionResponseSchema(
                status=sub_state["subscription_status"],
                plan=sub_state["plan"],
                provider=sub_state["provider"],
                auto_renew=sub_state["auto_renew"],
                expires_at=sub_state["subscription_expires_at"],
                subscription_status=sub_state["subscription_status"],
                subscription_expires_at=sub_state["subscription_expires_at"],
                has_active_pro=sub_state["has_active_pro"],
                feedback_id=latest_fb_id,
                already_cancelled=True,
                saved_card=SavedCardSchema(**raw_card) if isinstance(raw_card, dict) else None,
                message=(
                    "Tu suscripción ya fue cancelada anteriormente. No se realizarán más cobros automáticos."
                ),
            )

    # Si tiene suscripción recurrente activa en Mercado Pago, cancelar PRIMERO en MP (si falla -> 502)
    preapproval_id = (
        (sub.provider_subscription_id or "").strip() if sub is not None else ""
    )
    if sub is not None and preapproval_id and bool(sub.auto_renew):
        await session.rollback()
        await cancel_mercadopago_preapproval(preapproval_id)
        sub = (
            await session.execute(
                select(Subscription).where(Subscription.user_id == user_id)
            )
        ).scalar_one_or_none()

    if sub is None:
        sub = _build_free_subscription(user_id, now)
        session.add(sub)
        await session.flush()

    feedback = SubscriptionFeedback(
        id=str(uuid.uuid4()),
        user_id=user_id,
        plan_at_cancel=sub.plan or "free",
        reason=clean_reason,
        comment=clean_comment,
        created_at=now,
    )
    session.add(feedback)

    sub.status = "cancelled"
    sub.auto_renew = False
    sub.updated_at = now
    await session.commit()

    try:
        await send_subscription_cancelled_email(
            to_email=user_email,
            full_name=user_full_name,
            expires_at=sub.expires_at,
            reason=clean_reason,
        )
    except Exception as exc:
        logger.warning(
            f"No se pudo enviar correo de cancelación vía Brevo: {type(exc).__name__}"
        )

    sub_state = compute_subscription_state(sub)
    raw_card = sub_state.get("saved_card")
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
        already_cancelled=False,
        saved_card=SavedCardSchema(**raw_card) if isinstance(raw_card, dict) else None,
        message=(
            "Suscripción cancelada. Conservarás tu acceso Pro hasta la fecha de expiración y no se realizarán más cobros automáticos."
            if sub_state["has_active_pro"]
            else "Suscripción cancelada y retroalimentación registrada."
        ),
    )
