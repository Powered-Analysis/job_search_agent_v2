"""Multi-provider configuration, shared agent loop, and CI scripts (issue #255; XC-1, XC-9, XC-12, XC-14, PRD 05, PRD 06).

Claude is replaced at `agent_loop.query`; Antigravity CLI is replaced at `JSA_AGY_BIN`;
HTTP in `report_send.sh` is replaced via a stub `curl` on `PATH`. Nothing reaches the network.
"""

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import REPO_ROOT
from test_claude_runner import result_message

from jsa import agent_loop, config
from jsa.agent_loop import AgentError
from jsa.config import MissingKeyError
from jsa.profile import AgentSettings, ProviderModelSettings, load_config
from jsa.runners import WallClockExceeded

AGY_STUB = """\
#!{python}
import json, os, sys, time

argv = sys.argv[1:]
with open(os.environ["AGY_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps({{
        "argv": argv,
        "cwd": os.getcwd(),
        "gemini_key": os.environ.get("GEMINI_API_KEY"),
    }}) + "\\n")

delay = float(os.environ.get("AGY_SLEEP", "0"))
if delay > 0:
    time.sleep(delay)

if os.environ.get("AGY_STDOUT"):
    sys.stdout.write(os.environ["AGY_STDOUT"])
if os.environ.get("AGY_STDERR"):
    sys.stderr.write(os.environ["AGY_STDERR"])
sys.exit(int(os.environ.get("AGY_EXIT", "0")))
"""


def _settings_arg(argv: list[str]) -> dict:
    index = argv.index("--settings")
    return json.loads(argv[index + 1])


@pytest.fixture
def sdk(monkeypatch):
    calls = []
    messages = [result_message(result="ok")]

    async def query(*, prompt, options=None, **_ignored):
        calls.append(SimpleNamespace(prompt=prompt, options=options))
        for message in messages:
            yield message

    monkeypatch.setattr(agent_loop, "query", query)
    for name in ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    return SimpleNamespace(calls=calls, messages=messages)


@pytest.fixture
def agy(tmp_path, monkeypatch):
    stub = tmp_path / "stub-agy"
    stub.write_text(AGY_STUB.format(python=sys.executable), encoding="utf-8")
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    log = tmp_path / "agy.log"
    monkeypatch.setenv("JSA_AGY_BIN", str(stub))
    monkeypatch.setenv("AGY_LOG", str(log))
    monkeypatch.setenv(
        "AGY_STDOUT",
        json.dumps({"status": "SUCCESS", "response": "agy response"}),
    )
    for name in ("AGY_SLEEP", "AGY_STDERR", "AGY_EXIT", "GEMINI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    return log


def agy_calls(log: Path) -> list[dict]:
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


# --- config.agy_bin() ------------------------------------------------------------------


def test_agy_bin_defaults_to_agy_and_honors_jsa_agy_bin(monkeypatch):
    monkeypatch.delenv("JSA_AGY_BIN", raising=False)
    assert config.agy_bin() == "agy"
    monkeypatch.setenv("JSA_AGY_BIN", "/custom/bin/agy")
    assert config.agy_bin() == "/custom/bin/agy"


def test_empty_jsa_agy_bin_falls_back_to_agy(monkeypatch):
    monkeypatch.setenv("JSA_AGY_BIN", "")
    assert config.agy_bin() == "agy"


# --- Claude credential isolation in agent_loop -----------------------------------------


def test_claude_oauth_requires_oauth_token_and_blanks_anthropic_api_key(
    sdk, monkeypatch
):
    settings = AgentSettings(
        provider="claude-oauth", model="claude-fable-5-1", effort="medium"
    )
    with pytest.raises(MissingKeyError, match="CLAUDE_CODE_OAUTH_TOKEN"):
        agent_loop.run_single_turn("p", settings, agent="redline")
    assert sdk.calls == []

    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "oauth-secret")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "api-secret-should-be-blanked")
    assert agent_loop.run_single_turn("p", settings, agent="redline") == "ok"
    (call,) = sdk.calls
    assert call.options.env["ANTHROPIC_API_KEY"] == ""
    effective = {**os.environ, **call.options.env}
    assert effective["CLAUDE_CODE_OAUTH_TOKEN"] == "oauth-secret"
    assert effective["ANTHROPIC_API_KEY"] == ""


def test_claude_api_requires_api_key_and_blanks_oauth_token(sdk, monkeypatch):
    settings = ProviderModelSettings(
        provider="claude-api", model="claude-opus-5-5", effort="high"
    )
    with pytest.raises(MissingKeyError, match="ANTHROPIC_API_KEY"):
        agent_loop.run_agent(
            "p",
            settings,
            tools=["Read", "Edit"],
            max_turns=80,
            permission_mode="acceptEdits",
        )
    assert sdk.calls == []

    monkeypatch.setenv("ANTHROPIC_API_KEY", "api-secret")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "oauth-secret-should-be-blanked")
    result = agent_loop.run_agent(
        "p",
        settings,
        tools=["Read", "Edit"],
        max_turns=80,
        permission_mode="acceptEdits",
    )
    assert result.text == "ok"
    (call,) = sdk.calls
    assert call.options.env["CLAUDE_CODE_OAUTH_TOKEN"] == ""
    effective = {**os.environ, **call.options.env}
    assert effective["ANTHROPIC_API_KEY"] == "api-secret"
    assert effective["CLAUDE_CODE_OAUTH_TOKEN"] == ""


# --- Antigravity providers in agent_loop -----------------------------------------------


def test_antigravity_api_requires_gemini_api_key(agy):
    settings = AgentSettings(
        provider="antigravity-api", model="gemini-4-hydrogen-low", effort="low"
    )
    with pytest.raises(MissingKeyError, match="GEMINI_API_KEY"):
        agent_loop.run_single_turn("prompt text", settings, agent="redline")
    assert agy_calls(agy) == []


def test_antigravity_api_invokes_agy_with_gemini_provider_and_parses_response(
    agy, monkeypatch
):
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-secret")
    settings = AgentSettings(
        provider="antigravity-api", model="gemini-4-hydrogen-low", effort="low"
    )
    text = agent_loop.run_single_turn("prompt text", settings, agent="redline")
    assert text == "agy response"

    (call,) = agy_calls(agy)
    argv = call["argv"]
    assert call["gemini_key"] == "gemini-secret"
    assert argv[:2] == ["-p", "prompt text"]
    assert argv[argv.index("--model") + 1] == "gemini-4-hydrogen-low"
    assert argv[argv.index("--effort") + 1] == "low"
    assert argv[argv.index("--output-format") + 1] == "json"
    assert "--disable-slash-commands" in argv
    parsed_settings = _settings_arg(argv)
    assert parsed_settings["modelProvider"] == "gemini"


def test_antigravity_account_needs_no_gemini_key_and_omits_model_provider(agy):
    settings = AgentSettings(
        provider="antigravity-account", model="gemini-4-hydrogen-low", effort="low"
    )
    text = agent_loop.run_single_turn("prompt text", settings, agent="redline")
    assert text == "agy response"

    (call,) = agy_calls(agy)
    assert call["gemini_key"] is None
    parsed_settings = _settings_arg(call["argv"])
    assert "modelProvider" not in parsed_settings


@pytest.mark.parametrize(
    ("exit_code", "stdout", "stderr"),
    [
        (1, "", "cli failed"),
        (1, json.dumps({"status": "ERROR", "error": "bad model"}), ""),
        (0, json.dumps({"status": "FAILED", "error": "quota exceeded"}), ""),
        (0, "not json at all", ""),
    ],
    ids=[
        "nonzero-no-json",
        "nonzero-json-error",
        "failed-status",
        "bad-json",
    ],
)
def test_antigravity_error_or_nonzero_exit_raises_agent_error(
    agy, monkeypatch, exit_code, stdout, stderr
):
    monkeypatch.setenv("AGY_EXIT", str(exit_code))
    monkeypatch.setenv("AGY_STDOUT", stdout)
    monkeypatch.setenv("AGY_STDERR", stderr)
    settings = AgentSettings(
        provider="antigravity-account", model="gemini-4-hydrogen-low", effort="low"
    )
    with pytest.raises(AgentError):
        agent_loop.run_single_turn("p", settings, agent="redline")


def test_antigravity_empty_response_raises_on_single_turn(agy, monkeypatch):
    from jsa.errors import JsaError

    monkeypatch.setenv("AGY_STDOUT", json.dumps({"status": "SUCCESS"}))
    settings = AgentSettings(
        provider="antigravity-account", model="gemini-4-hydrogen-low", effort="low"
    )
    with pytest.raises(JsaError, match="no text"):
        agent_loop.run_single_turn("p", settings, agent="redline")


def test_antigravity_timeout_raises_wall_clock_exceeded(agy, monkeypatch):
    monkeypatch.setenv("AGY_SLEEP", "2")
    settings = AgentSettings(
        provider="antigravity-account",
        model="gemini-4-hydrogen-low",
        effort="low",
        wall_clock_seconds=0.05,
    )
    with pytest.raises(WallClockExceeded):
        agent_loop.run_single_turn("p", settings, agent="redline")


def test_antigravity_tool_less_single_turn_denies_all_tools(agy):
    settings = AgentSettings(
        provider="antigravity-account", model="gemini-4-hydrogen-low", effort="low"
    )
    agent_loop.run_single_turn("p", settings, agent="redline")
    (call,) = agy_calls(agy)
    deny = _settings_arg(call["argv"])["permissions"]["deny"]
    assert set(deny) == {
        "command(*)",
        "write_file(*)",
        "read_file(*)",
        "mcp(*)",
        "read_url(*)",
    }


def test_antigravity_accept_edits_passes_mode_and_denies_external_tools(
    agy, tmp_path, monkeypatch
):
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-secret")
    settings = ProviderModelSettings(
        provider="antigravity-api", model="gemini-4-neon-high", effort="high"
    )
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    result = agent_loop.run_agent(
        "refine prompt",
        settings,
        tools=["Read", "Edit"],
        max_turns=80,
        permission_mode="acceptEdits",
        cwd=scratch,
    )
    assert result.text == "agy response"
    (call,) = agy_calls(agy)
    argv = call["argv"]
    assert Path(call["cwd"]).resolve() == scratch.resolve()
    assert argv[argv.index("--mode") + 1] == "accept-edits"
    deny = _settings_arg(argv)["permissions"]["deny"]
    assert set(deny) == {"command(*)", "mcp(*)", "read_url(*)"}


# --- CI scripts: scripts/lib.sh, scripts/live_profile.sh, scripts/report_send.sh -------


def _run_lib(
    tmp_path: Path, team_yaml_text: str, bash_expr: str
) -> subprocess.CompletedProcess:
    work = tmp_path / "repo"
    scripts = work / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    shutil.copy2(REPO_ROOT / "scripts" / "lib.sh", scripts / "lib.sh")
    (work / "team.yml").write_text(team_yaml_text, encoding="utf-8")
    env = {
        **os.environ,
        "GITHUB_REPOSITORY": "Powered-Analysis/job_search_agent_v2",
    }
    return subprocess.run(
        ["bash", "-c", f'source "{scripts / "lib.sh"}" && {bash_expr}'],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


TEAM_YAML_TEMPLATE = """\
default_provider: {default}
roles:
  pm:
    model: m1
    effort: medium
    planning_effort: high
    max_turns: 200
  fse:
    {fse_override}model: m2
    effort: high
    max_turns: 200
live_checks:
  {live_override}claude_model: claude-sonnet-5-5
  claude_effort: low
  gemini_model: gemini-4-hydrogen-low
  gemini_effort: low
"""


def test_role_provider_resolves_default_and_per_role_override(tmp_path):
    yml = TEAM_YAML_TEMPLATE.format(
        default="antigravity-api",
        fse_override="provider: claude-oauth\n    ",
        live_override="",
    )
    pm = _run_lib(tmp_path, yml, "role_provider pm")
    assert pm.returncode == 0, pm.stderr
    assert pm.stdout.strip() == "antigravity-api"

    fse = _run_lib(tmp_path, yml, "role_provider fse")
    assert fse.returncode == 0, fse.stderr
    assert fse.stdout.strip() == "claude-oauth"


@pytest.mark.parametrize("bad_provider", ["antigravity-account", "openai", "bogus"])
def test_role_provider_rejects_antigravity_account_and_unknown_providers(
    tmp_path, bad_provider
):
    yml = TEAM_YAML_TEMPLATE.format(
        default=bad_provider,
        fse_override="",
        live_override="",
    )
    res = _run_lib(tmp_path, yml, "role_provider pm")
    assert res.returncode != 0
    assert bad_provider in res.stderr


@pytest.mark.parametrize(
    ("provider", "expected_model", "expected_effort"),
    [
        ("claude-oauth", "claude-sonnet-5-5", "low"),
        ("antigravity-api", "gemini-4-hydrogen-low", "low"),
    ],
)
def test_live_profile_script_writes_valid_config_for_live_checks_provider(
    tmp_path, monkeypatch, provider, expected_model, expected_effort
):
    work = tmp_path / "repo"
    scripts = work / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    for name in ("lib.sh", "live_profile.sh"):
        shutil.copy2(REPO_ROOT / "scripts" / name, scripts / name)
    shutil.copytree(REPO_ROOT / "profile.example", work / "profile.example")
    (work / "team.yml").write_text(
        TEAM_YAML_TEMPLATE.format(
            default="claude-oauth",
            fse_override="",
            live_override=f"provider: {provider}\n  ",
        ),
        encoding="utf-8",
    )
    target = tmp_path / "live_profile"
    env = {
        **os.environ,
        "GITHUB_REPOSITORY": "Powered-Analysis/job_search_agent_v2",
        "JSA_PROFILE_DIR": str(target),
    }
    res = subprocess.run(
        ["bash", str(scripts / "live_profile.sh")],
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    monkeypatch.setenv("JSA_PROFILE_DIR", str(target))
    cfg = load_config()
    assert (
        cfg.agents.redline.provider,
        cfg.agents.redline.model,
        cfg.agents.redline.effort,
    ) == (
        provider,
        expected_model,
        expected_effort,
    )
    assert (
        cfg.agents.refine.provider,
        cfg.agents.refine.model,
        cfg.agents.refine.effort,
    ) == (
        provider,
        expected_model,
        expected_effort,
    )


@pytest.mark.parametrize(
    ("fmt", "content"),
    [
        ("claude", json.dumps([{"type": "result", "result": "## Status\nOn track\n"}])),
        ("agy", json.dumps({"status": "SUCCESS", "response": "## Status\nOn track\n"})),
    ],
)
def test_report_send_extracts_draft_from_claude_and_antigravity_outputs(
    tmp_path, fmt, content
):
    work = tmp_path / "work"
    (work / "report").mkdir(parents=True)
    (work / "report" / "facts.md").write_text("## Status\nFallback\n", encoding="utf-8")
    (work / "report" / "subject.txt").write_text(
        "[Job Search Agent] Progress — On track\n", encoding="utf-8"
    )
    exec_file = tmp_path / f"{fmt}.json"
    exec_file.write_text(content, encoding="utf-8")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    curl_log = tmp_path / "curl_payload.json"
    curl_stub = bin_dir / "curl"
    curl_stub.write_text(
        f"""#!{sys.executable}
import os, sys
argv = sys.argv[1:]
data = argv[argv.index("--data") + 1]
open({str(curl_log)!r}, "w", encoding="utf-8").write(data)
sys.stdout.write("200")
""",
        encoding="utf-8",
    )
    curl_stub.chmod(curl_stub.stat().st_mode | stat.S_IEXEC)

    runner_temp = tmp_path / "temp"
    runner_temp.mkdir()
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "GITHUB_REPOSITORY": "Powered-Analysis/job_search_agent_v2",
        "RUNNER_TEMP": str(runner_temp),
        "EXECUTION_FILE": str(exec_file),
        "REPORT_TO": "owner@example.com",
        "RESEND_API_KEY": "re_test_key",
    }
    res = subprocess.run(
        ["bash", str(REPO_ROOT / "scripts" / "report_send.sh")],
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    assert "Sending the reporter's draft." in res.stdout
    sent = json.loads(curl_log.read_text(encoding="utf-8"))
    assert sent["text"].strip() == "## Status\nOn track"
