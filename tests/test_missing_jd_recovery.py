"""Local missing-JD recovery at packet generation time (issue #257; PRDs 00, 04, 06; XC-1, XC-6, XC-9)."""

import json
import socket
import sys
import threading
import time
import tomllib
import types

import httpx
import pytest
from conftest import REPO_ROOT, drop_all_tables
from profile_helpers import ROLE_FAMILY, copy_example, family_dir, write_config_toml
from test_claude_runner import result_message
from test_generate import (
    CONFIG,
    LONG_AGO,
    PLAIN,
    REDLINE_EDITS,
    REDLINE_JSON,
    Agent,
    column,
    entries,
    jsa_generate,
    seed,
)
from test_jobposting import JD_HTML, json_ld_page
from test_jobposting import job_posting as schema_job_posting
from test_review import Web
from test_tracker import STUB, appended_rows

from jsa import agent_loop, config, db
from jsa import generate as generate_module
from jsa.browser import render_page_html
from jsa.capture import (
    CaptureError,
    capture_from_html,
    detect_challenge,
    extract_main_markdown,
)
from jsa.profile import load_config, packet_sources, redline_settings

SUBSTANTIAL_BODY = (
    "We are looking for a Staff Platform Engineer to architect, scale, and operate "
    "core distributed systems, mentor teammates across product engineering, and drive "
    "reliability improvements across our global infrastructure."
)


# --- packaging & configuration (PRD 06, convention 2) -----------------------


def test_pyproject_defines_browser_extra_and_keeps_playwright_out_of_core_and_dev():
    pyproject = tomllib.loads(
        (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    )
    extras = pyproject["project"]["optional-dependencies"]
    assert "browser" in extras
    assert any("playwright>=1.50" in dep for dep in extras["browser"])
    core = " ".join(pyproject["project"]["dependencies"]).lower()
    dev = " ".join(pyproject["dependency-groups"]["dev"]).lower()
    assert "playwright" not in core
    assert "playwright" not in dev


def test_uv_lock_includes_playwright():
    lock = tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))
    names = {pkg.get("name") for pkg in lock.get("package", [])}
    assert "playwright" in names


def test_dockerfile_excludes_optional_browser_extra():
    text = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    sync_lines = [line for line in text.splitlines() if "uv sync" in line]
    assert sync_lines
    for line in sync_lines:
        assert "--no-dev" in line
        assert "--extra" not in line
        assert "--all-extras" not in line
        assert "browser" not in line


def test_env_example_documents_jsa_chrome_bin_with_comment():
    lines = (REPO_ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
    index = next(i for i, line in enumerate(lines) if "JSA_CHROME_BIN=" in line)
    assert index > 0 and lines[index - 1].startswith("#")


@pytest.mark.parametrize("value", [None, ""])
def test_chrome_bin_is_none_when_unset_or_empty(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("JSA_CHROME_BIN", raising=False)
    else:
        monkeypatch.setenv("JSA_CHROME_BIN", value)
    assert config.chrome_bin() is None


def test_chrome_bin_returns_configured_executable_path(monkeypatch):
    monkeypatch.setenv("JSA_CHROME_BIN", "/usr/bin/chromium")
    assert config.chrome_bin() == "/usr/bin/chromium"


# --- pure DOM extraction & challenge detection (XC-9, PRD 04) ---------------


def test_extract_main_markdown_strips_non_content_tags_and_prefers_main():
    markup = f"""
    <html>
      <head>
        <title>Careers</title>
        <style>.hidden {{ display: none; }}</style>
        <script>window.__DATA__ = "SECRET_SCRIPT_TOKEN";</script>
      </head>
      <body>
        <header>HEADER_CHROME</header>
        <nav>NAV_CHROME</nav>
        <aside>ASIDE_CHROME</aside>
        <main>
          <script>var inner = "INNER_SCRIPT";</script>
          <style>.x {{ color: red; }}</style>
          <noscript>NOSCRIPT_TEXT</noscript>
          <svg><text>SVG_TEXT</text></svg>
          <iframe>IFRAME_TEXT</iframe>
          <nav>BREADCRUMB_NAV</nav>
          <header>MAIN_HEADER_CHROME</header>
          <aside>SIDEBAR_CHROME</aside>
          <form><label>Apply Form</label><input type="text"/></form>
          <footer>MAIN_FOOTER_CHROME</footer>
          <h1>Staff Platform Engineer</h1>
          <p>{SUBSTANTIAL_BODY}</p>
        </main>
        <footer>FOOTER_CHROME</footer>
      </body>
    </html>
    """
    md = extract_main_markdown(markup)
    assert md is not None
    assert "# Staff Platform Engineer" in md
    assert "architect, scale, and operate" in md
    assert "====" not in md
    for stripped in (
        "SECRET_SCRIPT_TOKEN",
        "INNER_SCRIPT",
        "display: none",
        "color: red",
        "NOSCRIPT_TEXT",
        "SVG_TEXT",
        "IFRAME_TEXT",
        "HEADER_CHROME",
        "NAV_CHROME",
        "ASIDE_CHROME",
        "FOOTER_CHROME",
        "BREADCRUMB_NAV",
        "MAIN_HEADER_CHROME",
        "SIDEBAR_CHROME",
        "Apply Form",
        "MAIN_FOOTER_CHROME",
    ):
        assert stripped not in md


@pytest.mark.parametrize(
    "container_open, container_close",
    [
        ("<article>", "</article>"),
        ('<div role="main">', "</div>"),
    ],
    ids=["article", "role-main"],
)
def test_extract_main_markdown_prefers_article_and_role_main(
    container_open, container_close
):
    markup = (
        f"<html><body>"
        f"<p>OUTSIDE_NOISE_TEXT</p>"
        f"{container_open}<h2>Backend Role</h2><p>{SUBSTANTIAL_BODY}</p>{container_close}"
        f"</body></html>"
    )
    md = extract_main_markdown(markup)
    assert md is not None
    assert "## Backend Role" in md
    assert "architect, scale, and operate" in md
    assert "OUTSIDE_NOISE_TEXT" not in md


def test_extract_main_markdown_falls_back_to_body_when_no_substantial_main():
    markup = f"""
    <html><body>
      <main><p>Loading...</p></main>
      <div class="posting">
        <h2>Systems Engineer</h2>
        <p>{SUBSTANTIAL_BODY}</p>
      </div>
    </body></html>
    """
    md = extract_main_markdown(markup)
    assert md is not None
    assert "## Systems Engineer" in md
    assert "architect, scale, and operate" in md


@pytest.mark.parametrize(
    "markup",
    [
        "",
        "   \n\t  ",
        "<html><body><p>Short text.</p></body></html>",
        f"<html><body><nav>{SUBSTANTIAL_BODY}</nav><p>Tiny</p></body></html>",
    ],
    ids=["empty", "whitespace", "too-short", "chrome-only"],
)
def test_extract_main_markdown_returns_none_below_length_floor(markup):
    assert extract_main_markdown(markup) is None


@pytest.mark.parametrize(
    ("markup", "title"),
    [
        (
            (
                "<html><head><title>Just a moment...</title></head>"
                "<body><div id='cf-challenge-running'>"
                "Checking your browser before accessing...</div></body></html>"
            ),
            "Just a moment...",
        ),
        (
            "<html><body><h1>Verify you are human</h1><p>Please enable JavaScript and cookies to continue.</p></body></html>",
            "Attention Required! | Cloudflare",
        ),
        (
            "<html><body><div class='g-recaptcha'></div><p>Please complete the security check.</p></body></html>",
            None,
        ),
    ],
    ids=["cloudflare-js-wait", "human-verification", "recaptcha"],
)
def test_detect_challenge_identifies_interstitials(markup, title):
    reason = detect_challenge(markup, title=title)
    assert isinstance(reason, str) and reason.strip()


def test_detect_challenge_returns_none_for_real_job_page():
    markup = f"<html><head><title>Staff Engineer</title></head><body><main><h1>Staff Engineer</h1><p>{SUBSTANTIAL_BODY}</p></main></body></html>"
    assert detect_challenge(markup, title="Staff Engineer") is None


def test_capture_from_html_prefers_schema_jobposting_over_dom():
    markup = (
        "<html><head>"
        f'<script type="application/ld+json">{json.dumps(schema_job_posting())}</script>'
        "</head><body>"
        f"<main><h1>DOM Title</h1><p>{SUBSTANTIAL_BODY}</p></main>"
        "</body></html>"
    )
    captured = capture_from_html(markup)
    assert captured.title == "Staff Platform Engineer"
    assert captured.company == "Example Corp"
    assert "## About the role" in captured.jd_markdown
    assert "DOM Title" not in captured.jd_markdown


def test_capture_from_html_falls_back_to_main_markdown_when_no_jobposting():
    markup = (
        "<html><body>"
        "<nav>Ignore me</nav>"
        f"<main><h2>Frontend Engineer</h2><p>{SUBSTANTIAL_BODY}</p></main>"
        "</body></html>"
    )
    captured = capture_from_html(markup)
    assert "## Frontend Engineer" in captured.jd_markdown
    assert "architect, scale, and operate" in captured.jd_markdown
    assert "Ignore me" not in captured.jd_markdown


def test_capture_from_html_falls_back_to_main_when_jobposting_lacks_description():
    no_desc = {"@context": "https://schema.org", "@type": "JobPosting", "title": "Eng"}
    markup = (
        "<html><head>"
        f'<script type="application/ld+json">{json.dumps(no_desc)}</script>'
        "</head><body>"
        f"<main><h2>Fallback DOM JD</h2><p>{SUBSTANTIAL_BODY}</p></main>"
        "</body></html>"
    )
    captured = capture_from_html(markup)
    assert "## Fallback DOM JD" in captured.jd_markdown


@pytest.mark.parametrize(
    "markup",
    [
        "",
        "<html><body><p>Short body</p></body></html>",
        "<html><head><title>Just a moment...</title></head><body><p>Checking your browser...</p></body></html>",
    ],
    ids=["empty", "short", "challenge"],
)
def test_capture_from_html_raises_capture_error_on_unusable_or_challenge_html(markup):
    with pytest.raises(CaptureError):
        capture_from_html(markup)


def test_pure_dom_helpers_never_reach_network_or_db(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("pure helper reached the outside world")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse)
    monkeypatch.setattr(db, "connect", refuse)

    html = (
        f"<html><body><main><h2>Eng</h2><p>{SUBSTANTIAL_BODY}</p></main></body></html>"
    )
    assert extract_main_markdown(html) is not None
    assert detect_challenge(html) is None
    assert capture_from_html(html).jd_markdown


# --- replaceable browser boundary (src/jsa/browser.py) ----------------------


def test_render_page_html_raises_capture_error_when_playwright_missing(monkeypatch):
    monkeypatch.setitem(sys.modules, "playwright", None)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", None)
    with pytest.raises(CaptureError, match=r"playwright"):
        render_page_html("https://careers.example.com/jobs/1")


def _install_fake_playwright(
    monkeypatch,
    *,
    status=200,
    no_response=False,
    html="<html><body><main><p>ok</p></main></body></html>",
    title="Careers",
    goto_error=None,
    launch_error=None,
):
    recorded = {
        "launch_kwargs": None,
        "goto": [],
        "load_states": [],
        "waits": [],
        "closed_browser": False,
    }

    class FakePlaywrightError(Exception):
        pass

    class FakeResponse:
        def __init__(self, code):
            self.status = code

    class FakePage:
        def goto(self, url, **kwargs):
            recorded["goto"].append((url, kwargs))
            if goto_error is not None:
                raise (
                    FakePlaywrightError(goto_error)
                    if isinstance(goto_error, str)
                    else goto_error
                )
            return None if no_response else FakeResponse(status)

        def wait_for_load_state(self, state, **kwargs):
            recorded["load_states"].append((state, kwargs))

        def wait_for_timeout(self, ms):
            recorded["waits"].append(ms)

        def content(self):
            return html

        def title(self):
            return title

    class FakeContext:
        def new_page(self):
            return FakePage()

        def close(self):
            recorded["closed_context"] = True

    class FakeBrowser:
        def new_context(self, **kwargs):
            return FakeContext()

        def new_page(self):
            return FakePage()

        def close(self):
            recorded["closed_browser"] = True

    class FakeChromium:
        def launch(self, **kwargs):
            recorded["launch_kwargs"] = kwargs
            if launch_error is not None:
                raise (
                    FakePlaywrightError(launch_error)
                    if isinstance(launch_error, str)
                    else launch_error
                )
            return FakeBrowser()

    class FakePlaywrightCM:
        def __enter__(self):
            return types.SimpleNamespace(chromium=FakeChromium())

        def __exit__(self, exc_type, exc, tb):
            return False

    fake_sync_api = types.ModuleType("playwright.sync_api")
    fake_sync_api.Error = FakePlaywrightError
    fake_sync_api.sync_playwright = lambda: FakePlaywrightCM()
    fake_pkg = types.ModuleType("playwright")
    fake_pkg.sync_api = fake_sync_api

    monkeypatch.setitem(sys.modules, "playwright", fake_pkg)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", fake_sync_api)
    return recorded


def test_render_page_html_uses_system_chrome_channel_networkidle_and_settle(
    monkeypatch,
):
    monkeypatch.delenv("JSA_CHROME_BIN", raising=False)
    expected_html = f"<html><body><main><p>{SUBSTANTIAL_BODY}</p></main></body></html>"
    rec = _install_fake_playwright(monkeypatch, status=200, html=expected_html)

    got = render_page_html(
        "https://careers.example.com/jobs/1", timeout_ms=12_345, settle_ms=750
    )

    assert got == expected_html
    assert rec["launch_kwargs"]["headless"] is True
    assert rec["launch_kwargs"].get("channel") == "chrome"
    assert "executable_path" not in rec["launch_kwargs"]
    assert rec["goto"][0][0] == "https://careers.example.com/jobs/1"
    assert rec["goto"][0][1].get("timeout") == 12_345
    assert ("networkidle", {"timeout": 12_345}) in rec["load_states"]
    assert 750 in rec["waits"]
    assert rec["closed_browser"] is True


def test_render_page_html_honors_jsa_chrome_bin(monkeypatch):
    monkeypatch.setenv("JSA_CHROME_BIN", "/opt/chrome/chromium")
    rec = _install_fake_playwright(monkeypatch, status=200)

    render_page_html("https://careers.example.com/jobs/1")

    assert rec["launch_kwargs"].get("executable_path") == "/opt/chrome/chromium"
    assert "channel" not in rec["launch_kwargs"]


@pytest.mark.parametrize("status", [403, 404, 500, 503])
def test_render_page_html_rejects_non_2xx_and_closes_browser(monkeypatch, status):
    monkeypatch.delenv("JSA_CHROME_BIN", raising=False)
    rec = _install_fake_playwright(monkeypatch, status=status)
    with pytest.raises(CaptureError):
        render_page_html("https://careers.example.com/jobs/1")
    assert rec["closed_browser"] is True


def test_render_page_html_rejects_missing_response(monkeypatch):
    monkeypatch.delenv("JSA_CHROME_BIN", raising=False)
    rec = _install_fake_playwright(monkeypatch, no_response=True)
    with pytest.raises(CaptureError):
        render_page_html("https://careers.example.com/jobs/1")
    assert rec["closed_browser"] is True


def test_render_page_html_rejects_challenge_interstitial(monkeypatch):
    monkeypatch.delenv("JSA_CHROME_BIN", raising=False)
    rec = _install_fake_playwright(
        monkeypatch,
        status=200,
        title="Just a moment...",
        html="<html><head><title>Just a moment...</title></head><body>Verify you are human</body></html>",
    )
    with pytest.raises(CaptureError):
        render_page_html("https://careers.example.com/jobs/1")
    assert rec["closed_browser"] is True


def test_render_page_html_wraps_navigation_and_launch_errors_in_capture_error(
    monkeypatch,
):
    monkeypatch.delenv("JSA_CHROME_BIN", raising=False)
    rec = _install_fake_playwright(monkeypatch, goto_error="navigation timed out")
    with pytest.raises(CaptureError):
        render_page_html("https://careers.example.com/jobs/1")
    assert rec["closed_browser"] is True

    _install_fake_playwright(monkeypatch, launch_error="no chrome binary")
    with pytest.raises(CaptureError):
        render_page_html("https://careers.example.com/jobs/1")


# --- jsa generate / build_packet missing-JD recovery (PRD 04, XC-1, XC-6) ---


@pytest.fixture(autouse=True)
def agent(monkeypatch):
    stand_in = Agent()
    monkeypatch.setattr(agent_loop, "query", stand_in.query)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "test-oauth-token")
    return stand_in


@pytest.fixture(autouse=True)
def web(monkeypatch):
    stand_in = Web()

    def handle(_transport, request):
        return stand_in.handle(request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle)
    return stand_in


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    import docx

    profile = copy_example(tmp_path / "profile")
    packets = tmp_path / "packets"
    write_config_toml(profile, CONFIG.format(packets=packets))
    document = docx.Document()
    document.add_paragraph().add_run("Riley Resumeperson").bold = True
    document.add_paragraph("Built the Quuxlate platform from scratch.")
    document.save(family_dir(profile) / "resume.docx")
    monkeypatch.setenv("JSA_PROFILE_DIR", str(profile))
    monkeypatch.delenv("JSA_GENERATE_WORKERS", raising=False)
    return profile, packets


@pytest.fixture(autouse=True)
def gws(tmp_path, monkeypatch):
    stub = tmp_path / "stub-gws"
    stub.write_text(STUB.format(python=sys.executable), encoding="utf-8")
    stub.chmod(0o755)
    log = tmp_path / "gws.log"
    monkeypatch.setenv("JSA_GWS_BIN", str(stub))
    monkeypatch.setenv("STUB_LOG", str(log))
    monkeypatch.delenv("STUB_FAIL_IDS", raising=False)
    monkeypatch.delenv("STUB_FAIL_MODE", raising=False)
    return log


@pytest.fixture
def gdb(db_url):
    drop_all_tables(db_url)
    connection = db.connect()
    yield connection
    connection.close()


@pytest.fixture(autouse=True)
def no_real_browser(monkeypatch):
    """Safety net: tests that do not stub `browser_render` must never launch Chrome."""

    def refuse(url):
        raise CaptureError("browser unavailable in test")

    monkeypatch.setattr(generate_module, "render_page_html", refuse)


def url_of(conn, posting_id: int) -> str:
    return conn.execute(
        "SELECT url FROM postings WHERE id = ?", (posting_id,)
    ).fetchone()[0]


def test_tier1_capture_recovers_missing_jd_without_calling_browser(
    gdb, env, web, agent, gws, monkeypatch, capsys
):
    _, packets = env
    posting_id = seed(
        gdb, company="Acme Widgets, Inc.", title="Original Title", jd=None
    )
    gdb.execute(
        "UPDATE postings SET location = 'Original Loc' WHERE id = ?", (posting_id,)
    )
    url = url_of(gdb, posting_id)
    web.routes[url] = httpx.Response(
        200,
        text=json_ld_page(
            schema_job_posting(title="Different Page Title", location="New York, NY")
        ),
        headers={"content-type": "text/html"},
    )
    browser_calls = []
    monkeypatch.setattr(
        generate_module,
        "render_page_html",
        lambda u: browser_calls.append(u) or "",
    )

    code, _ = jsa_generate(monkeypatch, capsys)

    assert code == 0
    assert browser_calls == []
    folder = packets / "Acme Widgets - Original Title"
    assert (folder / "job_posting.md").is_file()
    assert "Build the platform." in (folder / "job_posting.md").read_text(
        encoding="utf-8"
    )
    assert "Build the platform." in agent.prompts[0]
    assert REDLINE_EDITS in entries(folder)
    assert column(gdb, posting_id, "added_to_tracker") == 1
    assert "Build the platform." in column(gdb, posting_id, "jd_markdown")
    assert column(gdb, posting_id, "title") == "Original Title"
    assert column(gdb, posting_id, "location") == "Original Loc"
    assert [row[0] for row in appended_rows(gws)] == [posting_id]


def test_tier1_ats_capture_recovers_missing_jd_without_calling_browser(
    gdb, env, web, agent, gws, monkeypatch, capsys
):
    _, packets = env
    job_id = "4012345"
    gh_url = f"https://job-boards.greenhouse.io/acme/jobs/{job_id}"
    posting_id = db.insert_posting(
        gdb,
        company="Acme Widgets, Inc.",
        title="Staff Engineer",
        url=gh_url,
        search_agent="claude",
    )
    gdb.execute(
        "UPDATE postings SET decision = 'Apply', decided_at = ?, role_family = ? WHERE id = ?",
        (LONG_AGO, ROLE_FAMILY, posting_id),
    )
    web.index("acme", [int(job_id)])
    web.routes[f"https://boards-api.greenhouse.io/v1/boards/acme/jobs/{job_id}"] = (
        httpx.Response(
            200,
            json={
                "title": "ATS Canonical Title",
                "content": "&lt;h2&gt;ATS Body&lt;/h2&gt;&lt;p&gt;Recover via Tier 1.&lt;/p&gt;",
                "location": {"name": "Remote"},
            },
        )
    )
    browser_calls = []
    monkeypatch.setattr(
        generate_module,
        "render_page_html",
        lambda u: browser_calls.append(u) or "",
    )

    code, _ = jsa_generate(monkeypatch, capsys)

    assert code == 0
    assert browser_calls == []
    assert "Recover via Tier 1." in (packets / PLAIN / "job_posting.md").read_text(
        encoding="utf-8"
    )
    assert column(gdb, posting_id, "title") == "Staff Engineer"
    assert column(gdb, posting_id, "added_to_tracker") == 1


@pytest.mark.parametrize(
    ("rendered_html", "expected_snippet"),
    [
        (
            f"<html><body><nav>Navigation</nav><main><h2>JS Rendered Role</h2><p>{SUBSTANTIAL_BODY}</p></main><footer>Footer</footer></body></html>",
            "architect, scale, and operate",
        ),
        (
            json_ld_page(schema_job_posting(description=JD_HTML)),
            "Build the platform.",
        ),
    ],
    ids=["rendered-main-dom", "rendered-json-ld"],
)
def test_tier2_browser_recovery_succeeds_when_tier1_fails(
    gdb, env, web, agent, gws, monkeypatch, capsys, rendered_html, expected_snippet
):
    _, packets = env
    posting_id = seed(gdb, title="DB Title", jd=None)
    gdb.execute("UPDATE postings SET location = 'DB Loc' WHERE id = ?", (posting_id,))
    url = url_of(gdb, posting_id)
    # Tier 1 gets an empty JS shell -> raises CaptureError.
    web.routes[url] = httpx.Response(
        200, text="<html><body><div id='root'></div></body></html>"
    )
    browser_calls = []
    monkeypatch.setattr(
        generate_module,
        "render_page_html",
        lambda u: browser_calls.append(u) or rendered_html,
    )

    code, _ = jsa_generate(monkeypatch, capsys)

    assert code == 0
    assert browser_calls == [url]
    folder = packets / "Acme Widgets - DB Title"
    jd_text = (folder / "job_posting.md").read_text(encoding="utf-8")
    assert expected_snippet in jd_text
    assert expected_snippet in agent.prompts[0]
    assert REDLINE_EDITS in entries(folder)
    assert expected_snippet in column(gdb, posting_id, "jd_markdown")
    assert column(gdb, posting_id, "title") == "DB Title"
    assert column(gdb, posting_id, "location") == "DB Loc"
    assert column(gdb, posting_id, "added_to_tracker") == 1
    assert [row[0] for row in appended_rows(gws)] == [posting_id]


def test_empty_job_posting_file_triggers_recovery_and_gets_replaced(
    gdb, env, web, agent, monkeypatch, capsys
):
    _, packets = env
    posting_id = seed(gdb, jd=None)
    folder = packets / PLAIN
    folder.mkdir(parents=True)
    (folder / "job_posting.md").write_text("   \n\t ", encoding="utf-8")
    rendered = f"<html><body><main><h2>Recovered</h2><p>{SUBSTANTIAL_BODY}</p></main></body></html>"
    monkeypatch.setattr(generate_module, "render_page_html", lambda u: rendered)

    code, _ = jsa_generate(monkeypatch, capsys)

    assert code == 0
    assert "architect, scale, and operate" in (folder / "job_posting.md").read_text(
        encoding="utf-8"
    )
    assert "architect, scale, and operate" in column(gdb, posting_id, "jd_markdown")
    assert column(gdb, posting_id, "added_to_tracker") == 1


def test_hand_filled_job_posting_skips_tier1_and_tier2_recovery(
    gdb, env, web, agent, monkeypatch, capsys
):
    _, packets = env
    job_id = "4012345"
    gh_url = f"https://job-boards.greenhouse.io/acme/jobs/{job_id}"
    posting_id = db.insert_posting(
        gdb,
        company="Acme Widgets, Inc.",
        title="Staff Engineer",
        url=gh_url,
        search_agent="claude",
    )
    gdb.execute(
        "UPDATE postings SET decision = 'Apply', decided_at = ?, role_family = ? WHERE id = ?",
        (LONG_AGO, ROLE_FAMILY, posting_id),
    )
    web.index("acme", [int(job_id)])
    folder = packets / PLAIN
    folder.mkdir(parents=True)
    (folder / "job_posting.md").write_text("Hand-written JD content", encoding="utf-8")
    browser_calls = []
    monkeypatch.setattr(
        generate_module,
        "render_page_html",
        lambda u: browser_calls.append(u) or "",
    )

    code, _ = jsa_generate(monkeypatch, capsys)

    assert code == 0
    assert browser_calls == []
    assert [
        r.url.path for r in web.requests if r.url.host == "boards-api.greenhouse.io"
    ] == ["/v1/boards/acme/jobs"]
    assert column(gdb, posting_id, "jd_markdown") is None
    assert (folder / "job_posting.md").read_text(encoding="utf-8") == (
        "Hand-written JD content"
    )
    assert "Hand-written JD content" in agent.prompts[0]


def test_existing_redline_edits_skips_recovery_even_when_jd_is_null(
    gdb, env, web, agent, monkeypatch, capsys
):
    _, packets = env
    posting_id = seed(gdb, jd=None)
    folder = packets / PLAIN
    folder.mkdir(parents=True)
    (folder / REDLINE_EDITS).write_text(
        json.dumps(
            {
                "explanation": "Already redlined.",
                "edits": [],
                "removals": [],
                "reorders": [],
                "flags": [],
                "skill_suggestions": [],
            }
        ),
        encoding="utf-8",
    )
    browser_calls = []
    monkeypatch.setattr(
        generate_module,
        "render_page_html",
        lambda u: browser_calls.append(u) or "",
    )

    code, _ = jsa_generate(monkeypatch, capsys)

    assert code == 0
    assert browser_calls == []
    assert agent.calls == []
    assert column(gdb, posting_id, "jd_markdown") is None
    assert column(gdb, posting_id, "added_to_tracker") == 1


def test_build_packet_without_client_never_triggers_recovery(gdb, env):
    _, packets = env
    posting_id = seed(gdb, jd=None)
    (job,) = db.packet_queue(gdb, posting_id=posting_id)
    cfg = load_config()
    sources = packet_sources()
    redline = redline_settings(cfg)
    browser_calls = []

    def fail_if_called(url):
        browser_calls.append(url)
        raise AssertionError("browser_render must not run when client is None")

    built = generate_module.build_packet(
        job,
        cfg,
        sources,
        redline,
        rewrite=True,
        client=None,
        browser_render=fail_if_called,
    )

    assert built is False
    assert browser_calls == []
    assert column(gdb, posting_id, "jd_markdown") is None
    assert not (packets / PLAIN / "job_posting.md").exists()


def test_id_triggers_recovery_and_completes_packet(
    gdb, env, web, agent, gws, monkeypatch, capsys
):
    _, packets = env
    posting_id = seed(gdb, jd=None)
    rendered = f"<html><body><main><h2>ID Recovery</h2><p>{SUBSTANTIAL_BODY}</p></main></body></html>"
    monkeypatch.setattr(generate_module, "render_page_html", lambda u: rendered)

    code, _ = jsa_generate(monkeypatch, capsys, "--id", posting_id)

    assert code == 0
    assert "architect, scale, and operate" in (
        packets / PLAIN / "job_posting.md"
    ).read_text(encoding="utf-8")
    assert "architect, scale, and operate" in column(gdb, posting_id, "jd_markdown")
    assert column(gdb, posting_id, "added_to_tracker") == 1


def test_dry_run_skips_recovery_and_writes_nothing(gdb, env, web, monkeypatch, capsys):
    _, packets = env
    posting_id = seed(gdb, jd=None)
    browser_calls = []
    monkeypatch.setattr(
        generate_module,
        "render_page_html",
        lambda u: browser_calls.append(u) or "",
    )

    code, _ = jsa_generate(monkeypatch, capsys, "--dry-run")

    assert code == 0
    assert browser_calls == []
    assert column(gdb, posting_id, "jd_markdown") is None
    assert not packets.exists() or entries(packets) == set()


def test_browser_launches_are_serialized_across_generate_workers(
    gdb, env, web, agent, gws, monkeypatch, capsys
):
    monkeypatch.setenv("JSA_GENERATE_WORKERS", "3")
    ids = [seed(gdb, company=f"Org{n} Labs", jd=None) for n in range(3)]

    lock = threading.Lock()
    in_flight = 0
    peak = 0
    rendered = (
        f"<html><body><main><h2>Role</h2><p>{SUBSTANTIAL_BODY}</p></main></body></html>"
    )

    def serialized_browser(url):
        nonlocal in_flight, peak
        with lock:
            in_flight += 1
            peak = max(peak, in_flight)
        try:
            time.sleep(0.08)
            return rendered
        finally:
            with lock:
                in_flight -= 1

    monkeypatch.setattr(generate_module, "render_page_html", serialized_browser)
    agent.respond = lambda prompt: result_message(result=REDLINE_JSON)

    code, _ = jsa_generate(monkeypatch, capsys)

    assert code == 0
    assert peak == 1
    assert all(column(gdb, pid, "added_to_tracker") == 1 for pid in ids)
    assert all(column(gdb, pid, "jd_markdown") is not None for pid in ids)


@pytest.mark.parametrize(
    "failure_mode",
    [
        "empty-url",
        "missing-playwright",
        "non-2xx",
        "timeout",
        "challenge-html",
        "short-dom",
    ],
)
def test_graceful_fallback_warns_leaves_head_only_and_never_fails_batch(
    gdb, env, web, agent, gws, monkeypatch, capsys, failure_mode
):
    _, packets = env
    blind = seed(gdb, company="Blind Labs", jd=None)
    sighted = seed(gdb, company="Sighted Labs")
    blind_url = url_of(gdb, blind)
    browser_calls = []

    if failure_mode == "empty-url":
        gdb.execute("UPDATE postings SET url = '' WHERE id = ?", (blind,))

    def fake_browser(url):
        browser_calls.append(url)
        if failure_mode == "missing-playwright":
            raise CaptureError("playwright is not installed")
        if failure_mode == "non-2xx":
            raise CaptureError("browser navigation returned HTTP 403")
        if failure_mode == "timeout":
            raise CaptureError("browser timed out waiting for networkidle")
        if failure_mode == "challenge-html":
            return "<html><head><title>Just a moment...</title></head><body>Verify you are human</body></html>"
        if failure_mode == "short-dom":
            return "<html><body><main><p>Too short</p></main></body></html>"
        raise AssertionError(f"unexpected mode {failure_mode}")

    monkeypatch.setattr(generate_module, "render_page_html", fake_browser)

    code, output = jsa_generate(monkeypatch, capsys)

    assert code == 0
    if failure_mode == "empty-url":
        assert browser_calls == []
    else:
        assert browser_calls == [blind_url]
    assert str(blind) in output
    assert "warning" in output.lower()
    assert entries(packets / "Blind Labs - Staff Engineer") == {
        "PatExample_Resume_StaffEngineer_BlindLabs.docx"
    }
    assert column(gdb, blind, "jd_markdown") is None
    assert column(gdb, blind, "added_to_tracker") == 0
    assert column(gdb, sighted, "added_to_tracker") == 1
    assert [row[0] for row in appended_rows(gws)] == [sighted]
    assert len(agent.calls) == 1


def test_id_with_empty_url_warns_leaves_head_only_and_keeps_row_queued(
    gdb, env, web, agent, gws, monkeypatch, capsys
):
    _, packets = env
    blind = seed(gdb, company="Blind Labs", jd=None)
    gdb.execute("UPDATE postings SET url = '' WHERE id = ?", (blind,))
    browser_calls = []
    monkeypatch.setattr(
        generate_module,
        "render_page_html",
        lambda u: browser_calls.append(u) or "",
    )

    code, output = jsa_generate(monkeypatch, capsys, "--id", blind)

    assert code == 0
    assert browser_calls == []
    assert str(blind) in output
    assert "warning" in output.lower()
    assert entries(packets / "Blind Labs - Staff Engineer") == {
        "PatExample_Resume_StaffEngineer_BlindLabs.docx"
    }
    assert column(gdb, blind, "jd_markdown") is None
    assert column(gdb, blind, "added_to_tracker") == 0
    assert not gws.exists()
    assert agent.calls == []


@pytest.mark.parametrize(
    "bad_url",
    ["", "   ", "/jobs/senior-engineer", "ftp://example.com/jobs/1", "https://"],
    ids=["empty", "whitespace", "relative", "non-http", "no-host"],
)
def test_render_page_html_rejects_unfetchable_urls_before_launching_browser(
    monkeypatch, bad_url
):
    rec = _install_fake_playwright(monkeypatch, status=200)
    with pytest.raises(CaptureError):
        render_page_html(bad_url)
    assert rec["launch_kwargs"] is None
    assert rec["goto"] == []


@pytest.mark.parametrize(
    "bad_url",
    ["   ", "/jobs/senior-engineer", "ftp://example.com/jobs/1"],
    ids=["whitespace", "relative", "non-http"],
)
def test_batch_generate_warns_and_continues_for_unfetchable_non_empty_urls(
    gdb, env, web, agent, gws, monkeypatch, capsys, bad_url
):
    _, packets = env
    blind = seed(gdb, company="Blind Labs", jd=None)
    sighted = seed(gdb, company="Sighted Labs")
    gdb.execute("UPDATE postings SET url = ? WHERE id = ?", (bad_url, blind))
    rec = _install_fake_playwright(monkeypatch, status=200)
    monkeypatch.setattr(generate_module, "render_page_html", render_page_html)

    code, output = jsa_generate(monkeypatch, capsys)

    assert code == 0
    assert rec["launch_kwargs"] is None
    assert rec["goto"] == []
    assert str(blind) in output
    assert "warning" in output.lower()
    assert entries(packets / "Blind Labs - Staff Engineer") == {
        "PatExample_Resume_StaffEngineer_BlindLabs.docx"
    }
    assert column(gdb, blind, "jd_markdown") is None
    assert column(gdb, blind, "added_to_tracker") == 0
    assert column(gdb, sighted, "added_to_tracker") == 1
    assert [row[0] for row in appended_rows(gws)] == [sighted]


def test_batch_generate_completes_empty_url_posting_when_jd_is_present(
    gdb, env, web, agent, gws, monkeypatch, capsys
):
    _, packets = env
    posting_id = seed(gdb, company="Email Labs")
    gdb.execute("UPDATE postings SET url = '' WHERE id = ?", (posting_id,))

    code, _ = jsa_generate(monkeypatch, capsys)

    assert code == 0
    folder = packets / "Email Labs - Staff Engineer"
    assert (folder / "job_posting.md").is_file()
    assert REDLINE_EDITS in entries(folder)
    assert column(gdb, posting_id, "closed_at") is None
    assert column(gdb, posting_id, "added_to_tracker") == 1
    assert [row[0] for row in appended_rows(gws)] == [posting_id]
