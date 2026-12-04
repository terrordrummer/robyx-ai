"""Keep the AI CLI current from inside Robyx.

Agent capabilities (connector tools, file attachments, new flags) ship with
the AI CLI, not with Robyx. A host whose CLI never updates silently loses
them, and fixing that used to require a shell on the machine. Robyx now
updates the CLI itself:

* at most once every ``AI_CLI_UPDATE_INTERVAL_SECONDS`` from the regular
  update check, when ``AI_CLI_AUTO_UPDATE`` is on (default);
* on demand from ``/checkupdate``, whatever that setting says.

Every update is verified before it is kept: the new version must report
itself and pass the backend's capability probe (the same check that guards
participant turns). A failing version is replaced by the previous one with
the backend's exact-version install command. Backends without a self-update
command are reported as unsupported and left alone.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path

from config import AI_CLI_AUTO_UPDATE, AI_CLI_UPDATE_INTERVAL_SECONDS, DATA_DIR
from execution_policy import UnsupportedExecutionProfile
from maintenance import maintenance_active
from updater import _safe_diagnostic_tail, _scrubbed_child_env

log = logging.getLogger("robyx.ai_cli_update")

STATE_FILE: Path = DATA_DIR / "ai-cli-update.json"
UPDATE_TIMEOUT_SECONDS = 900
PROBE_TIMEOUT_SECONDS = 60

_VERSION_RE = re.compile(r"\b(\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)\b")
_lock = asyncio.Lock()


@dataclass(frozen=True)
class CliUpdateResult:
    """Outcome of one update attempt.

    ``status`` is one of ``updated``, ``current``, ``rolled_back``,
    ``failed`` or ``unsupported``.
    """

    status: str
    cli: str
    before: str | None = None
    after: str | None = None
    detail: str = ""


def _load_state() -> dict:
    try:
        data = json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_state(state: dict) -> None:
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(state, indent=2) + "\n")
        tmp.replace(STATE_FILE)
    except OSError as exc:
        log.warning("Could not record AI CLI update state: %s", exc)


def _due(state: dict, now: float) -> bool:
    last = state.get("last_attempt")
    if not isinstance(last, (int, float)):
        return True
    return now - last >= AI_CLI_UPDATE_INTERVAL_SECONDS


async def _run(cmd: list[str], timeout: float) -> tuple[int | None, str]:
    """Run ``cmd`` and return ``(returncode, combined output)``.

    ``returncode`` is ``None`` when the command could not start or timed out.
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=_scrubbed_child_env(),
        )
    except OSError as exc:
        return None, "cannot start %s: %s" % (Path(cmd[0]).name, exc)
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return None, "timed out after %ds" % timeout
    return proc.returncode, (stdout or b"").decode("utf-8", errors="replace")


async def installed_version(backend) -> str | None:
    rc, output = await _run(backend.cli_version_command(), PROBE_TIMEOUT_SECONDS)
    if rc != 0:
        return None
    match = _VERSION_RE.search(output)
    return match.group(1) if match else None


async def _verify(backend) -> str | None:
    """Return why the installed CLI is unusable, or None when it is fine."""
    if await installed_version(backend) is None:
        return "the CLI does not report a version"
    try:
        commands = backend.participant_probe_commands()
    except UnsupportedExecutionProfile:
        return None
    outputs = []
    for cmd in commands:
        rc, output = await _run(cmd, PROBE_TIMEOUT_SECONDS)
        if rc != 0:
            return "capability probe failed: %s" % _safe_diagnostic_tail(output, max_chars=300)
        outputs.append(output)
    try:
        return backend.validate_participant_probe(outputs)
    except UnsupportedExecutionProfile:
        return None


async def _rollback(backend, version: str | None) -> bool:
    if not version:
        return False
    cmd = backend.cli_install_command(version)
    if cmd is None:
        return False
    rc, output = await _run(cmd, UPDATE_TIMEOUT_SECONDS)
    if rc != 0:
        log.error("AI CLI rollback to %s failed: %s", version, _safe_diagnostic_tail(output))
        return False
    return await installed_version(backend) == version


async def maybe_update_cli(backend, *, force: bool = False) -> CliUpdateResult | None:
    """Update the AI CLI when due (or when ``force``); None when skipped."""
    if not force and not AI_CLI_AUTO_UPDATE:
        return None
    if maintenance_active():
        # A Robyx update owns the machine right now; try again next cycle.
        return None
    now = time.time()
    state = _load_state()
    if not force and not _due(state, now):
        return None
    if _lock.locked():
        return None
    async with _lock:
        result = await _update(backend)
    if result.status != "unsupported" or force:
        log.info(
            "AI CLI update: %s (%s → %s) %s",
            result.status, result.before, result.after, result.detail,
        )
    previous_status = state.get("last_status")
    _save_state({
        "last_attempt": now,
        "last_status": result.status,
        "version": result.after or result.before,
        "previous_status": previous_status,
    })
    return result


async def _update(backend) -> CliUpdateResult:
    cli = backend.name
    update_cmd = backend.cli_update_command()
    if update_cmd is None:
        return CliUpdateResult("unsupported", cli)

    before = await installed_version(backend)
    rc, output = await _run(update_cmd, UPDATE_TIMEOUT_SECONDS)
    after = await installed_version(backend)

    if after is not None and after == before:
        if rc == 0:
            return CliUpdateResult("current", cli, before, after)
        return CliUpdateResult(
            "failed", cli, before, after, _safe_diagnostic_tail(output, max_chars=300),
        )

    problem = await _verify(backend) if after is not None else "the CLI does not report a version"
    if problem is None and rc == 0:
        return CliUpdateResult("updated", cli, before, after)
    if problem is None:
        problem = "update command failed: %s" % _safe_diagnostic_tail(output, max_chars=300)

    if await _rollback(backend, before):
        return CliUpdateResult("rolled_back", cli, before, after, problem)
    return CliUpdateResult("failed", cli, before, await installed_version(backend), problem)


def should_notify(result: CliUpdateResult | None, *, forced: bool = False) -> bool:
    """Owner-facing messages: changes always, failures once, the rest on demand."""
    if result is None:
        return False
    if forced:
        return True
    if result.status in ("updated", "rolled_back"):
        return True
    if result.status == "failed":
        return _load_state().get("previous_status") != "failed"
    return False


def format_result(result: CliUpdateResult) -> str:
    from i18n import STRINGS

    if result.status == "updated":
        return STRINGS["ai_cli_updated"] % (result.cli, result.before or "?", result.after)
    if result.status == "current":
        return STRINGS["ai_cli_current"] % (result.cli, result.after)
    if result.status == "rolled_back":
        return STRINGS["ai_cli_rolled_back"] % (
            result.cli, result.after or "?", result.detail, result.before,
        )
    if result.status == "unsupported":
        return STRINGS["ai_cli_unsupported"] % result.cli
    return STRINGS["ai_cli_update_failed"] % (result.cli, result.detail or "unknown error")
