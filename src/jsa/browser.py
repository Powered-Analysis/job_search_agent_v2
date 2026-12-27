"""Replaceable headless browser boundary for local missing-JD recovery (PRD 04, XC-9)."""

from urllib.parse import urlsplit

from jsa.capture import CaptureError, detect_challenge
from jsa.config import chrome_bin
from jsa.errors import one_line


def render_page_html(
    url: str, *, timeout_ms: int = 20_000, settle_ms: int = 1_500
) -> str:
    """Render `url` in headless Chrome via Playwright and return the settled HTML."""
    scheme = urlsplit(url.strip()).scheme.lower()
    if scheme not in {"http", "https"}:
        raise CaptureError(f"unsupported URL for browser render: {url!r}")
    try:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import sync_playwright
    except ImportError as error:
        raise CaptureError(
            "playwright is not installed; install the optional extra with `uv sync --extra browser`"
        ) from error

    launch_kwargs: dict[str, object] = {"headless": True}
    if executable := chrome_bin():
        launch_kwargs["executable_path"] = executable
    else:
        launch_kwargs["channel"] = "chrome"

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(**launch_kwargs)
            try:
                page = browser.new_page()
                response = page.goto(
                    url, wait_until="domcontentloaded", timeout=timeout_ms
                )
                if response is None:
                    raise CaptureError("browser navigation produced no HTTP response")
                if not 200 <= response.status < 300:
                    raise CaptureError(
                        f"browser navigation returned HTTP {response.status}"
                    )
                page.wait_for_load_state("networkidle", timeout=timeout_ms)
                if settle_ms > 0:
                    page.wait_for_timeout(settle_ms)
                title = page.title()
                html = page.content()
            finally:
                browser.close()
    except CaptureError:
        raise
    except (PlaywrightError, OSError) as error:
        raise CaptureError(f"browser render failed: {one_line(error)}") from error

    if reason := detect_challenge(html, title=title):
        raise CaptureError(f"blocked by anti-bot challenge ({reason})")
    if not html.strip():
        raise CaptureError("browser render returned empty HTML")
    return html
