# Flujo del catálogo de FinPrice

1. Android envía a la API el texto de búsqueda y los filtros seleccionados.
2. `GET /api/v1/products` consulta el catálogo preparado por el servidor y devuelve los resultados en JSON.
3. Al abrir un producto, `GET /api/v1/products/{product_id}` devuelve su ficha, incluidas las ofertas por tienda y el historial disponible.
4. Si se limita la comparación con `enabled_stores`, el servidor calcula el mejor precio entre las tiendas seleccionadas.

El recolector actualiza las ofertas en un proceso separado. El usuario ve los últimos precios registrados por FinPrice.

Código de referencia en `app/api/v1/products.py` y `app/services/catalog_service.py`.
