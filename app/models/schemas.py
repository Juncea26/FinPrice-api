"""
Esquemas Pydantic v2 en camelCase estricto alineados con el dominio móvil
y esquemas de retrocompatibilidad para /products.
"""
import re
from typing import Any, Dict, List, Literal, Optional
import uuid
from pydantic import BaseModel, ConfigDict, Field, computed_field, field_validator, model_validator
from pydantic.alias_generators import to_camel


class CamelModel(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        from_attributes=True,
    )


class StoreSchema(CamelModel):
    id: str = Field(..., description="Identificador único del retailer (efe, falabella, ripley, etc.)")
    name: str = Field(..., description="Nombre comercial oficial de la tienda")
    code: str = Field(..., description="Código en mayúsculas (EFE, FALABELLA, etc.)")
    is_enabled: bool = Field(default=True, description="Indica si la tienda está activa en el sistema")
    circuit_status: Optional[str] = Field(default="CLOSED", description="Estado del Circuit Breaker")


class StorePriceSchema(CamelModel):
    store_id: str = Field(..., description="ID del retailer peruano")
    store_name: str = Field(..., description="Nombre de la tienda")
    price: float = Field(..., gt=0, description="Precio real en Soles (PEN)")
    original_price: Optional[float] = Field(default=None, description="Precio de lista real si existe")
    offer_url: str = Field(..., description="URL real verificada de la oferta")
    product_url: Optional[str] = Field(default=None, description="Enlace directo real del producto en la tienda")
    url: Optional[str] = Field(default=None, description="Alias directo de la URL de la oferta")
    is_best_price: bool = Field(default=False, description="True si es la oferta con menor precio actual")

    @field_validator("price", "original_price", mode="before")
    @classmethod
    def round_prices(cls, v: Optional[float]) -> Optional[float]:
        if v is not None:
            return round(float(v), 2)
        return v

    @field_validator("offer_url")
    @classmethod
    def validate_https(cls, v: str) -> str:
        if not v.startswith("https://"):
            raise ValueError("La URL debe iniciar con https://")
        return v

    def model_post_init(self, __context: Any) -> None:
        if not self.product_url:
            self.product_url = self.offer_url
        if not self.url:
            self.url = self.offer_url

    @computed_field(alias="product_url")
    @property
    def product_url_snake(self) -> str:
        return self.product_url or self.offer_url


class PricePointSchema(CamelModel):
    day_offset: int = Field(..., description="Día relativo (0 = Hoy, -1, -2...)")
    date_label: str = Field(..., description="Etiqueta en español (ej. '02 Nov', '03 Nov', '04 Nov', '05 Nov')")
    price: float = Field(..., gt=0, description="Precio real observado en Soles (PEN)")
    recorded_date: Optional[str] = Field(default=None, description="Fecha calendario ISO (ej. '2026-11-05')")

    @field_validator("price", mode="before")
    @classmethod
    def round_point(cls, v: float) -> float:
        return round(float(v), 2)


class ProductSchema(CamelModel):
    id: str = Field(..., description="ID del producto (ej. 'prod_samsung_s25_ultra')")
    title: str = Field(..., description="Nombre oficial del producto")
    category: str = Field(..., description="Categoría (Smartphones, Laptops, Tablets, TVs)")
    brand: str = Field(default="", description="Marca oficial normalizada (Samsung, Apple, Xiaomi, etc.)")
    best_price: float = Field(..., gt=0, description="Menor precio real encontrado en Soles (PEN)")
    original_price: float = Field(..., gt=0, description="Precio de lista o tachado real")
    best_store_name: str = Field(..., description="Tienda que ofrece el mejor precio actual")
    best_store_url: str = Field(default="", description="Enlace directo a la tienda con el mejor precio")
    product_url: str = Field(default="", description="Enlace directo de la oferta ganadora")
    previous_best_price: Optional[float] = Field(default=None, description="Mejor precio del día anterior o previo")
    price_drop_amount: float = Field(default=0.0, ge=0.0, description="Monto de bajada de precio en Soles")
    days_tracked: int = Field(default=1, ge=1, description="Número real de días acumulados en price_history")
    discount_percentage: int = Field(default=0, ge=0, le=100, description="Porcentaje de descuento calculado")
    available_stores_count: int = Field(default=0, ge=0, description="Cantidad de tiendas reales donde sí existe el producto")
    image_url: str = Field(..., description="URL oficial de la imagen del producto")
    description: str = Field(..., description="Descripción detallada del producto")
    features: List[str] = Field(default_factory=list, description="Lista de características destacadas")
    is_favorite: bool = Field(default=False, description="Flag de favorito")
    store_prices: List[StorePriceSchema] = Field(
        default_factory=list,
        description="Ofertas reales ordenadas de menor a mayor precio (solo tiendas donde existe)",
    )
    historical_min_price: Optional[float] = Field(default=None, description="Mínimo precio real observado en BD")
    tech_specs: Dict[str, str] = Field(default_factory=dict, description="Especificaciones técnicas normalizadas")
    is_historical_min: bool = Field(default=False, description="True si bestPrice es menor o igual al mínimo histórico")
    price_history_30_days: List[PricePointSchema] = Field(
        default_factory=list, description="Historial de precios reales acumulado en BD"
    )

    @field_validator("best_price", "original_price", "historical_min_price", "previous_best_price", "price_drop_amount", mode="before")
    @classmethod
    def round_product_prices(cls, v: Optional[float]) -> Optional[float]:
        if v is not None:
            return round(float(v), 2)
        return v

    def model_post_init(self, __context: Any) -> None:
        if not self.best_store_url and self.store_prices:
            self.best_store_url = self.store_prices[0].offer_url
        if not self.product_url:
            self.product_url = self.best_store_url

    @computed_field(alias="best_store_url")
    @property
    def best_store_url_snake(self) -> str:
        return self.best_store_url

    @computed_field(alias="product_url")
    @property
    def product_url_snake(self) -> str:
        return self.product_url or self.best_store_url

    @computed_field(alias="previous_best_price")
    @property
    def previous_best_price_snake(self) -> Optional[float]:
        return self.previous_best_price

    @computed_field(alias="price_drop_amount")
    @property
    def price_drop_amount_snake(self) -> float:
        return self.price_drop_amount

    @computed_field(alias="best_store_name")
    @property
    def best_store_name_snake(self) -> str:
        return self.best_store_name

    @computed_field(alias="days_tracked")
    @property
    def days_tracked_snake(self) -> int:
        return self.days_tracked

    @computed_field(alias="offers")
    @property
    def offers_alias(self) -> List[StorePriceSchema]:
        return self.store_prices

    @computed_field(alias="price_history")
    @property
    def price_history_alias(self) -> List[PricePointSchema]:
        return self.price_history_30_days


class PriceDropNotificationSchema(CamelModel):
    product_id: str = Field(..., description="ID del producto")
    product_title: str = Field(..., description="Título oficial del producto")
    old_price: float = Field(..., description="Precio anterior o de referencia")
    new_price: float = Field(..., description="Nuevo mejor precio actual")
    drop_amount: float = Field(..., description="Monto ahorrado por la bajada de precio")
    store_name: str = Field(..., description="Tienda oficial donde bajó de precio")
    product_url: str = Field(..., description="Enlace directo a la oferta en la tienda más barata")
    image_url: str = Field(..., description="Imagen oficial del producto")
    timestamp: str = Field(..., description="Fecha y hora de detección ISO-8601")

    @computed_field(alias="product_id")
    @property
    def product_id_snake(self) -> str:
        return self.product_id

    @computed_field(alias="product_title")
    @property
    def product_title_snake(self) -> str:
        return self.product_title

    @computed_field(alias="old_price")
    @property
    def old_price_snake(self) -> float:
        return self.old_price

    @computed_field(alias="new_price")
    @property
    def new_price_snake(self) -> float:
        return self.new_price

    @computed_field(alias="drop_amount")
    @property
    def drop_amount_snake(self) -> float:
        return self.drop_amount

    @computed_field(alias="store_name")
    @property
    def store_name_snake(self) -> str:
        return self.store_name

    @computed_field(alias="product_url")
    @property
    def product_url_snake(self) -> str:
        return self.product_url

    @computed_field(alias="image_url")
    @property
    def image_url_snake(self) -> str:
        return self.image_url


_SCHEMA_CONTROL_CHAR_PATTERN = re.compile(r"[\x00-\x1f\x7f]")
_HTML_TAG_PATTERN = re.compile(r"<[^>]+>")
MAX_COMMUNITY_PHOTO_URI_LENGTH: int = 358_400  # 350 KiB
MAX_COMMUNITY_PHOTO_HTTP_URL_LENGTH: int = 4096
_PHOTO_DATA_URI_PATTERN = re.compile(
    r"^(?i:data:image/(?:jpeg|jpg|png|webp);base64,)[A-Za-z0-9+/]+={0,2}$"
)


def sanitize_community_photo_uri(value: Any) -> str:
    """Valida photo_uri aceptando vacío, URLs http(s):// o Data URI de imagen base64 hasta ~350 KB."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("El campo 'photoUri' debe ser una cadena de texto.")
    cleaned = value.strip()
    if not cleaned:
        return ""
    if len(cleaned) > MAX_COMMUNITY_PHOTO_URI_LENGTH:
        raise ValueError(
            f"El campo 'photoUri' excede la longitud máxima permitida de {MAX_COMMUNITY_PHOTO_URI_LENGTH} caracteres."
        )
    if _SCHEMA_CONTROL_CHAR_PATTERN.search(cleaned):
        raise ValueError("El campo 'photoUri' contiene caracteres de control no permitidos.")

    lowered = cleaned.lower()
    if lowered.startswith(("https://", "http://")):
        if len(cleaned) > MAX_COMMUNITY_PHOTO_HTTP_URL_LENGTH:
            raise ValueError(
                f"La URL de 'photoUri' excede la longitud máxima permitida de {MAX_COMMUNITY_PHOTO_HTTP_URL_LENGTH} caracteres."
            )
        if any(ch.isspace() for ch in cleaned) or "<" in cleaned or ">" in cleaned:
            raise ValueError("La URL de 'photoUri' contiene caracteres inválidos.")
        host_part = (
            cleaned.split("://", 1)[1].split("/", 1)[0].split("?", 1)[0].split("#", 1)[0].strip()
        )
        if not host_part:
            raise ValueError("La URL de 'photoUri' no contiene un host válido.")
        return cleaned

    if lowered.startswith("data:"):
        if not _PHOTO_DATA_URI_PATTERN.match(cleaned):
            raise ValueError(
                "El Data URI de 'photoUri' debe tener formato data:image/(jpeg|jpg|png|webp);base64,<datos>."
            )
        return cleaned

    raise ValueError(
        "El campo 'photoUri' debe ser una URL http(s):// válida o un Data URI data:image/(jpeg|jpg|png|webp);base64,..."
    )


def sanitize_free_category(value: Any, max_length: int = 80) -> Optional[str]:
    """Sanitiza una categoría libre (trim, sin control chars ni HTML tags, <= max_length) sin lista cerrada."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("La categoría debe ser una cadena de texto.")
    cleaned = value.strip()
    if not cleaned:
        return None
    if _SCHEMA_CONTROL_CHAR_PATTERN.search(cleaned):
        raise ValueError("La categoría contiene caracteres de control no permitidos.")
    cleaned = _HTML_TAG_PATTERN.sub("", cleaned).strip()
    if not cleaned:
        return None
    if len(cleaned) > max_length:
        raise ValueError(f"La categoría excede la longitud máxima permitida de {max_length} caracteres.")
    return cleaned


def sanitize_community_product_id(value: Any, max_length: int = 80) -> str:
    """Sanitiza product_id permitiendo IDs de catálogo o prefijos genéricos 'cat_*'."""
    if not isinstance(value, str):
        raise ValueError("El identificador 'productId' debe ser una cadena de texto.")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("El identificador 'productId' no puede estar vacío.")
    if len(cleaned) > max_length:
        raise ValueError(f"El identificador 'productId' excede {max_length} caracteres.")
    if _SCHEMA_CONTROL_CHAR_PATTERN.search(cleaned) or _HTML_TAG_PATTERN.search(cleaned):
        raise ValueError("El identificador 'productId' contiene caracteres no permitidos.")
    return cleaned


class CommunityPhysicalOfferSchema(CamelModel):
    id: str = Field(..., description="UUID único de la oferta comunitaria")
    product_id: str = Field(..., description="ID del producto asociado")
    product_name: str = Field(..., description="Nombre del producto")
    category: Optional[str] = Field(default=None, description="Categoría libre de la oferta comunitaria")
    physical_store_name: str = Field(..., description="Nombre de la tienda física (ej. 'Falabella Mall Aventura')")
    department: str = Field(..., description="Departamento peruano (ej. Lambayeque, Lima)")
    province: str = Field(..., description="Provincia")
    district: str = Field(..., description="Distrito")
    price_found: float = Field(..., gt=0, description="Precio encontrado en vitrina en PEN")
    photo_uri: str = Field(default="", description="Foto de prueba o comprobante")
    comment: str = Field(default="", description="Comentarios o condiciones de la oferta")
    timestamp_millis: int = Field(..., description="Marca de tiempo en milisegundos")
    formatted_date: str = Field(..., description="Fecha formateada (ej. '22 Oct 2026, 10:30')")
    author_name: str = Field(default="Usuario FinPrice", description="Nombre del autor")
    author_user_id: Optional[str] = Field(
        default=None,
        description="ID del usuario autenticado autor de la publicación",
    )


class CommunityOfferCreateSchema(CamelModel):
    product_id: str = Field(
        ...,
        min_length=1,
        max_length=80,
        description="ID de producto del catálogo o prefijo genérico de categoría 'cat_*'",
    )
    product_name: Optional[str] = Field(default=None, max_length=255)
    category: Optional[str] = Field(
        default=None,
        max_length=80,
        description="Categoría libre sanitizada sin lista cerrada",
    )
    physical_store_name: str = Field(..., min_length=2, max_length=120)
    department: str = Field(..., description="Departamento del Perú")
    province: str = Field(..., min_length=2, max_length=100)
    district: str = Field(..., min_length=2, max_length=100)
    price_found: float = Field(..., gt=0)
    photo_uri: Optional[str] = ""
    comment: Optional[str] = ""
    author_name: Optional[str] = None

    @field_validator("category", mode="before")
    @classmethod
    def validate_category(cls, v: Any) -> Optional[str]:
        return sanitize_free_category(v, max_length=80)

    @field_validator("product_id", mode="before")
    @classmethod
    def validate_product_id(cls, v: Any) -> str:
        return sanitize_community_product_id(v, max_length=80)

    @field_validator("photo_uri", mode="before")
    @classmethod
    def validate_photo_uri(cls, v: Any) -> str:
        return sanitize_community_photo_uri(v)


class CommunityOfferUpdateSchema(CamelModel):
    product_id: Optional[str] = Field(default=None, min_length=1, max_length=80)
    product_name: Optional[str] = Field(default=None, max_length=255)
    category: Optional[str] = Field(default=None, max_length=80)
    physical_store_name: Optional[str] = Field(default=None, min_length=2, max_length=120)
    department: Optional[str] = Field(default=None, max_length=100)
    province: Optional[str] = Field(default=None, min_length=2, max_length=100)
    district: Optional[str] = Field(default=None, min_length=2, max_length=100)
    price_found: Optional[float] = Field(default=None, gt=0)
    photo_uri: Optional[str] = None
    comment: Optional[str] = None
    author_name: Optional[str] = None

    @field_validator("category", mode="before")
    @classmethod
    def validate_category(cls, v: Any) -> Optional[str]:
        return sanitize_free_category(v, max_length=80)

    @field_validator("product_id", mode="before")
    @classmethod
    def validate_product_id(cls, v: Any) -> Optional[str]:
        if v is None:
            return None
        return sanitize_community_product_id(v, max_length=80)

    @field_validator("photo_uri", mode="before")
    @classmethod
    def validate_photo_uri(cls, v: Any) -> Optional[str]:
        if v is None:
            return None
        return sanitize_community_photo_uri(v)


# ==============================================================================
# RETROCOMPATIBILIDAD (GET /products)
# ==============================================================================

class StoreOffer(BaseModel):
    store_id: Optional[str] = None
    store_name: str
    price: float
    currency: str = "PEN"
    product_url: str


class ProductResponse(BaseModel):
    id: int
    name: str
    category: str
    lowest_price: float
    best_store: str
    offers: List[StoreOffer]


# ==============================================================================
# RESPUESTAS DEL SISTEMA Y DIAGNÓSTICO
# ==============================================================================

class HealthResponse(CamelModel):
    status: str
    version: str
    database: str
    total_products: int
    total_stores: int
    active_stores: int
    last_sync_timestamp: Optional[str]
    next_scheduled_update: Optional[str] = Field(default="00:59 America/Lima")
    stores_status: Dict[str, Any]
    uptime_seconds: float

    @computed_field(alias="next_scheduled_update")
    def next_scheduled_update_exact(self) -> str:
        return self.next_scheduled_update or "00:59 America/Lima"


class SyncResponse(CamelModel):
    status: str
    message: str
    triggered_at: str


class DynamicFiltersSchema(BaseModel):
    """Esquema de facetas dinámicas generadas desde los productos activos en base de datos."""

    categories: List[str] = Field(default_factory=list)
    brands_by_category: Dict[str, List[str]] = Field(default_factory=dict)
    specs_by_category: Dict[str, Dict[str, List[str]]] = Field(default_factory=dict)
    brandsByCategory: Optional[Dict[str, List[str]]] = None
    specsByCategory: Optional[Dict[str, Dict[str, List[str]]]] = None


# ==============================================================================
# PUBLICACIONES DE LA COMUNIDAD (GET, POST, PUT)
# ==============================================================================

class CommunityPostSchema(CamelModel):
    id: str = Field(..., description="ID único de la publicación comunitaria")
    product_id: Optional[str] = Field(default=None, description="ID del producto asociado")
    title: str = Field(..., description="Título de la publicación")
    content: Optional[str] = Field(default="", description="Detalle del post")
    product_name: Optional[str] = Field(default="", description="Nombre del producto")
    physical_store_name: Optional[str] = Field(default="", description="Nombre de la tienda física")
    price: Optional[float] = Field(default=None, description="Precio observado en vitrina en PEN")
    department: Optional[str] = Field(default="", description="Departamento peruano")
    province: Optional[str] = Field(default="", description="Provincia")
    district: Optional[str] = Field(default="", description="Distrito")
    photo_uri: Optional[str] = Field(default="", description="Foto o comprobante")
    author_name: str = Field(default="Usuario FinPrice", description="Nombre del autor")
    likes_count: int = Field(default=0, description="Cantidad de likes")
    status: str = Field(default="active", description="Estado de la publicación")
    formatted_date: Optional[str] = Field(default="", description="Fecha legible")
    timestamp_millis: Optional[int] = Field(default=None, description="Marca de tiempo en milisegundos")
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


class CommunityPostCreateSchema(CamelModel):
    title: str = Field(..., min_length=2, max_length=255)
    content: Optional[str] = Field(default="", max_length=2000)
    product_id: Optional[str] = None
    product_name: Optional[str] = None
    physical_store_name: Optional[str] = None
    price: Optional[float] = Field(default=None, gt=0)
    department: Optional[str] = None
    province: Optional[str] = None
    district: Optional[str] = None
    photo_uri: Optional[str] = ""
    author_name: Optional[str] = "Usuario FinPrice"


class CommunityPostUpdateSchema(CamelModel):
    title: Optional[str] = Field(default=None, min_length=2, max_length=255)
    content: Optional[str] = Field(default=None, max_length=2000)
    product_name: Optional[str] = None
    physical_store_name: Optional[str] = None
    price: Optional[float] = Field(default=None, gt=0)
    department: Optional[str] = None
    province: Optional[str] = None
    district: Optional[str] = None
    photo_uri: Optional[str] = None
    author_name: Optional[str] = None
    status: Optional[str] = None


# ==============================================================================
# LIBRO DE RECLAMACIONES Y CANCELACIONES
# ==============================================================================

class ComplaintCreateSchema(CamelModel):
    full_name: str = Field(..., min_length=3, max_length=150)
    document_type: str = Field(default="DNI", max_length=20)
    document_number: str = Field(..., min_length=5, max_length=30)
    email: str = Field(..., max_length=120)
    phone: str = Field(..., min_length=6, max_length=30)
    address: Optional[str] = Field(default="", max_length=255)
    department: Optional[str] = Field(default="", max_length=100)
    province: Optional[str] = Field(default="", max_length=100)
    district: Optional[str] = Field(default="", max_length=100)
    is_minor: bool = False
    guardian_name: Optional[str] = Field(default="", max_length=150)
    complaint_type: str = Field(default="Reclamo", description="'Reclamo', 'Queja', 'Sugerencia' o 'Cancelación de suscripción'")
    contracted_good: str = Field(default="Servicio", description="'Producto' o 'Servicio'")
    claimed_amount: Optional[float] = None
    description: str = Field(..., min_length=10, description="Detalle del reclamo o sugerencia")
    consumer_request: Optional[str] = Field(default="", description="Pedido concreto del consumidor")


class ComplaintSchema(CamelModel):
    id: int
    claim_number: str
    full_name: str
    document_type: str
    document_number: str
    email: str
    phone: str
    address: Optional[str] = ""
    department: Optional[str] = ""
    province: Optional[str] = ""
    district: Optional[str] = ""
    is_minor: bool = False
    guardian_name: Optional[str] = ""
    complaint_type: str
    contracted_good: str
    claimed_amount: Optional[float] = None
    description: str
    consumer_request: Optional[str] = ""
    status: str
    response_detail: Optional[str] = ""
    created_at: Optional[str] = None


class CancellationSuggestionCreateSchema(CamelModel):
    email: str = Field(..., max_length=120)
    reason: str = Field(..., min_length=3, max_length=255)
    feedback: Optional[str] = Field(default="", max_length=2000)


class CancellationSuggestionSchema(CamelModel):
    id: int
    email: str
    reason: str
    feedback: Optional[str] = ""
    created_at: Optional[str] = None


class CategoryCountSchema(BaseModel):
    name: str
    count: int


class CategoriesResponseSchema(BaseModel):
    total_products: int
    categories: List[CategoryCountSchema]


# ==============================================================================
# AUTENTICACIÓN, PREFERENCIAS Y SUSCRIPCIONES (SNAKE_CASE ESTRICTO)
# ==============================================================================

_EMAIL_PATTERN = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")


def _normalize_valid_email(value: str) -> str:
    cleaned = value.strip().lower()
    if not _EMAIL_PATTERN.match(cleaned):
        raise ValueError("Formato de correo electrónico inválido.")
    return cleaned


def _normalize_otp_code(value: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("El código de verificación es requerido.")
    return cleaned


class SavedCardSchema(BaseModel):
    brand: str
    last4: str
    exp_month: Optional[int] = None
    exp_year: Optional[int] = None
    holder: Optional[str] = None


class UserProfileSchema(BaseModel):
    id: str
    email: str
    full_name: str
    avatar_url: Optional[str] = None
    preferred_categories: List[str] = Field(default_factory=list)
    is_active: bool = True
    email_verified: bool = True
    created_at: Optional[str] = None
    plan: str = "free"
    subscription_status: str = "none"
    subscription_expires_at: Optional[str] = None
    has_active_pro: bool = False
    auto_renew: bool = False
    provider: str = "none"
    saved_card: Optional[SavedCardSchema] = None


class AuthTokenResponseSchema(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserProfileSchema


class RegisterResponseSchema(BaseModel):
    access_token: Optional[str] = None
    token_type: str = "bearer"
    user: UserProfileSchema
    requires_email_verification: bool = False
    email: Optional[str] = None
    message: Optional[str] = None


class RegisterRequestSchema(BaseModel):
    full_name: str = Field(..., min_length=2, max_length=150)
    email: str = Field(..., max_length=255)
    password: str = Field(..., min_length=8, max_length=128)
    preferred_categories: Optional[List[str]] = None

    @field_validator("full_name")
    @classmethod
    def validate_full_name(cls, v: str) -> str:
        cleaned = v.strip()
        if len(cleaned) < 2:
            raise ValueError("El nombre completo debe tener al menos 2 caracteres.")
        return cleaned

    @field_validator("email")
    @classmethod
    def validate_email(cls, v: str) -> str:
        return _normalize_valid_email(v)


class LoginRequestSchema(BaseModel):
    email: str = Field(..., max_length=255)
    password: str = Field(..., min_length=1, max_length=128)

    @field_validator("email")
    @classmethod
    def normalize_email(cls, v: str) -> str:
        return _normalize_valid_email(v)


class VerifyEmailRequestSchema(BaseModel):
    email: str = Field(..., max_length=255)
    code: str = Field(..., min_length=1, max_length=16)

    @field_validator("email")
    @classmethod
    def validate_email(cls, v: str) -> str:
        return _normalize_valid_email(v)

    @field_validator("code")
    @classmethod
    def validate_code(cls, v: str) -> str:
        return _normalize_otp_code(v)


class ResendVerificationRequestSchema(BaseModel):
    email: str = Field(..., max_length=255)

    @field_validator("email")
    @classmethod
    def validate_email(cls, v: str) -> str:
        return _normalize_valid_email(v)


class ForgotPasswordRequestSchema(BaseModel):
    email: str = Field(..., max_length=255)

    @field_validator("email")
    @classmethod
    def validate_email(cls, v: str) -> str:
        return _normalize_valid_email(v)


class ResetPasswordRequestSchema(BaseModel):
    email: str = Field(..., max_length=255)
    code: str = Field(..., min_length=1, max_length=16)
    new_password: str = Field(..., min_length=8, max_length=128)

    @field_validator("email")
    @classmethod
    def validate_email(cls, v: str) -> str:
        return _normalize_valid_email(v)

    @field_validator("code")
    @classmethod
    def validate_code(cls, v: str) -> str:
        return _normalize_otp_code(v)


class MessageResponseSchema(BaseModel):
    message: str


class GoogleAuthRequestSchema(BaseModel):
    id_token: str = Field(..., min_length=10, max_length=8192)
    preferred_categories: Optional[List[str]] = None


class UpdatePreferencesRequestSchema(BaseModel):
    preferred_categories: Optional[List[str]] = None
    full_name: Optional[str] = Field(default=None, max_length=150)

    @field_validator("full_name")
    @classmethod
    def validate_optional_full_name(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        cleaned = v.strip()
        if len(cleaned) < 2:
            raise ValueError("El nombre completo debe tener al menos 2 caracteres.")
        return cleaned


class DeleteAccountRequestSchema(BaseModel):
    confirm_active_subscription: bool = False


class DeleteAccountResponseSchema(BaseModel):
    deleted: bool = True
    message: str


class CancelSubscriptionRequestSchema(BaseModel):
    reason: str = Field(..., min_length=2, max_length=255)
    comment: Optional[str] = Field(default=None, max_length=2000)

    @field_validator("reason")
    @classmethod
    def validate_reason(cls, v: str) -> str:
        cleaned = v.strip()
        if len(cleaned) < 2:
            raise ValueError("Debes indicar un motivo de cancelación válido.")
        return cleaned


class CancelSubscriptionResponseSchema(BaseModel):
    status: str
    plan: str
    provider: str
    auto_renew: bool
    expires_at: Optional[str] = None
    subscription_status: str
    subscription_expires_at: Optional[str] = None
    has_active_pro: bool = False
    feedback_id: Optional[str] = None
    already_cancelled: bool = False
    saved_card: Optional[SavedCardSchema] = None
    message: str


# ==============================================================================
# NOTIFICACIONES PUSH FCM Y FAVORITOS SINCRONIZADOS (SNAKE_CASE ESTRICTO)
# ==============================================================================


class FcmTokenRegisterRequestSchema(BaseModel):
    fcm_token: str = Field(..., min_length=1, max_length=512)
    notifications_enabled: bool = True
    platform: str = Field(default="android", max_length=32)


class FcmTokenResponseSchema(BaseModel):
    status: str = "ok"
    fcm_token: str
    platform: str
    notifications_enabled: bool
    updated_at: str


class FcmTokenDeleteRequestSchema(BaseModel):
    fcm_token: Optional[str] = Field(default=None, max_length=512)


class FcmTokenDeleteResponseSchema(BaseModel):
    deleted: bool
    message: str


class UserFavoriteItemSchema(BaseModel):
    product_id: str
    baseline_price: Optional[float] = None
    last_notified_price: Optional[float] = None
    updated_at: Optional[str] = None


class UserFavoritesResponseSchema(BaseModel):
    product_ids: List[str] = Field(default_factory=list)
    favorites: List[UserFavoriteItemSchema] = Field(default_factory=list)
    count: int = 0


class SyncFavoritesRequestSchema(BaseModel):
    product_ids: List[str] = Field(default_factory=list, max_length=200)


class FcmTestResponseSchema(BaseModel):
    sent: bool
    fcm_configured: bool
    targeted_devices: int
    sent_count: int
    failed_count: int
    unregistered_removed: int
    message: str


class SoldOutAlertItemSchema(CamelModel):
    id: str
    product_id: str
    product_name: str
    image_url: Optional[str] = None
    last_price: Optional[float] = None
    created_at: str
    bell_expires_at: str
    popup_expires_at: str
    popup_seen: bool = False
    bell_dismissed: bool = False
    show_in_bell: bool = False
    show_in_popup: bool = False


class SoldOutAlertsResponseSchema(CamelModel):
    alerts: List[SoldOutAlertItemSchema] = Field(default_factory=list)


class MarkSoldOutAlertsSeenRequestSchema(CamelModel):
    alert_ids: Optional[List[str]] = Field(default=None, max_length=200)


class MarkSoldOutAlertsSeenResponseSchema(CamelModel):
    updated: int = 0


class SoldOutAlertsDismissResponseSchema(CamelModel):
    dismissed: int = 0
    purged: int = 0
    deleted: bool = False


# ==============================================================================
# PAGOS PLAN PRO - MERCADO PAGO CHECKOUT API (PCI-SAFE, SNAKE_CASE ESTRICTO)
# ==============================================================================

_PCI_FORBIDDEN_FIELDS = frozenset(
    {
        "card_number",
        "cardnumber",
        "pan",
        "cvv",
        "cvc",
        "security_code",
        "securitycode",
        "expiration_month",
        "expiration_year",
        "exp_month",
        "exp_year",
        "expiry",
        "otp",
        "yape_otp",
        "otp_code",
    }
)
_CLIENT_AMOUNT_FORBIDDEN_FIELDS = frozenset(
    {
        "amount",
        "total_amount",
        "price",
        "plan_pro_price",
        "amount_pen",
    }
)
_PAYMENT_METHOD_ID_PATTERN = re.compile(r"^[a-z0-9_]{2,32}$")
_DOC_TYPE_PATTERN = re.compile(r"^[A-Z0-9_]{2,20}$")


class PaymentConfigResponseSchema(BaseModel):
    provider: str = "mercadopago"
    public_key: str = ""
    plan_pro_price: float = 10.0
    currency: str = "PEN"
    duration_days: int = 30
    configured: bool = False
    is_sandbox: bool = False
    subscription_status: str = "none"
    auto_renew: bool = False
    saved_card: Optional[SavedCardSchema] = None


class PaymentCheckoutRequestSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token: str = Field(..., min_length=8, max_length=256)
    payment_method: Literal["card", "yape"]
    payment_method_id: Optional[str] = Field(default=None, max_length=32)
    payment_type_id: Optional[Literal["credit_card", "debit_card", "prepaid_card"]] = None
    installments: int = Field(default=1, ge=1, le=12)
    payer_doc_type: Optional[str] = Field(default="DNI", max_length=20)
    payer_doc_number: Optional[str] = Field(default=None, max_length=30)
    card_last4: Optional[str] = Field(default=None, max_length=4)
    card_exp_month: Optional[int] = Field(default=None, ge=1, le=12)
    card_exp_year: Optional[int] = Field(default=None, ge=2024, le=2099)
    card_holder: Optional[str] = Field(default=None, max_length=150)
    idempotency_key: str = Field(..., min_length=8, max_length=128)

    @model_validator(mode="before")
    @classmethod
    def reject_pci_sensitive_and_amount_fields(cls, data: Any) -> Any:
        if isinstance(data, dict):
            normalized_keys = {str(k).strip().lower() for k in data.keys()}
            if normalized_keys & _PCI_FORBIDDEN_FIELDS:
                raise ValueError(
                    "Por seguridad PCI-DSS, no envíes datos de tarjeta, CVV ni OTP al servidor; "
                    "utiliza únicamente el token de un solo uso."
                )
            if normalized_keys & _CLIENT_AMOUNT_FORBIDDEN_FIELDS:
                raise ValueError(
                    "El monto del Plan Pro se fija en el servidor y no puede enviarse desde el cliente."
                )
        return data

    @field_validator("token")
    @classmethod
    def validate_single_use_token(cls, v: str) -> str:
        cleaned = (v or "").strip()
        if len(cleaned) < 8 or len(cleaned) > 256:
            raise ValueError("El token de pago de un solo uso tiene una longitud inválida.")
        if any(ch.isspace() for ch in cleaned) or _SCHEMA_CONTROL_CHAR_PATTERN.search(cleaned):
            raise ValueError("El token de pago contiene caracteres inválidos.")
        digits_only = re.sub(r"[\s\-]", "", cleaned)
        if digits_only.isdigit() and 13 <= len(digits_only) <= 19:
            raise ValueError(
                "El campo 'token' no puede contener un número de tarjeta sin tokenizar."
            )
        return cleaned

    @field_validator("payment_method_id")
    @classmethod
    def validate_payment_method_id(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        cleaned = v.strip().lower()
        if not cleaned:
            return None
        if not _PAYMENT_METHOD_ID_PATTERN.match(cleaned):
            raise ValueError("El identificador 'payment_method_id' es inválido.")
        return cleaned

    @field_validator("payer_doc_type")
    @classmethod
    def validate_payer_doc_type(cls, v: Optional[str]) -> str:
        if v is None or not v.strip():
            return "DNI"
        cleaned = v.strip().upper()
        if not _DOC_TYPE_PATTERN.match(cleaned):
            raise ValueError("El tipo de documento del pagador es inválido.")
        return cleaned

    @field_validator("payer_doc_number")
    @classmethod
    def validate_payer_doc_number_chars(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        cleaned = v.strip()
        if not cleaned:
            return None
        if _SCHEMA_CONTROL_CHAR_PATTERN.search(cleaned):
            raise ValueError("El número de documento del pagador contiene caracteres inválidos.")
        return cleaned

    @field_validator("card_last4", mode="before")
    @classmethod
    def validate_card_last4(cls, v: Any) -> Optional[str]:
        if v is None:
            return None
        cleaned = str(v).strip()
        if not cleaned:
            return None
        if not re.match(r"^\d{4}$", cleaned):
            raise ValueError("El campo 'card_last4' debe contener exactamente 4 dígitos.")
        return cleaned

    @field_validator("card_exp_month", mode="before")
    @classmethod
    def validate_card_exp_month(cls, v: Any) -> Optional[int]:
        if v is None:
            return None
        if isinstance(v, bool):
            raise ValueError("El mes de vencimiento es inválido.")
        if isinstance(v, str):
            cleaned = v.strip()
            if not cleaned:
                return None
            return int(cleaned)
        return v

    @field_validator("card_exp_year", mode="before")
    @classmethod
    def validate_card_exp_year(cls, v: Any) -> Optional[int]:
        if v is None:
            return None
        if isinstance(v, bool):
            raise ValueError("El año de vencimiento es inválido.")
        if isinstance(v, str):
            cleaned = v.strip()
            if not cleaned:
                return None
            yr = int(cleaned)
        else:
            yr = int(v)
        if 24 <= yr <= 99:
            yr += 2000
        return yr

    @field_validator("card_holder")
    @classmethod
    def validate_card_holder(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        cleaned = v.strip()
        if not cleaned:
            return None
        if _SCHEMA_CONTROL_CHAR_PATTERN.search(cleaned):
            raise ValueError("El nombre del titular contiene caracteres de control no permitidos.")
        cleaned = re.sub(r"<[^>]+>", "", cleaned).strip()
        if not cleaned:
            return None
        digits_only = re.sub(r"[\s\-]", "", cleaned)
        if re.search(r"\d{13,19}", digits_only):
            raise ValueError(
                "Por seguridad PCI-DSS, el campo 'card_holder' no puede contener un número de tarjeta."
            )
        return cleaned

    @field_validator("idempotency_key")
    @classmethod
    def validate_idempotency_uuid(cls, v: str) -> str:
        cleaned = (v or "").strip()
        try:
            parsed = uuid.UUID(cleaned)
        except (ValueError, AttributeError, TypeError):
            raise ValueError("El campo 'idempotency_key' debe ser un UUID válido.")
        return str(parsed)

    @model_validator(mode="after")
    def validate_method_and_payer_doc(self) -> "PaymentCheckoutRequestSchema":
        if self.payment_method == "yape":
            if self.payment_method_id is None:
                self.payment_method_id = "yape"
            elif self.payment_method_id != "yape":
                raise ValueError("Para payment_method='yape', payment_method_id debe ser 'yape'.")
            self.installments = 1
            self.card_last4 = None
            self.card_exp_month = None
            self.card_exp_year = None
            self.card_holder = None
        else:
            if not self.payment_method_id:
                raise ValueError(
                    "Para pagos con tarjeta debes indicar payment_method_id (ej. 'visa', 'master')."
                )
            if self.payment_method_id == "yape":
                raise ValueError("Usa payment_method='yape' para pagos con Yape.")

        if self.payer_doc_number is not None:
            doc_type = (self.payer_doc_type or "DNI").upper()
            doc_num = self.payer_doc_number
            if doc_type == "DNI":
                if not re.match(r"^\d{8}$", doc_num):
                    raise ValueError("El número de DNI debe tener exactamente 8 dígitos.")
            elif doc_type == "RUC":
                if not re.match(r"^\d{11}$", doc_num):
                    raise ValueError("El número de RUC debe tener exactamente 11 dígitos.")
            elif doc_type in {"CE", "PASSPORT", "PASAPORTE", "OTRO", "CARNET_EXTRANJERIA"}:
                if not re.match(r"^[A-Za-z0-9\-]{5,20}$", doc_num):
                    raise ValueError("El número de documento de identidad es inválido.")
            else:
                if not re.match(r"^[A-Za-z0-9\-]{5,30}$", doc_num):
                    raise ValueError("El número de documento de identidad es inválido.")

        return self

    def __repr__(self) -> str:
        return (
            f"PaymentCheckoutRequestSchema(payment_method={self.payment_method!r}, "
            f"payment_method_id={self.payment_method_id!r}, installments={self.installments!r}, "
            f"payer_doc_type={self.payer_doc_type!r}, payer_doc_number='[REDACTED]', "
            f"token='[REDACTED]', idempotency_key={self.idempotency_key!r})"
        )

    def __str__(self) -> str:
        return self.__repr__()


class PaymentCheckoutResponseSchema(BaseModel):
    status: Literal["approved", "rejected", "pending"]
    status_detail: Optional[str] = None
    message: str
    order_id: Optional[str] = None
    payment_id: Optional[str] = None
    preapproval_id: Optional[str] = None
    payment_method: str
    payment_method_id: str
    amount_pen: float = 10.0
    currency: str = "PEN"
    plan: str = "free"
    subscription_status: str = "none"
    has_active_pro: bool = False
    auto_renew: bool = False
    expires_at: Optional[str] = None
    saved_card: Optional[SavedCardSchema] = None
    idempotent_replay: bool = False


class DeleteSavedCardResponseSchema(BaseModel):
    deleted: bool = True
    subscription_cancelled: bool = False
    plan: str = "free"
    subscription_status: str = "none"
    subscription_expires_at: Optional[str] = None
    has_active_pro: bool = False
    auto_renew: bool = False
    saved_card: Optional[SavedCardSchema] = None
    message: str


class MercadoPagoWebhookResponseSchema(BaseModel):
    received: bool = True
    processed: bool = False
    order_id: Optional[str] = None
    status: Optional[str] = None
    subscription_updated: bool = False
    already_processed: bool = False
    reason: Optional[str] = None


# ==============================================================================
# ASESOR DE COMPRAS IA (PROXY GROQ)
# ==============================================================================


class AssistantMessageSchema(CamelModel):
    role: Literal["user", "assistant"] = Field(
        ...,
        description="Rol del mensaje ('user' o 'assistant')",
    )
    content: str = Field(
        ...,
        min_length=1,
        max_length=4000,
        description="Contenido recortado del mensaje (1 a 4000 caracteres)",
    )

    @field_validator("content", mode="before")
    @classmethod
    def sanitize_and_trim_content(cls, v: Any) -> Any:
        if isinstance(v, str):
            return v.replace("\x00", "").strip()
        return v


class AssistantChatRequestSchema(CamelModel):
    messages: List[AssistantMessageSchema] = Field(
        ...,
        min_length=1,
        max_length=20,
        description="Historial de conversación (1 a 20 mensajes; al menos 1 del usuario)",
    )
    system_context: Optional[str] = Field(
        default=None,
        max_length=8000,
        description="Contexto compacto opcional enviado por la app (máx. 8000 caracteres)",
    )
    temperature: Optional[float] = Field(
        default=0.4,
        ge=0.0,
        le=1.0,
        allow_inf_nan=False,
        description="Temperatura de muestreo (0.0 a 1.0)",
    )
    max_tokens: Optional[int] = Field(
        default=1024,
        ge=64,
        le=2048,
        description="Límite máximo de tokens de respuesta (64 a 2048)",
    )

    @field_validator("system_context", mode="before")
    @classmethod
    def sanitize_and_trim_system_context(cls, v: Any) -> Any:
        if v is None:
            return None
        if isinstance(v, str):
            cleaned = v.replace("\x00", "").strip()
            return cleaned if cleaned else None
        return v

    @model_validator(mode="after")
    def validate_has_user_message(self) -> "AssistantChatRequestSchema":
        if not any(msg.role == "user" for msg in self.messages):
            raise ValueError("Debe incluir al menos un mensaje con rol 'user'.")
        return self


class AssistantRecommendedProductSchema(CamelModel):
    id: str = Field(..., description="ID oficial del producto en FinPrice")
    title: str = Field(..., description="Nombre oficial del producto")
    category: str = Field(..., description="Categoría del producto")
    image_url: Optional[str] = Field(default=None, description="URL de imagen del producto")
    best_price: float = Field(..., description="Mejor precio real actual en Soles (PEN)")
    best_store: Optional[str] = Field(default=None, description="Tienda con el mejor precio actual")

    @field_validator("best_price", mode="before")
    @classmethod
    def round_best_price(cls, v: float) -> float:
        return round(float(v), 2)


class AssistantChatResponseSchema(CamelModel):
    reply: str = Field(..., description="Respuesta del asesor de compras de FinPrice")
    model: str = Field(..., description="Modelo de IA utilizado")
    recommended_products: List[AssistantRecommendedProductSchema] = Field(
        default_factory=list,
        description="Hasta 2 productos reales recomendados del catálogo de FinPrice",
    )

