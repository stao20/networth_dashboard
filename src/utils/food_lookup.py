"""Open Food Facts client + portion-based nutrition computation."""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urljoin, urlsplit, urlunsplit

import requests

logger = logging.getLogger(__name__)

_OFF_URL = "https://world.openfoodfacts.org/api/v2/product/{barcode}.json"
_TIMEOUT_S = 5.0
_NUTRIENTS_PER_100G = ("kcal", "protein", "carbs", "fat", "fibre", "sugar")
_MAX_IMAGE_BYTES = 2_000_000
_MAX_IMAGE_REDIRECTS = 3
# Product photos are loaded by the server. Only these image hosts are fetched.
_ALLOWED_IMAGE_HOSTS = frozenset({
    "images.openfoodfacts.org",
    "static.openfoodfacts.org",
    "images.openfoodfacts.net",
    "static.openfoodfacts.net",
})
_IMAGE_MAGIC = (
    b"\xff\xd8\xff",  # jpeg
    b"\x89PNG\r\n\x1a\n",
    b"GIF87a",
    b"GIF89a",
)


@dataclass
class OffProduct:
    barcode: str
    name: str
    serving_size_g: Optional[float]
    kcal_per_100g: Optional[float]
    protein_per_100g: Optional[float]
    carbs_per_100g: Optional[float]
    fat_per_100g: Optional[float]
    fibre_per_100g: Optional[float]
    sugar_per_100g: Optional[float]
    image_url: Optional[str]


def fetch_product(barcode: str) -> Optional[OffProduct]:
    """Look up a product by barcode on Open Food Facts.

    Returns ``None`` if the product isn't in OFF or the request fails.
    Missing nutrients are returned as ``None`` on the product (caller is
    expected to fall back to manual entry for those fields).
    """
    try:
        resp = requests.get(_OFF_URL.format(barcode=barcode), timeout=_TIMEOUT_S)
    except Exception:
        logger.warning("OFF lookup failed for %s", barcode, exc_info=True)
        return None

    if resp.status_code != 200:
        return None

    payload = resp.json()
    if payload.get("status") != 1:
        return None

    product = payload.get("product") or {}
    nutriments = product.get("nutriments") or {}

    def _num(key: str) -> Optional[float]:
        value = nutriments.get(key)
        return float(value) if isinstance(value, (int, float)) else None

    return OffProduct(
        barcode=barcode,
        name=product.get("product_name") or "Unknown product",
        serving_size_g=_parse_serving_size_grams(product.get("serving_size")),
        kcal_per_100g=_num("energy-kcal_100g"),
        protein_per_100g=_num("proteins_100g"),
        carbs_per_100g=_num("carbohydrates_100g"),
        fat_per_100g=_num("fat_100g"),
        fibre_per_100g=_num("fiber_100g"),
        sugar_per_100g=_num("sugars_100g"),
        image_url=allowed_product_image_url(product.get("image_small_url")),
    )


def allowed_product_image_url(url: Optional[str]) -> Optional[str]:
    """Return ``url`` when it is an https Open Food Facts image, else None."""
    if not isinstance(url, str) or not url.strip():
        return None
    parsed = urlsplit(url.strip())
    if parsed.scheme != "https" or parsed.username or parsed.password:
        return None
    host = (parsed.hostname or "").lower().rstrip(".")
    if host not in _ALLOWED_IMAGE_HOSTS or parsed.port not in (None, 443):
        return None
    return urlunsplit((parsed.scheme, host, parsed.path, parsed.query, ""))


def fetch_product_image(url: Optional[str]) -> Optional[bytes]:
    """Download a product image from an allowlisted host.

    Redirects are followed only when the next URL is also allowlisted.
    Anything else, including a non-image body, is not returned.
    """
    current = allowed_product_image_url(url)
    if current is None:
        return None
    try:
        for _ in range(_MAX_IMAGE_REDIRECTS + 1):
            resp = requests.get(
                current,
                timeout=_TIMEOUT_S,
                allow_redirects=False,
                stream=True,
            )
            try:
                if resp.status_code in (301, 302, 303, 307, 308):
                    current = allowed_product_image_url(
                        urljoin(current, resp.headers.get("Location", ""))
                    )
                    if current is None:
                        return None
                    continue
                if resp.status_code != 200:
                    return None
                content_type = resp.headers.get("Content-Type") or ""
                chunks = []
                total = 0
                for chunk in resp.iter_content(chunk_size=65536):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > _MAX_IMAGE_BYTES:
                        return None
                    chunks.append(chunk)
                data = b"".join(chunks)
            finally:
                try:
                    resp.close()
                except Exception:
                    logger.warning("Product image close failed", exc_info=True)
            if not _looks_like_image(data, content_type):
                return None
            return data
    except Exception:
        logger.warning("Product image lookup failed", exc_info=True)
        return None
    return None


def _looks_like_image(data: bytes, content_type: str) -> bool:
    if not data:
        return False
    ctype = content_type.split(";")[0].strip().lower()
    if ctype.startswith("image/"):
        return True
    if ctype and ctype not in ("application/octet-stream", "binary/octet-stream"):
        return False
    if data.startswith(_IMAGE_MAGIC):
        return True
    return len(data) >= 12 and data.startswith(b"RIFF") and data[8:12] == b"WEBP"


def compute_portion(
    product: OffProduct,
    *,
    grams: Optional[float],
    servings: Optional[float],
) -> dict:
    """Compute absolute nutrition for a portion of an OFF product.

    Exactly one of ``grams`` or ``servings`` must be provided. ``servings``
    requires the product to have a parsable ``serving_size_g``.
    """
    if grams is None and servings is None:
        raise ValueError("Provide either grams or servings")
    if grams is not None and servings is not None:
        raise ValueError("Provide grams OR servings, not both")
    if grams is not None and grams <= 0:
        raise ValueError("grams must be positive")
    if servings is not None and servings <= 0:
        raise ValueError("servings must be positive")
    if product.kcal_per_100g is None:
        raise ValueError(
            "Product has no kcal data; use manual entry instead"
        )

    if servings is not None:
        if product.serving_size_g is None:
            raise ValueError("Product has no serving size; use grams")
        effective_grams = float(servings) * product.serving_size_g
    else:
        effective_grams = float(grams)

    scale = effective_grams / 100.0

    def _scaled(per_100g: Optional[float]) -> Optional[float]:
        if per_100g is None:
            return None
        return round(per_100g * scale, 1)

    return {
        "effective_grams": round(effective_grams, 2),
        "kcal": _scaled(product.kcal_per_100g),
        "protein_g": _scaled(product.protein_per_100g),
        "carbs_g": _scaled(product.carbs_per_100g),
        "fat_g": _scaled(product.fat_per_100g),
        "fibre_g": _scaled(product.fibre_per_100g),
        "sugar_g": _scaled(product.sugar_per_100g),
    }


_SERVING_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*g\b", re.IGNORECASE)


def _parse_serving_size_grams(raw) -> Optional[float]:
    """Parse Open Food Facts' free-form ``serving_size`` (e.g. ``"44 g"``).

    Only accepts gram-denominated sizes; returns ``None`` for ``ml`` etc.
    """
    if not isinstance(raw, str) or not raw.strip():
        return None
    match = _SERVING_RE.match(raw)
    return float(match.group(1)) if match else None
