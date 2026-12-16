# Revisión de rutas de FinPrice

| Ruta | Qué revisar en el código |
| --- | --- |
| `GET /ping` | En `main.py`, comprobar qué devuelve la ruta que indica si el proceso web responde. |
| `GET /api/v1/products` | En `app/api/v1/products.py`, identificar los filtros, el orden y la paginación mediante `limit` y `offset`. |
| `GET /api/v1/products/{product_id}` | En el mismo archivo, comprobar que el detalle se busca por ID y devuelve HTTP 404 si el producto no existe. |

Esta revisión se realiza leyendo el código en GitHub. La tabla describe el contrato implementado y queda pendiente una prueba contra el servicio desplegado.
