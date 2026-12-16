"""
Registro declarativo y extensible de categorías de tecnología para las 8 tiendas 1P del Perú
(`falabella`, `ripley`, `tottus`, `efe`, `curacao`, `hiraoka`, `metro`, `wong`).

Proporciona:
1. Catálogo declarativo `CATEGORY_REGISTRY` cubriendo 14 categorías principales de tecnología
   sin hardcodear productos individuales. Asimismo captura precios correctos
2. Constructor de URLs paginadas por estrategia de tienda (`query_page`, `query_p`, `vtex_range`).
3. Clasificador genérico `infer_tech_category(title, url, default_category)` para categorizar
   productos provenientes de listados amplios o búsquedas transversales.
"""
from dataclasses import dataclass
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from app.collectors.tech_normalizer import _strip_bundles_and_colors, strip_accents_lower

ALL_TECH_STORES: Tuple[str, ...] = (
    "falabella",
    "ripley",
    "tottus",
    "efe",
    "curacao",
    "hiraoka",
    "metro",
    "wong",
)

ALL_TECH_CATEGORIES: Tuple[str, ...] = (
    "celulares",
    "laptops",
    "tablets",
    "televisores",
    "impresoras",
    "consolas",
    "monitores",
    "audifonos",
    "smartwatches",
    "audio",
    "camaras",
    "almacenamiento_redes",
    "accesorios_pc",
    "smart_home",
)

# Nombres canónicos en la tabla `products` (preserva los 5 nombres históricos de Android)
CATEGORY_CATALOG_DISPLAY_NAMES: Dict[str, str] = {
    "celulares": "Smartphones",
    "laptops": "Laptops",
    "tablets": "Tablets",
    "televisores": "TVs",
    "impresoras": "Impresoras",
    "consolas": "Consolas",
    "monitores": "Monitores",
    "audifonos": "Audífonos",
    "smartwatches": "Smartwatches",
    "audio": "Audio",
    "camaras": "Cámaras",
    "almacenamiento_redes": "Almacenamiento y Redes",
    "accesorios_pc": "Accesorios PC",
    "smart_home": "Smart Home",
    "otros_tech": "Otros Tech",
}

_CATEGORY_FILTER_ALIASES: Dict[str, str] = {
    "celulares": "Smartphones",
    "celular": "Smartphones",
    "smartphones": "Smartphones",
    "smartphone": "Smartphones",
    "laptops": "Laptops",
    "laptop": "Laptops",
    "notebooks": "Laptops",
    "notebook": "Laptops",
    "tablets": "Tablets",
    "tablet": "Tablets",
    "ipads": "Tablets",
    "ipad": "Tablets",
    "televisores": "TVs",
    "televisor": "TVs",
    "tvs": "TVs",
    "tv": "TVs",
    "smart tv": "TVs",
    "impresoras": "Impresoras",
    "impresora": "Impresoras",
    "multifuncionales": "Impresoras",
    "consolas": "Consolas",
    "consola": "Consolas",
    "gaming": "Consolas",
    "videojuegos": "Consolas",
    "monitores": "Monitores",
    "monitor": "Monitores",
    "audifonos": "Audífonos",
    "audifono": "Audífonos",
    "auriculares": "Audífonos",
    "headsets": "Audífonos",
    "smartwatches": "Smartwatches",
    "smartwatch": "Smartwatches",
    "wearables": "Smartwatches",
    "relojes": "Smartwatches",
    "audio": "Audio",
    "parlantes": "Audio",
    "soundbars": "Audio",
    "camaras": "Cámaras",
    "camara": "Cámaras",
    "fotografia": "Cámaras",
    "drones": "Cámaras",
    "almacenamiento_redes": "Almacenamiento y Redes",
    "almacenamiento y redes": "Almacenamiento y Redes",
    "almacenamiento": "Almacenamiento y Redes",
    "redes": "Almacenamiento y Redes",
    "accesorios_pc": "Accesorios PC",
    "accesorios pc": "Accesorios PC",
    "accesorios y perifericos": "Accesorios PC",
    "accesorios y perifericos de pc": "Accesorios PC",
    "perifericos": "Accesorios PC",
    "smart_home": "Smart Home",
    "smart home": "Smart Home",
    "smart home y domotica": "Smart Home",
    "domotica": "Smart Home",
    "otros_tech": "Otros Tech",
    "otros tech": "Otros Tech",
}


def resolve_category_display_name(slug_or_name: str) -> str:
    """Convierte un slug de categoría (`celulares`, `consolas`) al nombre canónico en `products`."""
    raw = str(slug_or_name or "").strip()
    if not raw:
        return "Otros Tech"
    low = strip_accents_lower(raw)
    if low in CATEGORY_CATALOG_DISPLAY_NAMES:
        return CATEGORY_CATALOG_DISPLAY_NAMES[low]
    if low in _CATEGORY_FILTER_ALIASES:
        return _CATEGORY_FILTER_ALIASES[low]
    return raw


def matches_category_filter(product_category: str, query_category: str) -> bool:
    """Compara categorías aceptando slugs (`consolas`, `celulares`) y nombres (`Consolas`, `Smartphones`)."""
    p_low = strip_accents_lower(str(product_category or "").strip())
    q_low = strip_accents_lower(str(query_category or "").strip())
    if not p_low or not q_low:
        return False
    if p_low == q_low:
        return True
    p_canon = _CATEGORY_FILTER_ALIASES.get(p_low, p_low)
    q_canon = _CATEGORY_FILTER_ALIASES.get(q_low, q_low)
    return p_canon.lower() == q_canon.lower()


@dataclass(frozen=True)
class StoreCategorySource:
    """Fuente paginada de listados para una combinación (tienda, categoría)."""

    store: str
    category: str
    url: str
    pagination: str  # "query_page" | "query_p" | "vtex_range"
    page_size: int = 48
    is_broad_category: bool = False


@dataclass(frozen=True)
class CategorySpec:
    """Definición declarativa de una categoría tecnológica y sus fuentes por tienda."""

    slug: str
    display_name: str
    is_accessory_category: bool
    min_valid_price_pen: float
    store_sources: Dict[str, Tuple[StoreCategorySource, ...]]


def _src(
    store: str,
    category: str,
    url: str,
    pagination: str,
    page_size: int = 48,
    is_broad_category: bool = False,
) -> Tuple[StoreCategorySource, ...]:
    return (
        StoreCategorySource(
            store=store,
            category=category,
            url=url,
            pagination=pagination,
            page_size=page_size,
            is_broad_category=is_broad_category,
        ),
    )


def _build_default_category_registry() -> Dict[str, CategorySpec]:
    """Construye el registro declarativo para las 14 categorías tech en las 8 tiendas 1P."""
    configs: Tuple[Tuple[str, str, bool, float, Dict[str, Tuple[Any, ...]]], ...] = (
        (
            "celulares",
            "Celulares y Smartphones",
            False,
            180.0,
            {
                "falabella": (
                    "https://www.falabella.com.pe/falabella-pe/category/cat760706/Celulares-y-Telefonos?f.derived.variant.sellerId=FALABELLA",
                    False,
                ),
                "ripley": (
                    "https://simple.ripley.com.pe/tecnologia/celulares/celulares-y-smartphones?s=mdco",
                    False,
                ),
                "tottus": (
                    "https://www.tottus.com.pe/tottus-pe/buscar?Ntt=celulares",
                    False,
                ),
                "efe": ("https://www.efe.com.pe/tecnologia/celulares.html", False),
                "curacao": ("https://www.lacuracao.pe/tecnologia/celulares.html", False),
                "hiraoka": ("https://hiraoka.com.pe/celulares-y-telefonia/celulares/smartphones", False),
                "metro": (
                    "https://www.metro.pe/api/catalog_system/pub/products/search/tecnologia/telefonia/celulares-y-smartphones",
                    False,
                ),
                "wong": (
                    "https://www.wong.pe/api/catalog_system/pub/products/search/tecnologia/telefonia/celulares-y-smartphones",
                    False,
                ),
            },
        ),
        (
            "laptops",
            "Laptops y Notebooks",
            False,
            500.0,
            {
                "falabella": (
                    "https://www.falabella.com.pe/falabella-pe/category/cat40712/Laptops?f.derived.variant.sellerId=FALABELLA",
                    False,
                ),
                "ripley": (
                    "https://simple.ripley.com.pe/tecnologia/computacion/laptops?s=mdco",
                    False,
                ),
                "tottus": (
                    "https://www.tottus.com.pe/tottus-pe/buscar?Ntt=laptops",
                    False,
                ),
                "efe": ("https://www.efe.com.pe/tecnologia/computacion/laptops.html", False),
                "curacao": ("https://www.lacuracao.pe/tecnologia/computacion/laptops.html", False),
                "hiraoka": ("https://hiraoka.com.pe/computo-y-tablets/computadoras/laptops", False),
                "metro": (
                    "https://www.metro.pe/api/catalog_system/pub/products/search/tecnologia/computo/laptops",
                    False,
                ),
                "wong": (
                    "https://www.wong.pe/api/catalog_system/pub/products/search/tecnologia/computo/laptops",
                    False,
                ),
            },
        ),
        (
            "tablets",
            "Tablets e iPads",
            False,
            180.0,
            {
                "falabella": (
                    "https://www.falabella.com.pe/falabella-pe/category/cat270476/Tablets?f.derived.variant.sellerId=FALABELLA",
                    False,
                ),
                "ripley": (
                    "https://simple.ripley.com.pe/tecnologia/computacion/tablets?s=mdco",
                    False,
                ),
                "tottus": (
                    "https://www.tottus.com.pe/tottus-pe/buscar?Ntt=tablets",
                    False,
                ),
                "efe": (
                    "https://www.efe.com.pe/tecnologia/computacion/tablets-y-tabletas-graficas.html",
                    False,
                ),
                "curacao": (
                    "https://www.lacuracao.pe/tecnologia/computacion/tablets-y-tabletas-graficas.html",
                    False,
                ),
                "hiraoka": ("https://hiraoka.com.pe/computo-y-tablets/tablets", False),
                "metro": (
                    "https://www.metro.pe/api/catalog_system/pub/products/search/tecnologia/computo/tablets",
                    False,
                ),
                "wong": (
                    "https://www.wong.pe/api/catalog_system/pub/products/search/tecnologia/computo/tablets",
                    False,
                ),
            },
        ),
        (
            "televisores",
            "Televisores y Smart TV",
            False,
            300.0,
            {
                "falabella": (
                    "https://www.falabella.com.pe/falabella-pe/category/cat210477/TV-Televisores?f.derived.variant.sellerId=FALABELLA",
                    False,
                ),
                "ripley": (
                    "https://simple.ripley.com.pe/tecnologia/tv-y-cine-en-casa/televisores?s=mdco",
                    False,
                ),
                "tottus": (
                    "https://www.tottus.com.pe/tottus-pe/buscar?Ntt=televisores",
                    False,
                ),
                "efe": ("https://www.efe.com.pe/tecnologia/televisores.html", False),
                "curacao": ("https://www.lacuracao.pe/tecnologia/televisores.html", False),
                "hiraoka": ("https://hiraoka.com.pe/televisores/televisores", False),
                "metro": (
                    "https://www.metro.pe/api/catalog_system/pub/products/search/tecnologia/televisores/tv",
                    False,
                ),
                "wong": (
                    "https://www.wong.pe/api/catalog_system/pub/products/search/tecnologia/televisores/tv",
                    False,
                ),
            },
        ),
        (
            "impresoras",
            "Impresoras y Multifuncionales",
            False,
            150.0,
            {
                "falabella": (
                    "https://www.falabella.com.pe/falabella-pe/category/cat3180533/Impresoras?f.derived.variant.sellerId=FALABELLA",
                    False,
                ),
                "ripley": (
                    "https://simple.ripley.com.pe/tecnologia/computacion/impresoras-y-tintas?s=mdco",
                    False,
                ),
                "tottus": (
                    "https://www.tottus.com.pe/tottus-pe/buscar?Ntt=impresoras",
                    False,
                ),
                "efe": (
                    "https://www.efe.com.pe/tecnologia/computacion/impresoras-y-multifuncionales.html",
                    False,
                ),
                "curacao": (
                    "https://www.lacuracao.pe/tecnologia/computacion/impresoras-y-multifuncionales.html",
                    False,
                ),
                "hiraoka": ("https://hiraoka.com.pe/computo-y-tablets/impresoras-y-tintas", False),
                "metro": (
                    "https://www.metro.pe/api/catalog_system/pub/products/search/tecnologia/computo/impresoras-y-tintas",
                    False,
                ),
                "wong": (
                    "https://www.wong.pe/api/catalog_system/pub/products/search/tecnologia/computo/impresoras-y-tintas",
                    False,
                ),
            },
        ),
        (
            "consolas",
            "Consolas de Videojuegos",
            False,
            350.0,
            {
                "falabella": (
                    "https://www.falabella.com.pe/falabella-pe/category/cat40556/consolas?f.derived.variant.sellerId=FALABELLA",
                    False,
                ),
                "ripley": (
                    "https://simple.ripley.com.pe/tecnologia/videojuegos/consolas?s=mdco",
                    False,
                ),
                "tottus": (
                    "https://www.tottus.com.pe/tottus-pe/buscar?Ntt=consolas",
                    False,
                ),
                "efe": ("https://www.efe.com.pe/tecnologia/videojuegos/consolas.html", False),
                "curacao": ("https://www.lacuracao.pe/tecnologia/videojuegos/consolas.html", False),
                "hiraoka": ("https://hiraoka.com.pe/gaming/consolas", False),
                "metro": (
                    "https://www.metro.pe/api/catalog_system/pub/products/search/tecnologia/zona-gamer/consolas",
                    False,
                ),
                "wong": (
                    "https://www.wong.pe/api/catalog_system/pub/products/search/tecnologia/zona-gamer/consolas",
                    False,
                ),
            },
        ),
        (
            "monitores",
            "Monitores",
            False,
            180.0,
            {
                "falabella": (
                    "https://www.falabella.com.pe/falabella-pe/category/cat40695/Monitores?f.derived.variant.sellerId=FALABELLA",
                    False,
                ),
                "ripley": (
                    "https://simple.ripley.com.pe/tecnologia/computacion/monitores?s=mdco",
                    False,
                ),
                "tottus": (
                    "https://www.tottus.com.pe/tottus-pe/buscar?Ntt=monitores",
                    False,
                ),
                "efe": ("https://www.efe.com.pe/tecnologia/computacion/monitores.html", False),
                "curacao": ("https://www.lacuracao.pe/catalogsearch/result/?q=monitores", False),
                "hiraoka": ("https://hiraoka.com.pe/computo-y-tablets/monitores", False),
                "metro": (
                    "https://www.metro.pe/api/catalog_system/pub/products/search/?ft=monitor",
                    False,
                ),
                "wong": (
                    "https://www.wong.pe/api/catalog_system/pub/products/search/?ft=monitor",
                    False,
                ),
            },
        ),
        (
            "audifonos",
            "Audífonos y Headsets",
            True,
            20.0,
            {
                "falabella": (
                    "https://www.falabella.com.pe/falabella-pe/category/cat800582/Audifonos?f.derived.variant.sellerId=FALABELLA",
                    False,
                ),
                "ripley": (
                    "https://simple.ripley.com.pe/tecnologia/audio/audifonos?s=mdco",
                    False,
                ),
                "tottus": (
                    "https://www.tottus.com.pe/tottus-pe/buscar?Ntt=audifonos",
                    False,
                ),
                "efe": ("https://www.efe.com.pe/tecnologia/audifonos.html", False),
                "curacao": ("https://www.lacuracao.pe/tecnologia/audifonos.html", False),
                "hiraoka": ("https://hiraoka.com.pe/audio-y-musica/audifonos", False),
                "metro": (
                    "https://www.metro.pe/api/catalog_system/pub/products/search/tecnologia/audio/audifonos",
                    False,
                ),
                "wong": (
                    "https://www.wong.pe/api/catalog_system/pub/products/search/tecnologia/audio/audifonos",
                    False,
                ),
            },
        ),
        (
            "smartwatches",
            "Smartwatches y Wearables",
            True,
            45.0,
            {
                "falabella": (
                    "https://www.falabella.com.pe/falabella-pe/category/cat1830468/Smartwatch-y-wearables?f.derived.variant.sellerId=FALABELLA",
                    False,
                ),
                "ripley": (
                    "https://simple.ripley.com.pe/tecnologia/celulares/smartwatch-y-wearables?s=mdco",
                    False,
                ),
                "tottus": (
                    "https://www.tottus.com.pe/tottus-pe/buscar?Ntt=smartwatch",
                    False,
                ),
                "efe": ("https://www.efe.com.pe/tecnologia/celulares/smartwatch.html", False),
                "curacao": ("https://www.lacuracao.pe/tecnologia/celulares/smartwatch.html", False),
                "hiraoka": ("https://hiraoka.com.pe/celulares-y-telefonia/smartwatch", False),
                "metro": (
                    "https://www.metro.pe/api/catalog_system/pub/products/search/?ft=smartwatch",
                    False,
                ),
                "wong": (
                    "https://www.wong.pe/api/catalog_system/pub/products/search/?ft=smartwatch",
                    False,
                ),
            },
        ),
        (
            "audio",
            "Audio, Parlantes y Soundbars",
            False,
            50.0,
            {
                "falabella": (
                    "https://www.falabella.com.pe/falabella-pe/category/cat40488/Audio?f.derived.variant.sellerId=FALABELLA",
                    False,
                ),
                "ripley": (
                    "https://simple.ripley.com.pe/tecnologia/audio/equipos-de-sonido?s=mdco",
                    False,
                ),
                "tottus": (
                    "https://www.tottus.com.pe/tottus-pe/buscar?Ntt=parlantes",
                    False,
                ),
                "efe": ("https://www.efe.com.pe/tecnologia/audio.html", False),
                "curacao": ("https://www.lacuracao.pe/tecnologia/audio.html", False),
                "hiraoka": ("https://hiraoka.com.pe/audio-y-musica/audio", False),
                "metro": (
                    "https://www.metro.pe/api/catalog_system/pub/products/search/tecnologia/audio/parlantes",
                    False,
                ),
                "wong": (
                    "https://www.wong.pe/api/catalog_system/pub/products/search/tecnologia/audio/parlantes",
                    False,
                ),
            },
        ),
        (
            "camaras",
            "Cámaras y Drones",
            False,
            80.0,
            {
                "falabella": (
                    "https://www.falabella.com.pe/falabella-pe/category/cat40812/Fotografia?f.derived.variant.sellerId=FALABELLA",
                    False,
                ),
                "ripley": (
                    "https://simple.ripley.com.pe/tecnologia/camara-de-fotos/ver-todo?s=mdco",
                    False,
                ),
                "tottus": (
                    "https://www.tottus.com.pe/tottus-pe/buscar?Ntt=camaras",
                    False,
                ),
                "efe": ("https://www.efe.com.pe/tecnologia/fotografia-y-video.html", False),
                "curacao": ("https://www.lacuracao.pe/tecnologia/fotografia-y-video.html", False),
                "hiraoka": ("https://hiraoka.com.pe/camaras-y-drones", False),
                "metro": (
                    "https://www.metro.pe/api/catalog_system/pub/products/search/tecnologia/camaras",
                    False,
                ),
                "wong": (
                    "https://www.wong.pe/api/catalog_system/pub/products/search/tecnologia/camaras",
                    False,
                ),
            },
        ),
        (
            "almacenamiento_redes",
            "Almacenamiento y Redes",
            True,
            25.0,
            {
                "falabella": (
                    "https://www.falabella.com.pe/falabella-pe/search?Ntt=router+wifi+tp-link&f.derived.variant.sellerId=FALABELLA",
                    True,
                ),
                # Ripley SSR no soporta filtro de vendedor 1P en query string (`seller_facet` corre en microfrontend cliente);
                # rutas verificadas HTTP 200 con inventario 1P filtrado luego por `_is_ripley_search_item_official`.
                "ripley": (
                    (
                        "https://simple.ripley.com.pe/tecnologia/computacion/disco-duro-y-memorias?s=mdco",
                        False,
                    ),
                    (
                        "https://simple.ripley.com.pe/tecnologia/smart-home/routers-y-modems?s=mdco",
                        False,
                    ),
                ),
                "tottus": (
                    "https://www.tottus.com.pe/tottus-pe/buscar?Ntt=memoria+usb+microsd",
                    True,
                ),
                "efe": (
                    "https://www.efe.com.pe/catalogsearch/result/?q=router+wifi",
                    True,
                ),
                "curacao": (
                    "https://www.lacuracao.pe/catalogsearch/result/?q=router+wifi",
                    True,
                ),
                "hiraoka": (
                    "https://hiraoka.com.pe/computo-y-tablets/accesorios-computo/almacenamiento-externo",
                    False,
                ),
                "metro": (
                    "https://www.metro.pe/api/catalog_system/pub/products/search/tecnologia/computo/almacenamiento",
                    False,
                ),
                "wong": (
                    "https://www.wong.pe/api/catalog_system/pub/products/search/tecnologia/computo/almacenamiento",
                    False,
                ),
            },
        ),
        (
            "accesorios_pc",
            "Accesorios y Periféricos de PC",
            True,
            15.0,
            {
                "falabella": (
                    "https://www.falabella.com.pe/falabella-pe/category/cat40509/Accesorios-Computacion-y-Perifericos?f.derived.variant.sellerId=FALABELLA",
                    False,
                ),
                # `/tecnologia/accesorios-computacion` responde 404 en Ripley; mouse y teclados son 200 OK con 1P.
                "ripley": (
                    (
                        "https://simple.ripley.com.pe/tecnologia/computacion/mouse?s=mdco",
                        False,
                    ),
                    (
                        "https://simple.ripley.com.pe/tecnologia/computacion/teclados?s=mdco",
                        False,
                    ),
                ),
                "tottus": (
                    "https://www.tottus.com.pe/tottus-pe/buscar?Ntt=mouse",
                    True,
                ),
                "efe": (
                    "https://www.efe.com.pe/catalogsearch/result/?q=mouse",
                    True,
                ),
                "curacao": (
                    "https://www.lacuracao.pe/catalogsearch/result/?q=mouse",
                    True,
                ),
                "hiraoka": ("https://hiraoka.com.pe/computo-y-tablets/accesorios-computo", False),
                "metro": (
                    "https://www.metro.pe/api/catalog_system/pub/products/search/tecnologia/computo/accesorios-de-computo",
                    False,
                ),
                "wong": (
                    "https://www.wong.pe/api/catalog_system/pub/products/search/tecnologia/computo/accesorios-de-computo",
                    False,
                ),
            },
        ),
        (
            "smart_home",
            "Smart Home y Domótica",
            True,
            20.0,
            {
                "falabella": (
                    "https://www.falabella.com.pe/falabella-pe/category/cat11190471/Domotica-y-Smart-Home?f.derived.variant.sellerId=FALABELLA",
                    False,
                ),
                # Nota: el árbol smart-home/ver-todo y monitores en Ripley SSR devuelve actualmente 100% Marketplace
                # (0 ítems en `seller_facet=Ripley`); `_is_ripley_search_item_official` descarta todo tercero.
                "ripley": (
                    "https://simple.ripley.com.pe/tecnologia/smart-home/ver-todo?s=mdco",
                    False,
                ),
                "tottus": (
                    "https://www.tottus.com.pe/tottus-pe/buscar?Ntt=chromecast+google+nest+alexa",
                    True,
                ),
                "efe": ("https://www.efe.com.pe/tecnologia/smart-home-y-domotica.html", False),
                "curacao": (
                    "https://www.lacuracao.pe/tecnologia/smart-home-y-domotica.html",
                    False,
                ),
                "hiraoka": ("https://hiraoka.com.pe/smarthome", False),
                "metro": (
                    "https://www.metro.pe/api/catalog_system/pub/products/search/tecnologia/smart-home-y-domotica",
                    False,
                ),
                "wong": (
                    "https://www.wong.pe/api/catalog_system/pub/products/search/tecnologia/smart-home-y-domotica",
                    False,
                ),
            },
        ),
    )

    pagination_by_store = {
        "falabella": "query_page",
        "tottus": "query_page",
        "ripley": "query_page",
        "efe": "query_p",
        "curacao": "query_p",
        "hiraoka": "query_p",
        "metro": "vtex_range",
        "wong": "vtex_range",
    }

    registry: Dict[str, CategorySpec] = {}
    for slug, display_name, is_acc, min_price, store_urls in configs:
        sources: Dict[str, Tuple[StoreCategorySource, ...]] = {}
        for store_id in ALL_TECH_STORES:
            raw_entry = store_urls[store_id]
            if (
                isinstance(raw_entry, tuple)
                and len(raw_entry) == 2
                and isinstance(raw_entry[0], str)
                and isinstance(raw_entry[1], bool)
            ):
                entries: Tuple[Tuple[str, bool], ...] = (raw_entry,)
            else:
                entries = tuple(raw_entry)
            sources[store_id] = tuple(
                StoreCategorySource(
                    store=store_id,
                    category=slug,
                    url=u,
                    pagination=pagination_by_store[store_id],
                    page_size=48,
                    is_broad_category=ib,
                )
                for u, ib in entries
            )
        registry[slug] = CategorySpec(
            slug=slug,
            display_name=display_name,
            is_accessory_category=is_acc,
            min_valid_price_pen=min_price,
            store_sources=sources,
        )
    return registry


CATEGORY_REGISTRY: Dict[str, CategorySpec] = _build_default_category_registry()


def get_category_spec(slug: str) -> Optional[CategorySpec]:
    """Devuelve la especificación declarativa para un slug de categoría normalizado."""
    if not slug:
        return None
    return CATEGORY_REGISTRY.get(slug.strip().lower())


def list_registered_categories() -> List[str]:
    """Retorna la lista ordenada de slugs de categorías tecnológicas registradas."""
    return list(ALL_TECH_CATEGORIES)


def get_store_category_sources(
    stores: Optional[Sequence[str]] = None,
    categories: Optional[Sequence[str]] = None,
) -> List[StoreCategorySource]:
    """
    Resuelve de forma declarativa todas las fuentes `(store, category)` a barrer
    respetando filtros opcionales de tiendas y categorías.
    """
    target_stores = (
        [s.strip().lower() for s in stores if s and s.strip()]
        if stores is not None
        else list(ALL_TECH_STORES)
    )
    target_categories = (
        [c.strip().lower() for c in categories if c and c.strip()]
        if categories is not None
        else list(ALL_TECH_CATEGORIES)
    )

    resolved: List[StoreCategorySource] = []
    for cat_slug in target_categories:
        spec = get_category_spec(cat_slug)
        if spec is None:
            continue
        for store_id in target_stores:
            resolved.extend(spec.store_sources.get(store_id, ()))
    return resolved


def build_paginated_category_url(source: StoreCategorySource, page: int) -> str:
    """
    Construye la URL exacta de la página `page` (>= 1) según la estrategia de
    paginación real de la tienda (`query_page`, `query_p` o `vtex_range`).
    """
    if page < 1:
        raise ValueError("El número de página debe ser >= 1.")

    parsed = urlsplit(source.url)
    params = parse_qsl(parsed.query, keep_blank_values=True)

    if source.pagination == "query_page":
        updated = [(k, v) for k, v in params if k != "page"]
        updated.append(("page", str(page)))
    elif source.pagination == "query_p":
        has_p = any(k == "p" for k, _ in params)
        if page == 1 and not has_p:
            return source.url
        updated = [(k, v) for k, v in params if k != "p"]
        updated.append(("p", str(page)))
    elif source.pagination == "vtex_range":
        offset_from = (page - 1) * source.page_size
        offset_to = (page * source.page_size) - 1
        updated = [(k, v) for k, v in params if k not in {"_from", "_to"}]
        updated.extend([("_from", str(offset_from)), ("_to", str(offset_to))])
    else:
        raise ValueError(f"Estrategia de paginación no soportada: {source.pagination!r}")

    new_query = urlencode(updated, doseq=True)
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, new_query, ""))


_EXTRA_GIFT_TAIL_RE = re.compile(
    r"\s*\+\s*(?:smartwatch|reloj|juego|videojuego|mando|control|ea\s+sports)\b.*$",
    flags=re.IGNORECASE,
)

_ACCESSORY_LEAD_PREFIXES: Tuple[str, ...] = (
    "funda ",
    "case ",
    "carcasa ",
    "estuche ",
    "mica ",
    "vidrio templado ",
    "protector ",
    "correa ",
    "malla ",
    "pulsera ",
    "cargador ",
    "charger ",
    "cable ",
    "adaptador ",
    "soporte ",
    "rack ",
    "brazo ",
    "mochila ",
    "maletin ",
    "bolso ",
    "sleeve ",
    "tripode ",
)

_CONSUMABLE_WORDS_RE = re.compile(
    r"\b(?:botella|botellas|cartucho|cartuchos|toner|cabezal|recarga|repuesto|tambor|tinta\s+para)\b"
)

_CONSOLE_NON_HARDWARE_PREFIX_RE = re.compile(
    r"^(?:juego|videojuego|mando|control|estuche|funda|cargador|soporte|gift\s+card|membresia|tarjeta\s+de\s+regalo)\b"
)

_GIMBAL_EXPLICIT_RE = re.compile(
    r"\b(?:gimbal|osmo\s+mobile|dji\s+osmo|dji\s+rs\w*|ronin|zhiyun|feiyutech|hohem|insta360\s+flow|smooth\s*\d\w*)\b"
)
_GIMBAL_CONTEXT_RE = re.compile(
    r"\b(?:celular|smartphone|movil|camara|video|mano|ejes|vlog|selfie|tripode|dji|osmo|gimbal)\b"
)
_ELECTRICAL_STAB_RE = re.compile(
    r"\b(?:\d{2,5}\s*(?:va|kva|w|watts?)|ups|forza|cdp|apc|elise|chicago|solido|voltaje|tomas|corriente|electric[oa])\b"
)
_STANDALONE_CHARGER_NOUN_RE = re.compile(
    r"\b(?:cargador(?:es)?|chargers?|cubo\s+de\s+carga|adaptador\s+de\s+corriente|power\s*bank|powerbank|bateria\s+(?:externa|portatil))\b"
)
_MAIN_DEVICE_NOUN_BEFORE_CHARGER_RE = re.compile(
    r"\b(?:celular|smartphone|iphone|laptop|notebook|macbook|tablet|tableta|ipad|televisor|smart\s+tv|consola|audifonos?|auriculares?|smartwatch|camara)\b"
)
_PROJECTOR_NOUN_RE = re.compile(r"\b(?:videoproyector|video\s+proyector|proyector|projector)\b")
_NON_TECH_PROJECTOR_RE = re.compile(r"\b(?:foco\s+proyector|reflector|solar|navidad|galaxia|estrellas)\b")
_STREAMING_DONGLE_RE = re.compile(
    r"\b(?:roku\s+(?:express|stick|streaming|premiere|ultra)|fire\s+tv(?:\s+stick)?|apple\s+tv(?:\s+4k)?|google\s+tv\s+streamer|tv\s+box|mi\s+(?:tv\s+)?(?:stick|box)|chromecast)\b"
)
_SMART_HOME_TERMS: Tuple[str, ...] = (
    "aspiradora robot",
    "robot aspirador",
    "echo dot",
    "echo pop",
    "echo show",
    "echo spot",
    "echo studio",
    "echo hub",
    "alexa",
    "nest mini",
    "nest hub",
    "google nest",
    "chromecast",
    "google tv streamer",
    "fire tv",
    "roku",
    "apple tv 4k",
    "tv box",
    "mi box",
    "mi tv stick",
    "foco inteligente",
    "ampolleta inteligente",
    "enchufe inteligente",
    "toma inteligente",
    "interruptor inteligente",
    "timbre inteligente",
    "cerradura inteligente",
    "cerradura digital",
    "sensor inteligente",
    "camara de seguridad",
    "camara wifi",
    "camara ip",
    "tapo",
    "ezviz",
    "imou",
    "domotica",
    "smart home",
    "purificador de aire",
    "hub inteligente",
    "hub zigbee",
    "hub matter",
)
_AUDIFONOS_POSITIVE_TERMS: Tuple[str, ...] = (
    "audifono",
    "audifonos",
    "auricular",
    "auriculares",
    "airpods",
    "earbuds",
    "earphone",
    "galaxy buds",
    "redmi buds",
    "buds",
    "freebuds",
    "headset",
    "headphone",
    "pulse elite",
    "pulse explore",
    "wh-1000xm",
    "wf-1000xm",
)
_AUDIFONOS_FORBIDDEN_TERMS: Tuple[str, ...] = (
    "celular",
    "smartphone",
    "cargador",
    "cargadores",
    "charger",
    "adaptador",
    "funda",
    "fundas",
    "case",
    "parlante",
    "parlantes",
    "altavoz",
    "bocina",
    "barra de sonido",
    "soundbar",
)
_SMARTWATCH_PRIMARY_TERMS: Tuple[str, ...] = (
    "smartwatch",
    "smartwatches",
    "reloj inteligente",
    "pulsera inteligente",
    "pulseras inteligentes",
    "apple watch",
    "galaxy watch",
    "galaxy fit",
    "huawei watch",
    "redmi watch",
    "xiaomi watch",
    "honor watch",
    "moto watch",
    "watch fit",
    "watch gt",
    "amazfit",
    "smart band",
    "smartband",
    "mi band",
    "fitbit",
    "garmin",
)
_SMARTWATCH_NON_DEVICE_RE = re.compile(
    r"\b(?:correa|malla|pulsera(?!\s+inteligente)|funda|case|mica|cargador|charger|cable|adaptador|soporte|dock|"
    r"radio\s+reloj|reloj\s+despertador|despertador|de\s+pared|de\s+mesa)\b"
)
_SMARTWATCH_CONFLICT_FAMILY_RE = re.compile(
    r"\b(?:consola|playstation|ps5|ps4|nintendo|xbox|switch|echo\s+(?:spot|show|dot)|alexa)\b"
)
_SMARTWATCH_PHONE_EXCLUSION_RE = re.compile(
    r"\b(?:smartwatch|smartwatches|watch|reloj|relojes|smartband|smart\s+band|mi\s+band|galaxy\s+fit|pulsera\s+inteligente)\b"
)
_AUDIO_PHONE_EXCLUSION_RE = re.compile(
    r"\b(?:parlante|parlantes|altavoz|altavoces|speaker|speakers|bocina|bocinas|"
    r"soundbar|barra\s+de\s+sonido|subwoofer|minicomponente|torre\s+de\s+sonido|equipo\s+de\s+sonido)\b"
)
_PHONE_EXPLICIT_NOUNS: Tuple[str, ...] = (
    "celular",
    "celulares",
    "smartphone",
    "smartphones",
    "telefono celular",
)
_AUDIFONOS_EXPLICIT_TERMS: Tuple[str, ...] = (
    "audifono",
    "audifonos",
    "auricular",
    "auriculares",
    "headphone",
    "headphones",
    "earbud",
    "earbuds",
    "earphone",
    "headset",
    "headsets",
    "airpods",
)
_AUDIO_EXPLICIT_TERMS: Tuple[str, ...] = (
    "parlante",
    "parlantes",
    "altavoz",
    "altavoces",
    "speaker",
    "speakers",
    "bocina",
    "barra de sonido",
    "soundbar",
    "subwoofer",
    "minicomponente",
    "torre de sonido",
    "equipo de sonido",
)


def _is_smartwatch_device(clean_text: str) -> bool:
    """Identifica wearables/smartwatches reales excluyendo accesorios y celulares encabezando título."""
    if not clean_text:
        return False
    if _SMARTWATCH_NON_DEVICE_RE.search(clean_text) or _SMARTWATCH_CONFLICT_FAMILY_RE.search(clean_text):
        return False
    if clean_text.startswith(("celular ", "smartphone ", "iphone ")):
        return False
    if re.search(r"\b(?:para|compatible\s+con)\s+(?:apple\s+watch|galaxy\s+watch|smartwatch|reloj)\b", clean_text):
        return False
    return _contains_any_term(clean_text, _SMARTWATCH_PRIMARY_TERMS) or bool(
        re.search(r"\b(?:watch|reloj|relojes)\b", clean_text)
    )


def _contains_any_term(text: str, terms: Sequence[str]) -> bool:
    for term in terms:
        t = term.strip()
        if not t:
            continue
        if len(t) <= 4 or " " not in t:
            if re.search(rf"\b{re.escape(t)}", text):
                if t in {"ps5", "ps4", "nas", "xps", "loq", "tuf", "tv", "buds", "tapo"}:
                    if re.search(rf"\b{re.escape(t)}\b", text):
                        return True
                else:
                    return True
        else:
            if t in text:
                return True
    return False


def _is_gimbal_stabilizer(clean_text: str) -> bool:
    if _GIMBAL_EXPLICIT_RE.search(clean_text):
        return True
    if "estabilizador" in clean_text and _GIMBAL_CONTEXT_RE.search(clean_text) and not _ELECTRICAL_STAB_RE.search(clean_text):
        return True
    return False


def _is_electrical_stabilizer(clean_text: str) -> bool:
    if _is_gimbal_stabilizer(clean_text):
        return False
    if re.search(r"\b(?:ups|regulador\s+de\s+voltaje|supresor)\b", clean_text):
        return True
    return "estabilizador" in clean_text and not _GIMBAL_CONTEXT_RE.search(clean_text)


def _is_standalone_charger(clean_text: str) -> bool:
    if not _STANDALONE_CHARGER_NOUN_RE.search(clean_text):
        return False
    if clean_text.startswith(("cargador ", "cargadores ", "charger ", "chargers ", "cubo ", "adaptador ", "power bank", "powerbank", "bateria ")):
        return True
    m_ch = _STANDALONE_CHARGER_NOUN_RE.search(clean_text)
    prefix = clean_text[: m_ch.start()] if m_ch else clean_text
    return not bool(_MAIN_DEVICE_NOUN_BEFORE_CHARGER_RE.search(prefix))


def _is_video_projector(clean_text: str) -> bool:
    return bool(_PROJECTOR_NOUN_RE.search(clean_text) and not _NON_TECH_PROJECTOR_RE.search(clean_text))


def _is_tv_device(clean_text: str) -> bool:
    if _contains_any_term(clean_text, ("monitor", "monitores", "ultragear", "odyssey g", "zenscreen", "proart")):
        return False
    if clean_text.startswith(("rack ", "soporte ", "brazo ", "control ")):
        return False
    if _STREAMING_DONGLE_RE.search(clean_text) and not _contains_any_term(
        clean_text, ("televisor", "smart tv", "qled", "oled", "qned", "nanocell", "mini led", "miniled", "roku tv")
    ):
        return False
    if _contains_any_term(
        clean_text,
        ("televisor", "smart tv", "oled tv", "qled", "neo qled", "qned", "nanocell", "crystal uhd", "mini led", "miniled", "roku tv"),
    ):
        return True
    if re.search(r"\b(?:oled|qned|qn)(?:32|42|43|48|50|55|65|75|77|83|85)\b", clean_text):
        return True
    if re.search(r"\btv\b", clean_text) and (
        re.search(r"\b(?:32|40|42|43|48|50|55|58|60|65|70|75|77|83|85|86|98)\b", clean_text)
        or any(tok in clean_text for tok in ("4k", "uhd", "fhd", "google tv", "android tv", "webos", "tizen", "roku tv"))
    ):
        return True
    return False


def _has_audifonos_keyword(clean_text: str) -> bool:
    if not _contains_any_term(clean_text, _AUDIFONOS_POSITIVE_TERMS):
        return False
    if _contains_any_term(clean_text, _AUDIFONOS_FORBIDDEN_TERMS):
        return False
    if clean_text.startswith("cable "):
        return False
    if re.search(r"\bcables?\b", clean_text) and not re.search(r"\bcon\s+cable\b", clean_text):
        return False
    return True


def _classify_phase_a_explicit_noun(
    clean_text: str,
    *,
    has_acc_lead: bool,
    has_consumable: bool,
    starts_with_acc_noun: bool,
) -> Optional[str]:
    """
    Fase A (Puerta de Sustantivo Explícito):
    Cuando el producto principal declara explícitamente su tipo de dispositivo ('parlante',
    'smartwatch', 'audífono', 'tablet', 'laptop', 'televisor', 'monitor', 'impresora',
    'celular', 'consola', 'cámara'), fija su categoría canónica con prioridad absoluta sobre
    cualquier palabra secundaria de marca o modelo ('Pixel' en 'Pixel Art', 'Redmi', 'Galaxy').
    """
    if has_acc_lead or starts_with_acc_noun:
        return None

    # A1. Smart Home con sustantivo explícito antes que parlante/cámara/reloj (Echo Dot, Tapo, Cerradura)
    if (
        not _is_tv_device(clean_text)
        and not _is_video_projector(clean_text)
        and _contains_any_term(
            clean_text,
            (
                "aspiradora robot",
                "robot aspirador",
                "echo show",
                "echo dot",
                "echo pop",
                "echo spot",
                "echo studio",
                "echo hub",
                "cerradura inteligente",
                "cerradura digital",
                "timbre inteligente",
                "camara de seguridad",
                "camara wifi",
                "camara ip",
            ),
        )
    ):
        return "smart_home"

    # A2. Tablets explícito
    if (
        not _contains_any_term(clean_text, ("tableta grafica", "wacom"))
        and not re.search(r"\b(?:para|compatible\s+con)\s+(?:tablet|tableta|ipad)\b", clean_text)
        and _contains_any_term(clean_text, ("tablet", "tableta", "ipad"))
    ):
        return "tablets"

    # A3. Laptops explícito
    if (
        not _contains_any_term(clean_text, ("legion go", "rog ally", "steam deck"))
        and not re.search(r"\b(?:para|compatible\s+con)\s+(?:laptop|notebook|macbook)\b", clean_text)
        and _contains_any_term(clean_text, ("laptop", "notebook", "macbook", "ultrabook", "chromebook"))
    ):
        return "laptops"

    # A4. Televisores y Proyectores explícito
    if (
        _contains_any_term(clean_text, ("televisor", "smart tv", "proyector", "videoproyector", "video proyector"))
        and (_is_tv_device(clean_text) or _is_video_projector(clean_text))
    ):
        return "televisores"

    # A5. Monitores explícito (antes que Audio para no desviar 'Monitor con Parlantes')
    if (
        not _is_video_projector(clean_text)
        and not _is_tv_device(clean_text)
        and not re.search(r"\b(?:para|compatible\s+con)\s+monitores?\b", clean_text)
        and _contains_any_term(clean_text, ("monitor", "monitores"))
    ):
        return "monitores"

    # A6. Smartwatches y Wearables explícito (antes que Smartphones y Audio)
    if (
        _contains_any_term(
            clean_text,
            ("smartwatch", "smartwatches", "reloj inteligente", "smartband", "smart band", "pulsera inteligente"),
        )
        and _is_smartwatch_device(clean_text)
    ):
        return "smartwatches"

    # A7. Impresoras explícito
    if (
        not has_consumable
        and not clean_text.startswith(("tinta ", "toner ", "cartucho ", "botella ", "repuesto ", "cabezal "))
        and not re.search(r"\b(?:para|compatible\s+con)\s+(?:impresora|multifuncional)\b", clean_text)
        and _contains_any_term(clean_text, ("impresora", "impresoras", "multifuncional"))
    ):
        return "impresoras"

    # A8. Consolas explícito
    if (
        not _CONSOLE_NON_HARDWARE_PREFIX_RE.match(clean_text)
        and not re.search(
            r"\b(?:para|compatible\s+con)\s+(?:consola|playstation|ps5|ps4|nintendo\s+switch|xbox)\b",
            clean_text,
        )
        and _contains_any_term(clean_text, ("consola", "nintendo switch", "playstation", "xbox"))
    ):
        return "consolas"

    # A9. Smartphones explícito (salvo si el producto principal es un smartwatch o accesorio para celular)
    if (
        not _SMARTWATCH_PHONE_EXCLUSION_RE.search(clean_text)
        and not re.search(
            r"\b(?:para|compatible\s+con)\s+(?:celular|celulares|smartphone|smartphones|telefono)\b",
            clean_text,
        )
        and _contains_any_term(clean_text, _PHONE_EXPLICIT_NOUNS)
    ):
        return "celulares"

    # A10. Audífonos explícito
    if _contains_any_term(clean_text, _AUDIFONOS_EXPLICIT_TERMS) and _has_audifonos_keyword(clean_text):
        return "audifonos"

    # A11. Audio explícito (parlante/altavoz/speaker/soundbar/subwoofer -> SIEMPRE Audio, aunque diga Pixel Art)
    is_main_screen_device = _contains_any_term(
        clean_text,
        ("laptop", "notebook", "televisor", "smart tv", "celular", "smartphone", "tablet", "ipad", "monitor"),
    )
    if not is_main_screen_device and _contains_any_term(clean_text, _AUDIO_EXPLICIT_TERMS):
        return "audio"

    # A12. Cámaras / Gimbals / Drones explícito (excluye webcams y cámaras IP de seguridad)
    if (
        not _contains_any_term(clean_text, ("webcam", "camara web", "camara de seguridad", "camara wifi", "camara ip"))
        and (
            _contains_any_term(
                clean_text,
                (
                    "camara digital",
                    "camara mirrorless",
                    "camara reflex",
                    "camara instantanea",
                    "camara deportiva",
                    "camara de accion",
                    "camara de video",
                    "videocamara",
                    "dslr",
                    "gimbal",
                    "dron",
                    "drone",
                ),
            )
            or (
                clean_text.startswith(("camara ", "camaras "))
                and not _contains_any_term(clean_text, _PHONE_EXPLICIT_NOUNS)
            )
        )
    ):
        return "camaras"

    return None


def _classify_phase_b_model_fallback(
    clean_text: str,
    *,
    has_acc_lead: bool,
    has_consumable: bool,
    has_primary_device: bool,
    starts_with_acc_noun: bool,
) -> Optional[str]:
    """
    Fase B (Fallback por modelo cuando Fase A no encontró sustantivo explícito):
    Aplica coincidencia por series/modelos manteniendo Smartwatches antes que Smartphones
    y restringiendo 'Pixel' únicamente a 'google pixel' o 'pixel <N>' (nunca 'pixel art').
    """
    # 1. Tablets por familia (Galaxy Tab, Redmi Pad, MatePad, etc.)
    if (
        not has_acc_lead
        and not _contains_any_term(clean_text, ("tableta grafica", "wacom"))
        and _contains_any_term(
            clean_text,
            (
                "galaxy tab",
                "samsung tab",
                "redmi pad",
                "xiaomi pad",
                "matepad",
                "idea tab",
                "lenovo tab",
                "honor pad",
            ),
        )
    ):
        return "tablets"

    # 2. Laptops por línea
    if (
        not has_acc_lead
        and not starts_with_acc_noun
        and not _contains_any_term(clean_text, ("legion go", "rog ally", "steam deck"))
        and not bool(re.search(r"\b(?:para|compatible\s+con)\s+(?:laptop|notebook|macbook)\b", clean_text))
        and _contains_any_term(
            clean_text,
            (
                "ideapad",
                "thinkpad",
                "legion",
                "loq",
                "vivobook",
                "zenbook",
                "rog strix",
                "rog zephyrus",
                "asus tuf",
                "hp victus",
                "hp omen",
                "pavilion",
                "acer nitro",
                "aspire",
                "predator",
                "inspiron",
                "latitude",
                "xps",
                "imac",
                "all in one",
            ),
        )
    ):
        return "laptops"

    # 3. Televisores y Proyectores por tecnología/código
    if not has_acc_lead and (_is_tv_device(clean_text) or _is_video_projector(clean_text)):
        return "televisores"

    # 4. Smartwatches y Wearables (antes que Smartphones)
    if not has_acc_lead and not starts_with_acc_noun and _is_smartwatch_device(clean_text):
        return "smartwatches"

    # 5. Smartphones por serie/modelo (Pixel restringido a 'google pixel' o 'pixel \d+')
    is_non_phone_wearable_or_audio = (
        bool(_SMARTWATCH_PHONE_EXCLUSION_RE.search(clean_text))
        or bool(_AUDIO_PHONE_EXCLUSION_RE.search(clean_text))
        or (
            _contains_any_term(
                clean_text,
                (
                    "galaxy buds", "redmi buds", "galaxy watch", "galaxy fit",
                    "redmi watch", "xiaomi watch", "huawei watch", "apple watch",
                    "airpods", "freebuds", "watch fit", "watch gt",
                ),
            )
            and not _contains_any_term(clean_text, ("celular", "smartphone"))
        )
    )
    if (
        not has_acc_lead
        and not starts_with_acc_noun
        and not is_non_phone_wearable_or_audio
        and (
            _contains_any_term(
                clean_text,
                (
                    "iphone",
                    "galaxy s",
                    "galaxy a",
                    "galaxy z",
                    "galaxy m",
                    "galaxy f",
                    "redmi note",
                    "redmi a",
                    "redmi c",
                    "poco ",
                    "moto g",
                    "moto e",
                    "moto edge",
                    "motorola edge",
                    "motorola g",
                    "motorola e",
                    "motorola razr",
                    "razr",
                    "honor magic",
                    "honor x",
                    "honor 200",
                    "honor 400",
                    "honor 600",
                    "honor h600",
                    "honor play",
                    "huawei pura",
                    "huawei nova",
                    "xiaomi 13",
                    "xiaomi 14",
                    "xiaomi 15",
                    "xiaomi 16",
                    "xiaomi 17",
                    "realme",
                    "oppo find",
                    "oppo reno",
                    "oppo a",
                    "vivo v",
                    "vivo y",
                    "vivo x",
                    "oneplus",
                    "infinix",
                    "tecno ",
                    "zte blade",
                    "zte a",
                    "nubia",
                ),
            )
            or bool(re.search(r"\b(?:google\s+pixel|pixel\s+\d{1,2}[a-z]?)\b", clean_text))
            or bool(re.search(r"\bsamsung\s+(?:[asmf]\d{1,3}[a-z]?|z\s*(?:fold|flip))\b", clean_text))
            or (
                bool(re.search(r"\bredmi\s+(?:\d{1,2}[a-z]?|turbo)\b(?!\.\d)", clean_text))
                and not _contains_any_term(clean_text, ("pad", "watch", "buds"))
            )
            or (
                bool(re.search(r"\b5g\b", clean_text))
                and bool(
                    re.search(
                        r"\b(?:4|6|8|12|16|24)\s*(?:gb|g)?(?:\s*ram)?\s*[+/ ]\s*(?:64|128|256|512|1024)\s*(?:gb|g)\b"
                        r"|\b(?:64|128|256|512|1024)\s*(?:gb|g)\s*[+/ ]\s*(?:4|6|8|12|16|24)\s*(?:gb|g)\b",
                        clean_text,
                    )
                )
                and not _contains_any_term(
                    clean_text,
                    ("tablet", "tableta", "ipad", "tab ", "pad ", "laptop", "notebook", "macbook", "router", "modem", "cpe"),
                )
            )
        )
    ):
        return "celulares"

    # 6. Consolas por abreviatura/portátil
    if not _CONSOLE_NON_HARDWARE_PREFIX_RE.match(clean_text) and _contains_any_term(
        clean_text,
        ("playstation 5", "ps5", "playstation 4", "ps4", "xbox series", "steam deck", "rog ally", "legion go"),
    ):
        return "consolas"

    # 7. Monitores por línea
    if (
        not has_acc_lead
        and not _is_video_projector(clean_text)
        and not _is_tv_device(clean_text)
        and _contains_any_term(clean_text, ("ultragear", "odyssey g", "zenscreen", "proart"))
    ):
        return "monitores"

    # 8. Impresoras por línea
    if not has_consumable and _contains_any_term(
        clean_text,
        ("ecotank", "smart tank", "pixma", "laserjet", "deskjet", "escaner"),
    ):
        return "impresoras"

    # 9. Smart Home y Domótica
    if not has_acc_lead and not _is_tv_device(clean_text) and not _is_video_projector(clean_text):
        has_smart_home_purifier = "purificador" in clean_text and any(
            w in clean_text for w in ("inteligente", "smart", "wifi", "wi fi", "xiaomi", "hepa", "aire")
        )
        if has_smart_home_purifier or _contains_any_term(clean_text, _SMART_HOME_TERMS):
            return "smart_home"

    # 10. Audífonos por línea
    if not has_acc_lead and _has_audifonos_keyword(clean_text):
        return "audifonos"

    # 11. Cámaras y Gimbals por línea
    if (
        not has_acc_lead
        and not _contains_any_term(clean_text, ("webcam", "camara web", "camara de seguridad", "camara wifi", "camara ip"))
        and _contains_any_term(
            clean_text,
            ("instax", "gopro", "insta360", "handycam", "dji ", "eos r", "zv-e", "alpha a6", "alpha a7", "osmo"),
        )
    ):
        return "camaras"

    # 12. Audio por línea
    is_main_screen_device = _contains_any_term(
        clean_text,
        ("laptop", "notebook", "televisor", "smart tv", "celular", "smartphone", "tablet", "ipad", "monitor"),
    )
    if not has_acc_lead and not is_main_screen_device and _contains_any_term(
        clean_text,
        ("home theater", "one body", "one box", "partybox", "xboom", "boombox", "radio portatil", "tornamesa"),
    ):
        return "audio"

    # 13. Almacenamiento y Redes
    if not has_primary_device and _contains_any_term(
        clean_text,
        (
            "router",
            "modem",
            "repetidor",
            "access point",
            "punto de acceso",
            "wifi mesh",
            "deco ",
            "switch de red",
            "switch ethernet",
            "switch gigabit",
            "adaptador usb wifi",
            "adaptador wifi",
            "adaptador ethernet",
            "adaptador de red",
            "extensor wifi",
            "extensor de rango",
            "archer ",
            "disco duro externo",
            "disco externo",
            "ssd externo",
            "ssd interno",
            "disco solido",
            "estado solido",
            "nvme",
            "memoria usb",
            "pendrive",
            "flash drive",
            "microsd",
            "micro sd",
            "sdxc",
            "sdhc",
            "tarjeta de memoria",
            "nas",
        ),
    ):
        return "almacenamiento_redes"

    # 14. Accesorios y Periféricos PC
    if (
        not has_primary_device
        and not _is_gimbal_stabilizer(clean_text)
        and (
            _is_electrical_stabilizer(clean_text)
            or _contains_any_term(
                clean_text,
                (
                    "mouse",
                    "raton",
                    "teclado",
                    "keyboard",
                    "webcam",
                    "camara web",
                    "logitech brio",
                    "power bank",
                    "powerbank",
                    "bateria externa",
                    "bateria portatil",
                    "cargador",
                    "charger",
                    "supresor",
                    "ups",
                    "apple pencil",
                    "cooler para laptop",
                    "base para laptop",
                    "soporte para laptop",
                    "soporte para monitor",
                    "brazo para monitor",
                    "pad mouse",
                    "mousepad",
                    "mouse pad",
                    "hub usb",
                    "docking",
                    "capturadora",
                    "microfono usb",
                    "microfono gamer",
                    "tableta grafica",
                    "wacom",
                    "mando ",
                    "control inalambrico",
                    "dualsense",
                    "joy-con",
                    "joycon",
                    "joystick",
                ),
            )
        )
    ):
        return "accesorios_pc"

    return None


def _classify_clean_text(clean_text: str) -> Optional[str]:
    if not clean_text:
        return None

    has_acc_lead = clean_text.startswith(_ACCESSORY_LEAD_PREFIXES) and not clean_text.startswith(
        ("pulsera inteligente", "pulseras inteligentes")
    )
    has_consumable = bool(_CONSUMABLE_WORDS_RE.search(clean_text))
    starts_with_acc_noun = clean_text.startswith(
        (
            "cargador ", "cargadores ", "charger ", "chargers ", "power bank", "powerbank",
            "bateria ", "adaptador ", "cooler ", "base ", "soporte ", "rack ", "brazo ",
            "hub ", "docking ", "teclado ", "mouse ", "raton ", "webcam ", "pendrive ",
            "memoria ", "disco ", "ssd ", "hdd ", "router ", "modem ", "repetidor ",
            "extensor ", "estabilizador ", "supresor ", "ups ", "funda ", "case ",
            "carcasa ", "estuche ", "mica ", "protector ", "correa ", "cable ",
        )
    )
    has_primary_device = (
        not starts_with_acc_noun
        and not bool(
            re.search(
                r"\b(?:para|compatible\s+con)\s+(?:laptop|notebook|macbook|pc|tv|televisor|tablet|ipad|celular|ps5|xbox|monitor)\b",
                clean_text,
            )
        )
        and _contains_any_term(
            clean_text,
            (
                "laptop", "notebook", "macbook", "ultrabook", "chromebook",
                "vivobook", "zenbook", "ideapad", "thinkpad", "victus", "loq",
                "tuf", "aspire", "nitro", "predator", "omnibook", "pavilion", "omen",
                "tablet", "tableta", "ipad", "galaxy tab", "matepad", "redmi pad",
                "televisor", "smart tv", "celular", "smartphone", "iphone",
                "galaxy s", "galaxy a", "galaxy z", "oppo find", "oppo reno",
            ),
        )
    )

    # Nivel 0: Gimbals / cargadores independientes / racks explícitos de montaje antes que equipos principales
    if _is_gimbal_stabilizer(clean_text):
        return "camaras"

    if _is_standalone_charger(clean_text):
        return "accesorios_pc"

    if clean_text.startswith(("rack ", "soporte ", "brazo ")):
        if re.search(r"\b(?:monitor|laptop|notebook)\b", clean_text) and not re.search(r"\b(?:tv|televisor)\b", clean_text):
            return "accesorios_pc"
        return None

    # Fase A: Puerta de Sustantivo Explícito
    phase_a_cat = _classify_phase_a_explicit_noun(
        clean_text,
        has_acc_lead=has_acc_lead,
        has_consumable=has_consumable,
        starts_with_acc_noun=starts_with_acc_noun,
    )
    if phase_a_cat is not None:
        return phase_a_cat

    # Fase B: Fallback por modelo cuando Fase A no detectó sustantivo explícito
    return _classify_phase_b_model_fallback(
        clean_text,
        has_acc_lead=has_acc_lead,
        has_consumable=has_consumable,
        has_primary_device=has_primary_device,
        starts_with_acc_noun=starts_with_acc_noun,
    )


_STORAGE_NETWORK_VALID_RE = re.compile(
    r"\b(?:"
    r"ssd|hdd|nvme|m\.2|sata|disco\s+(?:duro|externo|solido)|estado\s+solido|"
    r"pendrive|memoria\s+usb|flash\s+drive|micro\s*sd|sdxc|sdhc|tarjeta\s+(?:de\s+memoria|sd)|"
    r"router|mesh|deco|repetidor|extensor\s+(?:wifi|rango)|switch\s+(?:de\s+red|ethernet|gigabit)|"
    r"access\s+point|punto\s+de\s+acceso|nas|modem|"
    r"adaptador\s+(?:wifi|usb\s+wifi|ethernet|de\s+red)|tarjeta\s+de\s+red|antena\s+wifi"
    r")\b",
    re.I,
)


def is_valid_storage_or_network_item(title: str, url: str = "") -> bool:
    """Valida que un producto en `almacenamiento_redes` sea hardware real de almacenamiento o redes."""
    raw = f"{title or ''} {url or ''}".strip()
    if not raw:
        return False
    clean = re.sub(r"[/\-_\.]+", " ", strip_accents_lower(raw))
    return bool(_STORAGE_NETWORK_VALID_RE.search(clean))


def is_valid_product_for_category(title: str, category: str, url: str = "") -> bool:
    """
    Reglas negativas de pureza por categoría sobre el producto principal (después de retirar combos reales):
    - Audífonos: exige señal de audífono/earbud/headset y excluye celular, cargador, cable, adaptador, funda, case, parlante, soundbar.
    - Monitores: excluye proyector, televisor, smart tv y soporte/brazo sin monitor principal.
    - Smart Home: excluye televisores / Smart TV / Roku TV.
    - Accesorios PC: excluye gimbals / estabilizadores de cámara o celular.
    - Smartphones: excluye cargadores independientes, fundas/cases/micas/cables y gimbals.
    """
    raw_cat = strip_accents_lower(category or "").strip()
    if not raw_cat:
        return True
    alias_display = _CATEGORY_FILTER_ALIASES.get(raw_cat)
    if alias_display:
        slug_map = {strip_accents_lower(v): k for k, v in CATEGORY_CATALOG_DISPLAY_NAMES.items()}
        cat_slug = slug_map.get(strip_accents_lower(alias_display), raw_cat)
    else:
        cat_slug = raw_cat

    norm_raw = strip_accents_lower(title or "")
    clean = re.sub(r"\s+", " ", _EXTRA_GIFT_TAIL_RE.sub("", _strip_bundles_and_colors(norm_raw, category=cat_slug))).strip()
    if not clean:
        return False

    if cat_slug == "audifonos":
        if _contains_any_term(clean, _AUDIFONOS_FORBIDDEN_TERMS):
            return False
        if clean.startswith("cable ") or (
            re.search(r"\bcables?\b", clean) and not re.search(r"\bcon\s+cable\b", clean)
        ):
            return False
        if _contains_any_term(clean, _AUDIFONOS_POSITIVE_TERMS):
            return True
        if url:
            url_clean = re.sub(r"[/\-_\.]+", " ", strip_accents_lower(urlsplit(url).path or ""))
            return _contains_any_term(url_clean, _AUDIFONOS_POSITIVE_TERMS)
        return False

    if cat_slug == "monitores":
        if _is_video_projector(clean) or _is_tv_device(clean):
            return False
        if clean.startswith(("soporte ", "brazo ", "rack ", "base ")) or re.search(
            r"\b(?:soporte|brazo)\s+(?:para|de)\s+monitor\b", clean
        ):
            return False
        return True

    if cat_slug == "smart_home":
        if _is_tv_device(clean) or _is_video_projector(clean):
            return False
        return True

    if cat_slug == "accesorios_pc":
        if _is_gimbal_stabilizer(clean):
            return False
        return True

    if cat_slug == "celulares":
        if _is_standalone_charger(clean) or _is_gimbal_stabilizer(clean):
            return False
        if clean.startswith(_ACCESSORY_LEAD_PREFIXES):
            return False
        if _SMARTWATCH_PHONE_EXCLUSION_RE.search(clean):
            return False
        if _AUDIO_PHONE_EXCLUSION_RE.search(clean) and not _contains_any_term(clean, _PHONE_EXPLICIT_NOUNS):
            return False
        return True

    if cat_slug == "almacenamiento_redes":
        return is_valid_storage_or_network_item(title, url)

    return True


def infer_tech_category(
    title: str,
    url: str = "",
    default_category: str = "otros_tech",
) -> str:
    """
    Clasifica de forma genérica un producto tecnológico a partir de su producto principal y URL.
    Respeta '+' como Plus de modelo ('Pro+', 'S25+', 'Tab S10+', '15+') y separa combos reales ('+ Buds').
    """
    norm_raw = strip_accents_lower(title or "")
    raw_title = _strip_bundles_and_colors(norm_raw)
    raw_title = _EXTRA_GIFT_TAIL_RE.sub("", raw_title).strip()
    norm_title = re.sub(r"\s+", " ", raw_title).strip()

    matched = _classify_clean_text(norm_title)
    if matched:
        return matched

    if url:
        parsed_path = urlsplit(url).path or url
        norm_url = re.sub(r"[/\-_\.]+", " ", strip_accents_lower(parsed_path))
        norm_url = re.sub(r"\s+", " ", norm_url).strip()
        matched_url = _classify_clean_text(norm_url)
        if matched_url:
            return matched_url

    return default_category
