# Async Catalog Scraper

A fast, modular Python web scraper built with `asyncio`, Playwright, BeautifulSoup, Pydantic, and SQLite.

I built this to scrape dynamic, multi-page product and vehicle listings without running out of RAM, losing progress on crashes, or ending up with messy duplicate rows. It handles concurrent browser windows, cleans and validates the data on the fly, saves everything to SQLite, exports ready-to-use Excel and CSV files, and includes a terminal viewer so you can browse results right away.

---

## What It Does

- **Runs multiple browser workers in parallel:** Spawns isolated Chromium windows up to your concurrency limit (staggered across the screen when `--headless false` is set so you can actually watch them work).
- **Keeps things light and polite:** Blocks images, fonts, and media to cut bandwidth and speed up page loads, adds a small random delay between requests, and masks `navigator.webdriver`.
- **Retries flaky pages automatically:** Uses `tenacity` (up to 3 tries with exponential backoff) when pages time out, hit HTTP `429`/`5xx`, or miss a selector. Anything that still fails gets logged cleanly to `errors.jsonl` instead of crashing the whole run.
- **Picks up where it left off:** Saves completed page numbers in SQLite. If you hit `Ctrl+C` or lose internet halfway through a 50-page scrape, running the command again skips what's already done.
- **Cleans data & prevents duplicates:** Every item goes through a Pydantic v2 model (converting `"£51.77"` or `"$1,299.00"` into real floats, cleaning URLs, and allowing missing prices). Each record gets a SHA-256 hash based on its SKU/ASIN/VIN or URL, so re-scraping updates existing rows instead of duplicating them.
- **Exports + live CLI viewer:** Writes a formatted `.xlsx` (frozen header, filters, auto-sized columns) and `.csv` at the end of each run. Because SQLite runs in WAL mode, you can also open `reader.py` to search and filter your database _while_ the scraper is still running.

---

## How It Works

Each worker grabs a page number, opens a fresh Chromium window, saves the rendered HTML to a temporary file under `output/tmp_html/`, hands it off to BeautifulSoup (`lxml`) for parsing, validates the items with Pydantic, writes the batch to SQLite, and deletes the temporary HTML file immediately afterward.

```text
async-catalog-scraper/
├── main.py          # Entrypoint: loads config, handles Ctrl+C, runs scraper & exports
├── config.py        # CLI flags merged with .env defaults (parses "10", "1-50", "1,3,5-8")
├── scraper.py       # Playwright worker pool, asset blocking, retries, and errors.jsonl
├── parser.py        # Site-specific BeautifulSoup extractors (also works offline on saved HTML)
├── models.py        # Pydantic v2 validation, price cleanup, and SHA-256 hashing
├── database.py      # Async SQLite (WAL mode), checkpoints, and Excel/CSV export
├── reader.py        # Read-only Rich terminal viewer for browsing scraper.db
├── requirements.txt
└── .env.example
```

---

## Supported Sites

The parser picks the right rules automatically from `--base-url`:

- **Books to Scrape** (`books.toscrape.com`) — Default sandbox target; works out of the box with zero flags.
- **Amazon** (`amazon.*`) — Grabs the ASIN as SKU, strips sponsored redirect junk down to clean `/dp/{ASIN}` links, ignores strike-through list prices, and handles cards with no Buy Box price.
- **Noon** (`noon.com`) — Detects `AED`, `SAR`, or `EGP` from the URL path, pulls the SKU from `/p/` URLs, strips tracking params, and captures Express / Supermall / Marketplace badges.
- **PenskeCars** (`penskeautomotive.com`) — Extracts the 17-character VIN as SKU, vehicle title, cash price (skipping monthly `/mo` estimates), condition, and mileage.

---

## Setup

Requires Python 3.10+.

```bash
git clone [https://github.com/](https://github.com/)<your-username>/<repo-name>.git
cd <repo-name>

python -m venv .venv
# Windows
.venv\Scripts\activate
# macOS / Linux
source .venv/bin/activate

pip install -r requirements.txt
playwright install chromium
```

If you don't want to type CLI flags every time, copy `.env.example` to `.env` and set your defaults there. CLI arguments always override `.env`.

---

## Usage

### Running a Scrape

```bash
# Default target (books.toscrape.com) — pages 1 to 10 with 5 headless workers
python main.py --pages 1-10 --concurrency 5 --output-dir ./output_books

# Amazon — 2 visible windows, separate output folder
python main.py --base-url "[https://www.amazon.com/s?k=mechanical+keyboards&page=](https://www.amazon.com/s?k=mechanical+keyboards&page=){page}" --pages 1-5 --concurrency 2 --headless false --output-dir ./output_amazon

# Noon UAE
python main.py --base-url "[https://www.noon.com/uae-en/search/?page=](https://www.noon.com/uae-en/search/?page=){page}&q=mouse" --pages 1-5 --concurrency 2 --headless false --output-dir ./output_noon

# PenskeCars used & certified pre-owned inventory
python main.py --base-url "[https://www.penskeautomotive.com/inventory/Used,Certified%20Pre-Owned/?_page=](https://www.penskeautomotive.com/inventory/Used,Certified%20Pre-Owned/?_page=){page}" --pages 1-5 --concurrency 2 --headless false --output-dir ./output_penske
```

> Always wrap URLs containing `&` in quotes so your shell doesn't split the command, and use a separate `--output-dir` per site so databases don't mix.

### Resuming & Resetting

```bash
# Pick up where an interrupted run stopped
python main.py --pages 1-50 --concurrency 8 --output-dir ./output_books

# Scrape only specific pages
python main.py --pages 1,3,5-8 --output-dir ./output_books

# Ignore saved checkpoints and start fresh
python main.py --pages 1-5 --output-dir ./output_books --reset
```

### Testing Selectors Offline

Want to tweak selectors without waiting on a browser? Save a page from Chrome (`Ctrl+S`) and run `parser.py` directly on the file:

```bash
python parser.py "saved_page.html"
```

### Browsing Results (`reader.py`)

```bash
# Interactive mode (n = next, p = prev, s = search, q = quit)
python reader.py --db ./output_amazon/scraper.db --interactive

# 4+ star items under £25, cheapest first
python reader.py --db ./output_books/scraper.db --min-rating 4 --max-price 25 --sort price --limit 15

# Search by title, ASIN, SKU, or VIN (most expensive first)
python reader.py --db ./output_noon/scraper.db --search "logitech" --sort price --desc

# Check which pages succeeded or failed
python reader.py --db ./output_amazon/scraper.db --checkpoints
```

---

## Configuration Options

| Flag            | `.env` Variable               | Default              | What It Controls                                 |
| :-------------- | :---------------------------- | :------------------- | :----------------------------------------------- |
| `--base-url`    | `SCRAPER_BASE_URL`            | `books.toscrape.com` | URL template with a `{page}` placeholder         |
| `--pages`       | `SCRAPER_PAGES`               | `1-5`                | Count (`10`), range (`1-50`), or mix (`1,3,5-8`) |
| `--concurrency` | `SCRAPER_CONCURRENCY`         | `5`                  | Max simultaneous Chromium windows (`1`–`50`)     |
| `--output-dir`  | `SCRAPER_OUTPUT_DIR`          | `./output`           | Where `scraper.db`, exports, and logs are saved  |
| `--headless`    | `SCRAPER_HEADLESS`            | `true`               | `true` for background, `false` to see windows    |
| `--reset`       | —                             | `false`              | Clears page checkpoints before starting          |
| —               | `SCRAPER_JITTER_MIN` / `MAX`  | `0.5` / `1.5`        | Random delay (seconds) before each page fetch    |
| —               | `SCRAPER_TIMEOUT_MS`          | `30000`              | Page load timeout (ms)                           |
| —               | `SCRAPER_SELECTOR_TIMEOUT_MS` | `10000`              | Wait timeout for product cards to appear (ms)    |

---

## Output Files

Inside your `--output-dir`, you'll get:

- `scraper.db` — SQLite database (`items` and `checkpoints` tables)
- `catalog_export.xlsx` — Clean, formatted Excel sheet
- `catalog_export.csv` — UTF-8 CSV ready for Excel or pandas
- `errors.jsonl` — Log of any failed pages, CAPTCHA blocks, or skipped cards

---

## Adding a New Site

1. Add a selector profile to `SITE_PROFILES` in `parser.py`.
2. Add a domain match in `detect_site_key()` and a custom `_extract_<site>_card()` helper if the markup needs special handling.
3. Test it against a local saved page with `python parser.py page.html`, then run `main.py` with a fresh `--output-dir`.

---

## Note on Responsible Use

This project is for personal learning and data-engineering practice. Check a site's `robots.txt` and terms of service before scraping, keep concurrency low on strict storefronts (1–2 workers with higher jitter), and don't hammer servers.
