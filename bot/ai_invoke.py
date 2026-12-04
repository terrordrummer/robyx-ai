"""Robyx — AI CLI invocation, response handling, and pattern parsing."""

import asyncio
import inspect
import json
import logging
import os
import re
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

# Robyx-specific secrets that MUST NOT be inherited by the AI CLI
# subprocess (Pass 2 T066 / trust-boundary X-1). The AI CLI tools we
# spawn (Claude Code, Codex, OpenCode) don't need any of these — they
# authenticate against their own providers — so scrubbing them closes
# the door on a hostile CLI that dumps env in a stack trace, or on a
# prompt-injected agent that tries to read them via a file/env read.
#
# We use a denylist (not an allowlist) because the process also needs
# to inherit PATH, HOME, LANG, HTTP(S)_PROXY, and any
# project-specific env the user expects the CLI to see (OPENAI_API_KEY
# for Codex / voice, ANTHROPIC_API_KEY for Claude, etc.).
_SCRUBBED_ENV_KEYS = frozenset({
    # Telegram
    "ROBYX_BOT_TOKEN",
    "KAELOPS_BOT_TOKEN",  # legacy alias
    # Discord
    "DISCORD_BOT_TOKEN",
    # Slack
    "SLACK_BOT_TOKEN",
    "SLACK_APP_TOKEN",
})


def _scrubbed_child_env(overrides: dict[str, str] | None = None) -> dict[str, str]:
    """Return a copy of ``os.environ`` with Robyx-specific bot secrets
    removed. Child-specific overrides never mutate process-global state."""
    env = {k: v for k, v in os.environ.items() if k not in _SCRUBBED_ENV_KEYS}
    if overrides:
        env.update(overrides)
    return env

from agents import Agent, AgentManager
from ai_backend import AIBackend, get_or_create_backend
import agenda_reply
from operator_instructions import operator_prompt, uses_agenda_replies
from config import (
    OWNER_ID,
    AGENTS_DIR,
    AI_IDLE_TIMEOUT,
    AI_TIMEOUT,
    COLLABORATIVE_AGENT_SYSTEM_PROMPT,
    FOCUSED_AGENT_SYSTEM_PROMPT,
    ROBYX_SYSTEM_PROMPT,
    MAX_AI_RETRIES,
    MAX_MESSAGE_LEN,
    SPECIALISTS_DIR,
    WORKSPACE_AGENT_SYSTEM_PROMPT,
    COLLAB_PARTICIPANT_POLICY,
)
from execution_policy import (
    EXECUTIVE_INVOCATION,
    ExecutionProfile,
    InvocationSecurityContext,
    UnsupportedExecutionProfile,
)


class AIIdleTimeout(Exception):
    """Raised by the streaming path when the AI subprocess stops producing
    output (``kind="idle"``, idle-based timeout) or exceeds the hard wall-clock
    cap (``kind="hard_cap"``). Kept separate from ``asyncio.TimeoutError`` so
    the non-streaming path keeps its existing wall-clock behaviour."""

    def __init__(self, kind: str, elapsed: int) -> None:
        super().__init__("AI idle timeout (%s, %ds)" % (kind, elapsed))
        self.kind = kind
        self.elapsed = elapsed
from agent_files import prompt_block as agent_files_prompt_block
from i18n import STRINGS
from memory import build_memory_context, get_memory_instructions
from maintenance import (
    MAINTENANCE_MESSAGE,
    MaintenanceActiveError,
    get_maintenance_gate,
)
from model_preferences import resolve_model_preference
from runtime_supervisor import get_runtime_supervisor

log = logging.getLogger("robyx.invoke")


_PARTICIPANT_PROBE_CACHE: dict[tuple[type, str], str | None] = {}


async def _ensure_participant_backend_supported(
    backend: AIBackend,
    *,
    env_overrides: dict[str, str],
) -> None:
    """Verify required CLI flags offline and cache the fail-closed result."""
    key = (type(backend), backend.cli_path)
    if key in _PARTICIPANT_PROBE_CACHE:
        error = _PARTICIPANT_PROBE_CACHE[key]
        if error:
            raise UnsupportedExecutionProfile(error)
        return

    try:
        commands = backend.participant_probe_commands()
    except UnsupportedExecutionProfile as exc:
        _PARTICIPANT_PROBE_CACHE[key] = str(exc)
        raise

    outputs: list[str] = []
    for command in commands:
        proc = None
        supervisor = get_runtime_supervisor()
        try:
            supervisor.reject_if_closing()
            proc = await asyncio.create_subprocess_exec(
                *command,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=_scrubbed_child_env(env_overrides),
                start_new_session=sys.platform != "win32",
            )
            try:
                supervisor.track_process(
                    proc,
                    owner="participant-probe:%s" % backend.name,
                    process_group=sys.platform != "win32",
                )
            except RuntimeError:
                await supervisor.terminate_process(proc, grace_seconds=1.0)
                raise
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=5)
            if supervisor.process_tree_alive(proc):
                stopped = await supervisor.terminate_process(
                    proc,
                    grace_seconds=1.0,
                )
                if not stopped:
                    raise UnsupportedExecutionProfile(
                        "participant capability probe left a live process tree"
                    )
        except asyncio.CancelledError:
            if proc is not None and supervisor.process_tree_alive(proc):
                # Cancellation is a control-flow event, not a failed safety
                # probe. Terminate/reap the isolated CLI group without
                # poisoning the capability cache, then propagate it.
                await supervisor.terminate_process(proc, grace_seconds=1.0)
            raise
        except (OSError, asyncio.TimeoutError) as exc:
            if proc is not None and supervisor.process_tree_alive(proc):
                await supervisor.terminate_process(proc, grace_seconds=0.0)
            error = "participant capability probe failed: %s" % exc
            _PARTICIPANT_PROBE_CACHE[key] = error
            raise UnsupportedExecutionProfile(error) from exc
        finally:
            if proc is not None and not supervisor.process_tree_alive(proc):
                supervisor.untrack_process(proc)
        combined = (stdout + b"\n" + stderr).decode(errors="replace")
        if proc.returncode != 0:
            error = "participant capability probe exited %d" % proc.returncode
            _PARTICIPANT_PROBE_CACHE[key] = error
            raise UnsupportedExecutionProfile(error)
        outputs.append(combined)

    error = backend.validate_participant_probe(outputs)
    _PARTICIPANT_PROBE_CACHE[key] = error
    if error:
        raise UnsupportedExecutionProfile(error)


def reset_participant_probe_cache() -> None:
    """Clear cached CLI capability results (primarily for tests/upgrades)."""
    _PARTICIPANT_PROBE_CACHE.clear()

# ── Response patterns ──
DELEGATION_PATTERN = re.compile(r'\[DELEGATE\s+@(\w+):\s*(.+?)\]', re.DOTALL)
FOCUS_PATTERN = re.compile(r'\[FOCUS\s+@(\w+)\]')
FOCUS_OFF_PATTERN = re.compile(r'\[FOCUS\s+off\]', re.IGNORECASE)

# Workspace creation. Required attributes (in order): ``name``, ``type``,
# ``frequency``, ``model``, ``scheduled_at``. The trailing ``backend`` is
# optional — when present, the workspace runs against a non-default AI CLI
# (``claude`` / ``codex`` / ``opencode``) without changing the global
# ``AI_BACKEND``. Capture groups: 1 name, 2 type, 3 frequency, 4 model,
# 5 scheduled_at, 6 backend (None when omitted).
#   [CREATE_WORKSPACE name="x" type="scheduled" frequency="hourly" model="sonnet" scheduled_at="none"]
#   [CREATE_WORKSPACE name="codex-app" type="interactive" frequency="none" model="balanced" scheduled_at="none" backend="codex"]
CREATE_WORKSPACE_PATTERN = re.compile(
    r'\[CREATE_WORKSPACE\s+'
    r'name="([^"]+)"\s+'
    r'type="([^"]+)"\s+'
    r'frequency="([^"]+)"\s+'
    r'model="([^"]+)"\s+'
    r'scheduled_at="([^"]+)"'
    r'(?:\s+backend="([^"]+)")?'
    r'\s*\]',
    re.DOTALL,
)
AGENT_INSTRUCTIONS_PATTERN = re.compile(
    r'\[AGENT_INSTRUCTIONS\](.*?)\[/AGENT_INSTRUCTIONS\]', re.DOTALL
)
CLOSE_WORKSPACE_PATTERN = re.compile(r'\[CLOSE_WORKSPACE\s+name="([^"]+)"\s*\]')

# Continuous task creation.
#
# The tag tokens are matched case-insensitively. Attribute values may be
# delimited by ASCII double quotes, curly doubles (U+201C U+201D), or curly
# singles (U+2018 U+2019) — some tokenizers normalize apostrophes and emit
# typographic variants. Whitespace between the tag name and attributes may
# include newlines. See specs/004-fix-continuous-task-macro/contracts/
# continuous-macro-grammar.md for the full grammar.
#
# These patterns are consumed by:
#   - bot/continuous_macro.py (primary detection / dispatch)
#   - bot/handlers.py::_strip_executive_markers (defense-in-depth stripping
#     for non-executive collaborative agents, via _EXECUTIVE_MARKERS).
# Both callers need the public names ``CREATE_CONTINUOUS_PATTERN`` and
# ``CONTINUOUS_PROGRAM_PATTERN`` — do not rename.
_CONTINUOUS_QUOTE_CLASS = r'["\u201C\u201D\u2018\u2019]'
CREATE_CONTINUOUS_PATTERN = re.compile(
    r'\[\s*CREATE_CONTINUOUS'
    r'\s+name\s*=\s*' + _CONTINUOUS_QUOTE_CLASS +
    r'([^"\u201C\u201D\u2018\u2019]+)' + _CONTINUOUS_QUOTE_CLASS +
    r'\s+work_dir\s*=\s*' + _CONTINUOUS_QUOTE_CLASS +
    r'([^"\u201C\u201D\u2018\u2019]+)' + _CONTINUOUS_QUOTE_CLASS +
    r'\s*\]',
    re.IGNORECASE | re.DOTALL,
)
CONTINUOUS_PROGRAM_PATTERN = re.compile(
    r'\[\s*CONTINUOUS_PROGRAM\s*\](.*?)\[\s*/\s*CONTINUOUS_PROGRAM\s*\]',
    re.IGNORECASE | re.DOTALL,
)

# In-place plan edits: ``[UPDATE_PLAN name="…"]``. Same quote tolerance
# as CREATE_CONTINUOUS. Used by ``bot/update_plan_macro.py`` for primary
# detection and by ``bot/handlers._strip_executive_markers`` to scrub
# non-executive responses.
UPDATE_PLAN_PATTERN = re.compile(
    r'\[\s*UPDATE_PLAN'
    r'\s+name\s*=\s*' + _CONTINUOUS_QUOTE_CLASS +
    r'([^"\u201C\u201D\u2018\u2019]+)' + _CONTINUOUS_QUOTE_CLASS +
    r'\s*\]',
    re.IGNORECASE | re.DOTALL,
)

# Specialist creation. Capture groups: 1 name, 2 model, 3 backend (None
# when the optional ``backend="..."`` attribute is omitted).
#   [CREATE_SPECIALIST name="reviewer" model="opus"]
#   [CREATE_SPECIALIST name="codex-pair" model="balanced" backend="codex"]
CREATE_SPECIALIST_PATTERN = re.compile(
    r'\[CREATE_SPECIALIST\s+name="([^"]+)"\s+model="([^"]+)"'
    r'(?:\s+backend="([^"]+)")?'
    r'\s*\]'
)
SPECIALIST_INSTRUCTIONS_PATTERN = re.compile(
    r'\[SPECIALIST_INSTRUCTIONS\](.*?)\[/SPECIALIST_INSTRUCTIONS\]', re.DOTALL
)

# Cross-workspace specialist request
REQUEST_PATTERN = re.compile(r'\[REQUEST\s+@(\w+):\s*(.+?)\]', re.DOTALL)

# Service restart request
RESTART_PATTERN = re.compile(r'\[RESTART\]')

# Real-time progress updates
STATUS_PATTERN = re.compile(r'\[STATUS\s+(.+?)\]')

# Outgoing image: [SEND_IMAGE path="/abs/path.png" caption="optional text"]
# Agents must emit this only on explicit user request — never proactively.
# The `caption` attribute is optional.
SEND_IMAGE_PATTERN = re.compile(
    r'\[SEND_IMAGE\s+path="([^"]+)"(?:\s+caption="([^"]*)")?\s*\]'
)

# TTS summary block: [TTS_SUMMARY]...[/TTS_SUMMARY]
# Stripped before sending to the platform — redundant recap of the response.
TTS_SUMMARY_PATTERN = re.compile(
    r'\[TTS_SUMMARY\].*?\[/TTS_SUMMARY\]', re.DOTALL
)

# Collaborative agent silent response: agent chose not to speak.
SILENT_PATTERN = re.compile(r'\[SILENT\]')

# External collaborative-group wiring (feature 003). Attribute-style payload,
# attribute order free. Emitted ONLY by the orchestrator in HQ. See
# specs/003-external-group-wiring/contracts/collab-announce.md.
COLLAB_ANNOUNCE_PATTERN = re.compile(
    r'\[COLLAB_ANNOUNCE\s+([^\]]+?)\]',
    re.DOTALL,
)
COLLAB_SETUP_COMPLETE_PATTERN = re.compile(
    r'\[COLLAB_SETUP_COMPLETE\s+([^\]]+?)\]',
    re.DOTALL,
)
COLLAB_SEND_PATTERN = re.compile(
    r'\[COLLAB_SEND\s+([^\]]+?)\]',
    re.DOTALL,
)
NOTIFY_HQ_PATTERN = re.compile(
    r'\[NOTIFY_HQ\s+([^\]]+?)\]',
    re.DOTALL,
)
# Spec 006 — orchestrator pulls recent events on demand. Handler strips
# the token from outgoing response and injects query results as a
# system-role context message for the same turn.
GET_EVENTS_PATTERN = re.compile(
    r'\[GET_EVENTS(\s+[^\]]*?)?\s*\]',
    re.DOTALL,
)
# Spec 007.1 — any non-orchestrator agent can pull archived conversations
# of itself (or another named agent) on demand. Same lifecycle pattern as
# [GET_EVENTS]: handler strips the token, queries the archive layer, and
# injects the result as system-context for the same turn.
GET_ARCHIVE_PATTERN = re.compile(
    r'\[GET_ARCHIVE(\s+[^\]]*?)?\s*\]',
    re.DOTALL,
)
_COLLAB_ATTR_PATTERN = re.compile(r'(\w+)="([^"]*)"', re.DOTALL)


def parse_collab_attrs(blob: str) -> dict:
    """Parse the inner attribute string of a [COLLAB_* ...] match into a dict."""
    return dict(_COLLAB_ATTR_PATTERN.findall(blob))


# Module-level CollabStore reference. Set once by bot startup via
# ``register_collab_store(store)``; read on each orchestrator turn to
# render the live [AVAILABLE_EXTERNAL_GROUPS] registry section. Kept
# module-level (rather than threaded through every call site) because
# ``invoke_ai`` is reached from dozens of scheduler/continuous/delegate
# code paths that have no legitimate need to know about collab state.
_collab_store_ref = None


def register_collab_store(store) -> None:
    """Register the CollabStore so the orchestrator's system prompt can
    render the live [AVAILABLE_EXTERNAL_GROUPS] section on every turn.

    Called once from ``bot.py`` at startup. Safe to call with ``None``
    to unregister (used by tests for isolation).
    """
    global _collab_store_ref
    _collab_store_ref = store


# Flow-B bootstrap prompt for ad-hoc collaborative groups (no prior
# [COLLAB_ANNOUNCE]). Fed to the freshly-registered collab agent on its
# first invocation so the first in-group message is a real AI turn, not
# a byte-identical template (SC-004). See research.md R-02.
COLLAB_BOOTSTRAP_PROMPT = (
    "You have just been added to a new Telegram group titled {chat_title!r} "
    "by user {added_by_id}. No prior announcement exists. Your job now is to: "
    "(1) greet the group briefly; "
    "(2) ask what the workspace should focus on and whether it should "
    "inherit from an existing workspace; "
    "(3) when you have captured purpose + inheritance, emit "
    "[COLLAB_SETUP_COMPLETE purpose=\"...\" inherit=\"<name-or-empty>\" "
    "inherit_memory=\"true|false\"] on its own line at the end of your reply. "
    "Until you emit that marker you remain in setup mode; do not call any "
    "other tool-ish command."
)

# Schedule a reminder: [REMIND at="2026-04-08T17:32:00+02:00" text="..."]
# or [REMIND in="2m" text="..."] or [REMIND in="1h30m" text="..." thread="903"]
# Attributes can appear in any order. The bot defaults `thread` to the agent's
# own topic so agents never need to know their own id.
REMIND_PATTERN = re.compile(r'\[REMIND\s+([^\]]+?)\s*\]')
_REMIND_ATTR_PATTERN = re.compile(r'(\w+)="([^"]*)"')
_REMIND_DURATION_PATTERN = re.compile(
    r'^(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?$'
)


def parse_remind_attrs(blob: str) -> dict:
    """Parse the inner attribute string of a [REMIND ...] match into a dict."""
    return dict(_REMIND_ATTR_PATTERN.findall(blob))


def parse_remind_when(
    at: str | None, in_: str | None, now: datetime | None = None
) -> datetime:
    """Resolve a REMIND ``at=`` / ``in=`` value to an aware UTC datetime.

    Exactly one of ``at`` or ``in_`` must be supplied. ``at`` is an ISO-8601
    string with an explicit timezone. ``in_`` is a compact duration like
    ``90s``, ``2m``, ``1h30m``, ``2d``. Past ``at`` values are tolerated up
    to 60 s before ``now`` (clock skew); anything older is rejected. ``in_``
    durations must be positive and at most 90 days.
    """
    if now is None:
        now = datetime.now(timezone.utc)
    if (at and in_) or (not at and not in_):
        raise ValueError("REMIND requires exactly one of at= or in=")
    if at:
        try:
            dt = datetime.fromisoformat(at)
        except ValueError as e:
            raise ValueError("invalid at= datetime: %s" % at) from e
        if dt.tzinfo is None:
            raise ValueError("at= must include a timezone offset")
        dt_utc = dt.astimezone(timezone.utc)
        if dt_utc < now - timedelta(seconds=60):
            raise ValueError("at= is in the past")
        return dt_utc
    # in_
    m = _REMIND_DURATION_PATTERN.match(in_.strip())
    if not m or not any(m.groups()):
        raise ValueError("invalid in= duration: %s" % in_)
    days, hours, minutes, seconds = (int(g or 0) for g in m.groups())
    delta = timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)
    if delta.total_seconds() <= 0:
        raise ValueError("in= duration must be positive")
    if delta.days > 90:
        raise ValueError("in= duration exceeds 90 days")
    return now + delta


RATE_LIMIT_KEYWORDS = [
    "rate limit", "limit reached", "hit your limit", "too many requests",
    "usage cap", "over capacity", "quota exceeded", "throttl",
]

# Transient stream / network errors that any CLI backend (Claude Code, Codex,
# OpenCode) can emit when the underlying TCP stream is disrupted — most often
# after a macOS sleep/wake cycle. They may appear on stderr, on stdout, or
# embedded in the parsed result payload; all three paths are checked and the
# invocation is retried with a fresh session.
#
# Keywords grouped by origin:
#   - Claude Code: "stream idle timeout", "partial response received"
#   - Node.js (Codex): "econnreset", "etimedout", "socket hang up",
#     "fetch failed", "network timeout"
#   - Go / OS-level (OpenCode + generic): "connection reset",
#     "connection refused", "broken pipe", "context deadline exceeded",
#     "unexpected eof"
STREAM_RETRYABLE_KEYWORDS = [
    "stream idle timeout",
    "partial response received",
    "connection reset",
    "connection refused",
    "broken pipe",
    "econnreset",
    "etimedout",
    "socket hang up",
    "fetch failed",
    "network timeout",
    "context deadline exceeded",
    "unexpected eof",
]


def _is_stream_retryable(text: str) -> bool:
    return any(kw in text for kw in STREAM_RETRYABLE_KEYWORDS)


def _normalize_backend_response(parsed_response):
    """Normalize a backend's parse_response() result into ``(text, session_id)``.

    Backends may return either a plain string (legacy) or a dict with at
    least a ``text`` key plus an optional ``session_id``. This helper hides
    the difference from the rest of the invocation pipeline.
    """
    if isinstance(parsed_response, dict):
        text = parsed_response.get("text", "") or ""
        session_id = parsed_response.get("session_id")
        return text, session_id
    return parsed_response or "", None


def _prepare_session_retry(
    agent: Agent,
    manager: AgentManager,
    security_context: InvocationSecurityContext,
) -> str:
    """Reset only a privileged persistent lane; participants stay stateless."""
    if security_context.is_participant:
        return "stateless participant lane"
    new_sid = str(uuid.uuid4())
    agent.session_id = new_sid
    agent.session_started = False
    agent.message_count = 0
    manager.save_state()
    return new_sid


# (mtime, size)-keyed cache: invalidates automatically when the on-disk
# brief changes (edits from chat commands, manual edits, `/reset`,
# migration, etc.) without needing a separate pub-sub hook. Keyed by
# absolute path. Using both mtime and size catches the edge case where a
# brief is deleted and recreated fast enough that the filesystem hands
# back the same mtime.
_instructions_cache: dict[str, tuple[float, int, str]] = {}


def _render_external_groups_block() -> str:
    """Render the live [AVAILABLE_EXTERNAL_GROUPS] section for the
    orchestrator's system prompt.

    Consults the registered CollabStore on every call (no caching) so
    newly-announced / newly-closed groups surface on the very next turn
    (SC-003). Returns an empty string when no store is registered or
    when the store has no non-closed workspaces — so the orchestrator
    prompt is unchanged for installations without external groups.
    """
    store = _collab_store_ref
    if store is None:
        return ""
    try:
        rows = store.list_for_orchestrator()
    except Exception as e:  # defensive — must not break orchestrator turns
        log.warning("list_for_orchestrator failed: %s", e)
        return ""
    if not rows:
        return ""
    lines = ["\n\n[AVAILABLE_EXTERNAL_GROUPS]"]
    for row in rows:
        lines.append(
            '- name: %s | purpose: "%s" | chat_id: %s | status: %s' % (
                row["name"],
                row["purpose"].replace('"', "'"),
                row["chat_id"],
                row["status"],
            )
        )
    lines.append("[/AVAILABLE_EXTERNAL_GROUPS]")
    return "\n".join(lines)


def _load_agent_instructions(agent: Agent) -> str:
    """Return the workspace/specialist markdown instructions, ready to append.

    The orchestrator's system prompt covers behaviour common to *all*
    workspace and specialist agents, but each individual agent also has its
    own per-agent instructions in ``agents/<name>.md`` /
    ``specialists/<name>.md``. This loader injects them into the system
    prompt at invocation time so interactive turns honour the same brief
    that scheduled runs already see. The assembled payload is cached by
    file mtime so the disk read happens once per brief edit, not once per
    turn.
    """
    if agent.agent_type == "workspace":
        path = AGENTS_DIR / (agent.name + ".md")
    elif agent.agent_type == "specialist":
        path = SPECIALISTS_DIR / (agent.name + ".md")
    else:
        return ""

    if not path.exists():
        _instructions_cache.pop(str(path), None)
        return ""

    # Continuous-task briefs created before a prompt update contain a copied
    # snapshot of CONTINUOUS_SETUP.md. Overlay the current template at runtime
    # so updater-driven session invalidation actually delivers corrected
    # lifecycle/topic instructions to existing tasks instead of resuming with
    # a permanently stale copy. Preserve only the per-task heading from the
    # generated brief; the behavioural body comes from the versioned template.
    if agent.agent_type == "workspace":
        try:
            from config import CONTINUOUS_DIR, TEMPLATES_DIR

            state_path = CONTINUOUS_DIR / agent.name / "state.json"
            setup_path = TEMPLATES_DIR / "CONTINUOUS_SETUP.md"
            if state_path.exists() and setup_path.exists():
                brief = path.read_text(encoding="utf-8").strip()
                heading = next(
                    (
                        line.strip()
                        for line in brief.splitlines()
                        if line.strip().startswith("# ")
                    ),
                    "# %s (Continuous Task)" % agent.name,
                )
                setup = setup_path.read_text(encoding="utf-8").strip()
                return "\n\n## Agent Instructions\n" + heading + "\n\n" + setup
        except (OSError, UnicodeDecodeError) as exc:
            log.warning(
                "Failed to overlay current continuous instructions for %s: %s",
                agent.name,
                exc,
            )

    try:
        stat = path.stat()
        mtime = stat.st_mtime
        size = stat.st_size
    except OSError:
        return ""

    key = str(path)
    cached = _instructions_cache.get(key)
    if cached and cached[0] == mtime and cached[1] == size:
        return cached[2]

    try:
        instructions = path.read_text().strip()
    except (OSError, UnicodeDecodeError) as e:
        log.warning("Failed to read agent instructions %s: %s", path, e)
        _instructions_cache.pop(key, None)
        return ""
    payload = "\n\n## Agent Instructions\n" + instructions if instructions else ""
    _instructions_cache[key] = (mtime, size, payload)
    return payload


def _render_active_continuous_tasks(thread_id: Any) -> str:
    """Render a short block listing continuous tasks owned by this workspace.

    Scoped by ``workspace_thread_id == thread_id`` so each workspace agent
    only sees its own tasks. Included states: ``pending``, ``running``,
    ``paused``, ``awaiting-input``, ``rate-limited`` — everything not yet
    terminal. Terminal states (``completed``, ``error``) are hidden to
    keep the prompt focused on work the agent can actually influence.

    The block is appended to the workspace/specialist system prompt at
    invocation time so the primary agent always knows which continuous
    tasks it owns, refuses to create duplicates, and routes scope changes
    through ``[UPDATE_PLAN]`` instead of ``[CREATE_CONTINUOUS]``.

    Returns the empty string when there are no active tasks so the prompt
    stays unchanged in the common case.
    """
    if thread_id in (None, "", "-"):
        return ""

    try:
        from config import CONTINUOUS_DIR
        from continuous import load_state
    except ImportError:
        return ""

    try:
        root = CONTINUOUS_DIR
        if not root.exists():
            return ""
        candidates = [
            p / "state.json" for p in root.iterdir() if p.is_dir()
        ]
    except OSError:
        return ""

    # Normalize thread_id comparison: queue entries store ints as strings
    # on some paths, so coerce both sides to a canonical form.
    def _norm(raw):
        if raw in (None, "", "-"):
            return None
        if isinstance(raw, str) and raw.lstrip("-").isdigit():
            return int(raw)
        return raw

    target = _norm(thread_id)
    # Spec 006: accept both canonical underscore and legacy hyphen/paused forms.
    # Errored and deleted tasks are excluded from "active" rendering — the
    # user sees the incident / archive notice in the dedicated topic.
    active_states = {
        "pending", "running",
        "stopped", "paused",
        "awaiting_input", "awaiting-input",
        "rate_limited", "rate-limited",
    }

    items: list[dict] = []
    for path in candidates:
        state = load_state(path)
        if not state:
            continue
        if _norm(state.get("workspace_thread_id")) != target:
            continue
        status = state.get("status") or ""
        if status not in active_states:
            continue
        items.append(state)

    if not items:
        return ""

    # Stable ordering: by task name so successive invocations produce the
    # same prompt suffix (avoids cache churn and diff noise).
    items.sort(key=lambda s: (s.get("name") or "").lower())

    lines: list[str] = [
        "",
        "## Active continuous tasks in this workspace",
        "",
        "You own the following continuous tasks right now. When the user",
        "discusses any of them — scope, direction, status, the next move —",
        "talk about and MODIFY these in place. Do NOT create a new task",
        "with overlapping scope. To change objective, success criteria,",
        "constraints, checkpoint policy, or context of an existing task,",
        "emit `[UPDATE_PLAN name=\"<slug>\"]` followed by a partial",
        "`[CONTINUOUS_PROGRAM]` block — never `[CREATE_CONTINUOUS]`.",
        "",
        "If the user replies while a task is `awaiting-input`, treat the",
        "reply as an answer to that task's pending question and resume",
        "(`[RESUME_TASK name=\"<slug>\"]` after updating state, or let the",
        "scheduler pick it up). Do not start a fresh setup interview.",
        "",
    ]
    for state in items:
        name = state.get("name") or "?"
        status = state.get("status") or "?"
        program = state.get("program") or {}
        objective = (program.get("objective") or "").strip()
        policy = program.get("checkpoint_policy") or "on-demand"
        next_step = state.get("next_step") or {}
        step_num = next_step.get("number")
        step_desc = (next_step.get("description") or "").strip()
        awaiting = (state.get("awaiting_question") or "").strip()

        lines.append("### `%s` — status: %s" % (name, status))
        if objective:
            lines.append("- Objective: %s" % _shorten(objective, 180))
        lines.append("- Checkpoint policy: `%s`" % policy)
        if step_num is not None:
            lines.append(
                "- Next step #%s: %s"
                % (step_num, _shorten(step_desc, 140) or "(none planned)")
            )
        if awaiting:
            lines.append("- Awaiting question: %s" % _shorten(awaiting, 240))
        lines.append("- Plan file: `data/continuous/%s/plan.md`" % name)
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _shorten(s: str, max_chars: int) -> str:
    s = (s or "").strip()
    if len(s) <= max_chars:
        return s
    return s[: max_chars - 1] + "…"


def _agent_model_role(agent: Agent) -> str:
    """Map an agent to the role key used by ``models.yaml`` defaults."""
    if agent.name == "robyx":
        return "orchestrator"
    if agent.agent_type == "specialist":
        return "specialist"
    return "workspace"


def _backend_short_name(backend: AIBackend) -> str:
    """Return the short config key for a backend instance.

    Mirrors :func:`bot.model_preferences.get_backend_key` but kept local to
    avoid a circular import; both helpers must agree on the same short
    keys (``claude`` / ``codex`` / ``opencode``) used by ``[CREATE_WORKSPACE
    ... backend="…"]`` and ``models.yaml``.
    """
    name_attr = getattr(backend, "name", "") or ""
    first = name_attr.split()[0].strip().lower() if name_attr else ""
    if first in ("claude", "codex", "opencode"):
        return first
    cls_name = backend.__class__.__name__.lower()
    if cls_name.endswith("backend"):
        cls_name = cls_name[:-7]
    return cls_name


def _is_rate_limited(text: str) -> bool:
    """Substring match on CLI error/diagnostic text.

    Intended for stderr / known-error payloads only. Never call this on
    free-form assistant output — keyword substrings ("rate limit",
    "limit reached", "throttl") regularly appear in legitimate AI
    responses, especially when the agent is discussing rate-limit code
    in this very repository.
    """
    return any(kw in text.lower() for kw in RATE_LIMIT_KEYWORDS)


def _classify_error(combined: str, err: str, out: str) -> str:
    # Prefer stderr for keyword classification. The non-streaming branch
    # builds ``combined = (stdout + " " + stderr).lower()`` — including
    # stdout means assistant content (which for some backends is just the
    # parsed text) leaks into the keyword test and produces false
    # positives (the most common one being "rate limit" matched against
    # an agent response that merely *discusses* rate limits). Fall back
    # to combined only when stderr is empty (some CLIs print errors to
    # stdout).
    haystack = (err if err else combined).lower()
    if _is_rate_limited(haystack):
        return STRINGS["rate_limited"]
    if "network" in haystack or "connection" in haystack or "timeout" in haystack:
        return STRINGS["network_error"]
    if "permission" in haystack or "denied" in haystack:
        return STRINGS["permission_denied"]
    if "session" in haystack and ("not found" in haystack or "invalid" in haystack):
        return STRINGS["session_expired"]
    detail = err or out or "unknown"
    return STRINGS["ai_error"] % detail[:300]


async def _write_stdin_payload(proc, payload: bytes | None) -> None:
    """Write an optional stdin payload to a spawned subprocess."""
    if payload is None or proc.stdin is None:
        return

    write_result = proc.stdin.write(payload)
    if inspect.isawaitable(write_result):
        await write_result
    await proc.stdin.drain()
    close_result = proc.stdin.close()
    if inspect.isawaitable(close_result):
        await close_result
    wait_closed = getattr(proc.stdin, "wait_closed", None)
    if callable(wait_closed):
        await wait_closed()


async def invoke_ai(
    agent: Agent,
    message: str,
    chat_id: int,
    platform,
    manager: AgentManager,
    backend: AIBackend,
    is_orchestrator_call: bool = False,
    model: str | None = None,
    _retry: int = 0,
    thread_id: int | None = None,
    *,
    security_context: InvocationSecurityContext,
) -> str:
    """Invoke under a shared lease so updates cannot race state writes."""
    try:
        async with get_maintenance_gate().shared():
            return await _invoke_ai_with_maintenance_lease(
                agent,
                message,
                chat_id,
                platform,
                manager,
                backend,
                is_orchestrator_call,
                model,
                _retry,
                thread_id,
                security_context=security_context,
            )
    except MaintenanceActiveError:
        return MAINTENANCE_MESSAGE


async def _invoke_ai_with_maintenance_lease(
    agent: Agent,
    message: str,
    chat_id: int,
    platform,
    manager: AgentManager,
    backend: AIBackend,
    is_orchestrator_call: bool = False,
    model: str | None = None,
    _retry: int = 0,
    thread_id: int | None = None,
    *,
    security_context: InvocationSecurityContext,
) -> str:
    """Invoke the AI CLI with session persistence, keep-alive, and per-agent locking.

    *model* may be a semantic alias (``fast``/``balanced``/``powerful``), an
    explicit backend model id, or ``None`` (in which case the agent's own
    preference and the role default from ``models.yaml`` are consulted).

    If the agent is currently busy with a running subprocess, the running
    process is interrupted (SIGTERM → SIGKILL) so the user's message is
    processed immediately instead of queuing behind the lock.
    """
    if security_context.is_participant and COLLAB_PARTICIPANT_POLICY == "disabled":
        return STRINGS["collab_participant_disabled"]

    # A participant may replace another participant turn, but must never be
    # able to interrupt an executive/system process.  Executive/system turns
    # retain the existing priority behaviour and may interrupt either lane.
    if agent.busy and agent.running_proc is not None:
        running_profile = getattr(agent, "running_profile", None)
        if (
            security_context.is_participant
            and running_profile != ExecutionProfile.PARTICIPANT_READ_ONLY.value
        ):
            log.warning(
                "Participant turn refused while privileged agent [%s] is busy",
                agent.name,
            )
            return STRINGS["collab_participant_agent_busy"]
        log.info(
            "Interrupting agent [%s] (PID %d) for user message",
            agent.name, agent.running_proc.pid,
        )
        await agent.interrupt()

    async with agent.lock:
        return await _invoke_ai_locked(
            agent, message, chat_id, platform, manager, backend,
            is_orchestrator_call, model, _retry, thread_id, security_context,
        )


async def _invoke_ai_locked(
    agent, message, chat_id, platform, manager, backend,
    is_orchestrator_call, model, _retry, thread_id,
    security_context=EXECUTIVE_INVOCATION,
):
    # Per-agent backend override. The caller passes the global default; if
    # this agent pinned itself to a different backend at creation time
    # (``[CREATE_WORKSPACE ... backend="codex"]``) we swap to that one for
    # the rest of the invocation. On lookup failure we keep the supplied
    # default rather than fail the turn — the user gets *some* answer
    # instead of a hard error every time the configured CLI is missing.
    if agent.backend and agent.backend != _backend_short_name(backend):
        try:
            backend = get_or_create_backend(agent.backend)
        except (ValueError, FileNotFoundError) as exc:
            log.error(
                "Agent [%s] requested backend '%s' but it is unavailable (%s) — "
                "falling back to global default '%s'",
                agent.name, agent.backend, exc, _backend_short_name(backend),
            )

    # Resolve the actual model id to pass to the backend. Caller-provided
    # value wins; otherwise we use the agent's stored preference; otherwise
    # the role default from models.yaml.
    role = _agent_model_role(agent)
    effective_model = resolve_model_preference(model or agent.model, backend, role=role)

    # Determine system prompt
    system_prompt = None
    if agent.name == "robyx":
        system_prompt = ROBYX_SYSTEM_PROMPT + _render_external_groups_block()
    elif agent.collab_workspace_id:
        system_prompt = COLLABORATIVE_AGENT_SYSTEM_PROMPT
        system_prompt = system_prompt + _load_agent_instructions(agent)
    elif manager.focused_agent == agent.name:
        # The focus prompt tells the agent to act as "the agent described in
        # your instructions", so those instructions must be part of it.
        system_prompt = FOCUSED_AGENT_SYSTEM_PROMPT + _load_agent_instructions(agent)
    elif agent.agent_type in ("workspace", "specialist"):
        system_prompt = WORKSPACE_AGENT_SYSTEM_PROMPT
        system_prompt = system_prompt + _load_agent_instructions(agent)
        # Inject the workspace-scoped list of active continuous tasks so
        # the agent knows what it owns before it decides whether to create
        # a new task, update an existing plan, or answer a mid-task reply.
        system_prompt = system_prompt + _render_active_continuous_tasks(
            agent.thread_id,
        )

    # Instance-owned rules (e-mail policy and similar) apply to every agent.
    # The stricter unattended section is added whenever the owner is not the
    # one driving this turn.
    unattended = (
        security_context.profile != ExecutionProfile.EXECUTIVE
        or (
            security_context.actor_id is not None
            and str(security_context.actor_id) != str(OWNER_ID)
        )
    )
    system_prompt = operator_prompt(system_prompt, unattended=unattended)

    # Tell the agent where the files it attaches or uploads go. Participant
    # turns are read-only and get no file folder. Placed before the memory
    # context so the size guard below, which clips from the end, keeps it.
    if system_prompt and not security_context.is_participant:
        files_block = agent_files_prompt_block(agent.name)
        if files_block:
            system_prompt = system_prompt + "\n\n" + files_block

    # Inject memory context and management instructions. Participant turns are
    # read-only, so do not tell them to mutate persistent memory.
    if system_prompt:
        memory_ctx = build_memory_context(agent.name, agent.agent_type, agent.work_dir)
        memory_instr = (
            "" if security_context.is_participant
            else get_memory_instructions(agent.name, agent.agent_type, agent.work_dir)
        )
        system_prompt = system_prompt + memory_ctx + "\n\n" + memory_instr

        # Guard against runaway system prompts. Warn at 30 000 words
        # (~40k tokens) and hard-truncate above 50 000 words — beyond
        # that the context window is effectively consumed before the
        # user's message even arrives. Truncation clips from the end
        # (memory context is appended last) and stamps a visible
        # marker so the agent can see that content was dropped.
        _prompt_words = system_prompt.split()
        if len(_prompt_words) > 50_000:
            keep = _prompt_words[:50_000]
            system_prompt = (
                " ".join(keep)
                + "\n\n[... system prompt truncated at 50 000 words"
                + " (was %d). Archive memory or trim agent instructions. ...]"
                % len(_prompt_words)
            )
            log.error(
                "System prompt for %s truncated: %d → 50 000 words. "
                "Agent instructions + memory must be reduced.",
                agent.name, len(_prompt_words),
            )
        elif len(_prompt_words) > 30_000:
            log.warning(
                "System prompt for %s is very large (%d words, ~%dk tokens). "
                "Consider trimming agent instructions or archiving memory.",
                agent.name, len(_prompt_words), int(len(_prompt_words) * 1.3 / 1000),
            )

    # Build command. Only reuse a stored session id if the backend can
    # actually consume it — Robyx stores a UUID per agent for its own
    # bookkeeping, but some backends (e.g. OpenCode) require their own id
    # format and would reject ours.
    session_id = None
    if (
        not security_context.is_participant
        and backend.supports_sessions()
        and backend.can_resume_session(agent.session_id)
    ):
        session_id = agent.session_id
    is_resume = bool(session_id and (agent.session_started or agent.message_count > 0))

    try:
        invocation = backend.build_invocation(
            message=message,
            session_id=session_id,
            system_prompt=system_prompt,
            model=effective_model,
            work_dir=agent.work_dir,
            is_resume=is_resume,
            security_context=security_context,
        )
        if security_context.is_participant:
            await _ensure_participant_backend_supported(
                backend,
                env_overrides=invocation.env_overrides,
            )
    except UnsupportedExecutionProfile as exc:
        log.error(
            "Participant execution refused for agent [%s] on %s: %s",
            agent.name, backend.name, exc,
        )
        return STRINGS["collab_participant_backend_unsupported"]

    cmd = invocation.argv
    structured_agenda = (
        uses_agenda_replies(agent.name)
        and _backend_short_name(backend) == "claude"
        and not security_context.is_participant
    )
    if structured_agenda:
        cmd = [
            cmd[0],
            "--json-schema", json.dumps(agenda_reply.schema(message or "")),
            *cmd[1:],
        ]
    stdin_payload = backend.command_stdin_payload(message)

    log.info(
        "Invoking %s for [%s] with model %s profile=%s (chars=%d)",
        backend.name, agent.name, effective_model, security_context.profile.value,
        len(message or ""),
    )
    agent.busy = True
    agent.running_profile = security_context.profile.value

    effective_thread_id = thread_id

    # Note: the Telegram typing indicator is driven from handlers.py by a
    # continuous loop that runs from message receipt until the response is
    # delivered, so this function no longer needs its own keep-alive.

    # Pre-declare so the finally block can always reference it without
    # guessing whether the try reached the create_task call.
    heartbeat_task: asyncio.Task | None = None
    try:
        from runtime_supervisor import get_runtime_supervisor
        supervisor = get_runtime_supervisor()
        supervisor.reject_if_closing()
        # start_new_session=True places the CLI in its own process group so
        # interrupt() can signal the whole tree via os.killpg — otherwise
        # grandchildren (a node worker spawned by the CLI, etc.) are left
        # behind when the immediate child receives SIGTERM.
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE if stdin_payload is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=agent.work_dir,
            limit=1024 * 1024,
            start_new_session=sys.platform != "win32",
            env=_scrubbed_child_env(invocation.env_overrides),
        )
        agent.running_proc = proc
        try:
            supervisor.track_process(
                proc,
                owner="interactive:%s" % agent.name,
                process_group=sys.platform != "win32",
            )
        except RuntimeError:
            # Shutdown may begin while create_subprocess_exec is yielding.
            # track_process has already signalled the isolated child group;
            # reap the immediate child before refusing the invocation.
            await supervisor.terminate_process(proc, grace_seconds=2.0)
            raise

        # Heartbeat watchdog: periodic log line while the subprocess runs,
        # so operators scrolling bot.log can see "agent X still working at
        # minute N" instead of a silent gap. Does NOT bother the user —
        # the typing indicator already covers user-facing liveness.
        _hb_start = asyncio.get_event_loop().time()

        async def _heartbeat():
            try:
                while True:
                    await asyncio.sleep(60)
                    elapsed = asyncio.get_event_loop().time() - _hb_start
                    log.info(
                        "Agent [%s] still running (PID %d, %.0fs elapsed)",
                        agent.name, proc.pid, elapsed,
                    )
            except asyncio.CancelledError:
                pass

        heartbeat_task = supervisor.spawn(
            _heartbeat(),
            name="agent_heartbeat:%s:%s" % (agent.name, proc.pid),
        )

        backend_session_id: str | None = None
        if backend.supports_streaming():
            await _write_stdin_payload(proc, stdin_payload)
            text = await _read_stream(
                proc, platform, chat_id, effective_thread_id, backend,
                relay_status=not security_context.is_participant and not structured_agenda,
                structured_agenda=structured_agenda,
            )
        else:
            if stdin_payload is not None:
                stdout, stderr = await asyncio.wait_for(
                    proc.communicate(input=stdin_payload),
                    timeout=AI_TIMEOUT,
                )
            else:
                stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=AI_TIMEOUT)
            out = stdout.decode().strip()
            err = stderr.decode().strip()
            combined = (out + " " + err).lower()
            # On failures stderr is authoritative. Stdout can contain a
            # perfectly valid assistant response discussing these phrases;
            # scanning it when stderr exists causes silent duplicate turns.
            diagnostic = err.lower() if err else out.lower()

            if proc.returncode != 0:
                if agent.interrupted:
                    log.info("Agent [%s] interrupted by user", agent.name)
                    return None
                log.error(
                    "%s error for [%s] (rc=%d, stderr_len=%d, stdout_len=%d)",
                    backend.name, agent.name, proc.returncode, len(err), len(out),
                )
                session_collision = "already in use" in diagnostic
                stream_retryable = _is_stream_retryable(diagnostic)
                if (session_collision or stream_retryable) and _retry < MAX_AI_RETRIES:
                    new_sid = _prepare_session_retry(agent, manager, security_context)
                    reason = "session collision" if session_collision else "transient stream error"
                    log.warning(
                        "Retryable backend error for [%s] (%s): id=%s → regenerating as %s, retry %d/%d",
                        agent.name, reason, agent.session_id, new_sid, _retry + 1, MAX_AI_RETRIES,
                    )
                    if supervisor.process_tree_alive(proc):
                        retired = await supervisor.terminate_process(
                            proc,
                            grace_seconds=2.0,
                        )
                    else:
                        retired = supervisor.untrack_process(proc)
                    if not retired:
                        return STRINGS["ai_error"] % "previous process tree did not stop"
                    agent.running_proc = None
                    agent.busy = False
                    await asyncio.sleep(min(2 ** _retry, 16))
                    return await _invoke_ai_locked(
                        agent, message, chat_id, platform, manager, backend,
                        is_orchestrator_call, model, _retry + 1, thread_id,
                        security_context,
                    )
                return _classify_error(combined, err, out)

            if not out:
                return STRINGS["ai_no_response"]

            parsed_response = backend.parse_response(out, proc.returncode)
            text, backend_session_id = _normalize_backend_response(parsed_response)

        # Handle streaming errors (returned as None)
        if text is None:
            if agent.interrupted:
                log.info("Agent [%s] interrupted by user (streaming)", agent.name)
                return None
            stderr_data = await proc.stderr.read()
            err = stderr_data.decode().strip() if stderr_data else ""
            combined = err.lower()
            if proc.returncode != 0:
                log.error(
                    "%s error for [%s] (rc=%d, stderr_len=%d)",
                    backend.name, agent.name, proc.returncode, len(err),
                )
                session_collision = "already in use" in combined
                stream_retryable = _is_stream_retryable(combined)
                if (session_collision or stream_retryable) and _retry < MAX_AI_RETRIES:
                    new_sid = _prepare_session_retry(agent, manager, security_context)
                    reason = "session collision" if session_collision else "transient stream error"
                    log.warning(
                        "Retryable streaming error for [%s] (%s): id=%s → regenerating as %s, retry %d/%d",
                        agent.name, reason, agent.session_id, new_sid, _retry + 1, MAX_AI_RETRIES,
                    )
                    if supervisor.process_tree_alive(proc):
                        retired = await supervisor.terminate_process(
                            proc,
                            grace_seconds=2.0,
                        )
                    else:
                        retired = supervisor.untrack_process(proc)
                    if not retired:
                        return STRINGS["ai_error"] % "previous process tree did not stop"
                    agent.running_proc = None
                    agent.busy = False
                    await asyncio.sleep(min(2 ** _retry, 16))
                    return await _invoke_ai_locked(
                        agent, message, chat_id, platform, manager, backend,
                        is_orchestrator_call, model, _retry + 1, thread_id,
                        security_context,
                    )
                return _classify_error(combined, err, "")
            return STRINGS["ai_no_response"]

        if not text:
            return STRINGS["ai_empty"]
        # Never infer transport failures or rate limits from successful
        # assistant content. Failure-path diagnostics are classified from
        # stderr (or failure stdout when stderr is empty) above.

        # If the backend handed us a native session id (e.g. OpenCode's
        # ``ses_…``), persist it so the next turn can resume the
        # conversation server-side.
        if (
            invocation.persist_session
            and backend_session_id
            and backend_session_id != agent.session_id
        ):
            agent.session_id = backend_session_id

        if invocation.persist_session:
            agent.last_used = time.time()
            agent.message_count += 1
            agent.session_started = True
            manager.save_state()

        # Spec 007.1 — conversation archive. Log this turn so /clear can
        # produce a markdown transcript before resetting the session.
        # Orchestrator turns are intentionally excluded by design — the HQ
        # agent needs full cross-session context. The
        # log call is defensive (swallows all exceptions) so a failure
        # never breaks message delivery.
        if not is_orchestrator_call and agent.agent_type != "orchestrator":
            try:
                from conversations import append_turn
                append_turn(
                    agent.name,
                    user_text=message,
                    agent_text=text,
                    platform=getattr(platform, "__class__", type(platform)).__name__,
                )
            except Exception:
                # append_turn is already defensive; this is belt-and-braces.
                pass
        return text

    except AIIdleTimeout as exc:
        log.error(
            "AI %s timeout for [%s] after %ds",
            exc.kind, agent.name, exc.elapsed,
        )
        if exc.kind == "idle":
            return STRINGS["ai_idle_timeout"] % exc.elapsed
        return STRINGS["ai_timeout"] % exc.elapsed
    except asyncio.TimeoutError:
        log.error("AI timeout for [%s]", agent.name)
        return STRINGS["ai_timeout"] % AI_TIMEOUT
    except (OSError, RuntimeError) as e:
        log.error("AI exception for [%s]: %s", agent.name, e, exc_info=True)
        return STRINGS["ai_error"] % str(e)
    finally:
        if heartbeat_task is not None:
            heartbeat_task.cancel()
        tree_stopped = agent.running_proc is None
        try:
            if agent.running_proc is not None:
                from runtime_supervisor import get_runtime_supervisor
                supervisor = get_runtime_supervisor()
                if supervisor.process_tree_alive(agent.running_proc):
                    # Handler cancellation, transport shutdown, and unusual
                    # backend failures must not detach an active CLI tree. The
                    # group can remain alive after its direct leader exits.
                    tree_stopped = await supervisor.terminate_process(
                        agent.running_proc, grace_seconds=2.0,
                    )
                else:
                    tree_stopped = supervisor.untrack_process(agent.running_proc)
        except Exception:
            log.debug("orphan_tracker cleanup failed", exc_info=True)
            tree_stopped = False
        if tree_stopped:
            agent.busy = False
            agent.interrupted = False
            agent.running_proc = None
            agent.running_profile = None
        else:
            agent.busy = True
            log.error(
                "Agent [%s] process tree could not be reaped; preserving busy evidence",
                agent.name,
            )


async def _read_stream(
    proc, platform, chat_id, effective_thread_id, backend, *, relay_status=True,
    structured_agenda=False,
):
    """Read stream-json stdout line by line, relay [STATUS ...] in real time.

    Returns the final result text (with STATUS patterns stripped),
    or None if no result event was found.
    """
    result_text = None
    sent_statuses = set()

    async def _send_status(msg):
        if msg in sent_statuses:
            return
        sent_statuses.add(msg)
        try:
            await platform.send_message(
                chat_id=chat_id,
                text=msg,
                thread_id=effective_thread_id,
                parse_mode="markdown",
            )
        except Exception as e:
            log.warning("Failed to send status update: %s", e)
            return
        # Telegram clears the typing indicator the moment any outgoing
        # message lands. Re-assert it immediately so the user keeps
        # seeing "writing..." while the agent continues to work between
        # status updates — without this, every STATUS leaves up to one
        # full keep-alive interval (~3s) of silent dead air.
        try:
            await platform.send_typing(chat_id, effective_thread_id)
        except Exception:
            pass

    # Liveness is idle-based: as long as the subprocess keeps emitting
    # stream-json lines we consider it alive and reset the timer at every
    # readline. The hard deadline is a safety net for truly runaway
    # processes — the typical long R&D run should never hit it because it
    # keeps producing output.
    deadline = asyncio.get_event_loop().time() + AI_TIMEOUT

    while True:
        now = asyncio.get_event_loop().time()
        if now >= deadline:
            raise AIIdleTimeout("hard_cap", elapsed=AI_TIMEOUT)

        idle_budget = min(AI_IDLE_TIMEOUT, deadline - now)
        try:
            line = await asyncio.wait_for(proc.stdout.readline(), timeout=idle_budget)
        except asyncio.TimeoutError:
            raise AIIdleTimeout("idle", elapsed=AI_IDLE_TIMEOUT)

        if not line:
            break

        line_str = line.decode().strip()
        if not line_str:
            continue

        try:
            event = json.loads(line_str)
        except json.JSONDecodeError:
            continue

        event_type = event.get("type", "")

        # Relay STATUS patterns from assistant text blocks in real time
        if event_type == "assistant" and relay_status:
            msg = event.get("message", {})
            content_blocks = msg.get("content", []) if isinstance(msg, dict) else []
            for block in content_blocks:
                if isinstance(block, dict) and block.get("type") == "text":
                    text = block.get("text", "")
                    for match in STATUS_PATTERN.finditer(text):
                        await _send_status("_%s_" % match.group(1).strip())

        elif event_type == "result":
            result_text = event.get("result", "") or ""
            if structured_agenda and not event.get("is_error"):
                try:
                    result_text = agenda_reply.render(event["structured_output"])
                except (KeyError, TypeError, AttributeError, ValueError):
                    log.warning("Agenda reply missing valid structured output")
                    result_text = agenda_reply.FALLBACK_TEXT

    await proc.wait()

    if result_text is None:
        return None

    # Strip STATUS patterns from final response
    result_text = STATUS_PATTERN.sub("", result_text).strip()
    result_text = re.sub(r'\n{3,}', '\n\n', result_text)
    return result_text


# ── Response pattern handlers ──

async def handle_delegations(response, chat_id, platform, manager, backend, thread_id=None):
    """Parse orchestrator response for [DELEGATE @agent: task] patterns."""
    delegations = list(DELEGATION_PATTERN.finditer(response))
    if not delegations:
        return response

    clean_response = DELEGATION_PATTERN.sub("", response).strip()
    results = []

    for match in delegations:
        target_name = match.group(1).lower()
        task = match.group(2).strip()

        target = manager.get(target_name)
        if not target:
            results.append(STRINGS["delegation_agent_missing"] % target_name)
            continue

        log.info("Delegation: robyx -> %s: %s...", target_name, task[:80])
        try:
            await platform.send_message(
                chat_id=chat_id,
                text=STRINGS["delegation_sent"] % (target_name, task[:200]),
                thread_id=thread_id,
                parse_mode="markdown",
            )
        except Exception:
            pass

        delegate_response = await invoke_ai(
            target, task, chat_id, platform, manager, backend, thread_id=thread_id,
            security_context=EXECUTIVE_INVOCATION,
        )
        manager.save_state()
        if delegate_response is not None:
            results.append(STRINGS["delegation_result"] % (target_name, delegate_response))

    parts = [p for p in [clean_response] + results if p]
    return "\n\n---\n\n".join(parts)


async def handle_focus_commands(response, chat_id, platform, manager, thread_id=None):
    """Parse response for [FOCUS @agent] or [FOCUS off]."""
    if FOCUS_OFF_PATTERN.search(response):
        old_focus = manager.focused_agent
        manager.clear_focus()
        clean = FOCUS_OFF_PATTERN.sub("", response).strip()
        log.info("Focus OFF (was: %s)", old_focus)
        try:
            await platform.send_message(
                chat_id=chat_id,
                text=STRINGS["focus_off"],
                thread_id=thread_id,
                parse_mode="markdown",
            )
        except Exception:
            pass
        return clean

    focus_match = FOCUS_PATTERN.search(response)
    if focus_match:
        target_name = focus_match.group(1).lower()
        clean = FOCUS_PATTERN.sub("", response).strip()

        target = manager.get(target_name)
        if target:
            manager.set_focus(target_name)
            log.info("Focus ON: %s", target_name)
            try:
                await platform.send_message(
                    chat_id=chat_id,
                    text=STRINGS["focus_on"] % (target_name, target_name),
                    thread_id=thread_id,
                    parse_mode="markdown",
                )
            except Exception:
                pass
        else:
            try:
                await platform.send_message(
                    chat_id=chat_id,
                    text=STRINGS["agent_not_found"] % target_name,
                    thread_id=thread_id,
                    parse_mode="markdown",
                )
            except Exception:
                pass
        return clean

    return response


async def handle_specialist_requests(response, chat_id, platform, manager, backend, requesting_agent, thread_id=None):
    """Parse workspace agent response for [REQUEST @specialist: task] patterns."""
    requests = list(REQUEST_PATTERN.finditer(response))
    if not requests:
        return response

    clean_response = REQUEST_PATTERN.sub("", response).strip()
    results = []

    for match in requests:
        specialist_name = match.group(1).lower()
        task = match.group(2).strip()

        specialist = manager.get(specialist_name)
        if not specialist or specialist.agent_type != "specialist":
            results.append("Specialist *%s* not found." % specialist_name)
            continue

        log.info("Specialist request: %s -> %s: %s...", requesting_agent.name, specialist_name, task[:80])
        try:
            await platform.send_message(
                chat_id=chat_id,
                text="Requesting *%s*: _%s_" % (specialist_name, task[:200]),
                thread_id=thread_id,
                parse_mode="markdown",
            )
        except Exception:
            pass

        contextualized_task = "Request from workspace '%s': %s" % (requesting_agent.name, task)
        specialist_response = await invoke_ai(
            specialist, contextualized_task, chat_id, platform, manager, backend,
            thread_id=thread_id, security_context=EXECUTIVE_INVOCATION,
        )
        manager.save_state()
        if specialist_response is not None:
            results.append("*%s*:\n%s" % (specialist_name, specialist_response))

    parts = [p for p in [clean_response] + results if p]
    return "\n\n---\n\n".join(parts)


def split_message(text: str, max_len: int = MAX_MESSAGE_LEN) -> list[str]:
    if len(text) <= max_len:
        return [text]
    chunks = []
    while text:
        if len(text) <= max_len:
            chunks.append(text)
            break
        split_at = text.rfind("\n", 0, max_len)
        if split_at < max_len // 2:
            split_at = text.rfind(" ", 0, max_len)
        if split_at < max_len // 2:
            split_at = max_len
        chunks.append(text[:split_at])
        text = text[split_at:].lstrip()
    return chunks
