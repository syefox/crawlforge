from __future__ import annotations

import logging
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup, Tag
from pydantic import ValidationError

from models import ScrapedItem

logger = logging.getLogger(__name__)

# Site-specific CSS selector profiles (auto-selected by URL domain)
SITE_PROFILES: dict[str, dict[str, str]] = {
    "books": {
        "wait_for": "article.product_pod",
        "card": "article.product_pod",
        "title": "h3 a",
        "link": "h3 a",
        "price": "p.price_color",
        "availability": "p.instock.availability",
        "rating": "p.star-rating",
    },
    "amazon": {
        "wait_for": "div[data-component-type='s-search-result']",
        "card": "div[data-component-type='s-search-result'][data-asin]:not([data-asin=''])",
        "title": "div[data-cy='title-recipe'] h2 span, h2 span, h2",
        "link": "div[data-cy='title-recipe'] a.a-link-normal[href], a.a-link-normal[href*='/dp/']",
        "price": "div[data-cy='price-recipe'] span.a-price:not([data-a-strike='true']):not(.a-text-price) span.a-offscreen",
        "availability": "div[data-cy='delivery-recipe']",
        "rating": "div[data-cy='reviews-block'] span.a-icon-alt, span.a-icon-alt",
    },
    "noon": {
        "wait_for": "[data-qa='plp-product-box']",
        "card": "[data-qa='plp-product-box']",
        "title": "[data-qa='plp-product-box-name']",
        "link": "a[href*='/p/'], a[href]",
        "price": "[data-qa='plp-product-box-price'] strong",
        "availability": "[data-qa='product-noon-express']",
        "rating": "[data-qa*='rating'], [class*='rating']",
    },
    "penske": {
        "wait_for": "a[href*='/cars/details-']",
        "card": "[data-vin], .vehicle-card, .inventory-item, [class*='vehicle-card'], [class*='inventory-card'], article",
        "title": "h1, h2, h3, h4, [class*='title'], a[href*='/cars/details-']",
        "link": "a[href*='/cars/details-']",
        "price": "[data-price], [class*='price']",
        "availability": "[class*='mileage'], [class*='odometer'], [class*='condition'], [class*='location'], [class*='dealer']",
        "rating": "",
    },
}

SELECTORS: dict[str, str] = SITE_PROFILES["books"]

STAR_RATING_MAP: dict[str, int] = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
}

NOON_FULFILLMENT_LABELS: dict[str, str] = {
    "noon-express": "Noon Express",
    "noon-marketplace": "Noon Marketplace",
    "supermall": "Noon Supermall",
    "global": "Noon Global",
}

NUMERIC_RATING_REGEX = re.compile(r"\b([1-5](?:\.\d+)?)\b")
CURRENCY_PRICE_REGEX = re.compile(r"([£$€¥]\s*\d[\d,]*(?:\.\d{1,2})?)")
NOON_SKU_REGEX = re.compile(r"/([A-Za-z0-9]+)/p(?:/|$)")
VIN_REGEX = re.compile(r"\b([A-HJ-NPR-Z0-9]{17})\b")
PENSKE_PRICE_REGEX = re.compile(r"\$\s*(\d{1,3}(?:,\d{3})+|\d{4,})(?:\.\d{2})?(?!\s*(?:/|per)\s*mo)")
PENSKE_MILEAGE_REGEX = re.compile(r"\b(\d{1,3}(?:,\d{3})+|\d+)\s*(?:mi\.?|miles)\b", re.IGNORECASE)
PENSKE_CONDITION_REGEX = re.compile(r"\b(Certified Pre-Owned|Pre-Owned|Used|New)\b", re.IGNORECASE)
SAVED_FROM_URL_REGEX = re.compile(r"saved from url=\(\d+\)(https?://\S+)")


def detect_site_key(url: str) -> str:
    """Identify which site profile to use based on the target URL's domain."""
    host = urlparse(url).netloc.lower()
    if "amazon." in host:
        return "amazon"
    if "noon.com" in host:
        return "noon"
    if "penskeautomotive.com" in host or "penskecars.com" in host:
        return "penske"
    return "books"


def get_selectors_for_url(url: str) -> dict[str, str]:
    """Return the matching CSS selector profile based on the target URL's domain."""
    return SITE_PROFILES[detect_site_key(url)]


def _extract_rating(card: Tag, selector: str) -> int | None:
    if not selector:
        return None
    rating_el = card.select_one(selector)
    if not rating_el:
        return None

    # CSS class ratings (books.toscrape.com: "star-rating Four")
    for css_class in rating_el.get("class", []):
        mapped = STAR_RATING_MAP.get(css_class.lower())
        if mapped is not None:
            return mapped

    # Text ratings (Amazon "4.6 out of 5 stars", Noon "4.5")
    text = rating_el.get_text(" ", strip=True)
    match = NUMERIC_RATING_REGEX.search(text)
    if match:
        val = float(match.group(1))
        if 1.0 <= val <= 5.0:
            return max(1, min(5, round(val)))

    return None


# ----------------------------- Amazon Extractor -----------------------------


def _extract_amazon_price(card: Tag, selectors: dict[str, str]) -> tuple[str, str]:
    price_el = card.select_one(selectors["price"])
    if price_el:
        text = price_el.get_text(" ", strip=True)
        if text:
            return text, text

    price_container = card.select_one(
        "div[data-cy='price-recipe'] span.a-price:not([data-a-strike='true']):not(.a-text-price)"
    )
    if price_container:
        sym = price_container.select_one("span.a-price-symbol")
        whole = price_container.select_one("span.a-price-whole")
        frac = price_container.select_one("span.a-price-fraction")
        if whole:
            sym_txt = sym.get_text(strip=True) if sym else "$"
            whole_txt = whole.get_text(strip=True).rstrip(".")
            frac_txt = frac.get_text(strip=True) if frac else "00"
            combined = f"{sym_txt}{whole_txt}.{frac_txt}"
            return combined, combined

    atc_price_el = card.select_one("[data-csa-c-price-to-pay]")
    if atc_price_el and atc_price_el.get("data-csa-c-price-to-pay"):
        return str(atc_price_el["data-csa-c-price-to-pay"]), "USD"

    secondary_el = card.select_one("div[data-cy='secondary-offer-recipe']")
    if secondary_el:
        match = CURRENCY_PRICE_REGEX.search(secondary_el.get_text(" ", strip=True))
        if match:
            val = match.group(1)
            return val, val

    return "", ""


def _extract_amazon_availability(card: Tag, selectors: dict[str, str]) -> str:
    delivery_el = card.select_one(selectors["availability"])
    if delivery_el:
        parts: list[str] = []
        primary_msg = delivery_el.select_one(".udm-primary-delivery-message")
        if primary_msg:
            msg_text = " ".join(primary_msg.get_text(" ", strip=True).split())
            if msg_text:
                parts.append(msg_text)

        for row in delivery_el.select("span.a-size-small.a-color-base"):
            ship_text = " ".join(row.get_text(" ", strip=True).split())
            if ship_text and ship_text not in parts:
                parts.append(ship_text)

        if parts:
            return " | ".join(parts)

        fallback_text = " ".join(delivery_el.get_text(" ", strip=True).split())
        if fallback_text:
            return fallback_text

    if card.select_one("div[data-cy='add-to-cart']"):
        return "In stock"

    return "Check Listing"


def _extract_amazon_card(
    card: Tag,
    page_url: str,
    page_number: int,
    selectors: dict[str, str],
) -> dict[str, Any]:
    asin = str(card.get("data-asin") or "").strip() or None

    title_el = card.select_one(selectors["title"])
    title = " ".join(title_el.get_text(" ", strip=True).split()) if title_el else ""

    parsed_page = urlparse(page_url)
    if asin and parsed_page.scheme in {"http", "https"} and parsed_page.netloc:
        canonical_url = f"{parsed_page.scheme}://{parsed_page.netloc}/dp/{asin}"
    else:
        link_el = card.select_one(selectors["link"])
        href = str(link_el.get("href", "")).strip() if link_el else ""
        canonical_url = urljoin(page_url, href) if href else ""

    raw_price, raw_currency = _extract_amazon_price(card, selectors)
    availability = _extract_amazon_availability(card, selectors)
    rating = _extract_rating(card, selectors["rating"])

    return {
        "title": title,
        "price": raw_price,
        "currency": raw_currency,
        "availability": availability,
        "rating": rating,
        "sku": asin,
        "url": canonical_url,
        "page_number": page_number,
    }


# ------------------------------ Noon Extractor ------------------------------


def _infer_noon_currency(url: str) -> str:
    """Infer currency from Noon's country locale path (Noon uses a custom icon glyph for AED)."""
    path = urlparse(url).path.lower()
    if "/saudi-" in path:
        return "SAR"
    if "/egypt-" in path:
        return "EGP"
    return "AED"


def _extract_noon_card(
    card: Tag,
    page_url: str,
    page_number: int,
    selectors: dict[str, str],
) -> dict[str, Any]:
    title_el = card.select_one(selectors["title"])
    title = ""
    if title_el:
        title = " ".join(
            str(title_el.get("title") or title_el.get_text(" ", strip=True)).split()
        )

    link_el = card.select_one(selectors["link"])
    href = str(link_el.get("href", "")).strip() if link_el else ""
    full_url = urljoin(page_url, href) if href else ""

    # Strip Noon's long tracking query (?o=...&pcl=...) to keep canonical URLs clean
    sku: str | None = None
    canonical_url = full_url
    if full_url:
        parsed = urlparse(full_url)
        sku_match = NOON_SKU_REGEX.search(parsed.path)
        if sku_match:
            sku = sku_match.group(1)
        if parsed.scheme in {"http", "https"} and parsed.netloc:
            canonical_url = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"

    # Extract active selling price (ignoring strikeThrough oldPrice)
    raw_price = ""
    price_el = card.select_one(selectors["price"])
    if price_el:
        raw_price = price_el.get_text(" ", strip=True)
    else:
        selling_el = card.select_one("[data-qa='plp-product-box-price'] [class*='sellingPrice']")
        if selling_el:
            raw_price = selling_el.get_text(" ", strip=True)

    currency = _infer_noon_currency(canonical_url or page_url)

    # Extract fulfillment / delivery info
    avail_parts: list[str] = []
    fulfill_el = card.select_one(selectors["availability"])
    if fulfill_el:
        badge_img = fulfill_el.select_one("img[alt]")
        if badge_img and badge_img.get("alt"):
            raw_alt = str(badge_img["alt"]).strip().lower()
            avail_parts.append(NOON_FULFILLMENT_LABELS.get(raw_alt, raw_alt.title()))
        extra_text = " ".join(fulfill_el.get_text(" ", strip=True).split())
        if extra_text:
            avail_parts.append(extra_text)

    delivery_el = card.select_one("[class*='estimatedDelivery'], [data-qa*='delivery']")
    if delivery_el:
        del_text = " ".join(delivery_el.get_text(" ", strip=True).split())
        if del_text and del_text not in avail_parts:
            avail_parts.append(del_text)

    availability = " | ".join(avail_parts) if avail_parts else "In stock"
    rating = _extract_rating(card, selectors["rating"])

    return {
        "title": title,
        "price": raw_price,
        "currency": currency,
        "availability": availability,
        "rating": rating,
        "sku": sku,
        "url": canonical_url,
        "page_number": page_number,
    }


# --------------------------- PenskeCars Extractor ---------------------------


def _find_penske_cards(soup: BeautifulSoup, selectors: dict[str, str]) -> list[Tag]:
    """
    Locate PenskeCars vehicle cards reliably using explicit card selectors first,
    then falling back to enclosing containers around unique `/cars/details-` links.
    """
    explicit_cards = [
        el
        for el in soup.select(selectors["card"])
        if el.get("data-vin") or el.select_one("a[href*='/cars/details-']")
    ]
    # Keep only leaf-level vehicle cards (exclude wrapper containers holding multiple cars)
    leaf_cards = [
        el
        for el in explicit_cards
        if len({a.get("href", "").split("?")[0] for a in el.select("a[href*='/cars/details-']")}) <= 1
    ]
    if leaf_cards:
        return leaf_cards

    # Fallback: walk up from each unique /cars/details- link to find its card box
    cards: list[Tag] = []
    seen_hrefs: set[str] = set()
    for link in soup.select("a[href*='/cars/details-']"):
        href = str(link.get("href", "")).split("?")[0].strip()
        if not href or href in seen_hrefs:
            continue
        seen_hrefs.add(href)

        candidate: Tag = link
        current = link.parent
        for _ in range(7):
            if not isinstance(current, Tag) or current.name in {"body", "html", "main"}:
                break
            unique_car_links = {
                str(a.get("href", "")).split("?")[0].strip()
                for a in current.select("a[href*='/cars/details-']")
                if a.get("href")
            }
            if len(unique_car_links) > 1:
                break
            candidate = current
            current = current.parent
        cards.append(candidate)

    return cards


def _title_from_penske_slug(url: str) -> str:
    """Turn '/cars/details-2026-Ford-Bronco-1FMEE0RRXTLA71939' into '2026 Ford Bronco'."""
    path = urlparse(url).path.rstrip("/")
    segment = path.rsplit("/", maxsplit=1)[-1]
    if segment.lower().startswith("details-"):
        segment = segment[8:]
    parts = segment.split("-")
    if parts and VIN_REGEX.fullmatch(parts[-1]):
        parts = parts[:-1]
    return " ".join(parts).strip()


def _extract_penske_card(
    card: Tag,
    page_url: str,
    page_number: int,
    selectors: dict[str, str],
) -> dict[str, Any]:
    link_el = card.select_one(selectors["link"])
    if link_el is None and card.name == "a" and "/cars/details-" in str(card.get("href", "")):
        link_el = card

    href = str(link_el.get("href", "")).strip() if link_el else ""
    canonical_url = urljoin(page_url, href.split("?")[0]) if href else ""

    # Extract 17-char VIN as SKU
    vin = str(card.get("data-vin") or "").strip().upper() or None
    if not vin and canonical_url:
        vin_match = VIN_REGEX.search(canonical_url.upper())
        if vin_match:
            vin = vin_match.group(1)
    if not vin:
        card_text_upper = card.get_text(" ", strip=True).upper()
        vin_match = VIN_REGEX.search(card_text_upper)
        if vin_match:
            vin = vin_match.group(1)

    # Extract title (skip generic CTA button text)
    ignored_cta = {"view details", "details", "check availability", "more info", "save"}
    title = ""
    for el in card.select(selectors["title"]):
        txt = " ".join(el.get_text(" ", strip=True).split())
        if txt and txt.lower() not in ignored_cta and len(txt) >= 4:
            title = txt
            break
    if not title and canonical_url:
        title = _title_from_penske_slug(canonical_url)

    # Extract vehicle price (ignoring monthly payment strings like "$499/mo")
    raw_price = ""
    data_price_el = card.select_one("[data-price]")
    if data_price_el and data_price_el.get("data-price"):
        raw_price = str(data_price_el["data-price"]).strip()

    if not raw_price:
        for price_el in card.select("[class*='price']"):
            match = PENSKE_PRICE_REGEX.search(price_el.get_text(" ", strip=True))
            if match:
                raw_price = f"${match.group(1)}"
                break

    if not raw_price:
        match = PENSKE_PRICE_REGEX.search(card.get_text(" ", strip=True))
        if match:
            raw_price = f"${match.group(1)}"

    # Extract condition & mileage into availability column
    full_text = " ".join(card.get_text(" ", strip=True).split())
    avail_parts: list[str] = []
    cond_match = PENSKE_CONDITION_REGEX.search(full_text)
    if cond_match:
        avail_parts.append(cond_match.group(1))
    miles_match = PENSKE_MILEAGE_REGEX.search(full_text)
    if miles_match:
        avail_parts.append(f"{miles_match.group(1)} mi")

    availability = " | ".join(avail_parts) if avail_parts else "Available"

    return {
        "title": title,
        "price": raw_price,
        "currency": "USD",
        "availability": availability,
        "rating": None,
        "sku": vin,
        "url": canonical_url,
        "page_number": page_number,
    }


# ----------------------------- Books Extractor ------------------------------


def _extract_books_card(
    card: Tag,
    page_url: str,
    page_number: int,
    selectors: dict[str, str],
) -> dict[str, Any]:
    title_el = card.select_one(selectors["title"])
    link_el = card.select_one(selectors["link"])
    price_el = card.select_one(selectors["price"])
    avail_el = card.select_one(selectors["availability"])

    title = ""
    if title_el:
        title = str(title_el.get("title") or title_el.get_text(" ", strip=True)).strip()

    href = str(link_el.get("href", "")).strip() if link_el else ""
    canonical_url = urljoin(page_url, href) if href else ""

    raw_price = price_el.get_text(" ", strip=True) if price_el else ""
    availability = (
        avail_el.get_text(" ", strip=True) if avail_el else ""
    ) or "Check Listing"
    rating = _extract_rating(card, selectors["rating"])

    return {
        "title": title,
        "price": raw_price,
        "currency": raw_price,
        "availability": availability,
        "rating": rating,
        "sku": None,
        "url": canonical_url,
        "page_number": page_number,
    }


# ----------------------------- Public Interface -----------------------------


def parse_catalog_page(
    html: str,
    page_url: str,
    page_number: int,
    selectors: dict[str, str] | None = None,
) -> tuple[list[ScrapedItem], list[dict[str, Any]]]:
    """
    Parse a catalog HTML snapshot into validated ScrapedItem instances.

    Returns:
        (valid_items, parse_errors) so malformed cards never crash the page batch.
    """
    site_key = detect_site_key(page_url)
    active_selectors = selectors or SITE_PROFILES[site_key]

    soup = BeautifulSoup(html, "lxml")
    if site_key == "penske":
        cards = _find_penske_cards(soup, active_selectors)
    else:
        cards = soup.select(active_selectors["card"])

    valid_items: list[ScrapedItem] = []
    parse_errors: list[dict[str, Any]] = []

    for idx, card in enumerate(cards):
        if site_key == "amazon":
            raw_payload = _extract_amazon_card(card, page_url, page_number, active_selectors)
        elif site_key == "noon":
            raw_payload = _extract_noon_card(card, page_url, page_number, active_selectors)
        elif site_key == "penske":
            raw_payload = _extract_penske_card(card, page_url, page_number, active_selectors)
        else:
            raw_payload = _extract_books_card(card, page_url, page_number, active_selectors)

        try:
            item = ScrapedItem.model_validate(raw_payload)
            valid_items.append(item)
        except ValidationError as exc:
            error_entry = {
                "page": page_number,
                "url": page_url,
                "card_index": idx,
                "error": exc.errors(include_url=False),
                "raw": raw_payload,
            }
            parse_errors.append(error_entry)
            logger.warning(
                "Malformed record skipped on page %d (card %d): %s",
                page_number,
                idx,
                exc.errors(include_url=False),
            )

    return valid_items, parse_errors


def parse_catalog_file(
    html_path: Path,
    page_url: str,
    page_number: int,
    selectors: dict[str, str] | None = None,
) -> tuple[list[ScrapedItem], list[dict[str, Any]]]:
    """Read a downloaded HTML snapshot file from disk and parse all catalog items."""
    html = html_path.read_text(encoding="utf-8", errors="replace")
    return parse_catalog_page(html, page_url, page_number, selectors=selectors)


if __name__ == "__main__":
    # Offline test against any saved browser HTML file:
    #   python parser.py "Online Shopping in Dubai, Abu Dhabi and all UAE.html"
    #   python parser.py "Vehicles for Sale _ PenskeCars.html"
    if len(sys.argv) < 2:
        print("Usage: python parser.py <saved_page.html> [source_url]")
        raise SystemExit(1)

    target_file = Path(sys.argv[1])
    raw_html = target_file.read_text(encoding="utf-8", errors="replace")

    if len(sys.argv) > 2:
        source_url = sys.argv[2]
    else:
        saved_match = SAVED_FROM_URL_REGEX.search(raw_html[:1500])
        if saved_match:
            source_url = saved_match.group(1)
        elif "noon" in target_file.name.lower():
            source_url = "https://www.noon.com/uae-en/search/?page=1&q=test"
        elif "penske" in target_file.name.lower():
            source_url = "https://www.penskeautomotive.com/inventory/Used,Certified%20Pre-Owned/?_page=1"
        elif "amazon" in target_file.name.lower():
            source_url = "https://www.amazon.com/s?k=test&page=1"
        else:
            source_url = "https://books.toscrape.com/catalogue/page-1.html"

    parsed_items, errors = parse_catalog_page(raw_html, source_url, page_number=1)
    print(
        f"Site={detect_site_key(source_url)} | Parsed {len(parsed_items)} valid items "
        f"({len(errors)} errors) from {target_file.name}:"
    )
    for i, rec in enumerate(parsed_items[:10], start=1):
        price_str = f"{rec.currency} {rec.price:,.2f}" if rec.price is not None else "N/A"
        print(
            f"  {i:2d}. [{rec.sku or '-'}] {rec.title[:60]} | {price_str} | "
            f"rating={rec.rating} | {rec.availability}"
        )