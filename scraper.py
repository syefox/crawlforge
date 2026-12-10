from __future__ import annotations

import asyncio
import json
import logging
import random
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from playwright.async_api import (
    Browser,
    Error as PlaywrightError,
    Playwright,
    Route,
    TimeoutError as PlaywrightTimeoutError,
    async_playwright,
)
from tenacity import (
    RetryCallState,
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential_jitter,
)

from config import Settings
from database import DatabaseManager
from parser import detect_site_key, get_selectors_for_url, parse_catalog_file

logger = logging.getLogger(__name__)

BLOCKED_RESOURCE_TYPES = frozenset({"image", "media", "font"})
RETRYABLE_HTTP_STATUSES = frozenset({429, 500, 502, 503, 504})
RETRYABLE_NET_ERRORS = (
    "ERR_HTTP2_PROTOCOL_ERROR",
    "ERR_CONNECTION_RESET",
    "ERR_CONNECTION_CLOSED",
    "ERR_TIMED_OUT",
    "ERR_SOCKET_NOT_CONNECTED",
)


class RetryableHTTPStatusError(Exception):
    """Raised on transient HTTP status codes like 429 or 503."""

    def __init__(self, status: int, url: str) -> None:
        self.status = status
        self.url = url
        super().__init__(f"HTTP {status} for {url}")


class RetryableNetworkError(Exception):
    """Raised on transient transport resets such as ERR_HTTP2_PROTOCOL_ERROR."""


class TransientSelectorError(Exception):
    """Raised when the expected product card selector fails to appear."""


class BotChallengeError(TransientSelectorError):
    """Raised when the target site returns a CAPTCHA or bot-check wall."""


class PageNotFoundError(Exception):
    """Raised on HTTP 404 (non-retryable)."""


@dataclass
class ScrapeStats:
    total_target_pages: int = 0
    pages_completed: int = 0
    pages_failed: int = 0
    records_upserted: int = 0
    parse_errors: int = 0
    retries: int = 0
    start_time: float = field(default_factory=time.monotonic)

    @property
    def elapsed_sec(self) -> float:
        return max(time.monotonic() - self.start_time, 1e-6)

    @property
    def pages_processed(self) -> int:
        return self.pages_completed + self.pages_failed

    @property
    def pages_per_sec(self) -> float:
        return self.pages_processed / self.elapsed_sec

    @property
    def items_per_sec(self) -> float:
        return self.records_upserted / self.elapsed_sec


def _on_before_sleep(retry_state: RetryCallState) -> None:
    scraper: AsyncScraper = retry_state.args[0]
    url: str = retry_state.args[2]
    exc = retry_state.outcome.exception() if retry_state.outcome else None
    scraper.stats.retries += 1
    sleep_time = retry_state.next_action.sleep if retry_state.next_action else 0.0
    logger.warning(
        "Retry %d/3 for %s after %s (sleeping %.2fs)",
        retry_state.attempt_number,
        url,
        exc,
        sleep_time,
    )


class AsyncScraper:
    def __init__(
        self,
        settings: Settings,
        db: DatabaseManager,
        stop_event: asyncio.Event,
    ) -> None:
        self.settings = settings
        self.db = db
        self.stop_event = stop_event
        self.stats = ScrapeStats()
        self._error_log_lock = asyncio.Lock()
        self.tmp_html_dir = self.settings.output_dir / "tmp_html"

    async def _log_error_jsonl(
        self,
        url: str,
        page_number: int,
        error_type: str,
        message: str,
    ) -> None:
        record = {
            "url": url,
            "page": page_number,
            "error_type": error_type,
            "message": message,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        line = json.dumps(record, ensure_ascii=False) + "\n"
        self.settings.error_log_path.parent.mkdir(parents=True, exist_ok=True)
        async with self._error_log_lock:
            await asyncio.to_thread(self._append_line, line)

    def _append_line(self, line: str) -> None:
        with self.settings.error_log_path.open("a", encoding="utf-8") as fh:
            fh.write(line)

    @staticmethod
    async def _route_interceptor(route: Route) -> None:
        if route.request.resource_type in BLOCKED_RESOURCE_TYPES:
            await route.abort()
        else:
            await route.continue_()

    async def _launch_worker_browser(
        self,
        pw: Playwright,
        worker_id: int,
        disable_http2: bool = False,
    ) -> Browser:
        """
        Launch one dedicated Chromium window for this worker slot.
        Uses full Chromium (`channel='chromium'`) in headless mode to avoid
        Akamai HTTP/2 resets triggered by `chromium_headless_shell`.
        """
        launch_args = [
            "--disable-dev-shm-usage",
            "--disable-gpu",
            "--no-sandbox",
            "--disable-blink-features=AutomationControlled",
        ]
        if disable_http2:
            launch_args.append("--disable-http2")

        if not self.settings.headless:
            win_w, win_h = 820, 680
            pos_x = (worker_id % 3) * 320 + 20
            pos_y = (worker_id // 3) * 240 + 20
            launch_args.extend(
                [
                    f"--window-size={win_w},{win_h}",
                    f"--window-position={pos_x},{pos_y}",
                ]
            )

        try:
            return await pw.chromium.launch(
                channel="chromium",
                headless=self.settings.headless,
                args=launch_args,
            )
        except PlaywrightError:
            return await pw.chromium.launch(
                headless=self.settings.headless,
                args=launch_args,
            )

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential_jitter(initial=1.5, max=20.0, jitter=1.5),
        retry=retry_if_exception_type(
            (
                PlaywrightTimeoutError,
                RetryableHTTPStatusError,
                RetryableNetworkError,
                TransientSelectorError,
            )
        ),
        before_sleep=_on_before_sleep,
        reraise=True,
    )
    async def _download_page_html(
        self,
        browser: Browser,
        url: str,
        page_number: int,
        worker_id: int,
    ) -> Path:
        """
        Open a fresh isolated context/page in the worker's browser, download the DOM
        to a temporary .html file on disk, close the context, and return the file path.
        """
        site_key = detect_site_key(url)
        selectors = get_selectors_for_url(url)

        chrome_ver = browser.version or "131.0.0.0"
        user_agent = (
            f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            f"(KHTML, like Gecko) Chrome/{chrome_ver} Safari/537.36"
        )

        context = await browser.new_context(
            user_agent=user_agent,
            locale="en-US",
            extra_http_headers={"Accept-Language": "en-US,en;q=0.9"},
            java_script_enabled=True,
            viewport=(
                {"width": 1280, "height": 800}
                if self.settings.headless
                else {"width": 800, "height": 640}
            ),
        )
        await context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
        )
        page = await context.new_page()
        try:
            await page.route("**/*", self._route_interceptor)

            try:
                response = await page.goto(
                    url,
                    wait_until="domcontentloaded",
                    timeout=self.settings.timeout_ms,
                )
            except PlaywrightError as exc:
                msg = str(exc)
                if any(code in msg for code in RETRYABLE_NET_ERRORS):
                    raise RetryableNetworkError(msg) from exc
                raise

            if response is None:
                raise RetryableHTTPStatusError(0, url)

            if response.status == 404:
                raise PageNotFoundError(f"HTTP 404 Not Found: {url}")

            if response.status in RETRYABLE_HTTP_STATUSES:
                raise RetryableHTTPStatusError(response.status, url)

            if response.status >= 400:
                raise RuntimeError(f"Non-retryable HTTP {response.status} for {url}")

            html_content: str | None = None
            try:
                await page.wait_for_selector(
                    selectors["wait_for"],
                    timeout=self.settings.selector_timeout_ms,
                )
            except PlaywrightTimeoutError as exc:
                snapshot = await page.content()
                if site_key == "namshi" and "parentSku" in snapshot:
                    html_content = snapshot
                else:
                    lower_snap = snapshot.lower()
                    if (
                        "validatecaptcha" in lower_snap
                        or "robot check" in lower_snap
                        or "verify you are human" in lower_snap
                        or ("access denied" in lower_snap and len(lower_snap) < 5000)
                    ):
                        raise BotChallengeError(
                            f"CAPTCHA / bot check triggered on {url}"
                        ) from exc
                    raise TransientSelectorError(
                        f"Selector {selectors['wait_for']!r} not found on {url}"
                    ) from exc

            if html_content is None:
                html_content = await page.content()
        finally:
            await page.close()
            await context.close()

        self.tmp_html_dir.mkdir(parents=True, exist_ok=True)
        html_path = (
            self.tmp_html_dir
            / f"page_{page_number}_w{worker_id}_{uuid.uuid4().hex[:8]}.html"
        )
        await asyncio.to_thread(html_path.write_text, html_content, "utf-8")
        return html_path

    async def _worker_loop(
        self,
        pw: Playwright,
        worker_id: int,
        page_queue: asyncio.Queue[int],
    ) -> None:
        """Keep one Chromium window alive for this worker and process queued pages."""
        if worker_id > 0:
            await asyncio.sleep(worker_id * 0.75)

        disable_http2 = False
        browser = await self._launch_worker_browser(pw, worker_id, disable_http2=False)
        try:
            while not self.stop_event.is_set():
                try:
                    page_number = page_queue.get_nowait()
                except asyncio.QueueEmpty:
                    break

                url = self.settings.base_url.format(page=page_number)
                html_path: Path | None = None

                try:
                    jitter = random.uniform(
                        self.settings.jitter_min, self.settings.jitter_max
                    )
                    await asyncio.sleep(jitter)

                    if self.stop_event.is_set():
                        break

                    try:
                        html_path = await self._download_page_html(
                            browser, url, page_number, worker_id
                        )
                    except RetryableNetworkError as net_exc:
                        if "ERR_HTTP2_PROTOCOL_ERROR" in str(net_exc) and not disable_http2:
                            logger.warning(
                                "Worker-%d | Switching to HTTP/1.1 (--disable-http2) after HTTP/2 reset on page=%d",
                                worker_id,
                                page_number,
                            )
                            disable_http2 = True
                            await browser.close()
                            browser = await self._launch_worker_browser(
                                pw, worker_id, disable_http2=True
                            )
                            html_path = await self._download_page_html(
                                browser, url, page_number, worker_id
                            )
                        else:
                            raise

                    items, parse_errors = await asyncio.to_thread(
                        parse_catalog_file, html_path, url, page_number
                    )

                    for err in parse_errors:
                        await self._log_error_jsonl(
                            url=url,
                            page_number=page_number,
                            error_type="ValidationError",
                            message=str(err["error"]),
                        )

                    upserted = await self.db.upsert_items_and_checkpoint(
                        items=items,
                        page_number=page_number,
                        status="completed",
                    )

                    self.stats.pages_completed += 1
                    self.stats.records_upserted += upserted
                    self.stats.parse_errors += len(parse_errors)

                    logger.info(
                        "Worker-%d | [%d/%d] page=%d | %.2f pages/s | %.1f items/s | upserted=%d | retries=%d | failed=%d",
                        worker_id,
                        self.stats.pages_processed,
                        self.stats.total_target_pages,
                        page_number,
                        self.stats.pages_per_sec,
                        self.stats.items_per_sec,
                        self.stats.records_upserted,
                        self.stats.retries,
                        self.stats.pages_failed,
                    )

                except Exception as exc:
                    self.stats.pages_failed += 1
                    await self.db.mark_page_failed(page_number)
                    await self._log_error_jsonl(
                        url=url,
                        page_number=page_number,
                        error_type=type(exc).__name__,
                        message=str(exc),
                    )
                    logger.error(
                        "Worker-%d | Failed page=%d (%s): %s | [%d/%d] %.2f pages/s",
                        worker_id,
                        page_number,
                        url,
                        exc,
                        self.stats.pages_processed,
                        self.stats.total_target_pages,
                        self.stats.pages_per_sec,
                    )
                finally:
                    if html_path is not None:
                        await asyncio.to_thread(html_path.unlink, True)
                    page_queue.task_done()
        finally:
            await browser.close()

    async def run(self, pages: list[int]) -> ScrapeStats:
        """Schedule all pending pages across persistent concurrent Chromium workers."""
        self.stats = ScrapeStats(total_target_pages=len(pages))
        if not pages:
            logger.info("No pending pages to scrape.")
            return self.stats

        page_queue: asyncio.Queue[int] = asyncio.Queue()
        for page_num in pages:
            page_queue.put_nowait(page_num)

        worker_count = min(self.settings.concurrency, len(pages))

        async with async_playwright() as pw:
            workers = [
                asyncio.create_task(
                    self._worker_loop(pw, worker_id, page_queue),
                    name=f"scraper-worker-{worker_id}",
                )
                for worker_id in range(worker_count)
            ]
            await asyncio.gather(*workers)

        if self.tmp_html_dir.exists():
            try:
                self.tmp_html_dir.rmdir()
            except OSError:
                pass

        logger.info(
            "Benchmark Summary | elapsed=%.1fs | pages_ok=%d | pages_failed=%d | total_upserted=%d | avg=%.2f pages/s (%.1f items/s)",
            self.stats.elapsed_sec,
            self.stats.pages_completed,
            self.stats.pages_failed,
            self.stats.records_upserted,
            self.stats.pages_per_sec,
            self.stats.items_per_sec,
        )

        return self.stats