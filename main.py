from __future__ import annotations

import asyncio
import logging
import signal
import sys

from config import load_settings
from database import DatabaseManager
from scraper import AsyncScraper


def configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )


def install_signal_handlers(
    loop: asyncio.AbstractEventLoop,
    stop_event: asyncio.Event,
) -> None:
    logger = logging.getLogger("main")

    def _request_shutdown(sig_name: str) -> None:
        if not stop_event.is_set():
            logger.warning(
                "Received %s — draining active workers and flushing checkpoints...",
                sig_name,
            )
            stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _request_shutdown, sig.name)
        except NotImplementedError:
            # Windows event loops do not support add_signal_handler
            signal.signal(
                sig,
                lambda s, _frame: loop.call_soon_threadsafe(
                    _request_shutdown, signal.Signals(s).name
                ),
            )


async def async_main() -> int:
    configure_logging()
    logger = logging.getLogger("main")

    settings = load_settings()
    settings.output_dir.mkdir(parents=True, exist_ok=True)

    stop_event = asyncio.Event()
    install_signal_handlers(asyncio.get_running_loop(), stop_event)

    db = DatabaseManager(settings.db_path)
    await db.connect()

    try:
        if settings.reset:
            await db.reset_checkpoints()

        target_pages = settings.page_numbers
        completed_pages = await db.get_completed_pages()
        pending_pages = [p for p in target_pages if p not in completed_pages]

        logger.info(
            "Starting run | target=%s | total_pages=%d | skipped_checkpoint=%d | pending=%d | concurrency=%d | headless=%s",
            settings.base_url,
            len(target_pages),
            len(target_pages) - len(pending_pages),
            len(pending_pages),
            settings.concurrency,
            settings.headless,
        )

        scraper = AsyncScraper(settings=settings, db=db, stop_event=stop_event)
        stats = await scraper.run(pending_pages)

        total_stored = await db.count_items()
        csv_path, xlsx_path = await db.export_reports(settings.output_dir)

        status_label = "INTERRUPTED (checkpointed)" if stop_event.is_set() else "COMPLETED"
        logger.info(
            "Run %s | pages_ok=%d | pages_failed=%d | records_upserted=%d | total_unique_in_db=%d | retries=%d | avg_rate=%.2f pages/sec",
            status_label,
            stats.pages_completed,
            stats.pages_failed,
            stats.records_upserted,
            total_stored,
            stats.retries,
            stats.pages_per_sec,
        )
        logger.info("Exports written: %s | %s", csv_path, xlsx_path)
        if stats.pages_failed > 0 or stats.parse_errors > 0:
            logger.info("Failure log: %s", settings.error_log_path)

        return 130 if stop_event.is_set() else 0
    finally:
        await db.close()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(async_main()))