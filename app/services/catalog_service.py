"""
Servicio asíncrono de catálogo:
- Caché en memoria TTL de alto rendimiento (< 50ms)
- Generación dinámica de facetas de filtrado (GET /api/v1/filters)
- Filtrado avanzado en memoria (búsqueda, categoría, marca, specs dinámicos y resolución)
- Recálculo dinámico de ofertas cuando el usuario filtra por 'enabled_stores'
- Manejo real de ofertas comunitarias en base de datos
- Compatibilidad retroactiva con GET /products
"""
import json
import re
import time
import unicodedata
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional, Sequence, Tuple, Union

from fastapi import HTTPException, status
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import delete, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import noload

from app.core.config import settings
from app.core.database import ReaderSessionLocal, run_with_short_session
from app.core.logging import get_logger
from app.core.security import sanitize_input_text
from app.collectors.catalog_urls import PERU_DEPARTMENTS
from app.collectors.category_registry import matches_category_filter
from app.collectors.color_stripper import strip_color_tokens
from app.collectors.orchestrator import orchestrator
from app.collectors.spec_extractor import (
    generate_product_features,
    merge_product_specs,
    normalize_brand,
)
from app.collectors.validators import (
    PRICE_OUTLIER_MIN_RATIO,
    validate_cross_store_prices,
    validate_product_identity,
)
from app.models.entities import (
    CancellationSuggestionEntity,
    CommunityOfferEntity,
    CommunityPostEntity,
    ComplaintEntity,
    PriceHistoryEntity,
    ProductEntity,
    StoreOfferEntity,
    User,
)
from app.models.schemas import (
    CancellationSuggestionCreateSchema,
    CancellationSuggestionSchema,
    CommunityOfferCreateSchema,
    CommunityOfferUpdateSchema,
    CommunityPhysicalOfferSchema,
    CommunityPostCreateSchema,
    CommunityPostSchema,
    CommunityPostUpdateSchema,
    ComplaintCreateSchema,
    ComplaintSchema,
    DynamicFiltersSchema,
    PriceDropNotificationSchema,
    PricePointSchema,
    ProductResponse,
    ProductSchema,
    StoreOffer,
    StorePriceSchema,
    StoreSchema,
    sanitize_community_photo_uri,
    sanitize_free_category,
)

logger = get_logger("services.catalog")

FEMININE_SPEC_KEYS = {
    "Memoria RAM",
    "Conectividad",
    "Pantalla",
    "Resolución",
    "Batería",
    "Cámara Principal",
}

FACET_SPEC_KEYS_ORDER = (
    "Memoria RAM",
    "Almacenamiento",
    "Procesador",
    "Conectividad",
    "Pantalla",
    "Resolución",
    "Cámara Principal",
    "Batería",
    "Sistema Operativo",
)

STANDARD_CATEGORY_ORDER = (
    "Smartphones",
    "Laptops",
    "Tablets",
    "TVs",
    "Impresoras",
    "Consolas",
    "Monitores",
    "Audífonos",
    "Smartwatches",
    "Audio",
    "Gaming",
    "Cámaras",
    "Almacenamiento y Redes",
    "Accesorios PC",
    "Smart Home",
)


def _capacity_sort_key(val: str) -> float:
    """Ordena capacidades numéricamente (ej. '8 GB' < '12 GB' < '128 GB' < '1 TB')."""
    m = re.search(r"(\d+(?:\.\d+)?)\s*(TB|GB|MB)?", str(val), flags=re.IGNORECASE)
    if not m:
        return 999999.0
    num = float(m.group(1))
    unit = (m.group(2) or "GB").upper()
    if unit == "TB":
        return num * 1024.0
    if unit == "MB":
        return num / 1024.0
    return num


_PRIMARY_DEVICE_CATEGORIES = frozenset(
    {
        "Laptops",
        "Tablets",
        "Smartphones",
        "TVs",
        "Monitores",
        "Consolas",
        "Impresoras",
    }
)
_ACCESSORY_LEADING_NOUN_PATTERN = re.compile(
    r"^(?:pack\s+de\s+|kit\s+(?:de\s+)?|combo\s+(?:de\s+)?)?"
    r"(?:funda|carcasa|case|mica|protector(?:\s+de\s+pantalla)?|vidrio\s+templado|"
    r"cable|adaptador|cargador|mochila|maletin|bolso|soporte|base\s+refrigerante|"
    r"estuche|correa|tinta|cartucho|toner)\b",
    re.IGNORECASE,
)
_ACCESSORY_EXPLICIT_PHRASE_PATTERN = re.compile(
    r"\b(?:"
    r"para\s+(?:laptop|notebook|tablet|ipad|celular|smartphone|iphone|tv|monitor|impresora|consola|ps5)|"
    r"vidrio\s+templado|mica\s+protectora|protector\s+de\s+pantalla|"
    r"base\s+refrigerante|tinta\s+original|cartucho\s+de\s+tinta|"
    r"cable\s+usb|cable\s+hdmi|cargador\s+(?:rapido|universal|para)|"
    r"adaptador\s+(?:usb|hdmi|vga|tipo\s*c)"
    r")\b",
    re.IGNORECASE,
)
_VALID_RAM_SIZES_GB = frozenset({4, 6, 8, 12, 16, 18, 24, 32, 36, 48, 64})


def _strip_accents_lower(text: str) -> str:
    """Normaliza texto eliminando tildes/diacríticos y convirtiendo a minúsculas."""
    if not text:
        return ""
    nfkd = unicodedata.normalize("NFKD", str(text))
    return "".join(c for c in nfkd if not unicodedata.combining(c)).lower()


def _is_accessory_title_for_primary_device(title: str) -> bool:
    """Detecta accesorios o consumibles por título para no mezclarlos con dispositivos principales."""
    norm = _strip_accents_lower(title).strip()
    if not norm:
        return False
    return bool(
        _ACCESSORY_LEADING_NOUN_PATTERN.search(norm)
        or _ACCESSORY_EXPLICIT_PHRASE_PATTERN.search(norm)
    )


def _extract_ram_gb(prod: ProductSchema) -> float:
    """Extrae la memoria RAM aproximada en GB desde tech_specs o título."""
    spec_val = (prod.tech_specs.get("Memoria RAM") or "").strip()
    if spec_val:
        parsed = _capacity_sort_key(spec_val)
        if parsed < 999999.0:
            return parsed

    norm_title = _strip_accents_lower(prod.title)
    explicit_ram = re.search(
        r"\b(\d{1,3})\s*gb\s*(?:de\s*)?(?:ram|ddr[45]x?|lpddr[45]x?|unificada)\b"
        r"|\bram\s*(?:de\s*)?(\d{1,3})\s*gb\b",
        norm_title,
    )
    if explicit_ram:
        raw_num = explicit_ram.group(1) or explicit_ram.group(2)
        if raw_num:
            return float(raw_num)

    for m in re.finditer(r"(?<!\d)(\d{1,2})\s*gb\b", norm_title):
        val = int(m.group(1))
        if val in _VALID_RAM_SIZES_GB:
            return float(val)
    return 0.0


def _extract_storage_gb(prod: ProductSchema) -> float:
    """Extrae el almacenamiento aproximado en GB desde tech_specs o título."""
    spec_val = (prod.tech_specs.get("Almacenamiento") or "").strip()
    if spec_val:
        parsed = _capacity_sort_key(spec_val)
        if parsed < 999999.0:
            return parsed

    norm_title = _strip_accents_lower(prod.title)
    tb_match = re.search(r"(\d+(?:\.\d+)?)\s*tb\b", norm_title)
    if tb_match:
        return float(tb_match.group(1)) * 1024.0

    gb_vals = [
        float(m.group(1))
        for m in re.finditer(r"(?<!\d)(\d{2,4})\s*gb\b", norm_title)
        if float(m.group(1)) >= 64.0
    ]
    return max(gb_vals) if gb_vals else 0.0


def _extract_cpu_and_gpu_score(prod: ProductSchema) -> float:
    """Evalúa capacidad de procesador y GPU para rankear equipos de alto rendimiento."""
    text = _strip_accents_lower(
        f"{prod.tech_specs.get('Procesador', '')} {prod.title}"
    )
    score = 0.0
    if re.search(
        r"\b(?:core\s+ultra\s+9|core\s+i9|i9\b|ryzen\s+9|apple\s+m4|m4\b|m3\s+(?:pro|max))\b",
        text,
    ):
        score += 34.0
    elif re.search(
        r"\b(?:core\s+ultra\s+7|core\s+i7|i7\b|ryzen\s+7|apple\s+m3|m3\b|m2\s+(?:pro|max)|m1\s+(?:pro|max))\b",
        text,
    ):
        score += 26.0
    elif re.search(
        r"\b(?:core\s+ultra\s+5|core\s+i5|i5\b|ryzen\s+5|apple\s+m2|m2\b|apple\s+m1|m1\b|snapdragon\s+x)\b",
        text,
    ):
        score += 16.0
    elif re.search(r"\b(?:core\s+i3|i3\b|ryzen\s+3)\b", text):
        score += 4.0
    elif re.search(
        r"\b(?:celeron|pentium|athlon|n4020|n4120|n4500|n100|n200|chromebook)\b",
        text,
    ):
        score -= 28.0

    if re.search(r"\b(?:rtx\s*(?:40[6-9]0|50\d0))\b", text):
        score += 16.0
    elif re.search(r"\b(?:rtx\b|radeon\s+rx)\b", text):
        score += 12.0
    elif re.search(r"\b(?:gtx\b|mx\d{3})\b", text):
        score += 5.0

    return score


_PRODUCTS_LIST_ADAPTER = TypeAdapter(List[ProductSchema])
_PRODUCTS_RESPONSE_CACHE_TTL_SECONDS = 1800.0


class CatalogService:
    def __init__(self):
        self._cached_products: Optional[List[ProductSchema]] = None
        self._cache_timestamp: float = 0.0
        self._products_query_cache: Dict[Tuple[Any, ...], Tuple[float, float, List[ProductSchema]]] = {}
        self._products_json_cache: Dict[Tuple[Any, ...], Tuple[float, float, bytes]] = {}
        self._categories_cache: Dict[Tuple[str, str], Tuple[float, Dict[str, Any], bytes]] = {}

    def invalidate_cache(self) -> None:
        """Invalida la caché en memoria para forzar lectura fresca de BD."""
        self._cached_products = None
        self._cache_timestamp = 0.0
        self._products_query_cache.clear()
        self._products_json_cache.clear()
        self._categories_cache.clear()

    @staticmethod
    def _build_products_cache_key(
        *,
        search: Optional[str],
        category: Optional[str],
        brand: Optional[str],
        processor: Optional[str],
        ram: Optional[str],
        storage: Optional[str],
        tv_resolution: Optional[str],
        connectivity: Optional[str],
        screen: Optional[str],
        os_filter: Optional[str],
        dynamic_specs: Optional[Dict[str, str]],
        enabled_stores: Optional[str],
        sort_order: Optional[str],
        limit: Optional[int],
        offset: int,
        store: Optional[str],
        min_stores: Optional[int],
        sort: Optional[str],
        preferred_categories: Optional[str] = None,
    ) -> Tuple[Any, ...]:
        dyn_key = tuple(sorted((str(k), str(v)) for k, v in (dynamic_specs or {}).items()))
        pref_key = ",".join(
            c.strip().lower() for c in (preferred_categories or "").split(",") if c.strip()
        )
        return (
            search or "",
            category or "",
            brand or "",
            processor or "",
            ram or "",
            storage or "",
            tv_resolution or "",
            connectivity or "",
            screen or "",
            os_filter or "",
            dyn_key,
            enabled_stores or "",
            sort_order or "",
            limit,
            max(0, int(offset or 0)),
            store or "",
            min_stores,
            sort or "",
            pref_key,
        )

    def has_fresh_base_products_cache(self) -> bool:
        """Indica si el snapshot base en RAM existe y no ha expirado su TTL."""
        return (
            self._cached_products is not None
            and (time.time() - self._cache_timestamp) < _PRODUCTS_RESPONSE_CACHE_TTL_SECONDS
        )

    async def _get_base_products(self, session: Optional[AsyncSession] = None) -> List[ProductSchema]:
        """Retorna la lista de productos base desde caché TTL 1800s o mediante 3 consultas planas `noload`."""
        now = time.time()
        if (
            self._cached_products is not None
            and (now - self._cache_timestamp) < _PRODUCTS_RESPONSE_CACHE_TTL_SECONDS
        ):
            return self._cached_products

        if session is None:
            raise RuntimeError("Se requiere AsyncSession ante un cache miss de _cached_products.")

        prod_res = await session.execute(
            select(ProductEntity).options(
                noload(ProductEntity.store_offers),
                noload(ProductEntity.price_history),
                noload(ProductEntity.community_offers),
                noload(ProductEntity.community_posts),
            )
        )
        entities = prod_res.scalars().all()

        offers_res = await session.execute(
            select(
                StoreOfferEntity.product_id,
                StoreOfferEntity.store_id,
                StoreOfferEntity.store_name,
                StoreOfferEntity.price,
                StoreOfferEntity.original_price,
                StoreOfferEntity.offer_url,
                StoreOfferEntity.is_best_price,
            ).where(StoreOfferEntity.price > 0)
        )
        offers_by_prod: Dict[str, List[StorePriceSchema]] = {}
        for prod_id, store_id, store_name, price_val, orig_val, offer_url, is_best in offers_res.all():
            offers_by_prod.setdefault(prod_id, []).append(
                StorePriceSchema(
                    store_id=store_id,
                    store_name=store_name,
                    price=price_val,
                    original_price=orig_val,
                    offer_url=offer_url,
                    is_best_price=is_best,
                )
            )

        hist_res = await session.execute(
            select(
                PriceHistoryEntity.product_id,
                PriceHistoryEntity.day_offset,
                PriceHistoryEntity.date_label,
                PriceHistoryEntity.price,
                PriceHistoryEntity.recorded_date,
            ).where(PriceHistoryEntity.day_offset >= -30)
        )
        history_by_prod: Dict[str, List[Tuple[int, str, float, Optional[str]]]] = {}
        for prod_id, day_off, date_lbl, h_price, rec_date in hist_res.all():
            history_by_prod.setdefault(prod_id, []).append((day_off, date_lbl, h_price, rec_date))

        schemas: List[ProductSchema] = []
        for p in entities:
            clean_title = strip_color_tokens(p.title) or p.title
            raw_features = json.loads(p.features_json) if p.features_json else []
            raw_specs = json.loads(p.tech_specs_json) if p.tech_specs_json else {}

            # Normalizar y asegurar specs completos y estandarizados
            tech_specs = merge_product_specs(
                specs_list=[raw_specs],
                base_specs=raw_specs,
                title=clean_title,
            )
            brand = tech_specs.get("Marca") or normalize_brand(p.brand, clean_title)
            if brand:
                tech_specs["Marca"] = brand

            features = generate_product_features(
                soup=None,
                tech_specs=tech_specs,
                title=clean_title,
                existing_features=raw_features,
            )

            raw_store_prices = offers_by_prod.get(p.id, [])
            store_prices = validate_cross_store_prices(raw_store_prices)
            store_prices.sort(key=lambda x: x.price)
            for idx, sp_item in enumerate(store_prices):
                sp_item.is_best_price = idx == 0

            if store_prices:
                eff_best_price = store_prices[0].price
                eff_best_store = store_prices[0].store_name
                eff_best_url = store_prices[0].offer_url
                eff_orig_price = store_prices[0].original_price or eff_best_price
                if eff_orig_price < eff_best_price:
                    eff_orig_price = eff_best_price
                eff_discount = (
                    round(((eff_orig_price - eff_best_price) / eff_orig_price) * 100)
                    if eff_orig_price > eff_best_price
                    else 0
                )
                eff_count = len(store_prices)
            else:
                eff_best_price = p.best_price
                eff_best_store = p.best_store_name
                eff_best_url = getattr(p, "best_store_url", "") or ""
                eff_orig_price = p.original_price
                eff_discount = p.discount_percentage
                eff_count = p.available_stores_count

            price_history: List[PricePointSchema] = [
                PricePointSchema(
                    day_offset=day_off,
                    date_label=date_lbl,
                    price=h_price,
                    recorded_date=rec_date,
                )
                for day_off, date_lbl, h_price, rec_date in history_by_prod.get(p.id, [])
                if (h_price + 1e-9) >= (eff_best_price * PRICE_OUTLIER_MIN_RATIO)
            ]
            price_history.sort(key=lambda x: x.day_offset)

            unique_dates = {hp.date_label for hp in price_history}
            effective_price_history = price_history
            eff_days_tracked = max(
                1,
                len(unique_dates) if unique_dates else int(getattr(p, "days_tracked", 1) or 1),
            )

            hist_min_val = (
                min([hp.price for hp in price_history] + [eff_best_price])
                if price_history
                else eff_best_price
            )
            is_hist_min = bool(eff_best_price <= hist_min_val)

            prev_best_p = getattr(p, "previous_best_price", None)
            if len(price_history) >= 2:
                prev_day_p = price_history[-2].price
                if prev_best_p is None or prev_day_p != eff_best_price:
                    prev_best_p = prev_day_p
            if prev_best_p is None:
                prev_best_p = eff_orig_price

            drop_amt = getattr(p, "price_drop_amount", 0.0) or 0.0
            calc_drop = round(max(0.0, float(prev_best_p) - float(eff_best_price)), 2)
            if calc_drop > 0:
                drop_amt = calc_drop

            schemas.append(
                ProductSchema(
                    id=p.id,
                    title=clean_title,
                    category=p.category,
                    brand=brand,
                    best_price=eff_best_price,
                    original_price=eff_orig_price,
                    best_store_name=eff_best_store,
                    best_store_url=eff_best_url,
                    product_url=eff_best_url,
                    previous_best_price=prev_best_p,
                    price_drop_amount=drop_amt,
                    days_tracked=eff_days_tracked,
                    discount_percentage=eff_discount,
                    available_stores_count=eff_count,
                    image_url=p.image_url,
                    description=p.description,
                    features=features,
                    is_favorite=p.is_favorite,
                    store_prices=store_prices,
                    historical_min_price=hist_min_val,
                    tech_specs=tech_specs,
                    is_historical_min=is_hist_min,
                    price_history_30_days=effective_price_history,
                )
            )

        self._cached_products = schemas
        self._cache_timestamp = now
        return schemas

    async def get_dynamic_filters(self, session: Optional[AsyncSession] = None) -> DynamicFiltersSchema:
        """
        Calcula dinámicamente las categorías, marcas por categoría y facetas de
        especificaciones técnicas por categoría a partir de los productos activos en BD.
        """
        products = await self._get_base_products(session)

        # 1. Categorías activas ordenadas
        present_cats = {p.category for p in products if p.category}
        ordered_cats = [c for c in STANDARD_CATEGORY_ORDER if c in present_cats]
        for extra_cat in sorted(present_cats - set(ordered_cats)):
            ordered_cats.append(extra_cat)

        categories = ["Todos"] + ordered_cats

        # 2. Marcas por categoría
        all_brands = sorted(
            {
                (p.brand or p.tech_specs.get("Marca", "")).strip()
                for p in products
                if (p.brand or p.tech_specs.get("Marca", "")).strip()
            }
        )
        brands_by_category: Dict[str, List[str]] = {
            "Todos": ["Todas"] + all_brands,
        }
        for cat in ordered_cats:
            cat_brands = sorted(
                {
                    (p.brand or p.tech_specs.get("Marca", "")).strip()
                    for p in products
                    if p.category == cat and (p.brand or p.tech_specs.get("Marca", "")).strip()
                }
            )
            brands_by_category[cat] = ["Todas"] + cat_brands

        # 3. Especificaciones técnicas por categoría
        specs_by_category: Dict[str, Dict[str, List[str]]] = {}

        for cat in ordered_cats:
            cat_products = [p for p in products if p.category == cat]
            cat_specs_map: Dict[str, List[str]] = {}

            for spec_key in FACET_SPEC_KEYS_ORDER:
                values_set = {
                    p.tech_specs[spec_key].strip()
                    for p in cat_products
                    if spec_key in p.tech_specs and p.tech_specs[spec_key].strip()
                }
                if not values_set:
                    continue

                if spec_key in {"Memoria RAM", "Almacenamiento"}:
                    sorted_vals = sorted(values_set, key=lambda v: (_capacity_sort_key(v), v))
                else:
                    sorted_vals = sorted(values_set)

                default_prefix = "Todas" if spec_key in FEMININE_SPEC_KEYS else "Todos"
                cat_specs_map[spec_key] = [default_prefix] + sorted_vals

            specs_by_category[cat] = cat_specs_map

        return DynamicFiltersSchema(
            categories=categories,
            brands_by_category=brands_by_category,
            specs_by_category=specs_by_category,
            brandsByCategory=brands_by_category,
            specsByCategory=specs_by_category,
        )

    async def get_products(
        self,
        session: Optional[AsyncSession] = None,
        search: Optional[str] = None,
        category: Optional[str] = None,
        brand: Optional[str] = None,
        processor: Optional[str] = None,
        ram: Optional[str] = None,
        storage: Optional[str] = None,
        tv_resolution: Optional[str] = None,
        connectivity: Optional[str] = None,
        screen: Optional[str] = None,
        os_filter: Optional[str] = None,
        dynamic_specs: Optional[Dict[str, str]] = None,
        enabled_stores: Optional[str] = None,
        sort_order: Optional[Literal["LOW_TO_HIGH", "HIGH_TO_LOW"]] = None,
        limit: Optional[int] = None,
        offset: int = 0,
        store: Optional[str] = None,
        min_stores: Optional[int] = None,
        sort: Optional[str] = None,
        preferred_categories: Optional[str] = None,
    ) -> List[ProductSchema]:
        """Filtra y ordena el catálogo en memoria respondiendo en < 50ms."""
        products = await self._get_base_products(session)
        cache_key = self._build_products_cache_key(
            search=search,
            category=category,
            brand=brand,
            processor=processor,
            ram=ram,
            storage=storage,
            tv_resolution=tv_resolution,
            connectivity=connectivity,
            screen=screen,
            os_filter=os_filter,
            dynamic_specs=dynamic_specs,
            enabled_stores=enabled_stores,
            sort_order=sort_order,
            limit=limit,
            offset=offset,
            store=store,
            min_stores=min_stores,
            sort=sort,
            preferred_categories=preferred_categories,
        )
        now = time.time()
        cached_entry = self._products_query_cache.get(cache_key)
        if (
            cached_entry is not None
            and cached_entry[1] == self._cache_timestamp
            and (now - cached_entry[0]) < _PRODUCTS_RESPONSE_CACHE_TTL_SECONDS
        ):
            return cached_entry[2]

        results: List[ProductSchema] = []

        allowed_store_ids = set()
        if enabled_stores:
            allowed_store_ids = {
                s.strip().lower() for s in enabled_stores.split(",") if s.strip()
            }

        def _normalize_text(text: str) -> str:
            if not text:
                return ""
            nfkd = unicodedata.normalize("NFKD", text)
            return "".join(c for c in nfkd if not unicodedata.combining(c)).lower().replace('"', ' ').replace("'", ' ').replace('/', ' ')

        def _is_active_filter(val: Optional[str]) -> bool:
            if not val:
                return False
            return val.strip().lower() not in {"", "todos", "todas", "all"}

        search_tokens = _normalize_text(search).split() if search and search.strip() else []
        category_term = category.strip() if _is_active_filter(category) else None
        brand_term = brand.strip().lower() if _is_active_filter(brand) else None
        store_term = store.strip().lower() if _is_active_filter(store) else None

        for prod in products:
            if category_term and not matches_category_filter(prod.category, category_term):
                continue

            if search_tokens:
                prod_searchable = _normalize_text(
                    f"{prod.title} {prod.brand} {prod.category} {prod.best_store_name} {prod.description} {' '.join(prod.features)} {' '.join(str(v) for v in prod.tech_specs.values())}"
                )
                if not all(token in prod_searchable for token in search_tokens):
                    continue

            if brand_term:
                prod_brand = (prod.brand or prod.tech_specs.get("Marca", "")).lower()
                if brand_term not in prod.title.lower() and brand_term != prod_brand:
                    continue

            if _is_active_filter(processor):
                p_query = processor.lower().strip()  # type: ignore[union-attr]
                p_spec = prod.tech_specs.get("Procesador", "").lower()
                if p_query not in prod.title.lower() and p_query not in p_spec:
                    continue

            if _is_active_filter(ram):
                r_query = ram.lower().replace(" ", "")  # type: ignore[union-attr]
                r_spec = prod.tech_specs.get("Memoria RAM", "").lower().replace(" ", "")
                if r_spec:
                    if r_query != r_spec and r_query not in r_spec:
                        continue
                else:
                    num_match = re.search(r"(\d+)", r_query)
                    num = num_match.group(1) if num_match else r_query
                    if not re.search(rf"(?<!\d){num}\s*gb\b", prod.title.lower()):
                        continue

            if _is_active_filter(storage):
                s_query = storage.lower().replace(" ", "")  # type: ignore[union-attr]
                s_spec = prod.tech_specs.get("Almacenamiento", "").lower().replace(" ", "")
                if s_spec:
                    if s_query != s_spec and s_query not in s_spec:
                        continue
                else:
                    num_match = re.search(r"(\d+)", s_query)
                    num = num_match.group(1) if num_match else s_query
                    unit = "tb" if "tb" in s_query else "gb"
                    if not re.search(rf"(?<!\d){num}\s*{unit}\b", prod.title.lower()):
                        continue

            if _is_active_filter(tv_resolution):
                t_query = tv_resolution.lower().strip()  # type: ignore[union-attr]
                t_spec = prod.tech_specs.get("Resolución", "").lower()
                feats = " ".join(prod.features).lower()
                if (
                    t_query not in prod.title.lower()
                    and t_query not in t_spec
                    and t_query not in feats
                ):
                    continue

            if _is_active_filter(connectivity):
                c_query = connectivity.lower().strip()  # type: ignore[union-attr]
                c_spec = prod.tech_specs.get("Conectividad", "").lower()
                if c_query not in prod.title.lower() and c_query not in c_spec:
                    continue

            if _is_active_filter(screen):
                sc_query = screen.lower().strip()  # type: ignore[union-attr]
                sc_spec = prod.tech_specs.get("Pantalla", "").lower()
                if sc_query not in prod.title.lower() and sc_query not in sc_spec:
                    continue

            if _is_active_filter(os_filter):
                os_query = os_filter.lower().strip()  # type: ignore[union-attr]
                os_spec = prod.tech_specs.get("Sistema Operativo", "").lower()
                if os_query not in prod.title.lower() and os_query not in os_spec:
                    continue

            # Filtros dinámicos arbitrarios sobre tech_specs (ej. ?Memoria RAM=12 GB o ?Conectividad=5G)
            if dynamic_specs:
                matched_dynamic = True
                for d_key, d_val in dynamic_specs.items():
                    if not _is_active_filter(d_val):
                        continue
                    q_norm = d_val.lower().replace(" ", "")
                    spec_val_norm = prod.tech_specs.get(d_key, "").lower().replace(" ", "")
                    if q_norm not in spec_val_norm and q_norm not in prod.title.lower().replace(" ", ""):
                        matched_dynamic = False
                        break
                if not matched_dynamic:
                    continue

            # Recálculo dinámico solo cuando el cliente filtra `enabled_stores`
            if not allowed_store_ids:
                if store_term and not any(
                    sp.store_id.lower() == store_term or sp.store_name.lower() == store_term
                    for sp in prod.store_prices
                ):
                    continue
                if min_stores is not None and len(prod.store_prices) < int(min_stores):
                    continue
                results.append(prod)
                continue

            effective_store_prices = [
                sp for sp in prod.store_prices if sp.store_id.lower() in allowed_store_ids
            ]
            if not effective_store_prices:
                continue

            sorted_stores = sorted(effective_store_prices, key=lambda x: x.price)
            adjusted_stores = [
                StorePriceSchema(
                    store_id=sp.store_id,
                    store_name=sp.store_name,
                    price=sp.price,
                    original_price=sp.original_price,
                    offer_url=sp.offer_url,
                    is_best_price=(idx == 0),
                )
                for idx, sp in enumerate(sorted_stores)
            ]

            if store_term and not any(
                sp.store_id.lower() == store_term or sp.store_name.lower() == store_term
                for sp in adjusted_stores
            ):
                continue

            if min_stores is not None and len(adjusted_stores) < int(min_stores):
                continue

            if adjusted_stores:
                effective_best_price = adjusted_stores[0].price
                effective_best_store = adjusted_stores[0].store_name
                effective_best_url = adjusted_stores[0].offer_url
                effective_orig_price = adjusted_stores[0].original_price or effective_best_price
                effective_discount = (
                    round(((effective_orig_price - effective_best_price) / effective_orig_price) * 100)
                    if effective_orig_price > effective_best_price
                    else 0
                )
            else:
                effective_best_price = prod.best_price
                effective_best_store = prod.best_store_name
                effective_best_url = prod.best_store_url
                effective_orig_price = prod.original_price or prod.best_price
                effective_discount = prod.discount_percentage

            eff_prev_best = prod.previous_best_price or effective_orig_price
            eff_drop = round(max(0.0, float(eff_prev_best) - float(effective_best_price)), 2)

            result_item = ProductSchema(
                id=prod.id,
                title=prod.title,
                category=prod.category,
                brand=prod.brand,
                best_price=effective_best_price,
                original_price=effective_orig_price,
                best_store_name=effective_best_store,
                best_store_url=effective_best_url,
                product_url=effective_best_url,
                previous_best_price=eff_prev_best,
                price_drop_amount=eff_drop,
                days_tracked=prod.days_tracked,
                discount_percentage=effective_discount,
                available_stores_count=len(adjusted_stores),
                image_url=prod.image_url,
                description=prod.description,
                features=prod.features,
                is_favorite=prod.is_favorite,
                store_prices=adjusted_stores,
                historical_min_price=prod.historical_min_price,
                tech_specs=prod.tech_specs,
                is_historical_min=(
                    effective_best_price <= prod.historical_min_price
                    if prod.historical_min_price
                    else True
                ),
                price_history_30_days=prod.price_history_30_days,
            )
            results.append(result_item)

        sort_term = sort.strip().lower() if sort else None
        if sort_term == "price_asc" or (sort_term is None and sort_order == "LOW_TO_HIGH"):
            results.sort(key=lambda x: x.best_price, reverse=False)
        elif sort_term == "price_desc" or (sort_term is None and sort_order == "HIGH_TO_LOW"):
            results.sort(key=lambda x: x.best_price, reverse=True)
        elif sort_term == "discount":
            results.sort(key=lambda x: (-x.discount_percentage, -x.available_stores_count, x.best_price))
        elif sort_term == "stores_desc":
            results.sort(key=lambda x: (-x.available_stores_count, -x.discount_percentage, x.best_price))
        else:
            results.sort(
                key=lambda x: (
                    -(1 if x.available_stores_count >= 2 else 0),
                    -x.available_stores_count,
                    -x.discount_percentage,
                    x.best_price,
                )
            )

        if preferred_categories and not category_term:
            pref_cats = [
                c.strip()
                for c in preferred_categories.split(",")
                if _is_active_filter(c)
            ]
            if pref_cats:
                results.sort(
                    key=lambda prod: 0
                    if any(matches_category_filter(prod.category, pref) for pref in pref_cats)
                    else 1
                )

        safe_offset = max(0, int(offset or 0))
        sliced = (
            results[safe_offset : safe_offset + int(limit)]
            if limit is not None
            else results[safe_offset:]
        )
        if len(self._products_query_cache) > 128:
            self._products_query_cache.clear()
        self._products_query_cache[cache_key] = (now, self._cache_timestamp, sliced)
        return sliced

    async def get_products_serialized_json(
        self,
        session: Optional[AsyncSession] = None,
        search: Optional[str] = None,
        category: Optional[str] = None,
        brand: Optional[str] = None,
        processor: Optional[str] = None,
        ram: Optional[str] = None,
        storage: Optional[str] = None,
        tv_resolution: Optional[str] = None,
        connectivity: Optional[str] = None,
        screen: Optional[str] = None,
        os_filter: Optional[str] = None,
        dynamic_specs: Optional[Dict[str, str]] = None,
        enabled_stores: Optional[str] = None,
        sort_order: Optional[Literal["LOW_TO_HIGH", "HIGH_TO_LOW"]] = None,
        limit: Optional[int] = None,
        offset: int = 0,
        store: Optional[str] = None,
        min_stores: Optional[int] = None,
        sort: Optional[str] = None,
        preferred_categories: Optional[str] = None,
    ) -> bytes:
        """Retorna el JSON UTF-8 pre-serializado de `get_products` usando caché en memoria de 1800s."""
        cache_key = self._build_products_cache_key(
            search=search,
            category=category,
            brand=brand,
            processor=processor,
            ram=ram,
            storage=storage,
            tv_resolution=tv_resolution,
            connectivity=connectivity,
            screen=screen,
            os_filter=os_filter,
            dynamic_specs=dynamic_specs,
            enabled_stores=enabled_stores,
            sort_order=sort_order,
            limit=limit,
            offset=offset,
            store=store,
            min_stores=min_stores,
            sort=sort,
            preferred_categories=preferred_categories,
        )
        now = time.time()
        cached_json = self._products_json_cache.get(cache_key)
        if (
            self._cached_products is not None
            and cached_json is not None
            and cached_json[1] == self._cache_timestamp
            and (now - cached_json[0]) < _PRODUCTS_RESPONSE_CACHE_TTL_SECONDS
        ):
            return cached_json[2]

        await self._get_base_products(session)
        now = time.time()
        cached_json = self._products_json_cache.get(cache_key)
        if (
            cached_json is not None
            and cached_json[1] == self._cache_timestamp
            and (now - cached_json[0]) < _PRODUCTS_RESPONSE_CACHE_TTL_SECONDS
        ):
            return cached_json[2]

        items = await self.get_products(
            session=session,
            search=search,
            category=category,
            brand=brand,
            processor=processor,
            ram=ram,
            storage=storage,
            tv_resolution=tv_resolution,
            connectivity=connectivity,
            screen=screen,
            os_filter=os_filter,
            dynamic_specs=dynamic_specs,
            enabled_stores=enabled_stores,
            sort_order=sort_order,
            limit=limit,
            offset=offset,
            store=store,
            min_stores=min_stores,
            sort=sort,
            preferred_categories=preferred_categories,
        )
        payload_bytes = _PRODUCTS_LIST_ADAPTER.dump_json(items, by_alias=True)
        if len(self._products_json_cache) > 128:
            self._products_json_cache.clear()
        self._products_json_cache[cache_key] = (time.time(), self._cache_timestamp, payload_bytes)
        return payload_bytes

    @staticmethod
    def build_categories_cache_key(
        store: Optional[str] = None,
        enabled_stores: Optional[str] = None,
    ) -> Tuple[str, str]:
        clean_store = (
            store.strip().lower()
            if store and store.strip().lower() not in {"", "todos", "todas", "all"}
            else ""
        )
        allowed_store_ids = (
            sorted({s.strip().lower() for s in enabled_stores.split(",") if s.strip()})
            if enabled_stores
            else []
        )
        return (clean_store, ",".join(allowed_store_ids))

    def get_cached_categories_serialized_json(
        self,
        store: Optional[str] = None,
        enabled_stores: Optional[str] = None,
    ) -> Optional[bytes]:
        """Retorna los bytes JSON cacheados de /categories si existen en RAM dentro del TTL."""
        cache_key = self.build_categories_cache_key(store=store, enabled_stores=enabled_stores)
        now = time.time()
        cached_entry = self._categories_cache.get(cache_key)
        if (
            cached_entry is not None
            and (now - cached_entry[0]) < _PRODUCTS_RESPONSE_CACHE_TTL_SECONDS
        ):
            return cached_entry[2]
        return None

    async def _get_or_build_categories_entry(
        self,
        session: Optional[AsyncSession] = None,
        *,
        store: Optional[str] = None,
        enabled_stores: Optional[str] = None,
    ) -> Tuple[Dict[str, Any], bytes]:
        """Obtiene o construye por `GROUP BY` el resumen ligero de categorías activas con caché TTL 1800s."""
        clean_store, allowed_csv = self.build_categories_cache_key(
            store=store, enabled_stores=enabled_stores
        )
        allowed_store_ids = [s for s in allowed_csv.split(",") if s]

        cache_key = (clean_store, allowed_csv)
        now = time.time()
        cached_entry = self._categories_cache.get(cache_key)
        if (
            cached_entry is not None
            and (now - cached_entry[0]) < _PRODUCTS_RESPONSE_CACHE_TTL_SECONDS
        ):
            return (cached_entry[1], cached_entry[2])

        if session is None:
            raise RuntimeError("Se requiere AsyncSession ante un cache miss de /categories.")

        offer_conditions: List[Any] = [
            StoreOfferEntity.product_id == ProductEntity.id,
            StoreOfferEntity.price > 0,
        ]
        if hasattr(StoreOfferEntity, "in_stock"):
            offer_conditions.append(getattr(StoreOfferEntity, "in_stock").is_(True))
        if allowed_store_ids:
            offer_conditions.append(func.lower(StoreOfferEntity.store_id).in_(allowed_store_ids))
        if clean_store:
            offer_conditions.append(
                or_(
                    func.lower(StoreOfferEntity.store_id) == clean_store,
                    func.lower(StoreOfferEntity.store_name) == clean_store,
                )
            )

        stmt = (
            select(ProductEntity.category, func.count(ProductEntity.id))
            .where(
                ProductEntity.category.is_not(None),
                ProductEntity.category != "",
                exists(select(1).where(*offer_conditions)),
            )
            .group_by(ProductEntity.category)
        )
        rows = (await session.execute(stmt)).all()

        order_idx = {cat_name: idx for idx, cat_name in enumerate(STANDARD_CATEGORY_ORDER)}
        active_rows = [(str(cat_name).strip(), int(cnt)) for cat_name, cnt in rows if cat_name and int(cnt) > 0]
        active_rows.sort(
            key=lambda kv: (0, order_idx[kv[0]], "") if kv[0] in order_idx else (1, 0, kv[0].lower())
        )

        payload: Dict[str, Any] = {
            "total_products": sum(cnt for _, cnt in active_rows),
            "categories": [{"name": cat_name, "count": cnt} for cat_name, cnt in active_rows],
        }
        payload_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

        if len(self._categories_cache) > 128:
            self._categories_cache.clear()
        self._categories_cache[cache_key] = (time.time(), payload, payload_bytes)
        return (payload, payload_bytes)

    async def get_categories(
        self,
        session: Optional[AsyncSession] = None,
        store: Optional[str] = None,
        enabled_stores: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Retorna las categorías activas y conteo real por categoría."""
        payload, _ = await self._get_or_build_categories_entry(
            session=session, store=store, enabled_stores=enabled_stores
        )
        return payload

    async def get_categories_serialized_json(
        self,
        session: Optional[AsyncSession] = None,
        store: Optional[str] = None,
        enabled_stores: Optional[str] = None,
    ) -> bytes:
        """Retorna el JSON UTF-8 pre-serializado de `GET /api/v1/categories` con caché 1800s."""
        _, payload_bytes = await self._get_or_build_categories_entry(
            session=session, store=store, enabled_stores=enabled_stores
        )
        return payload_bytes

    async def prewarm_default_products_cache(
        self,
        session: Optional[AsyncSession] = None,
    ) -> int:
        """Pre-calienta en RAM el JSON completo por defecto de `GET /api/v1/products` y `GET /api/v1/categories`."""
        if session is not None:
            payload = await self.get_products_serialized_json(session=session)
            await self.get_categories_serialized_json(session=session)
            return len(payload)

        async def _prewarm(read_session: AsyncSession) -> int:
            payload = await self.get_products_serialized_json(session=read_session)
            await self.get_categories_serialized_json(session=read_session)
            return len(payload)

        return await run_with_short_session(
            _prewarm,
            session_factory=ReaderSessionLocal,
            max_attempts=2,
            operation_name="prewarm_default_products_cache",
        )

    async def get_product_by_id(
        self, product_id: str, session: Optional[AsyncSession] = None
    ) -> Optional[ProductSchema]:
        """Retorna el detalle completo de un producto por su ID."""
        products = await self._get_base_products(session)
        for p in products:
            if p.id == product_id:
                return p
        return None

    async def get_price_drop_notifications(
        self,
        session: Optional[AsyncSession] = None,
        product_ids: Optional[str] = None,
    ) -> List[PriceDropNotificationSchema]:
        """
        Retorna la lista de productos que han bajado de precio respecto a su precio anterior
        o regular para alimentar las notificaciones de favoritos en Android.
        """
        from zoneinfo import ZoneInfo

        products = await self._get_base_products(session)
        filter_ids = None
        if product_ids:
            filter_ids = {pid.strip() for pid in product_ids.split(",") if pid.strip()}

        now_peru_iso = datetime.now(ZoneInfo("America/Lima")).isoformat()
        notifications: List[PriceDropNotificationSchema] = []

        for p in products:
            if filter_ids and p.id not in filter_ids:
                continue
            old_p = p.previous_best_price if (p.previous_best_price and p.previous_best_price > p.best_price) else p.original_price
            drop_amt = round(max(0.0, float(old_p) - float(p.best_price)), 2)
            if drop_amt <= 0.0:
                continue
            best_url = p.best_store_url or (p.store_prices[0].offer_url if p.store_prices else "")
            if not best_url:
                continue
            notifications.append(
                PriceDropNotificationSchema(
                    product_id=p.id,
                    product_title=p.title,
                    old_price=round(float(old_p), 2),
                    new_price=round(float(p.best_price), 2),
                    drop_amount=drop_amt,
                    store_name=p.best_store_name,
                    product_url=best_url,
                    image_url=p.image_url,
                    timestamp=now_peru_iso,
                )
            )

        notifications.sort(key=lambda x: x.drop_amount, reverse=True)
        return notifications

    def get_stores(self) -> List[StoreSchema]:
        """Retorna el listado de las tiendas oficiales y el estado de su Circuit Breaker."""
        statuses = orchestrator.get_stores_status()
        return [
            StoreSchema(
                id=s["id"],
                name=s["name"],
                code=s["code"],
                is_enabled=s["is_enabled"],
                circuit_status=s["circuit_status"],
            )
            for s in statuses
        ]

    @staticmethod
    def _is_ghost_community_record(
        author_name: Optional[str] = None,
        text_content: Optional[str] = None,
        title: Optional[str] = None,
        price: Optional[float] = None,
    ) -> bool:
        """Detecta y bloquea el registro fantasma de pruebas ('Usuario Real' / 'Precio en liquidación de vitrina')."""
        author_l = (author_name or "").strip().lower()
        text_l = (text_content or "").strip().lower()
        title_l = (title or "").strip().lower()
        if "usuario real" in author_l:
            return True
        if "liquidación de vitrina" in text_l or "liquidacion de vitrina" in text_l:
            return True
        if "liquidación de vitrina" in title_l or "liquidacion de vitrina" in title_l:
            return True
        return False

    async def purge_ghost_community_data(self, session: AsyncSession) -> None:
        """Elimina definitivamente registros fantasma de 'Usuario Real' en community_posts y community_offers."""
        try:
            await session.execute(
                delete(CommunityPostEntity).where(
                    (CommunityPostEntity.author_name.ilike("%Usuario Real%"))
                    | (CommunityPostEntity.content.ilike("%liquidación de vitrina%"))
                    | (CommunityPostEntity.title.ilike("%liquidación de vitrina%"))
                )
            )
            await session.execute(
                delete(CommunityOfferEntity).where(
                    (CommunityOfferEntity.author_name.ilike("%Usuario Real%"))
                    | (CommunityOfferEntity.comment.ilike("%liquidación de vitrina%"))
                    | (CommunityOfferEntity.price_found == 3699.0)
                )
            )
            await session.commit()
        except Exception:
            await session.rollback()

    @staticmethod
    def _is_category_product_id(product_id: Optional[str]) -> bool:
        """Retorna True si el product_id sigue la convención genérica 'cat_<categoria>'."""
        cleaned = (product_id or "").strip()
        return cleaned.lower().startswith("cat_") and bool(cleaned[4:].strip())

    @staticmethod
    def _resolve_community_author_name(
        raw_author_name: Optional[str],
        current_user: Optional[User],
    ) -> str:
        """Resuelve el nombre visible del autor usando el nombre real del usuario autenticado cuando falta o es genérico."""
        cleaned = (raw_author_name or "").strip()
        if not cleaned or cleaned.lower() in {"usuario comunidad", "usuario finprice"}:
            user_full_name = (getattr(current_user, "full_name", None) or "").strip()
            if user_full_name:
                cleaned = user_full_name
            else:
                email_val = (getattr(current_user, "email", None) or "").strip()
                cleaned = email_val.split("@", 1)[0].strip() if "@" in email_val else email_val
        return sanitize_input_text(cleaned or "Usuario FinPrice", max_length=80) or "Usuario FinPrice"

    @staticmethod
    def _serialize_community_offer(o: CommunityOfferEntity) -> CommunityPhysicalOfferSchema:
        """Serializa una entidad de oferta comunitaria incluyendo su categoría libre."""
        return CommunityPhysicalOfferSchema(
            id=o.id,
            product_id=o.product_id,
            product_name=o.product_name,
            category=o.category,
            physical_store_name=o.physical_store_name,
            department=o.department,
            province=o.province,
            district=o.district,
            price_found=o.price_found,
            photo_uri=o.photo_uri or "",
            comment=o.comment or "",
            timestamp_millis=o.timestamp_millis,
            formatted_date=o.formatted_date,
            author_name=o.author_name or "Usuario FinPrice",
            author_user_id=o.author_user_id,
        )

    async def get_community_offers(
        self,
        session: AsyncSession,
        department: Optional[str] = None,
        province: Optional[str] = None,
        district: Optional[str] = None,
        product_id: Optional[str] = None,
        category: Optional[str] = None,
    ) -> List[CommunityPhysicalOfferSchema]:
        """Lee ofertas comunitarias reales guardadas en la base de datos (filtrando registros fantasma)."""
        stmt = select(CommunityOfferEntity)
        if department:
            stmt = stmt.where(CommunityOfferEntity.department.ilike(f"%{department.strip()}%"))
        if province:
            stmt = stmt.where(CommunityOfferEntity.province.ilike(f"%{province.strip()}%"))
        if district:
            stmt = stmt.where(CommunityOfferEntity.district.ilike(f"%{district.strip()}%"))
        if product_id:
            stmt = stmt.where(CommunityOfferEntity.product_id == product_id.strip())
        if category:
            stmt = stmt.where(func.lower(CommunityOfferEntity.category) == category.strip().lower())

        stmt = stmt.order_by(CommunityOfferEntity.timestamp_millis.desc())
        res = await session.execute(stmt)
        items = res.scalars().all()

        return [
            self._serialize_community_offer(o)
            for o in items
            if not self._is_ghost_community_record(
                author_name=o.author_name,
                text_content=o.comment,
                price=o.price_found,
            )
        ]

    async def create_community_offer(
        self,
        session: AsyncSession,
        offer_in: CommunityOfferCreateSchema,
        current_user: User,
    ) -> CommunityPhysicalOfferSchema:
        """Registra una oferta física real en la base de datos validando ubigeo, autoría y categorías abiertas."""
        if self._is_ghost_community_record(
            author_name=offer_in.author_name,
            text_content=offer_in.comment,
            price=offer_in.price_found,
        ):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Publicación bloqueada: no se permiten registros fantasma de 'Usuario Real' ni 'liquidación de vitrina'.",
            )
        norm_dept = offer_in.department.strip()
        matched = next((d for d in PERU_DEPARTMENTS if d.lower() == norm_dept.lower()), None)
        if not matched:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Departamento inválido: '{offer_in.department}'. Debe ser un departamento oficial de Perú.",
            )

        clean_product_id = offer_in.product_id.strip()
        is_cat_pid = self._is_category_product_id(clean_product_id)
        prod: Optional[ProductEntity] = None
        if not is_cat_pid:
            prod_q = await session.execute(
                select(ProductEntity).where(ProductEntity.id == clean_product_id)
            )
            prod = prod_q.scalar_one_or_none()
            if not prod:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Producto con ID '{clean_product_id}' no encontrado.",
                )

        resolved_product_id = prod.id if prod is not None else clean_product_id
        if offer_in.category is not None:
            resolved_category = sanitize_free_category(offer_in.category, max_length=80)
        elif prod is not None:
            resolved_category = sanitize_free_category(prod.category, max_length=80)
        else:
            resolved_category = None

        raw_product_name = (offer_in.product_name or "").strip()
        sanitized_input_name = (
            sanitize_input_text(raw_product_name, max_length=255) if raw_product_name else ""
        )
        if sanitized_input_name:
            resolved_product_name = sanitized_input_name
        elif prod is not None:
            resolved_product_name = sanitize_input_text(prod.title, max_length=255) or prod.title
        elif resolved_category:
            resolved_product_name = f"Oferta en {resolved_category}"[:255]
        else:
            fallback_slug = clean_product_id[4:].replace("_", " ").replace("-", " ").strip().title()
            resolved_product_name = (fallback_slug or "Oferta comunitaria")[:255]

        try:
            photo_uri = sanitize_community_photo_uri(offer_in.photo_uri)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=str(exc),
            )
        comment = sanitize_input_text(offer_in.comment or "", max_length=500) or ""
        author_name = self._resolve_community_author_name(offer_in.author_name, current_user)

        now_utc = datetime.now(timezone.utc)
        now_naive = now_utc.replace(tzinfo=None)
        new_entity = CommunityOfferEntity(
            id=f"comm_off_{uuid.uuid4().hex[:8]}",
            product_id=resolved_product_id,
            category=resolved_category,
            product_name=resolved_product_name,
            physical_store_name=sanitize_input_text(offer_in.physical_store_name, max_length=120),
            department=matched,
            province=sanitize_input_text(offer_in.province, max_length=100),
            district=sanitize_input_text(offer_in.district, max_length=100),
            price_found=round(offer_in.price_found, 2),
            photo_uri=photo_uri,
            comment=comment,
            timestamp_millis=int(now_utc.timestamp() * 1000),
            formatted_date=now_utc.strftime("%d %b %Y, %H:%M"),
            author_name=author_name,
            author_user_id=str(current_user.id),
            created_at=now_naive,
        )

        session.add(new_entity)
        await session.commit()
        await session.refresh(new_entity)

        return self._serialize_community_offer(new_entity)

    async def update_community_offer(
        self,
        session: AsyncSession,
        offer_id: str,
        offer_update: Union[CommunityOfferUpdateSchema, Dict[str, Any]],
        current_user: User,
    ) -> CommunityPhysicalOfferSchema:
        """Actualiza una oferta física comunitaria por ID validando autoría."""
        if isinstance(offer_update, CommunityOfferUpdateSchema):
            parsed = offer_update
        else:
            try:
                parsed = CommunityOfferUpdateSchema.model_validate(offer_update)
            except ValidationError as exc:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=[
                        {
                            "loc": list(err.get("loc", ())),
                            "msg": str(err.get("msg", "")),
                            "type": str(err.get("type", "")),
                        }
                        for err in exc.errors()
                    ],
                )

        res = await session.execute(
            select(CommunityOfferEntity).where(CommunityOfferEntity.id == offer_id)
        )
        offer = res.scalar_one_or_none()
        if not offer:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Oferta comunitaria '{offer_id}' no encontrada.",
            )

        if not offer.author_user_id or offer.author_user_id != str(current_user.id):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Solo el autor puede modificar o eliminar esta publicación",
            )

        fields_set = parsed.model_fields_set

        if "author_name" in fields_set and parsed.author_name is not None:
            if self._is_ghost_community_record(author_name=parsed.author_name):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="Publicación bloqueada: no se permiten registros fantasma de 'Usuario Real' ni 'liquidación de vitrina'.",
                )
            next_author = self._resolve_community_author_name(parsed.author_name, current_user)
        else:
            next_author = offer.author_name
        next_comment = (
            sanitize_input_text(parsed.comment or "", max_length=500)
            if "comment" in fields_set and parsed.comment is not None
            else offer.comment
        )
        next_price = (
            round(float(parsed.price_found), 2)
            if "price_found" in fields_set and parsed.price_found is not None
            else offer.price_found
        )
        if self._is_ghost_community_record(
            author_name=next_author,
            text_content=next_comment,
            price=next_price,
        ):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Publicación bloqueada: no se permiten registros fantasma de 'Usuario Real' ni 'liquidación de vitrina'.",
            )

        if "product_id" in fields_set and parsed.product_id is not None:
            clean_pid = parsed.product_id.strip()
            if self._is_category_product_id(clean_pid):
                offer.product_id = clean_pid
            else:
                prod_q = await session.execute(
                    select(ProductEntity).where(ProductEntity.id == clean_pid)
                )
                prod = prod_q.scalar_one_or_none()
                if not prod:
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail=f"Producto con ID '{clean_pid}' no encontrado.",
                    )
                offer.product_id = prod.id

        if "product_name" in fields_set and parsed.product_name is not None:
            clean_pname = parsed.product_name.strip()
            if clean_pname:
                sanitized_pname = sanitize_input_text(clean_pname, max_length=255)
                if sanitized_pname:
                    offer.product_name = sanitized_pname

        if "category" in fields_set:
            offer.category = parsed.category

        if "price_found" in fields_set and parsed.price_found is not None:
            offer.price_found = next_price

        if "physical_store_name" in fields_set and parsed.physical_store_name:
            offer.physical_store_name = sanitize_input_text(parsed.physical_store_name, max_length=120)

        if "department" in fields_set and parsed.department:
            norm_dept = parsed.department.strip()
            matched = next((d for d in PERU_DEPARTMENTS if d.lower() == norm_dept.lower()), None)
            if not matched:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"Departamento inválido: '{parsed.department}'. Debe ser un departamento oficial de Perú.",
                )
            offer.department = matched

        if "province" in fields_set and parsed.province:
            offer.province = sanitize_input_text(parsed.province, max_length=100)

        if "district" in fields_set and parsed.district:
            offer.district = sanitize_input_text(parsed.district, max_length=100)

        if "comment" in fields_set and parsed.comment is not None:
            offer.comment = next_comment or ""

        if "photo_uri" in fields_set:
            offer.photo_uri = parsed.photo_uri or ""

        if "author_name" in fields_set and parsed.author_name is not None:
            offer.author_name = next_author

        await session.commit()
        await session.refresh(offer)

        return self._serialize_community_offer(offer)

    async def delete_community_offer(
        self,
        session: AsyncSession,
        offer_id: str,
        current_user: User,
    ) -> bool:
        """Elimina una oferta física comunitaria por ID validando autoría."""
        res = await session.execute(
            select(CommunityOfferEntity).where(CommunityOfferEntity.id == offer_id)
        )
        offer = res.scalar_one_or_none()
        if not offer:
            return False
        if not offer.author_user_id or offer.author_user_id != str(current_user.id):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Solo el autor puede modificar o eliminar esta publicación",
            )
        await session.delete(offer)
        await session.commit()
        return True

    async def get_community_posts(
        self,
        session: AsyncSession,
        department: Optional[str] = None,
        province: Optional[str] = None,
        district: Optional[str] = None,
        product_id: Optional[str] = None,
        search: Optional[str] = None,
    ) -> List[CommunityPostSchema]:
        """Lee publicaciones comunitarias reales guardadas en la base de datos (filtrando registros fantasma)."""
        stmt = select(CommunityPostEntity)
        if department:
            stmt = stmt.where(CommunityPostEntity.department.ilike(f"%{department.strip()}%"))
        if province:
            stmt = stmt.where(CommunityPostEntity.province.ilike(f"%{province.strip()}%"))
        if district:
            stmt = stmt.where(CommunityPostEntity.district.ilike(f"%{district.strip()}%"))
        if product_id:
            stmt = stmt.where(CommunityPostEntity.product_id == product_id.strip())
        if search:
            s_clean = search.strip()
            stmt = stmt.where(
                CommunityPostEntity.title.ilike(f"%{s_clean}%")
                | CommunityPostEntity.content.ilike(f"%{s_clean}%")
                | CommunityPostEntity.product_name.ilike(f"%{s_clean}%")
            )

        stmt = stmt.order_by(CommunityPostEntity.created_at.desc())
        res = await session.execute(stmt)
        items = res.scalars().all()

        return [
            CommunityPostSchema(
                id=p.id,
                product_id=p.product_id,
                title=p.title,
                content=p.content or "",
                product_name=p.product_name or "",
                physical_store_name=p.physical_store_name or "",
                price=p.price,
                department=p.department or "",
                province=p.province or "",
                district=p.district or "",
                photo_uri=p.photo_uri or "",
                author_name=p.author_name or "Usuario FinPrice",
                likes_count=p.likes_count or 0,
                status=p.status or "active",
                formatted_date=p.formatted_date or "",
                timestamp_millis=p.timestamp_millis,
                created_at=p.created_at.isoformat() if p.created_at else None,
                updated_at=p.updated_at.isoformat() if p.updated_at else None,
            )
            for p in items
            if not self._is_ghost_community_record(
                author_name=p.author_name,
                text_content=p.content,
                title=p.title,
                price=p.price,
            )
        ]

    async def get_community_post_by_id(
        self, session: AsyncSession, post_id: str
    ) -> Optional[CommunityPostSchema]:
        """Obtiene una publicación comunitaria por su ID."""
        res = await session.execute(
            select(CommunityPostEntity).where(CommunityPostEntity.id == post_id)
        )
        p = res.scalar_one_or_none()
        if not p:
            return None
        return CommunityPostSchema(
            id=p.id,
            product_id=p.product_id,
            title=p.title,
            content=p.content or "",
            product_name=p.product_name or "",
            physical_store_name=p.physical_store_name or "",
            price=p.price,
            department=p.department or "",
            province=p.province or "",
            district=p.district or "",
            photo_uri=p.photo_uri or "",
            author_name=p.author_name or "Usuario FinPrice",
            likes_count=p.likes_count or 0,
            status=p.status or "active",
            formatted_date=p.formatted_date or "",
            timestamp_millis=p.timestamp_millis,
            created_at=p.created_at.isoformat() if p.created_at else None,
            updated_at=p.updated_at.isoformat() if p.updated_at else None,
        )

    async def create_community_post(
        self, session: AsyncSession, post_in: CommunityPostCreateSchema
    ) -> CommunityPostSchema:
        """Registra una nueva publicación comunitaria en Neon PostgreSQL."""
        if self._is_ghost_community_record(
            author_name=post_in.author_name,
            text_content=post_in.content,
            title=post_in.title,
            price=post_in.price,
        ):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Publicación bloqueada: no se permiten registros fantasma de 'Usuario Real' ni 'liquidación de vitrina'.",
            )
        now_utc = datetime.now(timezone.utc)
        now_naive = now_utc.replace(tzinfo=None)
        post_id = f"post_{uuid.uuid4().hex[:10]}"

        matched_dept = None
        if post_in.department:
            norm_dept = post_in.department.strip()
            matched_dept = next((d for d in PERU_DEPARTMENTS if d.lower() == norm_dept.lower()), post_in.department)

        new_post = CommunityPostEntity(
            id=post_id,
            product_id=post_in.product_id,
            title=sanitize_input_text(post_in.title, max_length=255),
            content=sanitize_input_text(post_in.content or "", max_length=2000),
            product_name=sanitize_input_text(post_in.product_name or "", max_length=255) if post_in.product_name else None,
            physical_store_name=sanitize_input_text(post_in.physical_store_name or "", max_length=120) if post_in.physical_store_name else None,
            price=round(post_in.price, 2) if post_in.price is not None else None,
            department=matched_dept,
            province=sanitize_input_text(post_in.province or "", max_length=100) if post_in.province else None,
            district=sanitize_input_text(post_in.district or "", max_length=100) if post_in.district else None,
            photo_uri=post_in.photo_uri or "",
            author_name=sanitize_input_text(post_in.author_name or "Usuario FinPrice", max_length=100),
            likes_count=0,
            status="active",
            timestamp_millis=int(now_utc.timestamp() * 1000),
            formatted_date=now_utc.strftime("%d %b %Y, %H:%M"),
            created_at=now_naive,
            updated_at=now_naive,
        )
        session.add(new_post)
        await session.commit()
        await session.refresh(new_post)

        return CommunityPostSchema(
            id=new_post.id,
            product_id=new_post.product_id,
            title=new_post.title,
            content=new_post.content,
            product_name=new_post.product_name,
            physical_store_name=new_post.physical_store_name,
            price=new_post.price,
            department=new_post.department,
            province=new_post.province,
            district=new_post.district,
            photo_uri=new_post.photo_uri,
            author_name=new_post.author_name,
            likes_count=new_post.likes_count,
            status=new_post.status,
            formatted_date=new_post.formatted_date,
            timestamp_millis=new_post.timestamp_millis,
            created_at=new_post.created_at.isoformat() if new_post.created_at else None,
            updated_at=new_post.updated_at.isoformat() if new_post.updated_at else None,
        )

    async def update_community_post(
        self, session: AsyncSession, post_id: str, post_in: CommunityPostUpdateSchema
    ) -> CommunityPostSchema:
        """Edita una publicación comunitaria existente (PUT /api/v1/community/posts/{post_id})."""
        res = await session.execute(
            select(CommunityPostEntity).where(CommunityPostEntity.id == post_id)
        )
        post = res.scalar_one_or_none()
        if not post:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Publicación comunitaria '{post_id}' no encontrada.",
            )

        if post_in.title is not None:
            post.title = sanitize_input_text(post_in.title, max_length=255)
        if post_in.content is not None:
            post.content = sanitize_input_text(post_in.content, max_length=2000)
        if post_in.product_name is not None:
            post.product_name = sanitize_input_text(post_in.product_name, max_length=255)
        if post_in.physical_store_name is not None:
            post.physical_store_name = sanitize_input_text(post_in.physical_store_name, max_length=120)
        if post_in.price is not None:
            post.price = round(float(post_in.price), 2)
        if post_in.department is not None:
            norm_dept = post_in.department.strip()
            matched = next((d for d in PERU_DEPARTMENTS if d.lower() == norm_dept.lower()), post_in.department)
            post.department = matched
        if post_in.province is not None:
            post.province = sanitize_input_text(post_in.province, max_length=100)
        if post_in.district is not None:
            post.district = sanitize_input_text(post_in.district, max_length=100)
        if post_in.photo_uri is not None:
            post.photo_uri = post_in.photo_uri
        if post_in.author_name is not None:
            post.author_name = sanitize_input_text(post_in.author_name, max_length=100)
        if post_in.status is not None:
            post.status = sanitize_input_text(post_in.status, max_length=50)

        post.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
        await session.commit()
        await session.refresh(post)

        return CommunityPostSchema(
            id=post.id,
            product_id=post.product_id,
            title=post.title,
            content=post.content,
            product_name=post.product_name,
            physical_store_name=post.physical_store_name,
            price=post.price,
            department=post.department,
            province=post.province,
            district=post.district,
            photo_uri=post.photo_uri,
            author_name=post.author_name,
            likes_count=post.likes_count,
            status=post.status,
            formatted_date=post.formatted_date,
            timestamp_millis=post.timestamp_millis,
            created_at=post.created_at.isoformat() if post.created_at else None,
            updated_at=post.updated_at.isoformat() if post.updated_at else None,
        )

    async def delete_community_post(self, session: AsyncSession, post_id: str) -> bool:
        """Elimina una publicación comunitaria por ID."""
        res = await session.execute(
            select(CommunityPostEntity).where(CommunityPostEntity.id == post_id)
        )
        post = res.scalar_one_or_none()
        if not post:
            return False
        await session.delete(post)
        await session.commit()
        return True

    # --------------------------------------------------------------------------
    # LIBRO DE RECLAMACIONES Y CANCELACIONES
    # --------------------------------------------------------------------------

    async def create_complaint(
        self, session: AsyncSession, complaint_in: ComplaintCreateSchema
    ) -> ComplaintSchema:
        """Registra un reclamo/queja/sugerencia en el Libro de Reclamaciones virtual."""
        now_utc = datetime.now(timezone.utc)
        now_naive = now_utc.replace(tzinfo=None)
        claim_number = f"REC-{now_utc.year}-{uuid.uuid4().hex[:6].upper()}"

        new_complaint = ComplaintEntity(
            claim_number=claim_number,
            full_name=sanitize_input_text(complaint_in.full_name, max_length=150),
            document_type=sanitize_input_text(complaint_in.document_type, max_length=20),
            document_number=sanitize_input_text(complaint_in.document_number, max_length=30),
            email=sanitize_input_text(complaint_in.email, max_length=120),
            phone=sanitize_input_text(complaint_in.phone, max_length=30),
            address=sanitize_input_text(complaint_in.address or "", max_length=255),
            department=sanitize_input_text(complaint_in.department or "", max_length=100),
            province=sanitize_input_text(complaint_in.province or "", max_length=100),
            district=sanitize_input_text(complaint_in.district or "", max_length=100),
            is_minor=complaint_in.is_minor,
            guardian_name=sanitize_input_text(complaint_in.guardian_name or "", max_length=150),
            complaint_type=sanitize_input_text(complaint_in.complaint_type, max_length=50),
            contracted_good=sanitize_input_text(complaint_in.contracted_good, max_length=50),
            claimed_amount=round(complaint_in.claimed_amount, 2) if complaint_in.claimed_amount is not None else None,
            description=sanitize_input_text(complaint_in.description, max_length=3000),
            consumer_request=sanitize_input_text(complaint_in.consumer_request or "", max_length=1500),
            status="Pendiente",
            created_at=now_naive,
            updated_at=now_naive,
        )
        session.add(new_complaint)
        await session.commit()
        await session.refresh(new_complaint)

        return ComplaintSchema(
            id=new_complaint.id,
            claim_number=new_complaint.claim_number,
            full_name=new_complaint.full_name,
            document_type=new_complaint.document_type,
            document_number=new_complaint.document_number,
            email=new_complaint.email,
            phone=new_complaint.phone,
            address=new_complaint.address,
            department=new_complaint.department,
            province=new_complaint.province,
            district=new_complaint.district,
            is_minor=new_complaint.is_minor,
            guardian_name=new_complaint.guardian_name,
            complaint_type=new_complaint.complaint_type,
            contracted_good=new_complaint.contracted_good,
            claimed_amount=new_complaint.claimed_amount,
            description=new_complaint.description,
            consumer_request=new_complaint.consumer_request,
            status=new_complaint.status,
            response_detail=new_complaint.response_detail,
            created_at=new_complaint.created_at.isoformat() if new_complaint.created_at else None,
        )

    async def get_complaints(
        self,
        session: AsyncSession,
        email: Optional[str] = None,
        document_number: Optional[str] = None,
        claim_number: Optional[str] = None,
    ) -> List[ComplaintSchema]:
        """Consulta reclamaciones registradas."""
        stmt = select(ComplaintEntity)
        if email:
            stmt = stmt.where(ComplaintEntity.email.ilike(f"%{email.strip()}%"))
        if document_number:
            stmt = stmt.where(ComplaintEntity.document_number == document_number.strip())
        if claim_number:
            stmt = stmt.where(ComplaintEntity.claim_number == claim_number.strip())

        stmt = stmt.order_by(ComplaintEntity.created_at.desc())
        res = await session.execute(stmt)
        items = res.scalars().all()

        return [
            ComplaintSchema(
                id=c.id,
                claim_number=c.claim_number,
                full_name=c.full_name,
                document_type=c.document_type,
                document_number=c.document_number,
                email=c.email,
                phone=c.phone,
                address=c.address,
                department=c.department,
                province=c.province,
                district=c.district,
                is_minor=c.is_minor,
                guardian_name=c.guardian_name,
                complaint_type=c.complaint_type,
                contracted_good=c.contracted_good,
                claimed_amount=c.claimed_amount,
                description=c.description,
                consumer_request=c.consumer_request,
                status=c.status,
                response_detail=c.response_detail,
                created_at=c.created_at.isoformat() if c.created_at else None,
            )
            for c in items
        ]

    async def get_complaint_by_id(
        self, session: AsyncSession, claim_identifier: str
    ) -> Optional[ComplaintSchema]:
        """Consulta un reclamo por ID numérico o claim_number."""
        stmt = select(ComplaintEntity)
        if claim_identifier.isdigit():
            stmt = stmt.where(
                (ComplaintEntity.id == int(claim_identifier))
                | (ComplaintEntity.claim_number == claim_identifier)
            )
        else:
            stmt = stmt.where(ComplaintEntity.claim_number == claim_identifier.strip())

        res = await session.execute(stmt)
        c = res.scalar_one_or_none()
        if not c:
            return None

        return ComplaintSchema(
            id=c.id,
            claim_number=c.claim_number,
            full_name=c.full_name,
            document_type=c.document_type,
            document_number=c.document_number,
            email=c.email,
            phone=c.phone,
            address=c.address,
            department=c.department,
            province=c.province,
            district=c.district,
            is_minor=c.is_minor,
            guardian_name=c.guardian_name,
            complaint_type=c.complaint_type,
            contracted_good=c.contracted_good,
            claimed_amount=c.claimed_amount,
            description=c.description,
            consumer_request=c.consumer_request,
            status=c.status,
            response_detail=c.response_detail,
            created_at=c.created_at.isoformat() if c.created_at else None,
        )

    async def create_cancellation_suggestion(
        self, session: AsyncSession, suggestion_in: CancellationSuggestionCreateSchema
    ) -> CancellationSuggestionSchema:
        """Registra una sugerencia de cancelación de suscripción."""
        now_naive = datetime.now(timezone.utc).replace(tzinfo=None)
        entity = CancellationSuggestionEntity(
            email=sanitize_input_text(suggestion_in.email, max_length=120),
            reason=sanitize_input_text(suggestion_in.reason, max_length=255),
            feedback=sanitize_input_text(suggestion_in.feedback or "", max_length=2000),
            created_at=now_naive,
        )
        session.add(entity)
        await session.commit()
        await session.refresh(entity)

        return CancellationSuggestionSchema(
            id=entity.id,
            email=entity.email,
            reason=entity.reason,
            feedback=entity.feedback,
            created_at=entity.created_at.isoformat() if entity.created_at else None,
        )

    async def sync_and_upsert_catalog(self, session: AsyncSession) -> int:
        """Sincroniza y hace UPSERT de todo el catálogo oficial en Neon PostgreSQL / SQLite."""
        from app.core.seed_data import sync_and_upsert_catalog
        count = await sync_and_upsert_catalog(session)
        self.invalidate_cache()
        return count

    async def search_catalog_for_assistant(
        self,
        session: Optional[AsyncSession] = None,
        *,
        category: Optional[str] = None,
        max_budget: Optional[float] = None,
        min_budget: Optional[float] = None,
        usage_profile: str = "balanced",
        query_terms: Sequence[str] = (),
        brand_terms: Sequence[str] = (),
        limit: int = 15,
    ) -> Dict[str, Any]:
        """
        Consulta el catálogo completo en RAM/BD para el Asesor de Compras IA,
        filtrando estrictamente por categoría objetivo (sin mezclar accesorios o categorías
        ajenas), aplicando presupuesto y rankeando hasta `limit` candidatos reales.
        """
        all_products = await self._get_base_products(session)
        total_catalog_products = len(all_products)
        eff_limit = max(1, min(int(limit), 15))

        if total_catalog_products == 0:
            return {
                "total_catalog_products": 0,
                "category": category,
                "category_match_count": 0,
                "in_budget_count": 0,
                "budget_relaxed": False,
                "candidates": [],
            }

        if category:
            pool = [
                p
                for p in all_products
                if matches_category_filter(p.category, category)
                and (
                    category not in _PRIMARY_DEVICE_CATEGORIES
                    or not _is_accessory_title_for_primary_device(p.title)
                )
            ]
        else:
            pool = list(all_products)

        category_match_count = len(pool)
        if category_match_count == 0:
            return {
                "total_catalog_products": total_catalog_products,
                "category": category,
                "category_match_count": 0,
                "in_budget_count": 0,
                "budget_relaxed": False,
                "candidates": [],
            }

        in_budget = pool
        if max_budget is not None:
            in_budget = [p for p in in_budget if p.best_price <= float(max_budget)]
        if min_budget is not None:
            in_budget = [p for p in in_budget if p.best_price >= float(min_budget)]

        in_budget_count = len(in_budget)
        budget_relaxed = False
        if (max_budget is not None or min_budget is not None) and in_budget_count == 0:
            working_pool = pool
            budget_relaxed = True
        else:
            working_pool = in_budget

        min_price = min(p.best_price for p in working_pool)
        max_price = max(p.best_price for p in working_pool)
        price_span = max(1.0, max_price - min_price)

        norm_brands = [_strip_accents_lower(b) for b in brand_terms if str(b).strip()]
        norm_terms = [_strip_accents_lower(t) for t in query_terms if str(t).strip()]

        def _score_product(prod: ProductSchema) -> float:
            searchable = _strip_accents_lower(
                f"{prod.title} {prod.brand} {prod.category} {prod.description} "
                f"{' '.join(prod.features)} {' '.join(str(v) for v in prod.tech_specs.values())}"
            )
            prod_brand = _strip_accents_lower(
                prod.brand or prod.tech_specs.get("Marca", "")
            )

            score = 0.0
            if norm_brands:
                for b in norm_brands:
                    if b == prod_brand or re.search(rf"\b{re.escape(b)}\b", searchable):
                        score += 45.0
                        break

            term_hits = 0
            for t in norm_terms:
                if re.search(rf"\b{re.escape(t)}\b", searchable):
                    term_hits += 1
            score += min(36.0, term_hits * 12.0)

            score += min(float(prod.discount_percentage or 0), 40.0) * 0.25
            if prod.is_historical_min:
                score += 3.0
            if prod.available_stores_count >= 2:
                score += 4.0

            cheapness = (max_price - prod.best_price) / price_span if max_price > min_price else 1.0
            ram_gb = _extract_ram_gb(prod)
            storage_gb = _extract_storage_gb(prod)
            cpu_gpu_score = _extract_cpu_and_gpu_score(prod)
            has_ssd = "ssd" in searchable or "nvme" in searchable

            if usage_profile == "performance":
                if ram_gb >= 32:
                    score += 55.0
                elif ram_gb >= 16:
                    score += 45.0
                elif ram_gb >= 12:
                    score += 30.0
                elif ram_gb >= 8:
                    score += 15.0
                elif 0 < ram_gb < 8:
                    score -= 35.0

                if storage_gb >= 1000:
                    score += 22.0
                elif storage_gb >= 512:
                    score += 16.0
                elif storage_gb >= 256:
                    score += 6.0
                if has_ssd:
                    score += 8.0

                score += cpu_gpu_score
                score += cheapness * 2.0
            elif usage_profile == "budget":
                score += cheapness * 60.0
                if ram_gb >= 8:
                    score += 4.0
            else:
                if ram_gb >= 16:
                    score += 16.0
                elif ram_gb >= 8:
                    score += 10.0
                if storage_gb >= 512:
                    score += 8.0
                elif storage_gb >= 256:
                    score += 4.0
                score += max(-10.0, cpu_gpu_score * 0.5)
                score += cheapness * 15.0

            return score

        scored = [(prod, _score_product(prod)) for prod in working_pool]
        if budget_relaxed and max_budget is not None:
            scored.sort(
                key=lambda item: (
                    max(0.0, item[0].best_price - float(max_budget)),
                    -item[1],
                    item[0].best_price,
                )
            )
        elif budget_relaxed and min_budget is not None:
            scored.sort(
                key=lambda item: (
                    max(0.0, float(min_budget) - item[0].best_price),
                    -item[1],
                    -item[0].best_price,
                )
            )
        elif usage_profile == "budget":
            scored.sort(key=lambda item: (-item[1], item[0].best_price))
        else:
            scored.sort(key=lambda item: (-item[1], -item[0].discount_percentage, item[0].best_price))

        return {
            "total_catalog_products": total_catalog_products,
            "category": category,
            "category_match_count": category_match_count,
            "in_budget_count": in_budget_count,
            "budget_relaxed": budget_relaxed,
            "candidates": [item[0] for item in scored[:eff_limit]],
        }

    async def get_legacy_products(
        self, session: Optional[AsyncSession] = None, search: Optional[str] = None
    ) -> List[ProductResponse]:
        """Retrocompatibilidad exacta con GET /products."""
        products = await self._get_base_products(session)
        results: List[ProductResponse] = []
        search_lower = search.lower().strip() if search else None

        for prod in products:
            if search_lower and search_lower not in prod.title.lower():
                continue

            int_id = abs(hash(prod.id)) % 10000
            offers = [
                StoreOffer(
                    store_id=sp.store_id,
                    store_name=sp.store_name,
                    price=sp.price,
                    currency="PEN",
                    product_url=sp.offer_url,
                )
                for sp in prod.store_prices
            ]
            results.append(
                ProductResponse(
                    id=int_id,
                    name=prod.title,
                    category=prod.category,
                    lowest_price=prod.best_price,
                    best_store=prod.best_store_name,
                    offers=offers,
                )
            )

        return results


catalog_service = CatalogService()
