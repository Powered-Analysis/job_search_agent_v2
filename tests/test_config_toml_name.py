"""The main settings file is named `config.toml` everywhere the app mentions or reads it (issue #178).

Every error message and file lookup that names the file reads the same as before the name had a
single definition.
"""

import pytest
from profile_helpers import write_config_toml

from jsa.errors import JsaError
from jsa.profile import (
    CONFIG_TOML,
    SEARCH_TOML,
    load_config,
    tracker_spreadsheet_id,
)


@pytest.fixture
def profile(tmp_path, monkeypatch):
    path = tmp_path / "profile"
    path.mkdir()
    monkeypatch.setenv("JSA_PROFILE_DIR", str(path))
    return path


def test_the_constant_is_the_file_name_and_search_keeps_its_own():
    assert CONFIG_TOML == "config.toml"
    assert SEARCH_TOML == "search/search.toml"


def test_load_config_reads_the_file_by_that_name(profile):
    write_config_toml(
        profile, 'candidate_name = "Pat"\ntracker_spreadsheet_id = "abc"\n'
    )
    assert (profile / CONFIG_TOML).is_file()
    assert load_config().candidate_name == "Pat"
    assert tracker_spreadsheet_id() == "abc"


def test_missing_tracker_spreadsheet_id_names_the_file_and_example(profile):
    write_config_toml(profile, 'candidate_name = "Pat"\n')
    with pytest.raises(JsaError) as raised:
        tracker_spreadsheet_id()
    message = str(raised.value)
    assert message.startswith(
        f"tracker_spreadsheet_id is missing or empty in {profile / 'config.toml'}. "
    )
    assert message.endswith("Copy the shape from profile.example/config.toml.")


def test_empty_tracker_spreadsheet_id_names_the_file_and_example(profile):
    write_config_toml(profile, 'tracker_spreadsheet_id = ""\n')
    with pytest.raises(JsaError) as raised:
        tracker_spreadsheet_id()
    message = str(raised.value)
    assert str(profile / "config.toml") in message
    assert "tracker_spreadsheet_id" in message
    assert message.endswith("Copy the shape from profile.example/config.toml.")
