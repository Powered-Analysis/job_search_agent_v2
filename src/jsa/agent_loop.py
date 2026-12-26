"""The shared agent loop (XC-12): the app's one call into the Claude Agent SDK and Antigravity CLI."""

import asyncio
import json
import math
import os
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKError,
    Message,
    PermissionMode,
    ResultError,
    ResultMessage,
    TextBlock,
    query,
)

from jsa.config import agy_bin, api_key
from jsa.errors import JsaError
from jsa.profile import AgentSettings, ModelSettings, ProviderModelSettings
from jsa.runners import Deadline, WallClockExceeded

_CLAUDE_PROVIDER_SECRETS = {
    "claude-oauth": ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY"),
    "claude-api": ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"),
}
_DENY_ALL_TOOLS = [
    "command(*)",
    "write_file(*)",
    "read_file(*)",
    "mcp(*)",
    "read_url(*)",
]
_DENY_EXTERNAL_TOOLS = ["command(*)", "mcp(*)", "read_url(*)"]


class AgentError(JsaError):
    """The run ended in an error result, so nothing from it may be recorded."""


@dataclass(frozen=True)
class AgentResult:
    text: str
    turns: int
    seconds: float
    cost: float | None


def _failure(
    subtype: str | None,
    api_error_status: int | None,
    errors: list[str] | None,
    result: str | None,
) -> AgentError:
    # An API failure after a completed loop reports subtype "success", which says nothing.
    details = [subtype] if subtype not in (None, "success") else []
    if api_error_status is not None:
        details.append(f"HTTP {api_error_status}")
    details.extend(errors or [])
    if result:
        details.append(result)
    return AgentError("Claude run failed: " + "; ".join(details))


async def _drive(
    prompt: str,
    options: ClaudeAgentOptions,
    wall_clock_seconds: float | None,
    on_message: Callable[[Message], None] | None,
) -> AgentResult:
    deadline = Deadline()
    narration: list[str] = []
    final: ResultMessage | None = None
    try:
        # A hung CLI sends no messages, so only a timeout can stop it.
        async with asyncio.timeout(wall_clock_seconds):
            async for message in query(prompt=prompt, options=options):
                if on_message:
                    on_message(message)
                if isinstance(message, AssistantMessage):
                    narration.extend(
                        block.text
                        for block in message.content
                        if isinstance(block, TextBlock)
                    )
                elif isinstance(message, ResultMessage):
                    final = message
    except TimeoutError:
        raise WallClockExceeded(
            f"the Claude run ran past its {wall_clock_seconds}-second limit"
        ) from None
    except ResultError as error:
        # The SDK raises this itself after an error result, carrying the real HTTP status.
        raise _failure(
            error.subtype, error.api_error_status, error.errors, error.result
        ) from None
    except ClaudeSDKError as error:
        raise AgentError(f"Claude run failed: {error}") from error
    if final is None:
        raise AgentError("Claude run ended without a result message")
    if final.is_error or final.subtype != "success":
        raise _failure(
            final.subtype, final.api_error_status, final.errors, final.result
        )
    text = final.result if final.result is not None else "\n".join(narration)
    return AgentResult(text, final.num_turns, deadline.elapsed, final.total_cost_usd)


def _claude_env(
    settings: ModelSettings | ProviderModelSettings, env: dict[str, str] | None
) -> dict[str, str]:
    merged = dict(env or {})
    if not isinstance(settings, ProviderModelSettings):
        return merged
    required, blanked = _CLAUDE_PROVIDER_SECRETS[settings.provider]
    # Validate before spawning the CLI so a missing credential fails cleanly.
    api_key(required)
    # Blank the opposite Claude credential so both may safely coexist in .env.
    return {blanked: "", **merged}


def _run_antigravity(
    prompt: str,
    settings: ProviderModelSettings,
    *,
    tools: list[str],
    permission_mode: PermissionMode,
    wall_clock_seconds: float | None = None,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> AgentResult:
    if settings.provider == "antigravity-api":
        api_key("GEMINI_API_KEY")
    agy_settings: dict[str, object] = {}
    if settings.provider == "antigravity-api":
        agy_settings["modelProvider"] = "gemini"
    mode_args: list[str] = []
    if tools == []:
        agy_settings["permissions"] = {"deny": _DENY_ALL_TOOLS}
    elif permission_mode == "acceptEdits":
        mode_args = ["--mode", "accept-edits"]
        agy_settings["permissions"] = {"deny": _DENY_EXTERNAL_TOOLS}
    elif permission_mode == "bypassPermissions":
        mode_args = ["--dangerously-skip-permissions"]

    binary = agy_bin()
    command = [
        binary,
        "-p",
        prompt,
        "--model",
        settings.model,
        "--effort",
        settings.effort,
        "--output-format",
        "json",
        "--disable-slash-commands",
        "--settings",
        json.dumps(agy_settings),
        *mode_args,
    ]
    if wall_clock_seconds is not None:
        command += ["--print-timeout", f"{max(1, math.ceil(wall_clock_seconds))}s"]

    run_env = {**os.environ, **env} if env else None
    deadline = Deadline()
    try:
        proc = subprocess.run(
            command,
            cwd=cwd,
            env=run_env,
            capture_output=True,
            text=True,
            check=False,
            timeout=wall_clock_seconds,
        )
    except FileNotFoundError:
        raise AgentError(f"Antigravity CLI not found: {binary}") from None
    except subprocess.TimeoutExpired:
        raise WallClockExceeded(
            f"the Antigravity run ran past its {wall_clock_seconds}-second limit"
        ) from None

    try:
        data = json.loads(proc.stdout)
    except ValueError:
        detail = (proc.stderr.strip() or proc.stdout.strip()).partition("\n")[0]
        raise AgentError(
            f"Antigravity run failed (exit {proc.returncode}): "
            + (detail or "output was not JSON")
        ) from None
    if not isinstance(data, dict):
        raise AgentError("Antigravity run failed: output was not a JSON object")
    if proc.returncode != 0 or data.get("status") != "SUCCESS":
        detail = str(
            data.get("error")
            or proc.stderr.strip()
            or f"status {data.get('status')!r}, exit {proc.returncode}"
        )
        raise AgentError(f"Antigravity run failed: {detail}")
    return AgentResult(
        text=str(data.get("response") or ""),
        turns=int(data.get("num_turns") or 0),
        seconds=float(data.get("duration_seconds") or deadline.elapsed),
        cost=None,
    )


def run_agent(
    prompt: str,
    settings: ModelSettings | ProviderModelSettings,
    *,
    tools: list[str],
    max_turns: int,
    permission_mode: PermissionMode,
    wall_clock_seconds: float | None = None,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    on_message: Callable[[Message], None] | None = None,
) -> AgentResult:
    """Run one headless agent session; raises AgentError on an error result.

    Dispatches to the Claude Agent SDK for `ModelSettings` and `claude-*` providers,
    and to the Antigravity CLI (`agy`) for `antigravity-*` providers.
    `wall_clock_seconds` is the caller's hard stop; None leaves the run unbounded.
    """
    if isinstance(settings, ProviderModelSettings) and settings.provider in (
        "antigravity-account",
        "antigravity-api",
    ):
        return _run_antigravity(
            prompt,
            settings,
            tools=tools,
            permission_mode=permission_mode,
            wall_clock_seconds=wall_clock_seconds,
            cwd=cwd,
            env=env,
        )
    options = ClaudeAgentOptions(
        model=settings.model,
        effort=settings.effort,
        # `tools` removes every other built-in; `allowed_tools` would only skip prompts for these.
        tools=tools,
        # Settings or project files must not bring in MCP servers: they would be more tools.
        strict_mcp_config=True,
        # A user or project settings file could widen permissions past `tools` and the cwd.
        setting_sources=[],
        max_turns=max_turns,
        permission_mode=permission_mode,
        cwd=cwd,
        env=_claude_env(settings, env),
    )
    return asyncio.run(_drive(prompt, options, wall_clock_seconds, on_message))


def run_single_turn(prompt: str, settings: AgentSettings, *, agent: str) -> str:
    """The final text of a tool-less, single-turn run; an empty result raises."""
    result = run_agent(
        prompt,
        settings,
        # No tools: these agents read untrusted posting text and have nothing to act with.
        tools=[],
        max_turns=1,
        permission_mode="dontAsk",
        wall_clock_seconds=settings.wall_clock_seconds,
    )
    text = result.text.strip()
    if not text:
        raise JsaError(f"the {agent} agent returned no text")
    return text
