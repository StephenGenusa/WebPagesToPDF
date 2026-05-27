# Web-to-PDF Scraper & Merger

An asynchronous pipeline to scrape a list of web pages into high-fidelity PDFs, intelligently handle lazy-loaded content, and merge them into a single document with an embedded Table of Contents and **rewritten internal hyperlinks**.

---

## ✨ Key Features

- **🚀 Asynchronous & Resumable**: Scrapes multiple pages concurrently using Playwright and automatically skips already downloaded files.
- **🖼️ Lazy-Load Mitigation**: Actively combats modern lazy-loading patterns by:
  - Injecting JS to force `loading="eager"` and transferring `data-src` attributes.
  - Auto-scrolling the page with viewport overlap to trigger Intersection Observers.
  - Waiting for image network requests to settle before printing.
- **🔗 Smart Link Rewriting**: Converts hyperlinks between scraped pages into internal PDF "GOTO" links, ensuring seamless navigation within the merged document.
- **📚 Merged PDF Generation**: Combines individual PDFs into a single file with an automatically generated Table of Contents based on page titles.
- **🍪 Cookie Consent Handling**: Includes a customizable hook to detect and dismiss cookie dialogs before capture.

---

## 🛠️ Prerequisites

- Python 3.10+
- Playwright Browsers (Chromium)

---

## 📦 Installation

1. Clone the repository:
   ```bash
   git clone https://github.com/your-username/your-repo-name.git
   cd your-repo-name
   ```

2. Install Python dependencies:
   ```bash
   pip install playwright PyMuPDF
   ```

3. Install the required Playwright browser binaries:
   ```bash
   playwright install
   ```

---

## 🚀 Usage

1. Create a text file named `urls_to_scrape.txt` in the root directory. Add one URL per line:
   ```text
   https://example.com/docs/introduction
   https://example.com/docs/getting-started
   https://example.com/docs/api-reference
   ```

2. Run the pipeline:
   ```bash
   python main.py
   ```

3. **Output**:
   - Individual PDFs will be saved in the `./pdfs/` directory (e.g., `001_introduction.pdf`).
   - The final merged document will be saved as `./merged_output.pdf`.

---

## ⚙️ Configuration

All settings are managed via the `AppConfig` dataclass at the top of the script.

| Parameter | Default | Description |
| :--- | :--- | :--- |
| `url_file` | `Path("urls_to_scrape.txt")` | Input text file containing URLs. |
| `output_dir` | `Path("pdfs")` | Directory for individual PDF files. |
| `merged_output` | `Path("merged_output.pdf")` | Path for the final merged PDF. |
| `concurrency_limit` | `3` | Max number of browser tabs open simultaneously. |
| `timeout` | `30000` | Navigation timeout in milliseconds. |
| `max_retries` | `3` | Retry attempts per URL on failure. |
| `slug_max_len` | `50` | Max length for the URL-derived filename slug. |
| `scroll_overlap_fraction` | `0.75` | Fraction of viewport height to scroll per step. |
| `scroll_settle_ms` | `250` | Pause time in ms at each scroll position. |
| `max_scrolls` | `300` | Safety cap to prevent infinite scroll loops. |
| `image_load_timeout_ms` | `5000` | Timeout in ms to wait for individual images to load. |

---

## 🔍 How It Works

The pipeline operates in two main phases:

<details>
<summary><b>1. Scrape Phase (PdfScraper)</b></summary>

For each pending URL, the scraper:
1. Opens a new browser context and navigates to the URL.
2. **Neutralizes Lazy Loading**: Injects JavaScript to switch `loading="lazy"` to `eager` and copies `data-src`/`data-lazy-src` to `src`.
3. **Scrolls the Page**: Systematically scrolls the document height to trigger JavaScript-based lazy loaders.
4. **Awaits Images**: Ensures all `<img>` elements have finished loading (or timed out).
5. **Handles Cookie Dialogs**: Looks for a configurable cookie dialog selector and accepts it.
6. **Generates PDF**: Uses Playwright's `page.pdf()` to save the rendered page.
7. **Embeds Metadata**: Uses PyMuPDF to inject the page title into the PDF metadata.

</details>

<details>
<summary><b>2. Merge Phase (PdfMerger)</b></summary>

Once all scraping is complete, the merger:
1. **Pass 1 (Aggregation)**: Iterates through the downloaded PDFs in sequence order, concatenating them and building a map of Source URL $\rightarrow$ Start Page.
2. **Pass 2 (Link Rewriting)**: Scans the merged document for external web links. If a link points to a URL that was also scraped, it replaces the web link (`LINK_URI`) with an internal PDF link (`LINK_GOTO`) pointing to the correct page number.
3. **TOC Generation**: Creates a Table of Contents from the PDF metadata/filenames.
4. **Reporting**: Prints a summary of how many links were rewritten and lists any remaining external web links.

</details>

---

## ⚠️ Customization Required

### Cookie Dialogs
The script includes a placeholder for handling cookie consent popups. You **must** customize the CSS selectors in `process_url` to match the specific website you are scraping.

```python
# Look for these constants in the PdfScraper class:
_COOKIE_DIALOG_SELECTOR = '[data-testid="cookies-dialog"]'
_COOKIE_ACCEPT_SELECTOR = 'button[aria-label="Accept"]'
```
If the selectors do not match, the script will simply time out waiting for the dialog (15 seconds) and proceed, which may result in the dialog appearing in your PDFs.

---

## 📜 License

This project is licensed under the MIT License - see the [LICENSE](LICENSE) file for details. Copyright 2026 by Stephen Genusa.