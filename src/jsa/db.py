"""The one database module (PRD 02): every connection and every SQL statement lives here."""

import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from typing import NamedTuple

import turso_serverless

from jsa.config import database_auth_token, database_url
from jsa.naming import normalize_company, title_slug
from jsa.urls import canonicalize_url

type Connection = sqlite3.Connection | turso_serverless.Connection

# The one timestamp format: UTC ISO-8601 with milliseconds. SQLite compares
# timestamps as text, so every stored one must come from here (PRD 02).
NOW = "strftime('%Y-%m-%dT%H:%M:%fZ', 'now')"


def format_timestamp(moment: datetime) -> str:
    """A moment in the stored format, matching `NOW`."""
    return (
        moment.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    )


# 'gemini' stays in the CHECK constraints for historical rows (PRD 02).
SEARCH_AGENTS = ("claude", "perplexity", "gemini")
POSTING_SOURCES = (*SEARCH_AGENTS, "manual")
DECISIONS = ("Apply", "Skip")
VERIFICATIONS = (
    "verified",
    "verified_no_date",
    "reachable",
    "reachable_no_date",
    "aggregator",
    "unsupported",
    "unverifiable",
    "not_on_index",
    "page_closed",
    "out_of_window",
)
ATS_DATE_KINDS = ("updated", "created", "published")
SEARCH_TRIGGERS = ("scheduled", "hand", "smoke")
SEARCH_OUTCOMES = ("ok", "failed")


def _text_in(column: str, values: tuple[str, ...], *, not_null: bool = False) -> str:
    allowed = ", ".join(repr(v) for v in values)
    null = " NOT NULL" if not_null else ""
    return f"{column} TEXT{null} CHECK ({column} IN ({allowed}))"


# Each table's columns are defined once; the CREATE is built from this (PRD 02).
TABLES: dict[str, tuple[str, ...]] = {
    "postings": (
        "id INTEGER PRIMARY KEY",
        "company TEXT",
        "title TEXT",
        "url TEXT",
        "date_posted TEXT",
        "canonical_url TEXT NOT NULL UNIQUE",
        "normalized_company TEXT",
        "title_slug TEXT",
        "jd_markdown TEXT",
        "location TEXT",
        _text_in("search_agent", POSTING_SOURCES),
        f"first_seen_at TEXT NOT NULL DEFAULT ({NOW})",
        _text_in("decision", DECISIONS),
        "fit_feedback TEXT",
        "decided_at TEXT",
        "added_to_tracker INTEGER NOT NULL DEFAULT 0",
        "closed_at TEXT",
        "in_refinement INTEGER NOT NULL DEFAULT 1",
        "role_family TEXT",
    ),
    "search_findings": (
        "run_date TEXT NOT NULL",
        "search_family TEXT",
        _text_in("agent", SEARCH_AGENTS, not_null=True),
        "canonical_url TEXT NOT NULL",
        "window_hours INTEGER",
        "rank INTEGER",
        "found_at TEXT",
        _text_in("decision", DECISIONS),
        _text_in("verification", VERIFICATIONS, not_null=True),
        "ats_date TEXT",
        _text_in("ats_date_kind", ATS_DATE_KINDS),
        "model TEXT",
        "effort TEXT",
        "PRIMARY KEY (run_date, search_family, agent, canonical_url)",
    ),
    "search_runs": (
        "id INTEGER PRIMARY KEY AUTOINCREMENT",
        "run_date TEXT",
        _text_in("trigger", SEARCH_TRIGGERS),
        "search_family TEXT",
        "agent TEXT",
        "window_hours INTEGER",
        "mode TEXT",
        "model TEXT",
        "effort TEXT",
        "started_at TEXT",
        "finished_at TEXT",
        _text_in("outcome", SEARCH_OUTCOMES),
        "error TEXT",
        "summary TEXT",
        "warnings TEXT",
    ),
    "cron_runs": (
        "run_date TEXT PRIMARY KEY",
        f"claimed_at TEXT NOT NULL DEFAULT ({NOW})",
    ),
    "prompt_refinement_runs": (
        "id INTEGER PRIMARY KEY AUTOINCREMENT",
        f"run_at TEXT NOT NULL DEFAULT ({NOW})",
        "cutoff TEXT",
        "considered INTEGER",
        "changed INTEGER",
    ),
}


def _add_column(table: str, name: str) -> Callable[[Connection], None]:
    """A migration adding a column to a table that predates it; its definition is the one in `TABLES`."""

    def migrate(conn: Connection) -> None:
        existing = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM pragma_table_info(?)", (table,)
            ).fetchall()
        }
        # No columns means no table yet: the create below makes it complete.
        if existing and name not in existing:
            definition = next(c for c in TABLES[table] if c.split()[0] == name)
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {definition}")

    return migrate


FINDINGS = "search_findings"
_FINDINGS_NEW = f"{FINDINGS}_new"
_FINDINGS_OLD = f"{FINDINGS}_old"


def _rebuild_search_findings(conn: Connection) -> None:
    """Give `search_findings` the primary key that includes `search_family` (PRD 02).

    SQLite can't alter a primary key, so the table is rebuilt: create, copy by name, rename
    twice, drop. Each statement is its own round-trip over HTTP, so every step leaves the rows in
    a named table and a half-done swap is finished on the next open. Applied, it costs one read.
    """
    tables = dict(
        conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE name IN (?, ?, ?)",
            (FINDINGS, _FINDINGS_NEW, _FINDINGS_OLD),
        ).fetchall()
    )
    current = tables.get(FINDINGS)
    if current is None and _FINDINGS_NEW in tables:
        # Died between the two renames: the copy is complete, it only needs its name.
        conn.execute(f"ALTER TABLE {_FINDINGS_NEW} RENAME TO {FINDINGS}")
    elif current is not None and "search_family" not in current:
        carried = ", ".join(
            name
            for column in TABLES[FINDINGS]
            if (name := column.split()[0]) not in ("PRIMARY", "search_family")
        )
        # A copy left by an earlier try is discarded: its NULL families would not dedupe on a re-copy.
        conn.execute(f"DROP TABLE IF EXISTS {_FINDINGS_NEW}")
        conn.execute(f"CREATE TABLE {_FINDINGS_NEW} ({', '.join(TABLES[FINDINGS])})")
        conn.execute(
            f"INSERT INTO {_FINDINGS_NEW} ({carried}) SELECT {carried} FROM {FINDINGS}"
        )
        conn.execute(f"DROP TABLE IF EXISTS {_FINDINGS_OLD}")
        conn.execute(f"ALTER TABLE {FINDINGS} RENAME TO {_FINDINGS_OLD}")
        conn.execute(f"ALTER TABLE {_FINDINGS_NEW} RENAME TO {FINDINGS}")
    elif current is None or _FINDINGS_OLD not in tables:
        return
    conn.execute(f"DROP TABLE IF EXISTS {_FINDINGS_OLD}")


# Schema changes ship as migrations that run before the creates (PRD 02):
# a rebuild parks data under another name, and a create run first would fill
# that gap with an empty table.
MIGRATIONS: tuple[Callable[[Connection], None], ...] = (
    _add_column("postings", "in_refinement"),
    _add_column("postings", "role_family"),
    _add_column("search_runs", "search_family"),
    _rebuild_search_findings,
)


def ensure_schema(conn: Connection) -> None:
    for migrate in MIGRATIONS:
        migrate(conn)
    for table, columns in TABLES.items():
        conn.execute(f"CREATE TABLE IF NOT EXISTS {table} ({', '.join(columns)})")


def connect() -> Connection:
    url = database_url()
    conn: Connection
    if url.startswith("file:"):
        # XC-8: autocommit, or every write is silently rolled back on close.
        conn = sqlite3.connect(url, uri=True, autocommit=True)
    else:
        # XC-8: isolation_level=None is the only real autocommit here; the
        # client's `autocommit` attribute is a silent no-op.
        conn = turso_serverless.connect(
            url, auth_token=database_auth_token(), isolation_level=None
        )
    ensure_schema(conn)
    return conn


def insert_posting(
    conn: Connection,
    *,
    company: str,
    title: str,
    url: str,
    search_agent: str,
    date_posted: str | None = None,
    in_refinement: bool = True,
    role_family: str | None = None,
) -> int | None:
    """Return the new posting's id, or None when its canonical URL is already stored.

    Only a manual add chooses `in_refinement` and `role_family`; a searched row takes the defaults (PRD 02).
    """
    manual = search_agent == "manual"
    # A manual add is decided in the INSERT itself so the row is never visible as undecided.
    decision, decided_at = ("'Apply'", NOW) if manual else ("NULL", "NULL")
    rows = conn.execute(
        f"""
        INSERT INTO postings (
            company, title, url, date_posted, canonical_url,
            normalized_company, title_slug, search_agent, in_refinement, role_family,
            decision, decided_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, {decision}, {decided_at})
        ON CONFLICT(canonical_url) DO NOTHING
        RETURNING id
        """,
        (
            company,
            title,
            url,
            date_posted,
            canonicalize_url(url),
            normalize_company(company),
            title_slug(title),
            search_agent,
            int(in_refinement),
            role_family,
        ),
    ).fetchall()
    return rows[0][0] if rows else None


def capture_jd(
    conn: Connection,
    posting_id: int,
    *,
    jd_markdown: str | None,
    location: str | None,
    title: str | None = None,
) -> None:
    """Store the JD (NULL when only the location is known); a non-empty title also replaces the title and its slug."""
    if title:
        conn.execute(
            "UPDATE postings SET jd_markdown = ?, location = ?, title = ?, title_slug = ? WHERE id = ?",
            (jd_markdown, location, title, title_slug(title), posting_id),
        )
    else:
        conn.execute(
            "UPDATE postings SET jd_markdown = ?, location = ? WHERE id = ?",
            (jd_markdown, location, posting_id),
        )


def supply_jd(conn: Connection, posting_id: int, jd_markdown: str) -> None:
    """Store a caller-supplied JD on a posting that has none; a stored JD is never replaced."""
    conn.execute(
        "UPDATE postings SET jd_markdown = ? WHERE id = ? AND jd_markdown IS NULL",
        (jd_markdown, posting_id),
    )


def has_jd(conn: Connection, posting_id: int) -> bool:
    rows = conn.execute(
        "SELECT jd_markdown IS NOT NULL FROM postings WHERE id = ?", (posting_id,)
    ).fetchall()
    return bool(rows and rows[0][0])


def record_finding(
    conn: Connection,
    *,
    run_date: str,
    search_family: str,
    agent: str,
    canonical_url: str,
    window_hours: int,
    rank: int,
    verification: str,
    ats_date: str | None,
    ats_date_kind: str | None,
    model: str | None,
    effort: str | None,
) -> None:
    """Log one emitted posting before any insert; a repeat of the same day's find is a no-op (PRD 02)."""
    conn.execute(
        f"""
        INSERT INTO search_findings (
            run_date, search_family, agent, canonical_url, window_hours, rank, found_at,
            decision, verification, ats_date, ats_date_kind, model, effort
        ) VALUES (
            ?, ?, ?, ?, ?, ?, {NOW},
            (SELECT decision FROM postings WHERE canonical_url = ?),
            ?, ?, ?, ?, ?
        )
        ON CONFLICT(run_date, search_family, agent, canonical_url) DO NOTHING
        """,
        (
            run_date,
            search_family,
            agent,
            canonical_url,
            window_hours,
            rank,
            canonical_url,
            verification,
            ats_date,
            ats_date_kind,
            model,
            effort,
        ),
    )


def open_search_run(
    conn: Connection,
    *,
    trigger: str,
    run_date: str,
    search_family: str,
    agent: str,
    window_hours: int,
    mode: str,
) -> int:
    """Open a run's row before its runner starts; a row never closed means the process died (PRD 02)."""
    rows = conn.execute(
        f"""
        INSERT INTO search_runs (run_date, trigger, search_family, agent, window_hours, mode, started_at)
        VALUES (?, ?, ?, ?, ?, ?, {NOW})
        RETURNING id
        """,
        (run_date, trigger, search_family, agent, window_hours, mode),
    ).fetchall()
    return rows[0][0]


def close_search_run(
    conn: Connection,
    run_id: int,
    *,
    outcome: str,
    error: str | None,
    summary: str | None,
    warnings: str | None,
    model: str | None,
    effort: str | None,
) -> None:
    """The run row's one closing update; the model and effort a runner reports are known only now."""
    conn.execute(
        f"""
        UPDATE search_runs
        SET finished_at = {NOW}, outcome = ?, error = ?, summary = ?, warnings = ?,
            model = COALESCE(?, model), effort = COALESCE(?, effort)
        WHERE id = ?
        """,
        (outcome, error, summary, warnings, model, effort, run_id),
    )


def claim_cron_day(conn: Connection, run_date: str) -> bool:
    """True when this call won the day; every later claim of it is False (PRD 02)."""
    rows = conn.execute(
        "INSERT INTO cron_runs (run_date) VALUES (?) ON CONFLICT(run_date) DO NOTHING RETURNING run_date",
        (run_date,),
    ).fetchall()
    return bool(rows)


def cron_run_dates(conn: Connection) -> set[str]:
    """Every day the cron claimed, as profile-timezone dates."""
    return {row[0] for row in conn.execute("SELECT run_date FROM cron_runs").fetchall()}


def health_search_runs(conn: Connection, since: datetime) -> list[tuple]:
    """The runs review's health line reads, oldest first.

    Runs started since `since`, every run with no outcome, and the latest run of each search family
    and agent pair: (id, run_date, trigger, search_family, agent, started_at, outcome, error,
    summary, warnings).
    """
    return conn.execute(
        """
        SELECT id, run_date, trigger, search_family, agent, started_at, outcome, error, summary, warnings
        FROM search_runs
        WHERE started_at >= ? OR outcome IS NULL OR id IN (
            SELECT id FROM (
                SELECT id, ROW_NUMBER() OVER (
                    PARTITION BY search_family, agent ORDER BY started_at DESC, id DESC
                ) AS n FROM search_runs
            ) WHERE n = 1
        )
        ORDER BY started_at, id
        """,
        (format_timestamp(since),),
    ).fetchall()


REVISE_COLUMNS = (
    "id, company, title, location, url, decision, fit_feedback, role_family"
)


def find_posting(
    conn: Connection, url: str
) -> tuple[int, str | None, bool, str | None] | None:
    """A UX-only read: the posting's (id, decision, in_refinement, role_family) for this URL's canonical form."""
    rows = conn.execute(
        "SELECT id, decision, in_refinement, role_family FROM postings WHERE canonical_url = ?",
        (canonicalize_url(url),),
    ).fetchall()
    return (rows[0][0], rows[0][1], bool(rows[0][2]), rows[0][3]) if rows else None


def review_backlog(conn: Connection) -> list[tuple]:
    """Undecided, unclosed postings, oldest first: (id, company, title, location, url)."""
    return conn.execute(
        """
        SELECT id, company, title, location, url FROM postings
        WHERE decision IS NULL AND closed_at IS NULL
        ORDER BY first_seen_at, id
        """
    ).fetchall()


def posting_by_id(conn: Connection, posting_id: int) -> tuple | None:
    """(id, company, title, location, url, decision, fit_feedback, role_family), or None for an unknown id."""
    rows = conn.execute(
        f"SELECT {REVISE_COLUMNS} FROM postings WHERE id = ?", (posting_id,)
    ).fetchall()
    return rows[0] if rows else None


def last_decided_posting(conn: Connection) -> tuple | None:
    """The decided posting with the newest decided_at, ties to the highest id; same columns."""
    rows = conn.execute(
        f"""
        SELECT {REVISE_COLUMNS} FROM postings WHERE decision IS NOT NULL
        ORDER BY decided_at DESC, id DESC LIMIT 1
        """
    ).fetchall()
    return rows[0] if rows else None


def mark_closed(conn: Connection, posting_id: int) -> None:
    """Record that a re-check found the posting closed; the decision is never touched (PRD 02)."""
    conn.execute(
        f"UPDATE postings SET closed_at = {NOW} WHERE id = ? AND closed_at IS NULL",
        (posting_id,),
    )


def _write_decision(
    conn: Connection, url: str, decision: str, feedback_assignment: str, params: tuple
) -> None:
    canonical = canonicalize_url(url)
    # The two writes are not atomic over HTTP. Telemetry goes first so a retry
    # still sees the old decision and repeats both.
    conn.execute(
        "UPDATE search_findings SET decision = ? WHERE canonical_url = ?",
        (decision, canonical),
    )
    conn.execute(
        f"UPDATE postings SET decision = ?, {feedback_assignment}decided_at = {NOW} WHERE canonical_url = ?",
        (decision, *params, canonical),
    )


def set_decision(conn: Connection, url: str, decision: str) -> None:
    """Change a posting's decision, keeping its feedback; a Skip clears the role family; telemetry follows (PRD 02)."""
    _write_decision(
        conn,
        url,
        decision,
        "role_family = CASE WHEN ? = 'Apply' THEN role_family END, ",
        (decision,),
    )


def record_decision(
    conn: Connection,
    url: str,
    decision: str,
    feedback: str | None,
    role_family: str | None = None,
) -> None:
    """Store a decision with its feedback and, for an Apply, its role family together; telemetry follows (PRD 02)."""
    _write_decision(
        conn,
        url,
        decision,
        "fit_feedback = ?, role_family = ?, ",
        (feedback, role_family if decision == "Apply" else None),
    )


def set_in_refinement(conn: Connection, posting_id: int, in_refinement: bool) -> None:
    """Set whether refine learns from a posting; a change refreshes `decided_at`, the current value is a no-op (PRD 02)."""
    conn.execute(
        f"UPDATE postings SET in_refinement = ?, decided_at = {NOW} WHERE id = ? AND in_refinement != ?",
        (int(in_refinement), posting_id, int(in_refinement)),
    )


def set_role_family(conn: Connection, posting_id: int, role_family: str | None) -> None:
    """Set an Apply row's role family without refreshing `decided_at`; the current value is a no-op (PRD 02)."""
    conn.execute(
        "UPDATE postings SET role_family = ? WHERE id = ? AND decision = 'Apply' AND role_family IS NOT ?",
        (role_family, posting_id, role_family),
    )


def clear_decision(conn: Connection, url: str) -> None:
    """Un-decide a posting. Telemetry keeps the last real decision (PRD 02)."""
    conn.execute(
        "UPDATE postings SET decision = NULL, fit_feedback = NULL, decided_at = NULL, role_family = NULL WHERE canonical_url = ?",
        (canonicalize_url(url),),
    )


class PacketJob(NamedTuple):
    id: int
    company: str
    normalized_company: str
    title: str
    title_slug: str
    url: str
    jd_markdown: str | None
    # Set on every posting but the lowest id of its folder name, compared without regard to case (PRD 04),
    # so the folder is never shared.
    shares_name: bool
    # The role family whose base resume the packet starts from (PRD 04); None until the user assigns one.
    role_family: str | None


_PACKET_JOB_COLUMNS = """
    p.id, p.company, p.normalized_company, p.title, p.title_slug, p.url, p.jd_markdown,
    EXISTS (
        SELECT 1 FROM postings other
        WHERE LOWER(other.normalized_company) = LOWER(p.normalized_company)
            AND LOWER(other.title_slug) = LOWER(p.title_slug) AND other.id < p.id
    ),
    p.role_family
"""


def packet_queue(conn: Connection, posting_id: int | None = None) -> list[PacketJob]:
    """Apply postings needing a packet, lowest id first (PRD 02).

    A posting id waives the tracker and closed conditions, never Apply.
    """
    scope, params = (
        ("p.id = ?", (posting_id,))
        if posting_id is not None
        else ("p.added_to_tracker = 0 AND p.closed_at IS NULL", ())
    )
    rows = conn.execute(
        f"""
        SELECT {_PACKET_JOB_COLUMNS}
        FROM postings p
        WHERE p.decision = 'Apply' AND {scope}
        ORDER BY p.id
        """,
        params,
    ).fetchall()
    return [PacketJob(*row) for row in rows]


def company_packet_jobs(conn: Connection, normalized_company: str) -> list[PacketJob]:
    """Every posting of one company: the ones whose packet names a retitle can change."""
    rows = conn.execute(
        f"SELECT {_PACKET_JOB_COLUMNS} FROM postings p WHERE LOWER(p.normalized_company) = LOWER(?)",
        (normalized_company,),
    ).fetchall()
    return [PacketJob(*row) for row in rows]


class RefetchTarget(NamedTuple):
    job: PacketJob
    location: str | None
    search_agent: str


def refetch_targets(
    conn: Connection, *, posting_id: int | None = None, every_row: bool = False
) -> list[RefetchTarget]:
    """The postings refetch reconciles, lowest id first: Apply rows, every row, or one row by id (PRD 02)."""
    scope, params = (
        ("p.id = ?", (posting_id,))
        if posting_id is not None
        else ("1", ())
        if every_row
        else ("p.decision = 'Apply'", ())
    )
    rows = conn.execute(
        f"""
        SELECT {_PACKET_JOB_COLUMNS}, p.location, p.search_agent
        FROM postings p
        WHERE {scope}
        ORDER BY p.id
        """,
        params,
    ).fetchall()
    return [RefetchTarget(PacketJob(*row[:9]), row[9], row[10]) for row in rows]


class TrackerEntry(NamedTuple):
    id: int
    normalized_company: str
    title: str
    url: str
    date_posted: str | None
    # The tracker tab the row is appended to is named for it (PRD 04).
    role_family: str | None


def tracker_queue(
    conn: Connection, posting_id: int | None = None
) -> list[TrackerEntry]:
    """Apply postings not yet tracked, lowest id first (PRD 02).

    A posting id waives the closed condition, never Apply or added_to_tracker, so a posting is never appended twice.
    """
    scope, params = (
        ("p.id = ? AND p.added_to_tracker = 0", (posting_id,))
        if posting_id is not None
        else ("p.added_to_tracker = 0 AND p.closed_at IS NULL", ())
    )
    rows = conn.execute(
        f"""
        SELECT p.id, p.normalized_company, p.title, p.url, p.date_posted, p.role_family
        FROM postings p
        WHERE p.decision = 'Apply' AND {scope}
        ORDER BY p.id
        """,
        params,
    ).fetchall()
    return [TrackerEntry(*row) for row in rows]


def mark_tracked(conn: Connection, posting_id: int) -> None:
    conn.execute("UPDATE postings SET added_to_tracker = 1 WHERE id = ?", (posting_id,))


class DecidedPosting(NamedTuple):
    id: int
    company: str | None
    title: str | None
    decision: str
    fit_feedback: str | None
    search_agent: str | None
    url: str | None
    location: str | None
    date_posted: str | None
    jd_markdown: str | None
    decided_at: str
    # The search families whose findings name the posting; None stands for a finding recorded
    # before search families existed. Empty for a hand-added posting no search found.
    found_by: tuple[str | None, ...]


def refinement_cutoff(conn: Connection) -> str | None:
    """The newest cutoff among recorded refine runs; None before the first (PRD 02)."""
    return conn.execute("SELECT MAX(cutoff) FROM prompt_refinement_runs").fetchone()[0]


def decided_postings(conn: Connection) -> list[DecidedPosting]:
    """Every decided posting in refinement in full, oldest decision first (PRD 02, Refinement scope)."""
    rows = conn.execute(
        """
        SELECT p.id, p.company, p.title, p.decision, p.fit_feedback, p.search_agent, p.url,
            p.location, p.date_posted, p.jd_markdown, p.decided_at,
            f.canonical_url IS NOT NULL, f.search_family
        FROM postings p
        LEFT JOIN (SELECT DISTINCT canonical_url, search_family FROM search_findings) f
            ON f.canonical_url = p.canonical_url
        WHERE p.decision IS NOT NULL AND p.in_refinement = 1
        ORDER BY p.decided_at, p.id, f.search_family
        """
    ).fetchall()
    postings: dict[int, tuple[tuple, list[str | None]]] = {}
    for *posting, found, family in rows:
        _, found_by = postings.setdefault(posting[0], (tuple(posting), []))
        if found:
            found_by.append(family)
    return [
        DecidedPosting(*posting, tuple(found_by))
        for posting, found_by in postings.values()
    ]


def excluded_decided_count(conn: Connection, cutoff: str | None) -> int:
    """Decided postings left out of refinement that were decided after the cutoff (all of them when None)."""
    return conn.execute(
        """
        SELECT COUNT(*) FROM postings
        WHERE decision IS NOT NULL AND in_refinement = 0
            AND (? IS NULL OR decided_at > ?)
        """,
        (cutoff, cutoff),
    ).fetchone()[0]


def record_refinement_run(
    conn: Connection, cutoff: str, considered: int, changed: int
) -> None:
    conn.execute(
        "INSERT INTO prompt_refinement_runs (cutoff, considered, changed) VALUES (?, ?, ?)",
        (cutoff, considered, changed),
    )
