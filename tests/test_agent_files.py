"""Per-agent file folders: where an agent keeps files it attaches or uploads."""

import os
import stat
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import agent_files
import config
from ai_invoke import _invoke_ai_locked
from execution_policy import ExecutionProfile, InvocationSecurityContext


@pytest.fixture(autouse=True)
def _fresh_purge_clock(monkeypatch):
    monkeypatch.setattr(agent_files, "_last_purge", 0.0)
    monkeypatch.delenv("ROBYX_FILES_RETENTION_DAYS", raising=False)


def _mock_process():
    proc = AsyncMock()
    proc.returncode = 0
    proc.pid = 4321
    proc.kill = MagicMock()
    proc.stdout = AsyncMock()
    proc.stderr = AsyncMock()
    proc.stderr.read = AsyncMock(return_value=b"")
    proc.wait = AsyncMock()
    proc.communicate = AsyncMock(return_value=(b"output", b""))
    return proc


class TestAgentFilesDir:
    def test_folder_lives_under_data_files_and_is_private(self):
        folder = agent_files.agent_files_dir("secretary")
        assert folder == config.DATA_DIR / "files" / "secretary"
        assert folder.is_dir()
        if os.name == "posix":
            assert stat.S_IMODE(folder.stat().st_mode) == 0o700
            assert stat.S_IMODE(folder.parent.stat().st_mode) == 0o700

    @pytest.mark.parametrize("name", ["../escape", "Mixed Case/Name", "", "..", "a" * 100])
    def test_unusual_names_stay_inside_the_files_root(self, name):
        folder = agent_files.agent_files_dir(name)
        root = (config.DATA_DIR / "files").resolve()
        assert folder.resolve().parent == root
        assert folder.name not in ("", ".", "..")

    def test_distinct_unusual_names_get_distinct_folders(self):
        assert agent_files.agent_files_dir("a/b") != agent_files.agent_files_dir("a b")


class TestRetention:
    def test_default_is_seven_days(self):
        assert agent_files.retention_days() == 7

    def test_env_value_is_used(self, monkeypatch):
        monkeypatch.setenv("ROBYX_FILES_RETENTION_DAYS", "2")
        assert agent_files.retention_days() == 2

    @pytest.mark.parametrize("raw, expected", [("abc", 7), ("0", 1), ("-3", 1)])
    def test_bad_values_fall_back_safely(self, monkeypatch, raw, expected):
        monkeypatch.setenv("ROBYX_FILES_RETENTION_DAYS", raw)
        assert agent_files.retention_days() == expected

    def test_purge_removes_only_expired_files(self):
        folder = agent_files.agent_files_dir("secretary")
        old = folder / "old.pdf"
        new = folder / "new.pdf"
        nested = folder / "batch" / "older.txt"
        nested.parent.mkdir()
        for path in (old, new, nested):
            path.write_text("x")
        ten_days_ago = time.time() - 10 * 86400
        os.utime(old, (ten_days_ago, ten_days_ago))
        os.utime(nested, (ten_days_ago, ten_days_ago))

        assert agent_files.purge_expired() == 2
        assert not old.exists()
        assert not nested.exists()
        assert not nested.parent.exists()  # emptied sub-folder is tidied
        assert new.exists()
        assert folder.is_dir()  # the agent's own folder stays

    def test_purge_never_follows_a_link_out_of_the_folder(self, tmp_path):
        outside = tmp_path / "outside"
        outside.mkdir()
        keep = outside / "keep.txt"
        keep.write_text("x")
        folder = agent_files.agent_files_dir("secretary")
        link = folder / "link"
        link.symlink_to(outside, target_is_directory=True)
        ten_days_ago = time.time() - 10 * 86400
        os.utime(keep, (ten_days_ago, ten_days_ago))

        agent_files.purge_expired()
        assert keep.exists()

    def test_purge_without_a_files_root_is_a_no_op(self):
        assert agent_files.purge_expired() == 0


class TestPromptBlock:
    def test_names_the_folder_and_the_reason(self):
        block = agent_files.prompt_block("secretary")
        folder = config.DATA_DIR / "files" / "secretary"
        assert "## Files to attach or upload" in block
        assert "`%s/`" % folder in block
        assert "~/.claude/" in block
        assert "Copy it into your file folder first" in block
        assert "deleted after 7 days" in block

    def test_empty_when_the_folder_cannot_be_made(self):
        with patch.object(agent_files, "agent_files_dir", side_effect=OSError("read-only")):
            assert agent_files.prompt_block("secretary") == ""


class TestSystemPrompts:
    async def _system_prompt_for(self, agent, agent_manager, mock_bot, claude_backend, context=None):
        proc = _mock_process()
        extra = () if context is None else (context,)
        with patch("ai_invoke.build_memory_context", return_value=""), \
             patch("ai_invoke.get_memory_instructions", return_value=""), \
             patch("ai_invoke._ensure_participant_backend_supported", new_callable=AsyncMock), \
             patch("ai_invoke.asyncio.create_subprocess_exec", return_value=proc), \
             patch.object(claude_backend, "supports_streaming", return_value=False), \
             patch.object(claude_backend, "build_command", return_value=["claude"]) as build, \
             patch.object(claude_backend, "parse_response", return_value="ok"):
            await _invoke_ai_locked(
                agent, "hi", 123, mock_bot, agent_manager, claude_backend,
                False, "sonnet", 0, None, *extra,
            )
        return build.call_args.kwargs.get("system_prompt") or ""

    @pytest.mark.asyncio
    async def test_workspace_agent_gets_its_file_folder(self, agent_manager, mock_bot, claude_backend, tmp_path):
        agent_manager.add_agent("secretary", str(tmp_path), "Secretary", agent_type="workspace")
        prompt = await self._system_prompt_for(
            agent_manager.get("secretary"), agent_manager, mock_bot, claude_backend,
        )
        assert "## Files to attach or upload" in prompt
        assert str(config.DATA_DIR / "files" / "secretary") in prompt

    @pytest.mark.asyncio
    async def test_orchestrator_gets_its_file_folder(self, agent_manager, mock_bot, claude_backend):
        prompt = await self._system_prompt_for(
            agent_manager.get("robyx"), agent_manager, mock_bot, claude_backend,
        )
        assert str(config.DATA_DIR / "files" / "robyx") in prompt

    @pytest.mark.asyncio
    async def test_read_only_participant_gets_no_file_folder(self, agent_manager, mock_bot, claude_backend):
        participant = InvocationSecurityContext(
            profile=ExecutionProfile.PARTICIPANT_READ_ONLY,
            actor_id=999,
            role="participant",
            collab_workspace_id="collab-test",
        )
        with patch("ai_invoke._read_stream", new_callable=AsyncMock, return_value="ok"):
            prompt = await self._system_prompt_for(
                agent_manager.get("robyx"), agent_manager, mock_bot, claude_backend, participant,
            )
        assert "## Files to attach or upload" not in prompt


class TestScheduledRuns:
    @pytest.mark.asyncio
    async def test_scheduled_task_prompt_names_the_file_folder(self, monkeypatch, tmp_path):
        import scheduler as sched_mod

        data_dir = config.DATA_DIR
        monkeypatch.setattr(sched_mod, "DATA_DIR", data_dir)
        (data_dir / "agents").mkdir(parents=True, exist_ok=True)
        (data_dir / "agents" / "secretary.md").write_text("Prepare the morning digest.")
        monkeypatch.setattr(sched_mod, "build_memory_context", lambda *a, **k: "")
        monkeypatch.setattr(
            sched_mod, "_spawn_ai_subprocess", AsyncMock(return_value=MagicMock(pid=777)),
        )
        monkeypatch.setattr(sched_mod, "start_task_delivery_watch", MagicMock(), raising=False)
        backend = MagicMock(key="claude")
        backend.build_spawn_invocation.return_value = MagicMock(argv=["unused"], env_overrides={})
        backend.spawn_stdin_payload.return_value = None
        monkeypatch.setattr(sched_mod, "_resolve_entry_backend", lambda task, b: b)

        await sched_mod._spawn_agent_task(
            {"name": "digest", "agent_file": "agents/secretary.md", "type": "one-shot"},
            backend,
        )

        prompt = backend.build_spawn_invocation.call_args.kwargs["prompt"]
        assert "## Files to attach or upload" in prompt
        assert str(data_dir / "files" / "secretary") in prompt
