import asyncio
import re
import sys
import bisect
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Set, Tuple
from urllib.parse import urljoin, urlparse

import fitz  # PyMuPDF
from playwright.async_api import (
    async_playwright,
    Browser,
    BrowserContext,
    Page,
    Error as PlaywrightError,
)


# --- Configuration ---
@dataclass(frozen=True)
class AppConfig:
    """Configuration constants for the scraping pipeline."""
    url_file: Path = Path("urls_to_scrape.txt")
    output_dir: Path = Path("pdfs")
    merged_output: Path = Path("merged_output.pdf")
    concurrency_limit: int = 3
    timeout: int = 30000  # milliseconds
    max_retries: int = 3
    slug_max_len: int = 50
    # Scroll / lazy-load parameters
    scroll_overlap_fraction: float = 0.75  # fraction of viewport per scroll step
    scroll_settle_ms: int = 250  # pause at each scroll position (ms)
    max_scrolls: int = 300  # safety cap to prevent infinite scroll loops
    image_load_timeout_ms: int = 5000  # per-image load timeout (ms)


# --- Utilities ---
def sanitize_slug(url: str, max_length: int) -> str:
    """
    Extracts and sanitizes the last segment of a URL path for use as a filename.

    Args:
        url: The target URL string.
        max_length: Maximum allowed character length for the slug.

    Returns:
        A sanitized, truncated string suitable for Windows filenames.
    """
    parsed = urlparse(url)
    path_segment = parsed.path.strip("/").split("/")[-1]

    if not path_segment:
        path_segment = parsed.netloc or "index"

    path_segment = path_segment.split("?")[0].split("#")[0]
    sanitized = re.sub(r'[<>:"/\\|?*]', '_', path_segment)

    return sanitized[:max_length].strip()


def get_completed_indices(output_dir: Path) -> Set[int]:
    """
    Scans the output directory for existing PDFs and extracts their sequence indices.

    Args:
        output_dir: The directory containing the downloaded PDFs.

    Returns:
        A set of integers representing 1-based sequence indices already processed.
    """
    if not output_dir.exists():
        return set()

    completed = set()
    pattern = re.compile(r"^(\d{3})_.*\.pdf$")

    for file_path in output_dir.glob("*.pdf"):
        match = pattern.match(file_path.name)
        if match:
            completed.add(int(match.group(1)))
    return completed


# --- Core Components ---
class PdfScraper:
    """Handles the asynchronous fetching and rendering of web pages to PDF."""

    def __init__(self, browser: Browser, config: AppConfig) -> None:
        self.browser = browser
        self.config = config
        self.semaphore = asyncio.Semaphore(config.concurrency_limit)

    # -- Lazy-load mitigation --------------------------------------------------

    async def _neutralize_lazy_loading(self, page: Page) -> None:
        """Injects JS to force eager loading and transfer data-* src attributes.

        Handles three common lazy-load mechanisms:
          1. Native ``loading="lazy"`` on ``<img>`` and ``<iframe>``.
          2. Data-attribute patterns (``data-src``, ``data-lazy-src``, etc.)
             where JavaScript swaps the real URL into ``src`` on scroll.
          3. ``<picture>`` / ``<source>`` elements with ``data-srcset``.

        This runs *before* the scroll pass so that native lazy images begin
        fetching immediately, and data-attribute images have their real ``src``
        in place before the browser evaluates visibility.
        """
        await page.evaluate("""() => {
            // 1. Force native lazy elements to load eagerly
            document.querySelectorAll(
                'img[loading="lazy"], iframe[loading="lazy"]'
            ).forEach(el => { el.loading = 'eager'; });

            // 2. Transfer data-attributes → real attributes on <img>
            const IMG_ATTR_MAP = [
                ['data-src',      'src'],
                ['data-lazy-src', 'src'],
                ['data-original', 'src'],
                ['data-lazy',     'src'],
                ['data-srcset',   'srcset'],
            ];
            document.querySelectorAll('img').forEach(img => {
                for (const [dataAttr, targetAttr] of IMG_ATTR_MAP) {
                    if (img.hasAttribute(dataAttr) && !img.getAttribute(targetAttr)) {
                        img.setAttribute(targetAttr, img.getAttribute(dataAttr));
                    }
                }
            });

            // 3. Handle <picture><source data-srcset="...">
            document.querySelectorAll(
                'picture source[data-srcset]'
            ).forEach(source => {
                if (!source.getAttribute('srcset')) {
                    source.srcset = source.getAttribute('data-srcset');
                }
            });
        }""")

    async def _scroll_page(self, page: Page) -> None:
        """Scrolls the entire document in viewport increments.

        Re-evaluates ``scrollHeight`` after each step so that dynamically
        expanding content (infinite-scroll) is followed until the safety cap
        is reached.  Uses a fraction of the viewport height as the step size
        to guarantee overlap, ensuring no element sits permanently in the
        unobserved gap between successive Intersection Observer thresholds.
        """
        viewport_height: int = await page.evaluate("window.innerHeight")
        step: int = int(viewport_height * self.config.scroll_overlap_fraction)
        current_position: int = 0
        scroll_count: int = 0

        while scroll_count < self.config.max_scrolls:
            scroll_height: int = await page.evaluate(
                "document.documentElement.scrollHeight"
            )
            if current_position >= scroll_height:
                break

            await page.evaluate(f"window.scrollTo(0, {current_position})")
            await page.wait_for_timeout(self.config.scroll_settle_ms)

            current_position += step
            scroll_count += 1

    async def _await_images(self, page: Page) -> None:
        """Waits for every ``<img>`` on the page to reach a terminal state.

        Each image is waited on individually with a timeout.  Images that
        are already ``complete`` (cached or inline) resolve immediately.
        The per-image timeout prevents a single broken ``src`` from blocking
        the entire pipeline.
        """
        timeout = self.config.image_load_timeout_ms
        await page.evaluate("""(timeout) => {
            return Promise.all(
                Array.from(document.querySelectorAll('img')).map(img => {
                    if (img.complete) return Promise.resolve();
                    return new Promise(resolve => {
                        img.addEventListener('load',  resolve, { once: true });
                        img.addEventListener('error', resolve, { once: true });
                        setTimeout(resolve, timeout);
                    });
                })
            );
        }""", timeout)

    async def _ensure_images_loaded(self, page: Page, index: int) -> None:
        """Orchestrates the full lazy-load mitigation sequence.

        Order matters:
          1. Neutralize — sets ``loading="eager"`` and transfers data attrs so
             the browser begins fetching *before* we scroll.
          2. Scroll — triggers JS-based lazy loaders (Intersection Observer,
             scroll-event handlers) that don't honour ``loading="eager"``.
          3. Await images — gives in-flight requests time to complete.
          4. Network idle — catches any remaining async fetches.
          5. Scroll to top — restores the initial viewport for a natural PDF
             first-page.

        Args:
            page: The Playwright page object.
            index: 1-based sequence index for log correlation.
        """
        try:
            await self._neutralize_lazy_loading(page)

            # Brief pause to let eagerly-queued fetches start before scrolling
            await page.wait_for_timeout(100)

            await self._scroll_page(page)

            await self._await_images(page)

            try:
                await page.wait_for_load_state("networkidle", timeout=10_000)
            except PlaywrightError:
                # Acceptable — network may stay active (analytics, etc.)
                pass

            # Restore initial scroll position
            await page.evaluate("window.scrollTo(0, 0)")
            await page.wait_for_timeout(200)

        except Exception as e:
            # Degrade gracefully — a failed pre-load shouldn't kill the capture
            print(
                f"[{index:03d}] Warning: image pre-load error: "
                f"{type(e).__name__}: {e}",
                file=sys.stderr,
            )

    # -- URL processing --------------------------------------------------------

    async def process_url(self, index: int, url: str) -> None:
        """
        Processes a single URL: navigates to it, waits for load, and saves as PDF.
        Implements atomic writes and retry logic.

        Args:
            index: The 1-based sequence index of the URL.
            url: The URL to scrape.
        """
        async with self.semaphore:
            slug = sanitize_slug(url, self.config.slug_max_len)
            base_filename = f"{index:03d}_{slug}"
            final_path = self.config.output_dir / f"{base_filename}.pdf"
            tmp_path = self.config.output_dir / f"{base_filename}.tmp"

            if final_path.exists():
                print(f"[{index:03d}] Already exists: {final_path.name}")
                return

            print(f"[{index:03d}] Starting: {url}")

            for attempt in range(1, self.config.max_retries + 1):
                context: BrowserContext | None = None
                try:
                    context = await self.browser.new_context()
                    page: Page = await context.new_page()

                    await page.goto(
                        url,
                        wait_until="networkidle",
                        timeout=self.config.timeout,
                    )
                    await page.wait_for_timeout(500)

                    # --- Handle cookie consent dialog (up to 15s) ---
                    # TODO: This will have to be customized based on the web site your are
                    #       capturing.
                    _COOKIE_DIALOG_SELECTOR = '[data-testid="cookies-dialog"]'
                    _COOKIE_ACCEPT_SELECTOR = 'button[aria-label="Accept"]'
                    _COOKIE_DIALOG_TIMEOUT_MS = 15_000

                    try:
                        dialog = page.locator(_COOKIE_DIALOG_SELECTOR)
                        await dialog.wait_for(
                            state="visible",
                            timeout=_COOKIE_DIALOG_TIMEOUT_MS,
                        )
                        await dialog.locator(_COOKIE_ACCEPT_SELECTOR).click()
                        await page.wait_for_timeout(300)
                        print(f"[{index:03d}] Cookie dialog accepted")
                    except PlaywrightError:
                        pass

                    # --- Force lazy-loaded images to render ---
                    await self._ensure_images_loaded(page, index)

                    title = await page.title()
                    title = " ".join(title.split()) if title else ""

                    await page.pdf(
                        path=str(tmp_path),
                        format="A4",
                        print_background=True,
                    )

                    # Embed Title in Metadata
                    try:
                        with fitz.open(tmp_path) as doc:
                            meta = doc.metadata
                            meta["title"] = (
                                title
                                if title
                                else slug.replace("_", " ").title()
                            )
                            doc.set_metadata(meta)
                            pdf_bytes = doc.tobytes()
                        tmp_path.write_bytes(pdf_bytes)
                    except Exception as e:
                        print(
                            f"[{index:03d}] Warning: metadata write failed: {e}",
                            file=sys.stderr,
                        )

                    tmp_path.rename(final_path)
                    print(f"[{index:03d}] Success: {final_path.name}")
                    break

                except (PlaywrightError, asyncio.TimeoutError, Exception) as e:
                    print(
                        f"[{index:03d}] Attempt {attempt} failed for {url}: "
                        f"{type(e).__name__}",
                        file=sys.stderr,
                    )
                    if attempt == self.config.max_retries:
                        print(
                            f"[{index:03d}] FATAL: Max retries exceeded for {url}",
                            file=sys.stderr,
                        )
                        if tmp_path.exists():
                            tmp_path.unlink(missing_ok=True)
                    else:
                        await asyncio.sleep(2**attempt)
                finally:
                    if context:
                        await context.close()


class PdfMerger:
    """Merges PDFs and rewrites internal cross-references based on source URLs."""

    def __init__(self, config: AppConfig, urls: List[str]) -> None:
        self.config = config
        self.urls = urls
        self.url_to_page: Dict[str, int] = {}
        self.page_segments: List[Tuple[int, str]] = []

    @staticmethod
    def _normalize_url(url: str) -> str:
        """
        Normalizes a URL for consistent map lookup.
        Strips fragments and trailing slashes.
        """
        url = url.split("#")[0]
        if url.endswith("/") and not url.endswith("//"):
            url = url.rstrip("/")
        return url

    def _build_maps(
        self, pdf_files: List[Path], merged_doc: fitz.Document
    ) -> None:
        """
        Pass 1: Aggregates PDFs and builds the URL-to-Page and
        Page-to-BaseURL maps.
        """
        current_page = 1
        for pdf_path in pdf_files:
            if pdf_path.stat().st_size == 0:
                print(
                    f"Skipping empty/corrupt file: {pdf_path.name}",
                    file=sys.stderr,
                )
                continue

            index = int(pdf_path.name.split("_")[0])
            original_url = self.urls[index - 1]
            normalized_url = self._normalize_url(original_url)

            with fitz.open(pdf_path) as src:
                self.url_to_page[normalized_url] = current_page
                self.page_segments.append((current_page, original_url))
                merged_doc.insert_pdf(src)
                current_page += len(src)

    def _get_base_url_for_page(self, page_num: int) -> str:
        """Determines the original base URL for a page via binary search."""
        if not self.page_segments:
            return ""
        start_pages = [seg[0] for seg in self.page_segments]
        idx = bisect.bisect_right(start_pages, page_num) - 1
        if idx < 0:
            return ""
        return self.page_segments[idx][1]

    def _rewrite_links(self, merged_doc: fitz.Document) -> None:
        """Rewrites URI links pointing to downloaded documents as internal GOTO links."""
        total_rewritten = 0

        for page_idx in range(len(merged_doc)):
            current_page_1based = page_idx + 1
            base_url = self._get_base_url_for_page(current_page_1based)

            if not base_url:
                continue

            page = merged_doc[page_idx]
            links = page.get_links()

            conversions: List[Tuple[Dict, Dict]] = []
            for link in links:
                if link.get("kind") != fitz.LINK_URI:
                    continue

                uri = link.get("uri", "")
                full_url = urljoin(base_url, uri)
                norm_url = self._normalize_url(full_url)

                if norm_url not in self.url_to_page:
                    continue

                target_page_0based = self.url_to_page[norm_url] - 1

                goto_link = {
                    "kind": fitz.LINK_GOTO,
                    "page": target_page_0based,
                    "from": link["from"],
                }
                if "to" in link:
                    goto_link["to"] = link["to"]

                conversions.append((link, goto_link))

            for original_link, goto_link in reversed(conversions):
                try:
                    page.delete_link(original_link)
                except Exception:
                    continue
                try:
                    page.insert_link(goto_link)
                except Exception:
                    continue

            total_rewritten += len(conversions)

        print(f"  Rewrote {total_rewritten} internal cross-reference(s).")

    def _report_remaining_links(self, merged_doc: fitz.Document) -> None:
        """Reports all remaining web (URI) links in document order."""
        remaining: List[Tuple[int, str]] = []
        seen_uris: Set[str] = set()

        for page_idx in range(len(merged_doc)):
            for link in merged_doc[page_idx].get_links():
                if link.get("kind") == fitz.LINK_URI:
                    uri = link.get("uri", "")
                    if uri not in seen_uris:
                        seen_uris.add(uri)
                        remaining.append((page_idx + 1, uri))

        if not remaining:
            print(
                "\n  [LINKS] No remaining web links — all convertible links rewritten."
            )
            return

        print(f"\n  [LINKS] {len(remaining)} remaining web link(s) in document order:")
        for _, uri in remaining:
            print(f"{uri}")

    def merge(self) -> None:
        """Executes the two-pass merge and rewrite pipeline."""
        pdf_files = sorted(
            self.config.output_dir.glob("[0-9][0-9][0-9]_*.pdf")
        )

        if not pdf_files:
            print("No PDFs found to merge.")
            return

        merged_doc = fitz.open()
        tmp_output = self.config.merged_output.with_suffix(".tmp")

        try:
            print("Pass 1: Aggregating documents and building URL map...")
            self._build_maps(pdf_files, merged_doc)

            print(
                f"Pass 2: Rewriting {len(self.url_to_page)} mapped links "
                f"to internal destinations..."
            )
            self._rewrite_links(merged_doc)

            toc = []
            current_page = 1
            for pdf_path in pdf_files:
                if pdf_path.stat().st_size == 0:
                    continue

                index = int(pdf_path.name.split("_")[0])
                original_url = self.urls[index - 1]
                normalized_url = self._normalize_url(original_url)
                start_page = self.url_to_page[normalized_url]

                with fitz.open(pdf_path) as src:
                    title = src.metadata.get("title")
                    if not title:
                        parts = pdf_path.stem.split("_", 1)
                        title = parts[1] if len(parts) > 1 else pdf_path.stem

                    toc.append([1, title, start_page])

            if toc:
                merged_doc.set_toc(toc)

            merged_doc.save(tmp_output)
            tmp_output.replace(self.config.merged_output)
            print(
                f"Successfully merged {len(pdf_files)} files into "
                f"{self.config.merged_output}"
            )

            self._report_remaining_links(merged_doc)

        except Exception as e:
            print(f"Merge failed: {e}", file=sys.stderr)
        finally:
            merged_doc.close()
            if tmp_output.exists():
                tmp_output.unlink(missing_ok=True)


class PipelineOrchestrator:
    """Main orchestrator for the scraping and merging pipeline."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config

    async def run(self) -> None:
        """Executes the full pipeline: read, filter, scrape, merge."""
        if not self.config.url_file.exists():
            print(
                f"Error: Input file '{self.config.url_file}' not found.",
                file=sys.stderr,
            )
            return

        self.config.output_dir.mkdir(exist_ok=True)

        urls = [
            line.strip()
            for line in self.config.url_file.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

        completed_indices = get_completed_indices(self.config.output_dir)
        pending_tasks = []

        print(
            f"Found {len(urls)} URLs in input. "
            f"{len(completed_indices)} already completed."
        )

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            scraper = PdfScraper(browser, self.config)

            for index, url in enumerate(urls, start=1):
                if index not in completed_indices:
                    task = scraper.process_url(index, url)
                    pending_tasks.append(task)

            if pending_tasks:
                await asyncio.gather(*pending_tasks)
            else:
                print("No new URLs to process.")

            await browser.close()

        print("\nInitiating merge process...")
        merger = PdfMerger(self.config, urls)
        merger.merge()


async def main() -> None:
    """Entry point."""
    config = AppConfig()
    orchestrator = PipelineOrchestrator(config)
    await orchestrator.run()


if __name__ == "__main__":
    asyncio.run(main())