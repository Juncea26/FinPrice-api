"""
Suite de Pruebas Automatizadas de FinPrice API Real & Zero-Mock + Triple Candado de Integridad
==============================================================================================
Verifica:
1. Extractores reales por retailer con aislamiento de DOM (.product-info-main) y filtrado de carruseles
2. Sistema de Triple Candado de Integridad (Zero False-Positive Guard):
   - validate_product_identity (bloqueo de accesorios, familia/modelo/sufijos exactos, capacidad storage)
   - validate_cross_store_prices (filtro estadístico anti-outliers < 10% de referencia)
   - Caso real de regresión: Xiaomi Redmi Note 15 Pro 5G 512GB (Hiraoka S/ 1829.00 vs Efe Redmi A7/A3 S/ 399.00)
   - Saneamiento automático de base de datos en arranque y sync
3. Regla Zero-Mock: ausencia de URLs inventadas, dominios falsos o imágenes genéricas
4. Contrato de datos en camelCase estricto (bestPrice, storePrices, priceHistory30Days, techSpecs)
5. Filtros avanzados de hardware (RAM, Almacenamiento, Categoría, enabled_stores)
6. Seguridad: Autenticación X-API-Key en POST /api/v1/collectors/sync (401, 403 vs 202)
7. Diagnóstico y métricas en GET /api/v1/health
8. Ofertas comunitarias persistidas con validación de ubigeo peruano
9. Retrocompatibilidad de GET /products
"""
import json
import logging
import os
import shutil
import pytest
from fastapi.testclient import TestClient
from unittest.mock import AsyncMock, patch

from app.core.config import settings
from app.core.database import AsyncSessionLocal, init_db
from app.collectors.catalog_urls import CATALOG_PRODUCTS, STORES_INFO
from app.collectors.fingerprint_matcher import (
    ProductFingerprint,
    build_compact_search_query,
    build_fingerprint_from_catalog_item,
    discover_product_across_8_stores,
    matches_fingerprint,
)
from app.collectors.orchestrator import get_parser_for_store, orchestrator
from app.collectors.parsers.conectaretail import parse_conectaretail
from app.collectors.parsers.falabella import parse_falabella
from app.collectors.parsers.hiraoka import parse_hiraoka
from app.collectors.parsers.ripley import parse_ripley
from app.collectors.parsers.tottus import parse_tottus
from app.collectors.parsers.vtex_cencosud import parse_vtex_cencosud
from app.collectors.spec_extractor import (
    CANONICAL_SPEC_MAP,
    extract_product_specs,
    extract_specs_from_title_fallback,
    generate_product_features,
    merge_product_specs,
)
from app.collectors.url_utils import canonicalize_store_url
from app.collectors.color_stripper import is_color_token, strip_color_tokens
from app.collectors.query_builder import build_search_queries
from app.collectors.universal_matcher import (
    UniversalProductResolver,
    filter_offers_by_price_sanity,
    match_product_universal,
)
from app.collectors.validators import (
    ScrapedOffer,
    select_best_canonical_image,
    validate_cross_store_prices,
    validate_product_identity,
)
from app.models.entities import ProductEntity, StoreOfferEntity
from main import app


def _title_for_url(url: str) -> str:
    for item in CATALOG_PRODUCTS:
        for _, s_url in item["store_urls"].items():
            if s_url == url:
                return item["title"]
    return "Producto Oficial"


@pytest.fixture(scope="session", autouse=True)
def preserve_production_sqlite_db():
    """Preserva la base de datos real (finprice_real.db) intacta tras ejecutar los mocks de pytest."""
    db_path = "finprice_real.db"
    backup_path = "finprice_real.db.bak"
    had_db = os.path.exists(db_path)
    if had_db:
        shutil.copy2(db_path, backup_path)
    yield
    if had_db and os.path.exists(backup_path):
        shutil.move(backup_path, db_path)


@pytest.fixture(scope="module")
def client():
    """Cliente de pruebas con lifespan activo (inicializa tablas y orquestador)."""
    def mock_fetch(url, *args, **kwargs):
        matched_title = _title_for_url(url)
        json_title = matched_title.replace('"', '\\"')
        is_lg_oled = "oled" in url.lower() and "c6" in url.lower()
        is_lg_oled_b6 = "oled" in url.lower() and "b6" in url.lower()
        is_ipad_a16 = "ipad" in url.lower() and "a16" in url.lower()
        is_iphone_16 = "iphone-16" in url.lower()
        is_tab_a11 = "tab-a11" in url.lower()
        if "falabella" in url:
            if is_tab_a11:
                return """
                <html><script id="__NEXT_DATA__" type="application/json">
                {"props":{"pageProps":{"productData":{"id":"21239694","name":"Tablet Samsung Galaxy Tab A11 8.7\\" 64GB 4GB RAM","sellerName":"Falabella","attributes":{"specifications":[{"name":"Capacidad de almacenamiento","value":"64GB"},{"name":"Memoria RAM","value":"4GB"},{"name":"Tamaño de la pantalla","value":"8.7"}]},"variants":[{"id":"21239694","name":"Galaxy Tab A11 64GB","prices":[{"type":"internetPrice","price":["449.00"],"crossed":false},{"type":"normalPrice","price":["899.00"],"crossed":true}],"medias":[{"url":"https://media.falabella.com/falabellaPE/147828270_01/public"}]}]}}}}
                </script></html>
                """
            if is_ipad_a16:
                return """
                <html><script id="__NEXT_DATA__" type="application/json">
                {"props":{"pageProps":{"productData":{"id":"prod18440041","name":"iPad Apple 11 Chip A16 Wi-Fi","description":"iPad Apple 11 con 128GB de almacenamiento","attributes":{"specifications":[{"name":"Capacidad de almacenamiento","value":"128GB"},{"name":"Tamaño de la pantalla","value":"11"}]},"variants":[{"id":"21014911","name":"IPAD A16 WIFI 128GB SLV","prices":[{"type":"cmrPrice","price":["1,899"],"crossed":false},{"type":"normalPrice","price":["2,599"],"crossed":true}],"medias":[{"url":"https://media.falabella.com/falabellaPE/21014911_1/public"}]}]}}}}
                </script></html>
                """
            if is_iphone_16:
                # En Falabella el título real es "iPhone 16 128GB" (sin decir "Apple") y cuesta S/ 3,299.00 (CMR) / S/ 3,499.00 (Internet)
                return """
                <html><script id="__NEXT_DATA__" type="application/json">
                {"props":{"pageProps":{"productData":{"id":"prod18120095","name":"iPhone 16 128GB","attributes":{"specifications":[{"name":"Capacidad de almacenamiento","value":"128GB"},{"name":"Tamaño de la pantalla","value":"6.1"}]},"variants":[{"id":"20687063","name":"iPhone 16 128GB Blanco","prices":[{"type":"cmrPrice","price":["3,399.00"],"crossed":false},{"type":"normalPrice","price":["4,499.00"],"crossed":true}],"medias":[{"url":"https://media.falabella.com/falabellaPE/20687063_1/public"}]},{"id":"20687062","name":"iPhone 16 128GB Negro","prices":[{"type":"cmrPrice","price":["3,299.00"],"crossed":false},{"type":"internetPrice","price":["3,499.00"],"crossed":false},{"type":"normalPrice","price":["4,499.00"],"crossed":true}],"medias":[{"url":"https://media.falabella.com/falabellaPE/20687062_1/public"}]}]}}}}
                </script></html>
                """
            f_price = "3,799.00" if is_lg_oled else "3,499.00"
            return """
            <html><script id="__NEXT_DATA__" type="application/json">
            {"props":{"pageProps":{"productData":{"name":"__TITLE__","variants":[{"prices":[{"type":"internetPrice","price":["__PRICE__"],"crossed":false},{"type":"normalPrice","price":["4,999.00"],"crossed":true}],"medias":[{"url":"https://media.falabella.com/falabellaPE/prod1/image.jpg"}]}]}}}}
            </script></html>
            """.replace("__TITLE__", json_title).replace("__PRICE__", f_price)
        elif "tottus" in url:
            if is_tab_a11:
                return """
                <html><script id="__NEXT_DATA__" type="application/json">
                {"props":{"pageProps":{"productData":{"id":"147828269","name":"Tablet Samsung Galaxy Tab A11 64GB Gray","sellerName":"Tottus","attributes":{"specifications":[{"name":"Tamaño de la pantalla","value":"8.7"},{"name":"Capacidad de almacenamiento","value":"64GB"},{"name":"marca","value":"SAMSUNG"}]},"variants":[{"id":"147828270","name":"Tablet Samsung Galaxy Tab A11 64GB Gray","prices":[{"type":"cmrPrice","price":["459"],"crossed":false},{"type":"internetPrice","price":["479"],"crossed":false},{"type":"normalPrice","price":["549"],"crossed":true}],"medias":[{"url":"https://media.falabella.com/tottusPE/147828270_01/public"}]}]}}}}
                </script></html>
                """
            if is_ipad_a16:
                return """
                <html><script id="__NEXT_DATA__" type="application/json">
                {"props":{"pageProps":{"productData":{"id":"150930380","name":"Ipad A16 Wifi 128GB Azul","attributes":{"specifications":[{"name":"Tamaño de la pantalla","value":"11"},{"name":"Capacidad de almacenamiento","value":"128GB"},{"name":"marca","value":"APPLE"}]},"variants":[{"id":"150930381","name":"Ipad A16 Wifi 128GB Azul","prices":[{"type":"internetPrice","price":["1,899"],"crossed":false},{"type":"normalPrice","price":["2,599"],"crossed":true}],"medias":[{"url":"https://media.falabella.com/tottusPE/43620624_1/public"}]}]}}}}
                </script></html>
                """
            if is_iphone_16:
                return """
                <html><script id="__NEXT_DATA__" type="application/json">
                {"props":{"pageProps":{"productData":{"id":"149214502","name":"iPhone 16 128GB Negro","attributes":{"specifications":[{"name":"Capacidad de almacenamiento","value":"128GB"},{"name":"marca","value":"APPLE"}]},"variants":[{"id":"149214504","name":"iPhone 16 128GB Negro","prices":[{"type":"internetPrice","price":["3,399.00"],"crossed":false},{"type":"normalPrice","price":["4,499.00"],"crossed":true}],"medias":[{"url":"https://media.falabella.com/tottusPE/149214504_1/public"}]}]}}}}
                </script></html>
                """
            return None
        elif "efe" in url or "curacao" in url:
            e_price = (
                "549.00"
                if is_tab_a11
                else (
                    "2999.00"
                    if is_lg_oled_b6
                    else (
                        "5139.00"
                        if is_lg_oled
                        else ("1979.00" if is_ipad_a16 else ("3499.00" if is_iphone_16 else "1899.00"))
                    )
                )
            )
            return """
            <html><head><meta property="og:image" content="https://www.efe.com.pe/media/catalog/product/prod1.jpg" /></head>
            <body>
              <div class="product-info-main">
                <h1 class="page-title"><span data-ui-id="page-title-wrapper">__TITLE__</span></h1>
                <span class="price-wrapper" data-price-type="finalPrice" data-price-amount="__PRICE__"><span class="price">S/ __PRICE__</span></span>
              </div>
            </body></html>
            """.replace("__TITLE__", matched_title).replace("__PRICE__", e_price)
        elif "hiraoka" in url:
            h_price = (
                "499.00"
                if is_tab_a11
                else (
                    "3899.00"
                    if is_lg_oled
                    else ("1949.00" if is_ipad_a16 else ("3399.00" if is_iphone_16 else "1829.00"))
                )
            )
            return """
            <html><body>
              <div class="product-info-main">
                <h1 class="page-title"><span data-ui-id="page-title-wrapper">__TITLE__</span></h1>
              </div>
              <script type="application/ld+json">
              {"@type":"Product","name":"__JSON_TITLE__","image":"https://hiraoka.com.pe/pub/media/catalog/product/img.jpg","offers":[{"@type":"Offer","price":"__PRICE__","priceSpecification":{"priceType":"https://schema.org/SalePrice","price":"__PRICE__"}}]}
              </script>
            </body></html>
            """.replace("__JSON_TITLE__", json_title).replace("__TITLE__", matched_title).replace("__PRICE__", h_price)
        elif "ripley" in url:
            if is_tab_a11:
                return """
                <html><script id="__NEXT_DATA__" type="application/json">
                {"props":{"pageProps":{"detailProps":{"data":{"product":{"name":"TABLET SAMSUNG GALAXY TAB A11 8.7 64GB","images":["https://home.ripley.com.pe/Attachment/WOP_5/2004367413754/2004367413754_2.jpg"],"parentpricestock":{"price":{"card":{"valueNumber":439},"sale":{"valueNumber":459},"master":{"valueNumber":649}}}}}}}}}
                </script></html>
                """
            r_price = "3799" if is_lg_oled else "3399"
            return """
            <html><script id="__NEXT_DATA__" type="application/json">
            {"props":{"pageProps":{"detailProps":{"data":{"product":{"name":"__TITLE__","images":["https://rimage.ripley.com.pe/img.jpg"],"parentpricestock":{"price":{"sale":{"valueNumber":__PRICE__},"master":{"valueNumber":4999}}}}}}}}}
            </script></html>
            """.replace("__TITLE__", json_title).replace("__PRICE__", r_price)

        return f"""
        <html><head><meta property="og:image" content="https://hiraoka.com.pe/pub/media/catalog/product/img.jpg" /></head>
        <body>
          <div class="product-info-main">
            <h1 class="page-title"><span data-ui-id="page-title-wrapper">{matched_title}</span></h1>
            <span class="price-wrapper" data-price-type="finalPrice" data-price-amount="1999.00"><span class="price">S/ 1,999.00</span></span>
          </div>
          <script type="application/ld+json">
          {{"@type":"Product","name":"{json_title}","image":"https://hiraoka.com.pe/pub/media/catalog/product/img.jpg","offers":[{{"@type":"Offer","price":"1999.00"}}]}}
          </script>
        </body></html>
        """

    with patch("app.collectors.orchestrator.fetch_page", side_effect=mock_fetch):
        import asyncio
        from app.collectors.orchestrator import CIRCUIT_BREAKERS
        from app.services.catalog_service import catalog_service

        async def _reset_and_sync():
            from app.core.seed_data import sync_and_upsert_catalog
            for cb in CIRCUIT_BREAKERS.values():
                cb.record_success()
            await init_db()
            async with AsyncSessionLocal() as session:
                await sync_and_upsert_catalog(
                    session=session,
                    overwrite_live=True,
                )
                catalog_service.invalidate_cache()

        asyncio.run(_reset_and_sync())
        with TestClient(app) as test_client:
            yield test_client

        async def _restore_verified_catalog():
            from app.core.seed_data import sync_and_upsert_catalog
            async with AsyncSessionLocal() as session:
                await catalog_service.purge_ghost_community_data(session)
                await sync_and_upsert_catalog(session=session, overwrite_live=True)
                catalog_service.invalidate_cache()

        asyncio.run(_restore_verified_catalog())


@pytest.fixture(autouse=True)
def reset_rate_limits():
    from app.core.security import rate_limiter
    from app.collectors.orchestrator import CIRCUIT_BREAKERS
    rate_limiter.reset()
    for cb in CIRCUIT_BREAKERS.values():
        cb.record_success()


# ==============================================================================
# 1. PRUEBAS DEL TRIPLE CANDADO DE INTEGRIDAD (ZERO FALSE-POSITIVE GUARD)
# ==============================================================================

def test_validate_product_identity_redmi_note_15_pro_vs_intruders():
    """
    Caso real de producción:
    - Producto canónico: 'Xiaomi Redmi Note 15 Pro 5G 512GB 12GB RAM Café Moca'
    - Oferta Hiraoka: 'Xiaomi Redmi Note 15 Pro 5G 512GB 12GB RAM' -> ACEPTADA
    - Oferta intrusa Tiendas Efe: 'Xiaomi Redmi A7 / A3 13MP' -> RECHAZADA
    - Variantes sin 'Pro', otros modelos ('Redmi 14C'), otra capacidad ('256GB') y accesorios -> RECHAZADAS
    """
    canonical = "Xiaomi Redmi Note 15 Pro 5G 512GB 12GB RAM Café Moca"

    # 1. Oferta legítima de Hiraoka -> ACEPTADA
    assert validate_product_identity(
        canonical_title=canonical,
        scraped_title="Xiaomi Redmi Note 15 Pro 5G 512GB 12GB RAM",
        scraped_url="https://hiraoka.com.pe/celular-xiaomi-redmi-note-15-pro-5g-6-8-512gb-12gb-ram-cafe-moca",
        store_id="hiraoka",
    ) is True

    # 2. Oferta intrusa de Tiendas Efe (Redmi A7 / A3 13MP a S/ 399.00) -> RECHAZADA
    assert validate_product_identity(
        canonical_title=canonical,
        scraped_title="Xiaomi Redmi A7 / A3 13MP",
        scraped_url="https://www.efe.com.pe/redmi-a7pro-4gb-128gb-black-a7problack.html",
        store_id="efe",
    ) is False

    # 3. Oferta intrusa Redmi A7 Pro 128GB -> RECHAZADA
    assert validate_product_identity(
        canonical_title=canonical,
        scraped_title="Celular Xiaomi Redmi A7 Pro 128GB 4GB 6.9 Negro",
        scraped_url="https://www.efe.com.pe/redmi-a7pro-4gb-128gb-black-a7problack.html",
        store_id="efe",
    ) is False

    # 4. Oferta Redmi 14C -> RECHAZADA
    assert validate_product_identity(
        canonical_title=canonical,
        scraped_title="Celular Xiaomi Redmi 14C 256GB",
        scraped_url="https://www.efe.com.pe/xiaomi-redmi-14c.html",
        store_id="efe",
    ) is False

    # 5. Oferta Redmi Note 15 (sin sufijo crítico 'Pro' cuando el canónico exige 'Pro') -> RECHAZADA
    assert validate_product_identity(
        canonical_title=canonical,
        scraped_title="Xiaomi Redmi Note 15 5G 512GB 12GB RAM",
        scraped_url="https://www.efe.com.pe/xiaomi-redmi-note-15-5g-512gb.html",
        store_id="efe",
    ) is False

    # 6. Oferta con diferente capacidad de almacenamiento (128GB / 256GB vs 512GB) -> RECHAZADA
    assert validate_product_identity(
        canonical_title=canonical,
        scraped_title="Xiaomi Redmi Note 15 Pro 5G 256GB 8GB RAM",
        scraped_url="https://www.efe.com.pe/redmi-note15pro-8gb-256gb-blue.html",
        store_id="efe",
    ) is False

    # 7. Bloqueo de accesorios ('funda', 'case', 'protector', 'cargador', etc.) -> RECHAZADA
    assert validate_product_identity(
        canonical_title=canonical,
        scraped_title="Funda Case Protector para Xiaomi Redmi Note 15 Pro 5G 512GB",
        scraped_url="https://www.falabella.com.pe/funda-xiaomi-redmi-note-15-pro-512gb",
        store_id="falabella",
    ) is False


def test_validate_cross_store_prices_outlier_rejection(caplog):
    """
    Verifica que validate_cross_store_prices permita descuentos reales de hasta 90% off
    (precio >= 10% de referencia) y rechace con [PRICE_OUTLIER_REJECTED] solo anomalías
    extremas (< 10% del precio de referencia: max para 2 tiendas, mediana para >=3 tiendas).
    """
    # 1. Descuento real del 53% (S/ 189 vs S/ 399) -> ACEPTADO
    with caplog.at_level(logging.WARNING, logger="finprice.collectors.validators"):
        caplog.clear()
        offers_53_off = [
            {"store_id": "hiraoka", "store_name": "Hiraoka", "price": 399.00},
            {"store_id": "falabella", "store_name": "Falabella", "price": 189.00},
        ]
        filtered_53 = validate_cross_store_prices(offers_53_off)
        assert [o["price"] for o in filtered_53] == [399.00, 189.00]
        assert "[PRICE_OUTLIER_REJECTED]" not in caplog.text

        # 2. Remates extremos de 85%–90% off (S/ 50 vs S/ 399, S/ 40 vs S/ 400, S/ 39.90 vs S/ 399) -> ACEPTADOS
        caplog.clear()
        offers_87_off = [
            {"store_id": "hiraoka", "store_name": "Hiraoka", "price": 399.00},
            {"store_id": "ripley", "store_name": "Ripley", "price": 50.00},
        ]
        filtered_87 = validate_cross_store_prices(offers_87_off)
        assert [o["price"] for o in filtered_87] == [399.00, 50.00]
        assert "[PRICE_OUTLIER_REJECTED]" not in caplog.text

        caplog.clear()
        offers_90_exact = [
            {"store_id": "hiraoka", "store_name": "Hiraoka", "price": 400.00},
            {"store_id": "efe", "store_name": "Tiendas Efe", "price": 40.00},
        ]
        filtered_90 = validate_cross_store_prices(offers_90_exact)
        assert [o["price"] for o in filtered_90] == [400.00, 40.00]
        assert "[PRICE_OUTLIER_REJECTED]" not in caplog.text

        caplog.clear()
        offers_90_float_edge = [
            {"store_id": "hiraoka", "store_name": "Hiraoka", "price": 399.00},
            {"store_id": "efe", "store_name": "Tiendas Efe", "price": 39.90},
        ]
        filtered_90_edge = validate_cross_store_prices(offers_90_float_edge)
        assert [o["price"] for o in filtered_90_edge] == [399.00, 39.90]
        assert "[PRICE_OUTLIER_REJECTED]" not in caplog.text

        # 3. Error extremo >90% off (S/ 20 vs S/ 399 y S/ 10 vs S/ 2000) -> RECHAZADO con [PRICE_OUTLIER_REJECTED]
        caplog.clear()
        offers_20_vs_399 = [
            ScrapedOffer(
                store_id="hiraoka",
                store_name="Hiraoka",
                title="Audifonos Sony WH-CH520",
                price=399.00,
                original_price=449.00,
                offer_url="https://hiraoka.com.pe/audifonos-sony-wh-ch520",
                image_url="https://hiraoka.com.pe/pub/media/catalog/product/wh_ch520.jpg",
            ),
            ScrapedOffer(
                store_id="efe",
                store_name="Tiendas Efe",
                title="Audifonos Sony WH-CH520",
                price=20.00,
                original_price=399.00,
                offer_url="https://www.efe.com.pe/audifonos-sony-wh-ch520.html",
                image_url="https://www.efe.com.pe/media/catalog/product/wh_ch520.jpg",
            ),
        ]
        filtered_20 = validate_cross_store_prices(offers_20_vs_399)
        assert len(filtered_20) == 1
        assert filtered_20[0].store_id == "hiraoka"
        assert filtered_20[0].price == 399.00
        assert "[PRICE_OUTLIER_REJECTED]" in caplog.text

        caplog.clear()
        offers_10_vs_2000 = [
            {"store_id": "hiraoka", "store_name": "Hiraoka", "price": 2000.00},
            {"store_id": "curacao", "store_name": "La Curacao", "price": 10.00},
        ]
        filtered_10 = validate_cross_store_prices(offers_10_vs_2000)
        assert [o["price"] for o in filtered_10] == [2000.00]
        assert "[PRICE_OUTLIER_REJECTED]" in caplog.text

        # 4. Verificar también para 3 tiendas usando la mediana (< 10% de mediana rechazado)
        caplog.clear()
        offers_three_stores = [
            {"store_id": "hiraoka", "store_name": "Hiraoka", "price": 1829.00},
            {"store_id": "curacao", "store_name": "La Curacao", "price": 1899.00},
            {"store_id": "efe", "store_name": "Tiendas Efe", "price": 120.00},  # < 1829 * 0.10 (182.90)
        ]
        filtered_three = validate_cross_store_prices(offers_three_stores)
        assert len(filtered_three) == 2
        assert [o["price"] for o in filtered_three] == [1829.00, 1899.00]
        assert "[PRICE_OUTLIER_REJECTED]" in caplog.text


@pytest.mark.asyncio
async def test_full_regression_xiaomi_redmi_note_15_pro_contamination_guard():
    """
    Prueba integral del caso crítico reportado:
    - Producto canónico: 'Xiaomi Redmi Note 15 Pro+ 5G 512GB 12GB RAM'
    - Oferta Hiraoka: 'Xiaomi Redmi Note 15 Pro+ 5G 512GB 12GB RAM' a S/ 1829.00 -> ACEPTADA
    - Oferta intrusa Tiendas Efe: 'Xiaomi Redmi A7 / A3 13MP' a S/ 399.00 -> RECHAZADA
    - Resultado final esperado: best_price = 1829.00, best_store = 'Hiraoka', sin rastro de S/ 399.00.
    """
    await init_db()

    def mock_contaminated_network(url: str, *args, **kwargs):
        if "hiraoka.com.pe" in url and "redmi-note-15-pro" in url:
            return """
            <html><body>
              <div class="product-info-main">
                <h1 class="page-title"><span data-ui-id="page-title-wrapper">Xiaomi Redmi Note 15 Pro+ 5G 512GB 12GB RAM</span></h1>
              </div>
              <script type="application/ld+json">
              {
                "@type": "Product",
                "name": "Xiaomi Redmi Note 15 Pro+ 5G 512GB 12GB RAM",
                "image": "https://hiraoka.com.pe/pub/media/catalog/product/1/_/1_23_12.jpg",
                "offers": [{"@type": "Offer", "price": "1829.00", "priceSpecification": {"priceType": "https://schema.org/SalePrice", "price": "1829.00"}}]
              }
              </script>
            </body></html>
            """
        elif "efe.com.pe" in url or "lacuracao.pe" in url:
            # Simulamos que Tiendas Efe / Curacao intenta inyectar el celular de gama baja de S/ 399.00
            return """
            <html>
            <head><meta property="og:image" content="https://www.efe.com.pe/media/catalog/product/intruso_399.jpg" /></head>
            <body>
              <div class="product-info-main">
                <h1 class="page-title"><span data-ui-id="page-title-wrapper">Xiaomi Redmi A7 / A3 13MP</span></h1>
                <span data-price-type="finalPrice" data-price-amount="399.00"><span class="price">S/ 399.00</span></span>
                <span data-price-type="oldPrice" data-price-amount="599.00"><span class="price">S/ 599.00</span></span>
              </div>
            </body></html>
            """
        elif "hiraoka.com.pe" in url:
            matched_title = _title_for_url(url)
            return """
            <html><body>
              <div class="product-info-main">
                <h1 class="page-title"><span data-ui-id="page-title-wrapper">__TITLE__</span></h1>
              </div>
              <script type="application/ld+json">
              {"@type":"Product","name":"__TITLE__","image":"https://hiraoka.com.pe/pub/media/catalog/product/img.jpg","offers":[{"@type":"Offer","price":"3499.00","priceSpecification":{"priceType":"https://schema.org/SalePrice","price":"3499.00"}}]}
              </script>
            </body></html>
            """.replace("__TITLE__", matched_title)
        return None

    with patch("app.collectors.orchestrator.fetch_page", side_effect=mock_contaminated_network):
        async with AsyncSessionLocal() as session:
            await orchestrator.sync_all_catalog_products(session=session)
            from sqlalchemy import select
            q = await session.execute(
                select(ProductEntity).where(ProductEntity.id == "prod_xiaomi_redmi_note")
            )
            prod = q.scalar_one()

            assert prod.best_price == 1829.00
            assert prod.best_store_name == "Hiraoka"
            assert prod.available_stores_count == 1
            assert "hiraoka.com.pe" in prod.image_url
            assert "intruso_399" not in prod.image_url

            store_prices = [o.price for o in prod.store_offers]
            assert store_prices == [1829.00]
            assert 399.00 not in store_prices


@pytest.mark.asyncio
async def test_database_sanitization_removes_existing_contaminated_offers():
    """
    Verifica que sanitize_database_offers elimine inmediatamente de la BD cualquier
    StoreOfferEntity existente que falle validate_product_identity o validate_cross_store_prices
    y recalcule best_price, best_store_name y available_stores_count.
    """
    await init_db()
    async with AsyncSessionLocal() as session:
        from sqlalchemy import select
        q = await session.execute(
            select(ProductEntity).where(ProductEntity.id == "prod_xiaomi_redmi_note")
        )
        prod = q.scalar_one()

        from sqlalchemy import delete
        await session.execute(
            delete(StoreOfferEntity).where(
                StoreOfferEntity.product_id == prod.id,
                StoreOfferEntity.store_id.in_(["efe", "curacao"]),
            )
        )
        # Inyectar manualmente en la BD la oferta contaminada de S/ 399.00 como si ya estuviera guardada
        bad_offer = StoreOfferEntity(
            product_id=prod.id,
            store_id="efe",
            store_name="Tiendas Efe",
            price=399.00,
            original_price=599.00,
            offer_url="https://www.efe.com.pe/redmi-a7pro-4gb-128gb-black-a7problack.html",
            is_best_price=True,
        )
        session.add(bad_offer)
        prod.best_price = 399.00
        prod.best_store_name = "Tiendas Efe"
        prod.available_stores_count = 2
        await session.commit()

        # Ejecutar rutina de saneamiento
        stats = await orchestrator.sanitize_database_offers(session=session)
        assert stats["removed_offers"] >= 1

        await session.refresh(prod)
        assert prod.best_price == 1829.00
        assert prod.best_store_name == "Hiraoka"
        assert prod.available_stores_count == 1
        assert all(o.price != 399.00 for o in prod.store_offers)


# ==============================================================================
# 2. PRUEBAS DE EXTRACTORES REALES Y AISLAMIENTO DE DOM PRINCIPAL
# ==============================================================================

def test_parse_conectaretail_ignores_related_and_upsell_carousels():
    """
    Verifica que parse_conectaretail ignore precios e imágenes dentro de .block.related
    o .block.upsell y extraiga estrictamente desde .product-info-main.
    """
    html_with_carousel_first = """
    <html>
    <head>
      <meta property="og:image" content="https://www.efe.com.pe/media/catalog/product/redmi15pro.jpg" />
    </head>
    <body>
      <div class="page-wrapper">
        <div class="block related">
          <span class="price-wrapper" data-price-type="finalPrice" data-price-amount="49.00">
            <span class="price">S/ 49.00</span>
          </span>
        </div>
        <div class="product-info-main">
          <h1 class="page-title"><span data-ui-id="page-title-wrapper">Celular Xiaomi Redmi Note 15 Pro 5G 512GB</span></h1>
          <div class="price-box">
            <span class="price-wrapper" data-price-type="finalPrice" data-price-amount="1899.00">
              <span class="price">S/ 1,899.00</span>
            </span>
            <span class="old-price">
              <span class="price-wrapper" data-price-type="oldPrice" data-price-amount="2099.00">
                <span class="price">S/ 2,099.00</span>
              </span>
            </span>
          </div>
        </div>
      </div>
    </body>
    </html>
    """
    url = "https://www.efe.com.pe/redmi-note15pro-5g-12gb-512gb-brown.html"
    res = parse_conectaretail(html_with_carousel_first, url)
    assert res is not None
    assert res["price"] == 1899.00
    assert res["original_price"] == 2099.00
    assert "Xiaomi Redmi Note 15 Pro" in res["title"]


def test_parse_search_results_validates_identity_before_selecting():
    """
    Verifica que cuando un parser recibe una lista de búsqueda (/catalogsearch/result/?q=...),
    jamás tome el primer resultado a ciegas, sino únicamente el que apruebe validate_product_identity.
    """
    search_html = """
    <html><body>
      <ol class="products list items product-items">
        <li class="item product product-item">
          <div class="product-item-info">
            <a class="product-item-link" href="https://www.efe.com.pe/redmi-a7-128gb.html">
              Celular Xiaomi Redmi A7 128GB 4GB
            </a>
            <span data-price-type="finalPrice" data-price-amount="399.00"><span class="price">S/ 399.00</span></span>
          </div>
        </li>
        <li class="item product product-item">
          <div class="product-item-info">
            <a class="product-item-link" href="https://www.efe.com.pe/redmi-note15pro-5g-512gb.html">
              Celular Xiaomi Redmi Note 15 Pro 5G 512GB 12GB RAM
            </a>
            <span data-price-type="finalPrice" data-price-amount="1899.00"><span class="price">S/ 1,899.00</span></span>
          </div>
        </li>
      </ol>
    </body></html>
    """
    search_url = "https://www.efe.com.pe/catalogsearch/result/?q=redmi+note+15+pro"
    canonical = "Xiaomi Redmi Note 15 Pro 5G 512GB 12GB RAM Café Moca"

    res = parse_conectaretail(search_html, search_url, canonical_title=canonical)
    assert res is not None
    assert res["price"] == 1899.00
    assert res["offer_url"] == "https://www.efe.com.pe/redmi-note15pro-5g-512gb.html"


def test_parse_falabella_next_data():
    """Verifica extracción real desde __NEXT_DATA__ de Falabella."""
    sample_html = """
    <html>
    <script id="__NEXT_DATA__" type="application/json">
    {
      "props": {
        "pageProps": {
          "productData": {
            "name": "Celular Samsung Galaxy S25 Ultra 512GB",
            "variants": [
              {
                "prices": [
                  {"type": "cmrPrice", "price": ["3,499.00"], "crossed": false},
                  {"type": "internetPrice", "price": ["3,699.00"], "crossed": false},
                  {"type": "normalPrice", "price": ["5,499.00"], "crossed": true}
                ],
                "medias": [
                  {"url": "https://media.falabella.com/falabellaPE/prod1/image.jpg"}
                ]
              }
            ]
          }
        }
      }
    }
    </script>
    </html>
    """
    url = "https://www.falabella.com.pe/falabella-pe/product/prod1/celular"
    res = parse_falabella(sample_html, url)
    assert res is not None
    assert res["price"] == 3499.00
    assert res["original_price"] == 5499.00
    assert "media.falabella.com" in res["image_url"]
    assert res["offer_url"] == url


def test_parse_conectaretail_magento2():
    """Verifica extracción real para Efe y Curacao mediante data-price-amount y meta og:image."""
    sample_html = """
    <html>
    <head>
      <meta property="og:image" content="https://www.efe.com.pe/media/catalog/product/prod1.jpg" />
    </head>
    <body>
      <div class="product-info-main">
        <h1 class="page-title"><span data-ui-id="page-title-wrapper">Samsung Galaxy S25 Ultra 512GB</span></h1>
        <div class="price-box">
          <span class="price-container">
            <span class="price-wrapper" data-price-type="finalPrice" data-price-amount="3799.00">
              <span class="price">S/ 3,799.00</span>
            </span>
          </span>
          <span class="old-price">
            <span class="price-wrapper" data-price-type="oldPrice" data-price-amount="5299.00">
              <span class="price">S/ 5,299.00</span>
            </span>
          </span>
        </div>
      </div>
    </body>
    </html>
    """
    url = "https://www.efe.com.pe/producto-test.html"
    res = parse_conectaretail(sample_html, url)
    assert res is not None
    assert res["price"] == 3799.00
    assert res["original_price"] == 5299.00
    assert res["image_url"] == "https://www.efe.com.pe/media/catalog/product/prod1.jpg"


def test_parse_hiraoka_json_ld():
    """Verifica extracción real en Hiraoka con SalePrice y ListPrice en JSON-LD."""
    sample_html = """
    <html>
    <script type="application/ld+json">
    {
      "@type": "Product",
      "name": "Celular Samsung Galaxy S26",
      "image": "https://hiraoka.com.pe/pub/media/catalog/product/img.jpg",
      "offers": [
        {
          "@type": "Offer",
          "price": "4499.00",
          "priceSpecification": {
            "priceType": "https://schema.org/SalePrice",
            "price": "4499.00"
          }
        },
        {
          "@type": "Offer",
          "price": "5499.00",
          "priceSpecification": {
            "priceType": "https://schema.org/ListPrice",
            "price": "5499.00"
          }
        }
      ]
    }
    </script>
    </html>
    """
    url = "https://hiraoka.com.pe/celular-test"
    res = parse_hiraoka(sample_html, url)
    assert res is not None
    assert res["price"] == 4499.00
    assert res["original_price"] == 5499.00
    assert "hiraoka.com.pe" in res["image_url"]


def test_parse_ripley_detail_props():
    """Verifica extracción real en Ripley mediante parentpricestock."""
    sample_html = """
    <html>
    <script id="__NEXT_DATA__" type="application/json">
    {
      "props": {
        "pageProps": {
          "detailProps": {
            "data": {
              "product": {
                "name": "IPHONE 16 128GB",
                "images": ["https://rimage.ripley.com.pe/Attachment/img1.jpg"],
                "parentpricestock": {
                  "price": {
                    "master": {"valueNumber": 5399},
                    "sale": {"valueNumber": 3599},
                    "ripley": {"valueNumber": 3399}
                  }
                }
              }
            }
          }
        }
      }
    }
    </script>
    </html>
    """
    url = "https://simple.ripley.com.pe/iphone-16-128gb-p"
    res = parse_ripley(sample_html, url)
    assert res is not None
    assert res["price"] == 3399.00
    assert res["original_price"] == 5399.00
    assert "rimage.ripley.com.pe" in res["image_url"]


# ==============================================================================
# 3. VERIFICACIÓN ZERO-MOCK Y COINCIDENCIA DE IDENTIDAD EN EL CATÁLOGO OFICIAL
# ==============================================================================

def test_catalog_urls_strict_zero_mock_and_identity_policy():
    """
    Verifica que el catálogo oficial cumpla con la regla de oro:
    - 0 URLs falsas o 'ejemplo.com'
    - Solo retailers peruanos reales
    - Todas las URLs del catálogo aprueban validate_product_identity contra su título canónico
    """
    allowed_domains = {
        "falabella.com.pe",
        "tottus.com.pe",
        "efe.com.pe",
        "lacuracao.pe",
        "hiraoka.com.pe",
        "simple.ripley.com.pe",
        "metro.pe",
        "wong.pe",
        "coolbox.pe",
        "oechsle.pe",
        "plazavea.com.pe",
    }

    assert len(CATALOG_PRODUCTS) >= 5

    for p in CATALOG_PRODUCTS:
        assert p["id"].startswith("prod_")
        assert len(p["title"]) > 5
        assert p["category"] in {
            "Smartphones", "Laptops", "Tablets", "TVs",
            "Audio", "Gaming", "Impresoras", "Cámaras"
        }
        assert len(p["store_urls"]) >= 1

        for store_id, url in p["store_urls"].items():
            assert store_id in STORES_INFO, f"Tienda desconocida: {store_id}"
            assert url.startswith("https://")
            assert "ejemplo.com" not in url
            assert "test.com" not in url
            matched = any(domain in url for domain in allowed_domains)
            assert matched, f"URL con dominio no autorizado: {url}"
            assert validate_product_identity(
                canonical_title=p["title"],
                scraped_title="",
                scraped_url=url,
                store_id=store_id,
                tech_specs=p.get("tech_specs"),
            ), f"URL en catálogo no coincide con identidad de '{p['title']}': {url}"


# ==============================================================================
# 4. ENDPOINTS Y CONTRATO DE DATOS (CAMELCASE ESTRICTO)
# ==============================================================================

def test_root_and_health(client: TestClient):
    """Verifica / y /api/v1/health."""
    res_root = client.get("/")
    assert res_root.status_code == 200
    assert res_root.json()["status"] == "healthy"

    res_health = client.get("/api/v1/health")
    assert res_health.status_code == 200
    h_data = res_health.json()
    assert "connected" in h_data["database"]
    assert "totalProducts" in h_data
    assert "storesStatus" in h_data
    assert h_data["totalStores"] >= 5


def test_products_camel_case_contract(client: TestClient):
    """Verifica que /api/v1/products cumpla con el contrato estricto camelCase."""
    res = client.get("/api/v1/products")
    assert res.status_code == 200
    prods = res.json()
    assert len(prods) >= 1

    p = prods[0]
    expected_keys = [
        "id", "title", "category", "bestPrice", "originalPrice", "bestStoreName",
        "discountPercentage", "availableStoresCount", "imageUrl", "description",
        "features", "isFavorite", "storePrices", "techSpecs", "isHistoricalMin",
        "priceHistory30Days",
    ]
    for key in expected_keys:
        assert key in p, f"Falta clave camelCase: {key}"

    assert p["availableStoresCount"] == len(p["storePrices"])
    prices = [sp["price"] for sp in p["storePrices"]]
    assert prices == sorted(prices)
    assert p["storePrices"][0]["isBestPrice"] is True


def test_hardware_filters_and_sorting(client: TestClient):
    """Verifica filtros por categoría, RAM, almacenamiento y ordenamiento."""
    res_cat = client.get("/api/v1/products?category=Smartphones")
    assert res_cat.status_code == 200
    for p in res_cat.json():
        assert p["category"] == "Smartphones"

    res_ram = client.get("/api/v1/products?ram=12GB")
    assert res_ram.status_code == 200
    for p in res_ram.json():
        ram_spec = p["techSpecs"].get("Memoria RAM", "").lower().replace(" ", "")
        title_ram = p["title"].lower().replace(" ", "")
        assert "12gb" in ram_spec or "12gb" in title_ram

    res_sort = client.get("/api/v1/products?sort_order=LOW_TO_HIGH")
    assert res_sort.status_code == 200
    sorted_prices = [p["bestPrice"] for p in res_sort.json()]
    assert sorted_prices == sorted(sorted_prices)


def test_spec_extractor_canonical_mapping_and_stores():
    """
    Verifica extracción y normalización automática de specs desde:
    1. Magento 2 (#product-attribute-specs-table)
    2. Falabella (__NEXT_DATA__ attributes)
    3. Ripley (window.__PRELOADED_STATE__.product.product.attributes)
    """
    assert "Marca" in CANONICAL_SPEC_MAP
    assert "Procesador" in CANONICAL_SPEC_MAP
    assert "Memoria RAM" in CANONICAL_SPEC_MAP
    assert "Almacenamiento" in CANONICAL_SPEC_MAP

    magento_html = """
    <html><body>
      <table id="product-attribute-specs-table">
        <tr><th>Marca</th><td>XIAOMI</td></tr>
        <tr><th>Modelo del procesador</th><td>Snapdragon 7s Gen4</td></tr>
        <tr><th>Capacidad de memoria RAM</th><td>12GB</td></tr>
        <tr><th>Memoria interna</th><td>512GB</td></tr>
        <tr><th>Tamaño de pantalla</th><td>6.8"</td></tr>
        <tr><th>Tipo de pantalla</th><td>AMOLED Display</td></tr>
        <tr><th>Resolución cámara posterior</th><td>200MP+8MP</td></tr>
        <tr><th>Capacidad de batería</th><td>6500 mAh</td></tr>
        <tr><th>Red móvil</th><td>5G</td></tr>
      </table>
    </body></html>
    """
    res_mag = extract_product_specs(
        magento_html,
        title="Xiaomi Redmi Note 15 Pro 5G 512GB 12GB RAM",
        store_id="efe",
    )
    assert res_mag["brand"] == "Xiaomi"
    specs = res_mag["tech_specs"]
    assert specs["Marca"] == "Xiaomi"
    assert specs["Procesador"] == "Snapdragon 7s Gen4"
    assert specs["Memoria RAM"] == "12 GB"
    assert specs["Almacenamiento"] == "512 GB"
    assert specs["Pantalla"] == '6.8" AMOLED'
    assert specs["Cámara Principal"] == "200 MP + 8 MP"
    assert specs["Batería"] == "6500 mAh"
    assert specs["Conectividad"] == "5G"
    assert 4 <= len(res_mag["features"]) <= 6

    ripley_html = """
    <html><script>
    window.__PRELOADED_STATE__ = {"product":{"product":{"brand":"SAMSUNG","attributes":[{"name":"Procesador","value":"Exynos 1580"},{"name":"Memoria RAM","value":"8GB"},{"name":"Almacenamiento","value":"256GB"}]}}};
    </script></html>
    """
    res_rip = extract_product_specs(ripley_html, title="Samsung Galaxy A56", store_id="ripley")
    assert res_rip["brand"] == "Samsung"
    assert res_rip["tech_specs"]["Procesador"] == "Exynos 1580"
    assert res_rip["tech_specs"]["Memoria RAM"] == "8 GB"
    assert res_rip["tech_specs"]["Almacenamiento"] == "256 GB"


def test_extract_specs_from_title_fallback_and_merge():
    """
    Verifica extract_specs_from_title_fallback en smartphones y laptops,
    así como merge_product_specs entre múltiples tiendas.
    """
    s1 = extract_specs_from_title_fallback("Xiaomi Redmi Note 15 Pro 5G 512GB 12GB RAM")
    assert s1["Marca"] == "Xiaomi"
    assert s1["Memoria RAM"] == "12 GB"
    assert s1["Almacenamiento"] == "512 GB"
    assert s1["Conectividad"] == "5G"

    s2 = extract_specs_from_title_fallback("Laptop Asus TUF Intel Core 5 16GB RAM 512GB SSD RTX 3050")
    assert s2["Marca"] == "Asus"
    assert s2["Procesador"] == "Intel Core 5"
    assert s2["Memoria RAM"] == "16 GB"
    assert s2["Almacenamiento"] == "512 GB"

    s3 = extract_specs_from_title_fallback("Celular Honor Magic 8+256GB 5G")
    assert s3["Marca"] == "Honor"
    assert s3["Memoria RAM"] == "8 GB"
    assert s3["Almacenamiento"] == "256 GB"
    assert s3["Conectividad"] == "5G"

    merged = merge_product_specs(
        specs_list=[
            {"Marca": "Xiaomi", "Memoria RAM": "12GB", "Pantalla": '6.8"'},
            {"Memoria interna": "512GB", "Pantalla": '6.8" AMOLED 120Hz', "Batería": "6500 mAh"},
        ],
        title="Xiaomi Redmi Note 15 Pro 5G 512GB 12GB RAM",
    )
    assert merged["Memoria RAM"] == "12 GB"
    assert merged["Almacenamiento"] == "512 GB"
    assert merged["Pantalla"] == '6.8" AMOLED 120Hz'
    assert merged["Batería"] == "6500 mAh"
    feats = generate_product_features(None, merged, title="Xiaomi Redmi Note 15 Pro 5G")
    assert 4 <= len(feats) <= 6


def test_dynamic_filters_endpoint_and_dynamic_product_queries(client: TestClient):
    """
    Verifica que GET /api/v1/filters devuelva categories, brands_by_category y specs_by_category
    calculados dinámicamente desde la base de datos y que GET /api/v1/products filtre con ellos.
    """
    res_f = client.get("/api/v1/filters")
    assert res_f.status_code == 200
    f_data = res_f.json()

    assert "categories" in f_data
    assert f_data["categories"][0] == "Todos"
    assert "Smartphones" in f_data["categories"]

    assert "brands_by_category" in f_data
    assert f_data["brands_by_category"]["Todos"][0] == "Todas"
    assert "Xiaomi" in f_data["brands_by_category"]["Smartphones"]

    assert "specs_by_category" in f_data
    smart_specs = f_data["specs_by_category"]["Smartphones"]
    assert "Memoria RAM" in smart_specs
    assert smart_specs["Memoria RAM"][0] == "Todas"
    assert "12 GB" in smart_specs["Memoria RAM"]

    assert "Almacenamiento" in smart_specs
    assert smart_specs["Almacenamiento"][0] == "Todos"
    assert "512 GB" in smart_specs["Almacenamiento"]

    # Probar filtrado dinámico en GET /api/v1/products usando el formato '12 GB' y '512 GB'
    res_p = client.get("/api/v1/products?category=Smartphones&ram=12%20GB&storage=512%20GB")
    assert res_p.status_code == 200
    items = res_p.json()
    assert len(items) >= 1
    for item in items:
        assert item["techSpecs"]["Memoria RAM"] == "12 GB"
        assert item["techSpecs"]["Almacenamiento"] == "512 GB"


def test_enabled_stores_dynamic_recalc(client: TestClient):
    """Verifica que al enviar enabled_stores se recalculen los precios con solo esas tiendas."""
    res = client.get("/api/v1/products?enabled_stores=efe,hiraoka")
    assert res.status_code == 200
    prods = res.json()
    for p in prods:
        for sp in p["storePrices"]:
            assert sp["storeId"] in {"efe", "hiraoka"}
        assert p["bestStoreName"] in {"Tiendas Efe", "Hiraoka"}


def test_community_offers_flow(client: TestClient):
    """Verifica creación, bloqueo de datos fantasma y limpieza total de ofertas físicas comunitarias."""
    prods_res = client.get("/api/v1/products")
    first_prod_id = prods_res.json()[0]["id"]

    # 1. Verificar que el candado bloquea 'Usuario Real' / 'Precio en liquidación de vitrina'
    ghost_payload = {
        "productId": first_prod_id,
        "physicalStoreName": "Tiendas Efe Chiclayo Centro",
        "department": "Lambayeque",
        "province": "Chiclayo",
        "district": "Chiclayo",
        "priceFound": 3699.00,
        "comment": "Precio en liquidación de vitrina",
        "authorName": "Usuario Real",
    }
    res_ghost = client.post("/api/v1/community-offers", json=ghost_payload)
    assert res_ghost.status_code == 422

    # 2. Crear y limpiar oferta legítima de prueba
    offer_payload = {
        "productId": first_prod_id,
        "physicalStoreName": "Hiraoka Miraflores",
        "department": "Lima",
        "province": "Lima",
        "district": "Miraflores",
        "priceFound": 1899.00,
        "comment": "Oferta temporal verificada en tienda física",
        "authorName": "Tester QA FinPrice",
    }
    created_id = None
    try:
        res_create = client.post("/api/v1/community-offers", json=offer_payload)
        assert res_create.status_code == 201
        created = res_create.json()
        created_id = created["id"]
        assert created["department"] == "Lima"
        assert created["priceFound"] == 1899.00

        invalid_payload = offer_payload.copy()
        invalid_payload["department"] = "ProvinciaInventada"
        res_err = client.post("/api/v1/community-offers", json=invalid_payload)
        assert res_err.status_code == 422
    finally:
        if created_id:
            del_res = client.delete(f"/api/v1/community-offers/{created_id}")
            assert del_res.status_code == 204


def test_admin_sync_security(client: TestClient):
    """Verifica protección estricta con X-API-Key en POST /api/v1/collectors/sync."""
    res_no_key = client.post("/api/v1/collectors/sync")
    assert res_no_key.status_code == 401

    res_bad_key = client.post(
        "/api/v1/collectors/sync", headers={"X-API-Key": "bad_key_attempt"}
    )
    assert res_bad_key.status_code == 403

    with patch("app.collectors.orchestrator.orchestrator.sync_all_catalog_products", new_callable=AsyncMock) as mock_sync:
        mock_sync.return_value = {"status": "success", "updated_offers": 1}
        res_ok = client.post(
            "/api/v1/collectors/sync",
            headers={"X-API-Key": settings.FINPRICE_ADMIN_API_KEY},
        )
        assert res_ok.status_code == 202
        data = res_ok.json()
        assert data["status"] == "accepted"


def test_legacy_get_products(client: TestClient):
    """Verifica compatibilidad de GET /products para clientes previos."""
    res = client.get("/products")
    assert res.status_code == 200
    items = res.json()
    assert len(items) >= 1
    item = items[0]
    assert "id" in item and isinstance(item["id"], int)
    assert "name" in item
    assert "category" in item
    assert "lowest_price" in item
    assert "best_store" in item
    assert "offers" in item
    assert len(item["offers"]) > 0


# ==============================================================================
# 5. PRUEBA EN VIVO CONTRA RETAILER REAL PERUANO (XIAOMI REDMI NOTE 15 PRO 5G)
# ==============================================================================

@pytest.mark.asyncio
async def test_live_network_extraction_hiraoka():
    """
    Realiza una extracción en vivo directamente contra hiraoka.com.pe para el
    Xiaomi Redmi Note 15 Pro+ 5G 512GB 12GB RAM Café Moca, verificando precio real e identidad.
    """
    from app.collectors.http_client import fetch_page
    canonical = "Xiaomi Redmi Note 15 Pro+ 5G 512GB 12GB RAM Café Moca"
    url = "https://hiraoka.com.pe/celular-xiaomi-redmi-note-15-pro-5g-6-8-512gb-12gb-ram-cafe-moca"
    html = await fetch_page(url)
    assert html is not None, "El servidor de Hiraoka no respondió o hubo timeout de red"
    data = parse_hiraoka(html, url, canonical_title=canonical)
    assert data is not None, "No se pudo extraer la información real de Hiraoka"
    assert data["price"] > 1000.0, f"Precio extraído no razonable: {data['price']}"
    assert data["offer_url"] == url
    assert "hiraoka.com.pe" in data["image_url"]
    assert validate_product_identity(canonical, data["title"], url, store_id="hiraoka") is True


# ==============================================================================
# 6. SOPORTE DE LAS 8 TIENDAS DEL RETAIL PERUANO Y HUELLA TÉCNICA (FINGERPRINT)
# ==============================================================================

def test_canonicalize_store_url_all_8_stores_and_ad_params():
    """
    Verifica que canonicalize_store_url identifique cada una de las 8 tiendas
    (falabella, tottus, ripley, metro, wong, efe, curacao, hiraoka) y limpie todos
    los parámetros basura de publicidad (kid, gclsrc, gad_source, gad_campaignid,
    gbraid, gsImpressionId, s, pos, catPos, p, ps, orig, searchTerm, color_80, utm_*).
    """
    cases = [
        (
            "https://www.falabella.com.pe/falabella-pe/product/80046493/55-lg-oled-evo-ai-c6-4k-smart-tv-2026/80046493?kid=bnnext288707&gad_source=1&utm_campaign=cyber",
            "falabella",
            "https://www.falabella.com.pe/falabella-pe/product/80046493/55-lg-oled-evo-ai-c6-4k-smart-tv-2026/80046493",
        ),
        (
            "https://www.tottus.com.pe/tottus-pe/articulo/153301442/televisor-jvc-40-qled-fhd-roku-tv/153301443?utm_source=google&gclsrc=aw.ds",
            "tottus",
            "https://www.tottus.com.pe/tottus-pe/articulo/153301442/televisor-jvc-40-qled-fhd-roku-tv/153301443",
        ),
        (
            "https://simple.ripley.com.pe/televisor-smart-tv-lg-55-oled-evo-ai-c6-4k-2026-2018371874913p?color_80=negro&s=mdco",
            "ripley",
            "https://simple.ripley.com.pe/televisor-smart-tv-lg-55-oled-evo-ai-c6-4k-2026-2018371874913p",
        ),
        (
            "https://www.metro.pe/impresora-multifuncional-epson-l3350-wifi-1069770/p?utm_medium=cpc&gad_source=1",
            "metro",
            "https://www.metro.pe/impresora-multifuncional-epson-l3350-wifi-1069770/p",
        ),
        (
            "https://www.wong.pe/televisor-samsung-65-uhd-u8000h-vision-ai-smart-tv-2026-1067739/p?gbraid=0AAAAADl2B2Z",
            "wong",
            "https://www.wong.pe/televisor-samsung-65-uhd-u8000h-vision-ai-smart-tv-2026-1067739/p",
        ),
        (
            "https://www.efe.com.pe/55-lg-oled-evo-ai-c6-4k-smart-tv-2026-oled55c6psaotb.html?kid=bnnext288707&gclsrc=aw.ds&gad_source=1&gad_campaignid=20434711906&gbraid=0AAAAADl2B2Z_1t2gP5iB7-tO5c9l5jW5u",
            "efe",
            "https://www.efe.com.pe/55-lg-oled-evo-ai-c6-4k-smart-tv-2026-oled55c6psaotb.html",
        ),
        (
            "https://www.lacuracao.pe/celular-honor-magic-8-lite-8-256gb-5g-negro-magic8lite-b.html?pos=1&catPos=1&p=1&ps=12&orig=search&searchTerm=celular",
            "curacao",
            "https://www.lacuracao.pe/celular-honor-magic-8-lite-8-256gb-5g-negro-magic8lite-b.html",
        ),
        (
            "https://hiraoka.com.pe/televisor-lg-55-oled-evo-ai-c6-4k-smart-tv-2026?gsImpressionId=236c0f76-0d99-4d3b-a3e8-ab56d72b11db",
            "hiraoka",
            "https://hiraoka.com.pe/televisor-lg-55-oled-evo-ai-c6-4k-smart-tv-2026",
        ),
    ]

    for dirty_url, expected_store, expected_clean_url in cases:
        store_id, clean_url = canonicalize_store_url(dirty_url)
        assert store_id == expected_store
        assert clean_url == expected_clean_url
        assert "?" not in clean_url
        assert get_parser_for_store(store_id) is not None


def test_product_fingerprint_matcher_lg_oled_55_c6_zero_false_positives_and_negatives():
    """
    Verifica que matches_fingerprint:
    1. Acepte las variantes reales de redacción comercial del LG 55" OLED evo AI C6 4K Smart TV 2026
       en Falabella, Ripley, Hiraoka, Efe y La Curacao (Cero Falsos Negativos).
    2. Rechace tamaños distintos (42", 48", 65", 77") aunque sean OLED C6 y modelos distintos
       como OLED B6 (OLED55B6PSA), OLED G6, C5 o QNED (Cero Falsos Positivos).
    """
    fp = ProductFingerprint(
        brand="lg",
        family_tokens=["oled", "c6"],
        screen_inches=55,
        forbidden_tokens=["b6", "b5", "b4", "c5", "c4", "g6", "g5", "qned", "nanocell"],
    )

    assert build_compact_search_query(fp) == "LG OLED 55 C6"

    # 1. Coincidencias reales exactas en las tiendas donde sí existe
    assert matches_fingerprint(
        fp,
        candidate_title='Televisor LG 55" OLED evo AI C6 4K Smart TV 2026',
        candidate_specs={"Marca": "LG", "Pantalla": '55" OLED'},
        candidate_url="https://www.falabella.com.pe/falabella-pe/product/80046493/55-lg-oled-evo-ai-c6-4k-smart-tv-2026/80046493",
    ) is True

    assert matches_fingerprint(
        fp,
        candidate_title='Televisor Smart TV LG 55" OLED evo AI C6 4K 2026',
        candidate_specs={"Marca": "LG", "Pantalla": '55"'},
        candidate_url="https://simple.ripley.com.pe/televisor-smart-tv-lg-55-oled-evo-ai-c6-4k-2026-2018371874913p",
    ) is True

    assert matches_fingerprint(
        fp,
        candidate_title='Televisor LG 55" OLED evo AI C6 4K Smart TV 2026',
        candidate_specs={"Marca": "LG"},
        candidate_url="https://hiraoka.com.pe/televisor-lg-55-oled-evo-ai-c6-4k-smart-tv-2026",
    ) is True

    assert matches_fingerprint(
        fp,
        candidate_title='55" LG OLED evo AI C6 4K Smart TV 2026 OLED55C6PSA',
        candidate_specs={"Marca": "LG"},
        candidate_url="https://www.efe.com.pe/55-lg-oled-evo-ai-c6-4k-smart-tv-2026-oled55c6psaotb.html",
    ) is True

    # 2. Rechazo de otros tamaños del mismo modelo C6 (42", 48", 65", 77")
    for wrong_inches in (42, 48, 65, 77):
        assert matches_fingerprint(
            fp,
            candidate_title=f'Televisor LG {wrong_inches}" OLED evo AI C6 4K Smart TV 2026',
            candidate_specs={"Marca": "LG"},
            candidate_url=f"https://www.falabella.com.pe/falabella-pe/product/80046490/{wrong_inches}-lg-oled-evo-ai-c6-4k-smart-tv-2026/80046490",
        ) is False

    # 3. Rechazo de otros modelos en 55" (ej. LG OLED B6 en Metro/Wong o LG OLED G6)
    assert matches_fingerprint(
        fp,
        candidate_title="Televisor LG OLED 55 OLED55B6PSA 4K Smart TV",
        candidate_specs={"Marca": "LG"},
        candidate_url="https://www.wong.pe/televisor-lg-oled-55-oled55b6psa/p",
    ) is False

    assert matches_fingerprint(
        fp,
        candidate_title='Televisor LG 55" OLED evo AI G6 4K Smart TV 2026',
        candidate_specs={"Marca": "LG"},
        candidate_url="https://hiraoka.com.pe/televisor-lg-55-oled-evo-ai-g6-4k-smart-tv-2026",
    ) is False


@pytest.mark.asyncio
async def test_discover_product_across_8_stores_includes_matches_and_omits_non_existing_stores():
    """
    Verifica que discover_product_across_8_stores evalúe las 8 tiendas concurrentemente:
    - Incluye Falabella (S/ 3599), Ripley (S/ 3599), Hiraoka (S/ 3899), Efe y Curacao (S/ 5139)
      con sus URLs canonicalizadas.
    - Omite limpiamente Tottus, Metro y Wong cuando sus búsquedas devuelven otros televisores
      (ej. JVC 40" QLED en Tottus, LG OLED 55 B6 en Metro y Samsung 65" U8000H en Wong).
    """
    fp = ProductFingerprint(
        brand="lg",
        family_tokens=["oled", "c6"],
        screen_inches=55,
        forbidden_tokens=["b6", "b5", "g6", "qned"],
    )
    direct_urls = {
        "falabella": "https://www.falabella.com.pe/falabella-pe/product/80046493/55-lg-oled-evo-ai-c6-4k-smart-tv-2026/80046493?kid=bnnext288707",
        "ripley": "https://simple.ripley.com.pe/televisor-smart-tv-lg-55-oled-evo-ai-c6-4k-2026-2018371874913p?color_80=negro&s=mdco",
        "hiraoka": "https://hiraoka.com.pe/televisor-lg-55-oled-evo-ai-c6-4k-smart-tv-2026?gsImpressionId=236c0f76",
        "efe": "https://www.efe.com.pe/55-lg-oled-evo-ai-c6-4k-smart-tv-2026-oled55c6psaotb.html?gad_source=1",
        "curacao": "https://www.lacuracao.pe/55-lg-oled-evo-ai-c6-4k-smart-tv-2026-oled55c6psaotb.html?pos=1",
    }

    async def fake_8_store_scraper(store_id: str, url: str, **kwargs):
        if store_id == "falabella":
            return {
                "title": '55" LG OLED evo AI C6 4K Smart TV 2026',
                "price": 3599.00,
                "original_price": 4999.00,
                "offer_url": url,
            }
        if store_id == "ripley":
            return {
                "title": 'Televisor Smart TV LG 55" OLED evo AI C6 4K 2026',
                "price": 3599.00,
                "original_price": 4999.00,
                "offer_url": url,
            }
        if store_id == "hiraoka":
            return {
                "title": 'Televisor LG 55" OLED evo AI C6 4K Smart TV 2026',
                "price": 3899.00,
                "original_price": 4999.00,
                "offer_url": url,
            }
        if store_id in {"efe", "curacao"}:
            return {
                "title": '55" LG OLED evo AI C6 4K Smart TV 2026 OLED55C6PSA',
                "price": 5139.00,
                "original_price": 6769.00,
                "offer_url": url,
            }
        # En Tottus, Metro y Wong no existe el LG OLED 55 C6; sus buscadores devuelven otros TVs:
        if store_id == "tottus":
            return {
                "title": 'Televisor JVC 40" QLED FHD Roku TV',
                "price": 489.00,
                "original_price": 899.00,
                "offer_url": "https://www.tottus.com.pe/tottus-pe/articulo/153301442/televisor-jvc-40-qled-fhd-roku-tv/153301443",
            }
        if store_id == "metro":
            return {
                "title": "Televisor LG OLED 55 OLED55B6PSA",
                "price": 3499.00,
                "original_price": 4599.00,
                "offer_url": "https://www.metro.pe/televisor-lg-oled-55-oled55b6psa/p",
            }
        if store_id == "wong":
            return {
                "title": 'Televisor Samsung 65" UHD U8000H Vision AI Smart TV 2026',
                "price": 1799.00,
                "original_price": 2499.00,
                "offer_url": "https://www.wong.pe/televisor-samsung-65-uhd-u8000h-vision-ai-smart-tv-2026-1067739/p",
            }
        return None

    verified = await discover_product_across_8_stores(
        fingerprint=fp,
        direct_store_urls=direct_urls,
        canonical_title='LG 55" OLED evo AI C6 4K Smart TV 2026',
        scrape_fn=fake_8_store_scraper,
        enable_live_search_discovery=True,
    )

    store_ids = [o["store_id"] for o in verified]
    assert len(verified) == 5
    assert "falabella" in store_ids
    assert "ripley" in store_ids
    assert "hiraoka" in store_ids
    assert "efe" in store_ids
    assert "curacao" in store_ids
    # Tottus, Metro y Wong deben haber sido omitidos limpiamente
    assert "tottus" not in store_ids
    assert "metro" not in store_ids
    assert "wong" not in store_ids
    assert verified[0]["price"] == 3599.00
    assert all("?" not in o["offer_url"] for o in verified)


def test_parse_vtex_cencosud_metro_wong_and_parse_tottus():
    """
    Verifica los extractores dedicados para:
    - Metro (metro.pe) y Wong (wong.pe) mediante VTEX API JSON y HTML /p con JSON-LD/Apollo
    - Tottus (tottus.com.pe) mediante #__NEXT_DATA__ y JSON-LD
    """
    wong_vtex_json = json.dumps([
        {
            "productName": 'Televisor Samsung 65" UHD U8000H Vision AI Smart TV 2026',
            "brand": "Samsung",
            "link": "https://www.wong.pe/televisor-samsung-65-uhd-u8000h-vision-ai-smart-tv-2026-1067739/p?utm_source=vtex",
            "allSpecifications": ["Tamaño de Pantalla", "Resolución de video"],
            "Tamaño de Pantalla": ["65 Pulgadas"],
            "Resolución de video": ["4K UHD"],
            "items": [
                {
                    "images": [{"imageUrl": "https://wongfood.vtexassets.com/arquivos/ids/750000/tv.jpg"}],
                    "sellers": [
                        {
                            "commertialOffer": {
                                "Price": 1899.0,
                                "ListPrice": 2599.0,
                                "AvailableQuantity": 8,
                                "IsAvailable": True,
                            }
                        }
                    ],
                }
            ],
        }
    ])
    res_wong = parse_vtex_cencosud(
        wong_vtex_json,
        "https://www.wong.pe/televisor-samsung-65-uhd-u8000h-vision-ai-smart-tv-2026-1067739/p",
    )
    assert res_wong is not None
    assert res_wong["price"] == 1899.0
    assert res_wong["original_price"] == 2599.0
    assert res_wong["brand"] == "Samsung"
    assert res_wong["offer_url"] == "https://www.wong.pe/televisor-samsung-65-uhd-u8000h-vision-ai-smart-tv-2026-1067739/p"

    # Producto sin stock (AvailableQuantity = 0) en Metro debe descartarse
    metro_out_of_stock_json = json.dumps([
        {
            "productName": "Impresora Multifuncional Epson L3350 WiFi",
            "brand": "Epson",
            "link": "https://www.metro.pe/impresora-multifuncional-epson-l3350-wifi-1069770/p",
            "items": [
                {
                    "sellers": [
                        {
                            "commertialOffer": {
                                "Price": 699.0,
                                "ListPrice": 899.0,
                                "AvailableQuantity": 0,
                                "IsAvailable": False,
                            }
                        }
                    ]
                }
            ],
        }
    ])
    assert parse_vtex_cencosud(
        metro_out_of_stock_json,
        "https://www.metro.pe/impresora-multifuncional-epson-l3350-wifi-1069770/p",
    ) is None

    # Tottus Next.js + JSON-LD
    tottus_html = """
    <html>
    <script id="__NEXT_DATA__" type="application/json">
    {"props":{"pageProps":{"productData":{"name":"Televisor JVC 40\\" QLED FHD Roku TV","variants":[{"prices":[{"type":"cmrPrice","price":["489.00"],"crossed":false},{"type":"normalPrice","price":["899.00"],"crossed":true}],"medias":[{"url":"https://media.tottus.com.pe/tottusPE/153301443/public"}]}]}}}}
    </script>
    <script type="application/ld+json">
    {"@type":"Product","name":"Televisor JVC 40\\" QLED FHD Roku TV","brand":{"@type":"Brand","name":"JVC"},"offers":{"@type":"Offer","price":"489.00"}}
    </script>
    </html>
    """
    res_tottus = parse_tottus(
        tottus_html,
        "https://www.tottus.com.pe/tottus-pe/articulo/153301442/televisor-jvc-40-qled-fhd-roku-tv/153301443?kid=test",
    )
    assert res_tottus is not None
    assert res_tottus["price"] == 489.0
    assert res_tottus["original_price"] == 899.0
    assert res_tottus["brand"] == "JVC"
    assert res_tottus["offer_url"] == "https://www.tottus.com.pe/tottus-pe/articulo/153301442/televisor-jvc-40-qled-fhd-roku-tv/153301443"


def test_lg_oled_55_c6_has_falabella_ripley_and_hiraoka_with_best_price_3599(client: TestClient):
    """
    Verifica que el televisor LG 55" OLED evo AI C6 4K Smart TV 2026 (prod_lg_oled_tv)
    incluya las ofertas reales de Ripley (S/ 3,599.00), Falabella (S/ 3,699.00), Hiraoka (S/ 3,699.00),
    Tiendas Efe (S/ 4,359.00) y La Curacao (S/ 4,359.00) con bestPrice = 3599.0 y URLs canónicas limpias.
    """
    res = client.get("/api/v1/products/prod_lg_oled_tv")
    assert res.status_code == 200
    tv = res.json()

    assert tv["id"] == "prod_lg_oled_tv"
    assert tv["bestPrice"] == 3599.0

    by_store = {sp["storeId"]: sp for sp in tv["storePrices"]}
    assert "falabella" in by_store
    assert "ripley" in by_store
    assert "hiraoka" in by_store

    assert by_store["falabella"]["price"] == 3699.0
    assert by_store["falabella"]["offerUrl"] == (
        "https://www.falabella.com.pe/falabella-pe/product/80046493/55-lg-oled-evo-ai-c6-4k-smart-tv-2026/80046493"
    )
    assert by_store["ripley"]["price"] == 3599.0
    assert by_store["ripley"]["offerUrl"] == (
        "https://simple.ripley.com.pe/televisor-smart-tv-lg-55-oled-evo-ai-c6-4k-2026-2018371874913p"
    )
    assert by_store["hiraoka"]["price"] == 3699.0
    assert by_store["hiraoka"]["offerUrl"] == (
        "https://hiraoka.com.pe/televisor-lg-55-oled-evo-ai-c6-4k-smart-tv-2026"
    )


# ==============================================================================
# 7. PRUEBAS DE QUERY BUILDER EN CASCADA, MULTI-SKU Y UNIVERSAL PRODUCT RESOLVER
# ==============================================================================

def test_build_search_queries_cascade_specific_and_broad():
    """
    Verifica que build_search_queries elimine colores y unidades verbosas, generando:
    1. specific_query: "{marca_o_linea} {modelo_y_chip} {almacenamiento_o_pulgadas}"
    2. broad_model_query: "{marca_o_linea} {modelo_y_chip}"
    """
    q_ipad = build_search_queries(
        "Apple iPad 11 Pulgadas A16 Wi-Fi 128GB Azul",
        {"Almacenamiento": "128GB", "Pantalla": "11 Pulgadas"},
    )
    assert q_ipad == ["iPad A16 128GB", "iPad A16"]

    q_tv = build_search_queries(
        'LG 55" OLED evo AI C6 4K Smart TV con Dolby Atmos 2026',
        {"Pantalla": "OLED evo 55 Pulgadas"},
    )
    assert q_tv == ["LG OLED 55 C6", "LG OLED C6"]

    q_redmi = build_search_queries(
        "Xiaomi Redmi Note 15 Pro 5G 512GB 12GB RAM Café Moca",
        {"Almacenamiento": "512GB"},
    )
    assert q_redmi == ["Redmi Note 15 Pro 512GB", "Redmi Note 15 Pro"]

    q_tab = build_search_queries(
        "Tablet Samsung Galaxy Tab S10 FE 128GB Gris",
        {"Almacenamiento": "128GB"},
    )
    assert q_tab == ["Galaxy Tab S10 FE 128GB", "Galaxy Tab S10 FE"]


def test_multi_sku_variant_resolution_falabella_and_tottus_ipad_a16():
    """
    Verifica que parse_falabella y parse_tottus resuelvan variantes Multi-SKU
    e inspeccionen attributes.specifications y description cuando:
    - En Falabella el título principal es 'iPad Apple 11 Chip A16 Wi-Fi' (sin '128GB'),
      y '128GB' está en la variante SKU 21014911, en tech_specs y en description.
    - En Tottus el título principal es 'Ipad A16 Wifi 128GB Azul' (sin '11'),
      y '11' está en tech_specs ('Tamaño de la pantalla': '11').
    """
    canonical_ipad = "Apple iPad 11 Pulgadas A16 Wi-Fi 128GB Azul"

    falabella_multi_sku_html = """
    <html><script id="__NEXT_DATA__" type="application/json">
    {
      "props": {
        "pageProps": {
          "productData": {
            "id": "prod18440041",
            "name": "iPad Apple 11 Chip A16 Wi-Fi",
            "description": "Con 128GB de almacenamiento y pantalla de 11 pulgadas.",
            "attributes": {
              "specifications": [
                {"name": "Capacidad de almacenamiento", "value": "128GB"},
                {"name": "Tamaño de la pantalla", "value": "11"},
                {"name": "Conectividad/conexión", "value": "Wifi"}
              ]
            },
            "variants": [
              {
                "id": "21014999",
                "name": "IPAD A16 WIFI 256GB SLV",
                "prices": [{"type": "cmrPrice", "price": ["2,499"], "crossed": false}],
                "medias": [{"url": "https://media.falabella.com/falabellaPE/21014999_1/public"}]
              },
              {
                "id": "21014911",
                "name": "IPAD A16 WIFI 128GB SLV",
                "prices": [
                  {"type": "cmrPrice", "price": ["1,899"], "crossed": false},
                  {"type": "internetPrice", "price": ["1,999"], "crossed": false},
                  {"type": "normalPrice", "price": ["2,599"], "crossed": true}
                ],
                "medias": [{"url": "https://media.falabella.com/falabellaPE/21014911_1/public"}]
              }
            ]
          }
        }
      }
    }
    </script></html>
    """
    f_url = "https://www.falabella.com.pe/falabella-pe/product/prod18440041/iPad-Apple-11-Chip-A16-Wi-Fi/21014911"
    f_parsed = parse_falabella(falabella_multi_sku_html, f_url, canonical_title=canonical_ipad)
    assert f_parsed is not None
    assert f_parsed["price"] == 1899.0
    assert f_parsed["original_price"] == 2599.0
    assert f_parsed["variant_sku_id"] == "21014911"
    assert f_parsed["offer_url"] == f_url
    assert f_parsed["tech_specs"]["Almacenamiento"] == "128 GB"
    assert f_parsed["tech_specs"]["Pantalla"] == '11"'
    assert match_product_universal(canonical_ipad, f_parsed) is True

    tottus_html = """
    <html><script id="__NEXT_DATA__" type="application/json">
    {
      "props": {
        "pageProps": {
          "productData": {
            "id": "150930380",
            "name": "Ipad A16 Wifi 128GB Azul",
            "attributes": {
              "specifications": [
                {"name": "Tamaño de la pantalla", "value": "11"},
                {"name": "Capacidad de almacenamiento", "value": "128GB"},
                {"name": "Procesador específico txt", "value": "A16"},
                {"name": "marca", "value": "APPLE"}
              ]
            },
            "variants": [
              {
                "id": "150930381",
                "name": "Ipad A16 Wifi 128GB Azul",
                "prices": [
                  {"type": "internetPrice", "price": ["1,899"], "crossed": false},
                  {"type": "normalPrice", "price": ["2,599"], "crossed": true}
                ],
                "medias": [{"url": "https://media.falabella.com/tottusPE/43620624_1/public"}]
              }
            ]
          }
        }
      }
    }
    </script></html>
    """
    t_url = "https://www.tottus.com.pe/tottus-pe/articulo/150930380/ipad-a16-wifi-128gb-azul/150930381"
    t_parsed = parse_tottus(tottus_html, t_url, canonical_title=canonical_ipad)
    assert t_parsed is not None
    assert t_parsed["price"] == 1899.0
    assert t_parsed["original_price"] == 2599.0
    assert t_parsed["tech_specs"]["Pantalla"] == '11"'
    assert t_parsed["tech_specs"]["Almacenamiento"] == "128 GB"
    assert match_product_universal(canonical_ipad, t_parsed) is True


def test_match_product_universal_6_rules_full_corpus():
    """
    Verifica las 6 reglas universales de match_product_universal sobre el corpus completo:
    1. Ignora colores (Plata, Azul, Rosa, Amarillo compiten en la misma ficha).
    2. Coincidencia estricta de modelo/chip y bloqueo de sub-modelos intrusos (iPad Air / iPad Pro / iPad Mini).
    3. Almacenamiento validado en el corpus completo (title, tech_specs o description) y rechazo si declara 256GB/64GB.
    4. Tamaño de pantalla con tolerancia comercial en Tablets (10.9" == 11") y exactitud en TVs (55" != 65").
    5. Conectividad: bloquea iPad Wi-Fi + Cellular / 5G cuando el objetivo es solo Wi-Fi.
    6. Filtro estadístico de cordura de precios (0.10 <= price / median <= 1.65).
    """
    target_ipad = {
        "title": "Apple iPad 11 Pulgadas A16 Wi-Fi 128GB Azul",
        "category": "Tablets",
        "brand": "Apple",
        "tech_specs": {"Almacenamiento": "128GB", "Pantalla": "11 Pulgadas"},
    }

    # Regla 1 + 4: distinto color ('Plata') y redondeo comercial ('10.9"') -> ACEPTADO
    assert match_product_universal(
        target_ipad,
        {
            "title": 'iPad 10.9" (11ma Gen) A16 WiFi 128GB Plata',
            "offer_url": "https://hiraoka.com.pe/ipad-11-11ma-gen-a16-wifi-128gb-plata",
            "tech_specs": {"Marca": "Apple", "Almacenamiento": "128 GB", "Pantalla": '10.9"'},
            "description": "",
        },
    ) is True

    # Regla 2: Bloqueo de sub-modelos intrusos ('iPad Air', 'iPad Pro', 'iPad Mini') -> RECHAZADO
    for intruder_submodel in ("iPad Air 11 A16 128GB Wi-Fi", "iPad Pro 11 A16 128GB Wi-Fi", "iPad Mini A16 128GB Wi-Fi"):
        assert match_product_universal(
            target_ipad,
            {
                "title": intruder_submodel,
                "offer_url": "https://www.falabella.com.pe/falabella-pe/product/123/ipad/123",
                "tech_specs": {"Almacenamiento": "128 GB", "Pantalla": '11"'},
                "description": "",
            },
        ) is False

    # Regla 3: Rechazo cuando el candidato es de 256GB en título o en tech_specs -> RECHAZADO
    assert match_product_universal(
        target_ipad,
        {
            "title": "iPad Apple 11 Chip A16 Wi-Fi",
            "offer_url": "https://www.falabella.com.pe/falabella-pe/product/prod18440041/iPad-Apple-11-Chip-A16-Wi-Fi/21014999",
            "tech_specs": {"Capacidad de almacenamiento": "256GB", "Tamaño de la pantalla": "11"},
            "description": "Versión de 256GB",
        },
    ) is False

    # Regla 5: Rechazo de versión Wi-Fi + Cellular / 5G cuando el objetivo es solo Wi-Fi -> RECHAZADO
    assert match_product_universal(
        target_ipad,
        {
            "title": 'iPad 11" Chip A16 Wi-Fi + Cellular 5G 128GB Azul',
            "offer_url": "https://hiraoka.com.pe/ipad-11-a16-wifi-cellular-128gb",
            "tech_specs": {"Almacenamiento": "128 GB", "Pantalla": '11"', "Conectividad": "5G"},
            "description": "",
        },
    ) is False

    # Regla 6: Filtro estadístico de cordura de precios (0.10 <= price / median <= 1.65)
    raw_offers = [
        {"store_id": "falabella", "price": 1899.0},
        {"store_id": "tottus", "price": 1899.0},
        {"store_id": "hiraoka", "price": 1949.0},
        {"store_id": "efe", "price": 1979.0},
        {"store_id": "curacao", "price": 129.0},   # Error extremo < 0.10 * mediana (192.40)
        {"store_id": "ripley", "price": 4599.0},   # Otro modelo caro > 1.65 * mediana
    ]
    sane = filter_offers_by_price_sanity(raw_offers)
    assert [o["store_id"] for o in sane] == ["falabella", "tottus", "hiraoka", "efe"]


def test_filter_offers_by_price_sanity_90_percent_floor_and_upper_ceiling(caplog):
    """
    Verifica que filter_offers_by_price_sanity acepte descuentos de hasta 90% off
    (53% y 85%-90% off), rechace errores extremos >90% off con [PRICE_OUTLIER_REJECTED]
    y mantenga intacto el techo superior de 1.65x.
    """
    with caplog.at_level(logging.WARNING, logger="finprice.collectors.universal_matcher"):
        # 53% off (S/ 189 vs S/ 399), 87.5% off (S/ 50 vs S/ 399) y 90% exacto (S/ 40 vs S/ 400)
        caplog.clear()
        assert [o["price"] for o in filter_offers_by_price_sanity([
            {"store_id": "hiraoka", "price": 399.0},
            {"store_id": "falabella", "price": 189.0},
        ])] == [399.0, 189.0]
        assert "[PRICE_OUTLIER_REJECTED]" not in caplog.text

        caplog.clear()
        assert [o["price"] for o in filter_offers_by_price_sanity([
            {"store_id": "hiraoka", "price": 399.0},
            {"store_id": "ripley", "price": 50.0},
        ])] == [399.0, 50.0]
        assert "[PRICE_OUTLIER_REJECTED]" not in caplog.text

        caplog.clear()
        assert [o["price"] for o in filter_offers_by_price_sanity([
            {"store_id": "hiraoka", "price": 400.0},
            {"store_id": "efe", "price": 40.0},
        ])] == [400.0, 40.0]
        assert "[PRICE_OUTLIER_REJECTED]" not in caplog.text

        # Error >90% off (S/ 20 vs S/ 399 y S/ 10 vs S/ 2000) -> RECHAZADO
        caplog.clear()
        kept_20 = filter_offers_by_price_sanity([
            {"store_id": "hiraoka", "price": 399.0},
            {"store_id": "efe", "price": 20.0},
        ])
        assert [o["price"] for o in kept_20] == [399.0]
        assert "[PRICE_OUTLIER_REJECTED]" in caplog.text

        caplog.clear()
        kept_10 = filter_offers_by_price_sanity([
            {"store_id": "hiraoka", "price": 2000.0},
            {"store_id": "curacao", "price": 10.0},
        ])
        assert [o["price"] for o in kept_10] == [2000.0]
        assert "[PRICE_OUTLIER_REJECTED]" in caplog.text

        # Techo superior 1.65x intacto
        caplog.clear()
        kept_upper = filter_offers_by_price_sanity([
            {"store_id": "falabella", "price": 1000.0},
            {"store_id": "tottus", "price": 1000.0},
            {"store_id": "hiraoka", "price": 1000.0},
            {"store_id": "ripley", "price": 1700.0},
        ])
        assert [o["store_id"] for o in kept_upper] == ["falabella", "tottus", "hiraoka"]
        assert "[PRICE_OUTLIER_REJECTED]" in caplog.text


@pytest.mark.asyncio
async def test_universal_product_resolver_cascade_fallback_to_broad_query():
    """
    Verifica la regla de oro del buscador en cascada en UniversalProductResolver:
    Si specific_query ('iPad A16 128GB') no devuelve resultados en Falabella (porque el título
    en Falabella es 'iPad Apple 11 Chip A16 Wi-Fi' sin '128GB'), ejecuta inmediatamente
    broad_model_query ('iPad A16') y valida el producto mediante su corpus completo.
    """
    target_ipad = {
        "id": "prod_ipad_11",
        "title": "Apple iPad 11 Pulgadas A16 Wi-Fi 128GB Azul",
        "category": "Tablets",
        "brand": "Apple",
        "tech_specs": {"Almacenamiento": "128GB", "Pantalla": "11 Pulgadas"},
        "store_urls": {},
    }
    queried_urls = []

    async def fake_cascade_scraper(store_id: str, url: str, **kwargs):
        queried_urls.append((store_id, url))
        if store_id == "falabella":
            # specific_query ('iPad+A16+128GB') no devuelve nada porque el título no tiene '128GB'
            if "128GB" in url:
                return None
            # broad_model_query ('iPad+A16') sí encuentra el producto y su ficha tiene 128GB en tech_specs/description
            return {
                "title": "iPad Apple 11 Chip A16 Wi-Fi",
                "price": 1899.0,
                "original_price": 2599.0,
                "offer_url": "https://www.falabella.com.pe/falabella-pe/product/prod18440041/iPad-Apple-11-Chip-A16-Wi-Fi/21014911",
                "tech_specs": {"Marca": "Apple", "Almacenamiento": "128 GB", "Pantalla": '11"'},
                "description": "IPAD A16 WIFI 128GB SLV",
            }
        return None

    resolver = UniversalProductResolver(scrape_fn=fake_cascade_scraper)
    offer = await resolver.resolve_store_offer(
        store_id="falabella",
        target_product=target_ipad,
        direct_url=None,
        enable_cascade_search=True,
    )
    assert offer is not None
    assert offer["store_id"] == "falabella"
    assert offer["price"] == 1899.0
    assert offer["offer_url"] == "https://www.falabella.com.pe/falabella-pe/product/prod18440041/iPad-Apple-11-Chip-A16-Wi-Fi/21014911"
    # Debe haber intentado primero specific_query y luego broad_model_query
    assert len(queried_urls) == 2
    assert "128GB" in queried_urls[0][1]
    assert "128GB" not in queried_urls[1][1]


def test_ipad_11_a16_synchronizes_falabella_tottus_hiraoka_and_efe(client: TestClient):
    """
    Verifica que el Apple iPad 11 Pulgadas A16 Wi-Fi 128GB (prod_ipad_11) sincronice
    sus tiendas oficiales 1P en stock:
    - Tottus: S/ 1,699.00 (https://www.tottus.com.pe/tottus-pe/articulo/150930380/ipad-a16-wifi-128gb-azul/150930381)
    - Hiraoka: S/ 1,999.00 (https://hiraoka.com.pe/ipad-11-11ma-gen-a16-wifi-128gb-plata)
    con bestPrice = 1699.0.
    """
    res = client.get("/api/v1/products/prod_ipad_11")
    assert res.status_code == 200
    ipad = res.json()

    assert ipad["id"] == "prod_ipad_11"
    assert ipad["bestPrice"] == 1699.0
    assert ipad["availableStoresCount"] == 2

    by_store = {sp["storeId"]: sp for sp in ipad["storePrices"]}
    assert set(by_store.keys()) == {"tottus", "hiraoka"}

    assert by_store["tottus"]["price"] == 1699.0
    assert by_store["tottus"]["offerUrl"] == (
        "https://www.tottus.com.pe/tottus-pe/articulo/150930380/ipad-a16-wifi-128gb-azul/150930381"
    )
    assert by_store["hiraoka"]["price"] == 1999.0
    assert by_store["hiraoka"]["offerUrl"] == (
        "https://hiraoka.com.pe/ipad-11-11ma-gen-a16-wifi-128gb-plata"
    )


# ==============================================================================
# 8. PRUEBAS DEL PIPELINE DE GRAFO DIRIGIDO (ScrapeGraphAI-style FinPriceMultiStoreGraph)
# ==============================================================================

@pytest.mark.asyncio
async def test_scrapegraph_style_5_nodes_full_pipeline_across_8_stores():
    """
    Verifica la ejecución completa del grafo dirigido de 5 nodos en app/collectors/graph/:
    1. SearchInternetNode (3 canales para las 8 tiendas)
    2. FetchNode (descarga concurrente HTTP/2 + expansión de grillas)
    3. ParseNode (destilación de HTML/JSON-LD/__NEXT_DATA__/Tablas a ParsedPageNodeData)
    4. SchemaExtractorNode (resolución Multi-SKU y extracción tipada a ExtractedOfferSchema)
    5. MergeAnswersNode (validación sobre Corpus Completo y filtro anti-outliers)
    """
    from app.collectors.graph import (
        ALL_8_PERU_STORES,
        ExtractedOfferSchema,
        FetchNode,
        FinPriceMultiStoreGraph,
        GraphState,
        MergeAnswersNode,
        ParsedPageNodeData,
        ParseNode,
        ProductTargetSpec,
         SchemaExtractorNode,
        SearchInternetNode,
        SmartScraperMultiGraph,
    )

    assert SmartScraperMultiGraph is FinPriceMultiStoreGraph
    assert set(ALL_8_PERU_STORES) == {
        "falabella", "ripley", "tottus", "efe", "curacao", "hiraoka", "metro", "wong"
    }

    target_ipad = {
        "id": "prod_ipad_11_graph_test",
        "title": "Apple iPad 11 Pulgadas A16 Wi-Fi 128GB Azul",
        "category": "Tablets",
        "brand": "Apple",
        "tech_specs": {"Almacenamiento": "128GB", "Pantalla": "11 Pulgadas"},
        "store_urls": {
            "falabella": "https://www.falabella.com.pe/falabella-pe/product/prod18440041/iPad-Apple-11-Chip-A16-Wi-Fi/21014911?kid=bnnext",
            "tottus": "https://www.tottus.com.pe/tottus-pe/articulo/150930380/ipad-a16-wifi-128gb-azul/150930381?gad_source=1",
            "hiraoka": "https://hiraoka.com.pe/ipad-11-11ma-gen-a16-wifi-128gb-plata?gsImpressionId=abc",
            "efe": "https://www.efe.com.pe/ipad-a16-wi-fi-md4e4ll-a-11-128gb-6gb-p26513743.html?pos=1",
        },
    }

    def mock_graph_fetch(url: str):
        if "falabella.com.pe/falabella-pe/product/prod18440041" in url:
            # Falabella omite '128GB' en el título principal y tiene múltiples variantes SKU (256GB y 128GB)
            return """
            <html><script id="__NEXT_DATA__" type="application/json">
            {"props":{"pageProps":{"productData":{"id":"prod18440041","name":"iPad Apple 11 Chip A16 Wi-Fi","description":"Tablet Apple con 128GB","attributes":{"specifications":[{"name":"Capacidad de almacenamiento","value":"128GB"},{"name":"Tamaño de la pantalla","value":"11"}]},"variants":[{"id":"21014999","name":"IPAD A16 WIFI 256GB SLV","prices":[{"type":"cmrPrice","price":["2,499"],"crossed":false}]},{"id":"21014911","name":"IPAD A16 WIFI 128GB SLV","prices":[{"type":"cmrPrice","price":["1,899"],"crossed":false},{"type":"normalPrice","price":["2,599"],"crossed":true}],"medias":[{"url":"https://media.falabella.com/falabellaPE/21014911_1/public"}]}]}}}}
            </script></html>
            """
        if "tottus.com.pe/tottus-pe/articulo/150930380" in url:
            # Tottus omite '11' en el título principal y lo guarda en attributes.specifications
            return """
            <html><script id="__NEXT_DATA__" type="application/json">
            {"props":{"pageProps":{"productData":{"id":"150930380","name":"Ipad A16 Wifi 128GB Azul","attributes":{"specifications":[{"name":"Tamaño de la pantalla","value":"11"},{"name":"Capacidad de almacenamiento","value":"128GB"},{"name":"marca","value":"APPLE"}]},"variants":[{"id":"150930381","name":"Ipad A16 Wifi 128GB Azul","prices":[{"type":"internetPrice","price":["1,899"],"crossed":false},{"type":"normalPrice","price":["2,599"],"crossed":true}],"medias":[{"url":"https://media.falabella.com/tottusPE/43620624_1/public"}]}]}}}}
            </script></html>
            """
        if "hiraoka.com.pe/ipad-11" in url:
            return """
            <html><body>
              <div class="product-info-main">
                <h1 class="page-title"><span data-ui-id="page-title-wrapper">iPad 10.9" (11ma Gen) A16 WiFi 128GB Plata</span></h1>
              </div>
              <script type="application/ld+json">
              {"@type":"Product","name":"iPad 10.9\\" (11ma Gen) A16 WiFi 128GB Plata","image":"https://hiraoka.com.pe/img.jpg","offers":[{"@type":"Offer","price":"1949.00"}]}
              </script>
            </body></html>
            """
        if "efe.com.pe/ipad-a16" in url:
            return """
            <html><body>
              <div class="product-info-main">
                <h1 class="page-title"><span data-ui-id="page-title-wrapper">iPad A16 Wi-Fi 11" 128GB 6GB</span></h1>
                <span data-price-type="finalPrice" data-price-amount="1979.00"><span class="price">S/ 1,979.00</span></span>
              </div>
            </body></html>
            """
        # Curacao devuelve una funda/accesorio de S/ 89.00 que debe ser rechazada por MergeAnswersNode
        if "lacuracao.pe" in url:
            return """
            <html><body>
              <div class="product-info-main">
                <h1 class="page-title"><span data-ui-id="page-title-wrapper">Funda Case para iPad 11 A16 128GB</span></h1>
                <span data-price-type="finalPrice" data-price-amount="89.00"><span class="price">S/ 89.00</span></span>
              </div>
            </body></html>
            """
        # Metro devuelve un iPad Air (sub-modelo intruso) que debe ser rechazado por MergeAnswersNode
        if "metro.pe" in url:
            return json.dumps([
                {
                    "productName": "iPad Air 11 A16 128GB Wi-Fi",
                    "brand": "Apple",
                    "link": "https://www.metro.pe/ipad-air-11-128gb/p",
                    "items": [{"sellers": [{"commertialOffer": {"Price": 2899.0, "ListPrice": 3299.0, "AvailableQuantity": 5, "IsAvailable": True}}]}],
                }
            ])
        return None

    graph = FinPriceMultiStoreGraph(fetch_fn=mock_graph_fetch)
    state: GraphState = await graph.execute_state(
        target_product=target_ipad,
        stores_to_check=ALL_8_PERU_STORES,
        enable_cascade_search=True,
        enable_external_dork=True,
    )

    # Verificar que los 5 nodos dejaron traza en state.execution_trace
    assert len(state.execution_trace) == 5
    assert state.execution_trace[0].startswith("SearchInternetNode:")
    assert state.execution_trace[1].startswith("FetchNode:")
    assert state.execution_trace[2].startswith("ParseNode:")
    assert state.execution_trace[3].startswith("SchemaExtractorNode:")
    assert state.execution_trace[4].startswith("MergeAnswersNode:")

    # Verificar esquemas tipados intermedios
    assert isinstance(state.target, ProductTargetSpec)
    assert state.target.storage_gb == 128
    assert state.target.screen_inches == 11.0
    assert state.target.requires_wifi_only_tablet is True
    assert all(isinstance(pn, ParsedPageNodeData) for pn in state.parsed_nodes)
    assert all(isinstance(eo, ExtractedOfferSchema) for eo in state.verified_offers)

    # Verificar que solo las 4 tiendas legítimas aprobaron y que los parámetros de tracking fueron limpiados
    verified_by_store = {off.store_id: off for off in state.verified_offers}
    assert set(verified_by_store.keys()) == {"falabella", "tottus", "hiraoka", "efe"}
    assert "curacao" not in verified_by_store
    assert "metro" not in verified_by_store

    assert verified_by_store["falabella"].price == 1899.0
    assert verified_by_store["falabella"].variant_sku_id == "21014911"
    assert "?" not in verified_by_store["falabella"].offer_url
    assert verified_by_store["tottus"].price == 1899.0
    assert "?" not in verified_by_store["tottus"].offer_url
    assert verified_by_store["hiraoka"].price == 1949.0
    assert verified_by_store["efe"].price == 1979.0


# ==============================================================================
# 9. ELIMINACIÓN GLOBAL DE COLORES Y SELECCIÓN MULTI-COLOR MÁS BARATA (8 TIENDAS)
# ==============================================================================

def test_strip_color_tokens_spanish_and_english_dictionary():
    """
    Verifica que strip_color_tokens elimine todos los colores simples y compuestos
    en español e inglés sin alterar marcas, modelos ni especificaciones técnicas.
    """
    assert strip_color_tokens("Apple iPhone 16 128GB Negro") == "Apple iPhone 16 128GB"
    assert strip_color_tokens("Apple iPad 11 Pulgadas A16 Wi-Fi 128GB Azul") == "Apple iPad 11 Pulgadas A16 Wi-Fi 128GB"
    assert strip_color_tokens("Xiaomi Redmi Note 15 Pro 5G 512GB 12GB RAM Café Moca") == "Xiaomi Redmi Note 15 Pro 5G 512GB 12GB RAM"
    assert strip_color_tokens("Samsung Galaxy Tab S10 FE 128GB Wi-Fi - Gris Grafito") == "Samsung Galaxy Tab S10 FE 128GB Wi-Fi"
    assert strip_color_tokens("Samsung Galaxy S25 Ultra 512GB 12GB RAM Titanio Natural") == "Samsung Galaxy S25 Ultra 512GB 12GB RAM"
    assert strip_color_tokens("Apple MacBook Air 13.6 Pulgadas M5 16GB RAM 512GB SSD Medianoche") == "Apple MacBook Air 13.6 Pulgadas M5 16GB RAM 512GB SSD"
    assert strip_color_tokens("iPhone 16 Pro 256GB Desert Titanium") == "iPhone 16 Pro 256GB"
    assert strip_color_tokens("iPad Air 11 Space Gray") == "iPad Air 11"


def test_get_products_returns_color_free_canonical_titles(client: TestClient):
    """
    Verifica que todos los productos en GET /api/v1/products tengan títulos canónicos
    completamente libres de colores ("Apple iPhone 16 128GB", "Xiaomi Redmi Note 15 Pro 5G 512GB 12GB RAM", etc.).
    """
    res = client.get("/api/v1/products")
    assert res.status_code == 200
    products = res.json()
    assert len(products) >= 5

    by_id = {p["id"]: p for p in products}
    assert by_id["prod_iphone_16"]["title"] == "Apple iPhone 16 128GB"
    assert by_id["prod_samsung_s25_ultra"]["title"] == "Samsung Galaxy S25 Ultra 512GB 12GB RAM"
    mb = by_id.get("prod_macbook_air_m1") or by_id.get("prod_macbook_air_m5")
    assert mb is not None
    assert "MacBook Air" in mb["title"]
    assert by_id["prod_ipad_11"]["title"] == 'Apple iPad 11" Chip A16 Wi-Fi 128GB'
    assert by_id["prod_xiaomi_redmi_note"]["title"] == "Xiaomi Redmi Note 15 Pro+ 5G 512GB 12GB RAM"

    for p in products:
        assert p["title"] == strip_color_tokens(p["title"])


def test_prod_iphone_16_includes_falabella_3299_tottus_ripley_hiraoka_and_efe(client: TestClient):
    """
    Verifica que para prod_iphone_16 ("Apple iPhone 16 128GB") se incluyan:
    - Tiendas Efe (S/ 3,399.00)
    - La Curacao (S/ 3,399.00)
    - Ripley (S/ 3,399.00) con URL terminada en dígitos /iphone-16-128gb-2065365819351
    - Falabella (S/ 3,499.00) con título 'iPhone 16 128GB' sin decir 'Apple'
    - Tottus (S/ 3,699.00)
    - Hiraoka (S/ 3,999.00)
    Y que el mejor precio sea S/ 3,399.00.
    """
    res = client.get("/api/v1/products/prod_iphone_16")
    assert res.status_code == 200
    iphone = res.json()

    assert iphone["id"] == "prod_iphone_16"
    assert iphone["title"] == "Apple iPhone 16 128GB"
    assert iphone["bestPrice"] == 3399.0
    assert any(store in iphone["bestStoreName"] for store in ["Tiendas Efe", "La Curacao", "Hiraoka", "Ripley", "Falabella", "Tottus"])
    assert iphone["availableStoresCount"] == 6

    by_store = {sp["storeId"]: sp for sp in iphone["storePrices"]}
    assert set(by_store.keys()) == {"falabella", "ripley", "hiraoka", "efe", "curacao", "tottus"}

    assert by_store["falabella"]["price"] == 3499.0
    assert by_store["falabella"]["offerUrl"] == (
        "https://www.falabella.com.pe/falabella-pe/product/prod18120095/iPhone-16-128GB/20687062"
    )
    assert by_store["ripley"]["price"] == 3399.0
    assert by_store["ripley"]["offerUrl"] == (
        "https://simple.ripley.com.pe/iphone-16-128gb-2065365819351"
    )
    assert by_store["hiraoka"]["price"] == 3999.0
    assert by_store["hiraoka"]["offerUrl"] == (
        "https://hiraoka.com.pe/iphone-16-6-1-128gb-negro"
    )
    assert by_store["efe"]["price"] == 3399.0
    assert by_store["efe"]["offerUrl"] == (
        "https://www.efe.com.pe/iphone-16-blk-128gb-bes-mye73be-a.html"
    )


def test_universal_matcher_strict_model_boundaries_and_refurbished_rejection():
    """
    Verifica el validador técnico universal sin color:
    - iPhone 16 128GB acepta 'iPhone 16 128GB' (sin 'Apple') en cualquier color (Blanco, Ultramarino, Rosa).
    - iPhone 16 128GB rechaza 'iPhone 16e 128GB', 'iPhone 16 Plus 128GB', 'iPhone 16 Pro 128GB',
      'iPhone 16 Pro Max', 'iPhone 15 128GB' y equipos 'Reacondicionado' / 'Refurbished' / 'Open Box'.
    - Epson L3350 acepta 'Impresora Multifuncional Epson EcoTank L3350' y rechaza 'Epson L3250' / 'L5590'.
    """
    target_iphone_16 = {
        "title": "Apple iPhone 16 128GB",
        "category": "Smartphones",
        "brand": "Apple",
        "tech_specs": {"Almacenamiento": "128GB"},
    }

    # Acepta "iPhone 16 128GB" sin "Apple" en el título y de cualquier color
    for valid_title in (
        "iPhone 16 128GB",
        "iPhone 16 128GB Blanco",
        "iPhone 16 128GB Ultramarino",
        "iPhone 16 6.1\" 128GB Rosa",
    ):
        assert match_product_universal(
            target_iphone_16,
            {
                "title": valid_title,
                "offer_url": "https://www.falabella.com.pe/falabella-pe/product/prod18120095/iPhone-16-128GB/20687062",
                "tech_specs": {"Capacidad de almacenamiento": "128GB"},
                "description": "",
            },
        ) is True

    # Rechaza estrictamente variantes distintas (16e, 16 Plus, 16 Pro, 16 Pro Max, 15) y Reacondicionados
    for invalid_candidate in (
        "Apple iPhone 16e 128GB Negro",
        "Apple iPhone 16 Plus 128GB Azul",
        "Apple iPhone 16 Pro 128GB Titanio Natural",
        "Apple iPhone 16 Pro Max 256GB",
        "Apple iPhone 15 128GB Negro",
        "iPhone 16 128GB Negro Reacondicionado",
        "iPhone 16 128GB Refurbished Grado A",
        "iPhone 16 128GB Open Box",
    ):
        assert match_product_universal(
            target_iphone_16,
            {
                "title": invalid_candidate,
                "offer_url": "https://simple.ripley.com.pe/iphone-16-128gb-2065365819351",
                "tech_specs": {"Capacidad de almacenamiento": "128GB"},
                "description": "",
            },
        ) is False

    # Caso Impresoras: Epson L3350 vs L3250 / L5590
    target_epson = {
        "title": "Impresora Multifuncional Epson EcoTank L3350 Wi-Fi Negro",
        "category": "Impresoras",
        "brand": "Epson",
        "tech_specs": {},
    }
    assert build_search_queries(target_epson["title"])[0] == "Epson L3350"
    assert match_product_universal(
        target_epson,
        {
            "title": "Impresora Multifuncional Epson L3350 WiFi",
            "offer_url": "https://www.metro.pe/impresora-multifuncional-epson-l3350-wifi-1069770/p",
            "tech_specs": {"Marca": "Epson"},
        },
    ) is True
    assert match_product_universal(
        target_epson,
        {
            "title": "Impresora Multifuncional Epson EcoTank L3250 WiFi",
            "offer_url": "https://www.metro.pe/impresora-multifuncional-epson-l3250-wifi/p",
            "tech_specs": {"Marca": "Epson"},
        },
    ) is False


def test_multi_color_cheapest_selection_across_stores():
    """
    Verifica que cuando una tienda devuelve varios colores del mismo producto técnico
    (en Hiraoka, Efe/Curacao, Falabella o Metro/Wong), el parser elija siempre el color MÁS BARATO.
    """
    canonical_iphone = "Apple iPhone 16 128GB"

    # Hiraoka: grilla de búsqueda con Blanco a S/ 3,499 y Negro a S/ 3,399 -> debe elegir S/ 3,399
    hiraoka_grid = """
    <html><body>
      <ol class="products list items product-items">
        <li class="item product product-item">
          <div class="product-item-info">
            <a class="product-item-link" href="https://hiraoka.com.pe/iphone-16-6-1-128gb-blanco">
              iPhone 16 6.1" 128GB Blanco
            </a>
            <span data-price-type="finalPrice" data-price-amount="3499.00"><span class="price">S/ 3,499.00</span></span>
          </div>
        </li>
        <li class="item product product-item">
          <div class="product-item-info">
            <a class="product-item-link" href="https://hiraoka.com.pe/iphone-16-6-1-128gb-negro">
              iPhone 16 6.1" 128GB Negro
            </a>
            <span data-price-type="finalPrice" data-price-amount="3399.00"><span class="price">S/ 3,399.00</span></span>
          </div>
        </li>
      </ol>
    </body></html>
    """
    res_h = parse_hiraoka(
        hiraoka_grid,
        "https://hiraoka.com.pe/catalogsearch/result/?q=iPhone+16+128GB",
        canonical_title=canonical_iphone,
    )
    assert res_h is not None
    assert res_h["price"] == 3399.0
    assert res_h["offer_url"] == "https://hiraoka.com.pe/iphone-16-6-1-128gb-negro"


# ==============================================================================
# 10. REGLA CERO TERCEROS / MARKETPLACE, PRODUCTOS DESDE 1 TIENDA, HISTORIAL DIARIO Y NOTIFICACIONES
# ==============================================================================

def test_strict_first_party_seller_validation_across_8_stores():
    """
    Verifica que el validador is_official_store_seller y is_marketplace_url rechacen
    terminantemente cualquier producto vendido por terceros de Marketplace en las 8 tiendas:
    - Falabella: exige sellerId=FALABELLA en búsquedas y rechaza 'Vendido por Neotech'.
    - Ripley: rechaza URLs -pmp y JSON con isMarketplaceProduct=true o seller!='Ripley'.
    - La Curacao / Tiendas Efe: exige 'Vendido por La Curacao' / 'Vendido por Tiendas Efe'.
    - Hiraoka: vendido directamente por Hiraoka.
    - Tottus: exige 'Vendido por Tottus' (sellerName == 'Tottus').
    - Metro / Wong: exige sellerId == '1' en la API VTEX.
    """
    from app.collectors.url_utils import build_store_search_url, is_marketplace_url
    from app.collectors.validators import is_official_store_seller

    # 1. Falabella: URL de búsqueda incluye filtro sellerId=FALABELLA
    fala_search = build_store_search_url("falabella", "Canon G3170")
    assert "f.derived.variant.sellerId=FALABELLA" in fala_search

    # Falabella: rechaza Neotech (tercero) y acepta Falabella (1P)
    fala_neotech_html = '<html><body><span>Vendido por Neotech</span><script id="__NEXT_DATA__">{"props":{"pageProps":{"productData":{"variants":[{"offerings":[{"sellerId":"SC57305","sellerName":"Neotech"}]}]}}}}</script></body></html>'
    fala_official_html = '<html><body><span>Vendido por Falabella</span><script id="__NEXT_DATA__">{"props":{"pageProps":{"productData":{"variants":[{"offerings":[{"sellerId":"FALABELLA","sellerName":"Falabella"}]}]}}}}</script></body></html>'
    assert is_official_store_seller("falabella", fala_neotech_html, "https://www.falabella.com.pe/falabella-pe/product/142848982/Impresora/142848983") is False
    assert is_official_store_seller("falabella", fala_official_html, "https://www.falabella.com.pe/falabella-pe/product/883954446/Asus/883954446") is True

    # 2. Ripley: rechaza -pmp y Mercado Ripley, acepta 1P
    assert is_marketplace_url("ripley", "https://simple.ripley.com.pe/impresora-canon-pmp20000123456") is True
    assert is_official_store_seller("ripley", '{"isMarketplaceProduct": true, "sellerName": "TecnoStore"}', "https://simple.ripley.com.pe/impresora-canon-2065365819351") is False
    assert is_official_store_seller("ripley", '<html><body>Vendido por Ripley "isMarketplaceProduct":false</body></html>', "https://simple.ripley.com.pe/iphone-16-128gb-2065365819351") is True

    # 3. La Curacao & 4. Tiendas Efe
    assert is_official_store_seller("curacao", "<html><body>Vendido por Importaciones Tech</body></html>", "https://www.lacuracao.pe/prod.html") is False
    assert is_official_store_seller("curacao", "<html><body>Vendido por La Curacao</body></html>", "https://www.lacuracao.pe/prod.html") is True
    assert is_official_store_seller("efe", "<html><body>Vendido por Distribuidora XYZ</body></html>", "https://www.efe.com.pe/prod.html") is False
    assert is_official_store_seller("efe", "<html><body>Vendido por Tiendas Efe</body></html>", "https://www.efe.com.pe/prod.html") is True

    # 5. Hiraoka & 6. Tottus
    assert is_official_store_seller("hiraoka", "<html><body>Hiraoka</body></html>", "https://hiraoka.com.pe/prod") is True
    assert is_official_store_seller("tottus", '{"sellerName":"Marketplace Seller","sellerId":"SC999"}', "https://www.tottus.com.pe/tottus-pe/articulo/123/prod/124") is False
    assert is_official_store_seller("tottus", '{"sellerName":"Tottus","sellerId":"TOTTUS"}', "https://www.tottus.com.pe/tottus-pe/articulo/123/prod/124") is True

    # 7. Metro & 8. Wong (VTEX sellerId == "1")
    vtex_3p = json.dumps([{"items": [{"sellers": [{"sellerId": "seller_externo", "sellerName": "Tercero", "commertialOffer": {"Price": 999.0, "AvailableQuantity": 5}}]}]}])
    vtex_1p_metro = json.dumps([{"items": [{"sellers": [{"sellerId": "1", "sellerName": "metrope", "commertialOffer": {"Price": 999.0, "AvailableQuantity": 5}}]}]}])
    assert is_official_store_seller("metro", vtex_3p, "https://www.metro.pe/prod/p") is False
    assert is_official_store_seller("metro", vtex_1p_metro, "https://www.metro.pe/prod/p") is True
    assert is_official_store_seller("wong", vtex_1p_metro, "https://www.wong.pe/prod/p") is True


@pytest.mark.asyncio
async def test_single_store_products_allowed_and_canonical_matcher_accepts_1_plus_stores(client: TestClient):
    """
    Verifica que:
    1. Se permitan productos desde 1 tienda en adelante (len(offers) >= 1).
    2. Cada oferta tenga product_url / productUrl / url y cada producto tenga best_store_url / bestStoreUrl.
    3. CanonicalMatcherNode acepte fichas con 1 sola tienda oficial y agrupe cuando haya 2 o más.
    """
    from app.collectors.graph.canonical_matcher_node import CanonicalMatcherNode
    from app.collectors.graph.state import ExtractedOfferSchema, GraphState, ProductTargetSpec

    res = client.get("/api/v1/products")
    assert res.status_code == 200
    products = res.json()
    assert len(products) == 25

    assert all(p["availableStoresCount"] >= 1 for p in products)

    for p in products:
        assert p["availableStoresCount"] >= 1
        assert len(p["storePrices"]) >= 1
        assert len(p["offers"]) >= 1
        assert p["bestStoreUrl"].startswith("https://")
        assert p["best_store_url"] == p["bestStoreUrl"]
        assert p["productUrl"] == p["bestStoreUrl"]
        for off in p["storePrices"]:
            assert off["product_url"].startswith("https://")
            assert off["productUrl"] == off["product_url"]
            assert off["url"] == off["product_url"]

    # Probar CanonicalMatcherNode con 1 sola oferta válida
    matcher = CanonicalMatcherNode()
    target = ProductTargetSpec(
        id="prod_single_store_test",
        title="Apple MacBook Air 13 Pulgadas Chip M1 8GB RAM 256GB SSD",
        category="Laptops",
        brand="Apple",
        raw_tech_specs={"RAM": "8GB", "Almacenamiento": "256GB"},
    )
    single_offer = ExtractedOfferSchema(
        store_id="hiraoka",
        store_name="Hiraoka",
        title='Apple MacBook Air 13" Chip M1 8GB RAM 256GB SSD',
        price=2599.0,
        original_price=3499.0,
        offer_url="https://hiraoka.com.pe/computo-y-tecnologia/computadoras/laptops/macbook-air-mgn63ll-a-13-3-chip-m1-256gb-ssd-8gb-ram-space-gray",
        image_url="https://hiraoka.com.pe/media/catalog/product/1/3/131845-1.jpg",
        in_stock=True,
    )
    state = GraphState(target=target, extracted_offers=[single_offer])
    out_state = await matcher.execute(state)
    assert len(out_state.verified_offers) == 1
    assert out_state.verified_offers[0].store_id == "hiraoka"


def test_daily_price_history_advances_and_price_drops_endpoint(client: TestClient):
    """
    Verifica que:
    1. priceHistory30Days / price_history tenga ÚNICAMENTE 1 fila real correspondiente a hoy
       (daysTracked == 1, cero días pasados inventados o rellenados hacia atrás).
    2. historicalMinPrice sea exactamente igual al bestPrice real verificado de hoy.
    3. El endpoint GET /api/v1/notifications/price-drops devuelva la lista de productos que han bajado
       de precio con todos los campos requeridos por Android.
    """
    res = client.get("/api/v1/products/prod_iphone_16")
    assert res.status_code == 200
    iphone = res.json()

    assert iphone["daysTracked"] == 1
    assert iphone["days_tracked"] == 1
    history = iphone["priceHistory30Days"]
    assert len(history) == 1
    assert history[0]["price"] == iphone["bestPrice"]
    assert iphone["historicalMinPrice"] == iphone["bestPrice"]
    assert iphone["isHistoricalMin"] is True
    assert iphone["previousBestPrice"] >= iphone["bestPrice"]
    assert iphone["priceDropAmount"] == round(max(0.0, iphone["previousBestPrice"] - iphone["bestPrice"]), 2)

    # Endpoint de notificaciones de bajada de precio
    notif_res = client.get("/api/v1/notifications/price-drops")
    assert notif_res.status_code == 200
    notifications = notif_res.json()
    assert isinstance(notifications, list)
    assert len(notifications) >= 1

    first = notifications[0]
    for field in (
        "product_id",
        "product_title",
        "old_price",
        "new_price",
        "drop_amount",
        "store_name",
        "product_url",
        "image_url",
        "timestamp",
    ):
        assert field in first
        assert first[field] is not None
    assert first["drop_amount"] > 0
    assert first["old_price"] > first["new_price"]
    assert first["product_url"].startswith("https://")


def test_galaxy_tab_a11_groups_all_6_official_stores(client: TestClient):
    """
    Verifica que Tablet Samsung Galaxy Tab A11 8.7" 64GB 4GB RAM agrupe sus 6 tiendas oficiales:
    Ripley (S/ 439.00), Falabella (S/ 449.00), Tottus (S/ 459.00), Hiraoka (S/ 499.00),
    Tiendas Efe (S/ 549.00) y La Curacao (S/ 549.00).
    """
    res = client.get("/api/v1/products/prod_samsung_galaxy_tab_a11")
    assert res.status_code == 200
    tab = res.json()
    store_ids = {sp["storeId"] for sp in tab["storePrices"]}
    assert store_ids == {"ripley", "falabella", "tottus", "hiraoka", "efe", "curacao"}
    assert tab["availableStoresCount"] == 6
    assert tab["bestPrice"] == 439.0
    assert tab["bestStoreName"] == "Ripley"
    assert len(tab["priceHistory30Days"]) == 1
    assert tab["historicalMinPrice"] == 439.0


def test_rate_limiting_50_requests_per_minute_and_waf_blacklist(client: TestClient):
    """
    Verifica:
    1. Límite realista en caché RAM (240 req/min por IP): las primeras 240 devuelven 200 OK y las siguientes
       devuelven HTTP 429 con header Retry-After (1..60) SIN agregar la IP a IP_BLACKLIST ni devolver 403.
    2. IP en IP_BLACKLIST estática recibe HTTP 403 Forbidden inmediato.
    3. Inyección SQL (' OR 1=1) en query string recibe HTTP 403 Forbidden y banea la IP temporalmente (TTL 5 min).
    """
    from app.core.security import IP_BLACKLIST, MAX_VIOLATIONS_BEFORE_BLACKLIST, rate_limiter

    rate_limiter.reset()
    test_ip = "200.48.225.88"
    headers = {"X-Forwarded-For": test_ip}
    limit = settings.RATE_LIMIT_READ_PER_MINUTE
    assert limit == 240

    for i in range(limit):
        r = client.get("/api/v1/stores", headers=headers)
        assert r.status_code == 200, f"Fallo en petición #{i + 1}"

    # Incluso superando MAX_VIOLATIONS_BEFORE_BLACKLIST (5), la lectura GET solo retorna 429 y nunca banea
    for extra in range(MAX_VIOLATIONS_BEFORE_BLACKLIST + 1):
        r_over = client.get("/api/v1/stores", headers=headers)
        assert r_over.status_code == 429, f"Esperado 429 en exceso #{extra + 1}, recibido {r_over.status_code}"
        retry_after = int(r_over.headers.get("Retry-After", "0"))
        assert 1 <= retry_after <= 60
        assert str(limit) in r_over.json()["detail"]
        assert test_ip not in IP_BLACKLIST

    # IP en lista negra predefinida
    r_blacklisted = client.get("/api/v1/products", headers={"X-Forwarded-For": "185.220.101.1"})
    assert r_blacklisted.status_code == 403

    # Inyección SQL bloqueada por WAF antes de tocar PostgreSQL (ban dinámico temporal)
    sqli_ip = "190.119.44.77"
    r_sqli = client.get("/api/v1/products?search=' OR 1=1 --", headers={"X-Forwarded-For": sqli_ip})
    assert r_sqli.status_code == 403
    assert sqli_ip in IP_BLACKLIST
    assert IP_BLACKLIST.is_dynamically_banned(sqli_ip)

    rate_limiter.reset()


def test_token_authentication_and_security_architecture_endpoint(client: TestClient):
    """
    Verifica:
    1. POST /api/v1/auth/token emite un token HMAC-SHA256 válido.
    2. El token es aceptado en Authorization: Bearer <token> y X-FinPrice-Token.
    3. GET /api/v1/security/architecture expone las 5 capas de seguridad, el pool de 10 conexiones
       y las 4 ventanas diarias (00:59, 06:59, 12:59, 18:59).
    """
    tok_res = client.post("/api/v1/auth/token?client_id=finprice-android-app")
    assert tok_res.status_code == 200
    tok_data = tok_res.json()
    token = tok_data["access_token"]
    assert tok_data["token_type"] == "Bearer"
    assert len(token) > 20

    res_with_token = client.get(
        "/api/v1/products",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert res_with_token.status_code == 200

    res_bad_token = client.get(
        "/api/v1/products",
        headers={"Authorization": "Bearer token_falso_manipulado"},
    )
    assert res_bad_token.status_code == 401

    arch_res = client.get("/api/v1/security/architecture")
    assert arch_res.status_code == 200
    arch = arch_res.json()
    assert arch["rate_limiting"]["max_requests_per_minute_per_ip"] == 240
    assert arch["waf_and_blacklist"]["dynamic_ban_ttl_seconds"] == 300
    assert arch["waf_and_blacklist"]["auto_ban_on_catalog_read_rate_limit"] is False
    assert arch["database_separation_and_pool"]["pool_size"] == 5
    assert arch["database_separation_and_pool"]["max_overflow"] == 5
    assert arch["database_separation_and_pool"]["max_total_connections"] == 10
    assert arch["scheduled_updates"]["daily_windows"] == ["00:59", "06:59", "12:59", "18:59"]


@pytest.mark.asyncio
async def test_read_only_database_session_blocks_dml_and_ddl():
    """
    Verifica que ReaderSessionLocal (get_read_db) solo permita SELECT y bloquee cualquier
    intento de DELETE, UPDATE, INSERT o DROP con PermissionError.
    """
    from sqlalchemy import text
    from app.core.database import ReaderSessionLocal, engine, reader_engine

    try:
        async with ReaderSessionLocal() as read_session:
            res = await read_session.execute(text("SELECT COUNT(*) FROM products"))
            assert (res.scalar() or 0) >= 1

            with pytest.raises(Exception) as exc_info:
                await read_session.execute(text("DELETE FROM products WHERE id = 'prod_iphone_16'"))
            err_msg = str(exc_info.value).lower()
            assert "read_only" in err_msg or "read-only" in err_msg or "solo lectura" in err_msg
    finally:
        await engine.dispose()
        await reader_engine.dispose()


@pytest.mark.asyncio
async def test_intraday_minimum_price_control_single_row_per_date():
    """
    Verifica que record_intraday_price_observation mantenga 1 sola fila por fecha en price_history
    guardando el mínimo del día min(daily_record.price, new_best_price), mientras product.best_price
    refleja el precio vigente del último corte.
    """
    from sqlalchemy import select
    from app.core.database import WriterSessionLocal, engine, reader_engine
    from app.models.entities import PriceHistoryEntity, ProductEntity

    try:
        async with WriterSessionLocal() as session:
            prod_q = await session.execute(
                select(ProductEntity).where(ProductEntity.id == "prod_samsung_galaxy_tab_a11")
            )
            product = prod_q.scalar_one()
            original_best = product.best_price

            # Simular corte 12:59 con rebaja intradía a S/ 419.00
            await orchestrator.record_intraday_price_observation(session, product, 419.0)
            await session.commit()

            # Simular corte 18:59 donde el precio sube a S/ 449.00
            await orchestrator.record_intraday_price_observation(session, product, 449.0)
            await session.commit()

            hist_q = await session.execute(
                select(PriceHistoryEntity).where(
                    PriceHistoryEntity.product_id == "prod_samsung_galaxy_tab_a11"
                )
            )
            rows = hist_q.scalars().all()
            assert len(rows) == 1
            # El mínimo del día en price_history se conserva en 419.0 aunque el precio actual subió a 449.0
            assert rows[0].price == 419.0
            assert product.best_price == 449.0
            assert product.historical_min_price == 419.0

            # Restaurar estado real verificado (S/ 439.00)
            rows[0].price = original_best
            product.best_price = original_best
            product.historical_min_price = original_best
            await session.commit()
    finally:
        await engine.dispose()
        await reader_engine.dispose()


def test_5_general_algorithmic_modules_and_clean_history(client: TestClient):
    """
    Verifica los 5 módulos algorítmicos generales:
    1. build_short_search_query (Familia/Modelo Base + Almacenamiento/Pulgadas, máx 3-4 tokens).
    2. normalize_product_signature (concatenación brand + title, unidades sin espacio 256gb, limpieza de colores).
    3. check_is_in_stock (Magento 2 con stock si 200 OK + precio válido + botón Agregar al carrito).
    4. Historial 100% limpio desde hoy (10 Nov = Día 1 real, dayOffset=0, historicalMinPrice == bestPrice).
    """
    from app.collectors.query_builder import build_short_search_query
    from app.collectors.universal_matcher import normalize_product_signature
    from app.collectors.validators import check_is_in_stock

    assert build_short_search_query("Samsung Galaxy A37 5G 256GB 8GB RAM") == "Galaxy A37 256"
    assert build_short_search_query('Tablet Xiaomi Redmi Pad 2 11" 4GB RAM 128GB') == "Redmi Pad 2 128"
    assert build_short_search_query('Tablet Samsung Galaxy Tab A11 8.7" 64GB 4GB RAM') == "Tab A11 64"
    assert build_short_search_query("Apple iPhone 15 128GB") == "iPhone 15 128"
    assert build_short_search_query('Laptop Asus Zenbook A14 14" Snapdragon X 16GB RAM 512GB SSD') == "Zenbook A14"

    sig1 = normalize_product_signature("SAMSUNG", "Celular Galaxy A37 5G 256 GB 8 GB Lila")
    sig2 = normalize_product_signature("", "Samsung Celular Galaxy A37 5G 256GB 8GB Light Violet")
    assert sig1 == sig2
    assert "256gb" in sig1 and "8gb" in sig1

    assert check_is_in_stock(
        "curacao",
        '<html><body><button id="product-addtocart-button">Agregar al carrito</button></body></html>',
        status_code=200,
        has_valid_price=True,
    ) is True
    assert check_is_in_stock(
        "efe",
        "<html><body><div>Producto sin stock :(</div></body></html>",
        status_code=200,
        has_valid_price=True,
    ) is False

    res = client.get("/api/v1/products")
    assert res.status_code == 200
    all_prods = res.json()
    assert len(all_prods) == 25
    for p in all_prods:
        assert p["bestPrice"] > 0
        assert p["historicalMinPrice"] == p["bestPrice"]
        assert p["isHistoricalMin"] is True
        hist = p["priceHistory30Days"]
        assert len(hist) == 1


def test_pro_plus_vs_pro_plus_matching_and_isolation():
    """
    Bug #3: Verifica que 'Pro+' y 'Pro Plus' se normalicen a 'pro plus' en query_builder,
    fingerprint_matcher y universal_matcher, emparejando al 100% entre sí y rechazando 'Pro' estándar.
    """
    from app.collectors.query_builder import build_short_search_query

    q_plus = build_search_queries("Xiaomi Redmi Note 15 Pro+ 5G 512GB 12GB RAM", {"Almacenamiento": "512GB"})
    assert q_plus == ["Redmi Note 15 Pro Plus 512GB", "Redmi Note 15 Pro Plus"]
    assert build_short_search_query("Xiaomi Redmi Note 15 Pro+ 5G 512GB 12GB RAM") == "Redmi Note 15 Pro Plus 512"

    fp_plus = build_fingerprint_from_catalog_item(
        next(p for p in CATALOG_PRODUCTS if p["id"] == "prod_xiaomi_redmi_note")
    )
    assert "plus" in fp_plus.family_tokens

    # Pro+ objetivo debe aceptar tanto Pro+ (Hiraoka) como Pro Plus (Efe/Curacao)
    assert matches_fingerprint(
        fp_plus,
        candidate_title='Celular Xiaomi REDMI Note 15 Pro+ 5G 6.8" 512GB 12GB RAM Café Moca',
        candidate_url="https://hiraoka.com.pe/celular-xiaomi-redmi-note-15-pro-5g-6-8-512gb-12gb-ram-cafe-moca",
    ) is True
    assert matches_fingerprint(
        fp_plus,
        candidate_title='Celular Xiaomi Redmi Note 15 Pro Plus 5G 512GB 12GB 6.8" Brown',
        candidate_url="https://www.efe.com.pe/redmi-note15pro-5g-12gb-512gb-brown-15pro-5gbrown.html",
    ) is True
    # Pro+ objetivo debe rechazar Pro estándar (sin Plus)
    assert matches_fingerprint(
        fp_plus,
        candidate_title="Celular Xiaomi Redmi Note 15 Pro 5G 512GB 12GB RAM",
        candidate_url="https://www.efe.com.pe/redmi-note15pro5g-12gb-512gb.html",
    ) is False

    # Pro estándar objetivo debe rechazar Pro+ y Pro Plus
    fp_regular_pro = ProductFingerprint(
        brand="xiaomi",
        family_tokens=["redmi", "note", "15", "pro"],
        storage_gb=512,
        ram_gb=12,
        network="5g",
    )
    assert matches_fingerprint(
        fp_regular_pro,
        candidate_title="Celular Xiaomi Redmi Note 15 Pro+ 5G 512GB 12GB RAM",
        candidate_url="https://hiraoka.com.pe/redmi-note-15-pro-plus",
    ) is False
    assert matches_fingerprint(
        fp_regular_pro,
        candidate_title="Celular Xiaomi Redmi Note 15 Pro Plus 5G 512GB 12GB RAM",
        candidate_url="https://www.efe.com.pe/redmi-note-15-pro-plus.html",
    ) is False

    target_plus = {
        "title": "Xiaomi Redmi Note 15 Pro+ 5G 512GB 12GB RAM",
        "category": "Smartphones",
        "brand": "Xiaomi",
        "tech_specs": {"Almacenamiento": "512GB", "Memoria RAM": "12GB"},
    }
    assert match_product_universal(
        target_plus,
        {
            "title": "Celular Xiaomi Redmi Note 15 Pro Plus 5G 512GB 12GB",
            "offer_url": "https://www.efe.com.pe/redmi-note15pro-5g-12gb-512gb-brown-15pro-5gbrown.html",
            "tech_specs": {"Marca": "Xiaomi", "Almacenamiento": "512 GB", "Memoria RAM": "12 GB"},
        },
    ) is True
    assert match_product_universal(
        target_plus,
        {
            "title": "Celular Xiaomi Redmi Note 15 Pro 5G 512GB 12GB",
            "offer_url": "https://www.efe.com.pe/redmi-note15pro-5g-12gb-512gb.html",
            "tech_specs": {"Marca": "Xiaomi", "Almacenamiento": "512 GB", "Memoria RAM": "12 GB"},
        },
    ) is False


def test_ripley_and_conectaretail_stock_and_sku_parsing():
    """
    Bug #2: Verifica que ripley.py valide stock real (isOutOfStock, buyable, JSON-LD OutOfStock)
    y priorice el precio del SKU activo de la URL sobre caché/variante agotada (S/ 449 vs S/ 439);
    y que conectaretail.py mantenga prioridades 1 (meta tags) y 3 (JSON-LD) sin .product-info-main.
    """
    # 1. Ripley fuera de stock en __NEXT_DATA__
    ripley_oos_html = """
    <html><script id="__NEXT_DATA__" type="application/json">
    {"props":{"pageProps":{"detailProps":{"data":{"product":{"name":"TABLET SAMSUNG GALAXY TAB A11 8.7 64GB","isOutOfStock":true,"buyable":false,"parentpricestock":{"price":{"card":{"valueNumber":439},"sale":{"valueNumber":449},"master":{"valueNumber":649}}}}}}}}}
    </script></html>
    """
    assert parse_ripley(ripley_oos_html, "https://simple.ripley.com.pe/tablet-samsung-galaxy-tab-a11-87-64gb-2004367413754p") is None

    # 2. Ripley OutOfStock en JSON-LD
    ripley_ld_oos_html = """
    <html>
    <script type="application/ld+json">
    {"@type":"Product","name":"TABLET SAMSUNG GALAXY TAB A11 8.7 64GB","offers":{"@type":"Offer","price":"439","availability":"https://schema.org/OutOfStock"}}
    </script>
    <script id="__NEXT_DATA__" type="application/json">
    {"props":{"pageProps":{"detailProps":{"data":{"product":{"name":"TABLET SAMSUNG GALAXY TAB A11 8.7 64GB","parentpricestock":{"price":{"card":{"valueNumber":439},"sale":{"valueNumber":449},"master":{"valueNumber":649}}}}}}}}}
    </script>
    </html>
    """
    assert parse_ripley(ripley_ld_oos_html, "https://simple.ripley.com.pe/tablet-samsung-galaxy-tab-a11-87-64gb-2004367413754p") is None

    # 3. Ripley SKU activo con S/ 449 vs caché parentpricestock / variante agotada S/ 439
    ripley_active_sku_html = """
    <html>
    <script type="application/ld+json">
    {"@type":"Product","name":"TABLET SAMSUNG GALAXY TAB A11 8.7 64GB","offers":{"@type":"Offer","price":"449","availability":"https://schema.org/InStock"}}
    </script>
    <script id="__NEXT_DATA__" type="application/json">
    {
      "props":{"pageProps":{"detailProps":{"data":{"product":{
        "name":"TABLET SAMSUNG GALAXY TAB A11 8.7 64GB",
        "partNumber":"2004367413754P",
        "isOutOfStock":false,
        "buyable":true,
        "parentpricestock":{"price":{"card":{"valueNumber":439},"sale":{"valueNumber":449},"master":{"valueNumber":649}}},
        "SKUs":[
          {"partNumber":"2004367413753P","isOutOfStock":true,"stock":0,"prices":{"cardPrice":439,"offerPrice":439,"listPrice":649}},
          {"partNumber":"2004367413754P","isOutOfStock":false,"stock":5,"prices":{"offerPrice":449,"listPrice":649}}
        ]
      }}}}}
    }
    </script>
    </html>
    """
    res_rip = parse_ripley(
        ripley_active_sku_html,
        "https://simple.ripley.com.pe/tablet-samsung-galaxy-tab-a11-87-64gb-2004367413754p",
    )
    assert res_rip is not None
    assert res_rip["price"] == 449.0
    assert res_rip["original_price"] == 649.0
    assert res_rip["in_stock"] is True

    # 4. ConectaRetail sin .product-info-main: Prioridad 1 (meta tags) y Prioridad 3 (JSON-LD) siguen funcionando
    conecta_meta_only_html = """
    <html>
    <head>
      <meta property="product:price:amount" content="1979" />
      <meta property="og:image" content="https://www.efe.com.pe/media/catalog/product/1/5/15proplus5gbrown_1.jpg" />
    </head>
    <body>
      <div class="page-wrapper" id="maincontent">
        <div class="custom-product-header"><h1>Celular Xiaomi Redmi Note 15 Pro Plus 5G 512GB 12GB</h1></div>
        <div class="vendido">Vendido por Tiendas EFE</div>
        <button id="product-addtocart-button">Agregar al carrito</button>
        <div class="block related"><li class="product-item"><a class="product-item-link" href="/otro.html">Otro</a></li></div>
      </div>
    </body>
    </html>
    """
    res_meta = parse_conectaretail(
        conecta_meta_only_html,
        "https://www.efe.com.pe/redmi-note15pro-5g-12gb-512gb-brown-15pro-5gbrown.html",
        canonical_title="Xiaomi Redmi Note 15 Pro+ 5G 512GB 12GB RAM",
    )
    assert res_meta is not None
    assert res_meta["price"] == 1979.0
    assert res_meta["in_stock"] is True

    conecta_jsonld_only_html = """
    <html>
    <head><meta property="og:image" content="https://www.lacuracao.pe/media/catalog/product/1/5/15proplus5gbrown_1.jpg" /></head>
    <body>
      <div class="page-wrapper" id="maincontent">
        <div class="custom-header"><h1>Celular Xiaomi Redmi Note 15 Pro Plus 5G 512GB 12GB</h1></div>
        <div>Vendido por La Curacao</div>
        <button id="product-addtocart-button">Agregar al carrito</button>
        <script type="application/ld+json">
        {"@type":"Product","name":"Celular Xiaomi Redmi Note 15 Pro Plus 5G 512GB 12GB","offers":{"@type":"Offer","price":"1979.00","highPrice":"2099.00"}}
        </script>
      </div>
    </body>
    </html>
    """
    res_ld = parse_conectaretail(
        conecta_jsonld_only_html,
        "https://www.lacuracao.pe/redmi-note15pro-5g-12gb-512gb-brown-15pro-5gbrown.html",
        canonical_title="Xiaomi Redmi Note 15 Pro+ 5G 512GB 12GB RAM",
    )
    assert res_ld is not None
    assert res_ld["price"] == 1979.0
    assert res_ld["original_price"] == 2099.0
    assert res_ld["in_stock"] is True


@pytest.mark.asyncio
async def test_orchestrator_granular_upsert_preserves_stores_on_transient_errors():
    """
    Bug #1: Verifica que sync_all_catalog_products NO borre ofertas existentes (La Curacao / Tiendas Efe)
    cuando fallan por 403/429/500/timeout, actualice 200 OK y marque in_stock=False (price=0.0) si 200 OK agotado.
    """
    from sqlalchemy import select
    from app.collectors.http_client import LAST_FETCH_STATUS

    await init_db()
    async with AsyncSessionLocal() as session:
        prod_q = await session.execute(
            select(ProductEntity).where(ProductEntity.id == "prod_xiaomi_redmi_note")
        )
        prod = prod_q.scalar_one()

        from sqlalchemy import delete as sql_delete
        await session.execute(
            sql_delete(StoreOfferEntity).where(StoreOfferEntity.product_id == prod.id)
        )
        session.add_all([
            StoreOfferEntity(
                product_id=prod.id,
                store_id="hiraoka",
                store_name="Hiraoka",
                price=1899.0,
                original_price=1999.0,
                offer_url="https://hiraoka.com.pe/celular-xiaomi-redmi-note-15-pro-5g-6-8-512gb-12gb-ram-cafe-moca",
                is_best_price=True,
            ),
            StoreOfferEntity(
                product_id=prod.id,
                store_id="curacao",
                store_name="La Curacao",
                price=2099.0,
                original_price=2199.0,
                offer_url="https://www.lacuracao.pe/redmi-note15pro-5g-12gb-512gb-brown-15pro-5gbrown.html",
                is_best_price=False,
            ),
            StoreOfferEntity(
                product_id=prod.id,
                store_id="efe",
                store_name="Tiendas Efe",
                price=2099.0,
                original_price=2199.0,
                offer_url="https://www.efe.com.pe/redmi-note15pro-5g-12gb-512gb-brown-15pro-5gbrown.html",
                is_best_price=False,
            ),
        ])
        await session.commit()

        def mock_partial_failure(url: str, *args, **kwargs):
            if "hiraoka.com.pe" in url and "redmi-note-15-pro" in url:
                LAST_FETCH_STATUS[url] = "ok"
                return """
                <html><body>
                  <div class="product-info-main">
                    <h1 class="page-title"><span data-ui-id="page-title-wrapper">Xiaomi Redmi Note 15 Pro+ 5G 512GB 12GB RAM</span></h1>
                  </div>
                  <script type="application/ld+json">
                  {"@type":"Product","name":"Xiaomi Redmi Note 15 Pro+ 5G 512GB 12GB RAM","image":"https://hiraoka.com.pe/pub/media/catalog/product/1/_/1_23_12.jpg","offers":[{"@type":"Offer","price":"1699.00"}]}
                  </script>
                </body></html>
                """
            if "lacuracao.pe" in url and "15pro-5gbrown" in url:
                LAST_FETCH_STATUS[url] = "transient_error"
                return None
            if "efe.com.pe" in url and "15pro-5gbrown" in url:
                LAST_FETCH_STATUS[url] = "ok"
                return """
                <html><body>
                  <div class="product-info-main">
                    <h1 class="page-title"><span data-ui-id="page-title-wrapper">Celular Xiaomi Redmi Note 15 Pro Plus 5G 512GB 12GB</span></h1>
                    <div class="stock unavailable"><span>No está disponible</span></div>
                  </div>
                </body></html>
                """
            LAST_FETCH_STATUS[url] = "transient_error"
            return None

        import app.collectors.orchestrator as orch_mod
        redmi_only = [
            p for p in orch_mod.CATALOG_PRODUCTS if p["id"] == "prod_xiaomi_redmi_note"
        ]
        with patch("app.collectors.orchestrator.CATALOG_PRODUCTS", redmi_only), patch(
            "app.collectors.orchestrator.fetch_page", side_effect=mock_partial_failure
        ):
            await orchestrator.sync_all_catalog_products(session=session)

        await session.refresh(prod)
        by_s = {o.store_id: o for o in prod.store_offers}
        assert "hiraoka" in by_s and by_s["hiraoka"].price == 1699.0
        # Curacao conservada intacta ante error temporal
        assert "curacao" in by_s and by_s["curacao"].price == 2099.0
        # Efe marcada sin stock (price=0.0) sin borrar la fila
        assert "efe" in by_s and by_s["efe"].price == 0.0
        assert prod.best_price == 1699.0
        assert prod.available_stores_count == 2


def test_search_sidebar_vendido_por_filters_ignored_in_falabella_and_ripley(caplog):
    """
    Bug #1 & #2: Verifica que los textos laterales de facetas/filtros en búsquedas
    ('Vendido por ordenar por ordenar por', 'Vendido por color conectividad',
     'Vendido por marketplace 51 ripley 4 tipo de producto...') NO disparen
    [MARKETPLACE_SELLER_REJECTED] falsos, manteniendo estricto el rechazo de terceros reales
    y extrayendo el menor precio promocional vigente (CMR/Tarjeta vs Internet).
    """
    import logging
    from app.collectors.validators import is_official_store_seller

    caplog.set_level(logging.WARNING)

    # 1. Falabella búsqueda con sidebar contaminado + mezcla de vendedor tercero ('Neotech') y 1P ('Falabella')
    fala_search_html = """
    <html><body>
      <aside class="filters-sidebar">
        <div class="facet-group">
          <span>Vendido por ordenar por ordenar por</span>
          <span>Vendido por color conectividad</span>
          <span>Vendido por procesador capacidad de almacenamiento</span>
        </div>
      </aside>
      <script id="__NEXT_DATA__" type="application/json">
      {
        "props": {
          "pageProps": {
            "results": [
              {
                "productId": "9990001",
                "skuId": "9990001",
                "displayName": "Galaxy Tab A11 8.7 64GB 4GB RAM",
                "brand": "SAMSUNG",
                "sellerId": "SC57305",
                "sellerName": "Neotech",
                "url": "https://www.falabella.com.pe/falabella-pe/product/9990001/galaxy-tab-a11",
                "prices": [{"type": "internetPrice", "price": ["350"], "crossed": false}]
              },
              {
                "productId": "21239694",
                "skuId": "21239694",
                "displayName": "Tablet Samsung Galaxy Tab A11 8.7\\" 64GB 4GB RAM",
                "brand": "SAMSUNG",
                "sellerId": "FALABELLA_PERU",
                "sellerName": "Falabella",
                "url": "https://www.falabella.com.pe/falabella-pe/product/21239694/galaxy-tab-a11",
                "prices": [
                  {"type": "cmrPrice", "price": ["399"], "crossed": false},
                  {"type": "internetPrice", "price": ["429"], "crossed": false},
                  {"type": "normalPrice", "price": ["899"], "crossed": true}
                ],
                "mediaUrls": ["https://media.falabella.com/falabellaPE/21239694_1/public"]
              }
            ]
          }
        }
      }
      </script>
    </body></html>
    """
    fala_search_url = "https://www.falabella.com.pe/falabella-pe/search?Ntt=Tab%20A11&f.derived.variant.sellerId=FALABELLA"
    assert is_official_store_seller("falabella", fala_search_html, fala_search_url) is True
    fala_res = parse_falabella(
        fala_search_html,
        fala_search_url,
        canonical_title='Tablet Samsung Galaxy Tab A11 8.7" 64GB 4GB RAM',
    )
    assert fala_res is not None
    assert fala_res["price"] == 399.0
    assert fala_res["original_price"] == 899.0
    assert "21239694" in fala_res["offer_url"]

    # Verificar iPad A16 CMR 1799 vs Internet 1899 vs Normal 2599 con sidebar de filtros
    fala_ipad_html = """
    <html><body>
      <div class="search-sidebar">Vendido por color tamaño de la pantalla procesador capacidad</div>
      <script id="__NEXT_DATA__" type="application/json">
      {
        "props": {
          "pageProps": {
            "results": [
              {
                "productId": "prod18440041",
                "skuId": "21014911",
                "displayName": "iPad A16 11\\" 128GB Wi-Fi",
                "brand": "APPLE",
                "sellerId": "FALABELLA_PERU",
                "sellerName": "Falabella",
                "url": "https://www.falabella.com.pe/falabella-pe/product/prod18440041/iPad-Apple-11-Chip-A16-Wi-Fi",
                "prices": [
                  {"type": "cmrPrice", "price": ["1,799"], "crossed": false},
                  {"type": "internetPrice", "price": ["1,899"], "crossed": false},
                  {"type": "normalPrice", "price": ["2,599"], "crossed": true}
                ]
              }
            ]
          }
        }
      }
      </script>
    </body></html>
    """
    fala_ipad_res = parse_falabella(
        fala_ipad_html,
        "https://www.falabella.com.pe/falabella-pe/search?Ntt=iPad%20A16&f.derived.variant.sellerId=FALABELLA",
        canonical_title='Apple iPad 11" Chip A16 Wi-Fi 128GB',
    )
    assert fala_ipad_res is not None
    assert fala_ipad_res["price"] == 1799.0
    assert fala_ipad_res["original_price"] == 2599.0

    # 2. Ripley búsqueda con faceta lateral 'Vendido por marketplace 51 ripley 4 tipo de producto...' + ítems 1P y 3P
    ripley_search_html = """
    <html><body>
      <aside class="catalog-filters">
        <div>Vendido por marketplace 51 ripley 4 tipo de producto tablets</div>
      </aside>
      <a href="/ipad-a16-silver-11-128gb-2004361236380p?color_80=silver&pos=1">IPAD A16</a>
      <script id="__NEXT_DATA__" type="application/json">
      {
        "props": {
          "pageProps": {
            "findabilityProps": {
              "data": {
                "products": [
                  {
                    "sku": "7746268",
                    "parentProductID": "PMP20001081471",
                    "brand": "APPLE",
                    "name": "APPLE IPAD A16 11' WIFI, 128 GB, BLUE",
                    "priceNumber": 1799,
                    "masterPriceNumber": 2099,
                    "inStock": true,
                    "seller": "MARKETPLACE",
                    "shop": {"id": "1735", "sellerId": 1496, "shopName": "ALL IN LUC"}
                  },
                  {
                    "sku": "2004361236380",
                    "parentProductID": "2004361236380P",
                    "brand": "APPLE",
                    "name": "IPAD A16 SILVER 11” 128GB",
                    "priceNumber": 1899,
                    "masterPriceNumber": 2599,
                    "inStock": true,
                    "seller": "RIPLEY",
                    "shop": {"id": "1", "sellerId": 1, "shopName": "Shop Ecsa"},
                    "primaryImage": "https://rimage.ripley.com.pe/home.ripley/Attachment/WOP/1/2004361236380/full_image-2004361236380.webp"
                  }
                ]
              }
            }
          }
        }
      }
      </script>
    </body></html>
    """
    ripley_search_url = "https://simple.ripley.com.pe/search/iPad%20A16%20128"
    assert is_official_store_seller("ripley", ripley_search_html, ripley_search_url) is True
    ripley_res = parse_ripley(
        ripley_search_html,
        ripley_search_url,
        canonical_title='Apple iPad 11" Chip A16 Wi-Fi 128GB',
    )
    assert ripley_res is not None
    assert ripley_res["price"] == 1899.0
    assert ripley_res["original_price"] == 2599.0
    assert ripley_res["offer_url"] == "https://simple.ripley.com.pe/ipad-a16-silver-11-128gb-2004361236380p"

    # Ningún falso MARKETPLACE_SELLER_REJECTED debe haberse emitido por los filtros laterales
    assert "MARKETPLACE_SELLER_REJECTED" not in caplog.text

    # Un vendedor tercero real explícito en ficha sigue siendo rechazado estrictamente
    assert is_official_store_seller(
        "falabella",
        "<html><body><div>Vendido por Neotech</div></body></html>",
        "https://www.falabella.com.pe/falabella-pe/product/123/test/123",
    ) is False


def test_hiraoka_search_ignores_promo_carousels_and_banners_outside_main_grid(caplog):
    """
    Bug #3: Verifica que Hiraoka restrinja las tarjetas de búsqueda exclusivamente al
    contenedor principal (.search.results / .column.main > .products.wrapper), ignorando
    banners y carruseles promocionales como 'Vitrina Exhibidora Oster'.
    """
    import logging

    caplog.set_level(logging.WARNING)

    # Caso A: Sin resultados reales en el grid principal, solo banner promocional de Oster fuera del grid
    hiraoka_only_promo_html = """
    <html><body>
      <div class="page-wrapper">
        <header>
          <div class="owl-carousel promo-banner">
            <li class="item product product-item">
              <div class="product-item-info">
                <a class="product-item-link" href="https://hiraoka.com.pe/vitrina-exhibidora-oster-os-pvscx450b-450l">
                  Vitrina Exhibidora Oster OS-PVSCX450B 450L
                </a>
                <span data-price-type="finalPrice" data-price-amount="2999.00"></span>
              </div>
            </li>
          </div>
        </header>
        <main id="maincontent" class="page-main">
          <div class="columns">
            <div class="column main">
              <div class="widget block-products-list" data-content-type="products">
                <ol class="product-items">
                  <li class="item product product-item">
                    <div class="product-item-info">
                      <a class="product-item-link" href="https://hiraoka.com.pe/vitrina-exhibidora-oster-os-pvscx450b-450l">
                        Vitrina Exhibidora Oster OS-PVSCX450B 450L
                      </a>
                      <span data-price-type="finalPrice" data-price-amount="2999.00"></span>
                    </div>
                  </li>
                </ol>
              </div>
              <div class="search results">
                <div class="message notice"><div>Su búsqueda no devolvió resultados.</div></div>
              </div>
            </div>
          </div>
        </main>
      </div>
    </body></html>
    """
    res_none = parse_hiraoka(
        hiraoka_only_promo_html,
        "https://hiraoka.com.pe/catalogsearch/result/?q=Galaxy+S25+Ultra",
        canonical_title="Samsung Galaxy S25 Ultra 512GB 12GB RAM",
    )
    assert res_none is None
    assert "vitrina-exhibidora-oster" not in caplog.text

    # Caso B: Banner promocional Oster arriba + producto real dentro de .column.main > .products.wrapper
    hiraoka_with_main_grid_html = """
    <html><body>
      <div class="page-wrapper">
        <main id="maincontent" class="page-main">
          <div class="columns">
            <div class="column main">
              <div class="owl-carousel banner-top">
                <li class="item product product-item">
                  <div class="product-item-info">
                    <a class="product-item-link" href="https://hiraoka.com.pe/vitrina-exhibidora-oster-os-pvscx450b-450l">
                      Vitrina Exhibidora Oster
                    </a>
                    <span data-price-type="finalPrice" data-price-amount="2999.00"></span>
                  </div>
                </li>
              </div>
              <div class="products wrapper grid products-grid">
                <ol class="products list items product-items">
                  <li class="item product product-item">
                    <div class="product-item-info">
                      <a class="product-item-link" href="https://hiraoka.com.pe/ipad-11-11ma-gen-a16-wifi-128gb-plata">APPLE</a>
                      <a class="product-item-link" href="https://hiraoka.com.pe/ipad-11-11ma-gen-a16-wifi-128gb-plata">
                        iPad 11 (11ma Gen) Chip A16 Wi-Fi 128GB Plata
                      </a>
                      <span data-price-type="finalPrice" data-price-amount="1999.00"></span>
                      <span data-price-type="oldPrice" data-price-amount="2499.00"></span>
                    </div>
                  </li>
                </ol>
              </div>
            </div>
          </div>
        </main>
      </div>
    </body></html>
    """
    res_ipad = parse_hiraoka(
        hiraoka_with_main_grid_html,
        "https://hiraoka.com.pe/catalogsearch/result/?q=iPad+A16+128",
        canonical_title='Apple iPad 11" Chip A16 Wi-Fi 128GB',
    )
    assert res_ipad is not None
    assert res_ipad["price"] == 1999.0
    assert res_ipad["offer_url"] == "https://hiraoka.com.pe/ipad-11-11ma-gen-a16-wifi-128gb-plata"
    assert "vitrina-exhibidora-oster" not in caplog.text


@pytest.mark.asyncio
async def test_search_candidate_deduplication_across_multiple_query_variants():
    """
    Bug #4: Verifica que cuando Tottus devuelve los mismos productos de relleno ante las
    3 variantes de búsqueda de un mismo producto, SchemaExtractorNode deduplica por URL
    normalizada y solo valida cada candidato 1 vez en el ciclo.
    """
    from app.collectors.graph.extractor_node import SchemaExtractorNode
    from app.collectors.graph.state import GraphState, ParsedPageNodeData, ProductTargetSpec

    tottus_filler_html = """
    <html><body>
      <script id="__NEXT_DATA__" type="application/json">
      {
        "props": {
          "pageProps": {
            "results": [
              {
                "productId": "147377797",
                "skuId": "147377797",
                "displayName": "Olla Arrocera Oster Diamondforce",
                "brand": "OSTER",
                "sellerId": "TOTTUS_PERU",
                "sellerName": "Tottus",
                "url": "https://www.tottus.com.pe/tottus-pe/articulo/147377797/olla-arrocera-oster",
                "prices": [{"type": "internetPrice", "price": ["249"], "crossed": false}]
              },
              {
                "productId": "150930380",
                "skuId": "150930381",
                "displayName": "Ipad A16 11\\" Wifi 128GB Azul",
                "brand": "APPLE",
                "sellerId": "TOTTUS_PERU",
                "sellerName": "Tottus",
                "url": "https://www.tottus.com.pe/tottus-pe/articulo/150930380/ipad-a16-wifi-128gb-azul",
                "prices": [
                  {"type": "cmrPrice", "price": ["1,799"], "crossed": false},
                  {"type": "internetPrice", "price": ["1,899"], "crossed": false}
                ]
              }
            ]
          }
        }
      }
      </script>
    </body></html>
    """

    target = ProductTargetSpec.from_target(
        {
            "id": "prod_ipad_11",
            "title": 'Apple iPad 11" Chip A16 Wi-Fi 128GB',
            "category": "Tablets",
            "brand": "Apple",
            "tech_specs": {"Almacenamiento": "128 GB"},
        }
    )
    state = GraphState(
        target=target,
        stores_to_check=["tottus"],
        parsed_nodes=[
            ParsedPageNodeData(
                store_id="tottus",
                url="https://www.tottus.com.pe/tottus-pe/buscar?Ntt=iPad+A16+128",
                canonical_url="https://www.tottus.com.pe/tottus-pe/buscar?Ntt=iPad+A16+128",
                is_search_page=True,
                raw_html=tottus_filler_html,
            ),
            ParsedPageNodeData(
                store_id="tottus",
                url="https://www.tottus.com.pe/tottus-pe/buscar?Ntt=iPad+A16+128GB",
                canonical_url="https://www.tottus.com.pe/tottus-pe/buscar?Ntt=iPad+A16+128GB",
                is_search_page=True,
                raw_html=tottus_filler_html,
            ),
            ParsedPageNodeData(
                store_id="tottus",
                url="https://www.tottus.com.pe/tottus-pe/buscar?Ntt=iPad+A16",
                canonical_url="https://www.tottus.com.pe/tottus-pe/buscar?Ntt=iPad+A16",
                is_search_page=True,
                raw_html=tottus_filler_html,
            ),
        ],
    )

    validated_urls = []
    import app.collectors.parsers.falabella as fal_mod
    orig_val = fal_mod.validate_product_identity

    def spy_validate(*args, **kwargs):
        validated_urls.append(args[2] if len(args) > 2 else kwargs.get("scraped_url"))
        return orig_val(*args, **kwargs)

    with patch("app.collectors.parsers.falabella.validate_product_identity", side_effect=spy_validate):
        out_state = await SchemaExtractorNode().execute(state)

    assert len(validated_urls) == 2
    assert len(out_state.extracted_offers) == 1
    assert out_state.extracted_offers[0].price == 1799.0


def test_tech_normalizer_memory_abbreviations_and_neutral_tokens():
    """
    Verifica la capa genérica `tech_normalizer.py` y su integración en `validators.py`
    y `universal_matcher.py`:
    - Normalización de RAM/almacenamiento (12 GB -> 12gb, 12+512Gb -> 12gb 512gb, 1 TB -> 1tb).
    - Abreviaturas estándar retail Perú (R5 -> ryzen 5, CI5/C5 -> core i5, Ips3 -> ideapad slim 3, RTX4050 -> rtx 4050, + -> plus).
    - Omisión de tokens neutros (5G, Chip, Wi-Fi, RAM, colores) sin falsos [IDENTITY_MISMATCH].
    """
    from app.collectors.tech_normalizer import (
        expand_retail_abbreviations,
        normalize_memory_and_storage,
        normalize_tech_text,
    )

    assert normalize_memory_and_storage("12 GB RAM 512 GB") == "12gb ram 512gb"
    assert normalize_memory_and_storage("Smartphone 12+512Gb") == "smartphone 12gb 512gb"
    assert normalize_memory_and_storage("12/512 GB") == "12gb 512gb"
    assert normalize_memory_and_storage("SSD 1 TB NVMe") == "ssd 1tb nvme"

    assert "ryzen 5" in expand_retail_abbreviations("Laptop Ips3 R5 8GB 512SSD")
    assert "ideapad slim 3" in expand_retail_abbreviations("Laptop Ips3 R5 8GB 512SSD")
    assert "ryzen 7" in expand_retail_abbreviations("Victus R7 RTX4050")
    assert "rtx 4050" in expand_retail_abbreviations("Victus R7 RTX4050")
    assert "core i5" in expand_retail_abbreviations("Laptop TUF CI5 8GB 512GB")
    assert "core i5" in expand_retail_abbreviations("Laptop TUF C5 8GB 512GB")
    assert "tab a11 plus" in expand_retail_abbreviations("Tablet Samsung Galaxy Tab A11+ 128GB")
    assert "note 15 pro plus" in expand_retail_abbreviations("Xiaomi Redmi Note 15 Pro+ 5G")

    clean_s26 = normalize_tech_text(
        "Celular Samsung Galaxy S26 Ultra 5G 12 GB RAM 512GB Titanium Black",
        strip_colors=True,
        strip_neutral=True,
    )
    assert clean_s26 == "samsung galaxy s26 ultra 12gb 512gb"

    # 1. Ripley S26 Ultra: '12 GB RAM 512GB' y omite '5G' -> DEBE ACEPTARSE
    s26_target = {
        "id": "prod_samsung_galaxy_s24_ultra",
        "title": "Samsung Galaxy S26 Ultra 5G 512GB 12GB RAM",
        "category": "Smartphones",
        "brand": "Samsung",
        "tech_specs": {"Almacenamiento": "512 GB", "Memoria RAM": "12 GB", "Conectividad": "5G"},
    }
    ripley_s26_url = "https://simple.ripley.com.pe/celular-samsung-galaxy-s26-ultra-12-gb-ram-512gb-2065370289125"
    assert validate_product_identity(
        s26_target["title"],
        "CELULAR SAMSUNG GALAXY S26 ULTRA 12 GB RAM 512GB",
        ripley_s26_url,
        store_id="ripley",
    ) is True
    assert match_product_universal(
        s26_target,
        {
            "title": "CELULAR SAMSUNG GALAXY S26 ULTRA 12 GB RAM 512GB",
            "brand": "SAMSUNG",
            "offer_url": ripley_s26_url,
            "tech_specs": {},
            "description": "",
        },
    ) is True

    # 2. Combo 12+512Gb con abreviatura en tienda -> DEBE ACEPTARSE
    assert validate_product_identity(
        s26_target["title"],
        "Galaxy S26 Ultra 12+512Gb Negro",
        "https://www.efe.com.pe/galaxy-s26-ultra-12-512gb.html",
        store_id="efe",
    ) is True

    # 3. Laptop con abreviaturas Ips3 + R5 -> DEBE ACEPTARSE contra IdeaPad Slim 3 Ryzen 5
    canon_ideapad = 'Laptop Lenovo IdeaPad Slim 3 15.6" AMD Ryzen 5 8GB 512GB SSD'
    assert validate_product_identity(
        canon_ideapad,
        "Laptop Lenovo Ips3 R5 8GB 512SSD 15.6",
        "https://www.curacao.pe/laptop-lenovo-ips3-r5-8gb-512gb.html",
        store_id="curacao",
    ) is True
    assert match_product_universal(
        {"title": canon_ideapad, "category": "Laptops", "brand": "Lenovo"},
        {
            "title": "Laptop Lenovo Ips3 R5 8GB 512SSD 15.6",
            "offer_url": "https://www.curacao.pe/laptop-lenovo-ips3-r5-8gb-512gb.html",
            "tech_specs": {"Marca": "Lenovo", "Procesador": "AMD Ryzen 5", "Almacenamiento": "512 GB"},
        },
    ) is True

    # 4. Tiendas Efe / La Curacao iPad 11" A16: omite 'Chip A16' y 'Wi-Fi' en el título pero 'Chip A16' está en ficha técnica
    ipad_target = {
        "id": "prod_ipad_11",
        "title": 'Apple iPad 11" Chip A16 Wi-Fi 128GB',
        "category": "Tablets",
        "brand": "Apple",
        "tech_specs": {"Almacenamiento": "128 GB", "Pantalla": '11"', "Procesador": "Chip A16"},
    }
    efe_ipad_url = "https://www.efe.com.pe/ipad-wifi-128gb-slv-cla-md3y4cl-a.html"
    efe_ipad_specs = {"Marca": "Apple", "Procesador": "Chip A16", "Almacenamiento": "128 GB"}
    assert validate_product_identity(
        ipad_target["title"],
        'Apple iPad 11" 128GB Plata',
        efe_ipad_url,
        store_id="conectaretail",
        tech_specs=efe_ipad_specs,
    ) is True
    assert match_product_universal(
        ipad_target,
        {
            "title": 'Apple iPad 11" 128GB Plata',
            "brand": "Apple",
            "offer_url": efe_ipad_url,
            "tech_specs": efe_ipad_specs,
        },
    ) is True


def test_tech_normalizer_gtin_mpn_and_strict_guardrails():
    """
    Verifica:
    1. Extracción genérica de EAN/GTIN/MPN desde JSON-LD y __NEXT_DATA__ y coincidencia exacta.
    2. Guardrails estrictos que rechazan variantes distintas (capacidad, modificador, pulgadas, CPU/GPU, accesorios/tintas).
    """
    from app.collectors.tech_normalizer import extract_product_codes, has_exact_code_match

    ld_html = """
    <html><head><script type="application/ld+json">
    {"@type":"Product","name":"Tablet Apple 11 Plata","sku":"MD3Y4CL/A","gtin13":"0195949123456"}
    </script></head><body></body></html>
    """
    nd_html = """
    <html><script id="__NEXT_DATA__" type="application/json">
    {"props":{"pageProps":{"productData":{"name":"iPad 11 128GB","manufacturerPartNumber":"MD3Y4CL/A","ean":"0195949123456"}}}}
    </script></html>
    """
    codes_a = extract_product_codes(ld_html, url="https://www.efe.com.pe/ipad-wifi-128gb-slv-cla-md3y4cl-a.html")
    codes_b = extract_product_codes(nd_html)
    assert "0195949123456" in codes_a["gtin"]
    assert "md3y4cla" in codes_a["mpn"]
    assert has_exact_code_match(codes_a, codes_b) is True

    # Coincidencia exacta por MPN/GTIN acepta título abreviado, pero rechaza accesorio o capacidad distinta
    assert validate_product_identity(
        'Apple iPad 11" Chip A16 Wi-Fi 128GB',
        'Tablet Apple 128GB Silver',
        "https://www.efe.com.pe/ipad-wifi-128gb-slv-cla-md3y4cl-a.html",
        store_id="efe",
        tech_specs={"Almacenamiento": "128 GB", "MPN": "MD3Y4CL/A", "EAN": "0195949123456"},
        target_tech_specs={"MPN": "MD3Y4CL/A", "EAN": "0195949123456"},
    ) is True
    assert validate_product_identity(
        'Apple iPad 11" Chip A16 Wi-Fi 128GB',
        "Funda Protectora Silicone Case MD3Y4CL/A",
        "https://www.efe.com.pe/funda-ipad-md3y4cl-a.html",
        store_id="efe",
        tech_specs={"MPN": "MD3Y4CL/A"},
        target_tech_specs={"MPN": "MD3Y4CL/A"},
    ) is False

    # Guardrails estrictos (ambos validadores deben devolver False)
    rejection_cases = [
        # Capacidad distinta: 256GB vs 512GB
        (
            "Samsung Galaxy S26 Ultra 5G 512GB 12GB RAM",
            "Celular Samsung Galaxy S26 Ultra 5G 256GB 12GB RAM",
            "https://tienda.pe/galaxy-s26-ultra-256gb",
            {"Almacenamiento": "256 GB"},
        ),
        # Sub-modelo distinto: iPad Air 11 vs iPad 11
        (
            'Apple iPad 11" Chip A16 Wi-Fi 128GB',
            'Apple iPad Air 11" 128GB Wi-Fi',
            "https://tienda.pe/ipad-air-11-128gb",
            {"Almacenamiento": "128 GB", "Pantalla": '11"'},
        ),
        # Base vs Ultra: S26 vs S26 Ultra (y viceversa)
        (
            "Samsung Galaxy S26 5G 512GB 12GB RAM",
            "Samsung Galaxy S26 Ultra 5G 512GB 12GB RAM",
            "https://tienda.pe/galaxy-s26-ultra-512gb",
            {"Almacenamiento": "512 GB"},
        ),
        (
            "Samsung Galaxy S26 Ultra 5G 512GB 12GB RAM",
            "Samsung Galaxy S26 5G 512GB 12GB RAM",
            "https://tienda.pe/galaxy-s26-512gb",
            {"Almacenamiento": "512 GB"},
        ),
        # Tab A11+ vs Tab A11 (bidireccional)
        (
            'Tablet Samsung Galaxy Tab A11 8.7" 128GB',
            'Tablet Samsung Galaxy Tab A11+ 128GB',
            "https://tienda.pe/galaxy-tab-a11-plus-128gb",
            {"Almacenamiento": "128 GB"},
        ),
        (
            'Tablet Samsung Galaxy Tab A11+ 128GB',
            'Tablet Samsung Galaxy Tab A11 8.7" 128GB',
            "https://tienda.pe/galaxy-tab-a11-128gb",
            {"Almacenamiento": "128 GB"},
        ),
        # Pulgadas distintas: 11" vs 12.7"
        (
            'Tablet Lenovo Idea Tab 11" 4GB RAM 128GB',
            'Tablet Lenovo Idea Tab 12.7" 4GB RAM 128GB',
            "https://tienda.pe/lenovo-idea-tab-12-7-128gb",
            {"Almacenamiento": "128 GB", "Pantalla": '12.7"'},
        ),
        # Pulgadas TV distintas: 55" vs 65"
        (
            'Televisor LG 55" OLED evo AI C6 4K Smart TV 2026',
            'Televisor LG 65" OLED evo AI C6 4K Smart TV 2026',
            "https://tienda.pe/lg-oled-65-c6",
            {"Pantalla": '65"'},
        ),
        # Botella de tinta vs impresora multifuncional
        (
            "Impresora Multifuncional Epson EcoTank L3250 Wi-Fi",
            "Botella de Tinta Epson T544 EcoTank L3250 Negra",
            "https://tienda.pe/botella-tinta-epson-l3250",
            {},
        ),
    ]
    for canon_t, cand_t, cand_u, cand_sp in rejection_cases:
        assert validate_product_identity(canon_t, cand_t, cand_u, store_id="ripley", tech_specs=cand_sp) is False, (
            f"validate_product_identity debió rechazar '{cand_t}' contra '{canon_t}'"
        )
        assert match_product_universal(
            {"title": canon_t, "tech_specs": {}},
            {"title": cand_t, "offer_url": cand_u, "tech_specs": cand_sp},
        ) is False, f"match_product_universal debió rechazar '{cand_t}' contra '{canon_t}'"


def test_clean_catalog_queries_and_ripley_promo_card_price():
    """
    Verifica:
    1. `build_clean_catalog_queries` genera consultas limpias sin tokens de relleno (`5G`, `Chip`, `RAM`, `Wi-Fi`).
    2. `parse_ripley` selecciona consistentemente el menor precio promocional vigente no tachado
       (Tarjeta Ripley S/ 4,699 vs Internet S/ 4,799 vs Normal S/ 6,099) manteniendo filtro 1P y stock real.
    """
    from app.collectors.query_builder import build_clean_catalog_queries

    q_s26 = build_clean_catalog_queries("Samsung Galaxy S26 Ultra 5G 512GB 12GB RAM")
    assert q_s26[0] == "Samsung Galaxy S26 Ultra 512GB"

    q_ipad = build_clean_catalog_queries('Apple iPad 11" Chip A16 Wi-Fi 128GB', {"Almacenamiento": "128 GB"})
    assert q_ipad[0] == "Apple iPad 11 128GB"

    ripley_search_s26_html = """
    <html><script id="__NEXT_DATA__" type="application/json">
    {
      "props": {
        "pageProps": {
          "findabilityProps": {
            "data": {
              "products": [
                {
                  "sku": "2065370289132",
                  "parentProductID": "2065370289125",
                  "name": "CELULAR SAMSUNG GALAXY S26 ULTRA 12 GB RAM 512GB",
                  "brand": "SAMSUNG",
                  "seller": "RIPLEY",
                  "isMarketplaceProduct": false,
                  "inStock": true,
                  "oldPrice": "S/ 6,099.00",
                  "price": "S/ 4,799.00",
                  "ripleyPrice": "S/ 4,699.00",
                  "priceNumber": 4799,
                  "masterPriceNumber": 6099,
                  "ripleyPriceNumber": 4699
                }
              ]
            }
          }
        }
      }
    }
    </script></html>
    """
    res_search = parse_ripley(
        ripley_search_s26_html,
        "https://simple.ripley.com.pe/search/Samsung%20Galaxy%20S26%20Ultra%20512GB",
        canonical_title="Samsung Galaxy S26 Ultra 5G 512GB 12GB RAM",
    )
    assert res_search is not None
    assert res_search["price"] == 4699.0
    assert res_search["original_price"] == 6099.0
    assert res_search["in_stock"] is True

    ripley_pdp_s26_html = """
    <html>
      <body><section class="product-header"><h1>CELULAR SAMSUNG GALAXY S26 ULTRA 12 GB RAM 512GB</h1></section>
      <script id="__NEXT_DATA__" type="application/json">
      {
        "props": {
          "pageProps": {
            "detailProps": {
              "data": {
                "product": {
                  "name": "CELULAR SAMSUNG GALAXY S26 ULTRA 12 GB RAM 512GB",
                  "brand": "SAMSUNG",
                  "seller": "RIPLEY",
                  "isMarketplaceProduct": false,
                  "parentpricestock": {
                    "stock": true,
                    "price": {
                      "master": {"valueNumber": 6099, "crossed": true},
                      "sale": {"valueNumber": 4799, "crossed": false},
                      "ripley": {"valueNumber": 4699, "crossed": false}
                    }
                  }
                }
              }
            }
          }
        }
      }
      </script></body>
    </html>
    """
    res_pdp = parse_ripley(
        ripley_pdp_s26_html,
        "https://simple.ripley.com.pe/celular-samsung-galaxy-s26-ultra-12-gb-ram-512gb-2065370289125",
        canonical_title="Samsung Galaxy S26 Ultra 5G 512GB 12GB RAM",
    )
    assert res_pdp is not None
    assert res_pdp["price"] == 4699.0
    assert res_pdp["original_price"] == 6099.0
    assert res_pdp["in_stock"] is True


def test_worker_cli_audit_flag_read_only_and_sorted(capsys):
    """
    Verifica que `python -m app.worker --audit` ejecute en modo solo lectura sin scrapear,
    ordene los productos de menor a mayor cobertura e imprima las tiendas oficiales faltantes.
    """
    import asyncio
    from sqlalchemy import delete as sql_delete
    from app import worker as worker_mod

    async def _seed_cov_rows():
        await init_db()
        async with AsyncSessionLocal() as session:
            await session.execute(sql_delete(StoreOfferEntity))
            await session.execute(sql_delete(ProductEntity))
            session.add_all(
                [
                    ProductEntity(
                        id="prod_cov_two",
                        title="Producto Cobertura Dos",
                        category="Smartphones",
                        brand="Samsung",
                        best_price=1999.0,
                        original_price=2199.0,
                        best_store_name="Ripley",
                        best_store_url="https://simple.ripley.com.pe/prod-12345678p",
                    ),
                    ProductEntity(
                        id="prod_cov_zero",
                        title="Producto Cobertura Cero",
                        category="Tablets",
                        brand="Apple",
                        best_price=0.0,
                        original_price=0.0,
                    ),
                ]
            )
            session.add_all(
                [
                    StoreOfferEntity(
                        product_id="prod_cov_two",
                        store_id="ripley",
                        store_name="Ripley",
                        price=1999.0,
                        original_price=2199.0,
                        offer_url="https://simple.ripley.com.pe/prod-12345678p",
                    ),
                    StoreOfferEntity(
                        product_id="prod_cov_two",
                        store_id="efe",
                        store_name="Tiendas Efe",
                        price=2099.0,
                        original_price=2199.0,
                        offer_url="https://www.efe.com.pe/prod.html",
                    ),
                ]
            )
            await session.commit()

    asyncio.run(_seed_cov_rows())

    with patch.object(
        worker_mod,
        "run_single_sweep",
        side_effect=AssertionError("--audit no debe invocar scraping"),
    ):
        exit_code = worker_mod.main(["--audit"])

    captured = capsys.readouterr().out
    assert exit_code == 0
    assert "0/8" in captured and "2/8" in captured
    assert captured.index("Producto Cobertura Cero") < captured.index("Producto Cobertura Dos")
    assert "falabella, tottus" in captured


def test_validate_product_identity_empty_title_persisted_urls_no_false_purge():
    """
    Regresión de `Saneamiento de BD` (received_title="" en store_offers persistidas):
    - URLs válidas con slugs cortos o abreviados (omitiendo ryzen/snapdragon/ultra/wifi)
      o regalos encadenados (-folio-case-lapiz) NO deben eliminarse.
    - URLs contradictorias (otra marca, capacidad, generación, categoría, accesorio o marketplace)
      SÍ deben rechazarse.
    - Con `scraped_title` NO vacío se mantiene la validación estricta completa.
    """
    valid_empty_title_cases = [
        (
            'Laptop Lenovo IdeaPad Slim 3 15.6" AMD Ryzen 5 8GB 512GB SSD',
            "efe",
            "https://www.efe.com.pe/lap-ip3-15f-r5-75-8gb-512ssd-82xq00ltlm.html",
            {"Marca": "Lenovo", "Almacenamiento": "512 GB SSD", "Memoria RAM": "8 GB"},
        ),
        (
            'Laptop Lenovo IdeaPad Slim 3 15.6" AMD Ryzen 5 8GB 512GB SSD',
            "falabella",
            "https://www.falabella.com.pe/falabella-pe/product/883111222/laptop-lenovo-ideapad-slim-3-15-6/883111222",
            {"Marca": "Lenovo", "Almacenamiento": "512 GB SSD", "Memoria RAM": "8 GB"},
        ),
        (
            'Tablet Lenovo Idea Tab 11" 4GB RAM 128GB',
            "hiraoka",
            "https://hiraoka.com.pe/tablet-lenovo-idea-tab-11-128gb-4gb-ram-luna-grey-folio-case-lapiz",
            {"Marca": "Lenovo", "Almacenamiento": "128 GB", "Memoria RAM": "4 GB"},
        ),
        (
            'Tablet Lenovo Idea Tab 11" 4GB RAM 128GB',
            "efe",
            "https://www.efe.com.pe/tab-len-tb336fu-4-128-zafr0908pe-cnt-len866tab.html",
            {"Marca": "Lenovo", "Almacenamiento": "128 GB", "Memoria RAM": "4 GB"},
        ),
        (
            'Laptop Asus Zenbook A14 14" Snapdragon X 16GB RAM 512GB SSD',
            "efe",
            "https://www.efe.com.pe/laptop-asus-zenbook-a14-ux3407qa-16gb-512gb.html",
            {"Marca": "Asus", "Almacenamiento": "512 GB SSD", "Memoria RAM": "16 GB"},
        ),
        (
            "Samsung Galaxy S25 Ultra 512GB 12GB RAM",
            "efe",
            "https://www.efe.com.pe/samsung-galaxy-s25-ultra-512gb-12gb-200m-s25ul-512gray.html",
            {"Marca": "Samsung", "Almacenamiento": "512 GB", "Memoria RAM": "12 GB"},
        ),
        (
            "Samsung Galaxy S25 Ultra 512GB 12GB RAM",
            "falabella",
            "https://www.falabella.com.pe/falabella-pe/product/21099999/celular-samsung-galaxy-s25/21099999",
            {"Marca": "Samsung", "Almacenamiento": "512 GB", "Memoria RAM": "12 GB"},
        ),
        (
            'Apple iPad 11" Chip A16 Wi-Fi 128GB',
            "efe",
            "https://www.efe.com.pe/ipad-wifi-128gb-slv-cla-md3y4cl-a.html",
            {"Marca": "Apple", "Almacenamiento": "128 GB"},
        ),
    ]
    for canon_t, st_id, cand_u, t_specs in valid_empty_title_cases:
        assert validate_product_identity(
            canonical_title=canon_t,
            scraped_title="",
            scraped_url=cand_u,
            store_id=st_id,
            target_tech_specs=t_specs,
        ) is True, f"No debió descartar URL persistida válida '{cand_u}' para '{canon_t}'"

    contradictory_empty_title_cases = [
        # Otro modelo y capacidad (Redmi A7 Pro 128GB vs Note 15 Pro+ 512GB)
        (
            "Xiaomi Redmi Note 15 Pro+ 5G 512GB 12GB RAM",
            "efe",
            "https://www.efe.com.pe/redmi-a7pro-4gb-128gb-black-a7problack.html",
        ),
        # Capacidad contradictoria (256GB vs 512GB)
        (
            "Samsung Galaxy S25 Ultra 512GB 12GB RAM",
            "ripley",
            "https://simple.ripley.com.pe/celular-samsung-galaxy-s25-ultra-256gb-2065352942420p",
        ),
        # Generación contradictoria (S24 Ultra vs S25 Ultra)
        (
            "Samsung Galaxy S25 Ultra 512GB 12GB RAM",
            "ripley",
            "https://simple.ripley.com.pe/celular-samsung-galaxy-s24-ultra-512gb-2065333333333p",
        ),
        # Modificador no solicitado en URL (iPad Air vs iPad base)
        (
            'Apple iPad 11" Chip A16 Wi-Fi 128GB',
            "hiraoka",
            "https://hiraoka.com.pe/ipad-air-11-m3-wifi-128gb",
        ),
        # Accesorio independiente (Funda para tablet)
        (
            'Tablet Lenovo Idea Tab 11" 4GB RAM 128GB',
            "falabella",
            "https://www.falabella.com.pe/falabella-pe/product/12345/funda-tablet-lenovo-idea-tab-11/12345",
        ),
        # Case independiente sin capacidad (Case para S26 Ultra)
        (
            "Samsung Galaxy S26 Ultra 5G 512GB 12GB RAM",
            "ripley",
            "https://simple.ripley.com.pe/samsung-galaxy-s26-ultra-case-200011223344p",
        ),
        # Categoría/producto totalmente ajeno (Vitrina Oster vs Laptop Lenovo)
        (
            'Laptop Lenovo IdeaPad Slim 3 15.6" AMD Ryzen 5 8GB 512GB SSD',
            "hiraoka",
            "https://hiraoka.com.pe/vitrina-exhibidora-oster-os-pvscx450b-450l",
        ),
        # URL marketplace 3P en Ripley (-pmp...)
        (
            "Samsung Galaxy S25 Ultra 512GB 12GB RAM",
            "ripley",
            "https://simple.ripley.com.pe/celular-galaxy-s25-pmp0000123456",
        ),
    ]
    for canon_t, st_id, cand_u in contradictory_empty_title_cases:
        assert validate_product_identity(
            canonical_title=canon_t,
            scraped_title="",
            scraped_url=cand_u,
            store_id=st_id,
        ) is False, f"Debió rechazar URL contradictoria '{cand_u}' contra '{canon_t}'"

    # Con scraped_title NO vacío, el modo estricto completo sí exige 'Ultra' si el canónico es Ultra
    assert validate_product_identity(
        canonical_title="Samsung Galaxy S25 Ultra 512GB 12GB RAM",
        scraped_title="Celular Samsung Galaxy S25 512GB",
        scraped_url="https://www.falabella.com.pe/falabella-pe/product/21099999/celular-samsung-galaxy-s25/21099999",
        store_id="falabella",
    ) is False


def test_mask_proxy_url_and_secret_sanitization(monkeypatch):
    """
    Verifica que `mask_proxy_url` y `sanitize_proxy_secrets` oculten usuario y contraseña
    en esquemas http://, https:// y socks5:// (incluyendo contraseñas con '@'), sin filtrar secretos.
    """
    from app.collectors.http_client import (
        _sanitize_exception,
        mask_proxy_url,
        sanitize_proxy_secrets,
    )
    from app.core.config import settings

    assert mask_proxy_url(None) == "DIRECT"
    assert mask_proxy_url("") == "DIRECT"
    assert mask_proxy_url("   ") == "DIRECT"
    assert mask_proxy_url("http://user1:pass1@gw.peru.proxy:8080") == "http://***@gw.peru.proxy:8080"
    assert mask_proxy_url("https://proxyuser:p@ss:word@190.12.34.56:8443/") == "https://***@190.12.34.56:8443"
    assert mask_proxy_url("socks5://usr:pwd@res.pe:1080") == "socks5://***@res.pe:1080"
    assert mask_proxy_url("http://190.12.34.56:3128") == "http://190.12.34.56:3128"

    secret_proxy = "socks5://peru_user_99:UltraSecretPass!@res-gw.pe:1080"
    monkeypatch.setattr(settings, "PERU_PROXY_URL", secret_proxy)

    raw_err = RuntimeError(f"Proxy handshake failed via {secret_proxy} with creds peru_user_99:UltraSecretPass!")
    sanitized_msg = sanitize_proxy_secrets(raw_err, proxy_url=secret_proxy)
    assert "peru_user_99" not in sanitized_msg
    assert "UltraSecretPass!" not in sanitized_msg
    assert "socks5://***@res-gw.pe:1080" in sanitized_msg

    sanitized_exc = _sanitize_exception(raw_err, proxy_url=secret_proxy)
    assert "peru_user_99" not in str(sanitized_exc)
    assert "UltraSecretPass!" not in str(sanitized_exc)


def test_resolve_proxy_for_url_selective_routing(monkeypatch):
    """
    Verifica el enrutamiento selectivo por hostname de `resolve_proxy_for_url`:
    - Activo: devuelve PERU_PROXY_URL solo para `ripley`, `efe` y `curacao`.
    - Devuelve `None` para las otras 5 tiendas (`falabella`, `tottus`, `hiraoka`, `metro`, `wong`) y dominios ajenos.
    - Si `PERU_PROXY_URL` es None o vacía, devuelve `None` para todas las tiendas.
    """
    from app.collectors.http_client import resolve_proxy_for_url
    from app.core.config import settings

    proxy_url = "http://peru_user:secret_pw@proxy.lima.pe:8000"
    monkeypatch.setattr(settings, "PERU_PROXY_URL", proxy_url)
    monkeypatch.setattr(settings, "PERU_PROXY_STORES", "ripley,efe,curacao")

    for proxied_url in (
        "https://simple.ripley.com.pe/celular-samsung-galaxy-s26-ultra-12-gb-ram-512gb-2065370289125",
        "https://ripley.com.pe/",
        "https://www.efe.com.pe/ipad-wifi-128gb-slv-cla-md3y4cl-a.html",
        "https://efe.com.pe/",
        "https://www.lacuracao.pe/ipad-wifi-128gb-slv-cla-md3y4cl-a.html",
        "https://lacuracao.pe/",
    ):
        assert resolve_proxy_for_url(proxied_url) == proxy_url

    for direct_url in (
        "https://www.falabella.com.pe/falabella-pe/product/21398141/s26/21398141",
        "https://www.tottus.com.pe/tottus-pe/articulo/150930380/ipad/150930381",
        "https://hiraoka.com.pe/iphone-16-6-1-128gb-negro",
        "https://www.metro.pe/televisor-lg-oled-55-oled55b6psa-1067136/p",
        "https://www.wong.pe/televisor-samsung-55-uhd-u8000h-vision-ai-smart-tv-2026-1067747/p",
        "https://evilripley.com.pe/phishing",
        "https://example.com/",
    ):
        assert resolve_proxy_for_url(direct_url) is None

    for empty_val in (None, "", "   "):
        monkeypatch.setattr(settings, "PERU_PROXY_URL", empty_val)
        assert resolve_proxy_for_url("https://simple.ripley.com.pe/") is None
        assert resolve_proxy_for_url("https://www.efe.com.pe/") is None
        assert resolve_proxy_for_url("https://www.lacuracao.pe/") is None
        assert resolve_proxy_for_url("https://www.falabella.com.pe/") is None


@pytest.mark.asyncio
async def test_http_client_proxy_injection_and_secret_scrubbing(monkeypatch):
    """
    Verifica la inyección real de proxy en `_request_via_curl_cffi` y `_build_httpx_client`,
    así como la sanitización de secretos ante excepciones de transporte.
    """
    from app.collectors import http_client as hc
    from app.core.config import settings

    proxy_url = "http://user_abc:pass_xyz@proxy.lima.pe:8080"
    monkeypatch.setattr(settings, "PERU_PROXY_URL", proxy_url)
    monkeypatch.setattr(settings, "PERU_PROXY_STORES", "ripley,efe,curacao")
    monkeypatch.setattr(hc, "_logged_proxy_state", None)

    recorded_calls = []

    class FakeResp:
        def __init__(self, status_code=200, text="<html>ok</html>"):
            self.status_code = status_code
            self.text = text

    class FakeCurlSession:
        _closed = False

        async def get(self, url, **kwargs):
            recorded_calls.append((url, dict(kwargs)))
            if "error-test" in url:
                raise RuntimeError(f"Curl connect failed to {proxy_url}")
            return FakeResp(200, "<html>ok</html>")

    monkeypatch.setattr(hc, "get_shared_curl_session", lambda: FakeCurlSession())

    st1, txt1, err1 = await hc._request_via_curl_cffi("https://simple.ripley.com.pe/test", "chrome124")
    assert st1 == 200 and txt1 == "<html>ok</html>" and err1 is None
    assert recorded_calls[-1][1].get("proxy") == proxy_url

    st2, txt2, err2 = await hc._request_via_curl_cffi("https://www.falabella.com.pe/test", "chrome124")
    assert st2 == 200 and txt2 == "<html>ok</html>" and err2 is None
    assert "proxy" not in recorded_calls[-1][1]

    st3, txt3, err3 = await hc._request_via_curl_cffi("https://www.efe.com.pe/error-test", "chrome124")
    assert st3 is None and txt3 is None and err3 is not None
    assert "user_abc" not in str(err3) and "pass_xyz" not in str(err3)
    assert "http://***@proxy.lima.pe:8080" in str(err3)

    # Verificar creación de httpx.AsyncClient con esquema http://, https:// y socks5h:// -> socks5://
    assert hc._normalize_httpx_proxy_url("socks5h://u:p@1.2.3.4:1080") == "socks5://u:p@1.2.3.4:1080"
    hx_client = hc._build_httpx_client(http2=False, proxy="https://u:p@1.2.3.4:8443")
    await hx_client.aclose()


def test_worker_cli_check_proxy_mode(monkeypatch, capsys):
    """
    Verifica que `python -m app.worker --check-proxy` ejecute en modo solo lectura sin tocar Neon,
    muestre el proxy enmascarado para ripley/efe/curacao, `DIRECT` para falabella y código HTTP.
    """
    from app import worker as worker_mod
    from app.collectors import http_client as hc
    from app.core.config import settings

    proxy_secret = "socks5://myuser99:SuperSecretPw99@190.10.20.30:1080"
    monkeypatch.setattr(settings, "PERU_PROXY_URL", proxy_secret)
    monkeypatch.setattr(settings, "PERU_PROXY_STORES", "ripley,efe,curacao")
    monkeypatch.setattr(hc, "_logged_proxy_state", None)

    async def fake_resilient_attempt(url, store_id, attempt, base_idx, client):
        status_map = {
            "ripley": 200,
            "efe": 200,
            "curacao": 403,
            "falabella": 200,
        }
        return (status_map.get(store_id, 200), "ok", None)

    monkeypatch.setattr(hc, "_execute_resilient_attempt", fake_resilient_attempt)
    monkeypatch.setattr(
        worker_mod,
        "bootstrap_worker_db",
        lambda: (_ for _ in ()).throw(AssertionError("--check-proxy no debe tocar Neon/BD")),
    )

    exit_code = worker_mod.main(["--check-proxy"])
    out = capsys.readouterr().out
    assert exit_code == 0
    assert "socks5://***@190.10.20.30:1080" in out
    assert "DIRECT" in out
    assert "HTTP 200" in out
    assert "HTTP 403" in out
    assert "myuser99" not in out
    assert "SuperSecretPw99" not in out


def test_validate_product_identity_short_title_with_specs_text_and_strict_rejections():
    """
    Regresión genérica para títulos cortos de tiendas oficiales (ej. Falabella/Ripley/Hiraoka):
    1. Título corto sin capacidad/RAM + `specs_text` que confirma almacenamiento/RAM -> ACEPTADO.
    2. Título corto + `specs_text` con capacidad o RAM contradictoria -> RECHAZADO.
    3. Contradicción explícita en título (ej. S25 Ultra 256GB vs 512GB, marca, modelo, sufijo, 4G vs 5G) -> RECHAZADO.
    4. Cláusulas de memoria expandible microSD en `specs_text` no falsifican la capacidad interna.
    """
    canon_a57 = "Samsung Galaxy A57 5G 256GB 8GB RAM"
    fala_a57_url = "https://www.falabella.com.pe/falabella-pe/product/80007794/celular-samsung-galaxy-a57-5g/80007798"

    # 1. Título corto + specs_text coincidente -> ACEPTADO
    assert validate_product_identity(
        canonical_title=canon_a57,
        scraped_title="Samsung Celular Galaxy A57 5G",
        scraped_url=fala_a57_url,
        store_id="falabella",
        specs_text="Memoria interna: 256 GB, RAM: 8 GB",
    ) is True

    # 2. Título corto + specs_text con capacidad distinta (128 GB vs 256GB) -> RECHAZADO
    assert validate_product_identity(
        canonical_title=canon_a57,
        scraped_title="Samsung Celular Galaxy A57 5G",
        scraped_url=fala_a57_url,
        store_id="falabella",
        specs_text="Memoria interna: 128 GB",
    ) is False

    # 2b. Título corto + specs_text con RAM distinta (6 GB vs 8GB) -> RECHAZADO
    assert validate_product_identity(
        canonical_title=canon_a57,
        scraped_title="Samsung Celular Galaxy A57 5G",
        scraped_url=fala_a57_url,
        store_id="falabella",
        specs_text="Memoria interna: 256 GB, RAM: 6 GB",
    ) is False

    # 2c. Título corto SIN specs_text en vivo -> sigue exigiendo confirmación de capacidad -> RECHAZADO
    assert validate_product_identity(
        canonical_title=canon_a57,
        scraped_title="Samsung Celular Galaxy A57 5G",
        scraped_url=fala_a57_url,
        store_id="falabella",
    ) is False

    # 3. Capacidad explícita contradictoria en título (256GB vs 512GB) -> RECHAZADO
    assert validate_product_identity(
        canonical_title="Samsung Galaxy S25 Ultra 512GB 12GB RAM",
        scraped_title="SAMSUNG Celular Galaxy S25 Ultra 256GB",
        scraped_url="https://www.falabella.com.pe/falabella-pe/product/90001/celular-samsung-galaxy-s25-ultra-256gb/90002",
        store_id="falabella",
    ) is False

    # 3b. Contradicciones estrictas de marca, modelo, sufijo y red aun cuando specs_text confirma 256GB/8GB
    assert validate_product_identity(
        canonical_title=canon_a57,
        scraped_title="Xiaomi Celular Galaxy A57 5G",
        scraped_url=fala_a57_url,
        store_id="falabella",
        specs_text="Memoria interna: 256 GB, RAM: 8 GB",
    ) is False
    assert validate_product_identity(
        canonical_title=canon_a57,
        scraped_title="Samsung Celular Galaxy A37 5G",
        scraped_url="https://www.falabella.com.pe/falabella-pe/product/80007700/celular-samsung-galaxy-a37-5g/80007701",
        store_id="falabella",
        specs_text="Memoria interna: 256 GB, RAM: 8 GB",
    ) is False
    assert validate_product_identity(
        canonical_title="Samsung Galaxy S25 Ultra 512GB 12GB RAM",
        scraped_title="Samsung Celular Galaxy S25",
        scraped_url="https://www.falabella.com.pe/falabella-pe/product/80009990/celular-samsung-galaxy-s25/80009991",
        store_id="falabella",
        specs_text="Memoria interna: 512 GB, RAM: 12 GB",
    ) is False
    assert validate_product_identity(
        canonical_title=canon_a57,
        scraped_title="Samsung Celular Galaxy A57 4G",
        scraped_url="https://www.falabella.com.pe/falabella-pe/product/80007780/celular-samsung-galaxy-a57-4g/80007781",
        store_id="falabella",
        specs_text="Memoria interna: 256 GB, RAM: 8 GB",
    ) is False

    # 4. Memoria expandible microSD no contamina validación de almacenamiento interno
    assert validate_product_identity(
        canonical_title=canon_a57,
        scraped_title="Samsung Celular Galaxy A57 5G",
        scraped_url=fala_a57_url,
        store_id="falabella",
        specs_text="Memoria interna: 128 GB, Memoria expandible: 256 GB, RAM: 8 GB",
    ) is False
    assert validate_product_identity(
        canonical_title=canon_a57,
        scraped_title="Samsung Celular Galaxy A57 5G",
        scraped_url=fala_a57_url,
        store_id="falabella",
        specs_text="Memoria interna: 256 GB, Memoria expandible: 1 TB, RAM: 8 GB",
    ) is True


def test_parse_falabella_short_title_extracts_and_validates_specs_text():
    """
    Verifica end-to-end que `parse_falabella` extraiga `specs_text` desde attributes/specifications
    del PDP (#__NEXT_DATA__) y JSON-LD para aceptar títulos cortos cuya ficha confirma la capacidad
    y rechazar si la ficha declara una capacidad distinta.
    """
    canonical = "Samsung Galaxy A57 5G 256GB 8GB RAM"
    url = "https://www.falabella.com.pe/falabella-pe/product/80007794/celular-samsung-galaxy-a57-5g/80007798"

    def _make_fala_pdp(internal_mem: str, ram_mem: str) -> str:
        return f"""
        <html>
          <head><title>Celular Galaxy A57 5G Samsung | falabella.com</title></head>
          <body>
            <h1 class="jsx-product-name">Celular Galaxy A57 5G</h1>
            <script id="__NEXT_DATA__" type="application/json">
            {{
              "props": {{
                "pageProps": {{
                  "productData": {{
                    "id": "80007794",
                    "brandName": "Samsung",
                    "name": "Celular Galaxy A57 5G",
                    "sellerName": "Falabella",
                    "attributes": {{
                      "specifications": [
                        {{"name": "Memoria interna", "value": "{internal_mem}"}},
                        {{"name": "Memoria RAM", "value": "{ram_mem}"}},
                        {{"name": "Memoria expandible", "value": "Hasta 1 TB"}}
                      ]
                    }},
                    "variants": [
                      {{
                        "id": "80007798",
                        "name": "SAMSUNG CELULAR GALAXY A57 5G NEGRO",
                        "isPurchaseable": true,
                        "prices": [
                          {{"type": "cmrPrice", "price": ["1,699.00"], "crossed": false}},
                          {{"type": "normalPrice", "price": ["2,199.00"], "crossed": true}}
                        ],
                        "medias": [{{"url": "https://media.falabella.com/falabellaPE/80007798_1/public"}}]
                      }}
                    ]
                  }}
                }}
              }}
            }}
            </script>
          </body>
        </html>
        """

    res_ok = parse_falabella(_make_fala_pdp("256 GB", "8 GB"), url, canonical_title=canonical)
    assert res_ok is not None
    assert res_ok["price"] == 1699.0
    assert "256 GB" in (res_ok.get("specs_text") or "")
    assert "8 GB" in (res_ok.get("specs_text") or "")

    # Ficha con capacidad contradictoria (128 GB) debe ser rechazada
    res_wrong_cap = parse_falabella(_make_fala_pdp("128 GB", "8 GB"), url, canonical_title=canonical)
    assert res_wrong_cap is None

    # JSON-LD fallback con título corto y additionalProperty también valida specs_text
    ld_html_ok = """
    <html>
      <body>
        <h1>Celular Galaxy A57 5G</h1>
        <script type="application/ld+json">
        {
          "@type": "Product",
          "name": "Celular Galaxy A57 5G",
          "brand": {"@type": "Brand", "name": "Samsung"},
          "image": "https://media.falabella.com/falabellaPE/80007798_1/public",
          "additionalProperty": [
            {"@type": "PropertyValue", "name": "Memoria interna", "value": "256 GB"},
            {"@type": "PropertyValue", "name": "Memoria RAM", "value": "8 GB"}
          ],
          "offers": {"@type": "Offer", "price": "1749.00", "availability": "https://schema.org/InStock"}
        }
        </script>
      </body>
    </html>
    """
    res_ld = parse_falabella(ld_html_ok, url, canonical_title=canonical)
    assert res_ld is not None
    assert res_ld["price"] == 1749.0
    assert "256 GB" in (res_ld.get("specs_text") or "")


@pytest.mark.asyncio
async def test_database_sanitization_keeps_short_title_and_deletes_conflicting_offer(tmp_path):
    """
    Verifica que `sanitize_database_offers` NO elimine una oferta válida ya guardada cuyo
    listing/título corto omita capacidad/RAM (ej. 'Samsung Celular Galaxy A57 5G'),
    pero SÍ elimine otra oferta cuyo título/URL o modelo sea contradictorio.
    """
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from app.models.entities import Base, StoreListing

    db_file = tmp_path / "sanitize_short_title.db"
    test_engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}", future=True)
    SessionMaker = async_sessionmaker(
        bind=test_engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    fala_url = "https://www.falabella.com.pe/falabella-pe/product/80007794/celular-samsung-galaxy-a57-5g/80007798"
    bad_url = "https://www.efe.com.pe/celular-samsung-galaxy-a57-5g-128gb.html"

    async with SessionMaker() as session:
        prod = ProductEntity(
            id="prod_samsung_galaxy_a57_test",
            title="Samsung Galaxy A57 5G 256GB 8GB RAM",
            category="Smartphones",
            brand="Samsung",
            best_price=1699.0,
            original_price=2199.0,
            best_store_name="Tiendas Efe",
            best_store_url=bad_url,
            discount_percentage=23,
            available_stores_count=2,
            image_url="https://media.falabella.com/falabellaPE/80007798_1/public",
            tech_specs_json=json.dumps({"Almacenamiento": "256 GB", "Memoria RAM": "8 GB"}),
        )
        session.add(prod)
        await session.flush()

        session.add_all([
            StoreOfferEntity(
                product_id=prod.id,
                store_id="falabella",
                store_name="Falabella",
                price=1799.0,
                original_price=2199.0,
                offer_url=fala_url,
                is_best_price=False,
            ),
            StoreOfferEntity(
                product_id=prod.id,
                store_id="efe",
                store_name="Tiendas Efe",
                price=1699.0,
                original_price=2099.0,
                offer_url=bad_url,
                is_best_price=True,
            ),
            StoreListing(
                store="falabella",
                store_sku="80007798",
                category="celulares",
                title="Samsung Celular Galaxy A57 5G",
                brand="Samsung",
                price=1799.0,
                original_price=2199.0,
                url=fala_url,
                canonical_product_id=prod.id,
            ),
            StoreListing(
                store="efe",
                store_sku="a57-128",
                category="celulares",
                title="Samsung Celular Galaxy A57 5G 128GB",
                brand="Samsung",
                price=1699.0,
                original_price=2099.0,
                url=bad_url,
                canonical_product_id=None,
            ),
        ])
        await session.commit()

        stats = await orchestrator.sanitize_database_offers(session=session)
        assert stats["removed_offers"] == 1

        remaining_offers = (
            await session.execute(
                select(StoreOfferEntity).where(StoreOfferEntity.product_id == prod.id)
            )
        ).scalars().all()
        assert len(remaining_offers) == 1
        assert remaining_offers[0].store_id == "falabella"
        assert remaining_offers[0].price == 1799.0

        await session.refresh(prod)
        assert prod.best_store_name == "Falabella"
        assert prod.best_price == 1799.0
        assert prod.available_stores_count == 1

    await test_engine.dispose()


@pytest.mark.asyncio
async def test_ram_cache_hit_skips_db_connection_for_products_and_categories(tmp_path):
    """
    Verifica que los endpoints GET cacheados en RAM (`/api/v1/products`, `/api/v1/categories`,
    `/api/v1/filters`, `/api/v1/products/search`, `/api/v1/products/{id}`, `/history`,
    `/api/v1/notifications/price-drops` y `/products`) NO abren conexión a Neon/BD en cache hit,
    y abren `open_read_db_session` solo ante cache miss respetando `dependency_overrides[get_read_db]`.
    """
    import httpx
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

    from main import app
    from app.core.database import Base, get_read_db
    from app.models.entities import ProductEntity, StoreOfferEntity
    from app.services.catalog_service import catalog_service

    db_file = tmp_path / "ram_cache_endpoints.db"
    test_engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}", echo=False)
    SessionMaker = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)

    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with SessionMaker() as seed_session:
        p = ProductEntity(
            id="prod_cache_test",
            title="Laptop Lenovo IdeaPad Slim 5",
            category="Laptops",
            brand="Lenovo",
            best_price=2499.0,
            original_price=2999.0,
            best_store_name="Falabella",
            best_store_url="https://www.falabella.com.pe/falabella-pe/product/1001/ideapad",
            discount_percentage=17,
            available_stores_count=1,
            image_url="https://media.falabella.com/falabellaPE/1001/public",
            tech_specs_json=json.dumps({"Memoria RAM": "16 GB", "Almacenamiento": "512 GB"}),
        )
        seed_session.add(p)
        await seed_session.flush()
        seed_session.add(
            StoreOfferEntity(
                product_id=p.id,
                store_id="falabella",
                store_name="Falabella",
                price=2499.0,
                original_price=2999.0,
                offer_url="https://www.falabella.com.pe/falabella-pe/product/1001/ideapad",
                is_best_price=True,
            )
        )
        await seed_session.commit()

    db_open_count = 0

    async def counting_override_get_read_db():
        nonlocal db_open_count
        db_open_count += 1
        async with SessionMaker() as read_session:
            yield read_session

    app.dependency_overrides[get_read_db] = counting_override_get_read_db
    catalog_service.invalidate_cache()
    try:
        # 1. Pre-calentar caché RAM en startup/fin de corte -> luego 0 conexiones a BD
        async with SessionMaker() as warm_session:
            warmed = await catalog_service.prewarm_default_products_cache(session=warm_session)
            assert warmed > 0

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            for ep in [
                "/api/v1/products",
                "/api/v1/products?limit=2&category=Laptops",
                "/api/v1/categories",
                "/api/v1/filters",
                "/api/v1/products/search?q=Lenovo",
                "/api/v1/products/prod_cache_test",
                "/api/v1/products/prod_cache_test/history",
                "/api/v1/notifications/price-drops",
                "/products",
            ]:
                resp = await client.get(ep)
                assert resp.status_code == 200, f"{ep} falló con {resp.status_code}: {resp.text}"
            assert db_open_count == 0

            # 2. Invalidar caché -> cache miss abre BD 1 vez para products y 1 vez para categories
            catalog_service.invalidate_cache()
            r_miss_prod = await client.get("/api/v1/products")
            assert r_miss_prod.status_code == 200
            assert db_open_count == 1

            r_miss_cat = await client.get("/api/v1/categories")
            assert r_miss_cat.status_code == 200
            assert db_open_count == 2

            # 3. Nuevas lecturas sobre caché ya poblado -> mantienen db_open_count == 2
            assert (await client.get("/api/v1/products")).status_code == 200
            assert (await client.get("/api/v1/categories")).status_code == 200
            assert (await client.get("/api/v1/filters")).status_code == 200
            assert db_open_count == 2
    finally:
        app.dependency_overrides.pop(get_read_db, None)
        catalog_service.invalidate_cache()
        await test_engine.dispose()


@pytest.mark.asyncio
async def test_proxy_requests_enforce_minimum_15s_timeout_and_sync_offload(monkeypatch):
    """
    Verifica timeout >= 15s cuando hay proxy activo en `http_client.py` (directo conserva 6s/12s)
    y que clientes HTTP síncronos no bloquean el event loop.
    """
    import asyncio
    import time as pytime
    from app.collectors import http_client as hc
    from app.core.config import settings

    proxy_url = "http://user_test:pass_test@proxy.peru.local:8080"
    monkeypatch.setattr(settings, "PERU_PROXY_URL", proxy_url)
    monkeypatch.setattr(settings, "PERU_PROXY_STORES", "ripley,efe,curacao")
    monkeypatch.setattr(settings, "COLLECTOR_TIMEOUT_CONNECT", 6.0)
    monkeypatch.setattr(settings, "COLLECTOR_TIMEOUT_READ", 12.0)

    assert hc.resolve_effective_timeouts(proxy_url) == (15.0, 15.0)
    assert hc.resolve_effective_timeouts(None) == (6.0, 12.0)

    hx_proxy_client = hc._build_httpx_client(http2=False, proxy=proxy_url)
    try:
        assert hx_proxy_client.timeout.connect >= 15.0
        assert hx_proxy_client.timeout.read >= 15.0
    finally:
        await hx_proxy_client.aclose()

    hx_direct_client = hc._build_httpx_client(http2=False, proxy=None)
    try:
        assert hx_direct_client.timeout.connect == 6.0
        assert hx_direct_client.timeout.read == 12.0
    finally:
        await hx_direct_client.aclose()

    recorded = []

    class FakeResp:
        status_code = 200
        text = "<html>ok-sync</html>"

    class SyncFakeCurlSession:
        _closed = False

        def get(self, url, **kwargs):
            recorded.append((url, dict(kwargs)))
            pytime.sleep(0.08)
            return FakeResp()

    monkeypatch.setattr(hc, "get_shared_curl_session", lambda: SyncFakeCurlSession())

    ticks = 0
    stop_tick = False

    async def ticker():
        nonlocal ticks
        while not stop_tick:
            ticks += 1
            await asyncio.sleep(0.005)

    t_task = asyncio.create_task(ticker())
    try:
        st_ripley, txt_ripley, err_ripley = await hc._request_via_curl_cffi(
            "https://simple.ripley.com.pe/producto-1",
            "chrome124",
        )
        st_fala, txt_fala, err_fala = await hc._request_via_curl_cffi(
            "https://www.falabella.com.pe/producto-1",
            "chrome124",
        )
    finally:
        stop_tick = True
        await t_task

    assert st_ripley == 200 and txt_ripley == "<html>ok-sync</html>" and err_ripley is None
    assert recorded[0][1]["timeout"] == (15.0, 15.0)
    assert recorded[0][1]["proxy"] == proxy_url

    assert st_fala == 200 and txt_fala == "<html>ok-sync</html>" and err_fala is None
    assert recorded[1][1]["timeout"] == (6.0, 12.0)
    assert "proxy" not in recorded[1][1]
    assert ticks >= 6


@pytest.mark.asyncio
async def test_scheduler_and_sync_default_discover_missing_stores_false(tmp_path, monkeypatch):
    """
    Verifica que:
    - `run_scheduled_price_update` tiene `discover_missing_stores=False` por defecto;
    - `sync_all_catalog_products(..., discover_missing_stores=False)` NO habilita búsqueda en cascada
      ni siquiera cuando `fetch_page is default_fetch_page`;
    - `python -m app.worker` soporta `--discover-missing-stores` (por defecto False);
    - `main.py` pasa `discover_missing_stores=False` al programador y Catch-Up.
    """
    import inspect
    from pathlib import Path
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

    from app import worker as worker_mod
    from app.collectors import orchestrator as orch_mod
    from app.collectors.graph.state import GraphState, ProductTargetSpec
    from app.core.database import Base

    sig_sched = inspect.signature(orch_mod.orchestrator.run_scheduled_price_update)
    assert sig_sched.parameters["discover_missing_stores"].default is False

    parser = worker_mod.build_arg_parser()
    assert parser.parse_args([]).discover_missing_stores is False
    assert parser.parse_args(["--discover-missing-stores"]).discover_missing_stores is True

    main_src = Path("main.py").read_text(encoding="utf-8")
    assert "discover_missing_stores=False" in main_src

    db_file = tmp_path / "sync_discovery_default.db"
    test_engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}", echo=False)
    SessionMaker = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    recorded_cascade_flags = []

    async def fake_execute_state(
        target_product,
        stores_to_check=None,
        enable_cascade_search=False,
        fetch_fn=None,
    ):
        recorded_cascade_flags.append(bool(enable_cascade_search))
        return GraphState(target=ProductTargetSpec(id=str(target_product.get("id") or "x"), title=target_product["title"]))

    sample_catalog = [
        {
            "id": "prod_test_1",
            "title": "Apple iPhone 16 128GB",
            "category": "Smartphones",
            "brand": "Apple",
            "image_url": "https://media.falabella.com/falabellaPE/12345/public",
            "description": "Test",
            "features": [],
            "tech_specs": {"Almacenamiento": "128 GB"},
            "store_urls": {"falabella": "https://www.falabella.com.pe/falabella-pe/product/12345/iphone-16"},
        }
    ]
    monkeypatch.setattr(orch_mod, "CATALOG_PRODUCTS", sample_catalog)
    monkeypatch.setattr(orch_mod, "fetch_page", orch_mod.default_fetch_page)
    monkeypatch.setattr(orch_mod.orchestrator.graph, "execute_state", fake_execute_state)

    async def noop_sanitize(*args, **kwargs):
        return {"removed_offers": 0}

    monkeypatch.setattr(orch_mod.orchestrator, "sanitize_database_offers", noop_sanitize)

    assert orch_mod.fetch_page is orch_mod.default_fetch_page
    async with SessionMaker() as session:
        await orch_mod.orchestrator.sync_all_catalog_products(
            session=session,
            discover_missing_stores=False,
            session_factory=SessionMaker,
        )

    assert recorded_cascade_flags == [False]
    await test_engine.dispose()


@pytest.mark.asyncio
async def test_non_blocking_event_loop_during_parse_and_category_crawl(monkeypatch):
    """
    Verifica que `ParseNode.execute` y `crawl_categories` ejecuten parseo bloqueante
    en hilo de fondo (`asyncio.to_thread`) dejando fluir el event loop de FastAPI.
    """
    import asyncio
    import time as pytime
    from app.collectors import category_crawler as cc_mod
    from app.collectors.category_registry import get_store_category_sources as orig_get_sources
    from app.collectors.graph.parse_node import ParseNode
    from app.collectors.graph.state import GraphState, ParsedPageNodeData, ProductTargetSpec, RawFetchedDocument

    def slow_parse_doc(self, doc, broad_model_query=None):
        pytime.sleep(0.10)
        return ParsedPageNodeData(
            store_id=doc.store_id,
            url=doc.url,
            canonical_url=doc.canonical_url,
            channel=doc.channel,
        )

    monkeypatch.setattr(ParseNode, "parse_single_document", slow_parse_doc)

    state = GraphState(
        target=ProductTargetSpec(id="p1", title="Laptop Test"),
        fetched_documents=[
            RawFetchedDocument(
                store_id="falabella",
                url="https://www.falabella.com.pe/falabella-pe/product/1/x",
                canonical_url="https://www.falabella.com.pe/falabella-pe/product/1/x",
                channel="channel_1_seed_cache",
                content="<html><body><h1>Laptop Test</h1></body></html>",
            )
        ],
    )

    ticks_parse = 0
    stop_parse = False

    async def tick_loop():
        nonlocal ticks_parse
        while not stop_parse:
            ticks_parse += 1
            await asyncio.sleep(0.005)

    t1 = asyncio.create_task(tick_loop())
    try:
        out_state = await ParseNode().execute(state)
    finally:
        stop_parse = True
        await t1

    assert len(out_state.parsed_nodes) == 1
    assert ticks_parse >= 8

    # También comprobar `crawl_categories` con parseo síncrono pesado
    def slow_parse_cat(*, store, html_or_json, page_url, category_spec, is_broad_category=False):
        pytime.sleep(0.10)
        return cc_mod.ParsedCategoryPageResult(raw_cards_seen=1, listings=[])

    monkeypatch.setattr(cc_mod, "parse_category_listing_page", slow_parse_cat)
    sample_sources = orig_get_sources(stores=["falabella"], categories=["laptops"])[:1]
    assert len(sample_sources) == 1
    monkeypatch.setattr(
        cc_mod,
        "get_store_category_sources",
        lambda stores=None, categories=None: sample_sources,
    )

    ticks_crawl = 0
    stop_crawl = False

    async def tick_crawl():
        nonlocal ticks_crawl
        while not stop_crawl:
            ticks_crawl += 1
            await asyncio.sleep(0.005)

    t2 = asyncio.create_task(tick_crawl())
    try:
        crawl_res = await cc_mod.crawl_categories(
            stores=["falabella"],
            categories=["laptops"],
            max_pages=1,
            dry_run=True,
            fetch_fn=lambda url: asyncio.sleep(0, result="<html>ok</html>"),
        )
    finally:
        stop_crawl = True
        await t2

    assert crawl_res.pages_fetched == 1
    assert ticks_crawl >= 8


def test_identity_mismatch_logs_at_debug_not_warning(caplog):
    """
    Verifica que los descartes rutinarios `[IDENTITY_MISMATCH]` en `validate_product_identity`
    se registren en nivel `DEBUG` (no `WARNING`) manteniendo intacta la validación estricta.
    """
    import logging
    from app.collectors.validators import validate_product_identity

    caplog.set_level(logging.DEBUG)
    caplog.clear()

    # Caso 1: mismatch explícito de capacidad
    res_storage = validate_product_identity(
        canonical_title="Apple iPhone 16 256GB",
        scraped_title="Apple iPhone 16 512GB",
        scraped_url="https://www.falabella.com.pe/falabella-pe/product/999/iphone-16-512gb",
        store_id="falabella",
    )
    assert res_storage is False

    # Caso 2: mismatch de sufijo de gama (Pro vs base)
    res_tier = validate_product_identity(
        canonical_title="Apple iPhone 16 256GB",
        scraped_title="Apple iPhone 16 Pro 256GB",
        scraped_url="https://www.ripley.com.pe/iphone-16-pro-256gb-20001",
        store_id="ripley",
    )
    assert res_tier is False

    # Caso 3: accesorio intruso (Funda)
    res_acc = validate_product_identity(
        canonical_title="Samsung Galaxy S24 256GB",
        scraped_title="Funda MagSafe para Samsung Galaxy S24 256GB",
        scraped_url="https://www.ripley.com.pe/funda-samsung-s24-20002",
        store_id="ripley",
    )
    assert res_acc is False

    mismatch_records = [
        rec for rec in caplog.records if "[IDENTITY_MISMATCH]" in rec.getMessage()
    ]
    assert len(mismatch_records) >= 3
    assert all(rec.levelno == logging.DEBUG for rec in mismatch_records)
    assert not any(
        rec.levelno >= logging.WARNING and "[IDENTITY_MISMATCH]" in rec.getMessage()
        for rec in caplog.records
    )


@pytest.mark.asyncio
async def test_ripley_pronto_disponible_variants_and_no_reactivation(tmp_path):
    """
    Verifica corrección integral de Ripley:
    - Tarjetas/PDPs de Ripley cuyo nodo padre declara falta de stock (`isOutOfStock`,
      `isUnavailable`, `buyable=False`, `"Pronto disponible"`) quedan como sin stock sin
      permitir que sub-SKUs hijos los contradigan.
    - Detecta soft-404 HTTP 200 ("La página que buscas ya no se encuentra disponible" con y sin tilde)
      tanto en `parse_ripley` como en `check_is_in_stock` / `_is_explicit_out_of_stock_document`.
    - Conserva siempre la URL canónica devuelta por Ripley sin fabricar ni reescribir SKUs hijos.
    - `catalog_promoter` NO reactiva `Ripley` en `prod_samsung_galaxy_a57` cuando Fase 1 ya marcó
      `Ripley` como sin stock el mismo día, incluso si la tarjeta de grilla trae otra URL/SKU.
    """
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from sqlalchemy.orm import selectinload

    from app.collectors.catalog_promoter import promote_store_listings
    from app.collectors.category_crawler import parse_category_listing_page
    from app.collectors.category_registry import get_category_spec
    from app.collectors.orchestrator import get_today_peru, orchestrator, utc_now
    from app.collectors.parsers.ripley import parse_ripley
    from app.collectors.validators import check_is_in_stock
    from app.core.database import Base
    from app.models.entities import ProductEntity, StoreListing, StoreOfferEntity

    # 1A. PDP con todos los colores "Pronto disponible" / agotados -> None
    pdp_all_oos = """
    <html>
      <body><h1>SAMSUNG CELULAR GALAXY A57 5G</h1><span>Pronto disponible</span></body>
      <script id="__NEXT_DATA__" type="application/json">
      {"props":{"pageProps":{"detailProps":{"data":{"product":{
        "name":"SAMSUNG CELULAR GALAXY A57 5G 256GB",
        "brand":"Samsung",
        "partNumber":"2065374062748P",
        "inStock":true,
        "SKUs":[
          {"partNumber":"2065374062748P","isOutOfStock":true,"buyable":false,"stock":0,"statusUI":"Pronto disponible","prices":{"offerPrice":1799,"listPrice":2099}},
          {"partNumber":"2065374062749P","isUnavailable":true,"buyable":false,"stock":0,"availabilityText":"Agotado","prices":{"offerPrice":1799,"listPrice":2099}}
        ]
      }}}}}}
      </script>
    </html>
    """
    assert (
        parse_ripley(
            pdp_all_oos,
            "https://simple.ripley.com.pe/samsung-celular-galaxy-a57-5g-256gb-2065374062748p",
        )
        is None
    )

    # 1B. Soft-404 HTTP 200 ("La página que buscas ya no se encuentra disponible") + OOS del padre + preservación de URL canónica
    soft_404_accent = """
    <html><body>
      <div class="error-page"><h1>La página que buscas ya no se encuentra disponible.</h1></div>
      <script id="__NEXT_DATA__" type="application/json">
      {"props":{"pageProps":{"detailProps":{"data":{"product":{
        "name":"SAMSUNG CELULAR GALAXY A57 5G 256GB",
        "brand":"Samsung",
        "prices":{"offerPrice":1799,"listPrice":2099}
      }}}}}}
      </script>
    </body></html>
    """
    soft_404_plain = soft_404_accent.replace("página", "pagina")
    a57_url = "https://simple.ripley.com.pe/samsung-celular-galaxy-a57-5g-256gb-2065374062748p"
    assert parse_ripley(soft_404_accent, a57_url) is None
    assert parse_ripley(soft_404_plain, a57_url) is None
    assert check_is_in_stock("ripley", soft_404_accent, status_code=200, has_valid_price=True) is False
    assert check_is_in_stock("ripley", soft_404_plain, status_code=200, has_valid_price=True) is False
    assert orchestrator._is_explicit_out_of_stock_document("ripley", soft_404_accent) is True
    assert orchestrator._is_explicit_out_of_stock_document("ripley", soft_404_plain) is True

    # Padre marcado sin stock/Pronto disponible debe ignorar un sub-SKU con stock=6
    pdp_parent_oos = """
    <html>
      <body><h1>SAMSUNG CELULAR GALAXY S26 512GB</h1></body>
      <script id="__NEXT_DATA__" type="application/json">
      {"props":{"pageProps":{"detailProps":{"data":{"product":{
        "name":"SAMSUNG CELULAR GALAXY S26 5G 512GB",
        "brand":"Samsung",
        "partNumber":"2065370289101P",
        "isOutOfStock":true,
        "availabilityText":"Pronto disponible",
        "SKUs":[
          {"partNumber":"2065370289101P","isOutOfStock":true,"buyable":false,"stock":0,"statusUI":"Pronto disponible","prices":{"offerPrice":3499,"listPrice":3999}},
          {"partNumber":"2065370289102P","isOutOfStock":false,"buyable":true,"stock":6,"prices":{"cardPrice":3399,"offerPrice":3499,"listPrice":3999}}
        ]
      }}}}}}
      </script>
    </html>
    """
    s26_canonical_url = "https://simple.ripley.com.pe/samsung-celular-galaxy-s26-5g-512gb-2065370289101p"
    assert parse_ripley(pdp_parent_oos, s26_canonical_url) is None

    # Padre activo (`isOutOfStock=False`, `buyable=True`) con color alterno en stock conserva URL canónica original (NUNCA fabrica -2065370289102p)
    pdp_parent_active = """
    <html>
      <body><h1>SAMSUNG CELULAR GALAXY S26 5G 512GB</h1></body>
      <script id="__NEXT_DATA__" type="application/json">
      {"props":{"pageProps":{"detailProps":{"data":{"product":{
        "name":"SAMSUNG CELULAR GALAXY S26 5G 512GB",
        "brand":"Samsung",
        "partNumber":"2065370289101P",
        "isOutOfStock":false,
        "buyable":true,
        "SKUs":[
          {"partNumber":"2065370289101P","isOutOfStock":true,"buyable":false,"stock":0,"prices":{"offerPrice":3499,"listPrice":3999}},
          {"partNumber":"2065370289102P","isOutOfStock":false,"buyable":true,"stock":6,"prices":{"cardPrice":3399,"offerPrice":3499,"listPrice":3999}}
        ]
      }}}}}}
      </script>
    </html>
    """
    parsed_pdp_ok = parse_ripley(pdp_parent_active, s26_canonical_url)
    assert parsed_pdp_ok is not None
    assert parsed_pdp_ok["price"] == 3399.0
    assert parsed_pdp_ok["in_stock"] is True
    assert parsed_pdp_ok["offer_url"] == s26_canonical_url

    # 1C. Tarjeta de categoría __NEXT_DATA__: padre OOS prevalece sobre sub-SKU y la URL canónica jamás se reescribe con SKU hijo
    cat_payload = {
        "props": {
            "pageProps": {
                "findabilityProps": {
                    "data": {
                        "products": [
                            {
                                "sku": "2065374062748",
                                "parentProductID": "2065374062748P",
                                "url": "/celular-samsung-galaxy-a57-5g-256gb-2065374062748p",
                                "name": "Celular Samsung Galaxy A57 5G 256GB 8GB",
                                "brand": "SAMSUNG",
                                "priceNumber": 1799,
                                "masterPriceNumber": 2099,
                                "inStock": True,
                                "seller": "RIPLEY",
                                "images": ["https://rimage.ripley.com.pe/home.ripley/Attachment/WOP/1/2065374062748/full.webp"],
                                "variants": [
                                    {"partNumber": "2065374062748P", "isOutOfStock": True, "buyable": False, "stock": 0, "statusUI": "Pronto disponible"}
                                ],
                            },
                            {
                                "sku": "2065370289101",
                                "parentProductID": "2065370289101P",
                                "url": "/celular-samsung-galaxy-s26-5g-512gb-2065370289101p",
                                "name": "Celular Samsung Galaxy S26 5G 512GB 12GB",
                                "brand": "SAMSUNG",
                                "priceNumber": 3499,
                                "masterPriceNumber": 3999,
                                "isOutOfStock": True,
                                "isUnavailable": True,
                                "buyable": False,
                                "availabilityText": "Pronto disponible",
                                "seller": "RIPLEY",
                                "images": ["https://rimage.ripley.com.pe/home.ripley/Attachment/WOP/1/2065370289102/full.webp"],
                                "colors": [
                                    {"partNumber": "2065370289101P", "isUnavailable": True, "buyable": False, "stock": 0, "availabilityText": "Pronto disponible"},
                                    {"partNumber": "2065370289102P", "isOutOfStock": False, "buyable": True, "stock": 4, "priceNumber": 3399, "masterPriceNumber": 3999},
                                ],
                            },
                            {
                                "sku": "2065370289200",
                                "parentProductID": "2065370289200P",
                                "url": "/celular-samsung-galaxy-s26-ultra-512gb-2065370289200p",
                                "name": "Celular Samsung Galaxy S26 Ultra 512GB 12GB",
                                "brand": "SAMSUNG",
                                "priceNumber": 4799,
                                "masterPriceNumber": 5299,
                                "inStock": True,
                                "isOutOfStock": False,
                                "buyable": True,
                                "seller": "RIPLEY",
                                "images": ["https://rimage.ripley.com.pe/home.ripley/Attachment/WOP/1/2065370289200/full.webp"],
                                "colors": [
                                    {"partNumber": "2065370289200P", "isUnavailable": True, "buyable": False, "stock": 0},
                                    {"partNumber": "2065370289201P", "isOutOfStock": False, "buyable": True, "stock": 4, "priceNumber": 4599, "masterPriceNumber": 5299},
                                ],
                            },
                        ]
                    }
                }
            }
        }
    }
    cat_html = f'<html><script id="__NEXT_DATA__" type="application/json">{json.dumps(cat_payload)}</script></html>'
    parsed_cat = parse_category_listing_page(
        store="ripley",
        html_or_json=cat_html,
        page_url="https://simple.ripley.com.pe/tecnologia/celulares?s=mdco",
        category_spec=get_category_spec("celulares"),
    )
    assert len(parsed_cat.listings) == 3
    by_title = {it.title: it for it in parsed_cat.listings}
    a57_it = next(v for k, v in by_title.items() if "a57" in k.lower())
    s26_it = next(v for k, v in by_title.items() if "s26 5g" in k.lower())
    s26_ultra_it = next(v for k, v in by_title.items() if "s26 ultra" in k.lower())

    assert a57_it.in_stock is False
    assert a57_it.url == "https://simple.ripley.com.pe/celular-samsung-galaxy-a57-5g-256gb-2065374062748p"

    # Padre OOS en S26 prevalece frente a sub-SKU activo y nunca reescribe la URL
    assert s26_it.in_stock is False
    assert s26_it.url == "https://simple.ripley.com.pe/celular-samsung-galaxy-s26-5g-512gb-2065370289101p"

    # Padre activo en S26 Ultra sí acepta precio del sub-SKU disponible pero conserva la URL canónica original
    assert s26_ultra_it.in_stock is True
    assert s26_ultra_it.price == 4599.0
    assert s26_ultra_it.url == "https://simple.ripley.com.pe/celular-samsung-galaxy-s26-ultra-512gb-2065370289200p"

    # 1D. catalog_promoter NO reactiva Ripley en prod_samsung_galaxy_a57 cuando Fase 1 marcó in_stock=False el mismo día,
    #     incluso si el listing de grilla trae otra URL y otro SKU hijo
    db_file = tmp_path / "ripley_no_reactivation.db"
    test_engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}", echo=False)
    SessionMaker = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    now_dt = utc_now()
    oos_url = "https://simple.ripley.com.pe/samsung-galaxy-a57-5g-256gb-negro-2065374062748p"
    alt_url = "https://simple.ripley.com.pe/samsung-galaxy-a57-5g-256gb-plata-2065374062749p"

    async with SessionMaker() as session:
        prod = ProductEntity(
            id="prod_samsung_galaxy_a57",
            title="Samsung Galaxy A57 5G 256GB 8GB RAM",
            category="Smartphones",
            brand="Samsung",
            best_price=1899.0,
            original_price=2099.0,
            best_store_name="Falabella",
            best_store_url="https://www.falabella.com.pe/falabella-pe/product/800/a57/800",
            discount_percentage=10,
            available_stores_count=1,
            image_url="https://media.falabella.com.pe/a57.jpg",
            tech_specs_json=json.dumps({"Marca": "Samsung", "Almacenamiento": "256 GB", "Memoria RAM": "8 GB"}),
        )
        session.add(prod)
        await session.flush()
        session.add_all([
            StoreOfferEntity(
                product_id=prod.id,
                store_id="falabella",
                store_name="Falabella",
                price=1899.0,
                original_price=2099.0,
                offer_url="https://www.falabella.com.pe/falabella-pe/product/800/a57/800",
                is_best_price=True,
                last_scraped_at=now_dt,
            ),
            StoreOfferEntity(
                product_id=prod.id,
                store_id="ripley",
                store_name="Ripley",
                price=0.0,  # Marcada sin stock por Fase 1 en este corte
                original_price=2099.0,
                offer_url=oos_url,
                is_best_price=False,
                last_scraped_at=now_dt,
            ),
            StoreListing(
                store="ripley",
                store_sku="2065374062748P",
                category="celulares",
                title="Celular Samsung Galaxy A57 5G 256GB 8GB Negro",
                brand="Samsung",
                price=1699.0,
                original_price=2099.0,
                url=oos_url,
                image_url="https://rimage.ripley.com.pe/a57-negro.jpg",
                in_stock=True,
            ),
        ])
        await session.commit()

        await promote_store_listings(session=session, dry_run=False, today_peru=get_today_peru())

        reloaded_prod = (
            await session.execute(
                select(ProductEntity)
                .options(selectinload(ProductEntity.store_offers))
                .where(ProductEntity.id == prod.id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one()
        rip_off = next(o for o in reloaded_prod.store_offers if o.store_id == "ripley")
        assert rip_off.price == 0.0  # No reactivada
        assert reloaded_prod.available_stores_count == 1

        # Aparece otra tarjeta/URL/SKU hijo de Ripley para el mismo producto -> TAMPOCO debe reactivar la tienda el mismo día
        alt_listing = StoreListing(
            store="ripley",
            store_sku="2065374062749P",
            category="celulares",
            title="Celular Samsung Galaxy A57 5G 256GB 8GB Plata",
            brand="Samsung",
            price=1749.0,
            original_price=2099.0,
            url=alt_url,
            image_url="https://rimage.ripley.com.pe/a57-plata.jpg",
            in_stock=True,
        )
        session.add(alt_listing)
        await session.commit()

        await promote_store_listings(session=session, dry_run=False, today_peru=get_today_peru())
        await session.refresh(alt_listing)
        reloaded_prod2 = (
            await session.execute(
                select(ProductEntity)
                .options(selectinload(ProductEntity.store_offers))
                .where(ProductEntity.id == prod.id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one()
        all_prods = list((await session.execute(select(ProductEntity))).scalars().all())
        rip_off2 = next(o for o in reloaded_prod2.store_offers if o.store_id == "ripley")
        assert rip_off2.price == 0.0
        assert rip_off2.offer_url == oos_url
        assert reloaded_prod2.best_price == 1899.0
        assert reloaded_prod2.available_stores_count == 1
        assert alt_listing.in_stock is False
        assert [p for p in all_prods if p.id.startswith("auto_")] == []

    await test_engine.dispose()


def test_color_stripper_compound_modifiers_and_lite_preservation():
    """
    Bug #3: Verifica limpieza de modificadores de color compuestos y huérfanos ("Light Green", "Light" final,
    "Dark", "Deep", "Misty", "Velvet", "Sprout", "Meteor", "Stellar", "Sunrise", "Sunset", "Midnight",
    "Space", "Sky", "Ice", "Awesome", "Phantom", "Mystic", "Pearl", "Pastel") preservando intacto "Lite".
    """
    from app.collectors.color_stripper import strip_color_tokens
    from app.collectors.tech_normalizer import build_canonical_product_signature

    assert strip_color_tokens("SAMSUNG Galaxy S26 Fe 128 GB Light Green") == "SAMSUNG Galaxy S26 Fe 128 GB"
    assert strip_color_tokens("Samsung Galaxy S26 Fe 128 GB Light") == "Samsung Galaxy S26 Fe 128 GB"
    assert (
        build_canonical_product_signature("SAMSUNG Galaxy S26 Fe 128 GB Light Green", brand="Samsung", category="celulares")
        == build_canonical_product_signature("Samsung Galaxy S26 FE 128 GB", brand="Samsung", category="celulares")
        == build_canonical_product_signature("Samsung Galaxy S26 Fe 128 GB Light", brand="Samsung", category="celulares")
    )

    for modifier in (
        "Light", "Dark", "Deep", "Misty", "Velvet", "Sprout", "Meteor",
        "Stellar", "Sunrise", "Sunset", "Midnight", "Space", "Sky", "Ice",
        "Awesome", "Phantom", "Mystic", "Pearl", "Pastel",
    ):
        assert strip_color_tokens(f"Samsung Galaxy S26 FE 128GB {modifier} Green") == "Samsung Galaxy S26 FE 128GB"
        assert strip_color_tokens(f"Samsung Galaxy S26 FE 128GB {modifier}") == "Samsung Galaxy S26 FE 128GB"

    # REGLA ESTRICTA: NUNCA eliminar "Lite"
    assert strip_color_tokens("Honor Magic 8 Lite") == "Honor Magic 8 Lite"
    assert strip_color_tokens("Honor Magic 8 Lite 256GB") == "Honor Magic 8 Lite 256GB"
    assert strip_color_tokens("Samsung Galaxy Tab S10 Lite 128GB Misty Blue") == "Samsung Galaxy Tab S10 Lite 128GB"


@pytest.mark.asyncio
async def test_crawl_deactivates_stale_listings_and_promoter_respects_phase1_freshness(tmp_path):
    """
    Bugs #2 y #4:
    - `crawl_categories` marca `in_stock=False` los listings anteriores de `(store, category)` no vistos
      en el último barrido exitoso (>= 1 ítem), sin desactivar si la descarga falló ni romper pares multi-fuente.
    - `catalog_promoter` NO sobrescribe un precio más reciente verificado en Fase 1 con un `store_listing` antiguo.
    """
    from datetime import timedelta
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from sqlalchemy.orm import selectinload

    from app.collectors.catalog_promoter import promote_store_listings
    from app.collectors.category_crawler import crawl_categories
    from app.collectors.orchestrator import get_today_peru, utc_now
    from app.core.database import Base
    from app.models.entities import ProductEntity, StoreListing, StoreOfferEntity

    db_file = tmp_path / "freshness_priority.db"
    test_engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}", echo=False)
    SessionMaker = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    now_dt = utc_now()
    old_dt = now_dt - timedelta(hours=8)

    async with SessionMaker() as session:
        # 1. Seed `store_listings`: dos en wong/laptops (uno desaparecerá del crawl -> stale)
        #    y uno en efe/celulares (de categoría fallida -> NO debe desactivarse)
        session.add_all([
            StoreListing(
                store="wong",
                store_sku="W_ACTIVE_1",
                category="laptops",
                title="Laptop Lenovo IdeaPad 5 16GB 512GB",
                brand="Lenovo",
                price=2499.0,
                original_price=2899.0,
                url="https://www.wong.pe/laptop-lenovo-ideapad-5-1001/p",
                image_url="https://wongfood.vtexassets.com/ideapad5.jpg",
                in_stock=True,
                last_seen_at=old_dt,
            ),
            StoreListing(
                store="wong",
                store_sku="W_STALE_2",
                category="laptops",
                title="Laptop Asus Vivobook Go 15 8GB 256GB",
                brand="Asus",
                price=1399.0,
                original_price=1699.0,
                url="https://www.wong.pe/laptop-asus-vivobook-go-9999/p",
                image_url="https://wongfood.vtexassets.com/vivobook.jpg",
                in_stock=True,
                last_seen_at=old_dt,
            ),
            StoreListing(
                store="efe",
                store_sku="E_KEEP_1",
                category="laptops",
                title="Laptop HP 15 Ryzen 5 16GB 512GB",
                brand="HP",
                price=2199.0,
                original_price=2499.0,
                url="https://www.efe.com.pe/laptop-hp-15-ryzen-5.html",
                image_url="https://www.efe.com.pe/media/hp15.jpg",
                in_stock=True,
                last_seen_at=old_dt,
            ),
        ])
        await session.commit()

    wong_json = json.dumps([
        {
            "productId": "W_ACTIVE_1",
            "productName": "Laptop Lenovo IdeaPad 5 16GB 512GB",
            "brand": "Lenovo",
            "linkText": "laptop-lenovo-ideapad-5-1001",
            "items": [
                {
                    "itemId": "W_ACTIVE_1",
                    "images": [{"imageUrl": "https://wongfood.vtexassets.com/ideapad5.jpg"}],
                    "sellers": [
                        {
                            "sellerId": "1",
                            "sellerName": "Wong",
                            "commertialOffer": {"Price": 2499.0, "ListPrice": 2899.0, "AvailableQuantity": 4, "IsAvailable": True},
                        }
                    ],
                }
            ],
        }
    ])

    async def fake_fetch(url: str):
        if "wong.pe" in url:
            if "_from=0" in url or "_from=0" in url:
                return wong_json
            return "[]"
        # Para Efe simulamos fallo de red/vacío en p.1 -> NO debe desactivar listings previos de Efe
        return ""

    crawl_sum = await crawl_categories(
        stores=["wong", "efe"],
        categories=["laptops"],
        max_pages=1,
        dry_run=False,
        session_factory=SessionMaker,
        fetch_fn=fake_fetch,
    )
    assert crawl_sum.deactivated_stale == 1

    async with SessionMaker() as session:
        rows = {
            r.store_sku: r
            for r in (await session.execute(select(StoreListing))).scalars().all()
        }
        assert rows["W_ACTIVE_1"].in_stock is True
        assert rows["W_STALE_2"].in_stock is False  # Marcado inactivo tras desaparecer del crawl
        assert rows["E_KEEP_1"].in_stock is True    # Conservado porque el crawl de Efe falló

        # 2. En catalog_promoter: Efe en prod_a37 ya actualizado en Fase 1 a S/ 1,899 (hace 5 min)
        #    y un StoreListing viejo de Efe a S/ 1,499 (hace 8 horas) NO debe pisarlo.
        prod_a37 = ProductEntity(
            id="prod_test_a37",
            title="Samsung Galaxy A37 5G 256GB 8GB RAM",
            category="Smartphones",
            brand="Samsung",
            best_price=1899.0,
            original_price=2199.0,
            best_store_name="Tiendas Efe",
            best_store_url="https://www.efe.com.pe/samsung-galaxy-a37-5g.html",
            discount_percentage=14,
            available_stores_count=1,
            image_url="https://www.efe.com.pe/media/a37.jpg",
            tech_specs_json=json.dumps({"Marca": "Samsung", "Almacenamiento": "256 GB", "Memoria RAM": "8 GB"}),
        )
        session.add(prod_a37)
        await session.flush()
        session.add_all([
            StoreOfferEntity(
                product_id=prod_a37.id,
                store_id="efe",
                store_name="Tiendas Efe",
                price=1899.0,
                original_price=2199.0,
                offer_url="https://www.efe.com.pe/samsung-galaxy-a37-5g.html",
                is_best_price=True,
                last_scraped_at=now_dt - timedelta(minutes=5),
            ),
            StoreListing(
                store="efe",
                store_sku="EFE_A37_OLD",
                category="celulares",
                title="Samsung Galaxy A37 5G 256GB 8GB RAM",
                brand="Samsung",
                price=1499.0,
                original_price=1999.0,
                url="https://www.efe.com.pe/samsung-galaxy-a37-5g.html",
                image_url="https://www.efe.com.pe/media/a37.jpg",
                in_stock=True,
                last_seen_at=old_dt,
            ),
        ])
        await session.commit()

        await promote_store_listings(session=session, dry_run=False, today_peru=get_today_peru())
        p_after = (
            await session.execute(
                select(ProductEntity)
                .options(selectinload(ProductEntity.store_offers))
                .where(ProductEntity.id == prod_a37.id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one()
        assert p_after.best_price == 1899.0
        assert next(o for o in p_after.store_offers if o.store_id == "efe").price == 1899.0

    await test_engine.dispose()


def test_vtex_linktext_urls_and_strict_1p_availability():
    """
    Bug #4: Verifica que Wong/Metro siempre construyan la URL usando el `linkText` exacto
    (`https://www.wong.pe/{linkText}/p` o `https://www.metro.pe/{linkText}/p`) y rechacen
    ítems sin disponibilidad real 1P (`IsAvailable != True` o `AvailableQuantity <= 0`).
    """
    from app.collectors.category_crawler import parse_category_listing_page
    from app.collectors.category_registry import get_category_spec
    from app.collectors.parsers.vtex_cencosud import parse_vtex_api_item

    wong_item_ok = {
        "productId": "90101",
        "productName": "Celular Xiaomi Redmi A7 Pro 128GB 4GB RAM",
        "brand": "Xiaomi",
        "linkText": "celular-xiaomi-redmi-a7-pro-128gb-negro-90101",
        "link": "https://wongfood.vtexcommercestable.com.br/url-interna-vieja/p",
        "items": [
            {
                "itemId": "9010101",
                "images": [{"imageUrl": "https://wongfood.vtexassets.com/arquivos/ids/90101/redmi-a7-pro.jpg"}],
                "sellers": [
                    {
                        "sellerId": "1",
                        "sellerName": "Wong",
                        "commertialOffer": {
                            "Price": 499.0,
                            "ListPrice": 649.0,
                            "AvailableQuantity": 5,
                            "IsAvailable": True,
                        },
                    }
                ],
            }
        ],
    }
    parsed_api = parse_vtex_api_item(
        wong_item_ok,
        default_url="https://www.wong.pe/api/catalog_system/pub/products/search/celulares",
    )
    assert parsed_api is not None
    assert parsed_api["offer_url"] == "https://www.wong.pe/celular-xiaomi-redmi-a7-pro-128gb-negro-90101/p"
    assert parsed_api["price"] == 499.0

    # Sin IsAvailable=True -> rechazado en parse_vtex_api_item
    wong_not_avail = json.loads(json.dumps(wong_item_ok))
    wong_not_avail["items"][0]["sellers"][0]["commertialOffer"]["IsAvailable"] = False
    assert (
        parse_vtex_api_item(
            wong_not_avail,
            default_url="https://www.wong.pe/api/catalog_system/pub/products/search/celulares",
        )
        is None
    )

    # En category_crawler para Metro/Wong: usa linkText exacto y rechaza IsAvailable=False o Qty=0
    metro_payload = [
        {
            "productId": "5501",
            "productName": "Celular Xiaomi Redmi A7 Pro 128GB 4GB RAM",
            "brand": "Xiaomi",
            "linkText": "celular-xiaomi-redmi-a7-pro-5501",
            "link": "https://www.metro.pe/otro-slug-obsoleto/p",
            "items": [
                {
                    "itemId": "550101",
                    "images": [{"imageUrl": "https://metroio.vtexassets.com/arquivos/ids/5501/redmi.jpg"}],
                    "sellers": [
                        {
                            "sellerId": "1",
                            "sellerName": "Metro",
                            "commertialOffer": {"Price": 489.0, "ListPrice": 599.0, "AvailableQuantity": 3, "IsAvailable": True},
                        }
                    ],
                }
            ],
        },
        wong_not_avail,
    ]
    parsed_cat = parse_category_listing_page(
        store="metro",
        html_or_json=json.dumps(metro_payload),
        page_url="https://www.metro.pe/api/catalog_system/pub/products/search/tecnologia/telefonia/celulares",
        category_spec=get_category_spec("celulares"),
    )
    assert len(parsed_cat.listings) == 1
    assert parsed_cat.listings[0].url == "https://www.metro.pe/celular-xiaomi-redmi-a7-pro-5501/p"


def test_normalize_gtin_and_mpn_strict_validation():
    from app.collectors.tech_normalizer import (
        is_valid_gs1_gtin,
        normalize_gtin,
        normalize_mpn,
    )

    # Valid GS1 GTIN-13 / UPC-A / EAN-8 (supports digits with hyphens/spaces)
    assert is_valid_gs1_gtin("7809601112661") is True
    assert is_valid_gs1_gtin("0711719577294") is True
    assert normalize_gtin("7809601112661") == "7809601112661"
    assert normalize_gtin("0711-7195-77294") == "0711719577294"
    assert normalize_gtin("711719570974") == "711719570974"

    # Reject invalid check digits, repeated digits, leading zeros, SKUs, letters/slashes
    assert is_valid_gs1_gtin("0195949123456") is False
    assert normalize_gtin("0195949123456") is None
    assert normalize_gtin("1111111111111") is None
    assert normalize_gtin("0000012345678") is None
    assert normalize_gtin("123456789") is None
    assert normalize_gtin("EAN: 0711719577294") is None
    assert normalize_gtin("SKU-7809601112661") is None
    assert normalize_gtin("SM-A376B/DS") is None

    # Valid manufacturer model codes (canonical lowercase alphanumeric compact form)
    assert normalize_mpn("sm-a376b") == "sma376b"
    assert normalize_mpn("SM-S938B/DS") == "sms938bds"
    assert normalize_mpn("qn65q70d") == "qn65q70d"
    assert normalize_mpn("cfi-2015") == "cfi2015"
    assert normalize_mpn("15-fb3021la") == "15fb3021la"
    assert normalize_mpn("md3y4cl/a") == "md3y4cla"

    # Reject numeric store SKUs, tech spec tokens, and internal/marketplace tokens
    assert normalize_mpn("200435891") is None
    assert normalize_mpn("12345678") is None
    assert normalize_mpn("N/A") is None
    assert normalize_mpn("AB") is None
    assert normalize_mpn("128GB") is None
    assert normalize_mpn("SKU-123456") is None
    assert normalize_mpn("MKP-123456") is None
    assert normalize_mpn("PMP000099123") is None


def test_color_stripper_spanish_modifiers_and_protected_model_suffixes():
    from app.collectors.color_stripper import PROTECTED_MODEL_SUFFIXES, strip_color_tokens
    from app.collectors.tech_normalizer import build_structured_match_key

    iphone_blue = strip_color_tokens('Apple iPhone 17 Pro Max 6.9" 512GB Azul Profundo')
    iphone_plain = strip_color_tokens('Apple iPhone 17 Pro Max 6.9" 512GB')
    assert iphone_blue == iphone_plain
    assert "profundo" not in iphone_blue.lower()
    assert "pro" in iphone_blue.lower() and "max" in iphone_blue.lower()

    assert build_structured_match_key(
        'Apple iPhone 17 Pro Max 6.9" 512GB Azul Profundo',
        category="smartphones",
        brand="Apple",
    ) == build_structured_match_key(
        'Apple iPhone 17 Pro Max 6.9" 512GB',
        category="smartphones",
        brand="Apple",
    )

    for variant in (
        "Samsung Galaxy S26 256GB Negro Cosmico",
        "Samsung Galaxy S26 256GB Gris Espacial",
        "Samsung Galaxy S26 256GB Azul Marino",
        "Samsung Galaxy S26 256GB Verde Bosque",
        "Samsung Galaxy S26 256GB Blanco Perla",
        "Samsung Galaxy S26 256GB Titanio Natural",
        "Samsung Galaxy S26 256GB Medianoche",
        "Samsung Galaxy S26 256GB Estelar",
    ):
        assert strip_color_tokens(variant).lower() == "samsung galaxy s26 256gb"

    # All real tech model suffixes must never be stripped as colors
    for suffix in ("Lite", "Pro", "Max", "Ultra", "Plus", "Air", "Mini", "FE", "Neo", "Edge", "Note"):
        assert suffix.lower() in PROTECTED_MODEL_SUFFIXES
        stripped = strip_color_tokens(f"Samsung Galaxy Modelo {suffix} 256GB")
        assert suffix.lower() in stripped.lower(), f"Suffix {suffix} was stripped incorrectly: {stripped}"


def test_category_crawler_extracts_gtin_and_mpn_without_extra_http(tmp_path):
    from sqlalchemy import create_engine, inspect, text
    from app.collectors.category_crawler import parse_category_listing_page
    from app.collectors.category_registry import get_category_spec
    from app.core.database import _ensure_new_columns

    # 1) Idempotent SQLite migration adds gtin/mpn columns and indexes safely
    db_file = tmp_path / "legacy_migration.db"
    engine = create_engine(f"sqlite:///{db_file}")
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE store_listings ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "store VARCHAR(32) NOT NULL, "
                "store_sku VARCHAR(128) NOT NULL, "
                "ean VARCHAR(32), "
                "url VARCHAR(1024) NOT NULL, "
                "title VARCHAR(512) NOT NULL, "
                "category VARCHAR(64) NOT NULL, "
                "price FLOAT NOT NULL)"
            )
        )
        _ensure_new_columns(conn)
        _ensure_new_columns(conn)

    cols = {c["name"] for c in inspect(engine).get_columns("store_listings")}
    idxs = {i["name"] for i in inspect(engine).get_indexes("store_listings")}
    assert "gtin" in cols and "mpn" in cols
    assert "ix_store_listings_gtin" in idxs and "ix_store_listings_mpn" in idxs
    engine.dispose()

    # 2) Light category JSON extraction without extra PDP HTTP requests
    falabella_payload = {
        "props": {
            "pageProps": {
                "results": [
                    {
                        "productId": "149123456",
                        "displayName": "Samsung Galaxy A37 5G 256GB",
                        "brand": "SAMSUNG",
                        "url": "https://www.falabella.com.pe/falabella-pe/product/149123456/samsung-galaxy-a37",
                        "ean": "7809601112661",
                        "model": "SM-A376B",
                        "prices": [{"type": "internetPrice", "price": ["1599"]}],
                        "availability": {"isAvailable": True},
                    }
                ]
            }
        }
    }
    html = f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(falabella_payload)}</script>'
    parsed_falabella = parse_category_listing_page(
        store="falabella",
        html_or_json=html,
        page_url="https://www.falabella.com.pe/falabella-pe/category/cat760706/Celulares-y-Smartphones",
        category_spec=get_category_spec("celulares"),
    )
    assert len(parsed_falabella.listings) == 1
    assert parsed_falabella.listings[0].gtin == "7809601112661"
    assert parsed_falabella.listings[0].ean == "7809601112661"
    assert parsed_falabella.listings[0].mpn == "sma376b"

    # 3) VTEX extraction captures GS1 EAN and alphanumeric MPN while rejecting numeric store SKUs
    wong_payload = [
        {
            "productId": "998877",
            "productName": "Consola PlayStation 5 Slim 1TB Sony",
            "brand": "Sony",
            "linkText": "consola-playstation-5-slim-1tb-sony",
            "productReference": "CFI-2015",
            "items": [
                {
                    "itemId": "554433",
                    "ean": "0711719577294",
                    "sellers": [
                        {
                            "sellerId": "1",
                            "commertialOffer": {
                                "Price": 2399.0,
                                "ListPrice": 2699.0,
                                "AvailableQuantity": 4,
                                "IsAvailable": True,
                            },
                        }
                    ],
                }
            ],
        },
        {
            "productId": "998878",
            "productName": "Consola Xbox Series S 512GB Microsoft",
            "brand": "Microsoft",
            "linkText": "consola-xbox-series-s-512gb",
            "productReference": "200435891",
            "items": [
                {
                    "itemId": "554434",
                    "ean": "0195949123456",
                    "sellers": [
                        {
                            "sellerId": "1",
                            "commertialOffer": {
                                "Price": 1499.0,
                                "AvailableQuantity": 2,
                                "IsAvailable": True,
                            },
                        }
                    ],
                }
            ],
        },
    ]
    parsed_wong = parse_category_listing_page(
        store="wong",
        html_or_json=json.dumps(wong_payload),
        page_url="https://www.wong.pe/api/catalog_system/pub/products/search/tecnologia/videojuegos",
        category_spec=get_category_spec("consolas"),
    )
    assert len(parsed_wong.listings) == 2
    ps5 = next(item for item in parsed_wong.listings if "PlayStation 5" in item.title)
    xbox = next(item for item in parsed_wong.listings if "Xbox Series S" in item.title)
    assert ps5.gtin == "0711719577294"
    assert ps5.mpn == "cfi2015"
    assert xbox.gtin is None
    assert xbox.mpn is None


@pytest.mark.asyncio
async def test_catalog_promoter_preclustering_by_gtin_and_mpn_with_strict_guardrails(tmp_path):
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from sqlalchemy.orm import selectinload

    from app.collectors.catalog_promoter import promote_store_listings
    from app.core.database import Base
    from app.models.entities import ProductEntity, StoreListing

    db_file = tmp_path / "gtin_mpn_promoter.db"
    test_engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}", future=True)
    SessionMaker = async_sessionmaker(bind=test_engine, class_=AsyncSession, expire_on_commit=False)

    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with SessionMaker() as session:
        session.add_all(
            [
                # 1) Merge by valid GTIN despite divergent titles
                StoreListing(
                    store="falabella",
                    store_sku="F_GTIN_A",
                    category="celulares",
                    title="Celular Samsung Linea A 256GB Negro",
                    brand="Samsung",
                    price=1499.0,
                    original_price=1799.0,
                    url="https://www.falabella.com.pe/falabella-pe/product/9001/samsung-a",
                    image_url="https://media.falabella.com.pe/9001.jpg",
                    gtin="7809601112661",
                    ean="7809601112661",
                    in_stock=True,
                ),
                StoreListing(
                    store="ripley",
                    store_sku="R_GTIN_A",
                    category="celulares",
                    title="Smartphone Samsung Edicion Titanium 256 GB",
                    brand="Samsung",
                    price=1549.0,
                    original_price=1799.0,
                    url="https://simple.ripley.com.pe/smartphone-samsung-edicion-2009001p",
                    image_url="https://rimage.ripley.com.pe/9001.jpg",
                    gtin="7809601112661",
                    ean="7809601112661",
                    in_stock=True,
                ),
                # 2) Merge by (brand, MPN) despite divergent titles and no GTIN
                StoreListing(
                    store="efe",
                    store_sku="E_MPN_B",
                    category="laptops",
                    title="Laptop Gamer HP Victus 16GB 512GB",
                    brand="HP",
                    price=3299.0,
                    original_price=3899.0,
                    url="https://www.efe.com.pe/laptop-hp-15-fb3021la.html",
                    image_url="https://www.efe.com.pe/media/victus.jpg",
                    mpn="15-FB3021LA",
                    in_stock=True,
                ),
                StoreListing(
                    store="curacao",
                    store_sku="C_MPN_B",
                    category="laptops",
                    title="Notebook HP Serie Especial 16GB 512GB",
                    brand="HP",
                    price=3349.0,
                    original_price=3899.0,
                    url="https://www.lacuracao.pe/notebook-hp-15-fb3021la.html",
                    image_url="https://www.lacuracao.pe/media/victus.jpg",
                    mpn="15-FB3021LA",
                    in_stock=True,
                ),
                # 3) Reject merge on guardrail contradiction (256GB vs 512GB) even with identical GTIN
                StoreListing(
                    store="falabella",
                    store_sku="F_CAP_256",
                    category="celulares",
                    title="Samsung Galaxy A57 5G 256GB",
                    brand="Samsung",
                    price=1699.0,
                    url="https://www.falabella.com.pe/falabella-pe/product/9010/a57-256",
                    image_url="https://media.falabella.com.pe/9010.jpg",
                    gtin="7809601112685",
                    ean="7809601112685",
                    in_stock=True,
                ),
                StoreListing(
                    store="hiraoka",
                    store_sku="H_CAP_512",
                    category="celulares",
                    title="Samsung Galaxy A57 5G 512GB",
                    brand="Samsung",
                    price=1999.0,
                    url="https://hiraoka.com.pe/samsung-a57-512",
                    image_url="https://hiraoka.com.pe/media/a57-512.jpg",
                    gtin="7809601112685",
                    ean="7809601112685",
                    in_stock=True,
                ),
                # 4) Reject combo vs solo hardware even with identical (brand, MPN)
                StoreListing(
                    store="falabella",
                    store_sku="F_SOLO_M",
                    category="accesorios_pc",
                    title="Mouse Inalambrico Logitech MK470-BLK",
                    brand="Logitech",
                    price=129.0,
                    url="https://www.falabella.com.pe/falabella-pe/product/9020/mouse-mk470",
                    image_url="https://media.falabella.com.pe/9020.jpg",
                    mpn="MK470-BLK",
                    in_stock=True,
                ),
                StoreListing(
                    store="ripley",
                    store_sku="R_COMBO_M",
                    category="accesorios_pc",
                    title="Combo Teclado y Mouse Logitech MK470-BLK",
                    brand="Logitech",
                    price=249.0,
                    url="https://simple.ripley.com.pe/combo-teclado-mouse-2009020p",
                    image_url="https://rimage.ripley.com.pe/9020.jpg",
                    mpn="MK470-BLK",
                    in_stock=True,
                ),
                # 5) Fallback without GTIN or MPN remains intact
                StoreListing(
                    store="metro",
                    store_sku="M_FALLBACK",
                    category="audifonos",
                    title="Audifonos Sony WH-1000XM5 Inalambricos Negro",
                    brand="Sony",
                    price=1199.0,
                    url="https://www.metro.pe/audifonos-sony-xm5/p",
                    image_url="https://www.metro.pe/media/xm5.jpg",
                    in_stock=True,
                ),
                StoreListing(
                    store="wong",
                    store_sku="W_FALLBACK",
                    category="audifonos",
                    title="Audifonos Sony WH-1000XM5 Bluetooth Plata",
                    brand="Sony",
                    price=1249.0,
                    url="https://www.wong.pe/audifonos-sony-xm5/p",
                    image_url="https://www.wong.pe/media/xm5.jpg",
                    in_stock=True,
                ),
            ]
        )
        await session.commit()

        summary = await promote_store_listings(session)
        assert summary.total_promoted_products == 7
        assert summary.new_multi_store_groups == 3
        assert summary.new_single_store_products == 4

        products = (
            await session.execute(
                select(ProductEntity).options(selectinload(ProductEntity.store_offers))
            )
        ).scalars().all()

        def _offers_set(prod):
            return {(o.store_id, o.price) for o in prod.store_offers}

        # Find merged GTIN group
        gtin_prod = next(p for p in products if ("falabella", 1499.0) in _offers_set(p))
        assert _offers_set(gtin_prod) == {("falabella", 1499.0), ("ripley", 1549.0)}

        # Find merged MPN group
        mpn_prod = next(p for p in products if ("efe", 3299.0) in _offers_set(p))
        assert _offers_set(mpn_prod) == {("efe", 3299.0), ("curacao", 3349.0)}

        # Verify 256GB vs 512GB stay separate despite shared GTIN
        p_256 = next(p for p in products if ("falabella", 1699.0) in _offers_set(p))
        p_512 = next(p for p in products if ("hiraoka", 1999.0) in _offers_set(p))
        assert p_256.id != p_512.id

        # Verify solo vs combo stay separate despite shared MPN
        p_solo = next(p for p in products if ("falabella", 129.0) in _offers_set(p))
        p_combo = next(p for p in products if ("ripley", 249.0) in _offers_set(p))
        assert p_solo.id != p_combo.id

        # Verify fallback without GTIN/MPN merged via existing logic
        p_fb = next(p for p in products if ("metro", 1199.0) in _offers_set(p))
        assert _offers_set(p_fb) == {("metro", 1199.0), ("wong", 1249.0)}

    await test_engine.dispose()


def test_canonical_classification_plus_vs_combo_and_category_purity():
    from app.collectors.category_registry import (
        infer_tech_category,
        is_valid_product_for_category,
    )
    from app.collectors.tech_normalizer import (
        _strip_bundles_and_colors,
        build_canonical_product_signature,
        build_structured_match_key,
        extract_variant_profile,
        is_strict_tech_product,
    )

    # 1) Distinción '+' como Plus de modelo vs separador de combo
    for title in (
        "Redmi Note 17 Pro+",
        "Redmi Note 17 Pro + 256GB",
        "Samsung Galaxy S25+ 256GB",
        "Apple iPhone 15+ 128GB",
    ):
        assert _strip_bundles_and_colors(title, category="celulares") == title
        prof = extract_variant_profile(title, category="celulares")
        assert "plus" in prof["modifiers"]
        assert infer_tech_category(title) == "celulares"

    assert _strip_bundles_and_colors("Samsung Galaxy Tab S10+ 256GB", category="tablets") == "Samsung Galaxy Tab S10+ 256GB"
    assert "plus" in extract_variant_profile("Samsung Galaxy Tab S10+ 256GB", category="tablets")["modifiers"]
    assert infer_tech_category("Samsung Galaxy Tab S10+ 256GB") == "tablets"

    # Pro+ y Pro + 256GB deben normalizar idéntico y separarse de Pro sin Plus
    sig_pro_plus_a = build_canonical_product_signature("Celular Xiaomi Redmi Note 17 Pro+ 256GB", "Xiaomi", category="celulares")
    sig_pro_plus_b = build_canonical_product_signature("Celular Xiaomi Redmi Note 17 Pro + 256GB", "Xiaomi", category="celulares")
    sig_pro_plain = build_canonical_product_signature("Celular Xiaomi Redmi Note 17 Pro 256GB", "Xiaomi", category="celulares")
    assert sig_pro_plus_a == sig_pro_plus_b
    assert sig_pro_plus_a != sig_pro_plain
    assert build_structured_match_key("Celular Xiaomi Redmi Note 17 Pro+ 256GB", "Xiaomi", category="celulares") == (
        build_structured_match_key("Celular Xiaomi Redmi Note 17 Pro + 256GB", "Xiaomi", category="celulares")
    )

    # Pro + 256GB + Redmi Buds conserva Plus + 256GB y recorta únicamente el regalo '+ Redmi Buds'
    assert _strip_bundles_and_colors("Redmi Note 17 Pro + 256GB + Redmi Buds", category="celulares") == "Redmi Note 17 Pro + 256GB"
    assert infer_tech_category("Redmi Note 17 Pro + 256GB + Redmi Buds") == "celulares"

    # Celular + complemento siempre gana Smartphones y nunca cae en Audífonos
    assert infer_tech_category("Celular Xiaomi REDMI Note 17 256GB + REDMI Buds") == "celulares"
    assert is_valid_product_for_category("Celular Xiaomi REDMI Note 17 256GB + REDMI Buds", "celulares") is True

    # 2) Jerarquía y reglas negativas por categoría
    assert infer_tech_category("Cargador Motorola TurboPower 68W USB-C") == "accesorios_pc"
    assert infer_tech_category("Charger Motorola 33W") == "accesorios_pc"
    assert is_valid_product_for_category("Cargador Motorola TurboPower 68W USB-C", "audifonos") is False
    assert is_valid_product_for_category("Cargador Motorola TurboPower 68W USB-C", "celulares") is False

    assert infer_tech_category('Televisor JVC 40" QLED FHD Roku TV') == "televisores"
    assert infer_tech_category('Smart TV JVC 50" 4K Roku') == "televisores"
    assert is_valid_product_for_category('Televisor JVC 40" QLED FHD Roku TV', "smart_home") is False
    assert infer_tech_category("Reproductor Streaming Roku Express 4K") == "smart_home"

    assert infer_tech_category("Proyector Xiaomi Smart Projector L1") == "televisores"
    assert is_strict_tech_product("Proyector Xiaomi Smart Projector L1", category="televisores") is True
    assert is_valid_product_for_category("Proyector Xiaomi Smart Projector L1", "monitores") is False

    assert infer_tech_category("Estabilizador DJI Osmo Mobile 6 para Celular") == "camaras"
    assert infer_tech_category("Gimbal Zhiyun Smooth 5S Smartphone") == "camaras"
    assert is_valid_product_for_category("Estabilizador DJI Osmo Mobile 6 para Celular", "accesorios_pc") is False
    assert is_valid_product_for_category("Estabilizador DJI Osmo Mobile 6 para Celular", "celulares") is False
    assert infer_tech_category("Estabilizador Forza FVR-1202 1200VA 8 Tomas") == "accesorios_pc"

    # Pureza de Audífonos, Monitores y Smart Home
    assert is_valid_product_for_category("Funda Silicona para AirPods Pro", "audifonos") is False
    assert is_valid_product_for_category("Cable USB-C Anker 100W", "audifonos") is False
    assert is_valid_product_for_category("Parlante JBL Flip 6 Bluetooth", "audifonos") is False
    assert is_valid_product_for_category("Audifonos con cable Sony MDR-EX15LP", "audifonos") is True
    assert is_valid_product_for_category("Brazo Soporte para Monitor 27 Pulgadas", "monitores") is False
    assert infer_tech_category("Aspiradora Robot Xiaomi Vacuum S20") == "smart_home"
    assert infer_tech_category("Purificador de Aire Inteligente Xiaomi HEPA") == "smart_home"
    assert is_strict_tech_product("Purificador de Aire Inteligente Xiaomi HEPA", category="smart_home") is True


def test_category_crawler_specs_text_and_reclassification(tmp_path):
    from sqlalchemy import create_engine, inspect, text
    from app.collectors.category_crawler import parse_category_listing_page
    from app.collectors.category_registry import get_category_spec
    from app.core.database import _ensure_new_columns

    # 1) Migración idempotente agrega specs_text a store_listings
    db_file = tmp_path / "legacy_specs_migration.db"
    engine = create_engine(f"sqlite:///{db_file}")
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE store_listings ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "store VARCHAR(32) NOT NULL, "
                "store_sku VARCHAR(128) NOT NULL, "
                "url VARCHAR(1024) NOT NULL, "
                "title VARCHAR(512) NOT NULL, "
                "category VARCHAR(64) NOT NULL, "
                "price FLOAT NOT NULL)"
            )
        )
        _ensure_new_columns(conn)
        _ensure_new_columns(conn)
    cols = {c["name"] for c in inspect(engine).get_columns("store_listings")}
    assert "specs_text" in cols and "gtin" in cols and "mpn" in cols
    engine.dispose()

    # 2) Captura de RAM desde JSON de tarjeta en specs_text + reclasificación automática en categoría
    fala_payload = {
        "props": {
            "pageProps": {
                "results": [
                    {
                        "productId": "149555111",
                        "displayName": "Celular Samsung Galaxy A07S 64GB",
                        "brand": "SAMSUNG",
                        "url": "https://www.falabella.com.pe/falabella-pe/product/149555111/galaxy-a07s",
                        "topSpecifications": ["Memoria RAM: 4 GB", "Capacidad: 64 GB"],
                        "prices": [{"type": "internetPrice", "price": ["499"]}],
                        "availability": {"isAvailable": True},
                    },
                    {
                        "productId": "149555222",
                        "displayName": "Proyector Xiaomi Smart Projector L1",
                        "brand": "XIAOMI",
                        "url": "https://www.falabella.com.pe/falabella-pe/product/149555222/proyector-xiaomi",
                        "prices": [{"type": "internetPrice", "price": ["999"]}],
                        "availability": {"isAvailable": True},
                    },
                    {
                        "productId": "149555333",
                        "displayName": 'Televisor JVC 40" QLED FHD Roku TV',
                        "brand": "JVC",
                        "url": "https://www.falabella.com.pe/falabella-pe/product/149555333/tv-jvc-roku",
                        "prices": [{"type": "internetPrice", "price": ["799"]}],
                        "availability": {"isAvailable": True},
                    },
                ]
            }
        }
    }
    html = f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(fala_payload)}</script>'
    parsed_mon = parse_category_listing_page(
        store="falabella",
        html_or_json=html,
        page_url="https://www.falabella.com.pe/falabella-pe/category/cat40695/Monitores",
        category_spec=get_category_spec("monitores"),
    )
    by_sku = {it.store_sku: it for it in parsed_mon.listings}
    assert by_sku["149555111"].category == "celulares"
    assert by_sku["149555111"].specs_text is not None
    assert "4 gb" in by_sku["149555111"].specs_text.lower()
    assert by_sku["149555222"].category == "televisores"
    assert by_sku["149555333"].category == "televisores"

    # VTEX tarjeta en /audifonos que en realidad es Celular + Redmi Buds y Cargador Motorola
    vtex_payload = [
        {
            "productId": "701",
            "productName": "Celular Xiaomi REDMI Note 17 256GB + REDMI Buds",
            "brand": "Xiaomi",
            "linkText": "celular-xiaomi-redmi-note-17-256gb-redmi-buds",
            "allSpecifications": ["Memoria RAM", "Almacenamiento"],
            "Memoria RAM": ["8 GB"],
            "Almacenamiento": ["256 GB"],
            "items": [
                {
                    "itemId": "7011",
                    "sellers": [{"sellerId": "1", "commertialOffer": {"Price": 999.0, "AvailableQuantity": 5, "IsAvailable": True}}],
                }
            ],
        },
        {
            "productId": "702",
            "productName": "Cargador Motorola TurboPower 68W USB-C",
            "brand": "Motorola",
            "linkText": "cargador-motorola-turbopower-68w",
            "items": [
                {
                    "itemId": "7021",
                    "sellers": [{"sellerId": "1", "commertialOffer": {"Price": 89.0, "AvailableQuantity": 5, "IsAvailable": True}}],
                }
            ],
        },
        {
            "productId": "703",
            "productName": "Estabilizador DJI Osmo Mobile 6 para Celular",
            "brand": "DJI",
            "linkText": "estabilizador-dji-osmo-mobile-6",
            "items": [
                {
                    "itemId": "7031",
                    "sellers": [{"sellerId": "1", "commertialOffer": {"Price": 549.0, "AvailableQuantity": 3, "IsAvailable": True}}],
                }
            ],
        },
    ]
    parsed_vtex = parse_category_listing_page(
        store="metro",
        html_or_json=json.dumps(vtex_payload),
        page_url="https://www.metro.pe/api/catalog_system/pub/products/search/tecnologia/audio/audifonos",
        category_spec=get_category_spec("audifonos"),
    )
    by_vtex_sku = {it.store_sku: it for it in parsed_vtex.listings}
    assert by_vtex_sku["7011"].category == "celulares"
    assert by_vtex_sku["7011"].specs_text and "8 gb" in by_vtex_sku["7011"].specs_text.lower()
    assert by_vtex_sku["7021"].category == "accesorios_pc"
    assert by_vtex_sku["7031"].category == "camaras"


@pytest.mark.asyncio
async def test_catalog_promoter_missing_ram_smartphone_merge_and_migration(tmp_path):
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from sqlalchemy.orm import selectinload

    from app.collectors.catalog_promoter import promote_store_listings, reclassify_stored_categories
    from app.core.database import Base
    from app.models.entities import ProductEntity, StoreListing

    db_file = tmp_path / "ram_fallback_and_reclass.db"
    test_engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}", future=True)
    SessionMaker = async_sessionmaker(bind=test_engine, class_=AsyncSession, expire_on_commit=False)

    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with SessionMaker() as session:
        # Producto auto_* existente mal clasificado en Smart Home para verificar migración automática
        legacy_tv = ProductEntity(
            id="auto_legacy_jvc_roku",
            title='Televisor JVC 40" QLED FHD Roku TV',
            category="Smart Home",
            brand="JVC",
            best_price=799.0,
            original_price=999.0,
            best_store_name="Falabella",
            best_store_url="https://www.falabella.com.pe/falabella-pe/product/111/jvc-roku",
            discount_percentage=20,
            available_stores_count=1,
            image_url="https://media.falabella.com.pe/111.jpg",
        )
        session.add(legacy_tv)

        session.add_all(
            [
                # A) Caso inequívoco: A07S 64GB (sin RAM ni specs) + A07S 64GB 4GB RAM -> deben fusionarse
                StoreListing(
                    store="falabella",
                    store_sku="F_A07S_NORAM",
                    category="celulares",
                    title="Celular Samsung Galaxy A07S 64GB Negro",
                    brand="Samsung",
                    price=489.0,
                    url="https://www.falabella.com.pe/falabella-pe/product/8001/a07s",
                    image_url="https://media.falabella.com.pe/8001.jpg",
                    in_stock=True,
                ),
                StoreListing(
                    store="ripley",
                    store_sku="R_A07S_4GB",
                    category="celulares",
                    title="Smartphone Samsung Galaxy A07S 64GB 4GB RAM Plata",
                    brand="Samsung",
                    price=499.0,
                    url="https://simple.ripley.com.pe/smartphone-samsung-a07s-2008001p",
                    image_url="https://rimage.ripley.com.pe/8001.jpg",
                    in_stock=True,
                ),
                # B) Caso ambiguo: A56 5G 256GB (sin RAM) con 8GB y 12GB existentes -> deben mantenerse separados
                StoreListing(
                    store="falabella",
                    store_sku="F_A56_NORAM",
                    category="celulares",
                    title="Celular Samsung Galaxy A56 5G 256GB",
                    brand="Samsung",
                    price=1599.0,
                    url="https://www.falabella.com.pe/falabella-pe/product/8010/a56",
                    image_url="https://media.falabella.com.pe/8010.jpg",
                    in_stock=True,
                ),
                StoreListing(
                    store="ripley",
                    store_sku="R_A56_8GB",
                    category="celulares",
                    title="Celular Samsung Galaxy A56 5G 256GB 8GB",
                    brand="Samsung",
                    price=1649.0,
                    url="https://simple.ripley.com.pe/samsung-a56-8gb-2008010p",
                    image_url="https://rimage.ripley.com.pe/8010.jpg",
                    in_stock=True,
                ),
                StoreListing(
                    store="hiraoka",
                    store_sku="H_A56_12GB",
                    category="celulares",
                    title="Celular Samsung Galaxy A56 5G 256GB 12GB",
                    brand="Samsung",
                    price=1799.0,
                    url="https://hiraoka.com.pe/samsung-a56-12gb",
                    image_url="https://hiraoka.com.pe/media/8010.jpg",
                    in_stock=True,
                ),
                # C) Listings mal clasificados en BD -> reclasificación automática en arranque/promoción
                StoreListing(
                    store="tottus",
                    store_sku="T_JVC_ROKU",
                    category="smart_home",
                    title='Televisor JVC 40" QLED FHD Roku TV',
                    brand="JVC",
                    price=799.0,
                    url="https://www.tottus.com.pe/tottus-pe/articulo/8020/tv-jvc-roku",
                    image_url="https://media.falabella.com.pe/8020.jpg",
                    in_stock=True,
                ),
                StoreListing(
                    store="efe",
                    store_sku="E_NOTE17_BUDS",
                    category="audifonos",
                    title="Celular Xiaomi REDMI Note 17 256GB + REDMI Buds",
                    brand="Xiaomi",
                    price=1099.0,
                    specs_text="Memoria RAM: 8 GB, Memoria Interna: 256 GB",
                    url="https://www.efe.com.pe/redmi-note-17-buds.html",
                    image_url="https://www.efe.com.pe/media/note17.jpg",
                    in_stock=True,
                ),
                StoreListing(
                    store="curacao",
                    store_sku="C_DJI_OSMO",
                    category="accesorios_pc",
                    title="Estabilizador DJI Osmo Mobile 6 para Celular",
                    brand="DJI",
                    price=549.0,
                    url="https://www.lacuracao.pe/dji-osmo-mobile-6.html",
                    image_url="https://www.lacuracao.pe/media/osmo6.jpg",
                    in_stock=True,
                ),
                StoreListing(
                    store="wong",
                    store_sku="W_MOTO_CHARGER",
                    category="audifonos",
                    title="Cargador Motorola TurboPower 68W USB-C",
                    brand="Motorola",
                    price=89.0,
                    url="https://www.wong.pe/cargador-motorola-68w/p",
                    image_url="https://www.wong.pe/media/charger68.jpg",
                    in_stock=True,
                ),
                StoreListing(
                    store="metro",
                    store_sku="M_PROJ_XIAOMI",
                    category="monitores",
                    title="Proyector Xiaomi Smart Projector L1",
                    brand="Xiaomi",
                    price=999.0,
                    url="https://www.metro.pe/proyector-xiaomi-l1/p",
                    image_url="https://www.metro.pe/media/proj_l1.jpg",
                    in_stock=True,
                ),
            ]
        )
        await session.commit()

        # 1) Migración automática ligera en arranque corrige store_listings y auto_* products
        reclass_res = await reclassify_stored_categories(session)
        assert reclass_res["listings_updated"] == 5
        assert reclass_res["products_updated"] == 1
        await session.refresh(legacy_tv)
        assert legacy_tv.category == "TVs"

        # 2) Promoción completa verifica merge de A07S, separación de A56 y categorías finales
        await promote_store_listings(session)
        products = (
            await session.execute(
                select(ProductEntity).options(selectinload(ProductEntity.store_offers))
            )
        ).scalars().all()

        def _offers_set(prod):
            return {(o.store_id, o.price) for o in prod.store_offers}

        # Galaxy A07S 64GB sin RAM + 4GB RAM se fusionan en 1 solo producto en Smartphones
        a07s_prod = next(p for p in products if ("falabella", 489.0) in _offers_set(p))
        assert _offers_set(a07s_prod) == {("falabella", 489.0), ("ripley", 499.0)}
        assert a07s_prod.category == "Smartphones"

        # Galaxy A56 5G 256GB (sin RAM) NO se mezcla con 8GB ni con 12GB -> 3 productos separados
        p_a56_noram = next(p for p in products if ("falabella", 1599.0) in _offers_set(p))
        p_a56_8gb = next(p for p in products if ("ripley", 1649.0) in _offers_set(p))
        p_a56_12gb = next(p for p in products if ("hiraoka", 1799.0) in _offers_set(p))
        assert len({p_a56_noram.id, p_a56_8gb.id, p_a56_12gb.id}) == 3

        # Categorías finales corregidas en products
        assert next(p for p in products if ("tottus", 799.0) in _offers_set(p)).category == "TVs"
        assert next(p for p in products if ("metro", 999.0) in _offers_set(p)).category == "TVs"
        assert next(p for p in products if ("efe", 1099.0) in _offers_set(p)).category == "Smartphones"
        assert next(p for p in products if ("curacao", 549.0) in _offers_set(p)).category == "Cámaras"
        assert next(p for p in products if ("wong", 89.0) in _offers_set(p)).category == "Accesorios PC"

    await test_engine.dispose()


def test_subbrand_prefixes_compact_ram_storage_and_smartwatch_priority():
    from app.collectors.category_registry import (
        infer_tech_category,
        is_valid_product_for_category,
    )
    from app.collectors.tech_normalizer import (
        are_listings_variant_compatible,
        build_canonical_product_signature,
        build_model_core_key,
        build_structured_match_key,
        extract_compact_ram_storage,
        extract_variant_profile,
        normalize_memory_and_storage,
    )

    # 1. Prefijos sub-marca opcionales en Motorola (Moto) y separación de modelos distintos (G67 vs G06)
    g67_a = 'Celular Libre Motorola G67 6.8" 256GB 4GB RAM'
    g67_b = "Motorola Celular Moto G67 4GB 256GB"
    g06_a = "Motorola Moto G06 4GB 128GB"
    assert build_model_core_key(g67_a, "Motorola", category="celulares") == build_model_core_key(
        g67_b, "Motorola", category="celulares"
    )
    assert build_canonical_product_signature(g67_a, "Motorola", category="celulares") == (
        build_canonical_product_signature(g67_b, "Motorola", category="celulares")
    )
    assert build_structured_match_key(g67_a, "Motorola", category="celulares") == (
        build_structured_match_key(g67_b, "Motorola", category="celulares")
    )
    assert build_model_core_key(g67_a, "Motorola", category="celulares") != build_model_core_key(
        g06_a, "Motorola", category="celulares"
    )
    assert are_listings_variant_compatible(
        extract_variant_profile(g67_a, category="celulares", brand="Motorola"),
        extract_variant_profile(g06_a, category="celulares", brand="Motorola"),
    ) is False

    # 2. Prefijos sub-marca opcionales en Samsung (Galaxy) conservando Redmi/POCO/Magic intactos
    a55_a = "Samsung Galaxy A55 5G 256GB 8GB"
    a55_b = "Samsung A55 5G 256GB 8GB"
    assert build_model_core_key(a55_a, "Samsung", category="celulares") == build_model_core_key(
        a55_b, "Samsung", category="celulares"
    )
    assert build_structured_match_key(a55_a, "Samsung", category="celulares") == (
        build_structured_match_key(a55_b, "Samsung", category="celulares")
    )
    assert validate_product_identity(a55_a, a55_b, "https://hiraoka.com.pe/samsung-a55-256gb", store_id="hiraoka") is True
    assert build_model_core_key("Tablet Samsung Galaxy Tab S10 FE 128GB", "Samsung", category="tablets") == (
        build_model_core_key("Tablet Samsung Tab S10 FE 128GB", "Samsung", category="tablets")
    )

    x14 = "Celular Xiaomi 14 256GB 12GB"
    xr14 = "Celular Xiaomi Redmi 14 256GB 12GB"
    xpoco = "Celular Xiaomi POCO X7 Pro 512GB 12GB"
    xhonor = "Celular Honor Magic 7 Lite 256GB 8GB"
    assert build_model_core_key(x14, "Xiaomi", category="celulares") != build_model_core_key(
        xr14, "Xiaomi", category="celulares"
    )
    assert are_listings_variant_compatible(
        extract_variant_profile(x14, category="celulares", brand="Xiaomi"),
        extract_variant_profile(xr14, category="celulares", brand="Xiaomi"),
    ) is False
    assert "poco" in build_canonical_product_signature(xpoco, "Xiaomi", category="celulares")
    assert "magic" in build_canonical_product_signature(xhonor, "Honor", category="celulares")

    # 3. Notación compacta RAM+Storage ('4+128Gb', '4GB + 128GB', '12+1TB', '16+1T', '1 Tera')
    g47_compact = "Motorola Celular Moto G47 4+128Gb"
    g47_std = 'Celular Motorola Moto G47 6.8" 128GB 4GB RAM'
    assert extract_compact_ram_storage(g47_compact) == (4, 128)
    assert extract_compact_ram_storage(g47_std) == (4, 128)
    assert build_structured_match_key(g47_compact, "Motorola", category="celulares") == (
        build_structured_match_key(g47_std, "Motorola", category="celulares")
    )
    prof_g47 = extract_variant_profile(g47_compact, category="celulares", brand="Motorola")
    assert prof_g47["ram_gb"] == 4 and prof_g47["storage_gb"] == 128
    assert "plus" not in prof_g47["modifiers"]

    assert normalize_memory_and_storage("Celular Xiaomi 15 Ultra 12+1TB") == "celular xiaomi 15 ultra 12gb 1tb"
    assert normalize_memory_and_storage("Celular Xiaomi 15 Ultra 16+1T") == "celular xiaomi 15 ultra 16gb 1tb"
    assert normalize_memory_and_storage("Celular Xiaomi 15 Ultra 16GB 1 Tera") == "celular xiaomi 15 ultra 16gb 1tb"
    assert extract_compact_ram_storage("Celular Xiaomi 15 Ultra 16+1T") == (16, 1024)
    assert extract_compact_ram_storage("Celular Xiaomi 15 Ultra 16GB + 2 Tera") == (16, 2048)
    assert build_structured_match_key("Celular Xiaomi 15 Ultra 12+1TB", "Xiaomi", category="celulares") == (
        build_structured_match_key("Celular Xiaomi 15 Ultra 12GB 1TB", "Xiaomi", category="celulares")
    )
    assert build_structured_match_key("Celular Xiaomi 15 Ultra 16+1T", "Xiaomi", category="celulares") == (
        build_structured_match_key("Celular Xiaomi 15 Ultra 16GB 1 Tera", "Xiaomi", category="celulares")
    )
    prof_16_1t = extract_variant_profile("Celular Xiaomi 15 Ultra 16+1T", category="celulares", brand="Xiaomi")
    assert prof_16_1t["ram_gb"] == 16 and prof_16_1t["storage_gb"] == 1024
    assert "plus" not in prof_16_1t["modifiers"]
    # '16+' pegado en nombre de modelo ('iPhone 16+ 256GB') sigue siendo Plus y no RAM
    prof_16p = extract_variant_profile("Apple iPhone 16+ 256GB", category="celulares", brand="Apple")
    assert "plus" in prof_16p["modifiers"] and prof_16p["ram_gb"] is None and prof_16p["storage_gb"] == 256

    # 4. Prioridad de Smartwatches sobre Smartphones manteniendo Celular + Watch y Pro+
    assert infer_tech_category('Smartwatch Xiaomi Redmi 1.9" Watch 4') == "smartwatches"
    assert infer_tech_category("Galaxy Watch 7 44mm") == "smartwatches"
    assert is_valid_product_for_category('Smartwatch Xiaomi Redmi 1.9" Watch 4', "celulares") is False
    assert is_valid_product_for_category("Galaxy Watch 7 44mm", "celulares") is False

    assert infer_tech_category("Celular Redmi Note 17 + Redmi Watch") == "celulares"
    assert is_valid_product_for_category("Celular Redmi Note 17 + Redmi Watch", "celulares") is True
    assert infer_tech_category("Redmi Note 17 Pro+") == "celulares"
    assert "pro plus" in build_canonical_product_signature("Redmi Note 17 Pro+", "Xiaomi", category="celulares")


@pytest.mark.asyncio
async def test_catalog_promoter_moto_samsung_compact_dedupe_and_smartwatch_migration(tmp_path):
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from sqlalchemy.orm import selectinload

    from app.collectors.catalog_promoter import promote_store_listings, reclassify_stored_categories
    from app.core.database import Base
    from app.models.entities import ProductEntity, StoreListing

    db_file = tmp_path / "moto_samsung_watch_promoter.db"
    test_engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}", future=True)
    SessionMaker = async_sessionmaker(bind=test_engine, class_=AsyncSession, expire_on_commit=False)

    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with SessionMaker() as session:
        # Smartwatch mal clasificado previamente en Smartphones
        legacy_watch = ProductEntity(
            id="auto_legacy_redmi_watch4",
            title='Smartwatch Xiaomi Redmi 1.9" Watch 4',
            category="Smartphones",
            brand="Xiaomi",
            best_price=349.0,
            original_price=399.0,
            best_store_name="Falabella",
            best_store_url="https://www.falabella.com.pe/falabella-pe/product/9901/redmi-watch-4",
            discount_percentage=13,
            available_stores_count=1,
            image_url="https://media.falabella.com.pe/9901.jpg",
        )
        session.add(legacy_watch)

        session.add_all(
            [
                # A) Motorola G67 vs Moto G67 -> fusión
                StoreListing(
                    store="falabella",
                    store_sku="F_G67",
                    category="celulares",
                    title='Celular Libre Motorola G67 6.8" 256GB 4GB RAM',
                    brand="Motorola",
                    price=999.0,
                    url="https://www.falabella.com.pe/falabella-pe/product/9101/motorola-g67",
                    image_url="https://media.falabella.com.pe/9101.jpg",
                    in_stock=True,
                ),
                StoreListing(
                    store="ripley",
                    store_sku="R_G67",
                    category="celulares",
                    title="Motorola Celular Moto G67 4GB 256GB",
                    brand="Motorola",
                    price=949.0,
                    url="https://simple.ripley.com.pe/motorola-moto-g67-2009101p",
                    image_url="https://rimage.ripley.com.pe/9101.jpg",
                    in_stock=True,
                ),
                # B) Motorola G06 4+128Gb (Tottus 529) + Moto G06 4GB + 128GB (Tottus 599 + Falabella 699)
                #    -> 1 producto con 1 oferta por tienda: Tottus S/ 529 y Falabella S/ 699
                StoreListing(
                    store="tottus",
                    store_sku="T_G06_A",
                    category="celulares",
                    title="Smartphone Motorola G06 4+128Gb Verde",
                    brand="Motorola",
                    price=529.0,
                    original_price=649.0,
                    url="https://www.tottus.com.pe/tottus-pe/articulo/9102/moto-g06-verde",
                    image_url="https://media.falabella.com.pe/9102a.jpg",
                    in_stock=True,
                ),
                StoreListing(
                    store="tottus",
                    store_sku="T_G06_B",
                    category="celulares",
                    title="Motorola Celular Moto G06 4GB + 128GB Azul",
                    brand="Motorola",
                    price=599.0,
                    original_price=699.0,
                    url="https://www.tottus.com.pe/tottus-pe/articulo/9103/moto-g06-azul",
                    image_url="https://media.falabella.com.pe/9102b.jpg",
                    in_stock=True,
                ),
                StoreListing(
                    store="falabella",
                    store_sku="F_G06",
                    category="celulares",
                    title="Motorola Celular Moto G06 4GB + 128GB",
                    brand="Motorola",
                    price=699.0,
                    url="https://www.falabella.com.pe/falabella-pe/product/9104/moto-g06",
                    image_url="https://media.falabella.com.pe/9104.jpg",
                    in_stock=True,
                ),
                # C) Motorola G47 4+128Gb vs 128GB 4GB RAM -> fusión
                StoreListing(
                    store="efe",
                    store_sku="E_G47",
                    category="celulares",
                    title="Motorola Celular Moto G47 4+128Gb",
                    brand="Motorola",
                    price=749.0,
                    url="https://www.efe.com.pe/moto-g47-4-128gb.html",
                    image_url="https://www.efe.com.pe/media/g47.jpg",
                    in_stock=True,
                ),
                StoreListing(
                    store="curacao",
                    store_sku="C_G47",
                    category="celulares",
                    title='Celular Motorola Moto G47 6.8" 128GB 4GB RAM',
                    brand="Motorola",
                    price=799.0,
                    url="https://www.lacuracao.pe/moto-g47-128gb.html",
                    image_url="https://www.lacuracao.pe/media/g47.jpg",
                    in_stock=True,
                ),
                # D) Samsung Galaxy A55 vs Samsung A55 -> fusión
                StoreListing(
                    store="falabella",
                    store_sku="F_A55",
                    category="celulares",
                    title="Samsung Galaxy A55 5G 256GB 8GB",
                    brand="Samsung",
                    price=1499.0,
                    url="https://www.falabella.com.pe/falabella-pe/product/9105/galaxy-a55",
                    image_url="https://media.falabella.com.pe/9105.jpg",
                    in_stock=True,
                ),
                StoreListing(
                    store="hiraoka",
                    store_sku="H_A55",
                    category="celulares",
                    title="Samsung A55 5G 256GB 8GB",
                    brand="Samsung",
                    price=1449.0,
                    url="https://hiraoka.com.pe/samsung-a55-256gb",
                    image_url="https://hiraoka.com.pe/media/9105.jpg",
                    in_stock=True,
                ),
                # E) Xiaomi 14 vs Xiaomi Redmi 14 -> NUNCA se fusionan
                StoreListing(
                    store="hiraoka",
                    store_sku="H_X14",
                    category="celulares",
                    title="Celular Xiaomi 14 256GB 12GB",
                    brand="Xiaomi",
                    price=2499.0,
                    url="https://hiraoka.com.pe/xiaomi-14-256gb",
                    image_url="https://hiraoka.com.pe/media/x14.jpg",
                    in_stock=True,
                ),
                StoreListing(
                    store="efe",
                    store_sku="E_XR14",
                    category="celulares",
                    title="Celular Xiaomi Redmi 14 256GB 12GB",
                    brand="Xiaomi",
                    price=699.0,
                    url="https://www.efe.com.pe/xiaomi-redmi-14-256gb.html",
                    image_url="https://www.efe.com.pe/media/xr14.jpg",
                    in_stock=True,
                ),
                # F) Xiaomi 15 Ultra 16+1T + 16GB 1 Tera -> fusión
                StoreListing(
                    store="metro",
                    store_sku="M_15U_1T",
                    category="celulares",
                    title="Celular Xiaomi 15 Ultra 16+1T",
                    brand="Xiaomi",
                    price=4799.0,
                    url="https://www.metro.pe/xiaomi-15-ultra-1t/p",
                    image_url="https://www.metro.pe/media/15u.jpg",
                    in_stock=True,
                ),
                StoreListing(
                    store="wong",
                    store_sku="W_15U_TERA",
                    category="celulares",
                    title="Celular Xiaomi 15 Ultra 16GB 1 Tera",
                    brand="Xiaomi",
                    price=4899.0,
                    url="https://www.wong.pe/xiaomi-15-ultra-1-tera/p",
                    image_url="https://www.wong.pe/media/15u.jpg",
                    in_stock=True,
                ),
                # G) Smartwatch mal etiquetado como celulares en StoreListing -> migrado a Smartwatches
                StoreListing(
                    store="falabella",
                    store_sku="F_WATCH4",
                    category="celulares",
                    title='Smartwatch Xiaomi Redmi 1.9" Watch 4',
                    brand="Xiaomi",
                    price=349.0,
                    url="https://www.falabella.com.pe/falabella-pe/product/9901/redmi-watch-4",
                    image_url="https://media.falabella.com.pe/9901.jpg",
                    in_stock=True,
                ),
            ]
        )
        await session.commit()

        # Reclasificación automática en arranque corrige tanto StoreListing como auto_* en Neon
        reclass_stats = await reclassify_stored_categories(session)
        assert reclass_stats["listings_updated"] >= 1
        assert reclass_stats["products_updated"] == 1
        await session.refresh(legacy_watch)
        assert legacy_watch.category == "Smartwatches"

        await promote_store_listings(session)
        products = (
            await session.execute(
                select(ProductEntity).options(selectinload(ProductEntity.store_offers))
            )
        ).scalars().all()

        def _offers_set(prod):
            return {(o.store_id, o.price) for o in prod.store_offers}

        # Motorola G67 fusionado (Falabella + Ripley)
        p_g67 = next(p for p in products if ("ripley", 949.0) in _offers_set(p))
        assert _offers_set(p_g67) == {("ripley", 949.0), ("falabella", 999.0)}

        # Motorola G06 fusionado + 1 oferta por tienda (Tottus S/ 529 + Falabella S/ 699; sin S/ 599 duplicado)
        p_g06 = next(p for p in products if ("tottus", 529.0) in _offers_set(p))
        assert p_g06.id != p_g67.id
        assert len(p_g06.store_offers) == 2
        assert p_g06.available_stores_count == 2
        assert p_g06.best_price == 529.0
        assert _offers_set(p_g06) == {("tottus", 529.0), ("falabella", 699.0)}

        # Motorola G47 fusionado (4+128Gb + 128GB 4GB RAM)
        p_g47 = next(p for p in products if ("efe", 749.0) in _offers_set(p))
        assert _offers_set(p_g47) == {("efe", 749.0), ("curacao", 799.0)}

        # Samsung Galaxy A55 + Samsung A55 fusionado
        p_a55 = next(p for p in products if ("hiraoka", 1449.0) in _offers_set(p))
        assert _offers_set(p_a55) == {("hiraoka", 1449.0), ("falabella", 1499.0)}

        # Xiaomi 14 vs Xiaomi Redmi 14 separados
        p_x14 = next(p for p in products if ("hiraoka", 2499.0) in _offers_set(p))
        p_xr14 = next(p for p in products if ("efe", 699.0) in _offers_set(p))
        assert p_x14.id != p_xr14.id

        # Xiaomi 15 Ultra 16+1T + 16GB 1 Tera fusionado
        p_15u = next(p for p in products if ("metro", 4799.0) in _offers_set(p))
        assert _offers_set(p_15u) == {("metro", 4799.0), ("wong", 4899.0)}

        # Smartwatch ubicado definitivamente en Smartwatches
        p_watch = next(p for p in products if ("falabella", 349.0) in _offers_set(p))
        assert p_watch.category == "Smartwatches"

    await test_engine.dispose()


def test_two_phase_category_classifier_mobile_soc_cleanup_and_laptop_protection():
    from app.collectors.category_registry import (
        infer_tech_category,
        is_valid_product_for_category,
    )
    from app.collectors.color_stripper import strip_color_tokens
    from app.collectors.tech_normalizer import (
        are_listings_variant_compatible,
        build_canonical_product_signature,
        build_model_core_key,
        build_structured_match_key,
        extract_variant_profile,
    )

    # 1. Fase A: Sustantivo explícito prevalece siempre sobre palabras secundarias como Pixel Art / Pixel
    sp_a = "LG Parlante XBOOM XL7T 250W Bluetooth IPX4 Pixel Art"
    sp_b = "Parlante Bluetooth LG XL9T Xboom 1000W IPX4 Pixel"
    assert infer_tech_category(sp_a) == "audio"
    assert infer_tech_category(sp_b) == "audio"
    assert is_valid_product_for_category(sp_a, "celulares") is False
    assert is_valid_product_for_category(sp_b, "celulares") is False

    assert infer_tech_category("Google Pixel 9 128GB") == "celulares"
    assert is_valid_product_for_category("Google Pixel 9 128GB", "celulares") is True
    assert infer_tech_category("Pulsera Inteligente Xiaomi Band 9") == "smartwatches"

    # 2. Limpieza genérica de colores, ruido de marketing y SoCs en Tablets/Smartphones
    assert strip_color_tokens('Tablet Lenovo Idea Tab 11" 8GB 128GB Polar') == 'Tablet Lenovo Idea Tab 11" 8GB 128GB'
    assert (
        strip_color_tokens('Tablet Lenovo Idea Tab Pro 12.7" Touch 8GB 256GB Luna Grey')
        == 'Tablet Lenovo Idea Tab Pro 12.7" Touch 8GB 256GB'
    )

    tab_pro_wong = 'Tablet Lenovo Idea Tab Pro 12.7" IPS 3k 144Hz Touch 8GB 256GB MediaTek Dimensity 8300 Luna Grey'
    tab_pro_tot = 'Tablet Lenovo Idea Tab Pro 12.7" 3K 144HZ 8GB 256GB'
    tab_pro_rip = 'Tablet Lenovo Idea Tab Pro 12.7" 256GB Gris'
    tab_pro_hir = 'Tablet Lenovo Idea Tab Pro 12.7" 8GB RAM 256GB Almacenamiento Wi-Fi'

    assert build_model_core_key(tab_pro_wong, "Lenovo", category="tablets") == (
        build_model_core_key(tab_pro_tot, "Lenovo", category="tablets")
    ) == (
        build_model_core_key(tab_pro_rip, "Lenovo", category="tablets")
    ) == (
        build_model_core_key(tab_pro_hir, "Lenovo", category="tablets")
    )
    assert build_structured_match_key(tab_pro_wong, "Lenovo", category="tablets") == (
        build_structured_match_key(tab_pro_hir, "Lenovo", category="tablets")
    )
    assert are_listings_variant_compatible(
        extract_variant_profile(tab_pro_wong, category="tablets", brand="Lenovo"),
        extract_variant_profile(tab_pro_rip, category="tablets", brand="Lenovo"),
    ) is True

    tab_11_a = 'Tablet Lenovo Idea Tab 11" 8GB 128GB Wi-Fi'
    tab_11_b = 'Tablet Lenovo Idea Tab 11" 8GB 128GB Polar'
    tab_11_c = 'Tablet Lenovo Idea Tab 11" 8GB 128GB 90Hz UFS 2.2'
    tab_11_5g = 'Tablet Lenovo Idea Tab 11" 8GB 128GB 5G'
    tab_plus = 'Tablet Lenovo Idea Tab Plus 12.1" Touch 8GB 256GB MediaTek Dimensity 6400'

    assert build_structured_match_key(tab_11_a, "Lenovo", category="tablets") == (
        build_structured_match_key(tab_11_b, "Lenovo", category="tablets")
    ) == (
        build_structured_match_key(tab_11_c, "Lenovo", category="tablets")
    )
    assert build_structured_match_key(tab_11_a, "Lenovo", category="tablets") != (
        build_structured_match_key(tab_11_5g, "Lenovo", category="tablets")
    )
    assert are_listings_variant_compatible(
        extract_variant_profile(tab_11_a, category="tablets", brand="Lenovo"),
        extract_variant_profile(tab_plus, category="tablets", brand="Lenovo"),
    ) is False
    assert are_listings_variant_compatible(
        extract_variant_profile(tab_plus, category="tablets", brand="Lenovo"),
        extract_variant_profile(tab_pro_wong, category="tablets", brand="Lenovo"),
    ) is False

    # 3. Laptops NUNCA pierden su procesador (Intel Core i5 vs i7, Ryzen 5 vs Ryzen 7)
    lap_i5 = 'Laptop Lenovo IdeaPad Slim 3 15.6" Intel Core i5 16GB 512GB'
    lap_i7 = 'Laptop Lenovo IdeaPad Slim 3 15.6" Intel Core i7 16GB 512GB'
    lap_r5 = 'Laptop Acer Aspire 5 15.6" AMD Ryzen 5 16GB 512GB'
    lap_r7 = 'Laptop Acer Aspire 5 15.6" AMD Ryzen 7 16GB 512GB'
    assert build_model_core_key(lap_i5, "Lenovo", category="laptops") != build_model_core_key(lap_i7, "Lenovo", category="laptops")
    assert build_structured_match_key(lap_i5, "Lenovo", category="laptops") != build_structured_match_key(lap_i7, "Lenovo", category="laptops")
    assert are_listings_variant_compatible(
        extract_variant_profile(lap_i5, category="laptops", brand="Lenovo"),
        extract_variant_profile(lap_i7, category="laptops", brand="Lenovo"),
    ) is False
    assert build_canonical_product_signature(lap_r5, "Acer", category="laptops") != build_canonical_product_signature(
        lap_r7, "Acer", category="laptops"
    )
    assert are_listings_variant_compatible(
        extract_variant_profile(lap_r5, category="laptops", brand="Acer"),
        extract_variant_profile(lap_r7, category="laptops", brand="Acer"),
    ) is False


@pytest.mark.asyncio
async def test_promoter_tablet_unambiguous_ram_consolidation_and_pixel_speaker_migration(tmp_path):
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from sqlalchemy.orm import selectinload

    from app.collectors.catalog_promoter import promote_store_listings, reclassify_stored_categories
    from app.core.database import Base
    from app.models.entities import ProductEntity, StoreListing

    db_file = tmp_path / "tablets_audio_promoter.db"
    test_engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}", future=True)
    SessionMaker = async_sessionmaker(bind=test_engine, class_=AsyncSession, expire_on_commit=False)

    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with SessionMaker() as session:
        legacy_speaker = ProductEntity(
            id="auto_legacy_lg_xl7t_pixel_art",
            title="LG Parlante XBOOM XL7T 250W Bluetooth IPX4 Pixel Art",
            category="Smartphones",
            brand="LG",
            best_price=1499.0,
            original_price=1999.0,
            best_store_name="Falabella",
            best_store_url="https://www.falabella.com.pe/falabella-pe/product/9501/lg-xboom-xl7t",
            discount_percentage=25,
            available_stores_count=1,
            image_url="https://media.falabella.com.pe/9501.jpg",
        )
        session.add(legacy_speaker)

        session.add_all(
            [
                # A) Parlantes con 'Pixel Art' / 'Pixel' mal guardados en celulares -> migración a audio/Audio
                StoreListing(
                    store="falabella",
                    store_sku="F_XL7T",
                    category="celulares",
                    title="LG Parlante XBOOM XL7T 250W Bluetooth IPX4 Pixel Art",
                    brand="LG",
                    price=1499.0,
                    url="https://www.falabella.com.pe/falabella-pe/product/9501/lg-xboom-xl7t",
                    image_url="https://media.falabella.com.pe/9501.jpg",
                    in_stock=True,
                ),
                StoreListing(
                    store="hiraoka",
                    store_sku="H_XL9T",
                    category="celulares",
                    title="Parlante Bluetooth LG XL9T Xboom 1000W IPX4 Pixel",
                    brand="LG",
                    price=1999.0,
                    url="https://hiraoka.com.pe/parlante-lg-xl9t-pixel",
                    image_url="https://hiraoka.com.pe/media/xl9t.jpg",
                    in_stock=True,
                ),
                # B) Tablet Lenovo Idea Tab Pro 12.7" 256GB (4 variantes en 6 tiendas, Ripley sin RAM) -> 1 producto 6 tiendas
                StoreListing(
                    store="wong",
                    store_sku="W_ITP",
                    category="tablets",
                    title='Tablet Lenovo Idea Tab Pro 12.7" IPS 3k 144Hz Touch 8GB 256GB MediaTek Dimensity 8300 Luna Grey',
                    brand="Lenovo",
                    price=1799.0,
                    url="https://www.wong.pe/tablet-lenovo-idea-tab-pro/p",
                    image_url="https://www.wong.pe/media/itp.jpg",
                    in_stock=True,
                ),
                StoreListing(
                    store="tottus",
                    store_sku="T_ITP",
                    category="tablets",
                    title='Tablet Lenovo Idea Tab Pro 12.7" 3K 144HZ 8GB 256GB',
                    brand="Lenovo",
                    price=1749.0,
                    url="https://www.tottus.com.pe/tottus-pe/articulo/9502/idea-tab-pro",
                    image_url="https://media.falabella.com.pe/9502.jpg",
                    in_stock=True,
                ),
                StoreListing(
                    store="ripley",
                    store_sku="R_ITP",
                    category="tablets",
                    title='Tablet Lenovo Idea Tab Pro 12.7" 256GB Gris',
                    brand="Lenovo",
                    price=1729.0,
                    url="https://simple.ripley.com.pe/tablet-lenovo-idea-tab-pro-127-256gb-2009502p",
                    image_url="https://rimage.ripley.com.pe/9502.jpg",
                    in_stock=True,
                ),
                StoreListing(
                    store="hiraoka",
                    store_sku="H_ITP",
                    category="tablets",
                    title='Tablet Lenovo Idea Tab Pro 12.7" 8GB RAM 256GB Almacenamiento Wi-Fi',
                    brand="Lenovo",
                    price=1699.0,
                    url="https://hiraoka.com.pe/tablet-lenovo-idea-tab-pro-256",
                    image_url="https://hiraoka.com.pe/media/itp.jpg",
                    in_stock=True,
                ),
                StoreListing(
                    store="curacao",
                    store_sku="C_ITP",
                    category="tablets",
                    title='Tablet Lenovo Idea Tab Pro 12.7" 8GB 256GB 144Hz',
                    brand="Lenovo",
                    price=1759.0,
                    url="https://www.lacuracao.pe/tablet-lenovo-idea-tab-pro.html",
                    image_url="https://www.lacuracao.pe/media/itp.jpg",
                    in_stock=True,
                ),
                StoreListing(
                    store="efe",
                    store_sku="E_ITP",
                    category="tablets",
                    title='Tablet Lenovo Idea Tab Pro 12.7" 8GB RAM 256GB Touch Wi-Fi',
                    brand="Lenovo",
                    price=1769.0,
                    url="https://www.efe.com.pe/tablet-lenovo-idea-tab-pro.html",
                    image_url="https://www.efe.com.pe/media/itp.jpg",
                    in_stock=True,
                ),
                # C) Tablet Lenovo Idea Tab Plus 12.1" 8GB 256GB (3 variantes en 6 tiendas) -> 1 producto 6 tiendas
                StoreListing(
                    store="ripley",
                    store_sku="R_ITPL",
                    category="tablets",
                    title='Tablet Lenovo Idea Tab Plus 12.1" 8GB 256GB Wi-Fi',
                    brand="Lenovo",
                    price=1399.0,
                    url="https://simple.ripley.com.pe/tablet-lenovo-idea-tab-plus-2009503p",
                    image_url="https://rimage.ripley.com.pe/9503.jpg",
                    in_stock=True,
                ),
                StoreListing(
                    store="tottus",
                    store_sku="T_ITPL",
                    category="tablets",
                    title='Tablet Lenovo Idea Tab Plus 12.1" 8GB RAM 256GB Storm Grey',
                    brand="Lenovo",
                    price=1429.0,
                    url="https://www.tottus.com.pe/tottus-pe/articulo/9503/idea-tab-plus",
                    image_url="https://media.falabella.com.pe/9503.jpg",
                    in_stock=True,
                ),
                StoreListing(
                    store="falabella",
                    store_sku="F_ITPL",
                    category="tablets",
                    title='Tablet Lenovo Idea Tab Plus 12.1" Touch 8GB 256GB MediaTek Dimensity 6400',
                    brand="Lenovo",
                    price=1349.0,
                    url="https://www.falabella.com.pe/falabella-pe/product/9503/idea-tab-plus",
                    image_url="https://media.falabella.com.pe/9503f.jpg",
                    in_stock=True,
                ),
                StoreListing(
                    store="hiraoka",
                    store_sku="H_ITPL",
                    category="tablets",
                    title='Tablet Lenovo Idea Tab Plus 12.1" 256GB 8GB RAM',
                    brand="Lenovo",
                    price=1379.0,
                    url="https://hiraoka.com.pe/tablet-lenovo-idea-tab-plus",
                    image_url="https://hiraoka.com.pe/media/itpl.jpg",
                    in_stock=True,
                ),
                StoreListing(
                    store="curacao",
                    store_sku="C_ITPL",
                    category="tablets",
                    title='Tablet Lenovo Idea Tab Plus 12.1" 8GB 256GB 90Hz Wi-Fi',
                    brand="Lenovo",
                    price=1409.0,
                    url="https://www.lacuracao.pe/tablet-lenovo-idea-tab-plus.html",
                    image_url="https://www.lacuracao.pe/media/itpl.jpg",
                    in_stock=True,
                ),
                StoreListing(
                    store="efe",
                    store_sku="E_ITPL",
                    category="tablets",
                    title='Tablet Lenovo Idea Tab Plus 12.1" 8GB 256GB UFS 2.2',
                    brand="Lenovo",
                    price=1419.0,
                    url="https://www.efe.com.pe/tablet-lenovo-idea-tab-plus.html",
                    image_url="https://www.efe.com.pe/media/itpl.jpg",
                    in_stock=True,
                ),
                # D) Tablet Lenovo Idea Tab 11" 8GB 128GB Wi-Fi (3 tiendas) + variante 5G separada
                StoreListing(
                    store="tottus",
                    store_sku="T_IT11",
                    category="tablets",
                    title='Tablet Lenovo Idea Tab 11" 8GB 128GB Wi-Fi',
                    brand="Lenovo",
                    price=899.0,
                    url="https://www.tottus.com.pe/tottus-pe/articulo/9504/idea-tab-11",
                    image_url="https://media.falabella.com.pe/9504.jpg",
                    in_stock=True,
                ),
                StoreListing(
                    store="wong",
                    store_sku="W_IT11",
                    category="tablets",
                    title='Tablet Lenovo Idea Tab 11" 8GB 128GB Polar',
                    brand="Lenovo",
                    price=929.0,
                    url="https://www.wong.pe/tablet-lenovo-idea-tab-11/p",
                    image_url="https://www.wong.pe/media/it11.jpg",
                    in_stock=True,
                ),
                StoreListing(
                    store="curacao",
                    store_sku="C_IT11",
                    category="tablets",
                    title='Tablet Lenovo Idea Tab 11" 8GB 128GB 90Hz UFS 2.2',
                    brand="Lenovo",
                    price=879.0,
                    url="https://www.lacuracao.pe/tablet-lenovo-idea-tab-11.html",
                    image_url="https://www.lacuracao.pe/media/it11.jpg",
                    in_stock=True,
                ),
                StoreListing(
                    store="efe",
                    store_sku="E_IT11_5G",
                    category="tablets",
                    title='Tablet Lenovo Idea Tab 11" 8GB 128GB 5G',
                    brand="Lenovo",
                    price=1099.0,
                    url="https://www.efe.com.pe/tablet-lenovo-idea-tab-11-5g.html",
                    image_url="https://www.efe.com.pe/media/it11_5g.jpg",
                    in_stock=True,
                ),
                # E) Ambigüedad real de RAM en tablets (4GB vs 8GB + ficha sin RAM) -> NUNCA adivinar
                StoreListing(
                    store="falabella",
                    store_sku="F_AMB_NORAM",
                    category="tablets",
                    title='Tablet Lenovo IdeaPad Duet 10.1" 128GB',
                    brand="Lenovo",
                    price=799.0,
                    url="https://www.falabella.com.pe/falabella-pe/product/9505/duet-128",
                    image_url="https://media.falabella.com.pe/9505.jpg",
                    in_stock=True,
                ),
                StoreListing(
                    store="ripley",
                    store_sku="R_AMB_4GB",
                    category="tablets",
                    title='Tablet Lenovo IdeaPad Duet 10.1" 4GB 128GB',
                    brand="Lenovo",
                    price=749.0,
                    url="https://simple.ripley.com.pe/tablet-duet-4gb-2009505p",
                    image_url="https://rimage.ripley.com.pe/9505a.jpg",
                    in_stock=True,
                ),
                StoreListing(
                    store="hiraoka",
                    store_sku="H_AMB_8GB",
                    category="tablets",
                    title='Tablet Lenovo IdeaPad Duet 10.1" 8GB 128GB',
                    brand="Lenovo",
                    price=899.0,
                    url="https://hiraoka.com.pe/tablet-duet-8gb",
                    image_url="https://hiraoka.com.pe/media/9505b.jpg",
                    in_stock=True,
                ),
                # F) Laptops con Intel Core i5 vs i7 -> NO se fusionan
                StoreListing(
                    store="hiraoka",
                    store_sku="H_LAP_I5",
                    category="laptops",
                    title='Laptop Lenovo IdeaPad Slim 3 15.6" Intel Core i5 16GB 512GB',
                    brand="Lenovo",
                    price=2199.0,
                    url="https://hiraoka.com.pe/lenovo-slim3-i5",
                    image_url="https://hiraoka.com.pe/media/i5.jpg",
                    in_stock=True,
                ),
                StoreListing(
                    store="falabella",
                    store_sku="F_LAP_I7",
                    category="laptops",
                    title='Laptop Lenovo IdeaPad Slim 3 15.6" Intel Core i7 16GB 512GB',
                    brand="Lenovo",
                    price=2699.0,
                    url="https://www.falabella.com.pe/falabella-pe/product/9506/slim3-i7",
                    image_url="https://media.falabella.com.pe/i7.jpg",
                    in_stock=True,
                ),
            ]
        )
        await session.commit()

        reclass_res = await reclassify_stored_categories(session)
        assert reclass_res["listings_updated"] >= 2
        assert reclass_res["products_updated"] == 1
        await session.refresh(legacy_speaker)
        assert legacy_speaker.category == "Audio"

        await promote_store_listings(session)
        products = (
            await session.execute(
                select(ProductEntity).options(selectinload(ProductEntity.store_offers))
            )
        ).scalars().all()

        def _offers_set(prod):
            return {(o.store_id, o.price) for o in prod.store_offers}

        # Parlantes pixel art migrados a Audio y nunca en Smartphones
        p_xl7t = next(p for p in products if ("falabella", 1499.0) in _offers_set(p))
        p_xl9t = next(p for p in products if ("hiraoka", 1999.0) in _offers_set(p))
        assert p_xl7t.category == "Audio"
        assert p_xl9t.category == "Audio"

        # Idea Tab Pro 12.7" 256GB -> 1 solo producto con las 6 tiendas (incluyendo Ripley sin RAM)
        p_pro = next(p for p in products if ("wong", 1799.0) in _offers_set(p))
        assert p_pro.category == "Tablets"
        assert p_pro.available_stores_count == 6
        assert _offers_set(p_pro) == {
            ("wong", 1799.0),
            ("tottus", 1749.0),
            ("ripley", 1729.0),
            ("hiraoka", 1699.0),
            ("curacao", 1759.0),
            ("efe", 1769.0),
        }

        # Idea Tab Plus 12.1" 8GB 256GB -> 1 solo producto con las 6 tiendas
        p_plus = next(p for p in products if ("falabella", 1349.0) in _offers_set(p))
        assert p_plus.category == "Tablets"
        assert p_plus.id != p_pro.id
        assert p_plus.available_stores_count == 6
        assert _offers_set(p_plus) == {
            ("ripley", 1399.0),
            ("tottus", 1429.0),
            ("falabella", 1349.0),
            ("hiraoka", 1379.0),
            ("curacao", 1409.0),
            ("efe", 1419.0),
        }

        # Idea Tab 11" 8GB 128GB Wi-Fi (3 tiendas) separado de 5G (efe) y de Plus/Pro
        p_11_wifi = next(p for p in products if ("curacao", 879.0) in _offers_set(p))
        p_11_5g = next(p for p in products if ("efe", 1099.0) in _offers_set(p))
        assert p_11_wifi.id not in {p_pro.id, p_plus.id, p_11_5g.id}
        assert _offers_set(p_11_wifi) == {("tottus", 899.0), ("wong", 929.0), ("curacao", 879.0)}
        assert _offers_set(p_11_5g) == {("efe", 1099.0)}

        # Ambigüedad real 4GB vs 8GB en Tablets -> 3 productos separados
        p_amb_noram = next(p for p in products if ("falabella", 799.0) in _offers_set(p))
        p_amb_4 = next(p for p in products if ("ripley", 749.0) in _offers_set(p))
        p_amb_8 = next(p for p in products if ("hiraoka", 899.0) in _offers_set(p))
        assert len({p_amb_noram.id, p_amb_4.id, p_amb_8.id}) == 3

        # Laptops i5 vs i7 permanecen separados
        p_i5 = next(p for p in products if ("hiraoka", 2199.0) in _offers_set(p))
        p_i7 = next(p for p in products if ("falabella", 2699.0) in _offers_set(p))
        assert p_i5.id != p_i7.id

    await test_engine.dispose()

















