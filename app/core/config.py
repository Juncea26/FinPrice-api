"""
Configuración centralizada de FinPrice API utilizando Pydantic Settings.
"""
import os
from typing import List, Optional, Union
from dotenv import load_dotenv
from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

load_dotenv()

# Constantes fijas e inmutables en servidor para Plan Pro (NUNCA confiar en monto del cliente)
PRO_PLAN_AMOUNT_PEN: str = "10.00"
PRO_PLAN_AMOUNT_FLOAT: float = 10.0
PRO_PLAN_CURRENCY: str = "PEN"
PRO_PLAN_DURATION_DAYS: int = 30


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Entorno y servidor
    ENVIRONMENT: str = "development"
    PROJECT_NAME: str = "FinPrice API"
    VERSION: str = "2.1.0"
    HOST: str = "0.0.0.0"
    PORT: int = 8000

    # Seguridad y autenticación
    FINPRICE_ADMIN_API_KEY: str = "finprice_secret_admin_key_2026"
    FINPRICE_TOKEN_SECRET: str = "finprice_hmac_token_secret_key_2026"
    JWT_SECRET_KEY: Optional[str] = None
    JWT_EXPIRE_DAYS: int = 30
    GOOGLE_WEB_CLIENT_ID: Optional[str] = None
    ALLOWED_ORIGINS: Union[str, List[str]] = "*"

    # Correo transaccional (Brevo API v3) y OTP
    BREVO_API_KEY: Optional[str] = None
    BREVO_SENDER_EMAIL: Optional[str] = None
    BREVO_SENDER_NAME: str = "FinPrice"
    OTP_EXPIRE_MINUTES: int = 10

    # Notificaciones Push (Firebase Cloud Messaging HTTP v1 API)
    FIREBASE_SERVICE_ACCOUNT_JSON: str = ""

    # Pagos Mercado Pago Checkout API (Orders API v1 / Preapproval)
    MERCADOPAGO_PUBLIC_KEY: str = ""
    MERCADOPAGO_ACCESS_TOKEN: str = ""
    MERCADOPAGO_WEBHOOK_SECRET: str = ""
    MERCADOPAGO_SANDBOX: bool = False

    # Asesor de compras IA (Groq Chat Completions API)
    GROQ_API_KEY: str = ""
    GROQ_MODEL: str = "openai/gpt-oss-120b"
    GROQ_TIMEOUT_SECONDS: float = 35.0

    # Base de datos asíncrona real (lee de variable de entorno o .env, fallback a SQLite local)
    DATABASE_URL: str = os.getenv("DATABASE_URL", "sqlite:///./finprice.db")
    WRITER_DATABASE_URL: str = os.getenv("WRITER_DATABASE_URL", "")
    READER_DATABASE_URL: str = os.getenv("READER_DATABASE_URL", "")
    CACHE_TTL_SECONDS: int = 60

    # Rate Limiting (lectura de catálogo en caché RAM, lecturas generales, endpoints sensibles y escrituras)
    RATE_LIMIT_READ_PER_MINUTE: int = 240
    RATE_LIMIT_GENERAL_READ_PER_MINUTE: int = 120
    RATE_LIMIT_SENSITIVE_PER_MINUTE: int = 30
    RATE_LIMIT_WRITE_PER_MINUTE: int = 5
    WAF_DYNAMIC_BAN_TTL_SECONDS: int = 300  # 5 minutos para bloqueos dinámicos temporales

    # Parámetros del motor de recolección en vivo (Optimizado para 512 MB RAM)
    ENABLE_INTERNAL_SCHEDULER: bool = True
    ENABLE_AUTO_CATEGORY_DISCOVERY: bool = True
    AUTO_CATEGORY_MAX_PAGES: int = 1
    COLLECTION_INTERVAL_MINUTES: int = 360  # Cada 6 horas por defecto
    COLLECTOR_TIMEOUT_CONNECT: float = 6.0
    COLLECTOR_TIMEOUT_READ: float = 12.0
    COLLECTOR_MAX_CONCURRENCY: int = 2
    CIRCUIT_BREAKER_FAILURE_THRESHOLD: int = 4
    CIRCUIT_BREAKER_RECOVERY_SECONDS: int = 15

    # Proxy residencial peruano selectivo opcional (por defecto desactivado; DIRECT en todas las tiendas)
    PERU_PROXY_URL: Optional[str] = None
    PERU_PROXY_STORES: str = "ripley,efe,curacao"

    @field_validator(
        "JWT_SECRET_KEY",
        "GOOGLE_WEB_CLIENT_ID",
        "BREVO_API_KEY",
        "BREVO_SENDER_EMAIL",
        mode="before",
    )
    @classmethod
    def parse_optional_auth_strings(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        cleaned = str(v).strip()
        return cleaned if cleaned else None

    @field_validator("BREVO_SENDER_NAME", mode="before")
    @classmethod
    def parse_brevo_sender_name(cls, v: Optional[str]) -> str:
        if v is None:
            return "FinPrice"
        cleaned = str(v).strip()
        return cleaned if cleaned else "FinPrice"

    @field_validator("FIREBASE_SERVICE_ACCOUNT_JSON", mode="before")
    @classmethod
    def parse_firebase_service_account_json(cls, v: Optional[str]) -> str:
        if v is None:
            return ""
        return str(v).strip()

    @field_validator(
        "MERCADOPAGO_PUBLIC_KEY",
        "MERCADOPAGO_ACCESS_TOKEN",
        "MERCADOPAGO_WEBHOOK_SECRET",
        mode="before",
    )
    @classmethod
    def parse_mercadopago_strings(cls, v: Optional[str]) -> str:
        if v is None:
            return ""
        return str(v).strip()

    @field_validator("MERCADOPAGO_SANDBOX", mode="before")
    @classmethod
    def parse_mercadopago_sandbox(cls, v: Union[bool, str, int, None]) -> bool:
        if v is None:
            return False
        if isinstance(v, bool):
            return v
        if isinstance(v, int):
            return bool(v)
        if isinstance(v, str):
            cleaned = v.strip().lower()
            if cleaned == "":
                return False
            if cleaned in {"true", "1", "yes", "on", "si", "sí"}:
                return True
            if cleaned in {"false", "0", "no", "off"}:
                return False
        return bool(v)

    @field_validator("OTP_EXPIRE_MINUTES", mode="before")
    @classmethod
    def parse_otp_expire_minutes(cls, v: Union[int, str, None]) -> int:
        if v is None:
            return 10
        if isinstance(v, str) and not v.strip():
            return 10
        parsed = int(v)
        return max(1, parsed)

    @field_validator("GROQ_API_KEY", mode="before")
    @classmethod
    def parse_groq_api_key(cls, v: Optional[str]) -> str:
        if v is None:
            return ""
        return str(v).strip()

    @field_validator("GROQ_MODEL", mode="before")
    @classmethod
    def parse_groq_model(cls, v: Optional[str]) -> str:
        if v is None:
            return "openai/gpt-oss-120b"
        cleaned = str(v).strip()
        return cleaned if cleaned else "openai/gpt-oss-120b"

    @field_validator("GROQ_TIMEOUT_SECONDS", mode="before")
    @classmethod
    def parse_groq_timeout_seconds(cls, v: Union[float, int, str, None]) -> float:
        if v is None:
            return 35.0
        if isinstance(v, str) and not v.strip():
            return 35.0
        parsed = float(v)
        return max(1.0, parsed)

    @field_validator("PERU_PROXY_URL", mode="before")
    @classmethod
    def parse_peru_proxy_url(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        cleaned = str(v).strip()
        return cleaned if cleaned else None

    @field_validator("PERU_PROXY_STORES", mode="before")
    @classmethod
    def parse_peru_proxy_stores(cls, v: Union[str, List[str], None]) -> str:
        if v is None:
            return "ripley,efe,curacao"
        if isinstance(v, list):
            return ",".join(str(item).strip().lower() for item in v if str(item).strip())
        return str(v).strip()

    @field_validator("ENABLE_INTERNAL_SCHEDULER", mode="before")
    @classmethod
    def parse_enable_internal_scheduler(cls, v: Union[bool, str, int, None]) -> bool:
        if v is None:
            return True
        if isinstance(v, bool):
            return v
        if isinstance(v, int):
            return bool(v)
        if isinstance(v, str):
            cleaned = v.strip().lower()
            if cleaned == "":
                return True
            if cleaned in {"true", "1", "yes", "on", "si", "sí"}:
                return True
            if cleaned in {"false", "0", "no", "off"}:
                return False
        return bool(v)

    @field_validator("ENABLE_AUTO_CATEGORY_DISCOVERY", mode="before")
    @classmethod
    def parse_enable_auto_category_discovery(cls, v: Union[bool, str, int, None]) -> bool:
        if v is None:
            return True
        if isinstance(v, bool):
            return v
        if isinstance(v, int):
            return bool(v)
        if isinstance(v, str):
            cleaned = v.strip().lower()
            if cleaned == "":
                return True
            if cleaned in {"true", "1", "yes", "on", "si", "sí"}:
                return True
            if cleaned in {"false", "0", "no", "off"}:
                return False
        return bool(v)

    @field_validator("ALLOWED_ORIGINS", mode="before")
    @classmethod
    def assemble_cors_origins(cls, v: Union[str, List[str]]) -> List[str]:
        if isinstance(v, str):
            if v == "*":
                return ["*"]
            return [origin.strip() for origin in v.split(",") if origin.strip()]
        return v

    @property
    def is_production(self) -> bool:
        return self.ENVIRONMENT.lower() == "production"

    @property
    def PRO_PLAN_AMOUNT_PEN(self) -> str:
        return PRO_PLAN_AMOUNT_PEN

    @property
    def PRO_PLAN_AMOUNT_FLOAT(self) -> float:
        return PRO_PLAN_AMOUNT_FLOAT

    @property
    def PRO_PLAN_DURATION_DAYS(self) -> int:
        return PRO_PLAN_DURATION_DAYS

    @property
    def mercadopago_configured(self) -> bool:
        return bool(self.MERCADOPAGO_PUBLIC_KEY and self.MERCADOPAGO_ACCESS_TOKEN)

    @property
    def mercadopago_is_sandbox(self) -> bool:
        return bool(
            self.MERCADOPAGO_SANDBOX
            or self.MERCADOPAGO_PUBLIC_KEY.upper().startswith("TEST-")
            or self.MERCADOPAGO_ACCESS_TOKEN.upper().startswith("TEST-")
        )


settings = Settings()
