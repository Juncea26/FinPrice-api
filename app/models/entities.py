"""
Entidades ORM de SQLAlchemy 2.0 para FinPrice API.
Mapeadas a Neon PostgreSQL y SQLite con integridad referencial completa.
Tablas:
- products: Catálogo de productos reales con precios, marcas, categorías e imágenes oficiales.
- store_offers: Ofertas verificadas por tienda y por producto.
- price_history: Serie histórica de precios (últimos 30 días).
- community_offers: Ofertas físicas comunitarias reportadas por usuarios en tiendas locales.
- community_posts: Publicaciones de la comunidad con soporte para crear, listar y editar.
- complaints: Libro de Reclamaciones virtual y registro de quejas/reclamos formal.
- cancellation_suggestions: Sugerencias y motivos de cancelación de suscripción.
- users, email_otps, subscriptions, payment_transactions, subscription_feedback: Cuentas, OTPs, suscripciones y feedback.
- user_devices, user_favorites: Dispositivos FCM y favoritos sincronizados por usuario.
- user_sold_out_alerts: Alertas temporales multi-dispositivo por favoritos agotados.
"""
from datetime import datetime, timezone
import uuid
from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import relationship

from app.core.database import Base


def utc_now_naive():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def utc_now():
    return datetime.now(timezone.utc)


class ProductEntity(Base):
    __tablename__ = "products"

    id = Column(String(80), primary_key=True, index=True)
    title = Column(String(255), nullable=False, index=True)
    category = Column(String(80), nullable=False, index=True)
    brand = Column(String(80), nullable=False, index=True)
    best_price = Column(Float, nullable=False, default=0.0)
    original_price = Column(Float, nullable=False, default=0.0)
    best_store_name = Column(String(100), nullable=False, default="En verificación")
    best_store_url = Column(String(600), nullable=False, default="")
    previous_best_price = Column(Float, nullable=True)
    price_drop_amount = Column(Float, nullable=False, default=0.0)
    days_tracked = Column(Integer, nullable=False, default=1)
    discount_percentage = Column(Integer, nullable=False, default=0)
    available_stores_count = Column(Integer, nullable=False, default=0)
    image_url = Column(String(500), nullable=False, default="")
    description = Column(Text, nullable=False, default="")
    features_json = Column(Text, nullable=False, default="[]")
    tech_specs_json = Column(Text, nullable=False, default="{}")
    is_favorite = Column(Boolean, default=False)
    historical_min_price = Column(Float, nullable=True)
    is_historical_min = Column(Boolean, default=False)
    created_at = Column(DateTime, default=utc_now_naive)
    updated_at = Column(
        DateTime,
        default=utc_now_naive,
        onupdate=utc_now_naive,
    )

    # Relaciones
    store_offers = relationship(
        "StoreOfferEntity",
        back_populates="product",
        cascade="all, delete-orphan",
        lazy="selectin",
    )
    price_history = relationship(
        "PriceHistoryEntity",
        back_populates="product",
        cascade="all, delete-orphan",
        lazy="selectin",
    )
    community_offers = relationship(
        "CommunityOfferEntity",
        primaryjoin="ProductEntity.id == foreign(CommunityOfferEntity.product_id)",
        viewonly=True,
        lazy="selectin",
    )
    community_posts = relationship(
        "CommunityPostEntity",
        back_populates="product",
        cascade="all, delete-orphan",
        lazy="selectin",
    )


class StoreOfferEntity(Base):
    __tablename__ = "store_offers"

    id = Column(Integer, primary_key=True, autoincrement=True)
    product_id = Column(
        String(80), ForeignKey("products.id", ondelete="CASCADE"), nullable=False, index=True
    )
    store_id = Column(String(50), nullable=False, index=True)
    store_name = Column(String(100), nullable=False)
    price = Column(Float, nullable=False)
    original_price = Column(Float, nullable=True)
    offer_url = Column(String(600), nullable=False)
    is_best_price = Column(Boolean, default=False)
    last_scraped_at = Column(DateTime, default=utc_now_naive)

    __table_args__ = (
        UniqueConstraint("product_id", "store_id", name="uq_real_product_store"),
    )

    product = relationship("ProductEntity", back_populates="store_offers")


class PriceHistoryEntity(Base):
    __tablename__ = "price_history"

    id = Column(Integer, primary_key=True, autoincrement=True)
    product_id = Column(
        String(80), ForeignKey("products.id", ondelete="CASCADE"), nullable=False, index=True
    )
    day_offset = Column(Integer, nullable=False)  # 0 = Hoy, -1, -2...
    date_label = Column(String(50), nullable=False)  # "02 Nov", "03 Nov", etc.
    recorded_date = Column(String(20), nullable=True, index=True)  # "2026-11-05"
    price = Column(Float, nullable=False)
    recorded_at = Column(DateTime, default=utc_now_naive)

    __table_args__ = (
        UniqueConstraint("product_id", "day_offset", name="uq_real_product_day"),
        UniqueConstraint("product_id", "recorded_date", name="uq_product_recorded_date"),
    )

    product = relationship("ProductEntity", back_populates="price_history")


class CommunityOfferEntity(Base):
    __tablename__ = "community_offers"

    id = Column(String(80), primary_key=True, index=True)
    product_id = Column(String(80), nullable=False, index=True)
    category = Column(String(80), nullable=True, index=True)
    product_name = Column(String(255), nullable=False)
    physical_store_name = Column(String(120), nullable=False)
    department = Column(String(100), nullable=False, index=True)
    province = Column(String(100), nullable=False, index=True)
    district = Column(String(100), nullable=False, index=True)
    price_found = Column(Float, nullable=False)
    photo_uri = Column(Text, default="")
    comment = Column(Text, default="")
    timestamp_millis = Column(BigInteger, nullable=False)
    formatted_date = Column(String(100), nullable=False)
    author_name = Column(String(100), default="Usuario FinPrice")
    author_user_id = Column(String(128), nullable=True, index=True)
    created_at = Column(DateTime, default=utc_now_naive)

    product = relationship(
        "ProductEntity",
        primaryjoin="foreign(CommunityOfferEntity.product_id) == ProductEntity.id",
        viewonly=True,
    )


class CommunityPostEntity(Base):
    __tablename__ = "community_posts"

    id = Column(String(80), primary_key=True, index=True)
    product_id = Column(
        String(80), ForeignKey("products.id", ondelete="CASCADE"), nullable=True, index=True
    )
    title = Column(String(255), nullable=False, index=True)
    content = Column(Text, nullable=True, default="")
    product_name = Column(String(255), nullable=True)
    physical_store_name = Column(String(120), nullable=True)
    price = Column(Float, nullable=True)
    department = Column(String(100), nullable=True, index=True)
    province = Column(String(100), nullable=True, index=True)
    district = Column(String(100), nullable=True, index=True)
    photo_uri = Column(String(500), default="")
    author_name = Column(String(100), default="Usuario FinPrice")
    likes_count = Column(Integer, default=0)
    status = Column(String(50), default="active")
    timestamp_millis = Column(BigInteger, nullable=True)
    formatted_date = Column(String(100), nullable=True)
    created_at = Column(DateTime, default=utc_now_naive)
    updated_at = Column(
        DateTime,
        default=utc_now_naive,
        onupdate=utc_now_naive,
    )

    product = relationship("ProductEntity", back_populates="community_posts")


class ComplaintEntity(Base):
    __tablename__ = "complaints"

    id = Column(Integer, primary_key=True, autoincrement=True)
    claim_number = Column(String(60), unique=True, index=True, nullable=False)  # Ej. REC-2026-0001
    full_name = Column(String(150), nullable=False)
    document_type = Column(String(20), nullable=False, default="DNI")  # DNI, CE, Pasaporte, RUC
    document_number = Column(String(30), nullable=False, index=True)
    email = Column(String(120), nullable=False, index=True)
    phone = Column(String(30), nullable=False)
    address = Column(String(255), nullable=True, default="")
    department = Column(String(100), nullable=True, default="")
    province = Column(String(100), nullable=True, default="")
    district = Column(String(100), nullable=True, default="")
    is_minor = Column(Boolean, default=False)
    guardian_name = Column(String(150), nullable=True, default="")
    complaint_type = Column(String(50), nullable=False, default="Reclamo")  # Reclamo, Queja, Sugerencia, Cancelación de suscripción
    contracted_good = Column(String(50), default="Servicio")  # Producto o Servicio
    claimed_amount = Column(Float, nullable=True)
    description = Column(Text, nullable=False)
    consumer_request = Column(Text, nullable=True, default="")
    status = Column(String(50), default="Pendiente")  # Pendiente, En trámite, Atendido, Resuelto
    response_detail = Column(Text, nullable=True, default="")
    created_at = Column(DateTime, default=utc_now_naive)
    updated_at = Column(
        DateTime,
        default=utc_now_naive,
        onupdate=utc_now_naive,
    )


class CancellationSuggestionEntity(Base):
    __tablename__ = "cancellation_suggestions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    email = Column(String(120), nullable=False, index=True)
    reason = Column(String(255), nullable=False)
    feedback = Column(Text, nullable=True, default="")
    created_at = Column(DateTime, default=utc_now_naive)


class StoreListing(Base):
    """Listado crudo normalizado de productos 1P descubiertos por categoría en las 8 tiendas."""

    __tablename__ = "store_listings"

    id = Column(Integer, primary_key=True, autoincrement=True)
    store = Column(String(50), nullable=False, index=True)
    store_sku = Column(String(120), nullable=False, index=True)
    category = Column(String(80), nullable=False, index=True)
    title = Column(String(500), nullable=False)
    brand = Column(String(120), nullable=False, default="", index=True)
    price = Column(Float, nullable=False)
    original_price = Column(Float, nullable=True)
    currency = Column(String(10), nullable=False, default="PEN")
    url = Column(String(700), nullable=False, index=True)
    image_url = Column(String(700), nullable=True)
    in_stock = Column(Boolean, nullable=False, default=True, index=True)
    seller_name = Column(String(120), nullable=True)
    mpn = Column(String(64), nullable=True, index=True)
    gtin = Column(String(32), nullable=True, index=True)
    ean = Column(String(32), nullable=True, index=True)
    specs_text = Column(Text, nullable=True)
    normalized_signature = Column(String(500), nullable=False, default="", index=True)
    canonical_product_id = Column(String(80), nullable=True, index=True)
    first_seen_at = Column(DateTime, nullable=False, default=utc_now_naive)
    last_seen_at = Column(
        DateTime,
        nullable=False,
        default=utc_now_naive,
        onupdate=utc_now_naive,
        index=True,
    )

    __table_args__ = (
        UniqueConstraint("store", "store_sku", name="uq_store_listings_store_sku"),
        UniqueConstraint("store", "url", name="uq_store_listings_store_url"),
        Index("ix_store_listings_store_cat", "store", "category"),
    )


StoreListingEntity = StoreListing


class User(Base):
    """Cuenta de usuario real (correo/contraseña o Google Sign-In) con preferencias de categorías."""

    __tablename__ = "users"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()), index=True)
    email = Column(String(255), unique=True, nullable=False, index=True)
    full_name = Column(String(150), nullable=False)
    password_hash = Column(String(255), nullable=True)
    google_sub = Column(String(255), unique=True, nullable=True, index=True)
    avatar_url = Column(String(700), nullable=True)
    preferred_categories_json = Column(Text, nullable=False, default="[]")
    is_active = Column(Boolean, nullable=False, default=True)
    email_verified = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime, nullable=False, default=utc_now_naive)
    updated_at = Column(
        DateTime,
        nullable=False,
        default=utc_now_naive,
        onupdate=utc_now_naive,
    )

    subscription = relationship(
        "Subscription",
        back_populates="user",
        uselist=False,
        cascade="all, delete-orphan",
        lazy="selectin",
    )
    payment_transactions = relationship(
        "PaymentTransaction",
        back_populates="user",
        cascade="all, delete-orphan",
        lazy="selectin",
    )
    devices = relationship(
        "UserDevice",
        back_populates="user",
        cascade="all, delete-orphan",
    )
    favorites = relationship(
        "UserFavorite",
        back_populates="user",
        cascade="all, delete-orphan",
    )
    sold_out_alerts = relationship(
        "UserSoldOutAlertEntity",
        back_populates="user",
        cascade="all, delete-orphan",
    )


class Subscription(Base):
    """Suscripción asociada a un usuario (`free` | `pro`)."""

    __tablename__ = "subscriptions"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()), index=True)
    user_id = Column(
        String(36),
        ForeignKey("users.id", ondelete="CASCADE"),
        unique=True,
        nullable=False,
        index=True,
    )
    plan = Column(String(20), nullable=False, default="free")
    status = Column(String(20), nullable=False, default="active")
    provider = Column(String(30), nullable=False, default="none")
    provider_subscription_id = Column(String(120), nullable=True, index=True)
    expires_at = Column(DateTime, nullable=True)
    auto_renew = Column(Boolean, nullable=False, default=False)
    saved_card_brand = Column(String(40), nullable=True)
    saved_card_last4 = Column(String(4), nullable=True)
    saved_card_exp_month = Column(Integer, nullable=True)
    saved_card_exp_year = Column(Integer, nullable=True)
    saved_card_holder = Column(String(150), nullable=True)
    created_at = Column(DateTime, nullable=False, default=utc_now_naive)
    updated_at = Column(
        DateTime,
        nullable=False,
        default=utc_now_naive,
        onupdate=utc_now_naive,
    )

    user = relationship("User", back_populates="subscription")


class PaymentTransaction(Base):
    """Registro de transacciones de pago para suscripciones Pro."""

    __tablename__ = "payment_transactions"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()), index=True)
    user_id = Column(
        String(36),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    provider = Column(String(30), nullable=False)
    payment_method = Column(String(30), nullable=False)
    amount_pen = Column(Float, nullable=False)
    currency = Column(String(10), nullable=False, default="PEN")
    status = Column(String(20), nullable=False)
    external_id = Column(String(120), nullable=True, index=True)
    external_reference = Column(String(255), nullable=True, index=True)
    idempotency_key = Column(String(128), nullable=True, index=True)
    metadata_json = Column(Text, nullable=False, default="{}")
    created_at = Column(DateTime, nullable=False, default=utc_now_naive)

    __table_args__ = (
        Index("ix_payment_transactions_user_idempotency", "user_id", "idempotency_key"),
    )

    user = relationship("User", back_populates="payment_transactions")

    @property
    def amount(self) -> float:
        return self.amount_pen


class SubscriptionFeedback(Base):
    """Retroalimentación al cancelar suscripción; se conserva aunque el usuario elimine su cuenta."""

    __tablename__ = "subscription_feedback"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()), index=True)
    user_id = Column(String(36), nullable=True, index=True)
    plan_at_cancel = Column(String(20), nullable=False, default="pro")
    reason = Column(String(255), nullable=False)
    comment = Column(Text, nullable=True)
    created_at = Column(DateTime, nullable=False, default=utc_now_naive)


class EmailOtp(Base):
    """Códigos OTP de 6 dígitos (almacenados como hash SHA-256 con salt) para verificación y recuperación."""

    __tablename__ = "email_otps"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()), index=True)
    email = Column(String(255), nullable=False, index=True)
    purpose = Column(String(32), nullable=False, index=True)  # 'verify_email' | 'reset_password'
    code_hash = Column(String(255), nullable=False)
    attempts = Column(Integer, nullable=False, default=0)
    expires_at = Column(DateTime, nullable=False, index=True)
    used_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False, default=utc_now_naive)

    __table_args__ = (
        Index("ix_email_otps_email_purpose_created", "email", "purpose", "created_at"),
    )


class UserDevice(Base):
    """Dispositivos registrados por usuario para recibir notificaciones push FCM."""

    __tablename__ = "user_devices"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()), index=True)
    user_id = Column(
        String(36),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    fcm_token = Column(String(512), unique=True, nullable=False, index=True)
    platform = Column(String(32), nullable=False, default="android")
    notifications_enabled = Column(Boolean, nullable=False, default=True)
    updated_at = Column(
        DateTime,
        nullable=False,
        default=utc_now_naive,
        onupdate=utc_now_naive,
    )

    user = relationship("User", back_populates="devices")


class UserFavorite(Base):
    """Favoritos sincronizados por usuario con precio base para alertas de bajada."""

    __tablename__ = "user_favorites"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()), index=True)
    user_id = Column(
        String(36),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    product_id = Column(String(80), nullable=False, index=True)
    baseline_price = Column(Float, nullable=True)
    last_notified_price = Column(Float, nullable=True)
    last_product_name = Column(String(300), nullable=True)
    last_image_url = Column(Text, nullable=True)
    last_price = Column(Float, nullable=True)
    updated_at = Column(
        DateTime,
        nullable=False,
        default=utc_now_naive,
        onupdate=utc_now_naive,
    )

    __table_args__ = (
        UniqueConstraint("user_id", "product_id", name="uq_user_favorites_user_product"),
    )

    user = relationship("User", back_populates="favorites")


UserFavoriteEntity = UserFavorite


class UserSoldOutAlertEntity(Base):
    """Alertas temporales multi-dispositivo para favoritos retirados por falta de stock."""

    __tablename__ = "user_sold_out_alerts"

    id = Column(String(64), primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id = Column(
        String(128),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    product_id = Column(String(128), nullable=False, index=True)
    product_name = Column(String(300), nullable=False)
    image_url = Column(Text, nullable=True)
    last_price = Column(Float, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)
    bell_expires_at = Column(DateTime(timezone=True), nullable=False)
    popup_expires_at = Column(DateTime(timezone=True), nullable=False, index=True)
    popup_seen = Column(Boolean, nullable=False, default=False)
    bell_dismissed = Column(Boolean, nullable=False, default=False)

    __table_args__ = (
        Index("ix_user_sold_out_alerts_user_product", "user_id", "product_id"),
        Index("ix_user_sold_out_alerts_user_popup_expires", "user_id", "popup_expires_at"),
    )

    user = relationship("User", back_populates="sold_out_alerts")


UserSoldOutAlert = UserSoldOutAlertEntity
