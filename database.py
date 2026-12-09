from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import aiosqlite
import pandas as pd
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter

from models import ScrapedItem

logger = logging.getLogger(__name__)


class DatabaseManager:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._conn: Optional[aiosqlite.Connection] = None
        self._write_lock = asyncio.Lock()

    async def connect(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self.db_path)
        self._conn.row_factory = aiosqlite.Row

        await self._conn.execute("PRAGMA journal_mode=WAL;")
        await self._conn.execute("PRAGMA synchronous=NORMAL;")
        await self._conn.execute("PRAGMA busy_timeout=5000;")
        await self._conn.execute("PRAGMA temp_store=MEMORY;")

        await self._init_schema()

    async def _init_schema(self) -> None:
        assert self._conn is not None
        async with self._write_lock:
            await self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS items (
                    item_hash    TEXT PRIMARY KEY,
                    sku          TEXT,
                    title        TEXT NOT NULL,
                    price        REAL,
                    currency     TEXT NOT NULL,
                    availability TEXT NOT NULL,
                    rating       INTEGER,
                    url          TEXT NOT NULL,
                    page_number  INTEGER NOT NULL,
                    scraped_at   TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_items_url ON items(url);
                CREATE INDEX IF NOT EXISTS idx_items_page ON items(page_number);

                CREATE TABLE IF NOT EXISTS checkpoints (
                    page_number INTEGER PRIMARY KEY,
                    status      TEXT NOT NULL,
                    items_found INTEGER NOT NULL DEFAULT 0,
                    updated_at  TEXT NOT NULL
                );
                """
            )

            # Auto-migrate older databases created with price REAL NOT NULL
            async with self._conn.execute("PRAGMA table_info(items);") as cursor:
                cols = await cursor.fetchall()
            price_col = next((c for c in cols if c["name"] == "price"), None)
            if price_col and price_col["notnull"] == 1:
                await self._conn.executescript(
                    """
                    ALTER TABLE items RENAME TO items_old;
                    CREATE TABLE items (
                        item_hash    TEXT PRIMARY KEY,
                        sku          TEXT,
                        title        TEXT NOT NULL,
                        price        REAL,
                        currency     TEXT NOT NULL,
                        availability TEXT NOT NULL,
                        rating       INTEGER,
                        url          TEXT NOT NULL,
                        page_number  INTEGER NOT NULL,
                        scraped_at   TEXT NOT NULL
                    );
                    INSERT INTO items SELECT * FROM items_old;
                    DROP TABLE items_old;
                    CREATE INDEX IF NOT EXISTS idx_items_url ON items(url);
                    CREATE INDEX IF NOT EXISTS idx_items_page ON items(page_number);
                    """
                )

            await self._conn.commit()

    async def close(self) -> None:
        if self._conn is not None:
            async with self._write_lock:
                await self._conn.commit()
                await self._conn.close()
                self._conn = None

    async def reset_checkpoints(self) -> None:
        assert self._conn is not None
        async with self._write_lock:
            await self._conn.execute("DELETE FROM checkpoints;")
            await self._conn.commit()
            logger.info("Cleared existing checkpoints due to --reset.")

    async def get_completed_pages(self) -> set[int]:
        assert self._conn is not None
        async with self._conn.execute(
            "SELECT page_number FROM checkpoints WHERE status = 'completed';"
        ) as cursor:
            rows = await cursor.fetchall()
            return {int(row["page_number"]) for row in rows}

    async def upsert_items_and_checkpoint(
        self,
        items: list[ScrapedItem],
        page_number: int,
        status: str = "completed",
    ) -> int:
        """Atomically batch-upsert items and update the page checkpoint."""
        assert self._conn is not None
        now = datetime.now(timezone.utc).isoformat()

        rows = [
            (
                item.item_hash,
                item.sku,
                item.title,
                item.price,
                item.currency,
                item.availability,
                item.rating,
                item.url,
                item.page_number,
                item.scraped_at,
            )
            for item in items
        ]

        async with self._write_lock:
            if rows:
                await self._conn.executemany(
                    """
                    INSERT INTO items (
                        item_hash, sku, title, price, currency,
                        availability, rating, url, page_number, scraped_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(item_hash) DO UPDATE SET
                        sku          = excluded.sku,
                        title        = excluded.title,
                        price        = excluded.price,
                        currency     = excluded.currency,
                        availability = excluded.availability,
                        rating       = excluded.rating,
                        url          = excluded.url,
                        page_number  = excluded.page_number,
                        scraped_at   = excluded.scraped_at;
                    """,
                    rows,
                )

            await self._conn.execute(
                """
                INSERT INTO checkpoints (page_number, status, items_found, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(page_number) DO UPDATE SET
                    status      = excluded.status,
                    items_found = excluded.items_found,
                    updated_at  = excluded.updated_at;
                """,
                (page_number, status, len(rows), now),
            )
            await self._conn.commit()

        return len(rows)

    async def mark_page_failed(self, page_number: int) -> None:
        assert self._conn is not None
        now = datetime.now(timezone.utc).isoformat()
        async with self._write_lock:
            await self._conn.execute(
                """
                INSERT INTO checkpoints (page_number, status, items_found, updated_at)
                VALUES (?, 'failed', 0, ?)
                ON CONFLICT(page_number) DO UPDATE SET
                    status      = 'failed',
                    items_found = 0,
                    updated_at  = excluded.updated_at;
                """,
                (page_number, now),
            )
            await self._conn.commit()

    async def count_items(self) -> int:
        assert self._conn is not None
        async with self._conn.execute("SELECT COUNT(*) AS cnt FROM items;") as cursor:
            row = await cursor.fetchone()
            return int(row["cnt"]) if row else 0

    async def export_reports(self, output_dir: Path) -> tuple[Path, Path]:
        """Export deduplicated items from SQLite to clean CSV and styled XLSX reports."""
        assert self._conn is not None
        output_dir.mkdir(parents=True, exist_ok=True)
        csv_path = output_dir / "catalog_export.csv"
        xlsx_path = output_dir / "catalog_export.xlsx"

        async with self._conn.execute(
            """
            SELECT
                item_hash, sku, title, price, currency,
                availability, rating, url, page_number, scraped_at
            FROM items
            ORDER BY page_number ASC, title ASC;
            """
        ) as cursor:
            rows = await cursor.fetchall()
            columns = [desc[0] for desc in cursor.description]

        records = [dict(row) for row in rows]
        await asyncio.to_thread(
            self._write_export_files, records, columns, csv_path, xlsx_path
        )
        return csv_path, xlsx_path

    @staticmethod
    def _write_export_files(
        records: list[dict[str, object]],
        columns: list[str],
        csv_path: Path,
        xlsx_path: Path,
    ) -> None:
        df = pd.DataFrame(records, columns=columns)
        df.to_csv(csv_path, index=False, encoding="utf-8-sig")

        with pd.ExcelWriter(xlsx_path, engine="openpyxl") as writer:
            df.to_excel(writer, index=False, sheet_name="Catalog")
            ws = writer.sheets["Catalog"]

            ws.freeze_panes = "A2"
            if len(columns) > 0:
                last_col = get_column_letter(len(columns))
                ws.auto_filter.ref = f"A1:{last_col}{max(len(df) + 1, 1)}"

            bold_font = Font(bold=True)
            for col_idx, col_name in enumerate(columns, start=1):
                header_cell = ws.cell(row=1, column=col_idx)
                header_cell.font = bold_font

                max_len = len(str(col_name))
                if not df.empty:
                    series_max = max(
                        (len(str(v)) for v in df[col_name] if pd.notna(v)),
                        default=0,
                    )
                    max_len = max(max_len, series_max)

                col_letter = get_column_letter(col_idx)
                ws.column_dimensions[col_letter].width = min(max_len + 4, 65)