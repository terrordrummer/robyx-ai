"""Instance-level operator settings, agenda replies and focus instructions."""

import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import agenda_reply
import operator_instructions
from ai_invoke import _invoke_ai_locked, _read_stream
from config import FOCUSED_AGENT_SYSTEM_PROMPT
from execution_policy import ExecutionProfile, InvocationSecurityContext


@pytest.fixture(autouse=True)
def _clean_operator_env(monkeypatch):
    for key in (
        operator_instructions.OPERATOR_INSTRUCTIONS_ENV,
        operator_instructions.UNATTENDED_INSTRUCTIONS_ENV,
        operator_instructions.SCHEDULED_DENIED_TOOLS_ENV,
        operator_instructions.AGENDA_REPLY_AGENTS_ENV,
    ):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture(autouse=True)
def _patch_memory_in_invoke():
    with patch("ai_invoke.build_memory_context", return_value=""), \
         patch("ai_invoke.get_memory_instructions", return_value=""):
        yield


def _policy_files(tmp_path, monkeypatch):
    operator = tmp_path / "operator.md"
    operator.write_text("OPERATOR-RULES\n")
    unattended = tmp_path / "unattended.md"
    unattended.write_text("UNATTENDED-RULES\n")
    monkeypatch.setenv(operator_instructions.OPERATOR_INSTRUCTIONS_ENV, str(operator))
    monkeypatch.setenv(operator_instructions.UNATTENDED_INSTRUCTIONS_ENV, str(unattended))


# ── operator_prompt ─────────────────────────────────────────────────────


class TestOperatorPrompt:
    def test_unconfigured_prompt_is_unchanged(self):
        assert operator_instructions.operator_prompt("base") == "base"
        assert operator_instructions.operator_prompt(None) is None

    def test_operator_section_precedes_prompt(self, tmp_path, monkeypatch):
        _policy_files(tmp_path, monkeypatch)
        result = operator_instructions.operator_prompt("base")
        assert result == "OPERATOR-RULES\n\nbase"

    def test_unattended_adds_second_section(self, tmp_path, monkeypatch):
        _policy_files(tmp_path, monkeypatch)
        result = operator_instructions.operator_prompt("base", unattended=True)
        assert result == "OPERATOR-RULES\n\nUNATTENDED-RULES\n\nbase"

    def test_missing_file_never_blocks_the_agent(self, tmp_path, monkeypatch, caplog):
        monkeypatch.setenv(
            operator_instructions.OPERATOR_INSTRUCTIONS_ENV, str(tmp_path / "missing.md"),
        )
        assert operator_instructions.operator_prompt("base") == "base"
        assert "cannot be read" in caplog.text

    def test_list_settings_accept_spaces_and_commas(self, monkeypatch):
        monkeypatch.setenv(
            operator_instructions.SCHEDULED_DENIED_TOOLS_ENV, "tool_a, tool_b  tool_c",
        )
        monkeypatch.setenv(operator_instructions.AGENDA_REPLY_AGENTS_ENV, "Segretario,helper")
        assert operator_instructions.scheduled_denied_tools() == ["tool_a", "tool_b", "tool_c"]
        assert operator_instructions.uses_agenda_replies("segretario")
        assert operator_instructions.uses_agenda_replies("HELPER")
        assert not operator_instructions.uses_agenda_replies("other")


# ── Claude spawn denied tools ──────────────────────────────────────────


class TestScheduledDeniedTools:
    def test_spawn_command_has_no_denied_tools_by_default(self, claude_backend):
        cmd = claude_backend.build_spawn_command("p", "sonnet", "/tmp")
        assert "--disallowedTools" not in cmd

    def test_spawn_command_passes_denied_tools(self, claude_backend, monkeypatch):
        monkeypatch.setenv(
            operator_instructions.SCHEDULED_DENIED_TOOLS_ENV,
            "mcp__mail__send_message mcp__mail__reply",
        )
        cmd = claude_backend.build_spawn_command("p", "sonnet", "/tmp")
        index = cmd.index("--disallowedTools")
        assert cmd[index + 1:index + 3] == ["mcp__mail__send_message", "mcp__mail__reply"]

    def test_interactive_command_is_not_restricted(self, claude_backend, monkeypatch):
        monkeypatch.setenv(operator_instructions.SCHEDULED_DENIED_TOOLS_ENV, "x")
        cmd = claude_backend.build_command("m", None, "", "sonnet", "/tmp", False)
        assert "--disallowedTools" not in cmd


# ── agenda_reply ───────────────────────────────────────────────────────


def _agenda(items=(), unavailable="", period="domani"):
    return {"reply": {
        "kind": "agenda", "period": period, "date_label": "",
        "unavailable": unavailable, "items": list(items),
    }}


class TestAgendaReply:
    def test_direct_question_only_allows_an_agenda(self):
        for question in ("Cosa devo fare domani?", "Ciao, allora cosa devo fare domani?"):
            reply = agenda_reply.schema(question)["properties"]["reply"]
            assert reply["properties"]["kind"]["enum"] == ["agenda"]
            assert reply["properties"]["period"]["enum"] == ["domani"]
            assert reply["additionalProperties"] is False

    def test_empty_day_is_one_sentence(self):
        assert agenda_reply.render(_agenda()) == "Domani non hai nessun appuntamento."

    def test_commitments_survive_an_unavailable_source(self):
        result = agenda_reply.render(_agenda([{"when": "14:00", "what": "Riunione"}], "Gmail"))
        assert result == "14:00 · Riunione\nNon ho potuto verificare Gmail."

    def test_other_requests_can_explain(self):
        branches = agenda_reply.schema("Come hai controllato la mia agenda?")["properties"]["reply"]["anyOf"]
        assert "other" in [b["properties"]["kind"]["enum"][0] for b in branches]
        assert agenda_reply.render({"reply": {"kind": "other", "text": " ok "}}) == "ok"

    def test_malformed_payload_raises(self):
        with pytest.raises((KeyError, TypeError, ValueError)):
            agenda_reply.render({"reply": {"kind": "agenda", "period": "ieri"}})


class TestReadStreamAgenda:
    @staticmethod
    def _proc(lines):
        proc = AsyncMock()
        proc.stdout = AsyncMock()
        proc.stdout.readline = AsyncMock(side_effect=lines)
        proc.wait = AsyncMock()
        proc.returncode = 0
        proc.stderr = AsyncMock()
        proc.stderr.read = AsyncMock(return_value=b"")
        return proc

    @pytest.mark.asyncio
    async def test_structured_output_is_rendered(self, mock_bot):
        event = {"type": "result", "result": "raw", "structured_output": _agenda()}
        proc = self._proc([json.dumps(event).encode() + b"\n", b""])
        text = await _read_stream(proc, mock_bot, 1, 2, MagicMock(), structured_agenda=True)
        assert text == "Domani non hai nessun appuntamento."

    @pytest.mark.asyncio
    async def test_missing_structured_output_falls_back(self, mock_bot):
        event = {"type": "result", "result": "raw"}
        proc = self._proc([json.dumps(event).encode() + b"\n", b""])
        text = await _read_stream(proc, mock_bot, 1, 2, MagicMock(), structured_agenda=True)
        assert text == agenda_reply.FALLBACK_TEXT


# ── _invoke_ai_locked integration ──────────────────────────────────────


async def _invoke(agent, manager, mock_bot, backend, *, message="hi", security_context=None):
    proc = AsyncMock()
    proc.returncode = 0
    proc.pid = 4321
    proc.communicate = AsyncMock(return_value=(b"output", b""))
    proc.stderr = AsyncMock()
    proc.stderr.read = AsyncMock(return_value=b"")
    proc.wait = AsyncMock()
    kwargs = {}
    if security_context is not None:
        kwargs["security_context"] = security_context
    with patch("ai_invoke.asyncio.create_subprocess_exec", return_value=proc) as mock_exec, \
         patch.object(backend, "supports_streaming", return_value=False), \
         patch.object(backend, "build_command", return_value=["claude"]) as mock_build, \
         patch.object(backend, "parse_response", return_value="ok"):
        await _invoke_ai_locked(
            agent, message, 123, mock_bot, manager, backend, False, "sonnet", 0, None,
            **kwargs,
        )
    prompt = mock_build.call_args.kwargs.get("system_prompt") or ""
    return prompt, list(mock_exec.call_args.args)


class TestInvokeIntegration:
    @pytest.mark.asyncio
    async def test_focused_agent_receives_its_instructions(
        self, agent_manager, mock_bot, claude_backend, tmp_path,
    ):
        agent_manager.add_agent("builder", str(tmp_path), "Builder")
        agent_manager.set_focus("builder")
        with patch("ai_invoke._load_agent_instructions", return_value="\n\nBUILDER-BRIEF"):
            prompt, _ = await _invoke(
                agent_manager.get("builder"), agent_manager, mock_bot, claude_backend,
            )
        assert FOCUSED_AGENT_SYSTEM_PROMPT in prompt
        assert "BUILDER-BRIEF" in prompt

    @pytest.mark.asyncio
    async def test_owner_turn_gets_operator_rules_only(
        self, agent_manager, mock_bot, claude_backend, tmp_path, monkeypatch,
    ):
        _policy_files(tmp_path, monkeypatch)
        agent_manager.add_agent("worker", str(tmp_path), "Worker", agent_type="workspace")
        prompt, _ = await _invoke(
            agent_manager.get("worker"), agent_manager, mock_bot, claude_backend,
        )
        assert prompt.startswith("OPERATOR-RULES")
        assert "UNATTENDED-RULES" not in prompt

    @pytest.mark.asyncio
    async def test_non_owner_turn_gets_unattended_rules(
        self, agent_manager, mock_bot, claude_backend, tmp_path, monkeypatch,
    ):
        _policy_files(tmp_path, monkeypatch)
        agent_manager.add_agent("worker", str(tmp_path), "Worker", agent_type="workspace")
        context = InvocationSecurityContext(profile=ExecutionProfile.EXECUTIVE, actor_id=999)
        with patch("ai_invoke.OWNER_ID", 12345):
            prompt, _ = await _invoke(
                agent_manager.get("worker"), agent_manager, mock_bot, claude_backend,
                security_context=context,
            )
        assert "UNATTENDED-RULES" in prompt

    @pytest.mark.asyncio
    async def test_agenda_agent_requests_structured_output(
        self, agent_manager, mock_bot, claude_backend, tmp_path, monkeypatch,
    ):
        monkeypatch.setenv(operator_instructions.AGENDA_REPLY_AGENTS_ENV, "segretario")
        agent_manager.add_agent("segretario", str(tmp_path), "Secretary", agent_type="workspace")
        _, argv = await _invoke(
            agent_manager.get("segretario"), agent_manager, mock_bot, claude_backend,
            message="Cosa devo fare domani?",
        )
        index = argv.index("--json-schema")
        schema = json.loads(argv[index + 1])
        assert schema["properties"]["reply"]["properties"]["period"]["enum"] == ["domani"]

    @pytest.mark.asyncio
    async def test_other_agents_keep_free_text(
        self, agent_manager, mock_bot, claude_backend, tmp_path, monkeypatch,
    ):
        monkeypatch.setenv(operator_instructions.AGENDA_REPLY_AGENTS_ENV, "segretario")
        agent_manager.add_agent("worker", str(tmp_path), "Worker", agent_type="workspace")
        _, argv = await _invoke(
            agent_manager.get("worker"), agent_manager, mock_bot, claude_backend,
        )
        assert "--json-schema" not in argv


# ── scheduler daily_timezone ───────────────────────────────────────────


class TestDailyTimezone:
    def test_queue_validation_rejects_bad_zone(self):
        import scheduler

        base = {
            "name": "morning-agenda", "type": "periodic", "status": "pending",
            "interval_seconds": 86400, "next_run": "2026-03-28T07:00:00+01:00",
        }
        assert scheduler.valid_queue_payload([dict(base, daily_timezone="Europe/Zurich")])
        assert not scheduler.valid_queue_payload([dict(base, daily_timezone="Mars/Olympus")])
        assert not scheduler.valid_queue_payload(
            [dict(base, interval_seconds=3600, daily_timezone="Europe/Zurich")],
        )

    def test_next_run_keeps_local_time_across_dst(self):
        import scheduler
        from zoneinfo import ZoneInfo

        zone = ZoneInfo("Europe/Zurich")
        # 07:00 local on the Saturday before the March DST change.
        run_at = datetime(2026, 3, 28, 7, 0, tzinfo=zone)
        fixed_now = datetime(2026, 3, 28, 6, 30, tzinfo=timezone.utc)

        class _Now(datetime):
            @classmethod
            def now(cls, tz=None):
                return fixed_now

        with patch("scheduler.datetime", _Now):
            nxt = scheduler._next_run_after(run_at, 86400)
        assert nxt.astimezone(zone).hour == 7
        assert nxt.utcoffset().total_seconds() == 2 * 3600
