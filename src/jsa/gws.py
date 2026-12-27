"""The one way to call `gws` (convention 3): uses the local `gws` login (XC-1)."""

import json
from collections.abc import Sequence
from pathlib import Path

from jsa.config import gws_bin
from jsa.errors import JsaError
from jsa.tools import run_tool


def run_gws(
    method: Sequence[str],
    params: dict,
    body: dict | None = None,
    *,
    upload: str | None = None,
    cwd: Path | None = None,
) -> object:
    """Run one `gws <method...>` call and return its parsed JSON, raising on any failure.

    Uses the local `gws` login (XC-1). `upload` names a file, relative to `cwd`,
    to send as the call's media.
    """
    command = [gws_bin(), *method, "--params", json.dumps(params)]
    if body is not None:
        command += ["--json", json.dumps(body)]
    if upload is not None:
        command += ["--upload", upload]
    result = run_tool(command, cwd=cwd)
    if result.returncode != 0:
        detail = (result.stderr.strip() or result.stdout.strip()).partition("\n")[0]
        hint = " (re-run `gws auth login`)" if result.returncode == 2 else ""
        raise JsaError(f"gws exited {result.returncode}{hint}: {detail}")
    try:
        return json.loads(result.stdout)
    except ValueError:
        raise JsaError("gws output was not JSON") from None


def run_owner_gws(
    method: Sequence[str],
    params: dict,
    body: dict | None = None,
    *,
    upload: str | None = None,
    cwd: Path | None = None,
) -> object:
    """`run_gws` using the local `gws` login for the tracker Sheet (XC-1)."""
    return run_gws(method, params, body, upload=upload, cwd=cwd)
