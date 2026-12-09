from __future__ import annotations

import argparse
from pathlib import Path
from typing import Optional

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def str_to_bool(value: str) -> bool:
    """Convert CLI string flags like 'true'/'false' into booleans."""
    normalized = value.strip().lower()
    if normalized in {"true", "1", "yes", "y", "on"}:
        return True
    if normalized in {"false", "0", "no", "n", "off"}:
        return False
    raise argparse.ArgumentTypeError(f"Invalid boolean value: {value!r}")


def parse_pages_spec(spec: str) -> list[int]:
    """
    Parse page specifications into a sorted, deduplicated list of page numbers.

    Supported formats:
      - "10"      -> [1, 2, ..., 10]
      - "1-50"    -> [1, 2, ..., 50]
      - "1,3,5-7" -> [1, 3, 5, 6, 7]
    """
    raw = spec.strip()
    if not raw:
        raise ValueError("Pages specification cannot be empty.")

    if raw.isdigit():
        count = int(raw)
        if count < 1:
            raise ValueError("Page count must be at least 1.")
        return list(range(1, count + 1))

    pages: set[int] = set()
    for part in raw.split(","):
        token = part.strip()
        if not token:
            continue
        if "-" in token:
            bounds = token.split("-", maxsplit=1)
            if len(bounds) != 2 or not bounds[0].isdigit() or not bounds[1].isdigit():
                raise ValueError(f"Invalid page range: {token!r}")
            start, end = int(bounds[0]), int(bounds[1])
            if start < 1 or end < start:
                raise ValueError(f"Invalid page bounds: {start}-{end}")
            pages.update(range(start, end + 1))
        elif token.isdigit():
            page_num = int(token)
            if page_num < 1:
                raise ValueError(f"Page number must be >= 1: {page_num}")
            pages.add(page_num)
        else:
            raise ValueError(f"Invalid page token: {token!r}")

    if not pages:
        raise ValueError(f"No valid pages parsed from: {spec!r}")
    return sorted(pages)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_prefix="SCRAPER_",
        extra="ignore",
    )

    # SWAP TARGET: Replace with any paginated URL template containing `{page}`.
    base_url: str = Field(
        default="https://books.toscrape.com/catalogue/page-{page}.html",
        description="Paginated URL template containing a `{page}` placeholder.",
    )
    pages: str = Field(default="1-5", description="Page range or count (e.g., '1-50' or '10').")
    concurrency: int = Field(default=5, ge=1, le=50)
    output_dir: Path = Field(default=Path("./output"))
    headless: bool = Field(default=True)
    reset: bool = Field(default=False)

    # Tuning parameters (configurable via .env)
    jitter_min: float = Field(default=0.5, ge=0.0)
    jitter_max: float = Field(default=1.5, ge=0.0)
    timeout_ms: int = Field(default=30_000, ge=1_000)
    selector_timeout_ms: int = Field(default=10_000, ge=1_000)

    @field_validator("base_url")
    @classmethod
    def validate_base_url(cls, v: str) -> str:
        url = v.strip()
        if "{page}" not in url:
            raise ValueError("base_url must contain a '{page}' placeholder.")
        if not url.startswith(("http://", "https://")):
            raise ValueError("base_url must start with 'http://' or 'https://'.")
        return url

    @field_validator("pages")
    @classmethod
    def validate_pages(cls, v: str) -> str:
        parse_pages_spec(v)
        return v

    @property
    def page_numbers(self) -> list[int]:
        return parse_pages_spec(self.pages)

    @property
    def db_path(self) -> Path:
        return self.output_dir / "scraper.db"

    @property
    def error_log_path(self) -> Path:
        return self.output_dir / "errors.jsonl"


def load_settings(argv: Optional[list[str]] = None) -> Settings:
    """Parse CLI arguments and merge them over .env / default settings."""
    parser = argparse.ArgumentParser(
        description="Production-grade asynchronous Playwright + BeautifulSoup catalog scraper."
    )
    parser.add_argument(
        "--base-url",
        type=str,
        default=None,
        help="Paginated URL template containing '{page}' (default from .env or books.toscrape.com).",
    )
    parser.add_argument(
        "--pages",
        type=str,
        default=None,
        help="Pages to scrape: count ('10'), range ('1-50'), or list ('1,3,5-8').",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=None,
        help="Maximum concurrent Playwright worker pages (default: 5).",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Directory for SQLite DB, exports, and errors.jsonl (default: ./output).",
    )
    parser.add_argument(
        "--headless",
        type=str_to_bool,
        default=None,
        help="Run Chromium headless: true/false (default: true).",
    )
    parser.add_argument(
        "--reset",
        action="store_true",
        default=False,
        help="Clear existing page checkpoints and re-scrape from scratch.",
    )

    args = parser.parse_args(argv)

    overrides: dict[str, object] = {}
    if args.base_url is not None:
        overrides["base_url"] = args.base_url
    if args.pages is not None:
        overrides["pages"] = args.pages
    if args.concurrency is not None:
        overrides["concurrency"] = args.concurrency
    if args.output_dir is not None:
        overrides["output_dir"] = args.output_dir
    if args.headless is not None:
        overrides["headless"] = args.headless
    if args.reset:
        overrides["reset"] = True

    settings = Settings(**overrides)
    if settings.jitter_max < settings.jitter_min:
        raise ValueError("SCRAPER_JITTER_MAX must be >= SCRAPER_JITTER_MIN.")
    return settings