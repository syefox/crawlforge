from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import urlparse, urlunparse

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

CURRENCY_SYMBOL_MAP = {
    "£": "GBP",
    "$": "USD",
    "€": "EUR",
    "¥": "JPY",
}

KNOWN_CURRENCY_CODES = ("USD", "GBP", "EUR", "JPY", "EGP", "AED", "SAR", "CAD", "AUD")
PRICE_REGEX = re.compile(r"(\d[\d,]*\.?\d*)")


class ScrapedItem(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    title: str = Field(min_length=1)
    price: Optional[float] = Field(default=None, ge=0.0)
    currency: str = Field(default="N/A", min_length=1)
    availability: str = Field(default="Check Listing", min_length=1)
    rating: Optional[int] = Field(default=None, ge=1, le=5)
    sku: Optional[str] = Field(default=None)
    url: str = Field(min_length=1)
    page_number: int = Field(ge=1)
    scraped_at: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    item_hash: str = Field(default="")

    @field_validator("price", mode="before")
    @classmethod
    def normalize_price(cls, value: Any) -> Optional[float]:
        """Convert currency strings like '£51.77' or '$1,299.50' into floats, or None if missing."""
        if value is None:
            return None
        if isinstance(value, (int, float)):
            return round(float(value), 2)
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return None
            match = PRICE_REGEX.search(stripped)
            if not match:
                raise ValueError(f"Could not extract numeric price from {value!r}")
            cleaned = match.group(1).replace(",", "")
            return round(float(cleaned), 2)
        raise ValueError(f"Unsupported price type: {type(value).__name__}")

    @field_validator("currency", mode="before")
    @classmethod
    def normalize_currency(cls, value: Any) -> str:
        if not value or not isinstance(value, str) or not value.strip():
            return "N/A"
        raw = value.strip()
        for symbol, code in CURRENCY_SYMBOL_MAP.items():
            if symbol in raw:
                return code
        upper = raw.upper()
        for code in KNOWN_CURRENCY_CODES:
            if code in upper:
                return code
        if any(ch.isdigit() for ch in raw):
            return "N/A"
        return upper[:10]

    @field_validator("availability", mode="before")
    @classmethod
    def normalize_availability(cls, value: Any) -> str:
        if value is None or not str(value).strip():
            return "Check Listing"
        return str(value).strip()

    @field_validator("sku", mode="before")
    @classmethod
    def normalize_sku(cls, value: Any) -> Optional[str]:
        if value is None:
            return None
        cleaned = str(value).strip()
        return cleaned if cleaned else None

    @field_validator("url")
    @classmethod
    def canonicalize_url(cls, value: str) -> str:
        """Enforce absolute http/https URLs and strip fragments for stable keys."""
        parsed = urlparse(value.strip())
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError(f"Invalid canonical URL: {value!r}")
        normalized = urlunparse(
            (
                parsed.scheme.lower(),
                parsed.netloc.lower(),
                parsed.path,
                parsed.params,
                parsed.query,
                "",
            )
        )
        return normalized

    @model_validator(mode="after")
    def compute_item_hash(self) -> "ScrapedItem":
        """Compute deterministic SHA-256 identity from SKU (if present) or canonical URL."""
        identity_key = f"sku:{self.sku.lower()}" if self.sku else f"url:{self.url}"
        self.item_hash = hashlib.sha256(identity_key.encode("utf-8")).hexdigest()
        return self