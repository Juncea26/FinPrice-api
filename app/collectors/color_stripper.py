"""
Módulo Utilitario de Eliminación Universal de Colores (color_stripper.py).
REGLA DE NEGOCIO INQUEBRANTABLE: NO IMPORTA EL COLOR.
FinPrice compara exactamente el mismo producto técnico (misma marca, mismo modelo exacto y mismas
especificaciones técnicas de capacidad/RAM/pulgadas) al PRECIO MÁS BARATO disponible en cada una
de las 8 tiendas, sin importar si es Negro, Blanco, Azul, Plata, Gris, Rosa, Verde o Café Moca.
"""
import re
import unicodedata
from typing import Set, Tuple

# Frases compuestas de color (se eliminan primero para no dejar adjetivos huérfanos)
COMPOUND_COLOR_PHRASES: Tuple[str, ...] = (
    "titanio negro",
    "titanio blanco",
    "titanio natural",
    "titanio gris",
    "titanio desierto",
    "titanio azul",
    "negro titanio",
    "blanco titanio",
    "gris titanio",
    "azul titanio",
    "gris espacial",
    "gris grafito",
    "azul estelar",
    "azul cielo",
    "azul medianoche",
    "azul ultramarino",
    "azul glaciar",
    "azul profundo",
    "rojo profundo",
    "verde profundo",
    "azul marino",
    "verde bosque",
    "azul oceano",
    "azul océano",
    "blanco estelar",
    "negro medianoche",
    "negro espacial",
    "cafe moca",
    "café moca",
    "verde menta",
    "oro rosa",
    "rosa dorado",
    "space gray",
    "space grey",
    "polar blue",
    "luna grey",
    "luna gray",
    "storm grey",
    "storm gray",
    "frost blue",
    "glacier silver",
    "aurora green",
    "emerald green",
    "sage gray",
    "sage grey",
    "slate gray",
    "slate grey",
    "natural titanium",
    "desert titanium",
    "black titanium",
    "white titanium",
    "gray titanium",
    "grey titanium",
    "blue titanium",
    "midnight black",
    "starlight white",
    "obsidian black",
    "champagne gold",
    "cobalt blue",
    "olive green",
    "mint green",
    "bone white",
    "lavender purple",
    "sky blue",
    "glacier blue",
    "deep blue",
    "tidal blue",
    "meteor silver",
    "sunrise gold",
    "sunrise orange",
    "rose gold",
    "zabriskie beige",
    "light green",
    "dark green",
    "misty green",
    "sprout green",
    "light violet",
    "dark blue",
    "light blue",
    "ice blue",
    "velvet black",
    "phantom black",
    "mystic bronze",
    "pearl white",
    "pastel pink",
    "sunset gold",
    "graphite gray",
    "graphite grey",
    "awesome graphite",
    "awesome lilac",
    "awesome navy",
    "awesome iceblue",
)

# Sufijos reales de gama/modelo que NUNCA deben ser eliminados por `strip_color_tokens`
PROTECTED_MODEL_SUFFIXES: Set[str] = {
    "lite",
    "pro",
    "max",
    "ultra",
    "plus",
    "air",
    "mini",
    "fe",
    "neo",
    "edge",
    "note",
}

# Modificadores de tono/color compuestos: solo se eliminan cuando acompañan a un color
# o quedan huérfanos al final del título. REGLA ESTRICTA: sufijos reales de modelo NUNCA deben incluirse aquí.
COLOR_MODIFIER_TOKENS: Set[str] = {
    "light",
    "dark",
    "deep",
    "misty",
    "velvet",
    "sprout",
    "meteor",
    "stellar",
    "sunrise",
    "sunset",
    "midnight",
    "space",
    "sky",
    "ice",
    "awesome",
    "phantom",
    "mystic",
    "pearl",
    "pastel",
    "claro",
    "clara",
    "oscuro",
    "oscura",
    "profundo",
    "profunda",
    "medianoche",
    "estelar",
    "cosmico",
    "cosmica",
    "cósmico",
    "cósmica",
    "espacial",
    "marino",
    "marina",
    "cielo",
    "hielo",
    "menta",
    "bosque",
    "oceano",
    "océano",
    "atardecer",
    "amanecer",
    "brillante",
    "mate",
    "metalico",
    "metálico",
    "metalica",
    "metálica",
    "titanio",
    "perla",
    "arena",
    "desierto",
    "natural",
}

# Diccionario completo de tokens de color individuales (Español + Inglés, con y sin tilde)
SINGLE_COLOR_TOKENS: Set[str] = {
    # Español
    "zabriskie",
    "negro",
    "negra",
    "blanco",
    "blanca",
    "azul",
    "plata",
    "plateado",
    "plateada",
    "gris",
    "plomo",
    "rosa",
    "rosado",
    "rosada",
    "amarillo",
    "amarilla",
    "verde",
    "morado",
    "morada",
    "purpura",
    "púrpura",
    "violeta",
    "dorado",
    "dorada",
    "oro",
    "rojo",
    "roja",
    "celeste",
    "naranja",
    "crema",
    "hueso",
    "marfil",
    "beige",
    "cafe",
    "café",
    "marron",
    "marrón",
    "moca",
    "cobre",
    "bronce",
    "grafito",
    "espacial",
    "estelar",
    "medianoche",
    "ultramarino",
    "azulado",
    "natural",
    "desierto",
    "cosmico",
    "cósmico",
    "borgona",
    "borgoña",
    "vino",
    "guinda",
    "arandano",
    "arándano",
    "arena",
    "durazno",
    "lavanda",
    "lila",
    "lilac",
    "navy",
    "indigo",
    "índigo",
    "iceblue",
    "menta",
    "oliva",
    "coral",
    "perla",
    "cielo",
    "cobalto",
    "turquesa",
    "esmeralda",
    "luna",
    "polar",
    "mostaza",
    "fucsia",
    "titanio",
    "camuflado",
    "camufalado",
    # Inglés
    "black",
    "white",
    "blue",
    "silver",
    "gray",
    "grey",
    "pink",
    "rose",
    "blush",
    "nude",
    "yellow",
    "green",
    "mint",
    "sage",
    "olive",
    "purple",
    "lavender",
    "violet",
    "gold",
    "champagne",
    "copper",
    "bronze",
    "red",
    "burgundy",
    "orange",
    "peach",
    "midnight",
    "starlight",
    "obsidian",
    "slate",
    "polar",
    "celestial",
    "storm",
    "frost",
    "mist",
    "glacier",
    "glaciar",
    "aurora",
    "emerald",
    "ultramarine",
    "cobalt",
    "cyan",
    "aqua",
    "turquoise",
    "teal",
    "graphite",
    "titanium",
    "bone",
    "sand",
    "cream",
    "ivory",
    "mocha",
    "brown",
    # Abreviaturas de color de catálogo retail (ej. Efe/Curacao)
    "blk",
    "wht",
    "slv",
    "blu",
    "grn",
    "pnk",
}


def _strip_accents(s: str) -> str:
    decomposed = unicodedata.normalize("NFKD", s)
    return "".join(c for c in decomposed if not unicodedata.combining(c))


# Pre-compilar patrones de frases compuestas y tokens individuales
_COMPOUND_PATTERNS = [
    re.compile(rf"\b{re.escape(phrase)}\b", flags=re.IGNORECASE)
    for phrase in sorted(COMPOUND_COLOR_PHRASES, key=len, reverse=True)
]

_NORMALIZED_SINGLE_COLORS: Set[str] = {
    _strip_accents(tok.lower()) for tok in SINGLE_COLOR_TOKENS
} - PROTECTED_MODEL_SUFFIXES
_NORMALIZED_COLOR_MODIFIERS: Set[str] = {
    _strip_accents(tok.lower()) for tok in COLOR_MODIFIER_TOKENS
} - PROTECTED_MODEL_SUFFIXES


def _extract_word_core(token: str) -> str:
    core = re.sub(r"^[^\w]+|[^\w]+$", "", token, flags=re.UNICODE)
    return _strip_accents(core.lower()) if core else ""


def is_color_token(token: str) -> bool:
    """Indica si una palabra individual corresponde a un color del diccionario universal."""
    if not token:
        return False
    norm = _strip_accents(token.strip().lower())
    return norm not in PROTECTED_MODEL_SUFFIXES and norm in _NORMALIZED_SINGLE_COLORS


def _is_color_modifier_token(token: str) -> bool:
    """Indica si una palabra es un modificador compuesto de color (protegiendo gamas reales de modelo)."""
    if not token:
        return False
    norm = _strip_accents(token.strip().lower())
    return norm not in PROTECTED_MODEL_SUFFIXES and norm in _NORMALIZED_COLOR_MODIFIERS


def strip_color_tokens(text: str) -> str:
    """
    Elimina todos los tokens y frases compuestas de color (en español e inglés)
    de un título o cadena de texto, incluyendo modificadores de tono huérfanos al final
    (p. ej. "Light Green" o "Light" residual) sin eliminar jamás gamas de modelo ("Lite").

    Ejemplos:
    - "Apple iPhone 16 128GB Negro" -> "Apple iPhone 16 128GB"
    - "Samsung Galaxy S26 Fe 128 GB Light Green" -> "Samsung Galaxy S26 Fe 128 GB"
    - "Honor Magic 8 Lite 256GB" -> "Honor Magic 8 Lite 256GB"
    """
    if not text or not str(text).strip():
        return ""

    cleaned = str(text).strip()

    # 1. Eliminar frases compuestas de color (con y sin tilde)
    for pat in _COMPOUND_PATTERNS:
        cleaned = pat.sub(" ", cleaned)

    # Eliminar la etiqueta "Color:" cuando introduce un color
    cleaned = re.sub(r"\bcolor\s*:\s*", " ", cleaned, flags=re.IGNORECASE)

    # 2. Identificar colores base y propagar hacia modificadores compuestos adyacentes
    raw_parts = cleaned.split()
    cores = [_extract_word_core(part) for part in raw_parts]
    removed = [bool(core and is_color_token(core)) for core in cores]

    changed = True
    while changed:
        changed = False
        for i, core in enumerate(cores):
            if removed[i] or not core or not _is_color_modifier_token(core):
                continue

            # Buscar vecino no-puntuación a la izquierda y a la derecha
            left_idx = i - 1
            while left_idx >= 0 and not cores[left_idx]:
                left_idx -= 1
            right_idx = i + 1
            while right_idx < len(cores) and not cores[right_idx]:
                right_idx += 1

            has_removed_neighbor = (
                (left_idx >= 0 and removed[left_idx])
                or (right_idx < len(cores) and removed[right_idx])
            )
            if has_removed_neighbor:
                removed[i] = True
                changed = True

    # Limpiar etiqueta suelta "Color" únicamente si precede inmediatamente a un color/modificador eliminado
    for i, core in enumerate(cores):
        if not removed[i] and core == "color":
            prev_idx = i - 1
            while prev_idx >= 0 and not cores[prev_idx]:
                prev_idx -= 1
            next_idx = i + 1
            while next_idx < len(cores) and not cores[next_idx]:
                next_idx += 1
            if (prev_idx < 0 or cores[prev_idx] != "a") and (next_idx < len(cores) and removed[next_idx]):
                removed[i] = True

    kept_parts = [part for i, part in enumerate(raw_parts) if not removed[i]]

    # 3. Limpiar modificadores de color que quedaron huérfanos al final del título
    while kept_parts:
        last_core = _extract_word_core(kept_parts[-1])
        if not last_core:
            kept_parts.pop()
            continue
        if _is_color_modifier_token(last_core):
            kept_parts.pop()
            continue
        break

    result = " ".join(kept_parts)

    # 4. Limpiar guiones, barras o comas sueltas al final o duplicadas (ej. "Wi-Fi - " -> "Wi-Fi")
    result = re.sub(r"\s+[-–—,/:]+\s*$", "", result)
    result = re.sub(r"\s+[-–—]\s+[-–—]\s+", " - ", result)
    result = re.sub(r"\(\s*\)", "", result)
    result = re.sub(r"\s+", " ", result).strip(" ,;-–—/")
    return result
