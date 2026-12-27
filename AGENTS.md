@docs/conventions.md
@[Conventions](docs/conventions.md)

# Job Search Agent

The product is specified by the PRDs in `prds/`; start with `prds/00-overview.md`. The team that builds it works by `docs/agentic_coding_team.md`. The app lives in `src/jsa/` and its tests in `tests/`.

## Commands

- **Install:** `uv sync`
- **Run:** `uv run jsa <command>`
- **Test:** `uv run pytest <path>` for the tests a change touches; `bash scripts/suite.sh` for the full suite, split across one process per CPU, each with its own libSQL container (needs Docker)
- **Format and lint:** `uv run ruff format` and `uv run ruff check`

pytest and ruff are dev-only dependencies of the project.

The app and its tests need `TURSO_DATABASE_URL`. In CI it is `http://127.0.0.1:8080`, a libSQL server container that starts empty for each job and takes no auth token.

The user's profile lives in `profile/` (gitignored; `JSA_PROFILE_DIR` overrides the location). `profile.example/` is the committed copy with a fictional candidate; the app's profile loading is `src/jsa/profile.py`, and its prompt templates are in `src/jsa/templates/`.

In CI, runners are ephemeral and destroyed after each job. Do not save local memory notes; record anything a later run needs on GitHub.

## Conventions

The team records the conventions it establishes here, through a PR. None are recorded yet.
