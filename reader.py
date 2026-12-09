from __future__ import annotations

import argparse
import math
import sqlite3
import sys
from pathlib import Path
from typing import Any

from rich import box
from rich.console import Console
from rich.panel import Panel
from rich.prompt import Prompt
from rich.table import Table
from rich.text import Text

console = Console()

SORT_COLUMNS: dict[str, str] = {
    "page": "page_number",
    "price": "price",
    "rating": "rating",
    "title": "title",
    "date": "scraped_at",
}

CURRENCY_SYMBOLS: dict[str, str] = {
    "GBP": "£",
    "USD": "$",
    "EUR": "€",
    "JPY": "¥",
}


def connect_readonly(db_path: Path) -> sqlite3.Connection:
    if not db_path.exists():
        console.print(f"[bold red]Database not found:[/] {db_path}")
        raise SystemExit(1)

    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def format_price(price: float | None, currency: str) -> str:
    if price is None:
        return "—"
    symbol = CURRENCY_SYMBOLS.get(currency.upper(), f"{currency} ")
    return f"{symbol}{price:,.2f}"


def format_rating(rating: int | None) -> Text:
    if rating is None:
        return Text("—", style="dim")
    filled = "★" * rating
    empty = "☆" * (5 - rating)
    color = "yellow" if rating >= 4 else ("orange3" if rating == 3 else "red")
    return Text(f"{filled}{empty}", style=color)


def format_availability(status: str) -> Text:
    lower = status.lower()
    if any(
        kw in lower
        for kw in ("in stock", "delivery", "ships to", "noon", "available", "certified", "used", "new")
    ):
        return Text(status, style="green")
    if "out of stock" in lower or "unavailable" in lower or "sold" in lower:
        return Text(status, style="red")
    return Text(status, style="yellow")


def fetch_summary(conn: sqlite3.Connection) -> dict[str, Any]:
    item_stats = conn.execute(
        """
        SELECT
            COUNT(*)          AS total_items,
            MIN(price)        AS min_price,
            AVG(price)        AS avg_price,
            MAX(price)        AS max_price,
            MAX(scraped_at)   AS last_scraped,
            MAX(CASE WHEN currency != 'N/A' THEN currency END) AS sample_currency
        FROM items;
        """
    ).fetchone()

    cp_stats = conn.execute(
        """
        SELECT
            SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) AS pages_ok,
            SUM(CASE WHEN status = 'failed'    THEN 1 ELSE 0 END) AS pages_failed
        FROM checkpoints;
        """
    ).fetchone()

    return {
        "total_items": item_stats["total_items"] or 0,
        "min_price": item_stats["min_price"],
        "avg_price": item_stats["avg_price"],
        "max_price": item_stats["max_price"],
        "last_scraped": item_stats["last_scraped"] or "Never",
        "currency": item_stats["sample_currency"] or "",
        "pages_ok": cp_stats["pages_ok"] or 0,
        "pages_failed": cp_stats["pages_failed"] or 0,
    }


def render_summary(summary: dict[str, Any], db_path: Path) -> None:
    grid = Table.grid(expand=True, padding=(0, 2))
    for _ in range(4):
        grid.add_column(justify="left")

    cur = summary["currency"]
    if summary["total_items"] > 0 and summary["min_price"] is not None:
        price_range = (
            f"{format_price(summary['min_price'], cur)} – "
            f"{format_price(summary['max_price'], cur)}"
        )
        avg_price = format_price(summary["avg_price"], cur)
    else:
        price_range = "—"
        avg_price = "—"

    last_ts = str(summary["last_scraped"]).replace("T", " ")[:19]

    grid.add_row(
        f"[bold cyan]Items:[/] {summary['total_items']:,}",
        f"[bold green]Avg Price:[/] {avg_price}",
        f"[bold magenta]Price Range:[/] {price_range}",
        f"[bold yellow]Pages:[/] {summary['pages_ok']} ok / [red]{summary['pages_failed']} failed[/]",
    )

    console.print(
        Panel(
            grid,
            title=f"[bold white]Catalog Database[/] [dim]({db_path})[/]",
            subtitle=f"[dim]Last updated: {last_ts} UTC[/]",
            border_style="cyan",
            padding=(0, 1),
        )
    )


def build_filter_clause(args: argparse.Namespace) -> tuple[str, list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []

    if args.search:
        clauses.append("(title LIKE ? OR COALESCE(sku, '') LIKE ?)")
        pattern = f"%{args.search}%"
        params.extend([pattern, pattern])

    if args.min_price is not None:
        clauses.append("price >= ?")
        params.append(args.min_price)

    if args.max_price is not None:
        clauses.append("price <= ?")
        params.append(args.max_price)

    if args.min_rating is not None:
        clauses.append("rating >= ?")
        params.append(args.min_rating)

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    return where_sql, params


def fetch_items(
    conn: sqlite3.Connection,
    args: argparse.Namespace,
    page: int,
) -> tuple[list[sqlite3.Row], int]:
    where_sql, params = build_filter_clause(args)

    total_matched = conn.execute(
        f"SELECT COUNT(*) FROM items {where_sql};",
        params,
    ).fetchone()[0]

    sort_col = SORT_COLUMNS[args.sort]
    direction = "DESC" if args.desc else "ASC"
    offset = (page - 1) * args.limit

    rows = conn.execute(
        f"""
        SELECT
            title, price, currency, rating, availability,
            page_number, url, sku
        FROM items
        {where_sql}
        ORDER BY {sort_col} {direction}, title ASC
        LIMIT ? OFFSET ?;
        """,
        [*params, args.limit, offset],
    ).fetchall()

    return rows, int(total_matched)


def render_items_table(
    rows: list[sqlite3.Row],
    page: int,
    total_pages: int,
    total_matched: int,
    offset: int,
) -> None:
    if not rows:
        console.print("[yellow]No records match your filters.[/]")
        return

    table = Table(
        title=f"Showing {offset + 1}–{offset + len(rows)} of {total_matched:,} matching items (Page {page}/{total_pages})",
        box=box.ROUNDED,
        header_style="bold white on grey23",
        row_styles=["none", "dim"],
        expand=True,
    )

    table.add_column("#", justify="right", style="dim", width=4, no_wrap=True)
    table.add_column("Title", ratio=4, overflow="ellipsis")
    table.add_column("Price", justify="right", style="bold green", no_wrap=True)
    table.add_column("Rating", justify="center", no_wrap=True)
    table.add_column("Availability", ratio=2, overflow="ellipsis")
    table.add_column("Src Pg", justify="right", style="cyan", no_wrap=True)
    table.add_column("Link", justify="center", no_wrap=True)

    for idx, row in enumerate(rows, start=offset + 1):
        title_text = Text(row["title"])
        link_text = Text("Open ↗", style=f"cyan underline link {row['url']}")
        table.add_row(
            str(idx),
            title_text,
            format_price(
                float(row["price"]) if row["price"] is not None else None,
                str(row["currency"]),
            ),
            format_rating(row["rating"]),
            format_availability(str(row["availability"])),
            str(row["page_number"]),
            link_text,
        )

    console.print(table)


def render_checkpoints(conn: sqlite3.Connection) -> None:
    rows = conn.execute(
        """
        SELECT page_number, status, items_found, updated_at
        FROM checkpoints
        ORDER BY page_number ASC;
        """
    ).fetchall()

    if not rows:
        console.print("[yellow]No checkpoints recorded yet.[/]")
        return

    table = Table(
        title=f"Scrape Checkpoints ({len(rows)} pages tracked)",
        box=box.SIMPLE_HEAVY,
        header_style="bold cyan",
    )
    table.add_column("Page", justify="right", style="bold")
    table.add_column("Status", justify="center")
    table.add_column("Items Found", justify="right")
    table.add_column("Updated At (UTC)", style="dim")

    for row in rows:
        status_style = "green" if row["status"] == "completed" else "bold red"
        table.add_row(
            str(row["page_number"]),
            Text(row["status"], style=status_style),
            str(row["items_found"]),
            str(row["updated_at"]).replace("T", " ")[:19],
        )

    console.print(table)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Read and display scraped catalog data from SQLite."
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=Path("./output/scraper.db"),
        help="Path to SQLite database (default: ./output/scraper.db).",
    )
    parser.add_argument(
        "--search",
        type=str,
        default=None,
        help="Filter items whose title or SKU contains this text.",
    )
    parser.add_argument("--min-price", type=float, default=None, help="Minimum price filter.")
    parser.add_argument("--max-price", type=float, default=None, help="Maximum price filter.")
    parser.add_argument(
        "--min-rating",
        type=int,
        choices=[1, 2, 3, 4, 5],
        default=None,
        help="Minimum star rating (1–5).",
    )
    parser.add_argument(
        "--sort",
        choices=list(SORT_COLUMNS.keys()),
        default="page",
        help="Sort column (default: page).",
    )
    parser.add_argument("--desc", action="store_true", help="Sort descending.")
    parser.add_argument("--limit", type=int, default=20, help="Rows per page (default: 20).")
    parser.add_argument("--page", type=int, default=1, help="Page number to view (default: 1).")
    parser.add_argument(
        "--checkpoints",
        action="store_true",
        help="Show scrape checkpoint status instead of items.",
    )
    parser.add_argument(
        "-i",
        "--interactive",
        action="store_true",
        help="Browse pages interactively (n=next, p=prev, s=search, q=quit).",
    )
    return parser.parse_args(argv)


def main() -> int:
    args = parse_args()
    conn = connect_readonly(args.db)

    try:
        summary = fetch_summary(conn)

        if args.checkpoints:
            render_summary(summary, args.db)
            render_checkpoints(conn)
            return 0

        current_page = max(1, args.page)

        while True:
            rows, total_matched = fetch_items(conn, args, current_page)
            total_pages = max(1, math.ceil(total_matched / max(1, args.limit)))
            current_page = min(current_page, total_pages)
            offset = (current_page - 1) * args.limit

            if args.interactive:
                console.clear()

            render_summary(summary, args.db)
            render_items_table(rows, current_page, total_pages, total_matched, offset)

            if not args.interactive:
                break

            action = Prompt.ask(
                "[bold cyan]Command[/] [dim]([n]ext, [p]rev, [s]earch, [q]uit)[/]",
                default="n" if current_page < total_pages else "q",
            ).strip().lower()

            if action == "n" and current_page < total_pages:
                current_page += 1
            elif action == "p" and current_page > 1:
                current_page -= 1
            elif action == "s":
                query = Prompt.ask("Search title/SKU (leave empty to clear)", default="")
                args.search = query.strip() or None
                current_page = 1
            elif action == "q":
                break

        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())