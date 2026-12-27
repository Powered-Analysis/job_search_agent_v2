# Data & Storage
#### tl;dr

One hosted libSQL (Turso) database is the single source of truth for job-posting *data* — search output, the canonical-URL idempotency key, the full job description, and the user's fit feedback — shared by the headless cloud cron and every local session. This spec owns the schema, the idempotent insert, the connection/transaction contract, the query surface every other step reads and writes through, the append-only search-telemetry table, the search run log, the cron's daily claim table, the learning-loop run-tracking table, and schema creation and change. It deliberately stores **no application state** (that lives in the Google Sheet tracker, PRD 04).

------
#### Goals

##### Business Goals
- **One copy, no divergence (`XC-2`):** cloud cron and local sessions connect to the *same* database, so posting data can never fork between two stores.
- **Safe re-runs:** a single-mechanism idempotency guard (`UNIQUE(canonical_url)` + `INSERT … ON CONFLICT DO NOTHING RETURNING id`) makes every re-encounter a no-op and lets callers distinguish genuinely-new rows (`XC-3`).
- **Durable writes:** every statement autocommits, so a single review decision or pipeline insert persists immediately — closing a silent-data-loss trap in the Turso client (`XC-8`).
- **Schema evolves without data loss:** additive columns and CHECK-constraint changes apply automatically on open via an ordered, self-healing rebuild that never leaves the data absent from a table named `postings`.
- **Telemetry outlives the rows it describes:** search findings and learning-loop run records survive deletion/reset of the `postings` rows they reference.

##### User Goals
- As the job seeker, my fit feedback and every captured JD are stored reliably and are never silently dropped.
- As the job seeker, the same posting never appears twice no matter how often searches overlap.

##### Non-Goals
- **Application state** (Date Applied, Status) — never stored here; owned by the Google Sheet tracker's user columns (PRD 04). Authority never flows Sheet→DB (`XC-4`).
- **URL canonicalization and filesystem-safe naming logic** — produced by PRD 01; this spec only stores the results and enforces the `UNIQUE` constraint.
- **What the columns *mean* downstream** (review, packet naming, tracker rows, refinement scope) — owned by PRDs 03/04/05; this spec owns the columns and the queries, and references those consumers.
- **A second dedup subsystem or embeddings** (`XC-3`).

-----
#### User Stories

**Job seeker**
- As the job seeker, I want my Apply/Skip decision and note to be committed the instant I make it, so that an interrupted review session loses nothing.

**Developer**
- As the developer, I want the DB layer to be transport-agnostic (hosted Turso over HTTP, or a local `file:` SQLite for throwaway dev), so that I can run against a local replica by changing one env var.
- As the developer, I want a schema change to apply automatically on the next open (no separate migrate step to forget), and to be self-healing if a connection drops mid-migration.
- As the developer, I want the live schema and the migration target held in one place, so they cannot drift apart.

**Operator**
- As the operator, I want a row to be individually deletable over the HTTP transport (e.g. to roll back a learning-loop run), which requires every table to have a stable primary key.

-----
#### Functional Requirements

**Connection & transaction contract (Priority: P0)**
- **Transport-agnostic:** a `file:` URL opens a local SQLite file via stdlib `sqlite3` (throwaway dev only); any other URL connects to hosted Turso via `turso_serverless` (DB-API 2.0 over Hrana/HTTP — the managed platform serves HTTP, not WebSockets, so `libsql-client`/native libsql are not used). The rest of the module treats both identically.
- **Autocommit via `isolation_level = None` (P0, `XC-8`):** `turso_serverless` mirrors stdlib sqlite3's *legacy* transaction model; only `isolation_level = None` actually enables autocommit. The DB-API `autocommit` attribute it also exposes is stored but never consulted — a silent no-op — so without this every DML opens an implicit `BEGIN DEFERRED` that `close()` rolls back, silently dropping the write. Both the pipeline insert and the review loop depend on this.

**The `postings` table (Priority: P0)**
- **Single table** holding: `id`; `company`, `title`, `url`, `date_posted`; `canonical_url` (`NOT NULL UNIQUE` — the idempotency key); `normalized_company`, `title_slug`; `jd_markdown`, `location`; `search_agent` (`CHECK IN ('claude','perplexity','gemini','manual')`); `first_seen_at`; `decision` (`CHECK IN ('Apply','Skip')`, nullable until reviewed); `fit_feedback`; `decided_at`; `added_to_tracker` (default 0); `closed_at` (NULL unless a re-check found the posting closed, PRD 01); `in_refinement` (`NOT NULL DEFAULT 1`; 0 when the user excluded the posting from search refinement, PRD 03 and PRD 05); `role_family` (the name of the role family whose base resume the posting's packet starts from, PRD 03 and PRD 04; NULL unless `decision = 'Apply'`, and NULL on an Apply the user marked as fitting no role family).
  - *Stored vs displayed:* `decision` stores the exact strings `Apply`/`Skip` — these double as display labels; downstream logic keys off the stored value. `search_agent` stores the wire value `claude`/`perplexity`/`manual` (plus `'gemini'` retained in the `CHECK` constraint for historical rows; Gemini is no longer an active search provider, PRD 01).
- **No application state:** the table deliberately omits Date Applied / Status; those are the Sheet's user columns (`XC-4`).
- **Single-source column list:** each table's columns are defined once, and both the `CREATE` and the migration rebuild use that definition, so the live schema and the migration target cannot drift.
- **Timestamps and dates:** every stored timestamp (`first_seen_at`, `decided_at`, `closed_at`, `found_at`, `ats_date`, `started_at`, `finished_at`, `claimed_at`, `run_at`, `cutoff`) is UTC ISO-8601 in one fixed format, because SQLite compares them as text and the refinement scope (PRD 05) depends on those comparisons. `run_date` is a date in the profile's `timezone`; `date_posted` is an ISO date.

**Idempotent insert & JD capture (Priority: P0)**
- **The insert** uses `INSERT … ON CONFLICT(canonical_url) DO NOTHING RETURNING id`: it reports the new id, or `None` if the row already existed — the signal the pipeline uses to fetch a JD only for genuinely-new rows. A `manual` add sets `decision = 'Apply'` *in the INSERT itself* (with `decided_at` set in the same statement), so the row is never briefly visible as undecided, and sets `in_refinement` and `role_family` in the same INSERT; searched rows leave `decision`/`decided_at` NULL and `in_refinement` at its default.
- **JD capture** stores `jd_markdown` + `location`; when a non-empty ATS-canonical `title` is provided it also overwrites `title` and re-derives `title_slug` (PRD 01's slug rule) so packet naming carries the canonical title. A `None`/empty title leaves title and slug untouched — the rule that keeps a failed refetch from blanking a good capture (PRD 04).

**Query surface (Priority: P0)** — one database module owns every connection and every SQL statement; these are the reads and writes other steps rely on:
- **Review backlog:** `decision IS NULL AND closed_at IS NULL`, oldest first (Step 3, PRD 03).
- **Mark closed:** set `closed_at` on a posting a re-check found closed (PRD 01). It never touches `decision`.
- **Decision writes:** record a decision with its feedback and, for an Apply, its role family; change a decision; clear a decision (nulls `decision`, `fit_feedback`, `decided_at`, and `role_family`). A Skip write sets `role_family` NULL, so a role family is only ever stored on an Apply. Every decision write refreshes `decided_at`, so amendments and promotions re-enter refinement scope; clearing deliberately does **not** touch telemetry (see below).
- **Refinement setting:** set a row's `in_refinement` (PRD 03). A change refreshes `decided_at`, like a decision write, so a row brought back into refinement is learned from; writing the value a row already has is a no-op.
- **Role-family write:** set an Apply row's `role_family` (PRD 03, manual add on an existing Apply row). It leaves `decided_at` alone, because refinement doesn't read the role family; writing the value a row already has is a no-op.
- **Lookup by canonical URL:** a UX-only read for the manual-add path (not the idempotency guard), returning the row's `in_refinement` and `role_family` with its id and decision.
- **Tracker queue:** `Apply AND added_to_tracker = 0 AND closed_at IS NULL` — the Step 5 idempotency guard (PRD 04).
- **Packet queue:** `Apply`, by default also `added_to_tracker = 0 AND closed_at IS NULL`; targeting one posting by id waives the tracker and closed conditions, never `Apply` — the Step 4 queue (PRD 04).
- **Refetch scope:** `Apply` by default; every row, or one row by id, when widened (PRD 04).
- **Mark tracked:** set `added_to_tracker = 1` (Step 5 tail).
- **Refinement scope:** decided rows with `in_refinement = 1` after the cutoff, each with the search families whose findings name its canonical URL (from `search_findings`), the compact history of every decided row with `in_refinement = 1`, the count of excluded decided rows after the cutoff, and the cutoff itself (PRD 05).
- **Search-run log:** open and close a search's run row; read recent runs for review's health line (below; PRD 01, PRD 03).
- **Cron claim:** the once-per-day claim (below; PRD 01).

**Search-telemetry table `search_findings` (Priority: P1)**
- **Append-only per-search coverage telemetry** (coverage / cross-agent and cross-family overlap / Apply-precision): one row per `(run_date, search_family, agent, canonical_url)` — its composite primary key — for *every* posting a search returns, whether or not the idempotent `postings` insert no-ops, so every search gets credit for a shared find (the overlap a `postings`-only view hides). `search_family` is the search family's name (PRD 01), NULL on findings recorded before search families existed. The search families a posting's findings name are also what tells refine which searches found it (PRD 05). `agent CHECK IN ('claude','perplexity','gemini')` (`'gemini'` retained for historical rows only; PRD 01); carries `window_hours`, `rank`, `found_at`, a denormalized `decision`, and:
  - `verification` (`CHECK IN ('verified','verified_no_date','reachable','reachable_no_date','aggregator','unsupported','unverifiable','not_on_index','page_closed','out_of_window')`) — the pipeline's liveness and recency outcome (PRD 01). `NOT NULL`. Every emitted posting is recorded, not only inserted ones, so each agent's dead-link and out-of-window rates are computable.
  - `ats_date`, `ats_date_kind` (`CHECK IN ('updated','created','published')`) — the timestamp the recency check used (the ATS's, or an off-four page's `datePosted` as `published`) and what it measures; NULL when the platform returned none or verification stopped before reaching it.
  - `model`, `effort` — what actually ran (the Perplexity model as reported by the API; `effort` NULL where the runner has none), so coverage, dead-link rate, and Apply-precision can be compared per model/effort choice, not just per runner (`XC-14`).
- **Written before the insert** (`ON CONFLICT DO NOTHING`) so a no-op'd req still credits the finding agent (PRD 01). A second find of the same URL by the same search family and agent on the same `run_date` — a hand run, a smoke run — is the same fact and no-ops; the first row stands.
- **Denormalized `decision` (P0 invariant):** kept current on every decision write (matched on `canonical_url`, not a posting id — there is deliberately no FK), **never** on clearing a decision (un-deciding is not a new decision; the last real call stays as the historical record). The column is retained as raw evaluation telemetry — per-agent coverage, overlap, and Apply-precision can be computed straight off `search_findings`, and survive a `postings` row being deleted or reset — but the pipeline deliberately ships **no built-in report** over it; external analyses query it directly, which is why its column names and stored values are a stable contract. **Never** delete or bulk-rewrite `search_findings` outside this sync path.

**Search-run log `search_runs` (Priority: P1)**
- One row per search attempt, whether scheduled, hand, or smoke:
  - an AUTOINCREMENT `id`, `run_date`, and `trigger` (`CHECK IN ('scheduled','hand','smoke')`);
  - what ran: `search_family` (NULL on runs before search families existed), `agent`, `window_hours`, `mode`, `model`, `effort`;
  - `started_at`, `finished_at`;
  - `outcome` (`CHECK IN ('ok','failed')`, NULL until the search ends) and `error` (one line, on failure);
  - `summary` (the run summary's counts and cost as JSON, PRD 01) and `warnings` (its closing warnings, NULL when none).
- **Opened before the runner starts and closed when the search ends.** A row left with no `outcome` therefore means the process died mid-search, the one failure a run cannot report itself. The surrogate `id` is what lets the closing update target its row over HTTP.
- **Append-only** apart from that one closing update. It is what `jsa review`'s health line reads (PRD 03); `cron_runs` stays the claim, and `search_findings` stays the per-posting record.

**Cron claim table `cron_runs` (Priority: P0)**
- One row per day the scheduled search ran: `run_date` (the date in the profile's `timezone`, `PRIMARY KEY`) and `claimed_at` (default now). The claim is `INSERT … ON CONFLICT(run_date) DO NOTHING RETURNING run_date`, which reports whether this call won the day — the same single-mechanism idempotency as the `postings` insert (`XC-3`), so however many hourly wakes reach the gate, exactly one runs the day's searches (PRD 01).
- Written before the searches run and never updated, so a row means "attempted", not "succeeded"; the run summary in `fly logs` is where outcome lives. Deleting a day's row by hand lets the next wake rerun it.

**Learning-loop run table (Priority: P1)**
- **`prompt_refinement_runs`** — one row per run, with an AUTOINCREMENT `id`, `run_at` (default now), `cutoff` (the newest `decided_at` among the rows the run considered), `considered`, `changed`. `MAX(cutoff)` is the next run's scope cutoff, which is what keeps the loop incremental without a watermark in the artifact itself (PRD 05). A run is recorded only on success; an errored run records nothing so its inputs are reconsidered.
  - *Rationale for the `id`:* libSQL over Hrana/HTTP refuses a DELETE against a table with no stable row identity, so the surrogate key is what lets a run be rolled back by hand.

**Schema creation and change (Priority: P0)**
- **Schema creation** — `postings`, `search_findings`, `search_runs`, `cron_runs`, `prompt_refinement_runs` — uses `CREATE TABLE IF NOT EXISTS` from the single-source column lists. It is idempotent and every command runs it on connect, so there is no separate setup step to forget. The schema holds only tables the application reads or writes.
- **How a future schema change ships:** as a migration that runs on open, *before* the creates (a rebuild briefly parks data under another table name, and a create run first would fill that window with an empty table, orphaning the real rows). An additive column uses plain `ALTER TABLE ADD COLUMN`; a CHECK or primary-key change uses the rebuild (create → copy by name → rename → rename → drop), because SQLite can ALTER neither.
- **Ordered and self-healing, because hosted Turso is not atomic across statements** (each is its own round-trip): every migration is ordered so no step leaves the data absent from its named table, ships with a recovery routine that finishes a half-done swap on the next open, and is a no-op once applied (one `sqlite_master` read).

-----
#### User Experience

**Entry Point & First-Time Experience**
- `jsa init-db` creates the `postings` table and its satellites (idempotent — every command ensures the schema, so there is no separate migrate step). Requires `TURSO_DATABASE_URL`.
- Local dev: set `TURSO_DATABASE_URL=file:dev.db` for a throwaway SQLite file.

**Core Experience (developer)**
- All access flows through the one database module and its query surface above, identically for either backend.

**Edge Cases**
- **Interrupted migration:** self-healed on the next open by that migration's recovery routine; the data is never absent from its named table for a committed step.
- **`postings` row deleted or reset to undecided:** `search_findings` retains its denormalized decision, so telemetry still counts correctly; `clear_decision` leaves the last decision on findings intact.
- **Missing `TURSO_DATABASE_URL`:** config loading raises a clear error (PRD 06).

-----
#### Technical Considerations
- **Client choice (`turso_serverless`):** chosen because Turso's managed platform serves Hrana over HTTP only; the native/WebSocket clients don't fit. DB-API 2.0 keeps the module transport-agnostic against local `sqlite3`.
- **Autocommit trap (`XC-8`):** the single most load-bearing connection detail — see the transaction contract above.
- **No ORM:** hand-written SQL, owned by one database module; the column list is centralized to prevent schema/migration drift.
- **HTTP transport constraints:** no cross-statement atomicity guarantee (drives the ordered, self-healing schema-change procedure) and a hard requirement for stable primary keys to allow DELETE (drives the surrogate `id`s).

-----
#### Integration Points
- **Turso (hosted libSQL)** via `turso_serverless` (DB-API 2.0 / Hrana over HTTP). Auth: `TURSO_DATABASE_URL` (+ `TURSO_AUTH_TOKEN`). Same database from cloud and local (`XC-2`).
- **stdlib `sqlite3`** for `file:` dev URLs.
- Consumers: PRD 01 (insert, JD capture, findings, the search-run log, cron claim, marking closed), PRD 03 (review reads/writes, marking closed, the health line's reads), PRD 04 (tracker/packet queues, refetch, `mark_tracked`), PRD 05 (refinement scope + run recording).

**User inputs / manual setup this subsystem requires** (consolidated in PRD 06):
- A **Turso** account and database; `TURSO_DATABASE_URL` and `TURSO_AUTH_TOKEN` set locally (`.env`) and as Fly secrets on each Fly app (PRD 06).
- Run `jsa init-db` once against the target database (also implicitly ensured by every command).

-----
#### Outstanding Questions
- None open.
