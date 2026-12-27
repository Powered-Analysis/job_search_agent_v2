"""PRD 06 "Configuration surface", PRD 01 "Scheduling & cadence" and "Runner and verification
configuration" (XC-11, XC-14): the profile's two TOML files load into typed config."""

import re
import shutil
import tomllib
import zipfile
from datetime import time
from xml.etree import ElementTree

import docx
import pytest
from conftest import REPO_ROOT
from profile_helpers import (
    CONFIG_TOML,
    EXAMPLE_DIR,
    FAMILY_TABLES,
    FRAGMENTS,
    ROLE_FAMILIES,
    SEARCH_TOML,
    copy_example,
    example_fragment,
    write_config_toml,
    write_search_toml,
)
from pydantic import ValidationError

from jsa.errors import JsaError
from jsa.profile import (
    ScheduledSearch,
    load_config,
    load_search_config,
    profile_dir,
    search_families,
)
from jsa.redline import parse_skills
from jsa.redline_docx import skills_section


@pytest.fixture
def profile(tmp_path, monkeypatch):
    path = tmp_path / "my_profile"
    path.mkdir()
    monkeypatch.setenv("JSA_PROFILE_DIR", str(path))
    return path


RESULTS = {"analytics": 10, "charter": 5}


def search_with(profile, replacements: dict[str, str]):
    text = SEARCH_TOML
    for old, new in replacements.items():
        assert old in text, old
        text = text.replace(old, new)
    write_search_toml(profile, text)


def config_with(profile, replacements: dict[str, str]):
    text = CONFIG_TOML
    for old, new in replacements.items():
        assert old in text, old
        text = text.replace(old, new)
    write_config_toml(profile, text)


# --- profile.example/ -------------------------------------------------------


def test_the_example_profile_has_both_toml_files_and_the_seven_fragments():
    assert (EXAMPLE_DIR / "config.toml").is_file()
    assert (EXAMPLE_DIR / "search" / "search.toml").is_file()
    for family in ("analytics", "charter"):
        for name in FRAGMENTS:
            assert example_fragment(name, family).strip(), (family, name)


def test_the_example_profile_has_two_search_families_and_a_shared_folder():
    folders = {p.name for p in (EXAMPLE_DIR / "search").iterdir() if p.is_dir()}
    assert folders == {"analytics", "charter", "shared"}


def test_the_example_profile_shares_three_fragments_between_its_families():
    shared = {p.stem for p in (EXAMPLE_DIR / "search" / "shared").glob("*.md")}
    assert len(shared) == 3
    for family in ("analytics", "charter"):
        own = {p.stem for p in (EXAMPLE_DIR / "search" / family).glob("*.md")}
        assert own | shared == set(FRAGMENTS)
        assert not own & shared


def test_the_example_schedule_names_a_family_in_every_entry_and_uses_both():
    schedule = tomllib.loads(
        (EXAMPLE_DIR / "search" / "search.toml").read_text(encoding="utf-8")
    )["schedule"]
    entries = [entry for day in schedule.values() for entry in day]
    assert {entry["search_family"] for entry in entries} == {"analytics", "charter"}


def test_a_copy_of_the_example_profile_loads_without_error(tmp_path, monkeypatch):
    monkeypatch.setenv("JSA_PROFILE_DIR", str(copy_example(tmp_path / "profile")))
    config = load_config()
    search = load_search_config()
    assert config.candidate_name
    assert search.timezone


def test_the_example_profile_schedules_searches_with_positive_windows(monkeypatch):
    monkeypatch.setenv("JSA_PROFILE_DIR", str(EXAMPLE_DIR))
    search = load_search_config()
    assert search.schedule.monday
    assert all(item.window_hours > 0 for item in search.schedule.monday)


def test_the_example_search_toml_carries_the_prd_blocks_and_comments():
    text = (EXAMPLE_DIR / "search" / "search.toml").read_text(encoding="utf-8")
    for required in (
        "[runners.claude]",
        "[verification]",
        "Any Claude model that accepts an effort setting will run",
        "We recommend an Opus model at effort",
        "Perplexity has no settings",
        "Which postings the pipeline admits. Required.",
        '"strict"',
        '"best_effort"',
        "`reachable`/`reachable_no_date`",
        'mode = "strict"',
    ):
        assert required in text, required


def test_the_example_search_toml_carries_the_per_family_tables_with_the_prd_comment():
    text = (EXAMPLE_DIR / "search" / "search.toml").read_text(encoding="utf-8")
    assert (
        '# One table per search family (each folder under search/ except "shared"). Required.\n'
        "# results_per_run is the most postings one search of that family returns: the best\n"
        "# fits it can verify. Each scheduled search is its own run, so a day with two\n"
        "# searches can add up to the sum of their numbers. A run returns fewer when fewer\n"
        "# pass, and the pipeline's own liveness check can drop some of what the agent returns.\n"
        "[search_families.analytics]\n"
        "results_per_run = 10\n"
        "\n"
        "[search_families.charter]\n"
        "results_per_run = 5\n"
    ) in text


def test_the_readme_lists_results_per_run_among_the_search_toml_keys():
    text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    row = next(
        line for line in text.splitlines() if "profile/search/search.toml" in line
    )
    assert "results_per_run" in row
    assert re.search(r"per search famil|search_families", row)


def test_the_example_search_toml_has_no_top_level_results_per_run():
    text = (EXAMPLE_DIR / "search" / "search.toml").read_text(encoding="utf-8")
    assert "results_per_run" not in tomllib.loads(text)


def test_the_example_search_toml_names_the_pinned_perplexity_preset():
    text = (EXAMPLE_DIR / "search" / "search.toml").read_text(encoding="utf-8")
    assert '"xhigh"' in text
    assert "gemini" not in text.lower()
    for retired in (
        "flex",
        "30-step",
        "deep-research-max",
        "deep-research-preview-04-2026",
    ):
        assert retired not in text, retired


def test_the_example_search_toml_has_no_gemini_runner_table():
    text = (EXAMPLE_DIR / "search" / "search.toml").read_text(encoding="utf-8")
    assert "gemini" not in tomllib.loads(text).get("runners", {})


def test_the_example_search_toml_schedules_only_perplexity_and_claude():
    schedule = tomllib.loads(
        (EXAMPLE_DIR / "search" / "search.toml").read_text(encoding="utf-8")
    )["schedule"]
    agents = {entry["agent"] for day in schedule.values() for entry in day}
    assert agents == {"perplexity", "claude"}


def test_scheduled_search_model_restricts_agent_to_perplexity_and_claude():
    for valid in ("perplexity", "claude"):
        assert (
            ScheduledSearch(
                search_family="analytics", agent=valid, window_hours=24
            ).agent
            == valid
        )
    with pytest.raises(ValidationError):
        ScheduledSearch(search_family="analytics", agent="gemini", window_hours=24)


def test_the_example_config_toml_names_the_recommended_redline_and_refine_models():
    text = (EXAMPLE_DIR / "config.toml").read_text(encoding="utf-8")
    assert "claude-fable-5-1" in text
    assert "claude-opus-5-5" in text


WORD_NAMESPACE = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def docx_text(path) -> str:
    """Everything a reader of the .docx could see: body, headers, footers, and link targets."""
    lines = []
    with zipfile.ZipFile(path) as archive:
        for name in archive.namelist():
            data = archive.read(name)
            if name.startswith("word/_rels/"):
                lines.append(data.decode("utf-8"))
            elif name.startswith("word/") and name.endswith(".xml"):
                for paragraph in ElementTree.fromstring(data).iter(
                    WORD_NAMESPACE + "p"
                ):
                    runs = paragraph.iter(WORD_NAMESPACE + "t")
                    lines.append("".join(t.text or "" for t in runs))
    return "\n".join(lines)


def test_the_example_profile_describes_no_real_person():
    email = re.compile(r"[\w.+-]+@(?!example\.(com|org|net)\b)[\w-]+\.[\w.-]+")
    phone = re.compile(r"\(?\b\d{3}\)?[-. ]\d{3}[-. ]\d{4}\b")
    for path in EXAMPLE_DIR.rglob("*"):
        if path.is_file():
            if path.suffix == ".docx":
                text = docx_text(path)
            else:
                text = path.read_text(encoding="utf-8")
            assert not email.search(text), path
            assert not phone.search(text), path
            assert "linkedin.com/in/" not in text, path


# --- location ---------------------------------------------------------------


def test_jsa_profile_dir_changes_where_the_profile_is_read_from(tmp_path, monkeypatch):
    first = tmp_path / "first"
    second = tmp_path / "second"
    write_config_toml(first, CONFIG_TOML.replace("Pat Example", "First Person"))
    write_config_toml(second, CONFIG_TOML.replace("Pat Example", "Second Person"))
    monkeypatch.setenv("JSA_PROFILE_DIR", str(first))
    assert load_config().candidate_name == "First Person"
    monkeypatch.setenv("JSA_PROFILE_DIR", str(second))
    assert load_config().candidate_name == "Second Person"


def test_jsa_profile_dir_also_moves_the_search_config(tmp_path, monkeypatch):
    write_search_toml(tmp_path / "a", SEARCH_TOML.replace("America/New_York", "UTC"))
    monkeypatch.setenv("JSA_PROFILE_DIR", str(tmp_path / "a"))
    assert load_search_config().timezone == "UTC"


def test_without_jsa_profile_dir_the_profile_is_read_from_profile_in_the_working_directory(
    tmp_path, monkeypatch
):
    write_config_toml(
        tmp_path / "profile", CONFIG_TOML.replace("Pat Example", "Local Person")
    )
    monkeypatch.delenv("JSA_PROFILE_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    assert load_config().candidate_name == "Local Person"
    assert profile_dir().resolve() == (tmp_path / "profile").resolve()


def test_profile_files_are_only_data_never_executed(profile):
    sentinel = profile.parent / "executed"
    for hook in ("__init__.py", "sitecustomize.py", "conftest.py"):
        (profile / hook).write_text(f"open({str(sentinel)!r}, 'w').close()\n")
    write_config_toml(profile)
    write_search_toml(profile)
    load_config()
    load_search_config()
    assert not sentinel.exists()


# --- a valid profile --------------------------------------------------------


def test_a_valid_search_profile_loads_typed_values(profile):
    write_search_toml(profile)
    search = load_search_config()
    assert search.timezone == "America/New_York"
    assert search.run_at == time(7, 0)
    assert search.verification.mode == "strict"
    assert search.runners.claude.model == "claude-opus-5-5"
    assert search.runners.claude.effort == "high"


def test_each_weekday_keeps_its_searches_in_order(profile):
    write_search_toml(profile)
    search = load_search_config()
    assert [
        (s.search_family, s.agent, s.window_hours) for s in search.schedule.tuesday
    ] == [("analytics", "claude", 24), ("charter", "perplexity", 48)]
    assert [
        (s.search_family, s.agent, s.window_hours) for s in search.schedule.monday
    ] == [("analytics", "perplexity", 72)]


def test_omitted_weekdays_run_nothing(profile):
    write_search_toml(profile)
    search = load_search_config()
    for day in ("wednesday", "thursday", "friday", "saturday", "sunday"):
        assert not getattr(search.schedule, day), day


def test_an_empty_schedule_is_valid(profile):
    search_with(
        profile,
        {
            '[schedule]\nmonday = [{ search_family = "analytics", agent = "perplexity", window_hours = 72 }]\n'
            'tuesday = [\n  { search_family = "analytics", agent = "claude", window_hours = 24 },\n'
            '  { search_family = "charter", agent = "perplexity", window_hours = 48 },\n]\n': "[schedule]\n"
        },
    )
    assert load_search_config().schedule.monday == []


def test_a_perplexity_only_schedule_needs_no_runner_entries(profile):
    write_search_toml(
        profile,
        'timezone = "UTC"\nrun_at = "06:30"\n[search_families.analytics]\nresults_per_run = 10\n'
        '[schedule]\nmonday = [{ search_family = "analytics", agent = "perplexity", window_hours = 24 }]\n'
        '[verification]\nmode = "best_effort"\n',
    )
    search = load_search_config()
    assert search.verification.mode == "best_effort"
    assert search.run_at == time(6, 30)


def test_a_valid_config_loads_typed_values(profile):
    write_config_toml(profile)
    config = load_config()
    assert config.candidate_name == "Pat Example"
    assert config.tracker_spreadsheet_id == "sheet-id"
    assert config.fly.app == "jsa-example"
    assert config.fly.region == "iad"
    assert config.agents.redline.provider == "claude-oauth"
    assert config.agents.redline.model == "claude-fable-5-1"
    assert config.agents.redline.effort == "medium"
    assert config.agents.refine.provider == "claude-oauth"
    assert config.agents.refine.model == "claude-opus-5-5"
    assert config.agents.refine.effort == "high"


def test_candidate_name_is_optional(profile):
    config_with(profile, {'candidate_name = "Pat Example"\n': ""})
    assert load_config().candidate_name is None


def test_packets_dir_defaults_to_documents_job_applications(profile):
    write_config_toml(profile)
    packets_dir = load_config().packets_dir
    assert packets_dir.parts[-2:] == ("Documents", "Job Applications")


def test_the_default_packets_dir_is_expanded_under_the_home_directory(
    profile, monkeypatch, tmp_path
):
    monkeypatch.setenv("HOME", str(tmp_path))
    write_config_toml(profile)
    packets_dir = load_config().packets_dir
    assert packets_dir == tmp_path / "Documents" / "Job Applications"
    assert "~" not in packets_dir.parts


def test_a_tilde_in_packets_dir_expands_to_the_home_directory(
    profile, monkeypatch, tmp_path
):
    monkeypatch.setenv("HOME", str(tmp_path))
    config_with(
        profile, {"candidate_name": 'packets_dir = "~/Packets"\ncandidate_name'}
    )
    assert load_config().packets_dir == tmp_path / "Packets"


def test_packets_dir_can_be_set(profile, tmp_path):
    config_with(
        profile, {"candidate_name": f'packets_dir = "{tmp_path}"\ncandidate_name'}
    )
    assert load_config().packets_dir == tmp_path


# --- unknown keys -----------------------------------------------------------


@pytest.mark.parametrize(
    "replacements",
    [
        pytest.param(
            {'run_at = "07:00"': 'run_at = "07:00"\nrun_att = "08:00"'}, id="top-level"
        ),
        pytest.param(
            {"[verification]": "[verification]\nmodee = 'strict'"}, id="verification"
        ),
        pytest.param(
            {'effort = "high"': 'effort = "high"\ntemperature = 1'}, id="runner"
        ),
        pytest.param(
            {
                "[runners.claude]": '[runners.gemini]\nagent = "deep-research-preview-04-2026"\n[runners.claude]'
            },
            id="gemini-runner-table",
        ),
        pytest.param(
            {"[runners.claude]": "[runners.perplexity]\nx = 1\n[runners.claude]"},
            id="runner-table",
        ),
        pytest.param(
            {
                "monday = [": "funday = [{ search_family = 'analytics', agent = 'claude', window_hours = 1 }]\nmonday = ["
            },
            id="weekday",
        ),
        pytest.param(
            {
                '{ search_family = "analytics", agent = "perplexity", window_hours = 72 }': '{ search_family = "analytics", agent = "perplexity", window_hours = 72, extra = 1 }'
            },
            id="scheduled-search",
        ),
    ],
)
def test_an_unknown_key_in_search_toml_raises_naming_the_file(profile, replacements):
    search_with(profile, replacements)
    with pytest.raises(JsaError, match=r"search\.toml"):
        load_search_config()


@pytest.mark.parametrize(
    "replacements",
    [
        pytest.param(
            {'candidate_name = "Pat Example"': 'candidate_nam = "Pat Example"'},
            id="top-level",
        ),
        pytest.param({'region = "iad"': 'region = "iad"\nzone = "a"'}, id="fly"),
        pytest.param(
            {'effort = "medium"': 'effort = "medium"\nextra = 1'}, id="redline"
        ),
        pytest.param(
            {"[agents.refine]": "[agents.rewrite]\nmodel = 'x'\n[agents.refine]"},
            id="agents",
        ),
    ],
)
def test_an_unknown_key_in_config_toml_raises_naming_the_file(profile, replacements):
    config_with(profile, replacements)
    with pytest.raises(JsaError, match=r"config\.toml"):
        load_config()


# --- missing keys and files -------------------------------------------------


def test_a_missing_search_toml_raises_naming_the_file_and_pointing_to_the_example(
    profile,
):
    with pytest.raises(JsaError) as raised:
        load_search_config()
    assert "search.toml" in str(raised.value)
    assert "profile.example/" in str(raised.value)


def test_a_missing_config_toml_raises_naming_the_file_and_pointing_to_the_example(
    profile,
):
    with pytest.raises(JsaError) as raised:
        load_config()
    assert "config.toml" in str(raised.value)
    assert "profile.example/" in str(raised.value)


@pytest.mark.parametrize(
    "removed",
    [
        pytest.param('timezone = "America/New_York"\n', id="timezone"),
        pytest.param('run_at = "07:00"\n', id="run_at"),
        pytest.param('[verification]\nmode = "strict"\n', id="verification-table"),
        pytest.param('mode = "strict"\n', id="mode"),
    ],
)
def test_a_key_search_needs_but_the_profile_lacks_raises_with_a_pointer(
    profile, removed
):
    search_with(profile, {removed: ""})
    with pytest.raises(JsaError) as raised:
        load_search_config()
    assert "search.toml" in str(raised.value)
    assert "profile.example/" in str(raised.value)


def test_a_scheduled_claude_without_its_runner_entry_raises_with_a_pointer(profile):
    search_with(
        profile,
        {'[runners.claude]\nmodel = "claude-opus-5-5"\neffort = "high"\n': ""},
    )
    with pytest.raises(JsaError) as raised:
        load_search_config()
    assert "search.toml" in str(raised.value)
    assert "profile.example/" in str(raised.value)


def test_a_scheduled_gemini_is_rejected_at_load(profile):
    search_with(profile, {'agent = "perplexity"': 'agent = "gemini"'})
    with pytest.raises(JsaError, match=r"search\.toml"):
        load_search_config()


def test_invalid_toml_raises_an_app_error_naming_the_file(profile):
    write_search_toml(profile, "timezone = \n[[[")
    with pytest.raises(JsaError, match=r"search\.toml"):
        load_search_config()


# --- validation at load -----------------------------------------------------


@pytest.mark.parametrize(
    "replacements",
    [
        pytest.param({'agent = "perplexity"': 'agent = "bing"'}, id="unknown-agent"),
        pytest.param({'agent = "perplexity"': 'agent = "Perplexity"'}, id="agent-case"),
        pytest.param({"window_hours = 72": "window_hours = 0"}, id="zero-window"),
        pytest.param({"window_hours = 72": "window_hours = -24"}, id="negative-window"),
        pytest.param({'run_at = "07:00"': 'run_at = "7am"'}, id="run-at-words"),
        pytest.param({'run_at = "07:00"': 'run_at = "0700"'}, id="run-at-no-colon"),
        pytest.param({'run_at = "07:00"': 'run_at = "25:00"'}, id="run-at-hour"),
        pytest.param({'run_at = "07:00"': 'run_at = "07:60"'}, id="run-at-minute"),
        pytest.param({'run_at = "07:00"': 'run_at = ""'}, id="run-at-empty"),
        pytest.param({'model = "claude-opus-5-5"': 'model = ""'}, id="empty-model"),
        pytest.param({'effort = "high"': 'effort = "extreme"'}, id="bad-effort"),
        pytest.param({'effort = "high"': 'effort = ""'}, id="empty-effort"),
        pytest.param({'effort = "high"': 'effort = "HIGH"'}, id="effort-case"),
        pytest.param({'mode = "strict"': 'mode = "lenient"'}, id="bad-mode"),
        pytest.param({'mode = "strict"': 'mode = ""'}, id="empty-mode"),
        pytest.param({'mode = "strict"': 'mode = "best-effort"'}, id="mode-hyphen"),
        pytest.param(
            {'timezone = "America/New_York"': 'timezone = "Not/AZone"'},
            id="bad-timezone",
        ),
        pytest.param(
            {'timezone = "America/New_York"': 'timezone = ""'}, id="empty-timezone"
        ),
    ],
)
def test_an_invalid_search_value_raises_at_load(profile, replacements):
    search_with(profile, replacements)
    with pytest.raises(JsaError, match=r"search\.toml"):
        load_search_config()


@pytest.mark.parametrize("effort", ["low", "medium", "high", "xhigh", "max"])
def test_every_effort_level_is_accepted(profile, effort):
    search_with(profile, {'effort = "high"': f'effort = "{effort}"'})
    assert load_search_config().runners.claude.effort == effort


@pytest.mark.parametrize("mode", ["strict", "best_effort"])
def test_both_verification_modes_are_accepted(profile, mode):
    search_with(profile, {'mode = "strict"': f'mode = "{mode}"'})
    assert load_search_config().verification.mode == mode


@pytest.mark.parametrize(
    "model",
    [
        "claude-opus-5-5",
        "some-future-model-9",
        "x",
        "gpt-whatever",
        "a model with spaces",
    ],
)
def test_any_non_empty_model_string_is_accepted(profile, model):
    search_with(profile, {'model = "claude-opus-5-5"': f'model = "{model}"'})
    assert load_search_config().runners.claude.model == model


@pytest.mark.parametrize("window_hours", [1, 24, 72, 720])
def test_any_positive_window_is_accepted(profile, window_hours):
    search_with(profile, {"window_hours = 72": f"window_hours = {window_hours}"})
    assert load_search_config().schedule.monday[0].window_hours == window_hours


@pytest.mark.parametrize("family", ["analytics", "charter"])
@pytest.mark.parametrize("value", [1, 4, 10, 50])
def test_any_positive_integer_results_per_run_is_accepted(profile, family, value):
    search_with(
        profile,
        {
            f"[search_families.{family}]\nresults_per_run = {RESULTS[family]}": (
                f"[search_families.{family}]\nresults_per_run = {value}"
            )
        },
    )
    load_search_config()


def test_the_example_profile_loads_with_a_table_for_each_of_its_search_families(
    monkeypatch,
):
    monkeypatch.setenv("JSA_PROFILE_DIR", str(EXAMPLE_DIR))
    load_search_config()
    tables = tomllib.loads((EXAMPLE_DIR / "search" / "search.toml").read_text("utf-8"))
    assert tables["search_families"] == {
        "analytics": {"results_per_run": 10},
        "charter": {"results_per_run": 5},
    }
    assert sorted(search_families()) == ["analytics", "charter"]


INVALID_RESULTS = [
    pytest.param("", id="missing"),
    pytest.param("results_per_run = 0", id="zero"),
    pytest.param("results_per_run = -1", id="negative"),
    pytest.param('results_per_run = "10"', id="string"),
    pytest.param("results_per_run = 3.5", id="float"),
    pytest.param("results_per_run = 10.0", id="whole-float"),
    pytest.param("results_per_run = true", id="boolean"),
]


@pytest.mark.parametrize("family", ["analytics", "charter"])
@pytest.mark.parametrize("replacement", INVALID_RESULTS)
def test_an_invalid_results_per_run_raises_at_load_naming_the_family(
    profile, family, replacement
):
    search_with(profile, {f"results_per_run = {RESULTS[family]}\n": f"{replacement}\n"})
    with pytest.raises(JsaError, match=family):
        load_search_config()


@pytest.mark.parametrize("family", ["analytics", "charter"])
def test_a_search_family_with_no_table_does_not_load_even_though_it_has_a_folder(
    profile, family
):
    table = f"[search_families.{family}]\nresults_per_run = {RESULTS[family]}\n\n"
    search_with(profile, {table: ""})
    assert f"search_families.{family}" not in (
        profile / "search" / "search.toml"
    ).read_text(encoding="utf-8")
    (profile / "search" / family).mkdir(exist_ok=True)
    with pytest.raises(JsaError, match=family):
        load_search_config()


def test_a_search_family_no_schedule_entry_uses_still_needs_a_table(profile):
    write_search_toml(profile, SEARCH_TOML)
    (profile / "search" / "zeta").mkdir()
    with pytest.raises(JsaError, match="zeta"):
        load_search_config()


def test_a_table_naming_no_search_folder_raises_at_load_naming_it(profile):
    search_with(
        profile,
        {"[schedule]": "[search_families.ghost]\nresults_per_run = 3\n\n[schedule]"},
    )
    shutil.rmtree(profile / "search" / "ghost")
    with pytest.raises(JsaError, match="ghost"):
        load_search_config()


@pytest.mark.parametrize("with_folder", [False, True], ids=["no-folder", "folder"])
def test_a_table_named_shared_raises_at_load(profile, with_folder):
    search_with(
        profile,
        {"[schedule]": "[search_families.shared]\nresults_per_run = 3\n\n[schedule]"},
    )
    if with_folder:
        (profile / "search" / "shared").mkdir(exist_ok=True)
    else:
        shutil.rmtree(profile / "search" / "shared", ignore_errors=True)
    with pytest.raises(JsaError, match="shared"):
        load_search_config()


@pytest.mark.parametrize("family", ["analytics", "charter"])
def test_an_unknown_key_in_a_family_table_raises_at_load_naming_the_family(
    profile, family
):
    old = f"results_per_run = {RESULTS[family]}\n"
    search_with(profile, {old: old + "colour = 3\n"})
    with pytest.raises(JsaError, match=family):
        load_search_config()


def test_a_top_level_results_per_run_raises_at_load(profile):
    search_with(
        profile, {'run_at = "07:00"\n': 'run_at = "07:00"\nresults_per_run = 10\n'}
    )
    with pytest.raises(JsaError, match="results_per_run"):
        load_search_config()


def test_a_top_level_results_per_run_is_no_fallback_for_a_missing_table(profile):
    text = SEARCH_TOML.replace(
        "[search_families.charter]\nresults_per_run = 5\n\n", ""
    ).replace('run_at = "07:00"\n', 'run_at = "07:00"\nresults_per_run = 5\n')
    write_search_toml(profile, text)
    with pytest.raises(JsaError):
        load_search_config()


def test_a_profile_with_no_search_family_tables_does_not_load(profile):
    text = SEARCH_TOML.replace(FAMILY_TABLES, "")
    assert "search_families" not in text
    write_search_toml(profile, text)
    with pytest.raises(JsaError, match="analytics"):
        load_search_config()


@pytest.mark.parametrize("run_at", ["00:00", "07:00", "12:30", "23:59"])
def test_every_well_formed_run_at_is_accepted(profile, run_at):
    search_with(profile, {'run_at = "07:00"': f'run_at = "{run_at}"'})
    hours, minutes = map(int, run_at.split(":"))
    assert load_search_config().run_at == time(hours, minutes)


@pytest.mark.parametrize(
    "replacements",
    [
        pytest.param({'effort = "medium"': 'effort = "extreme"'}, id="redline-effort"),
        pytest.param({'model = "claude-fable-5-1"': 'model = ""'}, id="redline-model"),
        pytest.param({'effort = "high"': 'effort = ""'}, id="refine-effort"),
        pytest.param({'model = "claude-opus-5-5"': 'model = ""'}, id="refine-model"),
        pytest.param({'app = "jsa-example"': 'app = ""'}, id="fly-app"),
    ],
)
def test_an_invalid_config_value_raises_at_load(profile, replacements):
    config_with(profile, replacements)
    with pytest.raises(JsaError, match=r"config\.toml"):
        load_config()


@pytest.mark.parametrize("model", ["claude-fable-5-1", "anything-the-provider-accepts"])
def test_any_non_empty_agent_model_is_accepted_in_config(profile, model):
    config_with(profile, {'model = "claude-fable-5-1"': f'model = "{model}"'})
    assert load_config().agents.redline.model == model


@pytest.mark.parametrize(
    "provider",
    ["claude-oauth", "claude-api", "antigravity-account", "antigravity-api"],
)
def test_all_four_agent_providers_are_accepted(profile, provider):
    config_with(profile, {'provider = "claude-oauth"': f'provider = "{provider}"'})
    config = load_config()
    assert config.agents.redline.provider == provider
    assert config.agents.refine.provider == provider


@pytest.mark.parametrize("agent", ["redline", "refine"])
def test_missing_agent_provider_fails_fast(profile, agent):
    text = CONFIG_TOML.replace(
        f'[agents.{agent}]\nprovider = "claude-oauth"\n',
        f"[agents.{agent}]\n",
    )
    write_config_toml(profile, text)
    with pytest.raises(JsaError, match="provider"):
        load_config()


@pytest.mark.parametrize("bad", ["openai", "claude", "antigravity", ""])
def test_unknown_agent_provider_is_rejected(profile, bad):
    config_with(profile, {'provider = "claude-oauth"': f'provider = "{bad}"'})
    with pytest.raises(JsaError, match=r"config\.toml"):
        load_config()


def test_inbox_table_in_config_toml_is_rejected(profile):
    write_config_toml(
        profile,
        CONFIG_TOML + '\n[inbox]\nsenders = ["jobs@example.com"]\n',
    )
    with pytest.raises(JsaError, match="inbox"):
        load_config()


# --- resume_skills.md (issue #132; PRD 04 "Skills section", PRD 06 "Configuration surface") ---


def test_the_example_profile_has_a_skills_list_of_fictional_skills():
    items = parse_skills((EXAMPLE_DIR / "resume_skills.md").read_text(encoding="utf-8"))
    assert len(items) >= 4
    assert len({item.casefold() for item in items}) == len(items)


def test_the_example_skills_list_uses_both_line_breaks_and_commas():
    text = (EXAMPLE_DIR / "resume_skills.md").read_text(encoding="utf-8")
    assert "," in text and len(text.strip().splitlines()) > 1


def example_resume(family: str) -> docx.document.Document:
    """A role family's base resume in the example profile (PRD 04: the top-level `resume.docx` is gone)."""
    return docx.Document(str(EXAMPLE_DIR / "role_families" / family / "resume.docx"))


def test_the_example_profile_has_no_top_level_resume():
    assert not (EXAMPLE_DIR / "resume.docx").exists()


@pytest.mark.parametrize("family", ROLE_FAMILIES)
def test_the_example_resume_has_a_single_skills_paragraph_for_the_live_check(family):
    section = skills_section(example_resume(family))
    assert section is not None and len(section) > 0


EXAMPLE_RESUME_TEXT_WITHOUT_THE_HEADLINE = [
    "Jordan Example",
    "Chicago, IL | jordan@example.com | example.com/jordan",
    "Summary",
    (
        "Data analyst with six years in e-commerce and logistics, moving from reporting into analytics "
        "engineering. Writes SQL daily and presents findings to non-technical stakeholders."
    ),
    "Experience",
    "Analytics Engineer, Northwind Retail (Example Co.), 2022 to present",
    "Own the dbt models and metrics layer behind the company's executive dashboards.",
    "Built Looker and Tableau dashboards used weekly by merchandising and operations.",
    "Ran A/B test analyses with product teams and presented results to leadership.",
    "Data Analyst, Fabrikam Logistics (Example Co.), 2019 to 2022",
    "Wrote SQL reports on shipment volumes and delivery delays for regional managers.",
    "Automated the weekly operations report, saving about six hours of manual work.",
    "Education",
    "B.S. in Statistics, Example State University, 2019",
    "Skills",
    "SQL, dbt, Looker, Tableau, Python, A/B testing",
]


@pytest.mark.parametrize("family", ROLE_FAMILIES)
def test_the_example_resume_gains_a_one_line_headline_under_the_contact_line(family):
    texts = [paragraph.text for paragraph in example_resume(family).paragraphs]
    headline = texts[2]
    assert headline.strip() and "\n" not in headline and headline not in texts[:2]
    assert texts[:2] == EXAMPLE_RESUME_TEXT_WITHOUT_THE_HEADLINE[:2]
    assert texts[3] == "Summary"


def test_the_example_resume_of_the_first_family_keeps_its_text_and_order_around_the_headline():
    texts = [
        paragraph.text for paragraph in example_resume(ROLE_FAMILIES[0]).paragraphs
    ]
    assert len(texts) == len(EXAMPLE_RESUME_TEXT_WITHOUT_THE_HEADLINE) + 1
    assert texts[:2] + texts[3:] == EXAMPLE_RESUME_TEXT_WITHOUT_THE_HEADLINE


@pytest.mark.parametrize("family", ROLE_FAMILIES)
def test_the_example_headline_is_plain_text_not_a_bold_section_label(family):
    paragraph = example_resume(family).paragraphs[2]
    assert not all(run.bold for run in paragraph.runs if run.text.strip())
    assert not paragraph.style.name.startswith("Heading")


@pytest.mark.parametrize("family", ROLE_FAMILIES)
def test_the_example_resume_still_has_one_skills_section_after_the_headline(family):
    section = skills_section(example_resume(family))
    assert section is not None and len(section) > 0


def test_the_readme_describes_the_tailoring_redline_and_not_an_ats_only_one():
    text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    lowered = text.lower()
    assert "ats redline" not in lowered and "ats-only" not in lowered
    for term in (
        "headline",
        "summary",
        "bullet",
        "skills",
        "tracked change",
        "comment",
    ):
        assert term in lowered, term
    assert "flag" in lowered
    assert "base resume" in lowered


def test_the_readme_describes_the_skills_file_and_its_two_formats():
    text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "resume_skills.md" in text
    near = text[text.index("resume_skills.md") :].lower()
    assert "comma" in near and ("line" in near or "newline" in near)


# --- one shared positive-integer type ---------------------------------------


@pytest.mark.parametrize(
    "replacement",
    [
        pytest.param("0", id="zero"),
        pytest.param("-1", id="negative"),
        pytest.param('"72"', id="string"),
        pytest.param("72.5", id="float"),
        pytest.param("72.0", id="whole-float"),
        pytest.param("true", id="boolean"),
    ],
)
def test_an_invalid_window_hours_raises_at_load_naming_the_key(profile, replacement):
    search_with(profile, {"window_hours = 72": f"window_hours = {replacement}"})
    with pytest.raises(JsaError, match="window_hours"):
        load_search_config()


def test_the_positive_integer_rule_is_spelled_once_in_the_source():
    spellings = [
        path.relative_to(REPO_ROOT)
        for path in (REPO_ROOT / "src").rglob("*.py")
        if "StrictInt" in path.read_text(encoding="utf-8")
    ]
    assert spellings == [(REPO_ROOT / "src/jsa/profile.py").relative_to(REPO_ROOT)]
    text = (REPO_ROOT / "src/jsa/profile.py").read_text(encoding="utf-8")
    assert len(re.findall(r"StrictInt, Field\(gt=0\)", text)) == 1
    assert len(re.findall(r"\bStrictInt\b", text)) == 2  # import and alias definition


# --- search families (issue #199; PRD 01 "Search families", "Scheduling & cadence") ---


def test_the_search_families_are_the_folders_under_search_except_shared(profile):
    for folder in ("charter", "analytics", "shared", "zeta"):
        (profile / "search" / folder).mkdir(parents=True)
    (profile / "search" / "search.toml").write_text("", encoding="utf-8")
    assert sorted(search_families()) == ["analytics", "charter", "zeta"]


def test_a_profile_without_a_search_folder_has_no_search_families(profile):
    assert list(search_families()) == []


def test_a_file_under_search_is_not_a_search_family(profile):
    (profile / "search").mkdir()
    (profile / "search" / "notes.md").write_text("x", encoding="utf-8")
    (profile / "search" / "a").mkdir()
    assert list(search_families()) == ["a"]


def test_a_schedule_entry_without_a_search_family_raises_at_load(profile):
    search_with(
        profile,
        {
            '{ search_family = "analytics", agent = "perplexity"': '{ agent = "perplexity"'
        },
    )
    with pytest.raises(JsaError, match=r"search\.toml"):
        load_search_config()


def test_a_schedule_entry_naming_a_family_with_no_folder_raises_at_load(profile):
    write_search_toml(
        profile,
        SEARCH_TOML.replace('search_family = "charter"', 'search_family = "ghost"'),
        folders=False,
    )
    (profile / "search" / "analytics").mkdir()
    with pytest.raises(JsaError, match="ghost"):
        load_search_config()


def test_a_schedule_entry_naming_shared_raises_at_load_even_with_the_folder(profile):
    (profile / "search" / "shared").mkdir(parents=True)
    write_search_toml(
        profile,
        SEARCH_TOML.replace('search_family = "charter"', 'search_family = "shared"'),
    )
    with pytest.raises(JsaError, match="shared"):
        load_search_config()


def test_a_schedule_entry_with_an_empty_family_name_raises_at_load(profile):
    write_search_toml(
        profile, SEARCH_TOML.replace('search_family = "charter"', 'search_family = ""')
    )
    with pytest.raises(JsaError, match=r"search\.toml"):
        load_search_config()


def test_an_unscheduled_family_folder_is_not_an_error_at_load(profile):
    search_with(
        profile,
        {"[schedule]": "[search_families.unused]\nresults_per_run = 3\n\n[schedule]"},
    )
    assert (profile / "search" / "unused").is_dir()
    assert load_search_config()
