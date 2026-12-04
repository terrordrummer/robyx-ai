"""AI CLI self-update: verified, rolled back on failure, never blocking."""

import json
import time
from unittest.mock import patch

import pytest

import ai_cli_update
from ai_backend import ClaudeBackend, CodexBackend

# Captured at import time, before conftest replaces it with a stub.
_REAL_RUN = ai_cli_update._run


class FakeCli:
    """Simulates an AI CLI on disk: version, update, install and probe."""

    def __init__(self, version="1.0.0", latest="1.1.0", *, update_rc=0,
                 probe_ok_for=None):
        self.version = version
        self.latest = latest
        self.update_rc = update_rc
        # Versions whose ``--help`` lists every flag Robyx needs.
        self.probe_ok_for = probe_ok_for if probe_ok_for is not None else {version, latest}
        self.calls = []

    async def run(self, cmd, timeout):
        self.calls.append(cmd[1:])
        verb = cmd[1]
        if verb == "--version":
            return 0, "%s (Claude Code)\n" % self.version
        if verb == "update":
            if self.update_rc == 0:
                self.version = self.latest
            return self.update_rc, "network unreachable" if self.update_rc else "ok"
        if verb == "install":
            self.version = cmd[2]
            return 0, "installed"
        if verb == "--help":
            if self.version in self.probe_ok_for:
                return 0, "--tools --safe-mode --strict-mcp-config --no-session-persistence plan"
            return 0, "--tools only"
        raise AssertionError("unexpected command %r" % (cmd,))


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path, monkeypatch):
    monkeypatch.setattr(ai_cli_update, "STATE_FILE", tmp_path / "ai-cli-update.json")
    monkeypatch.setattr(ai_cli_update, "AI_CLI_AUTO_UPDATE", True)
    monkeypatch.setattr(ai_cli_update, "maintenance_active", lambda: False)


@pytest.fixture
def backend():
    return ClaudeBackend("/usr/bin/claude")


async def _update(backend, cli, **kwargs):
    with patch.object(ai_cli_update, "_run", side_effect=cli.run):
        return await ai_cli_update.maybe_update_cli(backend, **kwargs)


@pytest.mark.asyncio
async def test_new_version_is_verified_and_kept(backend):
    cli = FakeCli()
    result = await _update(backend, cli)
    assert (result.status, result.before, result.after) == ("updated", "1.0.0", "1.1.0")
    assert ["--help"] in cli.calls
    assert ai_cli_update.should_notify(result)
    assert "1.0.0 → 1.1.0" in ai_cli_update.format_result(result)


@pytest.mark.asyncio
async def test_current_version_is_silent(backend):
    cli = FakeCli(latest="1.0.0")
    result = await _update(backend, cli)
    assert result.status == "current"
    assert not ai_cli_update.should_notify(result)
    assert ai_cli_update.should_notify(result, forced=True)


@pytest.mark.asyncio
async def test_version_missing_required_flags_is_rolled_back(backend):
    cli = FakeCli(probe_ok_for={"1.0.0"})
    result = await _update(backend, cli)
    assert result.status == "rolled_back"
    assert cli.version == "1.0.0"
    assert ["install", "1.0.0"] in cli.calls
    assert "missing required flags" in result.detail
    assert ai_cli_update.should_notify(result)


@pytest.mark.asyncio
async def test_failed_update_is_reported_once(backend):
    cli = FakeCli(update_rc=1)
    first = await _update(backend, cli)
    assert first.status == "failed"
    assert "network unreachable" in first.detail
    assert ai_cli_update.should_notify(first)

    state = json.loads(ai_cli_update.STATE_FILE.read_text())
    state["last_attempt"] = 0
    ai_cli_update.STATE_FILE.write_text(json.dumps(state))
    second = await _update(backend, cli)
    assert second.status == "failed"
    assert not ai_cli_update.should_notify(second)


@pytest.mark.asyncio
async def test_runs_at_most_once_per_interval_unless_forced(backend):
    cli = FakeCli(latest="1.0.0")
    assert (await _update(backend, cli)).status == "current"
    assert await _update(backend, cli) is None
    assert (await _update(backend, cli, force=True)).status == "current"

    state = json.loads(ai_cli_update.STATE_FILE.read_text())
    state["last_attempt"] = time.time() - ai_cli_update.AI_CLI_UPDATE_INTERVAL_SECONDS - 1
    ai_cli_update.STATE_FILE.write_text(json.dumps(state))
    assert (await _update(backend, cli)).status == "current"


@pytest.mark.asyncio
async def test_disabled_setting_only_allows_forced_runs(backend, monkeypatch):
    monkeypatch.setattr(ai_cli_update, "AI_CLI_AUTO_UPDATE", False)
    cli = FakeCli()
    assert await _update(backend, cli) is None
    assert cli.calls == []
    assert (await _update(backend, cli, force=True)).status == "updated"


@pytest.mark.asyncio
async def test_skipped_while_robyx_update_runs(backend, monkeypatch):
    monkeypatch.setattr(ai_cli_update, "maintenance_active", lambda: True)
    cli = FakeCli()
    assert await _update(backend, cli, force=True) is None
    assert cli.calls == []


@pytest.mark.asyncio
async def test_backend_without_update_command_is_left_alone():
    backend = CodexBackend("/usr/bin/codex")
    cli = FakeCli()
    result = await _update(backend, cli, force=True)
    assert result.status == "unsupported"
    assert cli.calls == []
    assert "own installer" in ai_cli_update.format_result(result)


def test_claude_backend_update_commands(backend):
    assert backend.cli_update_command() == ["/usr/bin/claude", "update"]
    assert backend.cli_install_command("2.1.0") == ["/usr/bin/claude", "install", "2.1.0"]
    assert backend.cli_version_command() == ["/usr/bin/claude", "--version"]


@pytest.mark.asyncio
async def test_real_subprocess_runner_reports_missing_binary(tmp_path):
    rc, output = await _REAL_RUN([str(tmp_path / "missing-cli"), "--version"], 5)
    assert rc is None
    assert "cannot start" in output
