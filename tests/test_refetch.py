"""`jsa refetch` (issue #14; PRD 04 "Reconciliation" and "Projection reads and writes"; PRD 02 "Refetch scope" and "JD capture"; XC-4, XC-5, XC-6).

The database is the libSQL container. The outside world is replaced at the
documented seams: HTTP at the transport (the employer's ATS record), Claude at `agent_loop.query`, and
`gws` by a stub script reached through `JSA_GWS_BIN`. The profile and the packets directory are temporary
directories.
"""

import html
import itertools
import json
import shutil
import sys
from pathlib import Path

import docx
import httpx
import pytest
from conftest import drop_all_tables
from profile_helpers import (
    ROLE_FAMILIES,
    ROLE_FAMILY,
    copy_example,
    family_dir,
    write_config_toml,
)
from soffice_helpers import rendered
from test_generate import (
    BASE_LINE,
    CONFIG,
    LONG_AGO,
    QUUX_EDIT,
    REDLINE_EDITS,
    Agent,
    column,
    edit_copy,
    failed,
    jsa,
)
from test_review import Web
from test_tracker import params_of

from jsa import agent_loop, db, tracker
from jsa.naming import title_slug

STUB = """\
#!{python}
import json, os, sys

argv = sys.argv[1:]
with open(os.environ["STUB_LOG"], "a") as log:
    log.write(json.dumps(argv) + "\\n")
params = {{}}
for item in argv:
    try:
        parsed = json.loads(item)
    except ValueError:
        continue
    if isinstance(parsed, dict):
        params.update(parsed)
tab = params["range"].rsplit("!", 1)[0].strip("'")
method = next(word for word in argv if word in ("get", "update", "append"))
if method == "get":
    if os.environ.get("STUB_GET_FAIL"):
        print("boom", file=sys.stderr)
        sys.exit(1)
    with open(os.environ["STUB_SHEET"]) as sheet:
        tabs = json.load(sheet)
    if tab not in tabs:
        print("Unable to parse range: " + params["range"], file=sys.stderr)
        sys.exit(1)
    print(json.dumps({{"values": tabs[tab]}}))
elif method == "update":
    if os.environ.get("STUB_UPDATE_FAIL"):
        print("boom", file=sys.stderr)
        sys.exit(1)
    print(json.dumps({{"updatedCells": 1}}))
else:
    print(json.dumps({{"updates": {{"updatedRows": 1}}}}))
"""

OLD_TITLE = "Staff Engineer"
NEW_TITLE = "Principal Engineer"
OLD_JD = "Old description of the role."
NEW_JD = "Brand new description of the Frobnicator role."
OLD_LOCATION = "Boston, MA"
NEW_LOCATION = "Remote, US"
REVISION = "USER REVISION LINE"
OLD_DIR = "Acme Widgets - Staff Engineer"
NEW_DIR = "Acme Widgets - Principal Engineer"
OLD_COPY = "PatExample_Resume_StaffEngineer_AcmeWidgets.docx"
NEW_COPY = "PatExample_Resume_PrincipalEngineer_AcmeWidgets.docx"
APPLIED = "Applied"
DID_NOT_APPLY = "Did not apply"
DATE_APPLIED = "2026-10-02"
JOB_IDS = itertools.count(4000000)


@pytest.fixture(autouse=True)
def agent(monkeypatch):
    stand_in = Agent()
    monkeypatch.setattr(agent_loop, "query", stand_in.query)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "test-oauth-token")
    return stand_in


@pytest.fixture(autouse=True)
def web(monkeypatch):
    """Pages the test doesn't route answer 200 with plain HTML; nothing reaches the network."""
    stand_in = Web()

    def handle(_transport, request):
        return stand_in.handle(request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle)
    return stand_in


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    """A profile whose first role family has a distinctive base resume, and its packets directory."""
    profile = copy_example(tmp_path / "profile")
    packets = tmp_path / "packets"
    write_config_toml(profile, CONFIG.format(packets=packets))
    document = docx.Document()
    document.add_paragraph().add_run("Riley Resumeperson").bold = True
    document.add_paragraph(BASE_LINE)
    document.save(family_dir(profile) / "resume.docx")
    monkeypatch.setenv("JSA_PROFILE_DIR", str(profile))
    monkeypatch.delenv("JSA_GENERATE_WORKERS", raising=False)
    return profile, packets


@pytest.fixture(autouse=True)
def gws(tmp_path, monkeypatch):
    """A stub `gws` that logs every call and serves the Sheet written by `set_sheet`."""
    stub = tmp_path / "stub-gws"
    stub.write_text(STUB.format(python=sys.executable), encoding="utf-8")
    stub.chmod(0o755)
    log = tmp_path / "gws.log"
    sheet = tmp_path / "sheet.json"
    sheet.write_text(json.dumps({name: [] for name in ROLE_FAMILIES}), encoding="utf-8")
    monkeypatch.setenv("JSA_GWS_BIN", str(stub))
    monkeypatch.setenv("STUB_LOG", str(log))
    monkeypatch.setenv("STUB_SHEET", str(sheet))
    for name in ("STUB_GET_FAIL", "STUB_UPDATE_FAIL"):
        monkeypatch.delenv(name, raising=False)
    return log


@pytest.fixture
def rdb(db_url):
    """A connection to a database holding no postings but the test's own."""
    drop_all_tables(db_url)
    connection = db.connect()
    yield connection
    connection.close()


def sheet_cells(*rows):
    """One tab as `gws` returns it: a header, then one row per `(posting id, Status[, Date Applied])`.

    Like Sheets, it drops the trailing blank cells of a row.
    """
    cells = [["ID", "Company", "Title", "URL", "Posted", "Added", "Applied", "Status"]]
    for posting_id, status, *date_applied in rows:
        row = [str(posting_id), "Acme Widgets", OLD_TITLE, "u", "", "2026-10-01"]
        row += [*date_applied, ""][:1] + [status]
        while row[-1] == "":
            row.pop()
        cells.append(row)
    return cells


def write_tabs(gws, tabs):
    gws.with_name("sheet.json").write_text(json.dumps(tabs), encoding="utf-8")


def set_sheet(gws, *rows, tab=ROLE_FAMILY, elsewhere=None):
    """The Sheet: every role family's tab, with `rows` on `tab` and `elsewhere` (tab -> rows) on others."""
    tabs = {name: [] for name in ROLE_FAMILIES}
    tabs[tab] = sheet_cells(*rows)
    for name, other_rows in (elsewhere or {}).items():
        tabs[name] = sheet_cells(*other_rows)
    write_tabs(gws, tabs)


def seed(
    conn,
    *,
    title=OLD_TITLE,
    decision="Apply",
    search_agent="claude",
    jd=OLD_JD,
    location=OLD_LOCATION,
    company="Acme Widgets, Inc.",
    role_family=ROLE_FAMILY,
):
    job_id = next(JOB_IDS)
    posting_id = db.insert_posting(
        conn,
        company=company,
        title=title,
        url=f"https://job-boards.greenhouse.io/acme-widgets/jobs/{job_id}",
        search_agent=search_agent,
    )
    conn.execute(
        "UPDATE postings SET decision = ?, decided_at = ?, jd_markdown = ?, location = ?, "
        "role_family = ? WHERE id = ?",
        (
            decision,
            LONG_AGO if decision else None,
            jd,
            location,
            role_family,
            posting_id,
        ),
    )
    return posting_id


def _record_url(conn, posting_id) -> str:
    job_id = column(conn, posting_id, "url").rsplit("/", 1)[1]
    return f"https://boards-api.greenhouse.io/v1/boards/acme-widgets/jobs/{job_id}"


def employer(
    web, conn, posting_id, *, title=NEW_TITLE, body=NEW_JD, location=NEW_LOCATION
):
    """The employer's ATS record for the posting, as it reads now."""
    web.routes[_record_url(conn, posting_id)] = httpx.Response(
        200,
        json={
            "title": title,
            "content": html.escape(f"<p>{body}</p>"),
            "location": {"name": location},
        },
    )


def employer_down(web, conn, posting_id):
    web.routes[_record_url(conn, posting_id)] = httpx.Response(500)


def whole_row(conn, posting_id):
    return conn.execute("SELECT * FROM postings WHERE id = ?", (posting_id,)).fetchone()


def make_packet(conn, packets, posting_id, *, directory=OLD_DIR, copy=OLD_COPY):
    """A packet as `jsa generate` leaves it, with the user's revision in the resume copy and a note of their own."""
    folder = packets / directory
    folder.mkdir(parents=True)
    (folder / "job_posting.md").write_text(
        column(conn, posting_id, "jd_markdown"), encoding="utf-8"
    )
    (folder / "notes.txt").write_text("my own notes", encoding="utf-8")
    document = docx.Document()
    document.add_paragraph(BASE_LINE)
    document.save(folder / copy)
    edit_copy(folder / copy, REVISION)
    return folder


def tree(root: Path) -> dict[str, bytes]:
    """Every file under `root`, by relative path."""
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def stamps(root: Path) -> dict[str, int]:
    return {
        str(path.relative_to(root)): path.stat().st_mtime_ns
        for path in sorted(root.rglob("*"))
    }


def refetch(monkeypatch, capsys, *args):
    return jsa(monkeypatch, capsys, "refetch", *args)


def title_updates(log: Path) -> list[tuple[str, str]]:
    """The `(range, value)` of every Sheet cell write the stub saw."""
    writes = []
    if not log.exists():
        return writes
    for line in log.read_text().splitlines():
        argv = json.loads(line)
        if "update" in argv:
            params = params_of(argv)
            writes.append((params["range"], params["values"][0][0]))
    return writes


def flagged(code, output, posting_id) -> bool:
    return code != 0 or str(posting_id) in output or "flag" in output.lower()


# --- the tracker index --------------------------------------------------------


def test_the_index_maps_posting_ids_to_tab_row_number_and_status(gws):
    set_sheet(gws, (7, ""), (12, APPLIED))
    index = tracker.sheet_index("sheet-123", ROLE_FAMILIES)
    assert index[7].tab == ROLE_FAMILY
    assert index[7].number == 2 and index[7].status == ""
    assert index[12].tab == ROLE_FAMILY
    assert index[12].number == 3 and index[12].status == APPLIED


def test_the_index_reads_status_from_column_h_not_date_applied_from_g(gws):
    set_sheet(
        gws, (7, "", DATE_APPLIED), (8, DID_NOT_APPLY), (9, APPLIED, DATE_APPLIED)
    )
    index = tracker.sheet_index("sheet-123", ROLE_FAMILIES)
    assert index[7].status == ""
    assert index[8].status == DID_NOT_APPLY
    assert index[9].status == APPLIED
    assert not hasattr(index[7], "date_applied")


def test_the_index_reads_the_a_to_h_range(gws):
    set_sheet(gws, (7, ""))
    tracker.sheet_index("sheet-123", [ROLE_FAMILY])
    assert f"'{ROLE_FAMILY}'!A:H" in gws.read_text(encoding="utf-8")


def test_the_index_covers_every_role_familys_tab(gws):
    first, second = ROLE_FAMILIES
    set_sheet(gws, (7, ""), tab=first, elsewhere={second: [(8, APPLIED), (9, "")]})
    index = tracker.sheet_index("sheet-123", ROLE_FAMILIES)
    assert (index[7].tab, index[7].number, index[7].status) == (first, 2, "")
    assert (index[8].tab, index[8].number, index[8].status) == (
        second,
        2,
        APPLIED,
    )
    assert (index[9].tab, index[9].number) == (second, 3)


def test_the_index_reads_only_the_tabs_it_is_given(gws):
    first, second = ROLE_FAMILIES
    set_sheet(gws, (7, ""), tab=first, elsewhere={second: [(8, "")]})
    assert list(tracker.sheet_index("sheet-123", [second])) == [8]


def test_the_index_read_fails_naming_a_tab_the_sheet_lacks(gws):
    write_tabs(gws, {ROLE_FAMILIES[0]: sheet_cells((7, ""))})
    with pytest.raises(Exception, match=ROLE_FAMILIES[1]):
        tracker.sheet_index("sheet-123", ROLE_FAMILIES)


def test_the_index_skips_rows_whose_id_cell_is_not_an_integer(gws):
    cells = [
        ["ID", "Company"],
        ["abc", "Acme"],
        [],
        ["", "Acme"],
        ["4.5", "Acme"],
        ["21", "Acme", "Role", "u", "", "2026-10-01", "", APPLIED],
    ]
    write_tabs(
        gws, {name: cells if name == ROLE_FAMILY else [] for name in ROLE_FAMILIES}
    )
    index = tracker.sheet_index("sheet-123", ROLE_FAMILIES)
    assert list(index) == [21]
    assert index[21].number == 6


@pytest.mark.parametrize("tab", ROLE_FAMILIES)
def test_a_title_is_written_to_the_title_cell_of_the_rows_number_on_its_tab(gws, tab):
    tracker.set_title("sheet-123", tab, 9, "Principal Engineer")
    assert title_updates(gws) == [(f"'{tab}'!C9", "Principal Engineer")]


@pytest.mark.parametrize("lead", ["=", "+", "-", "@"])
def test_a_title_that_looks_like_a_formula_is_written_as_literal_text(gws, lead):
    text = f"{lead}HYPERLINK(1,2)"
    tracker.set_title("sheet-123", ROLE_FAMILY, 3, text)
    [(_, value)] = title_updates(gws)
    assert value != text and value.startswith("'") and text in value


def test_a_failed_title_write_raises(gws, monkeypatch):
    monkeypatch.setenv("STUB_UPDATE_FAIL", "1")
    with pytest.raises(Exception, match="gws"):
        tracker.set_title("sheet-123", ROLE_FAMILY, 3, "Principal Engineer")


# --- scope --------------------------------------------------------------------


def test_the_default_scope_is_apply_rows_with_a_blank_status(
    rdb, web, gws, monkeypatch, capsys
):
    absent = seed(rdb)
    blank = seed(rdb)
    applied = seed(rdb)
    did_not_apply = seed(rdb)
    other_status = seed(rdb)
    skipped = seed(rdb, decision="Skip")
    undecided = seed(rdb, decision=None)
    for posting_id in (
        absent,
        blank,
        applied,
        did_not_apply,
        other_status,
        skipped,
        undecided,
    ):
        employer(web, rdb, posting_id)
    set_sheet(
        gws,
        (blank, ""),
        (applied, APPLIED),
        (did_not_apply, DID_NOT_APPLY),
        (other_status, "Interviewing"),
        (skipped, ""),
    )
    code, _ = refetch(monkeypatch, capsys)
    assert code == 0
    for posting_id in (absent, blank):
        assert column(rdb, posting_id, "jd_markdown") == NEW_JD
    for posting_id in (applied, did_not_apply, other_status, skipped, undecided):
        assert column(rdb, posting_id, "jd_markdown") == OLD_JD
        assert column(rdb, posting_id, "title") == OLD_TITLE


def test_a_filled_date_applied_with_a_blank_status_is_still_in_the_default_scope(
    rdb, web, gws, monkeypatch, capsys
):
    posting_id = seed(rdb)
    employer(web, rdb, posting_id)
    set_sheet(gws, (posting_id, "", DATE_APPLIED))
    code, _ = refetch(monkeypatch, capsys)
    assert code == 0
    assert column(rdb, posting_id, "jd_markdown") == NEW_JD
    assert column(rdb, posting_id, "title") == NEW_TITLE
    assert title_updates(gws) == [(f"'{ROLE_FAMILY}'!C2", NEW_TITLE)]


def test_a_date_applied_does_not_exclude_a_blank_status_row_but_a_status_does(
    rdb, web, gws, monkeypatch, capsys
):
    open_row = seed(rdb)
    closed = seed(rdb)
    for posting_id in (open_row, closed):
        employer(web, rdb, posting_id)
    set_sheet(gws, (open_row, "", DATE_APPLIED), (closed, DID_NOT_APPLY, DATE_APPLIED))
    code, _ = refetch(monkeypatch, capsys)
    assert code == 0
    assert column(rdb, open_row, "jd_markdown") == NEW_JD
    assert column(rdb, closed, "jd_markdown") == OLD_JD


def test_a_failed_sheet_read_in_the_default_scope_exits_non_zero_before_any_change(
    rdb, web, gws, monkeypatch, capsys
):
    ids = [seed(rdb), seed(rdb)]
    for posting_id in ids:
        employer(web, rdb, posting_id)
    before = [whole_row(rdb, posting_id) for posting_id in ids]
    monkeypatch.setenv("STUB_GET_FAIL", "1")
    code, _ = refetch(monkeypatch, capsys)
    assert code != 0
    assert [whole_row(rdb, posting_id) for posting_id in ids] == before
    assert title_updates(gws) == []


def test_all_processes_every_row_including_applied_did_not_apply_and_skipped(
    rdb, web, gws, monkeypatch, capsys
):
    applied = seed(rdb)
    did_not_apply = seed(rdb)
    skipped = seed(rdb, decision="Skip")
    undecided = seed(rdb, decision=None)
    for posting_id in (applied, did_not_apply, skipped, undecided):
        employer(web, rdb, posting_id)
    set_sheet(gws, (applied, APPLIED), (did_not_apply, DID_NOT_APPLY))
    code, _ = refetch(monkeypatch, capsys, "--all")
    assert code == 0
    for posting_id in (applied, did_not_apply, skipped, undecided):
        assert column(rdb, posting_id, "jd_markdown") == NEW_JD
    assert title_updates(gws) == []


def test_all_continues_when_the_sheet_read_fails(rdb, web, gws, monkeypatch, capsys):
    posting_id = seed(rdb)
    employer(web, rdb, posting_id)
    monkeypatch.setenv("STUB_GET_FAIL", "1")
    refetch(monkeypatch, capsys, "--all")
    assert column(rdb, posting_id, "jd_markdown") == NEW_JD
    assert column(rdb, posting_id, "title") == NEW_TITLE
    assert title_updates(gws) == []


def test_id_processes_that_one_row_unconditionally(rdb, web, gws, monkeypatch, capsys):
    target = seed(rdb)
    other = seed(rdb)
    skipped = seed(rdb, decision="Skip")
    for posting_id in (target, other, skipped):
        employer(web, rdb, posting_id)
    set_sheet(gws, (target, APPLIED), (other, ""))
    code, _ = refetch(monkeypatch, capsys, "--id", target)
    assert code == 0
    assert column(rdb, target, "jd_markdown") == NEW_JD
    assert column(rdb, other, "jd_markdown") == OLD_JD
    code, _ = refetch(monkeypatch, capsys, "--id", skipped)
    assert code == 0
    assert column(rdb, skipped, "jd_markdown") == NEW_JD


def test_id_continues_when_the_sheet_read_fails(rdb, web, gws, monkeypatch, capsys):
    posting_id = seed(rdb)
    employer(web, rdb, posting_id)
    monkeypatch.setenv("STUB_GET_FAIL", "1")
    refetch(monkeypatch, capsys, "--id", posting_id)
    assert column(rdb, posting_id, "jd_markdown") == NEW_JD
    assert title_updates(gws) == []


# --- the insert rule ----------------------------------------------------------


def test_a_searched_row_takes_the_employers_title_slug_description_and_location(
    rdb, web, monkeypatch, capsys
):
    posting_id = seed(rdb)
    employer(web, rdb, posting_id)
    code, _ = refetch(monkeypatch, capsys, "--id", posting_id)
    assert code == 0
    assert column(rdb, posting_id, "title") == NEW_TITLE
    assert column(rdb, posting_id, "title_slug") == title_slug(NEW_TITLE)
    assert NEW_JD in column(rdb, posting_id, "jd_markdown")
    assert column(rdb, posting_id, "location") == NEW_LOCATION


def test_a_manual_row_keeps_its_title_and_slug_but_takes_description_and_location(
    rdb, web, monkeypatch, capsys
):
    posting_id = seed(rdb, search_agent="manual")
    slug = column(rdb, posting_id, "title_slug")
    employer(web, rdb, posting_id)
    code, _ = refetch(monkeypatch, capsys, "--id", posting_id)
    assert code == 0
    assert column(rdb, posting_id, "title") == OLD_TITLE
    assert column(rdb, posting_id, "title_slug") == slug
    assert NEW_JD in column(rdb, posting_id, "jd_markdown")
    assert column(rdb, posting_id, "location") == NEW_LOCATION


def test_a_manual_row_is_never_retitled_in_the_sheet_or_renamed_on_disk(
    rdb, web, gws, env, monkeypatch, capsys
):
    _, packets = env
    posting_id = seed(rdb, search_agent="manual")
    make_packet(rdb, packets, posting_id)
    employer(web, rdb, posting_id)
    set_sheet(gws, (posting_id, ""))
    refetch(monkeypatch, capsys, "--id", posting_id)
    assert title_updates(gws) == []
    assert {path.name for path in packets.iterdir()} == {OLD_DIR}


@pytest.mark.parametrize("fault", ["server-error", "unparseable"])
def test_a_failed_fetch_leaves_every_column_and_file_and_cell_untouched(
    rdb, web, gws, env, agent, fault, monkeypatch, capsys
):
    _, packets = env
    posting_id = seed(rdb)
    make_packet(rdb, packets, posting_id)
    set_sheet(gws, (posting_id, ""))
    if fault == "server-error":
        employer_down(web, rdb, posting_id)
    else:
        web.routes[_record_url(rdb, posting_id)] = httpx.Response(
            200, text="not json at all"
        )
    row, files = whole_row(rdb, posting_id), tree(packets)
    refetch(monkeypatch, capsys, "--id", posting_id)
    assert whole_row(rdb, posting_id) == row
    assert tree(packets) == files
    assert title_updates(gws) == []
    assert agent.calls == []


def test_one_failed_fetch_does_not_stop_the_other_rows(
    rdb, web, gws, monkeypatch, capsys
):
    broken, fine = seed(rdb), seed(rdb)
    employer_down(web, rdb, broken)
    employer(web, rdb, fine)
    set_sheet(gws)
    refetch(monkeypatch, capsys)
    assert column(rdb, broken, "jd_markdown") == OLD_JD
    assert column(rdb, fine, "jd_markdown") == NEW_JD


# --- title propagation --------------------------------------------------------


def test_a_retitled_unapplied_tracked_row_gets_its_title_cell_rewritten(
    rdb, web, gws, monkeypatch, capsys
):
    seed(rdb)
    posting_id = seed(rdb)
    employer(web, rdb, posting_id)
    set_sheet(gws, (posting_id - 1, APPLIED), (posting_id, ""))
    code, _ = refetch(monkeypatch, capsys, "--id", posting_id)
    assert code == 0
    assert title_updates(gws) == [(f"'{ROLE_FAMILY}'!C3", NEW_TITLE)]


def test_a_retitled_row_is_rewritten_on_the_tab_the_index_found_it_on(
    rdb, web, gws, monkeypatch, capsys
):
    first, second = ROLE_FAMILIES
    on_first = seed(rdb, role_family=first)
    on_second = seed(rdb, role_family=second)
    for posting_id in (on_first, on_second):
        employer(web, rdb, posting_id)
    set_sheet(
        gws,
        (on_first, ""),
        tab=first,
        elsewhere={second: [(on_first + 1000, APPLIED), (on_second, "")]},
    )
    code, _ = refetch(monkeypatch, capsys)
    assert code == 0
    assert sorted(title_updates(gws)) == sorted(
        [(f"'{first}'!C2", NEW_TITLE), (f"'{second}'!C3", NEW_TITLE)]
    )


def test_the_title_goes_where_the_index_found_the_row_not_where_the_role_family_says(
    rdb, web, gws, monkeypatch, capsys
):
    """A posting whose role family changed after it was tracked still sits on its old tab (PRD 04)."""
    first, second = ROLE_FAMILIES
    posting_id = seed(rdb, role_family=second)
    employer(web, rdb, posting_id)
    set_sheet(gws, (posting_id, ""), tab=first)
    code, _ = refetch(monkeypatch, capsys, "--id", posting_id)
    assert code == 0
    assert title_updates(gws) == [(f"'{first}'!C2", NEW_TITLE)]


def test_a_retitle_to_formula_text_is_written_to_the_sheet_as_literal_text(
    rdb, web, gws, monkeypatch, capsys
):
    posting_id = seed(rdb)
    employer(web, rdb, posting_id, title='=HYPERLINK("http://x","y")')
    set_sheet(gws, (posting_id, ""))
    refetch(monkeypatch, capsys, "--id", posting_id)
    [(cell, value)] = title_updates(gws)
    assert cell == f"'{ROLE_FAMILY}'!C2" and value.startswith("'=HYPERLINK")


@pytest.mark.parametrize("status", [APPLIED, DID_NOT_APPLY, "Interviewing"])
@pytest.mark.parametrize("date_applied", ["", DATE_APPLIED])
def test_a_retitled_row_with_a_status_keeps_its_title_cell(
    rdb, web, gws, monkeypatch, capsys, status, date_applied
):
    posting_id = seed(rdb)
    employer(web, rdb, posting_id)
    set_sheet(gws, (posting_id, status, date_applied))
    refetch(monkeypatch, capsys, "--all")
    assert column(rdb, posting_id, "title") == NEW_TITLE
    assert title_updates(gws) == []


def test_a_retitled_row_with_a_date_applied_but_a_blank_status_gets_its_title_cell_rewritten(
    rdb, web, gws, monkeypatch, capsys
):
    posting_id = seed(rdb)
    employer(web, rdb, posting_id)
    set_sheet(gws, (posting_id, "", DATE_APPLIED))
    refetch(monkeypatch, capsys, "--all")
    assert title_updates(gws) == [(f"'{ROLE_FAMILY}'!C2", NEW_TITLE)]


def test_a_retitled_row_missing_from_the_sheet_has_no_cell_to_rewrite(
    rdb, web, gws, monkeypatch, capsys
):
    posting_id = seed(rdb)
    employer(web, rdb, posting_id)
    set_sheet(gws)
    code, _ = refetch(monkeypatch, capsys)
    assert code == 0
    assert column(rdb, posting_id, "title") == NEW_TITLE
    assert title_updates(gws) == []


def test_an_unchanged_title_is_not_rewritten_in_the_sheet(
    rdb, web, gws, monkeypatch, capsys
):
    posting_id = seed(rdb)
    employer(web, rdb, posting_id, title=OLD_TITLE)
    set_sheet(gws, (posting_id, ""))
    refetch(monkeypatch, capsys, "--id", posting_id)
    assert title_updates(gws) == []
    assert NEW_JD in column(rdb, posting_id, "jd_markdown")


def test_a_failed_sheet_write_is_flagged_and_the_database_update_stands(
    rdb, web, gws, env, monkeypatch, capsys
):
    _, packets = env
    posting_id = seed(rdb)
    make_packet(rdb, packets, posting_id)
    employer(web, rdb, posting_id)
    set_sheet(gws, (posting_id, ""))
    monkeypatch.setenv("STUB_UPDATE_FAIL", "1")
    code, output = refetch(monkeypatch, capsys, "--id", posting_id)
    assert flagged(code, output, posting_id)
    assert column(rdb, posting_id, "title") == NEW_TITLE
    assert NEW_JD in column(rdb, posting_id, "jd_markdown")
    # The failed write doesn't block the packet's refresh either.
    assert (packets / NEW_DIR / NEW_COPY).exists()


# --- the packet ---------------------------------------------------------------


def test_a_retitled_row_with_a_packet_is_renamed_and_regenerated_in_place(
    rdb, web, gws, env, agent, monkeypatch, capsys
):
    _, packets = env
    posting_id = seed(rdb)
    folder = make_packet(rdb, packets, posting_id)
    revised = (folder / OLD_COPY).read_bytes()
    employer(web, rdb, posting_id)
    set_sheet(gws, (posting_id, ""))
    code, _ = refetch(monkeypatch, capsys)
    assert code == 0
    assert {path.name for path in packets.iterdir()} == {NEW_DIR}
    renamed = packets / NEW_DIR
    assert (renamed / NEW_COPY).read_bytes() == revised
    assert not (renamed / OLD_COPY).exists()
    assert NEW_JD in (renamed / "job_posting.md").read_text(encoding="utf-8")
    assert (renamed / "notes.txt").read_text(encoding="utf-8") == "my own notes"
    assert {path.name for path in renamed.iterdir()} == {
        "job_posting.md",
        REDLINE_EDITS,
        "notes.txt",
        NEW_COPY,
        NEW_PDF,
    }


def test_the_redline_reads_the_users_revised_copy_and_the_new_posting(
    rdb, web, gws, env, agent, monkeypatch, capsys
):
    _, packets = env
    posting_id = seed(rdb)
    make_packet(rdb, packets, posting_id)
    employer(web, rdb, posting_id)
    set_sheet(gws, (posting_id, ""))
    refetch(monkeypatch, capsys)
    [prompt] = agent.prompts
    assert REVISION in prompt
    assert NEW_JD in prompt and OLD_JD not in prompt


def test_a_description_only_change_regenerates_without_renaming(
    rdb, web, gws, env, agent, monkeypatch, capsys
):
    _, packets = env
    posting_id = seed(rdb)
    folder = make_packet(rdb, packets, posting_id)
    revised = (folder / OLD_COPY).read_bytes()
    employer(web, rdb, posting_id, title=OLD_TITLE, location=OLD_LOCATION)
    set_sheet(gws, (posting_id, ""))
    code, _ = refetch(monkeypatch, capsys)
    assert code == 0
    assert {path.name for path in packets.iterdir()} == {OLD_DIR}
    assert (folder / OLD_COPY).read_bytes() == revised
    assert NEW_JD in (folder / "job_posting.md").read_text(encoding="utf-8")
    assert len(agent.calls) == 1
    assert REDLINE_EDITS in {path.name for path in folder.iterdir()}
    assert title_updates(gws) == []


def test_a_location_only_change_touches_no_file(
    rdb, web, gws, env, agent, monkeypatch, capsys
):
    _, packets = env
    posting_id = seed(rdb)
    employer(web, rdb, posting_id, title=OLD_TITLE, location=OLD_LOCATION)
    set_sheet(gws, (posting_id, ""))
    refetch(monkeypatch, capsys, "--id", posting_id)
    make_packet(rdb, packets, posting_id)
    agent.calls.clear()
    employer(web, rdb, posting_id, title=OLD_TITLE, location=NEW_LOCATION)
    files, times = tree(packets), stamps(packets)
    code, _ = refetch(monkeypatch, capsys, "--id", posting_id)
    assert code == 0
    assert column(rdb, posting_id, "location") == NEW_LOCATION
    assert tree(packets) == files and stamps(packets) == times
    assert agent.calls == []
    assert title_updates(gws) == []


def test_an_unchanged_posting_touches_nothing_and_a_second_run_is_a_no_op(
    rdb, web, gws, env, agent, monkeypatch, capsys
):
    _, packets = env
    posting_id = seed(rdb)
    employer(web, rdb, posting_id)
    set_sheet(gws, (posting_id, ""))
    refetch(monkeypatch, capsys, "--id", posting_id)
    make_packet(rdb, packets, posting_id, directory=NEW_DIR, copy=NEW_COPY)
    agent.calls.clear()
    row, files, times = whole_row(rdb, posting_id), tree(packets), stamps(packets)
    writes = len(title_updates(gws))
    code, _ = refetch(monkeypatch, capsys, "--id", posting_id)
    assert code == 0
    assert whole_row(rdb, posting_id) == row
    assert tree(packets) == files and stamps(packets) == times
    assert agent.calls == []
    assert len(title_updates(gws)) == writes


@pytest.mark.parametrize("change", ["description", "title", "location"])
def test_a_row_without_a_packet_directory_gets_none(
    rdb, web, gws, env, agent, change, monkeypatch, capsys
):
    _, packets = env
    posting_id = seed(rdb)
    employer(
        web,
        rdb,
        posting_id,
        title=NEW_TITLE if change == "title" else OLD_TITLE,
        body=NEW_JD if change == "description" else OLD_JD,
        location=NEW_LOCATION if change == "location" else OLD_LOCATION,
    )
    set_sheet(gws, (posting_id, ""))
    code, _ = refetch(monkeypatch, capsys)
    assert code == 0
    assert not packets.exists() or list(packets.iterdir()) == []
    assert agent.calls == []


def test_a_taken_directory_name_blocks_the_rename_and_flags_the_row(
    rdb, web, gws, env, monkeypatch, capsys
):
    _, packets = env
    posting_id = seed(rdb)
    folder = make_packet(rdb, packets, posting_id)
    squatter = packets / NEW_DIR
    squatter.mkdir()
    (squatter / "theirs.txt").write_text("someone else's packet", encoding="utf-8")
    employer(web, rdb, posting_id)
    set_sheet(gws, (posting_id, ""))
    before = {path: tree(path) for path in (folder, squatter)}
    code, output = refetch(monkeypatch, capsys)
    assert flagged(code, output, posting_id)
    assert {path.name for path in packets.iterdir()} == {OLD_DIR, NEW_DIR}
    assert tree(squatter) == before[squatter]
    assert (folder / OLD_COPY).read_bytes() == before[folder][OLD_COPY]
    for name in before[folder]:
        assert (folder / name).exists()
    assert (folder / "notes.txt").read_bytes() == before[folder]["notes.txt"]


# --- a finished redline and a changed description (PRD 04 "Packet refresh on drift") ---


# A redline record in which no edit was applied, so the packet's resume PDF is a finished file.
NO_EDIT_RECORD = json.dumps(
    {
        "explanation": "Already aligned.",
        "edits": [],
        "removals": [],
        "reorders": [],
        "flags": [],
        "skill_suggestions": [],
    }
)


def packet_with_record(rdb, packets, posting_id, record=None):
    folder = make_packet(rdb, packets, posting_id)
    record = record or NO_EDIT_RECORD
    (folder / REDLINE_EDITS).write_text(record, encoding="utf-8")
    return folder, record


def test_a_changed_description_with_a_finished_redline_flags_the_row_naming_the_file_and_the_command(
    rdb, web, gws, env, agent, monkeypatch, capsys
):
    _, packets = env
    posting_id = seed(rdb)
    folder, record = packet_with_record(rdb, packets, posting_id)
    revised = (folder / OLD_COPY).read_bytes()
    employer(web, rdb, posting_id, title=OLD_TITLE, location=OLD_LOCATION)
    set_sheet(gws, (posting_id, ""))
    code, output = refetch(monkeypatch, capsys)
    assert code != 0
    assert str(folder / REDLINE_EDITS) in output
    assert f"jsa generate --id {posting_id}" in output
    assert agent.calls == []
    assert (folder / REDLINE_EDITS).read_text(encoding="utf-8") == record
    assert (folder / OLD_COPY).read_bytes() == revised
    assert NEW_JD in (folder / "job_posting.md").read_text(encoding="utf-8")
    assert (folder / "notes.txt").exists()


def test_a_retitle_and_a_changed_description_with_a_finished_redline_renames_then_flags_the_new_path(
    rdb, web, gws, env, agent, monkeypatch, capsys
):
    _, packets = env
    posting_id = seed(rdb)
    folder, record = packet_with_record(rdb, packets, posting_id)
    revised = (folder / OLD_COPY).read_bytes()
    employer(web, rdb, posting_id)
    set_sheet(gws, (posting_id, ""))
    code, output = refetch(monkeypatch, capsys)
    renamed = packets / NEW_DIR
    assert code != 0
    assert str(renamed / REDLINE_EDITS) in output
    assert f"jsa generate --id {posting_id}" in output
    assert {path.name for path in packets.iterdir()} == {NEW_DIR}
    assert (renamed / NEW_COPY).read_bytes() == revised
    assert (renamed / REDLINE_EDITS).read_text(encoding="utf-8") == record
    assert NEW_JD in (renamed / "job_posting.md").read_text(encoding="utf-8")
    assert agent.calls == []
    assert title_updates(gws) != []


def test_a_title_only_change_with_a_finished_redline_flags_nothing(
    rdb, web, gws, env, agent, monkeypatch, capsys
):
    _, packets = env
    posting_id = seed(rdb)
    _, record = packet_with_record(rdb, packets, posting_id)
    employer(web, rdb, posting_id, body=OLD_JD)
    set_sheet(gws, (posting_id, ""))
    code, output = refetch(monkeypatch, capsys)
    assert code == 0
    assert REDLINE_EDITS not in output
    assert "jsa generate" not in output
    renamed = packets / NEW_DIR
    assert (renamed / REDLINE_EDITS).read_text(encoding="utf-8") == record
    assert agent.calls == []


def test_a_manual_rows_changed_description_with_a_finished_redline_flags_the_row_in_place(
    rdb, web, gws, env, agent, monkeypatch, capsys
):
    _, packets = env
    posting_id = seed(rdb, search_agent="manual")
    folder, record = packet_with_record(rdb, packets, posting_id)
    employer(web, rdb, posting_id, title=NEW_TITLE, location=OLD_LOCATION)
    set_sheet(gws, (posting_id, ""))
    code, output = refetch(monkeypatch, capsys)
    assert code != 0
    assert str(folder / REDLINE_EDITS) in output
    assert f"jsa generate --id {posting_id}" in output
    assert {path.name for path in packets.iterdir()} == {OLD_DIR}
    assert (folder / REDLINE_EDITS).read_text(encoding="utf-8") == record
    assert NEW_JD in (folder / "job_posting.md").read_text(encoding="utf-8")
    assert agent.calls == []
    assert title_updates(gws) == []


def test_a_manual_rows_changed_description_without_a_redline_record_regenerates_in_place(
    rdb, web, gws, env, agent, monkeypatch, capsys
):
    _, packets = env
    posting_id = seed(rdb, search_agent="manual")
    folder = make_packet(rdb, packets, posting_id)
    employer(web, rdb, posting_id, title=NEW_TITLE, location=OLD_LOCATION)
    set_sheet(gws, (posting_id, ""))
    code, output = refetch(monkeypatch, capsys)
    assert code == 0
    assert "jsa generate" not in output
    assert {path.name for path in packets.iterdir()} == {OLD_DIR}
    assert NEW_JD in (folder / "job_posting.md").read_text(encoding="utf-8")
    assert len(agent.calls) == 1
    assert title_updates(gws) == []


def test_a_manual_row_whose_only_difference_is_the_employers_title_is_left_untouched(
    rdb, web, gws, env, agent, monkeypatch, capsys
):
    _, packets = env
    posting_id = seed(rdb, search_agent="manual")
    packet_with_record(rdb, packets, posting_id)
    employer(web, rdb, posting_id, title=NEW_TITLE, body=OLD_JD, location=OLD_LOCATION)
    set_sheet(gws, (posting_id, ""))
    row, files, times = whole_row(rdb, posting_id), tree(packets), stamps(packets)
    code, output = refetch(monkeypatch, capsys)
    assert code == 0
    assert "jsa generate" not in output
    assert whole_row(rdb, posting_id) == row
    assert tree(packets) == files and stamps(packets) == times
    assert agent.calls == []
    assert title_updates(gws) == []


def test_a_changed_description_without_a_redline_record_runs_the_redline_and_flags_nothing(
    rdb, web, gws, env, agent, monkeypatch, capsys
):
    _, packets = env
    posting_id = seed(rdb)
    folder = make_packet(rdb, packets, posting_id)
    employer(web, rdb, posting_id, title=OLD_TITLE, location=OLD_LOCATION)
    set_sheet(gws, (posting_id, ""))
    code, output = refetch(monkeypatch, capsys)
    assert code == 0
    assert "jsa generate" not in output
    assert len(agent.calls) == 1
    assert (folder / REDLINE_EDITS).is_file()


def test_the_flag_for_a_finished_redline_does_not_stop_the_other_rows(
    rdb, web, gws, env, agent, monkeypatch, capsys
):
    _, packets = env
    held = seed(rdb)
    packet_with_record(rdb, packets, held)
    other = seed(rdb, company="Other Labs")
    make_packet(
        rdb,
        packets,
        other,
        directory="Other Labs - Staff Engineer",
        copy="PatExample_Resume_StaffEngineer_OtherLabs.docx",
    )
    for posting_id in (held, other):
        employer(web, rdb, posting_id, title=OLD_TITLE, location=OLD_LOCATION)
    set_sheet(gws, (held, ""), (other, ""))
    code, output = refetch(monkeypatch, capsys)
    assert code != 0
    assert f"jsa generate --id {held}" in output
    assert f"jsa generate --id {other}" not in output
    assert len(agent.calls) == 1
    assert (packets / "Other Labs - Staff Engineer" / REDLINE_EDITS).is_file()


OLD_PDF = OLD_COPY.replace(".docx", ".pdf")
NEW_PDF = NEW_COPY.replace(".docx", ".pdf")


@pytest.mark.parametrize("role_family", [None, "Quantum Basket Weaving"])
def test_a_retitled_row_whose_role_family_the_profile_lacks_is_renamed_but_not_regenerated_and_flagged(
    rdb, web, gws, env, agent, monkeypatch, capsys, role_family
):
    _, packets = env
    posting_id = seed(rdb, role_family=role_family)
    folder = make_packet(rdb, packets, posting_id)
    revised = (folder / OLD_COPY).read_bytes()
    employer(web, rdb, posting_id)
    set_sheet(gws, (posting_id, ""))
    code, output = refetch(monkeypatch, capsys, "--id", posting_id)
    assert flagged(code, output, posting_id)
    assert f"jsa revise --id {posting_id}" in output
    assert column(rdb, posting_id, "title") == NEW_TITLE
    assert (packets / NEW_DIR / NEW_COPY).read_bytes() == revised
    assert agent.calls == []


def test_a_retitle_renames_the_resume_pdf_with_the_copy_and_leaves_it_untouched(
    rdb, web, gws, env, agent, soffice, monkeypatch, capsys
):
    _, packets = env
    posting_id = seed(rdb)
    folder = make_packet(rdb, packets, posting_id)
    (folder / OLD_PDF).write_bytes(b"MY OWN EXPORT")
    (folder / REDLINE_EDITS).write_text(NO_EDIT_RECORD, encoding="utf-8")
    employer(web, rdb, posting_id, body=OLD_JD)
    set_sheet(gws, (posting_id, ""))
    code, _ = refetch(monkeypatch, capsys)
    assert code == 0
    renamed = packets / NEW_DIR
    assert (renamed / NEW_PDF).read_bytes() == b"MY OWN EXPORT"
    assert not (renamed / OLD_PDF).exists()
    assert (renamed / REDLINE_EDITS).read_text(encoding="utf-8") == NO_EDIT_RECORD
    assert not [p for p in renamed.iterdir() if p.name.endswith("_redline.docx")]
    assert agent.calls == []
    assert rendered(soffice) == []


def test_a_retitle_leaves_a_redlined_copy_without_a_pdf_and_renders_none(
    rdb, web, gws, env, agent, soffice, monkeypatch, capsys
):
    _, packets = env
    posting_id = seed(rdb)
    folder = make_packet(rdb, packets, posting_id)
    applied = json.dumps(
        {
            "explanation": None,
            "edits": [{**QUUX_EDIT, "validation": None}],
            "removals": [],
            "reorders": [],
            "flags": [],
            "skill_suggestions": [],
        }
    )
    (folder / REDLINE_EDITS).write_text(applied, encoding="utf-8")
    revised = (folder / OLD_COPY).read_bytes()
    employer(web, rdb, posting_id, body=OLD_JD)
    set_sheet(gws, (posting_id, ""))
    code, _ = refetch(monkeypatch, capsys)
    assert code == 0
    renamed = packets / NEW_DIR
    assert (renamed / NEW_COPY).read_bytes() == revised
    assert NEW_PDF not in {path.name for path in renamed.iterdir()}
    assert agent.calls == []
    assert rendered(soffice) == []


def test_a_description_only_change_flags_the_row_and_leaves_the_resume_pdf_and_record_alone(
    rdb, web, gws, env, agent, soffice, monkeypatch, capsys
):
    _, packets = env
    posting_id = seed(rdb)
    folder = make_packet(rdb, packets, posting_id)
    (folder / OLD_PDF).write_bytes(b"MY OWN EXPORT")
    (folder / REDLINE_EDITS).write_text(NO_EDIT_RECORD, encoding="utf-8")
    employer(web, rdb, posting_id, title=OLD_TITLE, location=OLD_LOCATION)
    set_sheet(gws, (posting_id, ""))
    code, output = refetch(monkeypatch, capsys)
    assert code != 0
    assert str(folder / REDLINE_EDITS) in output
    assert (folder / OLD_PDF).read_bytes() == b"MY OWN EXPORT"
    assert (folder / REDLINE_EDITS).read_text(encoding="utf-8") == NO_EDIT_RECORD
    assert NEW_JD in (folder / "job_posting.md").read_text(encoding="utf-8")
    assert agent.calls == []
    assert rendered(soffice) == []


def test_a_taken_resume_pdf_name_blocks_the_rename_and_flags_the_row(
    rdb, web, gws, env, monkeypatch, capsys
):
    _, packets = env
    posting_id = seed(rdb)
    folder = make_packet(rdb, packets, posting_id)
    (folder / OLD_PDF).write_bytes(b"MY OWN EXPORT")
    squatter = b"a different file at the new resume PDF name"
    (folder / NEW_PDF).write_bytes(squatter)
    employer(web, rdb, posting_id)
    set_sheet(gws, (posting_id, ""))
    code, output = refetch(monkeypatch, capsys)
    assert flagged(code, output, posting_id)
    assert {path.name for path in packets.iterdir()} == {OLD_DIR}
    assert (folder / OLD_PDF).read_bytes() == b"MY OWN EXPORT"
    assert (folder / NEW_PDF).read_bytes() == squatter
    assert (folder / "notes.txt").exists()


def test_a_taken_resume_file_name_blocks_the_rename_and_flags_the_row(
    rdb, web, gws, env, monkeypatch, capsys
):
    _, packets = env
    posting_id = seed(rdb)
    folder = make_packet(rdb, packets, posting_id)
    squatter = b"a different file at the new resume name"
    (folder / NEW_COPY).write_bytes(squatter)
    employer(web, rdb, posting_id)
    set_sheet(gws, (posting_id, ""))
    original = (folder / OLD_COPY).read_bytes()
    code, output = refetch(monkeypatch, capsys)
    assert flagged(code, output, posting_id)
    assert {path.name for path in packets.iterdir()} == {OLD_DIR}
    assert (folder / OLD_COPY).read_bytes() == original
    assert (folder / NEW_COPY).read_bytes() == squatter
    assert (folder / "notes.txt").exists()


OLD_LETTER = OLD_COPY.replace("_Resume_", "_CoverLetter_")
NEW_LETTER = NEW_COPY.replace("_Resume_", "_CoverLetter_")
OLD_LETTER_PDF = OLD_LETTER.replace(".docx", ".pdf")
NEW_LETTER_PDF = NEW_LETTER.replace(".docx", ".pdf")


@pytest.mark.parametrize("extension", ["docx", "pdf"])
def test_a_retitle_renames_the_cover_letter_copy_with_the_resume_copy_and_never_rewrites_it(
    rdb, web, gws, env, monkeypatch, capsys, extension
):
    profile, packets = env
    (family_dir(profile) / f"cover_letter.{extension}").write_bytes(b"THE BASE LETTER")
    posting_id = seed(rdb)
    folder = make_packet(rdb, packets, posting_id)
    old = OLD_LETTER.replace(".docx", f".{extension}")
    new = NEW_LETTER.replace(".docx", f".{extension}")
    (folder / old).write_bytes(b"MY REVISED LETTER")
    employer(web, rdb, posting_id)
    set_sheet(gws, (posting_id, ""))
    code, _ = refetch(monkeypatch, capsys)
    assert code == 0
    renamed = packets / NEW_DIR
    assert (renamed / new).read_bytes() == b"MY REVISED LETTER"
    assert not (renamed / old).exists()
    assert (renamed / NEW_COPY).exists()


def test_a_retitle_renames_the_cover_letter_pdf_with_its_docx_copy_and_renders_none(
    rdb, web, gws, env, soffice, monkeypatch, capsys
):
    profile, packets = env
    (family_dir(profile) / "cover_letter.docx").write_bytes(b"THE BASE LETTER")
    posting_id = seed(rdb)
    folder = make_packet(rdb, packets, posting_id)
    (folder / OLD_LETTER).write_bytes(b"MY REVISED LETTER")
    (folder / OLD_LETTER_PDF).write_bytes(b"MY LETTER EXPORT")
    employer(web, rdb, posting_id)
    set_sheet(gws, (posting_id, ""))
    code, _ = refetch(monkeypatch, capsys)
    assert code == 0
    renamed = packets / NEW_DIR
    assert (renamed / NEW_LETTER).read_bytes() == b"MY REVISED LETTER"
    assert (renamed / NEW_LETTER_PDF).read_bytes() == b"MY LETTER EXPORT"
    assert not (renamed / OLD_LETTER_PDF).exists()
    assert NEW_LETTER not in rendered(soffice)


def test_a_taken_cover_letter_pdf_name_blocks_the_rename_and_flags_the_row(
    rdb, web, gws, env, monkeypatch, capsys
):
    _, packets = env
    posting_id = seed(rdb)
    folder = make_packet(rdb, packets, posting_id)
    (folder / OLD_LETTER).write_bytes(b"MY REVISED LETTER")
    (folder / OLD_LETTER_PDF).write_bytes(b"MY LETTER EXPORT")
    squatter = b"a different file at the new cover letter PDF name"
    (folder / NEW_LETTER_PDF).write_bytes(squatter)
    employer(web, rdb, posting_id)
    set_sheet(gws, (posting_id, ""))
    code, output = refetch(monkeypatch, capsys)
    assert flagged(code, output, posting_id)
    assert {path.name for path in packets.iterdir()} == {OLD_DIR}
    assert (folder / OLD_LETTER).read_bytes() == b"MY REVISED LETTER"
    assert (folder / OLD_LETTER_PDF).read_bytes() == b"MY LETTER EXPORT"
    assert (folder / NEW_LETTER_PDF).read_bytes() == squatter


def test_the_cover_letter_copy_is_found_even_after_the_profile_letter_is_removed(
    rdb, web, gws, env, monkeypatch, capsys
):
    _, packets = env
    posting_id = seed(rdb)
    folder = make_packet(rdb, packets, posting_id)
    (folder / OLD_LETTER).write_bytes(b"MY REVISED LETTER")
    employer(web, rdb, posting_id)
    set_sheet(gws, (posting_id, ""))
    code, _ = refetch(monkeypatch, capsys)
    assert code == 0
    assert (packets / NEW_DIR / NEW_LETTER).read_bytes() == b"MY REVISED LETTER"


def test_a_description_only_change_leaves_the_cover_letter_copy_alone(
    rdb, web, gws, env, monkeypatch, capsys
):
    profile, packets = env
    (family_dir(profile) / "cover_letter.docx").write_bytes(b"THE BASE LETTER")
    posting_id = seed(rdb)
    folder = make_packet(rdb, packets, posting_id)
    (folder / OLD_LETTER).write_bytes(b"MY REVISED LETTER")
    employer(web, rdb, posting_id, title=OLD_TITLE)
    set_sheet(gws, (posting_id, ""))
    code, _ = refetch(monkeypatch, capsys)
    assert code == 0
    assert (folder / OLD_LETTER).read_bytes() == b"MY REVISED LETTER"


def test_a_taken_cover_letter_file_name_blocks_the_rename_and_flags_the_row(
    rdb, web, gws, env, monkeypatch, capsys
):
    _, packets = env
    posting_id = seed(rdb)
    folder = make_packet(rdb, packets, posting_id)
    (folder / OLD_LETTER).write_bytes(b"MY REVISED LETTER")
    squatter = b"a different file at the new cover letter name"
    (folder / NEW_LETTER).write_bytes(squatter)
    employer(web, rdb, posting_id)
    set_sheet(gws, (posting_id, ""))
    original = (folder / OLD_COPY).read_bytes()
    code, output = refetch(monkeypatch, capsys)
    assert flagged(code, output, posting_id)
    assert {path.name for path in packets.iterdir()} == {OLD_DIR}
    assert (folder / OLD_COPY).read_bytes() == original
    assert (folder / OLD_LETTER).read_bytes() == b"MY REVISED LETTER"
    assert (folder / NEW_LETTER).read_bytes() == squatter
    assert (folder / "notes.txt").exists()


def test_a_retitle_regeneration_adds_no_second_cover_letter_copy(
    rdb, web, gws, env, monkeypatch, capsys
):
    profile, packets = env
    (family_dir(profile) / "cover_letter.docx").write_bytes(b"THE BASE LETTER")
    posting_id = seed(rdb)
    folder = make_packet(rdb, packets, posting_id)
    (folder / OLD_LETTER).write_bytes(b"MY REVISED LETTER")
    employer(web, rdb, posting_id)
    set_sheet(gws, (posting_id, ""))
    refetch(monkeypatch, capsys)
    letters = [p.name for p in (packets / NEW_DIR).iterdir() if "CoverLetter" in p.name]
    # One cover letter copy, with the PDF the regeneration renders from it.
    assert sorted(letters) == sorted([NEW_LETTER, NEW_LETTER_PDF])
    assert (packets / NEW_DIR / NEW_LETTER).read_bytes() == b"MY REVISED LETTER"


@pytest.mark.parametrize(
    "old_letter, new_letter",
    [
        (None, "cover_letter.docx"),
        (OLD_LETTER_PDF, "cover_letter.docx"),
        (None, "cover_letter.pdf"),
    ],
    ids=["old-had-none", "old-was-a-pdf-new-is-a-docx", "old-had-none-new-is-a-pdf"],
)
def test_a_retitle_after_a_role_family_change_adds_nothing_from_the_new_family(
    rdb, web, gws, env, monkeypatch, capsys, old_letter, new_letter
):
    profile, packets = env
    new_family = family_dir(profile, ROLE_FAMILIES[1])
    (new_family / new_letter).write_bytes(b"NEW FAMILY LETTER")
    document = docx.Document()
    document.add_paragraph("NEW FAMILY BASE LINE")
    document.save(new_family / "resume.docx")
    posting_id = seed(rdb, role_family=ROLE_FAMILIES[1])
    folder = make_packet(rdb, packets, posting_id)
    if old_letter:
        (folder / old_letter).write_bytes(b"OLD FAMILY LETTER")
    employer(web, rdb, posting_id)
    set_sheet(gws, (posting_id, ""))
    code, _ = refetch(monkeypatch, capsys)
    assert code == 0
    renamed = packets / NEW_DIR
    letters = {path.name for path in renamed.iterdir() if "CoverLetter" in path.name}
    assert letters == (
        {old_letter.replace("Staff", "Principal")} if old_letter else set()
    )
    for path in renamed.iterdir():
        assert b"NEW FAMILY LETTER" not in path.read_bytes()
        assert b"NEW FAMILY BASE LINE" not in path.read_bytes()
    assert REVISION in "\n".join(
        paragraph.text
        for paragraph in docx.Document(str(renamed / NEW_COPY)).paragraphs
    )


@pytest.mark.parametrize("state", ["no-role-families", "empty-resume"])
def test_refetch_fails_before_any_row_on_a_role_family_profile_error(
    rdb, web, gws, env, monkeypatch, capsys, state
):
    profile, packets = env
    if state == "no-role-families":
        shutil.rmtree(profile / "role_families")
    else:
        (family_dir(profile, ROLE_FAMILIES[1]) / "resume.docx").write_bytes(b"")
    posting_id = seed(rdb)
    make_packet(rdb, packets, posting_id)
    employer(web, rdb, posting_id)
    set_sheet(gws, (posting_id, ""))
    code, output = refetch(monkeypatch, capsys)
    assert code != 0
    assert "profile.example" in output
    assert column(rdb, posting_id, "title") == OLD_TITLE
    assert {path.name for path in packets.iterdir()} == {OLD_DIR}
    assert title_updates(gws) == []


def test_refetch_never_creates_a_packet_or_cover_letter_where_none_existed(
    rdb, web, gws, env, monkeypatch, capsys
):
    profile, packets = env
    (family_dir(profile) / "cover_letter.docx").write_bytes(b"THE BASE LETTER")
    posting_id = seed(rdb)
    employer(web, rdb, posting_id)
    set_sheet(gws, (posting_id, ""))
    code, _ = refetch(monkeypatch, capsys)
    assert code == 0
    assert not packets.exists() or not list(packets.iterdir())


def test_a_retitle_that_frees_a_shared_name_renames_the_other_postings_packet(
    rdb, web, gws, env, monkeypatch, capsys
):
    _, packets = env
    first, second = seed(rdb), seed(rdb)
    make_packet(rdb, packets, first)
    second_folder = make_packet(rdb, packets, second, directory=f"{OLD_DIR} ({second})")
    second_files = tree(second_folder)
    employer(web, rdb, first)
    set_sheet(gws, (first, ""))
    code, _ = refetch(monkeypatch, capsys, "--id", first)
    assert code == 0
    assert {path.name for path in packets.iterdir()} == {NEW_DIR, OLD_DIR}
    assert (packets / NEW_DIR / NEW_COPY).exists()
    assert tree(packets / OLD_DIR) == second_files


def test_a_retitle_frees_a_name_shared_with_a_posting_whose_company_differs_in_case(
    rdb, web, gws, env, monkeypatch, capsys
):
    _, packets = env
    first = seed(rdb, company="EliseAI, Inc.")
    second = seed(rdb, company="Eliseai")
    make_packet(rdb, packets, first, directory="EliseAI - Staff Engineer")
    second_folder = make_packet(
        rdb, packets, second, directory=f"Eliseai - Staff Engineer ({second})"
    )
    second_files = tree(second_folder)
    employer(web, rdb, first)
    set_sheet(gws, (first, ""))
    code, _ = refetch(monkeypatch, capsys, "--id", first)
    assert code == 0
    assert {path.name for path in packets.iterdir()} == {
        "EliseAI - Principal Engineer",
        "Eliseai - Staff Engineer",
    }
    assert tree(packets / "Eliseai - Staff Engineer") == second_files


def test_a_retitle_onto_a_name_differing_only_in_case_gives_that_posting_the_suffix(
    rdb, web, gws, env, monkeypatch, capsys
):
    _, packets = env
    first = seed(rdb, company="EliseAI", title=NEW_TITLE)
    second = seed(rdb, company="Eliseai")
    make_packet(rdb, packets, first, directory="EliseAI - Principal Engineer")
    second_folder = make_packet(
        rdb, packets, second, directory="Eliseai - Staff Engineer"
    )
    second_files = tree(second_folder)
    employer(web, rdb, first, title="Staff Engineer")
    set_sheet(gws, (first, ""))
    code, _ = refetch(monkeypatch, capsys, "--id", first)
    assert code == 0
    assert tree(packets / f"Eliseai - Staff Engineer ({second})") == second_files


def test_the_company_lookup_finds_every_posting_of_a_company_case_blind(rdb):
    first = seed(rdb, company="EliseAI")
    second = seed(rdb, company="eliseai, Inc.")
    seed(rdb, company="Elise")
    found = {job.id: job.shares_name for job in db.company_packet_jobs(rdb, "EliseAI")}
    assert found == {first: False, second: True}


def test_a_retitle_onto_another_postings_name_gives_that_posting_the_suffix(
    rdb, web, gws, env, monkeypatch, capsys
):
    _, packets = env
    first = seed(rdb, title=NEW_TITLE)
    second = seed(rdb)
    make_packet(rdb, packets, first, directory=NEW_DIR, copy=NEW_COPY)
    second_folder = make_packet(rdb, packets, second)
    second_files = tree(second_folder)
    employer(web, rdb, first, title=OLD_TITLE)
    set_sheet(gws, (first, ""))
    refetch(monkeypatch, capsys, "--id", first)
    suffixed = packets / f"{OLD_DIR} ({second})"
    assert tree(suffixed) == second_files


def test_no_packet_file_is_lost_when_other_postings_packets_are_reconciled(
    rdb, web, gws, env, monkeypatch, capsys
):
    _, packets = env
    first, second = seed(rdb), seed(rdb)
    make_packet(rdb, packets, first)
    make_packet(rdb, packets, second, directory=f"{OLD_DIR} ({second})")
    notes = sorted(path.read_text() for path in packets.rglob("notes.txt"))
    revised = {path.read_bytes() for path in packets.rglob("*.docx")}
    employer(web, rdb, first)
    set_sheet(gws, (first, ""))
    refetch(monkeypatch, capsys, "--id", first)
    assert sorted(path.read_text() for path in packets.rglob("notes.txt")) == notes
    assert revised <= {path.read_bytes() for path in packets.rglob("*.docx")}


def test_the_other_postings_resume_copy_keeps_its_name_and_the_user_revision(
    rdb, web, gws, env, monkeypatch, capsys
):
    _, packets = env
    first, second = seed(rdb), seed(rdb)
    make_packet(rdb, packets, first)
    second_folder = make_packet(rdb, packets, second, directory=f"{OLD_DIR} ({second})")
    revised = (second_folder / OLD_COPY).read_bytes()
    employer(web, rdb, first)
    set_sheet(gws, (first, ""))
    refetch(monkeypatch, capsys, "--id", first)
    assert (packets / OLD_DIR / OLD_COPY).read_bytes() == revised


def test_a_taken_name_leaves_the_other_postings_packet_in_place_and_flags_the_run(
    rdb, web, gws, env, monkeypatch, capsys
):
    _, packets = env
    first, second = seed(rdb), seed(rdb)
    first_folder = make_packet(rdb, packets, first)
    suffixed = f"{OLD_DIR} ({second})"
    second_folder = make_packet(rdb, packets, second, directory=suffixed)
    squatter = packets / NEW_DIR
    squatter.mkdir()
    (squatter / "theirs.txt").write_text("someone else's packet", encoding="utf-8")
    before = {path: tree(path) for path in (first_folder, second_folder, squatter)}
    employer(web, rdb, first)
    set_sheet(gws, (first, ""))
    code, _ = refetch(monkeypatch, capsys, "--id", first)
    assert code != 0
    assert {path.name for path in packets.iterdir()} == {OLD_DIR, suffixed, NEW_DIR}
    for path, files in before.items():
        assert tree(path) == files


def test_a_posting_without_a_packet_gets_none_when_another_is_retitled(
    rdb, web, gws, env, monkeypatch, capsys
):
    _, packets = env
    first = seed(rdb)
    seed(rdb)
    make_packet(rdb, packets, first)
    employer(web, rdb, first)
    set_sheet(gws, (first, ""))
    code, _ = refetch(monkeypatch, capsys, "--id", first)
    assert code == 0
    assert {path.name for path in packets.iterdir()} == {NEW_DIR}


def test_a_retitle_leaves_packets_of_other_names_and_companies_alone(
    rdb, web, gws, env, monkeypatch, capsys
):
    _, packets = env
    first = seed(rdb)
    other_title = seed(rdb, title="Data Engineer")
    other_company = seed(rdb, company="Globex Corporation")
    make_packet(rdb, packets, first)
    make_packet(
        rdb,
        packets,
        other_title,
        directory="Acme Widgets - Data Engineer",
        copy="x.docx",
    )
    make_packet(
        rdb, packets, other_company, directory="Globex - Staff Engineer", copy="y.docx"
    )
    untouched = {
        name: tree(packets / name)
        for name in ("Acme Widgets - Data Engineer", "Globex - Staff Engineer")
    }
    employer(web, rdb, first)
    set_sheet(gws, (first, ""))
    code, _ = refetch(monkeypatch, capsys, "--id", first)
    assert code == 0
    for name, files in untouched.items():
        assert tree(packets / name) == files
    assert {path.name for path in packets.iterdir()} == {NEW_DIR, *untouched}


def test_a_dry_run_renames_no_other_postings_packet(
    rdb, web, gws, env, monkeypatch, capsys
):
    _, packets = env
    first, second = seed(rdb), seed(rdb)
    make_packet(rdb, packets, first)
    make_packet(rdb, packets, second, directory=f"{OLD_DIR} ({second})")
    employer(web, rdb, first)
    set_sheet(gws, (first, ""))
    files, times = tree(packets), stamps(packets)
    code, _ = refetch(monkeypatch, capsys, "--dry-run", "--id", first)
    assert code == 0
    assert tree(packets) == files and stamps(packets) == times


def test_a_second_refetch_after_reconciling_other_packets_changes_nothing(
    rdb, web, gws, env, monkeypatch, capsys
):
    _, packets = env
    first, second = seed(rdb), seed(rdb)
    make_packet(rdb, packets, first)
    make_packet(rdb, packets, second, directory=f"{OLD_DIR} ({second})")
    employer(web, rdb, first)
    set_sheet(gws, (first, ""))
    refetch(monkeypatch, capsys, "--id", first)
    files = tree(packets)
    code, _ = refetch(monkeypatch, capsys, "--id", first)
    assert code == 0
    assert tree(packets) == files


def test_a_failed_regenerate_is_flagged_and_nothing_is_rolled_back(
    rdb, web, gws, env, agent, monkeypatch, capsys
):
    _, packets = env
    posting_id = seed(rdb)
    folder = make_packet(rdb, packets, posting_id)
    revised = (folder / OLD_COPY).read_bytes()
    agent.respond = lambda prompt: failed(result="overloaded")
    employer(web, rdb, posting_id)
    set_sheet(gws, (posting_id, ""))
    code, output = refetch(monkeypatch, capsys)
    assert flagged(code, output, posting_id)
    assert column(rdb, posting_id, "title") == NEW_TITLE
    assert {path.name for path in packets.iterdir()} == {NEW_DIR}
    assert (packets / NEW_DIR / NEW_COPY).read_bytes() == revised
    assert NEW_JD in (packets / NEW_DIR / "job_posting.md").read_text(encoding="utf-8")
    assert not (packets / NEW_DIR / REDLINE_EDITS).exists()
    assert (packets / NEW_DIR / "notes.txt").exists()


# --- dry run ------------------------------------------------------------------


@pytest.mark.parametrize("flags", [(), ("--all",)], ids=["default", "all"])
def test_a_dry_run_changes_no_row_file_or_cell_and_calls_no_model(
    rdb, web, gws, env, agent, flags, monkeypatch, capsys
):
    _, packets = env
    posting_id = seed(rdb)
    other = seed(rdb, search_agent="manual")
    make_packet(rdb, packets, posting_id)
    for target in (posting_id, other):
        employer(web, rdb, target)
    set_sheet(gws, (posting_id, ""), (other, ""))
    rows = [whole_row(rdb, target) for target in (posting_id, other)]
    files, times = tree(packets), stamps(packets)
    code, output = refetch(monkeypatch, capsys, "--dry-run", *flags)
    assert code == 0
    assert output.strip()
    assert [whole_row(rdb, target) for target in (posting_id, other)] == rows
    assert tree(packets) == files and stamps(packets) == times
    assert title_updates(gws) == []
    assert agent.calls == []


def test_a_dry_run_with_an_id_changes_nothing(
    rdb, web, gws, env, agent, monkeypatch, capsys
):
    _, packets = env
    posting_id = seed(rdb)
    make_packet(rdb, packets, posting_id)
    employer(web, rdb, posting_id)
    set_sheet(gws, (posting_id, ""))
    row, files = whole_row(rdb, posting_id), tree(packets)
    code, _ = refetch(monkeypatch, capsys, "--dry-run", "--id", posting_id)
    assert code == 0
    assert whole_row(rdb, posting_id) == row
    assert tree(packets) == files
    assert title_updates(gws) == [] and agent.calls == []


# --- the command line and the database ----------------------------------------


@pytest.mark.parametrize("value", ["0", "-3", "abc"])
def test_a_non_positive_or_non_numeric_id_is_rejected(rdb, value, monkeypatch, capsys):
    code, _ = refetch(monkeypatch, capsys, "--id", value)
    assert code != 0


def test_refetch_never_changes_decision_or_tracking_state(
    rdb, web, gws, monkeypatch, capsys
):
    posting_id = seed(rdb)
    rdb.execute(
        "UPDATE postings SET fit_feedback = 'strong', added_to_tracker = 1 WHERE id = ?",
        (posting_id,),
    )
    employer(web, rdb, posting_id)
    set_sheet(gws, (posting_id, APPLIED))
    refetch(monkeypatch, capsys, "--all")
    assert column(rdb, posting_id, "decision") == "Apply"
    assert column(rdb, posting_id, "decided_at") == LONG_AGO
    assert column(rdb, posting_id, "fit_feedback") == "strong"
    assert column(rdb, posting_id, "added_to_tracker") == 1
    assert column(rdb, posting_id, "closed_at") is None


# --- placeholders (issue #130; PRD 04 "Reconciliation") -----------------------


def save_with_tokens(path: Path, text: str) -> None:
    document = docx.Document()
    document.add_paragraph(text)
    document.save(path)


def retitle_with_profile_files(rdb, web, gws, env, monkeypatch, capsys, prepare):
    profile, packets = env
    prepare(profile)
    posting_id = seed(rdb)
    folder = make_packet(rdb, packets, posting_id)
    revised = (folder / OLD_COPY).read_bytes()
    employer(web, rdb, posting_id)
    set_sheet(gws, (posting_id, ""))
    code, output = refetch(monkeypatch, capsys)
    renamed = packets / NEW_DIR
    assert (renamed / NEW_COPY).read_bytes() == revised
    assert not (folder / OLD_COPY).exists()
    return code, output


@pytest.mark.parametrize("name", ["resume.docx", "cover_letter.docx"])
def test_a_retitle_flags_the_row_when_the_profile_holds_the_title_placeholder(
    rdb, web, gws, env, monkeypatch, capsys, name
):
    code, output = retitle_with_profile_files(
        rdb,
        web,
        gws,
        env,
        monkeypatch,
        capsys,
        lambda profile: save_with_tokens(family_dir(profile) / name, "Role: [TITLE]"),
    )
    assert code != 0
    assert "by hand" in output


@pytest.mark.parametrize(
    "prepare",
    [
        lambda profile: None,
        lambda profile: save_with_tokens(
            family_dir(profile) / "resume.docx", "[COMPANY] on [DATE], [Title]"
        ),
        lambda profile: (family_dir(profile) / "cover_letter.pdf").write_bytes(
            b"Role: [TITLE]"
        ),
    ],
    ids=["no-tokens", "other-tokens-only", "pdf-cover-letter"],
)
def test_a_retitle_does_not_flag_the_row_without_a_title_placeholder_in_a_docx(
    rdb, web, gws, env, monkeypatch, capsys, prepare
):
    code, output = retitle_with_profile_files(
        rdb, web, gws, env, monkeypatch, capsys, prepare
    )
    assert code == 0
    assert "by hand" not in output


def test_a_placeholder_in_another_role_familys_files_does_not_flag_the_row(
    rdb, web, gws, env, monkeypatch, capsys
):
    profile, packets = env
    other = family_dir(profile, ROLE_FAMILIES[1])
    save_with_tokens(other / "resume.docx", "Role: [TITLE]")
    save_with_tokens(other / "cover_letter.docx", "Role: [TITLE]")
    posting_id = seed(rdb, role_family=ROLE_FAMILY)
    make_packet(rdb, packets, posting_id)
    employer(web, rdb, posting_id)
    set_sheet(gws, (posting_id, ""))
    code, output = refetch(monkeypatch, capsys)
    assert code == 0
    assert "by hand" not in output


def test_the_placeholder_check_reads_the_postings_own_role_family(
    rdb, web, gws, env, monkeypatch, capsys
):
    profile, packets = env
    own = ROLE_FAMILIES[1]
    save_with_tokens(family_dir(profile, own) / "resume.docx", "Role: [TITLE]")
    posting_id = seed(rdb, role_family=own)
    make_packet(rdb, packets, posting_id)
    employer(web, rdb, posting_id)
    set_sheet(gws, (posting_id, ""), tab=own)
    code, output = refetch(monkeypatch, capsys)
    assert code != 0
    assert "by hand" in output


def test_a_description_only_change_does_not_flag_a_title_placeholder(
    rdb, web, gws, env, monkeypatch, capsys
):
    profile, packets = env
    save_with_tokens(family_dir(profile) / "resume.docx", "Role: [TITLE]")
    posting_id = seed(rdb)
    make_packet(rdb, packets, posting_id)
    employer(web, rdb, posting_id, title=OLD_TITLE)
    set_sheet(gws, (posting_id, ""))
    code, output = refetch(monkeypatch, capsys)
    assert code == 0
    assert "by hand" not in output


def test_a_retitle_never_refills_the_renamed_copy_or_changes_the_profile(
    rdb, web, gws, env, monkeypatch, capsys
):
    profile, packets = env
    save_with_tokens(family_dir(profile) / "resume.docx", "Role: [TITLE] at [COMPANY]")
    base = (family_dir(profile) / "resume.docx").read_bytes()
    posting_id = seed(rdb)
    folder = make_packet(rdb, packets, posting_id)
    edit_copy(folder / OLD_COPY, "Role: [TITLE] typed by me")
    revised = (folder / OLD_COPY).read_bytes()
    employer(web, rdb, posting_id)
    set_sheet(gws, (posting_id, ""))
    refetch(monkeypatch, capsys)
    assert (packets / NEW_DIR / NEW_COPY).read_bytes() == revised
    assert (family_dir(profile) / "resume.docx").read_bytes() == base


def test_a_posting_kept_out_of_refinement_is_refetched_like_any_other(
    rdb, web, monkeypatch, capsys
):
    ordinary = seed(rdb)
    excluded = seed(rdb)
    rdb.execute("UPDATE postings SET in_refinement = 0 WHERE id = ?", (excluded,))
    for posting_id in (ordinary, excluded):
        employer(web, rdb, posting_id)
    code, _ = refetch(monkeypatch, capsys)
    assert code == 0
    for posting_id in (ordinary, excluded):
        assert column(rdb, posting_id, "title") == NEW_TITLE
        assert NEW_JD in column(rdb, posting_id, "jd_markdown")
        assert column(rdb, posting_id, "location") == NEW_LOCATION
    assert column(rdb, excluded, "in_refinement") == 0
    assert column(rdb, ordinary, "in_refinement") == 1
