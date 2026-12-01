"""
Validador Universal sobre el Corpus Completo y Resolvedor Multi-Tienda (universal_matcher.py).
Implementa:
1. match_product_universal(target_product, candidate_page_data) -> bool
   Evalúa el Corpus Completo del Candidato:
   full_corpus = f"{candidate.title} {candidate.url} {json.dumps(candidate.tech_specs, ensure_ascii=False)} {candidate.description}".lower()
   aplicando las 6 reglas universales (colores ignorados, modelo/chip exacto sin sub-modelos intrusos,
   almacenamiento en corpus completo, pulgadas con tolerancia comercial en tablets/laptops y exactitud en TVs,
   conectividad Wi-Fi vs Cellular/5G y 5G vs 4G).
2. filter_offers_by_price_sanity(offers) -> List[Dict[str, Any]]
   Filtro estadístico de cordura de precio (0.10 <= price / median_price <= 1.65).
3. UniversalProductResolver
   Motor asíncrono que resuelve cualquier producto en las 8 tiendas del retail peruano
   usando consultas en cascada (specific_query -> broad_model_query), resolución de variantes
   multi-SKU y validación sobre el corpus completo.
"""
import asyncio
import json
import re
import statistics
import unicodedata
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from app.core.logging import get_logger
from app.collectors.color_stripper import strip_color_tokens
from app.collectors.query_builder import (
    FORBIDDEN_QUERY_COLORS,
    FORBIDDEN_QUERY_MARKETING_WORDS,
    SUBBRAND_LINE_TO_PARENT_BRAND,
    TV_SCREEN_INCHES,
    VALID_RAM_GB,
    VALID_STORAGE_GB,
    build_clean_catalog_queries,
    build_search_queries,
)
from app.collectors.tech_normalizer import (
    DEFAULT_NEUTRAL_TOKENS,
    evaluate_strict_guardrails,
    expand_retail_abbreviations,
    extract_product_codes,
    extract_specs_storage_and_ram,
    has_exact_code_match,
    normalize_tech_text,
    strip_expandable_memory_clauses,
)
from app.collectors.url_utils import (
    build_store_search_url,
    canonicalize_store_url,
)
from app.collectors.validators import PRICE_OUTLIER_MIN_RATIO

logger = get_logger("collectors.universal_matcher")

ALL_8_PERU_STORES: Tuple[str, ...] = (
    "falabella",
    "tottus",
    "ripley",
    "efe",
    "curacao",
    "hiraoka",
    "metro",
    "wong",
)

# Palabras de accesorios y reacondicionados que deben bloquearse cuando el producto objetivo es nuevo
UNIVERSAL_ACCESSORY_KEYWORDS: Tuple[str, ...] = (
    "funda",
    "fundas",
    "case",
    "protector",
    "protectores",
    "mica",
    "micas",
    "cargador",
    "cargadores",
    "cable",
    "cables",
    "adaptador",
    "adaptadores",
    "audifono",
    "audifonos",
    "reloj",
    "relojes",
    "band",
    "correa",
    "carcasa",
    "estuche",
    "soporte",
    "holder",
    "glass",
    "templado",
    "teclado",
    "keyboard",
    "trackpad",
    "folio",
    "pencil",
    "stylus",
    "lapiz",
    "reacondicionado",
    "reacondicionados",
    "reacondicionada",
    "refurbished",
    "renovado",
    "renovada",
    "seminuevo",
    "openbox",
)

# Sufijos de gama/sub-modelo mutuamente excluyentes
STRICT_SUBMODEL_TIERS: Tuple[str, ...] = (
    "pro",
    "air",
    "mini",
    "max",
    "ultra",
    "plus",
    "fe",
    "lite",
    "essential",
    "fold",
    "flip",
    "neo",
    "16e",
    "15e",
)

# Grupos de equivalencia comercial de pulgadas en Tablets y Laptops
COMMERCIAL_SCREEN_EQUIVALENTS: List[Set[str]] = [
    {"10.8", "10.9", "11", "11.0"},
    {"13", "13.0", "13.3", "13.6"},
    {"15", "15.0", "15.3", "15.6"},
]

# Tamaños de pantalla de Tablets/Laptops competidores (para rechazar iPad 13" cuando se busca 11", o MacBook 15" cuando se busca 13.6")
CONFLICTING_TABLET_LAPTOP_SIZES: Set[str] = {
    "8.3", "8.7", "10.9", "11", "12.4", "12.9", "13", "13.3", "13.6", "14", "15", "15.3", "15.6", "16", "17"
}


def _normalize_corpus_text(text: str) -> str:
    """
    Normaliza texto eliminando tildes, unificando memoria/almacenamiento (12 GB -> 12gb, 12+512GB -> 12gb 512gb),
    expandiendo abreviaturas retail Perú (r5 -> ryzen 5, ci5/c5 -> core i5, ips3 -> ideapad slim 3, + -> plus)
    y códigos compuestos de modelos/TVs.
    """
    if not text:
        return ""
    cleaned = re.sub(r"\.(html?|php|aspx?)\b", " ", str(text), flags=re.IGNORECASE)
    cleaned = expand_retail_abbreviations(cleaned)
    cleaned = re.sub(r"\b(u\d{4})([a-z])\b", r"\1 \1\2", cleaned)
    cleaned = re.sub(r"\b(ux\d{4})([a-z]{1,2})\b", r"\1 \1\2 a14", cleaned)
    cleaned = re.sub(r"\b(tb336[a-z0-9]*)\b", r"\1 idea tab 11", cleaned)
    cleaned = re.sub(r"\b(fx607[a-z0-9]*)\b", r"\1 tuf f16 intel", cleaned)
    cleaned = re.sub(r"\b(82xq[a-z0-9]*)\b", r"\1 ideapad slim 3 ryzen 5", cleaned)
    cleaned = re.sub(r"\b(83je[a-z0-9]*)\b", r"\1 loq 15 intel i7", cleaned)
    cleaned = re.sub(r"\bteclado\s+en\s+(?:espanol|ingles)\b", " ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def normalize_product_signature(
    brand: str = "",
    title: str = "",
    extra_text: str = "",
) -> str:
    """
    Normalizador Universal de Textos y Capacidades:
    a) Concatena siempre f"{brand} {title}" (porque tiendas como Tottus o Falabella
       ponen la marca en `brand` y solo el modelo en `title`).
    b) Estandariza unidades eliminando espacios intermedios:
       r'(\\d+)\\s*(gb|tb|pulgadas|")' -> r'\\1\\2' en minúsculas
       ("256 GB" == "256gb", "128 GB" == "128gb", "64 GB" == "64gb", "8 GB" == "8gb", "4 GB" == "4gb").
    c) Elimina colores en español e inglés.
    """
    combined_raw = f"{brand or ''} {title or ''} {extra_text or ''}".strip()
    if not combined_raw:
        return ""
    # Estandarizar unidades antes y después de limpiar colores
    unit_std = re.sub(
        r'(\d+)\s*(gb|tb|pulgadas|")',
        lambda m: f"{m.group(1)}{m.group(2).lower()}",
        combined_raw,
        flags=re.IGNORECASE,
    )
    unit_std = re.sub(r"\b(128|256|512|1024)\s*ssd\b", r"\1gb ssd", unit_std, flags=re.IGNORECASE)
    color_free = strip_color_tokens(unit_std)
    return _normalize_corpus_text(color_free)


def _has_word(token: str, normalized_text: str) -> bool:
    if not token or not normalized_text:
        return False
    low = token.lower()
    if bool(re.search(rf"\b{re.escape(low)}\b", normalized_text)):
        return True
    if low in {"3", "5", "7", "9"} and bool(re.search(rf"\bcore\s+i{re.escape(low)}\b", normalized_text)):
        return True
    if low in {"i3", "i5", "i7", "i9"} and bool(re.search(rf"\bcore\s+{re.escape(low[1:])}\b", normalized_text)):
        return True
    return False


def _extract_target_profile(target_product: Any) -> Dict[str, Any]:
    """
    Extrae el perfil técnico normalizado de cualquier producto objetivo
    (sea un dict de CATALOG_PRODUCTS, un ProductEntity o un string de título).
    """
    if isinstance(target_product, str):
        title = target_product
        category = ""
        brand = ""
        tech_specs: Dict[str, Any] = {}
        fp_dict: Dict[str, Any] = {}
    elif isinstance(target_product, dict):
        title = str(target_product.get("title") or "")
        category = str(target_product.get("category") or "")
        brand = str(target_product.get("brand") or "")
        tech_specs = target_product.get("tech_specs") or target_product.get("techSpecs") or {}
        fp_dict = target_product.get("fingerprint") or {}
        if hasattr(fp_dict, "model_dump"):
            fp_dict = fp_dict.model_dump()
    else:
        title = str(getattr(target_product, "title", "") or "")
        category = str(getattr(target_product, "category", "") or "")
        brand = str(getattr(target_product, "brand", "") or "")
        raw_specs = getattr(target_product, "tech_specs_json", None) or getattr(target_product, "tech_specs", None)
        if isinstance(raw_specs, str):
            try:
                tech_specs = json.loads(raw_specs)
            except Exception:
                tech_specs = {}
        elif isinstance(raw_specs, dict):
            tech_specs = raw_specs
        else:
            tech_specs = {}
        fp_dict = {}

    title = strip_color_tokens(title)
    norm_title = _normalize_corpus_text(title)
    norm_specs = _normalize_corpus_text(json.dumps(tech_specs, ensure_ascii=False))

    # 1. Almacenamiento objetivo (storage_gb)
    storage_gb: Optional[int] = fp_dict.get("storage_gb")
    if storage_gb is None:
        for num_s, unit_s in re.findall(r"\b(\d{1,4})(gb|tb)\b", f"{norm_title} {norm_specs}"):
            val = int(num_s) * (1024 if unit_s == "tb" else 1)
            if val >= 64 and val in VALID_STORAGE_GB:
                storage_gb = val
                break

    # 2. Memoria RAM objetivo (ram_gb) - solo obligatoria si aparece explícitamente en el título canónico
    ram_gb: Optional[int] = fp_dict.get("ram_gb")
    if ram_gb is None:
        for num_s, unit_s in re.findall(r"\b(\d{1,2})(gb)\b", norm_title):
            val = int(num_s)
            if val < 64 and val in VALID_RAM_GB:
                ram_gb = val
                break

    # 3. Pulgadas de pantalla (screen_inches)
    screen_inches: Optional[float] = (
        float(fp_dict["screen_inches"]) if fp_dict.get("screen_inches") is not None else None
    )
    if screen_inches is None:
        inch_m = re.search(
            r"\b(\d{1,2}(?:\.\d)?)\s*(?:\"|''|pulgadas|pulg|inch)\b",
            title,
            flags=re.IGNORECASE,
        )
        if inch_m:
            screen_inches = float(inch_m.group(1))
        else:
            for sz in TV_SCREEN_INCHES:
                if _has_word(str(sz), norm_title):
                    screen_inches = float(sz)
                    break

    is_tv = (
        category.lower() in {"tvs", "televisores", "tv"}
        or (screen_inches is not None and int(screen_inches) in TV_SCREEN_INCHES)
        or _has_word("oled", norm_title)
        or _has_word("qled", norm_title)
    )
    is_tablet_or_ipad = (
        category.lower() in {"tablets", "tablet"}
        or _has_word("ipad", norm_title)
        or _has_word("tab", norm_title)
        or _has_word("tablet", norm_title)
    )

    # 4. Conectividad objetivo
    requires_wifi_only_tablet = False
    requires_5g = False
    if is_tablet_or_ipad:
        has_cellular_in_target = any(
            _has_word(w, norm_title) for w in ("5g", "cellular", "lte", "4g")
        )
        if not has_cellular_in_target:
            requires_wifi_only_tablet = True
        else:
            requires_5g = _has_word("5g", norm_title)
    else:
        requires_5g = bool(fp_dict.get("network") == "5g" or _has_word("5g", norm_title))

    # 5. Tokens de línea, modelo y chip (excluyendo colores, marketing, capacidades y pulgadas)
    if fp_dict.get("family_tokens"):
        model_tokens = [str(t).lower() for t in fp_dict["family_tokens"]]
    else:
        excluded = (
            set(FORBIDDEN_QUERY_COLORS)
            | set(FORBIDDEN_QUERY_MARKETING_WORDS)
            | {"apple", "samsung", "xiaomi"}
        )
        if storage_gb:
            excluded.add(f"{storage_gb}gb")
            excluded.add(str(storage_gb))
        if ram_gb:
            excluded.add(f"{ram_gb}gb")
            excluded.add(str(ram_gb))
        if screen_inches is not None:
            s_int = str(int(screen_inches))
            s_flt = f"{screen_inches:.1f}".rstrip("0").rstrip(".")
            excluded.add(s_int)
            excluded.add(s_flt)

        model_tokens = []
        for w in re.findall(r"\b[a-z0-9]+\b", norm_title):
            if w in excluded:
                continue
            if w not in model_tokens:
                model_tokens.append(w)

    # Marca requerida
    brand_low = str(fp_dict.get("brand") or brand).lower().strip()
    if not brand_low:
        for w in re.findall(r"\b[a-z0-9]+\b", norm_title):
            if w in SUBBRAND_LINE_TO_PARENT_BRAND:
                brand_low = SUBBRAND_LINE_TO_PARENT_BRAND[w]
                break
            if w in {
                "apple", "samsung", "xiaomi", "lg", "asus", "lenovo", "hp",
                "sony", "honor", "motorola", "epson", "canon", "brother", "jvc", "hisense", "tcl"
            }:
                brand_low = w
                break

    # Si brand_low ya fue detectado, no exigir la marca padre explícitamente como model_token cuando hay línea/código
    if brand_low and brand_low in model_tokens and len(model_tokens) > 1:
        model_tokens = [t for t in model_tokens if t != brand_low]

    # Asegurar que cualquier tier estricto o arquitectura de CPU/GPU presente en el título objetivo
    # (ej. pro, ultra, plus, air, ryzen, i5, i7, snapdragon, m5, rtx, 3050, 4050, 5050) esté en model_tokens
    target_norm_words = set(re.findall(r"\b[a-z0-9]+\b", norm_title))
    hardware_key_tokens = (
        set(STRICT_SUBMODEL_TIERS)
        | {"ryzen", "intel", "i3", "i5", "i7", "i9", "snapdragon", "m1", "m2", "m3", "m4", "m5", "rtx", "3050", "4050", "4060", "5050"}
    )
    for hw_tok in hardware_key_tokens:
        if hw_tok in target_norm_words and hw_tok not in model_tokens:
            model_tokens.append(hw_tok)

    forbidden_tokens = [str(t).lower() for t in (fp_dict.get("forbidden_tokens") or [])]
    if "ryzen" in target_norm_words or "amd" in target_norm_words:
        for intel_tok in ("intel", "i3", "i5", "i7", "i9", "3i", "5i"):
            if intel_tok not in forbidden_tokens:
                forbidden_tokens.append(intel_tok)
    elif "intel" in target_norm_words or any(t in target_norm_words for t in ("i3", "i5", "i7", "i9")):
        for amd_tok in ("ryzen", "amd"):
            if amd_tok not in forbidden_tokens:
                forbidden_tokens.append(amd_tok)

    return {
        "title": title,
        "brand": brand_low,
        "model_tokens": model_tokens,
        "storage_gb": storage_gb,
        "ram_gb": ram_gb,
        "screen_inches": screen_inches,
        "is_tv": is_tv,
        "is_tablet_or_ipad": is_tablet_or_ipad,
        "requires_wifi_only_tablet": requires_wifi_only_tablet,
        "requires_5g": requires_5g,
        "forbidden_tokens": forbidden_tokens,
    }


def extract_search_candidate_links(
    html: str,
    search_url: str,
    broad_model_query: str,
    limit: int = 5,
) -> List[str]:
    """
    Extrae de la grilla principal de resultados de búsqueda (.search.results / .products.wrapper,
    #__NEXT_DATA__ props.pageProps.results o findabilityProps.data.products) los links de los primeros `limit` (5)
    productos cuyo título tenga coincidencia parcial con `broad_model_query` y no sean accesorios.
    """
    from urllib.parse import urljoin
    from bs4 import BeautifulSoup
    from app.collectors.url_utils import is_marketplace_url

    if not html:
        return []

    soup = BeautifulSoup(html, "lxml")
    raw_query_tokens = [
        t
        for t in re.findall(r"\b[a-z0-9]+\b", _normalize_corpus_text(broad_model_query))
        if len(t) >= 2 and t not in DEFAULT_NEUTRAL_TOKENS
    ]
    parent_brands_to_skip = {
        SUBBRAND_LINE_TO_PARENT_BRAND[t]
        for t in raw_query_tokens
        if t in SUBBRAND_LINE_TO_PARENT_BRAND
    }
    query_tokens = [
        t for t in raw_query_tokens if t not in parent_brands_to_skip
    ] or raw_query_tokens
    links: List[str] = []

    # Eliminar banners, nav, sidebars y carruseles promocionales antes de leer tarjetas HTML
    clean_soup = BeautifulSoup(str(soup), "lxml")
    for noise in clean_soup.select(
        "header, nav, aside, footer, .block.upsell, .block.related, .block.crosssell, "
        "[data-content-type='products'], .widget, .block-products-list, "
        ".owl-carousel, .slick-slider, .swiper, [class*='carousel'], [class*='banner']"
    ):
        noise.decompose()

    has_page_layout = bool(clean_soup.select_one("main, #maincontent, .column.main, .page-wrapper, .columns"))
    if has_page_layout:
        grid_scopes = clean_soup.select(
            "main .search.results, #maincontent .search.results, .column.main .search.results, "
            ".search.results, main#maincontent .column.main > .products.wrapper, "
            "main .column.main > .products.wrapper, #maincontent .column.main > .products.wrapper, "
            ".column.main > .products.wrapper"
        )
    else:
        grid_scopes = [clean_soup]

    # 1. Grilla Magento 2 (Tiendas Efe, La Curacao, Hiraoka)
    for scope in grid_scopes:
        cards = scope.select("li.product-item") or scope.select(".product-item-info")
        for card in cards:
            anchors = card.select("a.product-item-link")
            best_title = ""
            best_href = ""
            for a in anchors:
                txt = a.get_text(" ", strip=True)
                if len(txt) > len(best_title):
                    best_title = txt
                    best_href = str(a.get("href") or "")
            if not best_title or not best_href:
                continue

            norm_t = _normalize_corpus_text(best_title)
            if any(_has_word(acc, norm_t) for acc in UNIVERSAL_ACCESSORY_KEYWORDS):
                continue

            if query_tokens and not all(_has_word(qt, norm_t) for qt in query_tokens):
                continue

            full_url = urljoin(search_url, best_href)
            det_store, clean_full = canonicalize_store_url(full_url)
            eff_url = clean_full or full_url
            if is_marketplace_url(det_store, eff_url):
                continue
            if eff_url not in links:
                links.append(eff_url)
            if len(links) >= limit:
                return links

    # 2. Resultados Next.js (Falabella, Tottus y Ripley findabilityProps)
    nd = soup.find("script", id="__NEXT_DATA__")
    if nd and nd.string:
        try:
            data = json.loads(nd.string)
            page_props = data.get("props", {}).get("pageProps", {})
            results = page_props.get("results") or []
            if isinstance(results, list) and results:
                det_search_store, _ = canonicalize_store_url(search_url)
                expected_seller_tok = "tottus" if det_search_store == "tottus" else "falabella"
                for item in results:
                    if not isinstance(item, dict):
                        continue
                    item_seller = str(item.get("sellerName") or item.get("sellerId") or "").strip().lower()
                    if item_seller and expected_seller_tok not in item_seller:
                        continue
                    item_title = str(item.get("displayName") or item.get("name") or "")
                    item_url = str(item.get("url") or "")
                    if not item_title or not item_url:
                        continue
                    norm_t = _normalize_corpus_text(item_title)
                    if any(_has_word(acc, norm_t) for acc in UNIVERSAL_ACCESSORY_KEYWORDS):
                        continue
                    if query_tokens and not all(_has_word(qt, norm_t) for qt in query_tokens):
                        continue
                    full_u = urljoin(search_url, item_url)
                    _, clean_u = canonicalize_store_url(full_u)
                    eff_u = clean_u or full_u
                    if eff_u not in links:
                        links.append(eff_u)
                    if len(links) >= limit:
                        return links

            ripley_prods = ((page_props.get("findabilityProps") or {}).get("data") or {}).get("products") or []
            if isinstance(ripley_prods, list) and ripley_prods:
                dom_url_by_sku: Dict[str, str] = {}
                for a in clean_soup.find_all("a", href=True):
                    href = str(a.get("href") or "").strip()
                    if not href or "/search" in href.lower():
                        continue
                    full_href = urljoin(search_url, href)
                    _, clean_href = canonicalize_store_url(full_href)
                    eff_href = clean_href or full_href
                    m_sku = re.search(r"-(\d{6,15}p?)$", eff_href.rstrip("/"), flags=re.IGNORECASE)
                    if m_sku:
                        tok_sku = m_sku.group(1).lower()
                        dom_url_by_sku.setdefault(tok_sku, eff_href)
                        dom_url_by_sku.setdefault(tok_sku.rstrip("p"), eff_href)

                for item in ripley_prods:
                    if not isinstance(item, dict):
                        continue
                    if item.get("isMarketplaceProduct") is True:
                        continue
                    part_id = str(item.get("parentProductID") or item.get("sku") or "").strip()
                    if part_id.upper().startswith("PMP"):
                        continue
                    seller_val = str(item.get("seller") or "").strip().lower()
                    if seller_val and ("marketplace" in seller_val or "ripley" not in seller_val):
                        continue
                    item_title = str(item.get("name") or item.get("displayName") or "").strip()
                    item_brand = str(item.get("brand") or "").strip()
                    full_title = (
                        f"{item_brand} {item_title}".strip()
                        if item_brand and item_brand.lower() not in item_title.lower()
                        else item_title
                    )
                    if not full_title:
                        continue
                    norm_t = _normalize_corpus_text(full_title)
                    if any(_has_word(acc, norm_t) for acc in UNIVERSAL_ACCESSORY_KEYWORDS):
                        continue
                    if query_tokens and not all(_has_word(qt, norm_t) for qt in query_tokens):
                        continue

                    raw_u = str(item.get("url") or "").strip()
                    if raw_u:
                        eff_u = canonicalize_store_url(urljoin(search_url, raw_u))[1] or urljoin(search_url, raw_u)
                    else:
                        tok_low = part_id.lower()
                        eff_u = dom_url_by_sku.get(tok_low) or dom_url_by_sku.get(tok_low.rstrip("p"))
                        if not eff_u and part_id:
                            slug = re.sub(r"[^a-z0-9]+", "-", item_title.lower()).strip("-") or "producto"
                            p_suffix = tok_low if tok_low.endswith("p") else f"{tok_low}p"
                            eff_u = f"https://simple.ripley.com.pe/{slug}-{p_suffix}"
                    if not eff_u or is_marketplace_url("ripley", eff_u):
                        continue
                    if eff_u not in links:
                        links.append(eff_u)
                    if len(links) >= limit:
                        return links
        except Exception:
            pass

    return links


def _get_commercial_screen_group(inches: float) -> Set[str]:
    s_clean = f"{inches:.1f}".rstrip("0").rstrip(".")
    for grp in COMMERCIAL_SCREEN_EQUIVALENTS:
        if s_clean in grp:
            return grp
    return {s_clean, str(int(round(inches)))}


def match_product_universal(target_product: Any, candidate_page_data: Any) -> bool:
    """
    Validador Universal sobre el Corpus Completo del Candidato:
    full_corpus = f"{candidate.title} {candidate.url} {json.dumps(candidate.tech_specs, ensure_ascii=False)} {candidate.description}".lower()
    Evalúa las 6 reglas universales de emparejamiento multi-tienda.
    """
    if not target_product or not candidate_page_data:
        return False

    profile = _extract_target_profile(target_product)

    if isinstance(candidate_page_data, dict):
        raw_cand_title = str(candidate_page_data.get("title") or "")
        cand_brand = str(candidate_page_data.get("brand") or "")
        cand_url = str(candidate_page_data.get("offer_url") or candidate_page_data.get("url") or "")
        cand_specs = candidate_page_data.get("tech_specs") or {}
        cand_desc = str(candidate_page_data.get("description") or "")
        cand_specs_text = strip_expandable_memory_clauses(str(candidate_page_data.get("specs_text") or ""))
    else:
        raw_cand_title = str(getattr(candidate_page_data, "title", "") or "")
        cand_brand = str(getattr(candidate_page_data, "brand", "") or "")
        cand_url = str(getattr(candidate_page_data, "offer_url", "") or getattr(candidate_page_data, "url", "") or "")
        cand_specs = getattr(candidate_page_data, "tech_specs", None) or {}
        cand_desc = str(getattr(candidate_page_data, "description", "") or "")
        cand_specs_text = strip_expandable_memory_clauses(str(getattr(candidate_page_data, "specs_text", "") or ""))

    if not isinstance(cand_specs, dict):
        cand_specs = {}

    if not cand_brand and isinstance(cand_specs, dict):
        cand_brand = str(cand_specs.get("Marca") or cand_specs.get("marca") or "")

    # Regla 2a: Concatenar siempre brand + title si la marca no está ya en el título
    if cand_brand and cand_brand.lower() not in raw_cand_title.lower():
        cand_title = f"{cand_brand} {raw_cand_title}".strip()
    else:
        cand_title = raw_cand_title

    bundle_pat = r"\s*(\+|\bcon\b|\bincluye\b)\s*(funda|case|folio|book\s*cover|cargador|audifonos?(?:\s+inalambricos?)?|mochila|mouse|cover|soundbar|maletin|teclado|lapiz|pen|stylus|combo|pack|tags?|regalo|hph|watch|buds)\b.*$"
    url_promo_pat = r"[\-\s]*(funda|case|folio|cargador|audifonos?(?:[\-\s]+inalambricos?)?|mochila|mouse|cover|soundbar|maletin|teclado|lapiz|pen|combo|pack|tags?|regalo|hph|watch|buds)(?:[\-\s]+\d+)?\s*$"
    filler_pat = r"\b(celular\s+libre|smartphone|disco\s+solido\s+de|unidad\s+de\s+estado\s+solido|liberado|dual\s+sim)\b"

    cand_title_cleaned = re.sub(bundle_pat, "", cand_title, flags=re.IGNORECASE).strip()
    cand_title_cleaned = re.sub(filler_pat, "", cand_title_cleaned, flags=re.IGNORECASE).strip()

    title_norm = normalize_product_signature("", cand_title_cleaned)
    url_cleaned = re.sub(url_promo_pat, "", cand_url, flags=re.IGNORECASE).strip()
    url_norm = _normalize_corpus_text(url_cleaned)
    url_norm = re.sub(url_promo_pat, "", url_norm, flags=re.IGNORECASE).strip()
    clean_cand_desc = strip_expandable_memory_clauses(cand_desc)
    specs_norm = normalize_product_signature(
        "",
        f"{json.dumps(cand_specs, ensure_ascii=False)} {cand_specs_text}".strip(),
    )
    desc_norm = _normalize_corpus_text(clean_cand_desc)
    full_corpus = normalize_product_signature(
        cand_brand,
        raw_cand_title,
        f"{url_cleaned} {json.dumps(cand_specs, ensure_ascii=False)} {cand_specs_text} {clean_cand_desc}",
    )

    clean_title_norm = title_norm
    clean_url_norm = url_norm

    if not title_norm and not url_norm:
        return False

    target_norm = _normalize_corpus_text(profile["title"])

    # --------------------------------------------------------------------------
    # REGLA 0: Bloqueo de Accesorios, Reacondicionados y Tokens Prohibidos (en title y url)
    # --------------------------------------------------------------------------
    if "open box" in clean_title_norm or "open box" in clean_url_norm:
        return False

    target_acc_check = clean_title_norm if clean_title_norm else clean_url_norm
    for acc_kw in UNIVERSAL_ACCESSORY_KEYWORDS:
        if _has_word(acc_kw, target_acc_check) and not _has_word(acc_kw, target_norm):
            return False

    for f_tok in profile["forbidden_tokens"]:
        f_norm = _normalize_corpus_text(f_tok)
        if _has_word(f_norm, clean_title_norm) or _has_word(f_norm, clean_url_norm):
            return False

    # --------------------------------------------------------------------------
    # REGLA 0.5: Guardrails Estrictos + Señal Exacta EAN / GTIN / MPN
    # --------------------------------------------------------------------------
    if isinstance(target_product, dict):
        t_specs_ref = target_product.get("tech_specs") or target_product.get("techSpecs") or {}
    elif not isinstance(target_product, str):
        t_specs_ref = getattr(target_product, "tech_specs", None) or {}
    else:
        t_specs_ref = {}
    target_codes = extract_product_codes(tech_specs=t_specs_ref, title=profile["title"])
    cand_codes = extract_product_codes(
        tech_specs=cand_specs,
        title=raw_cand_title,
        url=cand_url,
    )
    exact_code_matched = has_exact_code_match(target_codes, cand_codes)

    if not evaluate_strict_guardrails(
        canonical_title=profile["title"],
        scraped_title=raw_cand_title,
        scraped_url=cand_url,
        cand_specs=cand_specs,
        cand_description=cand_desc,
        target_specs=t_specs_ref,
        exact_code_matched=exact_code_matched,
        cand_specs_text=cand_specs_text or None,
    ):
        return False

    # --------------------------------------------------------------------------
    # REGLA 1: Ignorar Colores y Palabras de Marketing
    # (Los colores jamás descartan un candidato del mismo SKU técnico)
    # --------------------------------------------------------------------------

    # --------------------------------------------------------------------------
    # REGLA 2: Coincidencia Estricta de Línea y Código de Modelo / Chip
    # en title + tech_specs (o url si title está vacío), con Bloqueo de Sub-modelos Intrusos
    # --------------------------------------------------------------------------
    primary_title_or_url = clean_title_norm if clean_title_norm else clean_url_norm
    identity_zone = f"{primary_title_or_url} {specs_norm}".strip()
    primary_zone = f"{title_norm} {url_norm}".strip()

    # Verificar marca (o línea implícita: ipad/iphone/macbook -> apple, galaxy -> samsung, redmi -> xiaomi)
    brand_low = profile["brand"]
    if brand_low:
        brand_aliases = {brand_low}
        for sub_line, parent_b in SUBBRAND_LINE_TO_PARENT_BRAND.items():
            if parent_b == brand_low:
                brand_aliases.add(sub_line)
        if not any(_has_word(alias, full_corpus) for alias in brand_aliases):
            return False

    # Si hay coincidencia exacta de EAN/GTIN/MPN y pasó guardrails y marca, aceptar sin falsos rechazos de título
    if exact_code_matched:
        return True

    # Todos los tokens de línea/modelo/chip (ej. ['ipad', 'a16'], ['oled', 'c6'], ['redmi', 'note', '15', 'pro'])
    # deben estar presentes en title + tech_specs (o en la URL cuando es un Part Number como oled55b6psa)
    optional_subline_words = {"pixma", "ecotank", "uhd", "crystal", "vision", "tizen", "webos", "evo", "neo"}
    has_alnum_model = any(
        bool(re.search(r"[a-z]", t) and re.search(r"\d", t)) and _has_word(t, f"{identity_zone} {clean_url_norm}")
        for t in profile["model_tokens"]
    )
    for m_tok in profile["model_tokens"]:
        if m_tok in DEFAULT_NEUTRAL_TOKENS:
            continue
        if _has_word(m_tok, identity_zone):
            continue
        if not clean_title_norm and _has_word(m_tok, clean_url_norm):
            continue
        if (
            len(m_tok) >= 5
            and re.search(r"[a-z]", m_tok)
            and re.search(r"\d", m_tok)
            and _has_word(m_tok, clean_url_norm)
        ):
            continue
        if m_tok in optional_subline_words and has_alnum_model:
            continue
        if m_tok == "oled55b6psa" and _has_word("b6", identity_zone):
            continue
        return False

    # Bloqueo de Sub-modelos Intrusos:
    # Si el objetivo es "iPad" estándar (A16), rechazar "iPad Air", "iPad Pro", "iPad Mini".
    # Si el objetivo es "Pro" (sin "Max"), rechazar "Pro Max", "Lite", "FE", etc.
    target_model_set = set(profile["model_tokens"])
    for tier_tok in STRICT_SUBMODEL_TIERS:
        if tier_tok not in target_model_set:
            if _has_word(tier_tok, title_norm) or _has_word(tier_tok, url_norm):
                return False
        else:
            # Si el objetivo EXIGE el tier (ej. 'pro', 'plus', 'ultra', 'air', 'fe'), debe aparecer en title o url
            if not (_has_word(tier_tok, title_norm) or _has_word(tier_tok, url_norm)):
                return False

    # Si tanto title como url están presentes y url tiene un modelo explícito de otra serie, bloquear
    # (ej. title falsificado o inyectado pero URL dice 'redmi-a7' cuando se busca 'note 15')
    if title_norm and url_norm:
        if "note" in target_model_set and "redmi" in url_norm and not _has_word("note", url_norm):
            return False

    # --------------------------------------------------------------------------
    # REGLA 3: Validación de Almacenamiento (storage_gb) y RAM en el Corpus Completo
    # --------------------------------------------------------------------------
    extracted_spec_stors, extracted_spec_rams = extract_specs_storage_and_ram(
        cand_specs, cand_specs_text
    )
    req_storage = profile["storage_gb"]
    if req_storage is not None:
        req_stor_tokens = {"1024gb", "1tb"} if req_storage == 1024 else {f"{req_storage}gb"}
        all_valid_stor_tokens = {"64gb", "128gb", "256gb", "512gb", "1024gb", "1tb", "2tb"}

        # 3a. Verificar que en candidate.title, candidate.url o campos/texto de specs
        # NO aparezca explícitamente OTRA capacidad de almacenamiento distinta
        title_storages = {
            m for m in re.findall(r"\b(\d+(?:gb|tb))\b", title_norm) if m in all_valid_stor_tokens
        }
        url_storages = {
            m for m in re.findall(r"\b(\d+(?:gb|tb))\b", url_norm) if m in all_valid_stor_tokens
        }
        spec_storages = {
            s for s in extracted_spec_stors if s in all_valid_stor_tokens
        }

        if title_storages and not (title_storages & req_stor_tokens):
            return False
        if url_storages and not (url_storages & req_stor_tokens):
            return False
        if spec_storages and not (spec_storages & req_stor_tokens):
            return False

        # 3b. Verificar que la capacidad requerida aparezca en CUALQUIER parte del full_corpus
        # (title, url, tech_specs, specs_text o description)
        corpus_storages = {
            m for m in re.findall(r"\b(\d+(?:gb|tb))\b", full_corpus) if m in all_valid_stor_tokens
        } | spec_storages
        if not (corpus_storages & req_stor_tokens):
            return False

    # Validación de RAM si el producto objetivo la exige y el candidato declara otra RAM explícita
    req_ram = profile["ram_gb"]
    if req_ram is not None:
        req_ram_tok = f"{req_ram}gb"
        ram_tokens_set = {f"{r}gb" for r in VALID_RAM_GB if r < 64}
        title_rams = {m for m in re.findall(r"\b(\d+gb)\b", title_norm) if m in ram_tokens_set}
        url_rams = {m for m in re.findall(r"\b(\d+gb)\b", url_norm) if m in ram_tokens_set}
        if title_rams and req_ram_tok not in title_rams:
            return False
        if url_rams and req_ram_tok not in url_rams:
            return False
        if extracted_spec_rams and req_ram_tok not in extracted_spec_rams:
            return False

    # --------------------------------------------------------------------------
    # REGLA 4: Validación de Tamaño de Pantalla (screen_inches) en el Corpus Completo
    # con Exactitud en TVs y Tolerancia de Redondeo Comercial en Tablets/Laptops
    # --------------------------------------------------------------------------
    req_inches = profile["screen_inches"]
    if req_inches is not None:
        if profile["is_tv"]:
            req_tv_sz = str(int(round(req_inches)))
            # En TVs, bloquear cualquier otro tamaño de TV en title, url o specs de pantalla
            other_tv_sizes = TV_SCREEN_INCHES - {int(round(req_inches))}
            for other_sz in other_tv_sizes:
                if _has_word(str(other_sz), title_norm) or _has_word(str(other_sz), url_norm):
                    return False
            if not _has_word(req_tv_sz, full_corpus):
                return False
        else:
            # En Tablets y Laptops: equivalencia comercial (10.9" == 11", 13.3" == 13.6")
            allowed_sizes = _get_commercial_screen_group(req_inches)
            conflicting_sizes = CONFLICTING_TABLET_LAPTOP_SIZES - allowed_sizes

            # Bloquear si el título o la tabla de pantalla declara otro tamaño conflictivo (ej. 12.9" o 13" vs 11")
            screen_spec_text = _normalize_corpus_text(
                " ".join(
                    str(v)
                    for k, v in cand_specs.items()
                    if any(sk in k.lower() for sk in ("pantalla", "tamaño", "tamano", "diagonal", "pulgadas"))
                )
            )
            for bad_sz in conflicting_sizes:
                # En título o URL, verificar cuando va acompañado de contexto de pantalla o decimal
                if "." in bad_sz:
                    if _has_word(bad_sz, title_norm) or _has_word(bad_sz, screen_spec_text):
                        return False
                else:
                    # Evitar confundir '16' de 'A16' o '16GB' con 16 pulgadas
                    if re.search(rf"\b{re.escape(bad_sz)}\s*(?:pulgadas|pulg|inch)\b", f"{cand_title} {cand_desc}", flags=re.IGNORECASE):
                        return False
                    if _has_word(bad_sz, screen_spec_text):
                        return False

            # Verificar presencia de alguna medida equivalente en full_corpus solo cuando la familia
            # se comercializa en múltiples diagonales bajo el mismo nombre (ej. MacBook Air 13" vs 15", iPad Air/Pro 11" vs 13")
            ambiguous_screen_families = (
                ("macbook" in target_norm and ("air" in target_norm or "pro" in target_norm))
                or ("ipad" in target_norm and ("air" in target_norm or "pro" in target_norm))
            )
            has_screen_in_corpus = any(_has_word(sz, full_corpus) for sz in allowed_sizes)
            if ambiguous_screen_families and not has_screen_in_corpus:
                return False

    # --------------------------------------------------------------------------
    # REGLA 5: Validación de Conectividad (Wi-Fi vs Cellular/5G en Tablets; 5G vs 4G en Smartphones)
    # --------------------------------------------------------------------------
    if profile["requires_wifi_only_tablet"]:
        # Si la tablet objetivo es solo Wi-Fi, rechazar versiones Cellular / + 5G / LTE
        if any(_has_word(cell_tok, primary_zone) for cell_tok in ("cellular", "lte", "5g", "4g")):
            return False

    if profile["requires_5g"]:
        # '5g' puede omitirse en el título retail (token neutro), pero se rechaza si declara 4G o LTE sin 5G
        primary_net = f"{title_norm} {url_norm}"
        has_4g_or_lte = _has_word("4g", primary_net) or _has_word("lte", primary_net)
        if has_4g_or_lte and not _has_word("5g", full_corpus):
            return False

    return True


def filter_offers_by_price_sanity(offers: Sequence[Any]) -> List[Any]:
    """
    Regla 6: Filtro Estadístico de Cordura de Precio (0.10 <= price / median_price <= 1.65).
    Permite descuentos reales hasta 90% off y descarta anomalías extremas (< 10%) o sobreprecios
    (> 1.65x) respecto a la referencia de las tiendas verificadas.
    """
    if not offers:
        return []

    def _get_p(o: Any) -> float:
        if isinstance(o, dict):
            return float(o.get("price") or 0.0)
        return float(getattr(o, "price", 0.0) or 0.0)

    def _get_store(o: Any) -> str:
        if isinstance(o, dict):
            return str(o.get("store_id") or o.get("storeId") or o.get("store_name") or "unknown")
        return str(getattr(o, "store_id", None) or getattr(o, "store_name", None) or "unknown")

    valid = [o for o in offers if _get_p(o) > 0]
    if len(valid) <= 1:
        return list(valid)

    prices = [_get_p(o) for o in valid]
    reference_price = max(prices) if len(prices) == 2 else float(statistics.median(prices))

    min_allowed = reference_price * PRICE_OUTLIER_MIN_RATIO
    max_allowed = reference_price * 1.65

    filtered: List[Any] = []
    for off in valid:
        p = _get_p(off)
        s_id = _get_store(off)
        if (p + 1e-9) < min_allowed or p > max_allowed:
            logger.warning(
                f"[PRICE_OUTLIER_REJECTED] {s_id}: S/ {p} fuera de rango de cordura "
                f"[{PRICE_OUTLIER_MIN_RATIO:.2f}x={min_allowed:.2f}, 1.65x={max_allowed:.2f}] vs mediana S/ {reference_price:.2f}"
            )
            continue
        filtered.append(off)

    return filtered


class UniversalProductResolver:
    """
    Motor Universal de Búsqueda en Cascada, Resolución Multi-SKU y Validación sobre Corpus Completo
    para las 8 tiendas del retail peruano (falabella, tottus, ripley, efe, curacao, hiraoka, metro, wong).
    """

    def __init__(self, scrape_fn: Optional[Callable[..., Any]] = None):
        self._scrape_fn = scrape_fn

    async def resolve_store_offer(
        self,
        store_id: str,
        target_product: Dict[str, Any],
        direct_url: Optional[str] = None,
        enable_cascade_search: bool = True,
        scrape_fn: Optional[Callable[..., Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Resuelve la oferta de un producto en una tienda específica:
        1. Si existe direct_url verificada, la descarga y evalúa con match_product_universal.
        2. Si no existe direct_url (o falla) y enable_cascade_search=True:
           - Ejecuta specific_query ("{marca_o_linea} {modelo_y_chip} {almacenamiento_o_pulgadas}")
           - Si no devuelve candidato válido, ejecuta inmediatamente broad_model_query ("{marca_o_linea} {modelo_y_chip}")
             y evalúa las páginas/variantes de los primeros 5 productos devueltos.
        """
        from app.collectors.catalog_urls import STORES_INFO

        active_scraper = scrape_fn or self._scrape_fn
        if active_scraper is None:
            from app.collectors.orchestrator import orchestrator
            active_scraper = orchestrator.scrape_store_url

        canonical_title = str(target_product.get("title") or "")
        tech_specs = target_product.get("tech_specs") or {}

        # Paso 1: Intentar URL directa si está configurada
        if direct_url:
            _, clean_direct = canonicalize_store_url(direct_url)
            target_u = clean_direct or direct_url
            try:
                res = await active_scraper(
                    store_id=store_id,
                    url=target_u,
                    canonical_title=canonical_title,
                    tech_specs=tech_specs,
                    target_product=target_product,
                )
            except TypeError:
                res = await active_scraper(
                    store_id=store_id,
                    url=target_u,
                    canonical_title=canonical_title,
                    tech_specs=tech_specs,
                )
            if isinstance(res, dict) and res.get("price") and float(res["price"]) > 0:
                if match_product_universal(target_product, res):
                    _, clean_offer = canonicalize_store_url(res.get("offer_url") or target_u)
                    store_meta = STORES_INFO.get(store_id, {})
                    return {
                        "store_id": store_id,
                        "store_name": res.get("store_name") or store_meta.get("name", store_id.title()),
                        "title": res.get("title") or canonical_title,
                        "price": round(float(res["price"]), 2),
                        "original_price": res.get("original_price"),
                        "offer_url": clean_offer or target_u,
                        "image_url": res.get("image_url"),
                        "brand": res.get("brand"),
                        "tech_specs": res.get("tech_specs") or {},
                        "features": res.get("features") or [],
                        "description": res.get("description") or "",
                    }

        if not enable_cascade_search:
            return None

        # Paso 2: Búsqueda en cascada (specific_query -> broad_model_query -> clean_catalog_queries)
        queries = list(build_search_queries(canonical_title, tech_specs))
        for cq in build_clean_catalog_queries(target_product, tech_specs):
            if cq and cq.lower() not in {x.lower() for x in queries}:
                queries.append(cq)
        for query in queries:
            search_url = build_store_search_url(store_id, query)
            if not search_url:
                continue
            try:
                res = await active_scraper(
                    store_id=store_id,
                    url=search_url,
                    canonical_title=canonical_title,
                    tech_specs=tech_specs,
                    target_product=target_product,
                )
            except TypeError:
                res = await active_scraper(
                    store_id=store_id,
                    url=search_url,
                    canonical_title=canonical_title,
                    tech_specs=tech_specs,
                )

            if not isinstance(res, dict) or not res.get("price") or float(res["price"]) <= 0:
                continue

            raw_offer_url = str(res.get("offer_url") or "").strip()
            if not raw_offer_url or any(
                m in raw_offer_url
                for m in ("/catalogsearch/result", "/api/catalog_system/", "?q=", "?ft=", "?s=")
            ):
                continue

            _, clean_offer = canonicalize_store_url(raw_offer_url)
            res["offer_url"] = clean_offer or raw_offer_url

            if match_product_universal(target_product, res):
                store_meta = STORES_INFO.get(store_id, {})
                return {
                    "store_id": store_id,
                    "store_name": res.get("store_name") or store_meta.get("name", store_id.title()),
                    "title": res.get("title") or canonical_title,
                    "price": round(float(res["price"]), 2),
                    "original_price": res.get("original_price"),
                    "offer_url": res["offer_url"],
                    "image_url": res.get("image_url"),
                    "brand": res.get("brand"),
                    "tech_specs": res.get("tech_specs") or {},
                    "features": res.get("features") or [],
                    "description": res.get("description") or "",
                }

        return None

    async def resolve_product_across_8_stores(
        self,
        target_product: Dict[str, Any],
        stores_to_check: Optional[Sequence[str]] = None,
        enable_cascade_search: bool = False,
        scrape_fn: Optional[Callable[..., Any]] = None,
    ) -> List[Dict[str, Any]]:
        """
        Evalúa concurrentemente las tiendas configuradas o las 8 tiendas del retail peruano,
        validando cada candidato sobre su corpus completo (match_product_universal)
        y aplicando el filtro de cordura de precios (0.10 <= price / median <= 1.65).
        """
        direct_urls: Dict[str, str] = target_product.get("store_urls") or {}
        if stores_to_check is not None:
            stores = list(stores_to_check)
        elif enable_cascade_search:
            stores = list(ALL_8_PERU_STORES)
        else:
            stores = list(direct_urls.keys())

        tasks = [
            self.resolve_store_offer(
                store_id=s_id,
                target_product=target_product,
                direct_url=direct_urls.get(s_id),
                enable_cascade_search=enable_cascade_search,
                scrape_fn=scrape_fn,
            )
            for s_id in stores
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        matched_offers: List[Dict[str, Any]] = []
        for r in results:
            if isinstance(r, dict) and r.get("price"):
                matched_offers.append(r)

        clean_offers = filter_offers_by_price_sanity(matched_offers)
        clean_offers.sort(key=lambda x: x["price"])
        return clean_offers


universal_resolver = UniversalProductResolver()
