"""
Motor y sesiones de base de datos con SQLAlchemy 2.0.
Optimizado para Neon PostgreSQL Serverless Pooler con fallback a SQLite local.
Garantiza pool_pre_ping, pool_recycle, bajo consumo de RAM (< 15 MB) y compatibilidad total.
"""
import asyncio
from contextlib import asynccontextmanager
import inspect
import os
import re
import sys
from typing import Any, AsyncGenerator, Awaitable, Callable, Dict, Optional, TypeVar
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import (
    DBAPIError,
    DataError,
    DisconnectionError,
    IntegrityError,
    InterfaceError,
    OperationalError,
    ProgrammingError,
)
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import declarative_base, sessionmaker
from sqlalchemy.pool import NullPool

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger("core.database")

Base = declarative_base()

T = TypeVar("T")

try:
    from asyncpg.exceptions import (
        CannotConnectNowError,
        ConnectionDoesNotExistError,
        ConnectionFailureError,
        InterfaceError as AsyncpgInterfaceError,
        PostgresConnectionError,
    )

    _ASYNCPG_DISCONNECT_ERRORS: tuple = (
        ConnectionDoesNotExistError,
        ConnectionFailureError,
        CannotConnectNowError,
        PostgresConnectionError,
        AsyncpgInterfaceError,
    )
except ImportError:
    _ASYNCPG_DISCONNECT_ERRORS = ()

_NON_TRANSIENT_DBAPI_ERRORS = (IntegrityError, DataError, ProgrammingError)
_DISCONNECT_MESSAGE_MARKERS = (
    "connection was closed",
    "connection is closed",
    "connectiondoesnotexisterror",
    "closed in the middle of operation",
    "server closed the connection",
    "terminating connection",
    "connection reset",
    "broken pipe",
    "cannot connect now",
)

# Configuración estricta de Pool de máximo 10 conexiones (pool_size=5, max_overflow=5)
POOL_SIZE: int = 5
MAX_OVERFLOW: int = 5
MAX_POOL_CONNECTIONS: int = POOL_SIZE + MAX_OVERFLOW
MAX_TOTAL_POOL_CONNECTIONS: int = MAX_POOL_CONNECTIONS
POOL_RECYCLE_SECONDS: int = 240  # 4 minutos, por debajo del corte idle de ~5 min de Neon
POOL_TIMEOUT_SECONDS: int = 30
ASYNCPG_CONNECT_ARGS: Dict[str, Any] = {
    "timeout": 30,
    "command_timeout": 60,
}


def normalize_database_url(url: str, is_async: bool = True) -> str:
    """
    Normaliza la URL de conexión a base de datos:
    - Remueve parámetros de channel_binding para evitar incompatibilidades con libpq/asyncpg.
    - Asegura prefijo correcto según motor asíncrono (asyncpg) o síncrono (psycopg2).
    - Adapta sslmode=require a ssl=require para asyncpg.
    """
    if not url:
        return url

    # Eliminar channel_binding=require que causa errores en contenedores Linux Slim
    url = url.replace("&channel_binding=require", "").replace("?channel_binding=require", "")
    if "?" not in url and "&" in url:
        url = url.replace("&", "?", 1)

    if is_async:
        if url.startswith("postgres://"):
            url = url.replace("postgres://", "postgresql+asyncpg://", 1)
        elif url.startswith("postgresql://"):
            url = url.replace("postgresql://", "postgresql+asyncpg://", 1)
        elif url.startswith("postgresql+psycopg2://"):
            url = url.replace("postgresql+psycopg2://", "postgresql+asyncpg://", 1)

        # asyncpg utiliza ssl=require en lugar de sslmode=require
        if "sslmode=" in url:
            url = url.replace("sslmode=", "ssl=")
    else:
        if url.startswith("postgres://"):
            url = url.replace("postgres://", "postgresql+psycopg2://", 1)
        elif url.startswith("postgresql://"):
            url = url.replace("postgresql://", "postgresql+psycopg2://", 1)
        elif url.startswith("postgresql+asyncpg://"):
            url = url.replace("postgresql+asyncpg://", "postgresql+psycopg2://", 1)

        if "ssl=require" in url and "sslmode=" not in url:
            url = url.replace("ssl=require", "sslmode=require")

    return url


# URLs normalizadas para separación Writer (Scraper/Escritura) y Reader (Consultas App Solo Lectura)
_raw_writer_url = settings.WRITER_DATABASE_URL or settings.DATABASE_URL
_raw_reader_url = settings.READER_DATABASE_URL or settings.DATABASE_URL

ASYNC_DATABASE_URL = normalize_database_url(_raw_writer_url, is_async=True)
ASYNC_READER_DATABASE_URL = normalize_database_url(_raw_reader_url, is_async=True)
SYNC_DATABASE_URL = normalize_database_url(_raw_writer_url, is_async=False)

is_sqlite = "sqlite" in ASYNC_DATABASE_URL
is_test = bool("pytest" in sys.modules or os.getenv("PYTEST_CURRENT_TEST") or settings.ENVIRONMENT == "test")

def build_async_engine_kwargs(url: str, *, use_null_pool: bool = False) -> Dict[str, Any]:
    """
    Construye los parámetros de `create_async_engine` adaptados al motor:
    - PostgreSQL/asyncpg: pool_pre_ping=True, pool_recycle=240s, pool_timeout=30s y connect_args
      válidos para asyncpg (timeout=30, command_timeout=60). En tests usa NullPool para evitar
      fugas entre event loops sin perder `connect_args` ni `pool_pre_ping`.
    - SQLite/aiosqlite: mantiene `check_same_thread=False` y `pool_pre_ping=True` sin pasar
      argumentos incompatibles con SQLite.
    """
    kwargs: Dict[str, Any] = {
        "echo": False,
        "future": True,
        "pool_pre_ping": True,
    }
    is_sqlite_url = "sqlite" in (url or "").lower()
    if is_sqlite_url:
        kwargs["connect_args"] = {"check_same_thread": False}
    else:
        kwargs["connect_args"] = dict(ASYNCPG_CONNECT_ARGS)
        if use_null_pool:
            kwargs["poolclass"] = NullPool
        else:
            kwargs["pool_recycle"] = POOL_RECYCLE_SECONDS
            kwargs["pool_timeout"] = POOL_TIMEOUT_SECONDS
            kwargs["pool_size"] = POOL_SIZE
            kwargs["max_overflow"] = MAX_OVERFLOW
    return kwargs


# Configuración del motor asíncrono con Pool estricto de máximo 10 conexiones (pool_size=5, max_overflow=5)
async_engine_kwargs = build_async_engine_kwargs(ASYNC_DATABASE_URL, use_null_pool=is_test)
reader_async_engine_kwargs = build_async_engine_kwargs(ASYNC_READER_DATABASE_URL, use_null_pool=is_test)

# 1. Motor de Escritura (Writer Engine): usado por el motor de Web Scraping y rutas de escritura controlada
writer_engine = create_async_engine(ASYNC_DATABASE_URL, **async_engine_kwargs)
engine = writer_engine

WriterSessionLocal = async_sessionmaker(
    bind=writer_engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,
)
AsyncSessionLocal = WriterSessionLocal

# 2. Motor de Solo Lectura (Reader Engine): usado exclusivamente por las rutas GET de consulta de la App
reader_engine = create_async_engine(ASYNC_READER_DATABASE_URL, **reader_async_engine_kwargs)

ReaderSessionLocal = async_sessionmaker(
    bind=reader_engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,
)

_FORBIDDEN_WRITE_SQL_PREFIX = re.compile(
    r"^\s*(?:INSERT|UPDATE|DELETE|DROP|TRUNCATE|ALTER|CREATE|GRANT|REVOKE)\b",
    re.IGNORECASE,
)


@event.listens_for(reader_engine.sync_engine, "before_cursor_execute")
def _enforce_read_only_cursor(conn, cursor, statement, parameters, context, executemany):
    """Bloquea físicamente cualquier sentencia DML/DDL de escritura en el motor de solo lectura (reader_engine)."""
    if _FORBIDDEN_WRITE_SQL_PREFIX.match(statement or ""):
        raise PermissionError(
            "READ_ONLY_SESSION_VIOLATION: Operación de escritura bloqueada en sesión de solo lectura (reader_engine)."
        )


# Motor síncrono para migraciones o tareas batch que utilicen psycopg2
sync_engine_kwargs = {
    "echo": False,
    "future": True,
    "pool_pre_ping": True,
}
if is_sqlite:
    sync_engine_kwargs["connect_args"] = {"check_same_thread": False}
elif is_test:
    sync_engine_kwargs["poolclass"] = NullPool
else:
    sync_engine_kwargs["pool_recycle"] = POOL_RECYCLE_SECONDS
    sync_engine_kwargs["pool_timeout"] = POOL_TIMEOUT_SECONDS
    sync_engine_kwargs["pool_size"] = POOL_SIZE
    sync_engine_kwargs["max_overflow"] = MAX_OVERFLOW

sync_engine = create_engine(SYNC_DATABASE_URL, **sync_engine_kwargs)
SyncSessionLocal = sessionmaker(bind=sync_engine, expire_on_commit=False, autoflush=False)

if is_sqlite:
    def _enable_sqlite_foreign_keys(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys = ON")
        cursor.close()

    event.listen(writer_engine.sync_engine, "connect", _enable_sqlite_foreign_keys)
    event.listen(sync_engine, "connect", _enable_sqlite_foreign_keys)


def _ensure_new_columns(sync_conn) -> None:
    """Agrega columnas nuevas sin pérdida de datos en Neon PostgreSQL o SQLite."""
    from sqlalchemy import inspect

    inspector = inspect(sync_conn)
    existing_tables = set(inspector.get_table_names())
    if "products" in existing_tables:
        prod_cols = {c["name"] for c in inspector.get_columns("products")}
        if "best_store_url" not in prod_cols:
            sync_conn.execute(text("ALTER TABLE products ADD COLUMN best_store_url VARCHAR(600) NOT NULL DEFAULT ''"))
        if "previous_best_price" not in prod_cols:
            sync_conn.execute(text("ALTER TABLE products ADD COLUMN previous_best_price FLOAT"))
        if "price_drop_amount" not in prod_cols:
            sync_conn.execute(text("ALTER TABLE products ADD COLUMN price_drop_amount FLOAT NOT NULL DEFAULT 0.0"))
        if "days_tracked" not in prod_cols:
            sync_conn.execute(text("ALTER TABLE products ADD COLUMN days_tracked INTEGER NOT NULL DEFAULT 1"))
    if "price_history" in existing_tables:
        hist_cols = {c["name"] for c in inspector.get_columns("price_history")}
        if "recorded_date" not in hist_cols:
            sync_conn.execute(text("ALTER TABLE price_history ADD COLUMN recorded_date VARCHAR(20)"))
    if "store_listings" in existing_tables:
        listing_cols = {c["name"] for c in inspector.get_columns("store_listings")}
        dialect_name = getattr(getattr(sync_conn, "dialect", None), "name", "")
        if dialect_name == "sqlite":
            if "gtin" not in listing_cols:
                sync_conn.execute(text("ALTER TABLE store_listings ADD COLUMN gtin VARCHAR(32)"))
            if "mpn" not in listing_cols:
                sync_conn.execute(text("ALTER TABLE store_listings ADD COLUMN mpn VARCHAR(64)"))
            if "specs_text" not in listing_cols:
                sync_conn.execute(text("ALTER TABLE store_listings ADD COLUMN specs_text TEXT"))
        else:
            sync_conn.execute(text("ALTER TABLE store_listings ADD COLUMN IF NOT EXISTS gtin VARCHAR(32)"))
            sync_conn.execute(text("ALTER TABLE store_listings ADD COLUMN IF NOT EXISTS mpn VARCHAR(64)"))
            sync_conn.execute(text("ALTER TABLE store_listings ADD COLUMN IF NOT EXISTS specs_text TEXT"))
        sync_conn.execute(text("CREATE INDEX IF NOT EXISTS ix_store_listings_gtin ON store_listings (gtin)"))
        sync_conn.execute(text("CREATE INDEX IF NOT EXISTS ix_store_listings_mpn ON store_listings (mpn)"))

    dialect_name = getattr(getattr(sync_conn, "dialect", None), "name", "")
    if "users" in existing_tables:
        user_cols = {c["name"] for c in inspector.get_columns("users")}
        if dialect_name == "sqlite":
            if "preferred_categories_json" not in user_cols:
                sync_conn.execute(text("ALTER TABLE users ADD COLUMN preferred_categories_json TEXT NOT NULL DEFAULT '[]'"))
            if "google_sub" not in user_cols:
                sync_conn.execute(text("ALTER TABLE users ADD COLUMN google_sub VARCHAR(255)"))
            if "avatar_url" not in user_cols:
                sync_conn.execute(text("ALTER TABLE users ADD COLUMN avatar_url VARCHAR(700)"))
            if "is_active" not in user_cols:
                sync_conn.execute(text("ALTER TABLE users ADD COLUMN is_active BOOLEAN NOT NULL DEFAULT 1"))
            if "email_verified" not in user_cols:
                sync_conn.execute(text("ALTER TABLE users ADD COLUMN email_verified BOOLEAN NOT NULL DEFAULT 1"))
        else:
            sync_conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS preferred_categories_json TEXT NOT NULL DEFAULT '[]'"))
            sync_conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS google_sub VARCHAR(255)"))
            sync_conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS avatar_url VARCHAR(700)"))
            sync_conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS is_active BOOLEAN NOT NULL DEFAULT TRUE"))
            sync_conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS email_verified BOOLEAN NOT NULL DEFAULT TRUE"))
        sync_conn.execute(text("CREATE INDEX IF NOT EXISTS ix_users_email ON users (email)"))
        sync_conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_users_google_sub ON users (google_sub)"))

    if "subscriptions" in existing_tables:
        sub_cols = {c["name"] for c in inspector.get_columns("subscriptions")}
        if dialect_name == "sqlite":
            if "provider_subscription_id" not in sub_cols:
                sync_conn.execute(text("ALTER TABLE subscriptions ADD COLUMN provider_subscription_id VARCHAR(120)"))
            if "auto_renew" not in sub_cols:
                sync_conn.execute(text("ALTER TABLE subscriptions ADD COLUMN auto_renew BOOLEAN NOT NULL DEFAULT 0"))
            if "saved_card_brand" not in sub_cols:
                sync_conn.execute(text("ALTER TABLE subscriptions ADD COLUMN saved_card_brand VARCHAR(40)"))
            if "saved_card_last4" not in sub_cols:
                sync_conn.execute(text("ALTER TABLE subscriptions ADD COLUMN saved_card_last4 VARCHAR(4)"))
            if "saved_card_exp_month" not in sub_cols:
                sync_conn.execute(text("ALTER TABLE subscriptions ADD COLUMN saved_card_exp_month INTEGER"))
            if "saved_card_exp_year" not in sub_cols:
                sync_conn.execute(text("ALTER TABLE subscriptions ADD COLUMN saved_card_exp_year INTEGER"))
            if "saved_card_holder" not in sub_cols:
                sync_conn.execute(text("ALTER TABLE subscriptions ADD COLUMN saved_card_holder VARCHAR(150)"))
        else:
            sync_conn.execute(text("ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS provider_subscription_id VARCHAR(120)"))
            sync_conn.execute(text("ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS auto_renew BOOLEAN NOT NULL DEFAULT FALSE"))
            sync_conn.execute(text("ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS saved_card_brand VARCHAR(40)"))
            sync_conn.execute(text("ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS saved_card_last4 VARCHAR(4)"))
            sync_conn.execute(text("ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS saved_card_exp_month INTEGER"))
            sync_conn.execute(text("ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS saved_card_exp_year INTEGER"))
            sync_conn.execute(text("ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS saved_card_holder VARCHAR(150)"))
        sync_conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_subscriptions_user_id ON subscriptions (user_id)"))
        sync_conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_subscriptions_provider_subscription_id "
                "ON subscriptions (provider_subscription_id)"
            )
        )

    if "payment_transactions" in existing_tables:
        pt_cols = {c["name"] for c in inspector.get_columns("payment_transactions")}
        if dialect_name == "sqlite":
            if "external_id" not in pt_cols:
                sync_conn.execute(text("ALTER TABLE payment_transactions ADD COLUMN external_id VARCHAR(120)"))
            if "idempotency_key" not in pt_cols:
                sync_conn.execute(text("ALTER TABLE payment_transactions ADD COLUMN idempotency_key VARCHAR(128)"))
        else:
            sync_conn.execute(text("ALTER TABLE payment_transactions ADD COLUMN IF NOT EXISTS external_id VARCHAR(120)"))
            sync_conn.execute(text("ALTER TABLE payment_transactions ADD COLUMN IF NOT EXISTS idempotency_key VARCHAR(128)"))
        sync_conn.execute(text("CREATE INDEX IF NOT EXISTS ix_payment_transactions_user_id ON payment_transactions (user_id)"))
        sync_conn.execute(text("CREATE INDEX IF NOT EXISTS ix_payment_transactions_external_id ON payment_transactions (external_id)"))
        sync_conn.execute(text("CREATE INDEX IF NOT EXISTS ix_payment_transactions_external_reference ON payment_transactions (external_reference)"))
        sync_conn.execute(text("CREATE INDEX IF NOT EXISTS ix_payment_transactions_idempotency_key ON payment_transactions (idempotency_key)"))
        sync_conn.execute(text("CREATE INDEX IF NOT EXISTS ix_payment_transactions_user_idempotency ON payment_transactions (user_id, idempotency_key)"))

    if "subscription_feedback" in existing_tables:
        sync_conn.execute(text("CREATE INDEX IF NOT EXISTS ix_subscription_feedback_user_id ON subscription_feedback (user_id)"))

    if "email_otps" in existing_tables:
        sync_conn.execute(text("CREATE INDEX IF NOT EXISTS ix_email_otps_email ON email_otps (email)"))
        sync_conn.execute(text("CREATE INDEX IF NOT EXISTS ix_email_otps_email_purpose_created ON email_otps (email, purpose, created_at)"))

    if "user_devices" in existing_tables:
        dev_cols = {c["name"] for c in inspector.get_columns("user_devices")}
        if dialect_name == "sqlite":
            if "platform" not in dev_cols:
                sync_conn.execute(text("ALTER TABLE user_devices ADD COLUMN platform VARCHAR(32) NOT NULL DEFAULT 'android'"))
            if "notifications_enabled" not in dev_cols:
                sync_conn.execute(text("ALTER TABLE user_devices ADD COLUMN notifications_enabled BOOLEAN NOT NULL DEFAULT 1"))
            if "updated_at" not in dev_cols:
                sync_conn.execute(text("ALTER TABLE user_devices ADD COLUMN updated_at DATETIME"))
        else:
            sync_conn.execute(text("ALTER TABLE user_devices ADD COLUMN IF NOT EXISTS platform VARCHAR(32) NOT NULL DEFAULT 'android'"))
            sync_conn.execute(text("ALTER TABLE user_devices ADD COLUMN IF NOT EXISTS notifications_enabled BOOLEAN NOT NULL DEFAULT TRUE"))
            sync_conn.execute(text("ALTER TABLE user_devices ADD COLUMN IF NOT EXISTS updated_at TIMESTAMP"))
        sync_conn.execute(text("CREATE INDEX IF NOT EXISTS ix_user_devices_user_id ON user_devices (user_id)"))
        sync_conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_user_devices_fcm_token ON user_devices (fcm_token)"))

    if "user_favorites" in existing_tables:
        fav_cols = {c["name"] for c in inspector.get_columns("user_favorites")}
        if dialect_name == "sqlite":
            if "baseline_price" not in fav_cols:
                sync_conn.execute(text("ALTER TABLE user_favorites ADD COLUMN baseline_price FLOAT"))
            if "last_notified_price" not in fav_cols:
                sync_conn.execute(text("ALTER TABLE user_favorites ADD COLUMN last_notified_price FLOAT"))
            if "last_product_name" not in fav_cols:
                sync_conn.execute(text("ALTER TABLE user_favorites ADD COLUMN last_product_name VARCHAR(300)"))
            if "last_image_url" not in fav_cols:
                sync_conn.execute(text("ALTER TABLE user_favorites ADD COLUMN last_image_url TEXT"))
            if "last_price" not in fav_cols:
                sync_conn.execute(text("ALTER TABLE user_favorites ADD COLUMN last_price FLOAT"))
            if "updated_at" not in fav_cols:
                sync_conn.execute(text("ALTER TABLE user_favorites ADD COLUMN updated_at DATETIME"))
        else:
            sync_conn.execute(text("ALTER TABLE user_favorites ADD COLUMN IF NOT EXISTS baseline_price FLOAT"))
            sync_conn.execute(text("ALTER TABLE user_favorites ADD COLUMN IF NOT EXISTS last_notified_price FLOAT"))
            sync_conn.execute(text("ALTER TABLE user_favorites ADD COLUMN IF NOT EXISTS last_product_name VARCHAR(300)"))
            sync_conn.execute(text("ALTER TABLE user_favorites ADD COLUMN IF NOT EXISTS last_image_url TEXT"))
            sync_conn.execute(text("ALTER TABLE user_favorites ADD COLUMN IF NOT EXISTS last_price FLOAT"))
            sync_conn.execute(text("ALTER TABLE user_favorites ADD COLUMN IF NOT EXISTS updated_at TIMESTAMP"))
        sync_conn.execute(text("CREATE INDEX IF NOT EXISTS ix_user_favorites_user_id ON user_favorites (user_id)"))
        sync_conn.execute(text("CREATE INDEX IF NOT EXISTS ix_user_favorites_product_id ON user_favorites (product_id)"))
        sync_conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS uq_user_favorites_user_product ON user_favorites (user_id, product_id)"))

    if "user_sold_out_alerts" not in existing_tables:
        if dialect_name == "sqlite":
            sync_conn.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS user_sold_out_alerts (
                        id VARCHAR(64) NOT NULL PRIMARY KEY,
                        user_id VARCHAR(128) NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                        product_id VARCHAR(128) NOT NULL,
                        product_name VARCHAR(300) NOT NULL,
                        image_url TEXT,
                        last_price FLOAT,
                        created_at DATETIME NOT NULL,
                        bell_expires_at DATETIME NOT NULL,
                        popup_expires_at DATETIME NOT NULL,
                        popup_seen BOOLEAN NOT NULL DEFAULT 0,
                        bell_dismissed BOOLEAN NOT NULL DEFAULT 0
                    )
                    """
                )
            )
        else:
            sync_conn.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS user_sold_out_alerts (
                        id VARCHAR(64) NOT NULL PRIMARY KEY,
                        user_id VARCHAR(128) NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                        product_id VARCHAR(128) NOT NULL,
                        product_name VARCHAR(300) NOT NULL,
                        image_url TEXT,
                        last_price DOUBLE PRECISION,
                        created_at TIMESTAMP WITH TIME ZONE NOT NULL,
                        bell_expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
                        popup_expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
                        popup_seen BOOLEAN NOT NULL DEFAULT FALSE,
                        bell_dismissed BOOLEAN NOT NULL DEFAULT FALSE
                    )
                    """
                )
            )
    else:
        alert_cols = {c["name"] for c in inspector.get_columns("user_sold_out_alerts")}
        if dialect_name == "sqlite":
            if "image_url" not in alert_cols:
                sync_conn.execute(text("ALTER TABLE user_sold_out_alerts ADD COLUMN image_url TEXT"))
            if "last_price" not in alert_cols:
                sync_conn.execute(text("ALTER TABLE user_sold_out_alerts ADD COLUMN last_price FLOAT"))
            if "popup_seen" not in alert_cols:
                sync_conn.execute(text("ALTER TABLE user_sold_out_alerts ADD COLUMN popup_seen BOOLEAN NOT NULL DEFAULT 0"))
            if "bell_dismissed" not in alert_cols:
                sync_conn.execute(text("ALTER TABLE user_sold_out_alerts ADD COLUMN bell_dismissed BOOLEAN NOT NULL DEFAULT 0"))
        else:
            sync_conn.execute(text("ALTER TABLE user_sold_out_alerts ADD COLUMN IF NOT EXISTS image_url TEXT"))
            sync_conn.execute(text("ALTER TABLE user_sold_out_alerts ADD COLUMN IF NOT EXISTS last_price DOUBLE PRECISION"))
            sync_conn.execute(text("ALTER TABLE user_sold_out_alerts ADD COLUMN IF NOT EXISTS popup_seen BOOLEAN NOT NULL DEFAULT FALSE"))
            sync_conn.execute(text("ALTER TABLE user_sold_out_alerts ADD COLUMN IF NOT EXISTS bell_dismissed BOOLEAN NOT NULL DEFAULT FALSE"))

    sync_conn.execute(text("CREATE INDEX IF NOT EXISTS ix_user_sold_out_alerts_user_id ON user_sold_out_alerts (user_id)"))
    sync_conn.execute(text("CREATE INDEX IF NOT EXISTS ix_user_sold_out_alerts_product_id ON user_sold_out_alerts (product_id)"))
    sync_conn.execute(text("CREATE INDEX IF NOT EXISTS ix_user_sold_out_alerts_popup_expires_at ON user_sold_out_alerts (popup_expires_at)"))
    sync_conn.execute(text("CREATE INDEX IF NOT EXISTS ix_user_sold_out_alerts_user_product ON user_sold_out_alerts (user_id, product_id)"))
    sync_conn.execute(text("CREATE INDEX IF NOT EXISTS ix_user_sold_out_alerts_user_popup_expires ON user_sold_out_alerts (user_id, popup_expires_at)"))

    if "community_offers" in existing_tables:
        comm_col_defs = inspector.get_columns("community_offers")
        comm_cols = {c["name"] for c in comm_col_defs}
        comm_col_map = {c["name"]: c for c in comm_col_defs}
        photo_col = comm_col_map.get("photo_uri")
        photo_type_str = str(photo_col.get("type", "")).lower() if photo_col else ""
        needs_photo_text = photo_col is not None and "text" not in photo_type_str
        if dialect_name == "sqlite":
            if "category" not in comm_cols:
                sync_conn.execute(text("ALTER TABLE community_offers ADD COLUMN category VARCHAR(80)"))
            if "author_user_id" not in comm_cols:
                sync_conn.execute(text("ALTER TABLE community_offers ADD COLUMN author_user_id VARCHAR(128)"))
            comm_fks = inspector.get_foreign_keys("community_offers")
            has_products_fk = any(
                fk.get("referred_table") == "products"
                and "product_id" in (fk.get("constrained_columns") or [])
                for fk in comm_fks
            )
            if has_products_fk or needs_photo_text:
                sync_conn.execute(text("DROP TABLE IF EXISTS community_offers__migrated"))
                sync_conn.execute(
                    text(
                        """
                        CREATE TABLE community_offers__migrated (
                            id VARCHAR(80) NOT NULL PRIMARY KEY,
                            product_id VARCHAR(80) NOT NULL,
                            category VARCHAR(80),
                            product_name VARCHAR(255) NOT NULL,
                            physical_store_name VARCHAR(120) NOT NULL,
                            department VARCHAR(100) NOT NULL,
                            province VARCHAR(100) NOT NULL,
                            district VARCHAR(100) NOT NULL,
                            price_found FLOAT NOT NULL,
                            photo_uri TEXT,
                            comment TEXT,
                            timestamp_millis BIGINT NOT NULL,
                            formatted_date VARCHAR(100) NOT NULL,
                            author_name VARCHAR(100),
                            author_user_id VARCHAR(128),
                            created_at DATETIME
                        )
                        """
                    )
                )
                sync_conn.execute(
                    text(
                        """
                        INSERT INTO community_offers__migrated (
                            id, product_id, category, product_name, physical_store_name,
                            department, province, district, price_found, photo_uri,
                            comment, timestamp_millis, formatted_date, author_name,
                            author_user_id, created_at
                        )
                        SELECT
                            id, product_id, category, product_name, physical_store_name,
                            department, province, district, price_found, photo_uri,
                            comment, timestamp_millis, formatted_date, author_name,
                            author_user_id, created_at
                        FROM community_offers
                        """
                    )
                )
                sync_conn.execute(text("DROP TABLE community_offers"))
                sync_conn.execute(text("ALTER TABLE community_offers__migrated RENAME TO community_offers"))
        else:
            sync_conn.execute(text("ALTER TABLE community_offers ADD COLUMN IF NOT EXISTS category VARCHAR(80)"))
            sync_conn.execute(text("ALTER TABLE community_offers ADD COLUMN IF NOT EXISTS author_user_id VARCHAR(128)"))
            if needs_photo_text:
                sync_conn.execute(text("ALTER TABLE community_offers ALTER COLUMN photo_uri TYPE TEXT"))
            for fk in inspector.get_foreign_keys("community_offers"):
                fk_name = fk.get("name")
                if (
                    fk_name
                    and fk.get("referred_table") == "products"
                    and "product_id" in (fk.get("constrained_columns") or [])
                ):
                    quoted_fk = '"' + str(fk_name).replace('"', '""') + '"'
                    sync_conn.execute(text(f"ALTER TABLE community_offers DROP CONSTRAINT IF EXISTS {quoted_fk}"))

        sync_conn.execute(text("CREATE INDEX IF NOT EXISTS ix_community_offers_id ON community_offers (id)"))
        sync_conn.execute(text("CREATE INDEX IF NOT EXISTS ix_community_offers_product_id ON community_offers (product_id)"))
        sync_conn.execute(text("CREATE INDEX IF NOT EXISTS ix_community_offers_category ON community_offers (category)"))
        sync_conn.execute(text("CREATE INDEX IF NOT EXISTS ix_community_offers_department ON community_offers (department)"))
        sync_conn.execute(text("CREATE INDEX IF NOT EXISTS ix_community_offers_province ON community_offers (province)"))
        sync_conn.execute(text("CREATE INDEX IF NOT EXISTS ix_community_offers_district ON community_offers (district)"))
        sync_conn.execute(text("CREATE INDEX IF NOT EXISTS ix_community_offers_author_user_id ON community_offers (author_user_id)"))
        sync_conn.execute(text("DELETE FROM community_offers WHERE author_user_id IS NULL AND photo_uri LIKE 'content://%'"))


async def _configure_postgres_readonly_role() -> None:
    """
    Configura de forma segura en Neon PostgreSQL el rol de solo lectura 'finprice_reader'
    con privilegios exclusivamente SELECT sobre todas las tablas del esquema public.
    """
    if is_sqlite:
        return
    try:
        async with writer_engine.begin() as conn:
            await conn.execute(
                text(
                    """
                    DO $$
                    BEGIN
                      IF NOT EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'finprice_reader') THEN
                        CREATE ROLE finprice_reader WITH LOGIN PASSWORD 'FinPriceReadOnly2026!';
                      END IF;
                    END
                    $$;
                    """
                )
            )
            await conn.execute(text("GRANT CONNECT ON DATABASE neondb TO finprice_reader;"))
            await conn.execute(text("GRANT USAGE ON SCHEMA public TO finprice_reader;"))
            await conn.execute(text("GRANT SELECT ON ALL TABLES IN SCHEMA public TO finprice_reader;"))
            await conn.execute(
                text("ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO finprice_reader;")
            )
        logger.info("Rol de solo lectura 'finprice_reader' verificado con permisos SELECT en Neon PostgreSQL.")
    except Exception as exc:
        logger.info(f"Nota sobre provisión de rol finprice_reader en PostgreSQL: {exc}")

    try:
        async with writer_engine.begin() as conn:
            await conn.execute(
                text(
                    """
                    DO $$
                    BEGIN
                      IF EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'finprice_reader') THEN
                        GRANT USAGE ON SCHEMA public TO finprice_reader;
                        GRANT SELECT ON TABLE public.store_listings TO finprice_reader;
                        GRANT SELECT ON ALL TABLES IN SCHEMA public TO finprice_reader;
                      END IF;
                    END
                    $$;
                    """
                )
            )
    except Exception as exc:
        logger.info(f"Nota sobre permisos SELECT de store_listings para finprice_reader: {exc}")


async def init_db() -> None:
    """Crea y verifica todas las tablas del sistema y configura el rol de solo lectura en Neon PostgreSQL."""
    import app.models.entities  # noqa: F401

    logger.info("Inicializando/verificando tablas en base de datos...")
    async with writer_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_ensure_new_columns)
    await _configure_postgres_readonly_role()
    try:
        from app.services.sold_out_alerts_service import (
            backfill_favorite_snapshots,
            cleanup_broken_sold_out_alerts,
        )

        async with WriterSessionLocal() as session:
            backfill_res = await backfill_favorite_snapshots(session)
            cleaned_broken = await cleanup_broken_sold_out_alerts(session)
            if backfill_res.get("updated", 0) or cleaned_broken:
                logger.info(
                    f"Backfill inicial de favoritos y limpieza de alertas rotas: "
                    f"snapshots_actualizados={backfill_res.get('updated', 0)}, "
                    f"alertas_rotas_eliminadas={cleaned_broken}"
                )
    except Exception as exc:
        logger.warning(f"No se pudo completar backfill inicial en init_db: {exc}")
    logger.info("Esquema de base de datos verificado y listo.")


async def get_write_db() -> AsyncGenerator[AsyncSession, None]:
    """Sesión de base de datos con permisos de lectura/escritura (para Scraper y endpoints de escritura)."""
    async with WriterSessionLocal() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


async def get_read_db() -> AsyncGenerator[AsyncSession, None]:
    """
    Sesión de base de datos ESTRICTAMENTE SOLO LECTURA (READ ONLY) para todas las consultas GET de la App.
    En PostgreSQL activa SET default_transaction_read_only = on y en el cursor bloquea INSERT/UPDATE/DELETE/DROP.
    """
    async with ReaderSessionLocal() as session:
        try:
            if not is_sqlite:
                await session.execute(text("SET default_transaction_read_only = on"))
            else:
                await session.execute(text("PRAGMA query_only = ON"))
            yield session
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """Alias retrocompatible de sesión de base de datos."""
    async for s in get_write_db():
        yield s


@asynccontextmanager
async def open_read_db_session(
    request: Optional[Any] = None,
) -> AsyncGenerator[AsyncSession, None]:
    """
    Abre bajo demanda una sesión solo lectura compatible con `app.dependency_overrides[get_read_db]`.
    Permite que los endpoints GET cacheados en RAM respondan sin abrir conexiones a Neon.
    """
    dep_fn: Callable[[], Any] = get_read_db
    if request is not None:
        try:
            app_obj = (
                request.scope.get("app")
                if hasattr(request, "scope")
                else getattr(request, "app", None)
            )
            if app_obj is not None and hasattr(app_obj, "dependency_overrides"):
                dep_fn = app_obj.dependency_overrides.get(get_read_db, get_read_db)
        except Exception:
            dep_fn = get_read_db

    dep_res = dep_fn()
    if inspect.isasyncgen(dep_res):
        session = await dep_res.__anext__()
        try:
            yield session
        except BaseException as exc:
            try:
                await dep_res.athrow(type(exc), exc, exc.__traceback__)
            except StopAsyncIteration:
                pass
            raise
        else:
            await dep_res.aclose()
    elif inspect.isawaitable(dep_res):
        session = await dep_res
        yield session
    else:
        yield dep_res


def is_transient_db_disconnect_error(exc: BaseException) -> bool:
    """
    Detecta errores transitorios de conexión caída en Neon PostgreSQL / asyncpg / SQLAlchemy
    (`OperationalError`, `DBAPIError`, `InterfaceError`, `DisconnectionError`, `ConnectionDoesNotExistError`).
    Excluye errores de lógica/integridad (`IntegrityError`, `DataError`, `ProgrammingError`) salvo que
    SQLAlchemy haya marcado `connection_invalidated=True`.
    """
    stack = [exc]
    seen = set()

    while stack:
        current = stack.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))

        if _ASYNCPG_DISCONNECT_ERRORS and isinstance(current, _ASYNCPG_DISCONNECT_ERRORS):
            return True

        if isinstance(current, (OperationalError, InterfaceError, DisconnectionError, ConnectionError)):
            return True

        if isinstance(current, DBAPIError):
            if getattr(current, "connection_invalidated", False):
                return True
            if not isinstance(current, _NON_TRANSIENT_DBAPI_ERRORS):
                return True

        cls_name = type(current).__name__.lower()
        if "connectiondoesnotexist" in cls_name or "connectionfailure" in cls_name:
            return True

        msg = str(current or "").lower()
        if any(marker in msg for marker in _DISCONNECT_MESSAGE_MARKERS):
            if not isinstance(current, _NON_TRANSIENT_DBAPI_ERRORS):
                return True

        for attr in ("orig", "__cause__", "__context__"):
            nested = getattr(current, attr, None)
            if isinstance(nested, BaseException) and id(nested) not in seen:
                stack.append(nested)

    return False


async def _cleanup_failed_session(session: Any, *, discard_connection: bool) -> None:
    """
    Ejecuta `rollback()` y, cuando hubo desconexión transitoria, invalida y descarta
    la conexión subyacente muerta antes de cerrar la sesión.
    """
    bound_connections = []
    if discard_connection:
        try:
            sync_sess = getattr(session, "sync_session", None)
            tx = getattr(sync_sess, "_transaction", None) if sync_sess is not None else None
            conns = getattr(tx, "_connections", None) if tx is not None else None
            if isinstance(conns, dict):
                for entry in list(conns.values()):
                    raw_conn = entry[0] if isinstance(entry, tuple) and entry else entry
                    if hasattr(raw_conn, "invalidate"):
                        bound_connections.append(raw_conn)
        except Exception:
            pass

    if hasattr(session, "rollback"):
        try:
            await session.rollback()
        except Exception:
            pass

    if discard_connection:
        for raw_conn in bound_connections:
            try:
                raw_conn.invalidate()
            except Exception:
                pass
        if hasattr(session, "invalidate"):
            try:
                await session.invalidate()
            except Exception:
                pass


def session_factory_from_session(session: Optional[AsyncSession]) -> Callable[[], Any]:
    """
    Si se recibió una `AsyncSession` vinculada a un `AsyncEngine` distinto del `writer_engine`
    global (por ejemplo SQLite temporal en pruebas), retorna un `async_sessionmaker` de sesiones
    cortas sobre ese mismo motor; en caso contrario retorna `AsyncSessionLocal`.
    """
    if session is None:
        return AsyncSessionLocal
    try:
        async_bind = getattr(session, "bind", None)
        if isinstance(async_bind, AsyncEngine) and async_bind is not writer_engine:
            return async_sessionmaker(
                bind=async_bind,
                class_=AsyncSession,
                expire_on_commit=False,
                autoflush=False,
            )
    except Exception:
        pass
    return AsyncSessionLocal


async def run_with_short_session(
    operation: Callable[[AsyncSession], Awaitable[T]],
    *,
    session_factory: Optional[Callable[[], Any]] = None,
    max_attempts: int = 2,
    operation_name: str = "db_operation",
    retry_delay_seconds: float = 0.2,
) -> T:
    """
    Ejecuta una operación de lectura/escritura en base de datos dentro de una sesión corta
    (`AsyncSessionLocal()` por defecto) que se cierra inmediatamente al finalizar.

    Ante un error transitorio de conexión caída (`OperationalError`, `DBAPIError`,
    `InterfaceError` o `ConnectionDoesNotExistError`), ejecuta `rollback`, descarta/invalida
    la conexión muerta y reintenta automáticamente con una sesión limpia (máximo `max_attempts`,
    por defecto 2 intentos).
    """
    attempts = max(1, int(max_attempts))
    eff_factory = session_factory or AsyncSessionLocal

    for attempt in range(1, attempts + 1):
        async with eff_factory() as session:
            try:
                return await operation(session)
            except Exception as exc:
                is_disconnect = is_transient_db_disconnect_error(exc)
                await _cleanup_failed_session(session, discard_connection=is_disconnect)
                if is_disconnect and attempt < attempts:
                    logger.warning(
                        f"[DB_RETRY] Desconexión transitoria de BD en '{operation_name}' "
                        f"(intento {attempt}/{attempts}): {exc}. "
                        "Conexión muerta descartada; reintentando con sesión limpia..."
                    )
                    if retry_delay_seconds > 0:
                        await asyncio.sleep(retry_delay_seconds)
                    continue
                raise

    raise RuntimeError(f"Operación '{operation_name}' agotó los intentos sin resultado.")
