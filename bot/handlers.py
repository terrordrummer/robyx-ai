"""Robyx — Command and message handlers (platform-agnostic)."""

import asyncio
import functools
import logging
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

from agents import AgentManager, format_age
from ai_backend import AIBackend
from operator_instructions import uses_agenda_replies
from ai_invoke import (
    COLLAB_ANNOUNCE_PATTERN,
    COLLAB_BOOTSTRAP_PROMPT,
    COLLAB_SEND_PATTERN,
    COLLAB_SETUP_COMPLETE_PATTERN,
    CREATE_WORKSPACE_PATTERN,
    AGENT_INSTRUCTIONS_PATTERN,
    CLOSE_WORKSPACE_PATTERN,
    CREATE_CONTINUOUS_PATTERN,
    CONTINUOUS_PROGRAM_PATTERN,
    UPDATE_PLAN_PATTERN,
    CREATE_SPECIALIST_PATTERN,
    FOCUS_OFF_PATTERN,
    FOCUS_PATTERN,
    GET_ARCHIVE_PATTERN,
    GET_EVENTS_PATTERN,
    NOTIFY_HQ_PATTERN,
    REMIND_PATTERN,
    RESTART_PATTERN,
    SEND_IMAGE_PATTERN,
    SILENT_PATTERN,
    SPECIALIST_INSTRUCTIONS_PATTERN,
    TTS_SUMMARY_PATTERN,
    handle_delegations,
    handle_focus_commands,
    handle_specialist_requests,
    invoke_ai,
    parse_collab_attrs,
    parse_remind_attrs,
    parse_remind_when,
    split_message,
)
from continuous_macro import (
    ApplyContext,
    apply_continuous_macros,
    extract_continuous_macros,
    strip_control_tokens_for_user,
)
from lifecycle_macros import (
    DispatchContext as LifecycleDispatchContext,
    handle_lifecycle_macros,
    parse_lifecycle_macros,
    substitute_macros as substitute_lifecycle_macros,
)
from maintenance import (
    MAINTENANCE_MESSAGE,
    MaintenanceActiveError,
    get_maintenance_gate,
)
from update_plan_macro import (
    UpdatePlanContext,
    apply_update_plan_macros,
)


_EXECUTIVE_MARKERS = (
    ("FOCUS_OFF", FOCUS_OFF_PATTERN),
    ("FOCUS", FOCUS_PATTERN),
    ("RESTART", RESTART_PATTERN),
    ("CREATE_WORKSPACE", CREATE_WORKSPACE_PATTERN),
    ("AGENT_INSTRUCTIONS", AGENT_INSTRUCTIONS_PATTERN),
    ("CLOSE_WORKSPACE", CLOSE_WORKSPACE_PATTERN),
    ("CREATE_CONTINUOUS", CREATE_CONTINUOUS_PATTERN),
    ("CONTINUOUS_PROGRAM", CONTINUOUS_PROGRAM_PATTERN),
    ("UPDATE_PLAN", UPDATE_PLAN_PATTERN),
    ("CREATE_SPECIALIST", CREATE_SPECIALIST_PATTERN),
    ("SPECIALIST_INSTRUCTIONS", SPECIALIST_INSTRUCTIONS_PATTERN),
    ("SEND_IMAGE", SEND_IMAGE_PATTERN),
    ("REMIND", REMIND_PATTERN),
    ("COLLAB_ANNOUNCE", COLLAB_ANNOUNCE_PATTERN),
    ("COLLAB_SEND", COLLAB_SEND_PATTERN),
    ("COLLAB_SETUP_COMPLETE", COLLAB_SETUP_COMPLETE_PATTERN),
    ("NOTIFY_HQ", NOTIFY_HQ_PATTERN),
    ("GET_EVENTS", GET_EVENTS_PATTERN),
    ("GET_ARCHIVE", GET_ARCHIVE_PATTERN),
)

_COLLAB_ALLOWED_MARKERS = {
    "SEND_IMAGE",
    "REMIND",
    "COLLAB_SETUP_COMPLETE",
    "NOTIFY_HQ",
}


def _strip_executive_markers(response: str, agent_name: str) -> str:
    """Remove every system-level command marker from ``response``.

    Used when the originating message lacks executive authorization
    (e.g. PARTICIPANT in a collab workspace). Logs each marker dropped
    so prompt-injection attempts surface in the bot log.

    Note on quote-variant tolerance: the patterns consumed here are the
    same ones used by the primary dispatcher in ``ai_invoke`` /
    ``continuous_macro`` / ``update_plan_macro``. That means this
    stripper matches exactly what the executive-authorized path would
    match — no more, no less. In particular:

    * ``CREATE_CONTINUOUS`` and ``UPDATE_PLAN`` tolerate ASCII and
      typographic quotes (their authors are noisy workspace agents).
    * ``CREATE_WORKSPACE`` / ``CLOSE_WORKSPACE`` / ``CREATE_SPECIALIST``
      etc. accept only ASCII double quotes (their author is the
      orchestrator, prompted to emit strict quotes). A marker that
      wouldn't fire the executive path can't leak authority if we
      don't strip it either — it just passes through as harmless text.
    """
    if not response:
        return response
    for label, pattern in _EXECUTIVE_MARKERS:
        if pattern.search(response):
            log.warning(
                "Dropped [%s] marker from non-executive response by [%s]",
                label, agent_name,
            )
            response = pattern.sub("", response)
    return re.sub(r"\n{3,}", "\n\n", response).strip()


def _strip_collab_cross_workspace_markers(response: str, agent_name: str) -> str:
    """Remove markers whose authority cannot be scoped to an external chat.

    Owners/operators may execute code inside the collaborative agent's own
    work directory, and may use the four explicitly supported chat-local
    actions above.  Workspace creation, lifecycle, archive/event reads and
    global focus/restart actions are HQ control-plane operations.  A
    collaborative agent has no HQ ``thread_id`` and must never fall back to
    the orchestrator tenant when dispatching them.
    """
    if not response:
        return response

    continuous_requested = bool(extract_continuous_macros(response)[1])
    for label, pattern in _EXECUTIVE_MARKERS:
        if label in _COLLAB_ALLOWED_MARKERS:
            continue
        if pattern.search(response):
            log.warning(
                "Dropped [%s] cross-workspace marker from collaborative "
                "response by [%s]",
                label,
                agent_name,
            )
            response = pattern.sub("", response)

    # Continuous/update-plan token grammars include paired blocks and quote
    # variants that are deliberately broader than the legacy regex aliases.
    response = strip_control_tokens_for_user(response)

    lifecycle = parse_lifecycle_macros(response)
    if lifecycle:
        log.warning(
            "Dropped %d lifecycle marker(s) from collaborative response by [%s]",
            len(lifecycle),
            agent_name,
        )
        response = substitute_lifecycle_macros(
            response,
            {item.span: "" for item in lifecycle},
        )

    if continuous_requested:
        refusal = STRINGS["collab_continuous_hq_only"]
        response = "%s\n\n%s" % (response.strip(), refusal) if response.strip() else refusal
    return re.sub(r"\n{3,}", "\n\n", response).strip()
import config as _config
from config_command_service import ConfigCommandService
from config import WORKSPACE
from scheduler import add_reminder, add_task as _timed_add_task
from i18n import STRINGS
from topics import create_workspace, close_workspace, create_specialist
from updater import (
    check_for_updates,
    get_current_version,
    get_pending_update,
    apply_update,
    parked_local_changes_notice,
    restart_service,
)
from ai_cli_update import format_result as format_cli_update, maybe_update_cli
from collaborative import CollabStore, CollabWorkspace
from execution_policy import EXECUTIVE_INVOCATION, SYSTEM_INVOCATION
from messaging.base import ChatRef, PlatformMessage
from task_scope import TaskScope, attach_scope
from voice import is_available as voice_available, transcribe_voice

log = logging.getLogger("robyx.handlers")


_background_tasks: set[asyncio.Task] = set()


def _message_chat_ref(platform, msg) -> ChatRef:
    """Return the unambiguous chat identity for an incoming message.

    Legacy Telegram callers still provide a numeric ``chat_id``.  Discord
    messages provide the canonical, serialisable ``"<guild>:<channel>"``
    string.  Resolve the adapter from its module in production and fall back
    to the canonical encoding for lightweight test doubles.

    Keeping this conversion at the handler boundary avoids teaching
    ``CollabStore`` to guess that arbitrary raw strings belong to a platform;
    its backwards-compatible raw-id path intentionally assumes Telegram.
    """
    adapter = type(platform).__module__.rsplit(".", 1)[-1].lower()
    if adapter not in {"telegram", "discord", "slack"}:
        raw = str(msg.chat_id)
        if re.fullmatch(r"\d+:\d+", raw):
            adapter = "discord"
        elif re.fullmatch(r"T[A-Z0-9]+:[A-Z][A-Z0-9]+", raw):
            adapter = "slack"
        elif re.fullmatch(r"[CDG][A-Z0-9]+", raw):
            # Lightweight Slack test doubles and legacy callbacks may carry
            # the native channel id before team/channel canonicalisation.
            adapter = "slack"
        else:
            adapter = "telegram"
    chat_id = str(msg.chat_id)
    if adapter == "slack" and ":" not in chat_id:
        team_id = getattr(platform, "team_id", None)
        if isinstance(team_id, (str, int)) and str(team_id).strip():
            chat_id = "%s:%s" % (team_id, chat_id)
    return ChatRef(platform=adapter, chat_id=chat_id)


def _native_delivery_chat_id(chat_ref: ChatRef):
    """Translate a canonical chat identity to an adapter delivery target."""
    if chat_ref.platform == "discord":
        from collaborative import parse_discord_chat_id

        _, channel_id = parse_discord_chat_id(chat_ref.chat_id)
        return channel_id
    return chat_ref.chat_id


def _spawn_tracked(coro, *, name: str | None = None) -> asyncio.Task:
    """Spawn a background asyncio task with exception logging and GC protection.

    Plain ``asyncio.create_task`` returns a task that can be garbage-collected
    while still pending (emitting a runtime warning), and silently swallows
    exceptions into asyncio's default handler. This helper keeps a strong
    reference until completion and routes exceptions to our logger.
    """
    task = asyncio.create_task(coro, name=name)
    _background_tasks.add(task)

    def _on_done(t: asyncio.Task) -> None:
        _background_tasks.discard(t)
        if t.cancelled():
            return
        exc = t.exception()
        if exc is not None:
            log.error(
                "Background task %s raised: %s",
                t.get_name(), exc, exc_info=exc,
            )

    task.add_done_callback(_on_done)
    return task


async def _safe_send(platform, chat_id, text, thread_id=None):
    """Send a message with a plain-text fallback if markdown rendering fails.

    Guarantees that *something* reaches the user whenever the underlying
    transport accepts at least plain text. Never raises.
    """
    try:
        await platform.send_message(
            chat_id=chat_id,
            text=text,
            thread_id=thread_id,
            parse_mode="markdown",
        )
        return True
    except Exception as e:
        log.warning("Markdown send failed, retrying as plain text: %s", e)
    try:
        await platform.send_message(
            chat_id=chat_id,
            text=text,
            thread_id=thread_id,
        )
        return True
    except Exception as e:
        log.error("Plain-text send also failed: %s", e, exc_info=True)
        return False


def owner_only(func):
    @functools.wraps(func)
    async def wrapper(platform, msg, msg_ref):
        if not platform.is_owner(msg.user_id):
            log.warning("Rejected non-owner message: user=%s", msg.user_id)
            await platform.reply(msg_ref, STRINGS["unauthorized"])
            return
        return await func(platform, msg, msg_ref)
    return wrapper


def make_handlers(manager: AgentManager, backend: AIBackend, collab_store: CollabStore | None = None):
    """Return all handler functions bound to a given AgentManager and AI backend."""

    config_commands = ConfigCommandService(
        project_root=lambda: _config.PROJECT_ROOT,
        restart_service=lambda: restart_service(),
        strings=STRINGS,
        logger=log,
    )

    def _is_known_destination(platform, msg) -> bool:
        """Return whether a standard command/message may run here.

        Collaborative chats are registered explicitly.  Ordinary Robyx and
        workspace traffic must remain inside the configured control surface;
        in particular Telegram topic identifiers are scoped to a chat and can
        collide across unrelated groups, so a matching ``thread_id`` alone is
        never sufficient there.
        """
        chat_ref = _message_chat_ref(platform, msg)
        if collab_store is not None and collab_store.get_by_chat_id(chat_ref):
            return True

        if chat_ref.platform == "telegram":
            configured_chat = getattr(_config, "CHAT_ID", None)
            return (
                configured_chat is not None
                and str(msg.chat_id) == str(configured_chat)
            )

        if platform.is_main_thread(msg.chat_id, msg.thread_id):
            return True
        route_id = msg.thread_id if msg.thread_id is not None else msg.chat_id
        return manager.get_by_thread(route_id) is not None

    def _known_destination_only(func):
        """Fail closed before standard handlers inspect a foreign chat."""
        @functools.wraps(func)
        async def wrapper(platform, msg, msg_ref):
            if not _is_known_destination(platform, msg):
                log.warning(
                    "Rejected message from unregistered destination: "
                    "chat=%s thread=%s user=%s",
                    msg.chat_id,
                    msg.thread_id,
                    msg.user_id,
                )
                await platform.reply(msg_ref, STRINGS["unauthorized"])
                return
            return await func(platform, msg, msg_ref)

        return wrapper

    def _maintenance_command_only(func):
        """Run a command/message under a shared lease; doupdate opts out."""
        @functools.wraps(func)
        async def wrapper(platform, msg, msg_ref):
            try:
                async with get_maintenance_gate().shared():
                    return await func(platform, msg, msg_ref)
            except MaintenanceActiveError:
                await platform.reply(msg_ref, MAINTENANCE_MESSAGE)

        return wrapper

    def _maintenance_event_only(func):
        """Defer gateway events to the updater's final data tree, never drop."""
        @functools.wraps(func)
        async def wrapper(platform, event):
            gate = get_maintenance_gate()

            async def _run_with_lease():
                async with gate.shared():
                    return await func(platform, event)

            try:
                return await _run_with_lease()
            except MaintenanceActiveError:
                log.info(
                    "Deferred %s until update transaction finalisation",
                    func.__name__,
                )
                return await gate.defer(_run_with_lease)

        return wrapper

    @owner_only
    async def cmd_help(platform, msg, msg_ref):
        focus_info = ""
        if manager.focused_agent:
            focus_info = "\n\nFocus active: *%s*" % manager.focused_agent
        await platform.reply(
            msg_ref,
            STRINGS["help_text"] + focus_info,
            parse_mode="markdown",
        )

    @owner_only
    async def cmd_workspaces(platform, msg, msg_ref):
        workspaces = manager.list_workspaces()
        if not workspaces:
            await platform.reply(msg_ref, STRINGS["no_workspaces"])
            return
        lines = [STRINGS["workspaces_title"]]
        for a in workspaces:
            icon = "..." if a.busy else "o"
            age = format_age(a.last_used)
            focus = " *" if manager.focused_agent == a.name else ""
            lines.append(
                "%s *%s*%s — %s\n    msgs: %d, last: %s"
                % (icon, a.name, focus, a.description, a.message_count, age)
            )
        await platform.reply(msg_ref, "\n".join(lines), parse_mode="markdown")

    @owner_only
    async def cmd_specialists(platform, msg, msg_ref):
        specialists = manager.list_specialists()
        if not specialists:
            await platform.reply(msg_ref, STRINGS["no_specialists"])
            return
        lines = [STRINGS["specialists_title"]]
        for a in specialists:
            icon = "..." if a.busy else "o"
            lines.append("%s *%s* — %s" % (icon, a.name, a.description))
        await platform.reply(msg_ref, "\n".join(lines), parse_mode="markdown")

    @owner_only
    async def cmd_status(platform, msg, msg_ref):
        summary = manager.get_status_summary()
        agents = manager.list_active()
        focus = " (focus: %s)" % manager.focused_agent if manager.focused_agent else ""
        header = "*Robyx Status* — %d agents%s\n\n" % (len(agents), focus)
        await platform.reply(msg_ref, header + summary, parse_mode="markdown")

    @owner_only
    async def cmd_reset(platform, msg, msg_ref):
        if not msg.args:
            await platform.reply(msg_ref, STRINGS["reset_usage"])
            return
        name = msg.args[0].lower()
        agent = manager.get(name)
        if agent:
            agent.session_id = str(uuid.uuid4())
            agent.message_count = 0
            agent.session_started = False
            manager.save_state()
            await platform.reply(
                msg_ref,
                STRINGS["agent_reset"] % name,
                parse_mode="markdown",
            )
        else:
            await platform.reply(msg_ref, STRINGS["agent_not_found"] % name)

    async def _direct_lifecycle_command(action, platform, msg, msg_ref):
        try:
            async with get_maintenance_gate().shared():
                return await _direct_lifecycle_command_leased(
                    action,
                    platform,
                    msg,
                    msg_ref,
                )
        except MaintenanceActiveError:
            await platform.reply(msg_ref, MAINTENANCE_MESSAGE)

    async def _direct_lifecycle_command_leased(action, platform, msg, msg_ref):
        """Dispatch a slash lifecycle command through the macro engine.

        This is deliberately the same authoritative implementation used for
        AI-emitted lifecycle macros. External collaborative chats are excluded
        until task identity persists a canonical ChatRef; allowing the legacy
        ``thread_id=None`` scope would cross tenant boundaries.
        """
        if len(msg.args or []) != 1:
            await platform.reply(
                msg_ref,
                STRINGS["lifecycle_command_usage"] % action,
            )
            return
        name = str(msg.args[0]).strip()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", name):
            await platform.reply(
                msg_ref,
                STRINGS["lifecycle_command_usage"] % action,
            )
            return

        if collab_store is not None and collab_store.get_by_chat_id(
            _message_chat_ref(platform, msg),
        ):
            await platform.reply(
                msg_ref,
                STRINGS["continuous_task_error_permission_denied"],
            )
            return

        route_id = msg.thread_id if msg.thread_id is not None else msg.chat_id
        parent = manager.get_by_thread(route_id)
        if parent is None or parent.name == "robyx":
            await platform.reply(msg_ref, STRINGS["unmapped_topic"])
            return

        macro_names = {
            "stop": "STOP_TASK",
            "resume": "RESUME_TASK",
            "complete": "COMPLETE_TASK",
            "delete": "DELETE_TASK",
        }
        source = '[%s name="%s"]' % (macro_names[action], name)
        invocations = parse_lifecycle_macros(source)
        substitutions = await handle_lifecycle_macros(
            invocations,
            LifecycleDispatchContext(
                chat_id=msg.chat_id,
                thread_id=msg.thread_id,
                task_scope=TaskScope.from_chat_ref(
                    _message_chat_ref(platform, msg),
                    msg.thread_id,
                ),
                platform=platform,
                manager=manager,
                user_message=source,
            ),
        )
        await platform.reply(
            msg_ref,
            substitute_lifecycle_macros(source, substitutions),
            parse_mode="markdown",
        )

    @owner_only
    async def cmd_stop(platform, msg, msg_ref):
        await _direct_lifecycle_command("stop", platform, msg, msg_ref)

    @owner_only
    async def cmd_resume(platform, msg, msg_ref):
        await _direct_lifecycle_command("resume", platform, msg, msg_ref)

    @owner_only
    async def cmd_complete(platform, msg, msg_ref):
        await _direct_lifecycle_command("complete", platform, msg, msg_ref)

    @owner_only
    async def cmd_delete(platform, msg, msg_ref):
        await _direct_lifecycle_command("delete", platform, msg, msg_ref)

    async def cmd_clear(platform, msg, msg_ref):
        """Spec 007.1 — archive the current conversation as a markdown
        file and reset the agent's AI-CLI session.

        Identifies the target agent from the topic/channel where the
        command was issued (``manager.get_by_thread(msg.thread_id)``).
        Refuses in the orchestrator's main topic (HQ) — the orchestrator
        needs full cross-session context to coordinate.

        Authorisation:

        - Workspace / specialist agents: bot owner only (same as ``/reset``).
        - Collaborative workspaces: OWNER or OPERATOR of that workspace.

        On success, writes ``data/conversations/<agent>/archive-<UTC>.md``
        with the markdown transcript of every turn since the previous
        ``/clear`` (or since the agent was created), then regenerates
        ``session_id`` and resets ``message_count`` / ``session_started``.
        The next message starts a fresh session on the AI backend.
        """
        from conversations import archive_and_clear

        # Resolve the collab workspace (if any) early — used for agent
        # fallback AND for the authorisation branch.
        if collab_store is not None:
            collab_ws = collab_store.get_by_chat_id(
                _message_chat_ref(platform, msg),
            )
        else:
            collab_ws = None

        # HQ guard. ``platform.is_main_thread(chat_id, thread_id)`` on
        # Telegram returns True for ANY chat without a forum topic, not
        # just HQ — a Telegram non-supergroup collab chat also matches.
        # Tighten the predicate by also requiring the chat to be the
        # configured HQ chat. ``/clear <name>`` from HQ is still allowed
        # (escape hatch for specialists not easily reachable by topic).
        hq_chat_id = getattr(_config, "CHAT_ID", None)
        in_hq = (
            platform.is_main_thread(msg.chat_id, msg.thread_id)
            and hq_chat_id is not None
            and msg.chat_id == hq_chat_id
            and collab_ws is None
        )
        if in_hq and not msg.args:
            await platform.reply(
                msg_ref,
                STRINGS["clear_refused_in_hq"],
                parse_mode="markdown",
            )
            return

        agent = None
        # Identify the target agent. Priority order:
        # 1. Explicit name arg — ``/clear specialist-x`` from HQ.
        # 2. Thread/topic lookup — the topic the user typed /clear in.
        # 3. Collab agent fallback — covers non-forum chats where
        #    ``msg.thread_id`` is None but the bound agent is known
        #    from the collab workspace record.
        if msg.args:
            agent = manager.get(msg.args[0].lower())
        if agent is None and msg.thread_id is not None:
            agent = manager.get_by_thread(msg.thread_id)
            # Defensive: PTB delivers thread_id as int while state.json
            # may have persisted it as str (or vice versa). Try the
            # string form before giving up.
            if agent is None:
                agent = manager.get_by_thread(str(msg.thread_id))
        if agent is None and collab_ws is not None:
            agent = manager.get(collab_ws.agent_name)

        if agent is None:
            await platform.reply(
                msg_ref, STRINGS["clear_usage"], parse_mode="markdown",
            )
            return

        # Defensive: if any resolution path routed back to the
        # orchestrator, refuse with the same explanation as the bare-HQ
        # short-circuit above.
        if agent.agent_type == "orchestrator":
            await platform.reply(
                msg_ref,
                STRINGS["clear_refused_in_hq"],
                parse_mode="markdown",
            )
            return

        # Authorisation. For collaborative workspaces the chat permits
        # OWNER / OPERATOR roles (or the bot's global owner). For
        # standalone workspace / specialist agents the bot owner is the
        # only caller, mirroring ``/reset``. Both refusal paths now reply
        # explicitly — spec 007.1 hotfix: the previous silent return on
        # the non-collab path left the user with no feedback whatsoever.
        if collab_ws is not None:
            from authorization import can_send_executive
            role = collab_ws.get_role(msg.user_id)
            owner_id = getattr(_config, "OWNER_ID", None)
            is_global_owner = owner_id is not None and msg.user_id == owner_id
            if not (is_global_owner or can_send_executive(role)):
                await platform.reply(
                    msg_ref, STRINGS["collab_not_owner"],
                    parse_mode="markdown",
                )
                return
        else:
            if not platform.is_owner(msg.user_id):
                await platform.reply(
                    msg_ref,
                    STRINGS["clear_not_owner"] % agent.name,
                    parse_mode="markdown",
                )
                return

        # Archive (best-effort — failure here MUST NOT block the reset).
        archive_result: tuple | None = None
        try:
            archive_result = archive_and_clear(
                agent.name,
                display_name=agent.description or agent.name,
                session_id=agent.session_id,
            )
        except Exception as exc:
            log.warning(
                "cmd_clear: archive_and_clear raised for %s: %s",
                agent.name, exc, exc_info=True,
            )

        # Reset the session — same surgery as ``/reset``.
        agent.session_id = str(uuid.uuid4())
        agent.message_count = 0
        agent.session_started = False
        manager.save_state()

        if archive_result is None:
            await platform.reply(
                msg_ref,
                STRINGS["clear_no_history"] % agent.name,
                parse_mode="markdown",
            )
            archive_path = None
        else:
            archive_path, turn_count = archive_result
            plural = "" if turn_count == 1 else "s"
            await platform.reply(
                msg_ref,
                STRINGS["clear_archived"] % (
                    agent.name, turn_count, plural, archive_path.name,
                ),
                parse_mode="markdown",
            )
        log.info(
            "cmd_clear agent=%s archive=%s by=%s",
            agent.name, archive_path, msg.user_id,
        )

    @owner_only
    async def cmd_focus(platform, msg, msg_ref):
        if not msg.args:
            if manager.focused_agent:
                await platform.reply(
                    msg_ref,
                    STRINGS["focus_active"] % manager.focused_agent,
                    parse_mode="markdown",
                )
            else:
                await platform.reply(msg_ref, STRINGS["focus_none"])
            return

        name = msg.args[0].lower()
        if name == "off":
            old = manager.focused_agent
            manager.clear_focus()
            suffix = " (was: %s)" % old if old else ""
            await platform.reply(
                msg_ref,
                STRINGS["focus_off_was"] % suffix,
                parse_mode="markdown",
            )
        else:
            agent = manager.get(name)
            if agent:
                manager.set_focus(name)
                await platform.reply(
                    msg_ref,
                    STRINGS["focus_on"] % (name, name),
                    parse_mode="markdown",
                )
            else:
                await platform.reply(msg_ref, STRINGS["agent_not_found"] % name)

    @owner_only
    async def cmd_ping(platform, msg, msg_ref):
        agents = manager.list_active()
        focus = " (focus: %s)" % manager.focused_agent if manager.focused_agent else ""
        await platform.reply(msg_ref, STRINGS["bot_alive"] % (len(agents), focus))

    @owner_only
    async def cmd_checkupdate(platform, msg, msg_ref):
        sent_ref = await platform.reply(
            msg_ref, "Checking for updates (v%s)..." % get_current_version()
        )
        # The AI CLI is checked on demand as well, so a stale CLI can always
        # be fixed from chat. Its outcome is appended to the Robyx answer.
        try:
            cli_result = await maybe_update_cli(backend, force=True)
            cli_line = "\n\n" + format_cli_update(cli_result) if cli_result else ""
        except Exception as e:
            log.error("AI CLI update from /checkupdate failed: %s", e, exc_info=True)
            cli_line = "\n\n" + STRINGS["ai_cli_update_failed"] % (backend.name, e)
        try:
            info = await check_for_updates()
        except Exception as e:
            await platform.edit_message(
                sent_ref, STRINGS["update_fetch_error"] % str(e) + cli_line,
            )
            return

        if not info:
            await platform.edit_message(
                sent_ref, STRINGS["update_none"] % get_current_version() + cli_line,
            )
            return

        notes = info["release_notes"]
        body = notes["body"].strip() if notes else "(no release notes)"

        if info["status"] == "incompatible":
            min_compat = notes["min_compatible"] if notes else "unknown"
            text = STRINGS["update_available_incompatible"] % (
                info["current"], info["version"], min_compat,
            )
        elif info["status"] == "breaking":
            text = STRINGS["update_available_breaking"] % (
                info["current"], info["version"], body, info["version"],
            )
        else:
            text = STRINGS["update_available"] % (
                info["current"], info["version"], body,
            )
        try:
            await platform.edit_message(sent_ref, text + cli_line, parse_mode="markdown")
        except Exception:
            await platform.edit_message(sent_ref, text + cli_line)

    @owner_only
    async def cmd_doupdate(platform, msg, msg_ref):
        sent_ref = await platform.reply(msg_ref, STRINGS["update_checking_manual"])
        force = bool(msg.args and msg.args[0] == "force")

        # Check for busy agents
        busy_agents = [a for a in manager.list_active() if a.busy]
        if busy_agents:
            names = ", ".join("*%s*" % a.name for a in busy_agents)
            if not force:
                await platform.edit_message(
                    sent_ref,
                    "Update blocked — agents busy: %s\n\n"
                    "Wait for them to finish, or use `/doupdate force` to proceed anyway." % names,
                    parse_mode="markdown",
                )
                return
            await platform.edit_message(
                sent_ref,
                "Forcing update — busy agents (%s) will be interrupted." % names,
                parse_mode="markdown",
            )

        # Check for running scheduled tasks
        from scheduler import get_running_tasks
        running_tasks = [
            (t["name"], t["_pid"]) for t in await get_running_tasks()
        ]
        if running_tasks:
            task_list = ", ".join("*%s* (PID %d)" % (n, p) for n, p in running_tasks)
            if not force:
                await platform.edit_message(
                    sent_ref,
                    "Update blocked — scheduled tasks running: %s\n\n"
                    "Wait for them to finish, or use `/doupdate force` to proceed anyway." % task_list,
                    parse_mode="markdown",
                )
                return

        try:
            pending = await get_pending_update()
        except Exception as e:
            await platform.edit_message(
                sent_ref,
                STRINGS["update_failed"] % (str(e), get_current_version()),
            )
            return

        if not pending:
            await platform.edit_message(sent_ref, STRINGS["update_no_pending"])
            return

        version = pending["version"]
        current = pending["current"]

        await platform.edit_message(
            sent_ref,
            STRINGS["update_applying"] % version,
            parse_mode="markdown",
        )

        async def notify_progress(text):
            try:
                await platform.edit_message(
                    sent_ref,
                    "*Updating to v%s...*\n\n%s" % (version, text),
                    parse_mode="markdown",
                )
            except Exception:
                pass

        success, result = await apply_update(
            version,
            notify_fn=notify_progress,
            manager=manager,
            force=force,
        )

        if success:
            parked = parked_local_changes_notice(result)
            success_text = STRINGS["update_success"] % result + (
                "\n\n" + parked if parked else ""
            )
            try:
                await platform.edit_message(sent_ref, success_text, parse_mode="markdown")
            except Exception:
                await platform.edit_message(sent_ref, success_text)
            restart_service()
        else:
            await platform.edit_message(
                sent_ref,
                STRINGS["update_failed"] % (result, current),
                parse_mode="markdown",
            )

    async def _process_and_send(
        agent, message, chat_id, platform, thread_id=None, *,
        security_context, chat_ref=None,
    ):
        try:
            async with get_maintenance_gate().shared():
                return await _process_and_send_leased(
                    agent,
                    message,
                    chat_id,
                    platform,
                    thread_id=thread_id,
                    security_context=security_context,
                    chat_ref=chat_ref,
                )
        except MaintenanceActiveError:
            await platform.send_message(
                chat_id=chat_id,
                text=MAINTENANCE_MESSAGE,
                thread_id=thread_id,
            )

    async def _process_and_send_leased(
        agent, message, chat_id, platform, thread_id=None, *,
        security_context, chat_ref=None,
    ):
        stop_typing = asyncio.Event()

        async def _typing_loop():
            # Telegram's typing chat-action TTL is ~5s. Re-assert every 3s
            # so a missed tick (network blip, slow scheduler) still lands
            # before the indicator vanishes on the user's client. Any
            # outgoing message — interim STATUS update or response chunk —
            # also clears the indicator visually, so the call sites that
            # send during agent work re-trigger send_typing themselves;
            # this loop is the safety net for the quiet stretches.
            while not stop_typing.is_set():
                try:
                    await platform.send_typing(chat_id, thread_id)
                except Exception:
                    pass
                await asyncio.sleep(3)

        typing_task = asyncio.create_task(_typing_loop())
        try:
            task_scope = (
                TaskScope.from_chat_ref(chat_ref, thread_id)
                if chat_ref is not None
                else None
            )
            is_robyx = agent.name == "robyx"
            response = await invoke_ai(
                agent, message, chat_id, platform, manager, backend, is_robyx,
                thread_id=thread_id, security_context=security_context,
            )
            # Participant turns are stateless and must not rewrite the
            # executive agent/session record. Privileged invocation retains
            # the existing eager persistence behaviour.
            if security_context.may_dispatch_side_effects:
                manager.save_state()

            # None means the agent was interrupted — skip sending, the
            # user's new message will be processed as a fresh invocation.
            if response is None:
                return

            # Defense-in-depth: if the originating message was non-executive
            # (a participant in a collab workspace), strip every tool-marker
            # that could trigger a state-changing or system-level action.
            # The agent is *told* not to emit these in non-executive context,
            # but a prompt-injection attempt could still slip them through —
            # silently dropping them here closes that gap.
            if not security_context.may_dispatch_side_effects:
                response = _strip_executive_markers(response, agent.name)
                needs_restart = False
            else:
                if agent.collab_workspace_id:
                    response = _strip_collab_cross_workspace_markers(
                        response,
                        agent.name,
                    )

                # Handle AI-generated commands
                response = await handle_focus_commands(
                    response, chat_id, platform, manager, thread_id=thread_id,
                )

                # Check for restart request before other processing
                needs_restart = bool(RESTART_PATTERN.search(response))
                response = RESTART_PATTERN.sub("", response).strip()

                # Intercept continuous-task macros uniformly for every
                # executive-authorised agent (orchestrator, workspace agent,
                # collaborative-executive). Runs on the FULL assembled
                # response so streaming chunks cannot cause a leak, and
                # before any other marker handler so the continuous side
                # effects always see the un-mutated macro. See spec 004.
                response, _ = await apply_continuous_macros(
                    response,
                    ApplyContext(
                        agent=agent,
                        thread_id=thread_id,
                        chat_id=chat_id,
                        platform=platform,
                        manager=manager,
                        task_scope=task_scope,
                        is_executive=True,
                    ),
                )

                # Apply in-place continuous-task edits (UPDATE_PLAN).
                # Runs right after CREATE so a reply that both creates a
                # new task and adjusts an existing one is handled in a
                # single turn. Workspace-scoped: tasks owned by other
                # threads are reported as "not found".
                response, _ = await apply_update_plan_macros(
                    response,
                    UpdatePlanContext(
                        thread_id=thread_id,
                        chat_id=chat_id,
                        task_scope=task_scope,
                        manager=manager,
                        platform=platform,
                    ),
                )

                # Spec 005 US2: after continuous-task dispatch, resolve
                # lifecycle macros (LIST_TASKS, TASK_STATUS, STOP_TASK,
                # PAUSE_TASK, RESUME_TASK, GET_PLAN). Scoped to the
                # invoking workspace via (chat_id, thread_id); mutations
                # are authoritative against queue.json + state.json.
                lifecycle_invocations = parse_lifecycle_macros(response)
                if lifecycle_invocations:
                    subs = await handle_lifecycle_macros(
                        lifecycle_invocations,
                        LifecycleDispatchContext(
                            chat_id=chat_id,
                            thread_id=thread_id,
                            task_scope=task_scope,
                            platform=platform,
                            manager=manager,
                            user_message=message,
                        ),
                    )
                    response = substitute_lifecycle_macros(response, subs)

                # Spec 006 — [GET_EVENTS] substitution available to every
                # executive-authorised agent. Replaces each macro token
                # with a compact markdown table of matching events. Zero
                # push-notifications to HQ — this is the pull-based
                # query path that makes FR-002 ("scheduler silence") safe.
                response = await _handle_get_events(response, agent.name)
                # Spec 007.1 — [GET_ARCHIVE since="…" name="…"]. Same
                # lifecycle as GET_EVENTS: strip the macro, read the
                # archive *.md files, inject as system-context for the
                # same turn. Available to every executive-authorised
                # agent (orchestrator excluded inside the handler).
                response = await _handle_get_archive(response, agent.name)

                if is_robyx:
                    response = await handle_delegations(
                        response, chat_id, platform, manager, backend, thread_id=thread_id,
                    )
                    response = await _handle_workspace_commands(
                        response,
                        chat_id,
                        platform,
                        thread_id,
                        task_scope=task_scope,
                    )
                    response = await _handle_collab_announce(response, chat_id, platform, thread_id)
                    response = await _handle_collab_send(response, chat_id, platform)
                else:
                    collab_ws_for_agent = (
                        collab_store.get(agent.collab_workspace_id)
                        if collab_store is not None and agent.collab_workspace_id
                        else None
                    )
                    if collab_ws_for_agent is not None:
                        # NOTIFY_HQ must run BEFORE _strip_executive_markers
                        # (which wouldn't run for executive turns anyway);
                        # the non-executive branch above already strips it
                        # via _EXECUTIVE_MARKERS.
                        response = await _handle_notify_hq(
                            response, collab_ws_for_agent, platform,
                        )
                        response = await _handle_collab_setup_complete(
                            response, collab_ws_for_agent, platform,
                        )
                    response = await handle_specialist_requests(
                        response, chat_id, platform, manager, backend, agent, thread_id=thread_id,
                    )

                # Outgoing image attachments (only if the agent explicitly emitted
                # [SEND_IMAGE ...] — the system prompt forbids proactive emission).
                response = await _handle_media_commands(
                    response, chat_id, platform, thread_id,
                    agent_work_dir=agent.work_dir,
                )

                # Schedule any [REMIND ...] requests into the reminder engine.
                response = _handle_remind_commands(
                    response,
                    agent,
                    chat_id,
                    thread_id,
                    task_scope=task_scope,
                )

            # Strip TTS summary blocks — redundant recap not useful on chat.
            response = TTS_SUMMARY_PATTERN.sub("", response).strip()
            response = re.sub(r'\n{3,}', '\n\n', response)

            # Collaborative agent chose not to respond.
            if SILENT_PATTERN.search(response):
                cleaned = SILENT_PATTERN.sub("", response).strip()
                if not cleaned:
                    log.info("Agent [%s] responded with [SILENT] — suppressing", agent.name)
                    return
                response = cleaned

            await _send_response(chat_id, platform, agent, response, thread_id=thread_id)

            if needs_restart:
                log.info("Restart requested by agent [%s] — restarting service", agent.name)
                await platform.send_message(
                    chat_id=chat_id,
                    text=STRINGS["restart_pending"],
                    thread_id=thread_id,
                    parse_mode="markdown",
                )
                restart_service()
        except Exception as e:
            log.error("Error in _process_and_send for [%s]: %s", agent.name, e, exc_info=True)
            await _safe_send(
                platform,
                chat_id,
                STRINGS["ai_error"] % str(e),
                thread_id=thread_id,
            )
        finally:
            stop_typing.set()
            typing_task.cancel()
            try:
                await typing_task
            except asyncio.CancelledError:
                pass

    async def _handle_collab_announce(response, chat_id, platform, thread_id):
        """Parse ``[COLLAB_ANNOUNCE ...]`` markers emitted by the orchestrator.

        Creates a pending ``CollabWorkspace`` per the
        ``specs/003-external-group-wiring/contracts/collab-announce.md``
        contract. Replaces each marker with an ok/error/rejected trailer
        so the user sees a confirmation in HQ. Assumes the outer
        invariants already hold (orchestrator only runs from HQ for the
        owner — enforced at ``handle_message`` and ``_route_and_process``).
        """
        matches = list(COLLAB_ANNOUNCE_PATTERN.finditer(response))
        if not matches:
            return response

        if collab_store is None:
            # Defensive — should never happen in production wiring.
            log.warning("[COLLAB_ANNOUNCE] ignored: collab_store not configured")
            return COLLAB_ANNOUNCE_PATTERN.sub("", response).strip()

        # Defense-in-depth: refuse when not invoked from the HQ main thread.
        if not platform.is_main_thread(chat_id, thread_id):
            log.warning(
                "[COLLAB_ANNOUNCE] rejected: not HQ main thread "
                "(chat_id=%s thread_id=%s)", chat_id, thread_id,
            )
            return COLLAB_ANNOUNCE_PATTERN.sub(
                STRINGS["collab_announce_rejected"] % "not authorised",
                response,
            ).strip()

        from config import OWNER_ID, AGENTS_DIR
        if OWNER_ID is None:
            log.warning("[COLLAB_ANNOUNCE] rejected: OWNER_ID unconfigured")
            return COLLAB_ANNOUNCE_PATTERN.sub(
                STRINGS["collab_announce_rejected"] % "owner unconfigured",
                response,
            ).strip()

        out = response
        for match in matches:
            attrs = parse_collab_attrs(match.group(1))
            name = attrs.get("name", "").strip()
            display = attrs.get("display", "").strip() or name
            purpose = attrs.get("purpose", "").strip()
            inherit = attrs.get("inherit", "").strip()
            inherit_memory_raw = attrs.get("inherit_memory", "true").strip().lower()
            inherit_memory = inherit_memory_raw != "false"
            # Spec 007 — optional target-platform + per-announce creator
            # override. Default ``"telegram"`` and ``OWNER_ID`` preserve
            # pre-007 announce semantics. When ``platform="discord"`` is
            # specified, the matching pending workspace is bound only
            # when a Discord lifecycle event from ``creator_id`` arrives
            # (cross-platform user-id collision guard, FR-013).
            target_platform = attrs.get("platform", "telegram").strip().lower() or "telegram"
            creator_id_raw = attrs.get("creator_id", "").strip()

            if target_platform not in ("telegram", "discord", "slack"):
                log.warning(
                    "[COLLAB_ANNOUNCE] rejected: unknown platform %r",
                    target_platform,
                )
                out = out.replace(
                    match.group(0),
                    STRINGS["collab_announce_error"] % (
                        "unknown platform: %s" % target_platform
                    ),
                    1,
                )
                continue

            if not name or not purpose:
                log.warning(
                    "[COLLAB_ANNOUNCE] malformed: missing name or purpose (attrs=%s)",
                    attrs,
                )
                out = out.replace(
                    match.group(0),
                    STRINGS["collab_announce_error"] % "missing required attribute",
                    1,
                )
                continue

            # Reject AI-emitted names that would escape AGENTS_DIR via
            # path traversal (../..) or otherwise violate the workspace
            # naming invariant. Pass 2 P2-81 / T078a.
            from collaborative import validate_collab_name
            try:
                name = validate_collab_name(name)
            except ValueError as e:
                log.warning("[COLLAB_ANNOUNCE] rejected invalid name %r: %s", name, e)
                out = out.replace(
                    match.group(0),
                    STRINGS["collab_announce_error"] % ("invalid name: %s" % e),
                    1,
                )
                continue

            # Write the seed agent file BEFORE persisting the workspace
            # (same ordering rule as Flow B at handlers.py:1468-1506 —
            # if the agent file write fails we roll back cleanly).
            AGENTS_DIR.mkdir(parents=True, exist_ok=True)
            agent_file = AGENTS_DIR / ("%s.md" % name)
            inherit_line = inherit if inherit else "none"
            agent_file_content = (
                "# %s\n\n"
                "%s\n\n"
                "(Inherits from: %s; memory inherit: %s)\n"
            ) % (display, purpose, inherit_line, str(inherit_memory).lower())
            try:
                agent_file.write_text(agent_file_content)
            except OSError as e:
                log.error(
                    "[COLLAB_ANNOUNCE] failed to write agent file for %s: %s",
                    name, e,
                )
                out = out.replace(
                    match.group(0),
                    STRINGS["collab_announce_error"] % ("agent file write: %s" % e),
                    1,
                )
                continue

            # Spec 007 — resolve creator_id. Default to ``OWNER_ID`` for
            # back-compat with pre-007 Telegram announces. When the
            # orchestrator specifies ``creator_id="..."`` (e.g. a Discord
            # user id that is unrelated to the Telegram OWNER_ID), use
            # that verbatim — int if numeric, str otherwise (reserved
            # for Slack's ``"U..."`` ids in spec 008).
            if creator_id_raw:
                try:
                    resolved_creator: int | str = int(creator_id_raw)
                except ValueError:
                    resolved_creator = creator_id_raw
            else:
                resolved_creator = OWNER_ID
            # Set expected_platform only when explicitly targeting a
            # non-default platform — pre-007 Telegram announces leave
            # the field None (back-compat).
            expected_platform = target_platform if target_platform != "telegram" else None

            try:
                collab_store.create_pending(
                    name=name,
                    display_name=display,
                    agent_name=name,
                    parent_workspace=inherit or None,
                    inherit_memory=inherit_memory,
                    creator_id=resolved_creator,
                    platform=target_platform,
                    expected_platform=expected_platform,
                )
            except ValueError as e:
                # Roll back the agent file so the next announce can
                # reuse the name if the user fixes the collision.
                try:
                    agent_file.unlink()
                except OSError:
                    pass
                log.warning("[COLLAB_ANNOUNCE] create_pending rejected: %s", e)
                out = out.replace(
                    match.group(0),
                    STRINGS["collab_announce_error"] % str(e),
                    1,
                )
                continue

            log.info(
                "collab.announce name=%s platform=%s creator_id=%s "
                "purpose=%r inherit=%r",
                name, target_platform, resolved_creator, purpose, inherit,
            )
            out = out.replace(
                match.group(0),
                STRINGS["collab_announce_ok"] % name,
                1,
            )

        return out.strip()

    async def _handle_collab_setup_complete(response, collab_ws, platform):
        """Process ``[COLLAB_SETUP_COMPLETE ...]`` from a setup-phase collab agent.

        Semantics per ``contracts/collab-setup-complete.md``:
        1. Require ``collab_ws.status == "setup"``; otherwise strip + log WARNING.
        2. Rewrite ``data/agents/<name>.md`` with purpose + inheritance ref.
        3. On OSError: leave status as ``"setup"``, send a recoverable-failure
           note to the group, strip the marker. **Do not** flip status.
        4. On success: call ``collab_store.finalize_setup(...)`` and post the
           real HQ notification.
        5. Strip the marker from the outgoing response.
        """
        matches = list(COLLAB_SETUP_COMPLETE_PATTERN.finditer(response))
        if not matches:
            return response

        if collab_store is None:
            log.warning("[COLLAB_SETUP_COMPLETE] ignored: collab_store not configured")
            return COLLAB_SETUP_COMPLETE_PATTERN.sub("", response).strip()

        # Always strip the marker from the outgoing response — the group
        # should only ever see the agent's natural-language conclusion.
        stripped = COLLAB_SETUP_COMPLETE_PATTERN.sub("", response).strip()

        # Process only the first marker; a second one in the same turn is
        # a no-op (after finalize_setup the status is "active" so the
        # invariant check below rejects it).
        match = matches[0]
        attrs = parse_collab_attrs(match.group(1))
        purpose = attrs.get("purpose", "").strip()
        inherit = attrs.get("inherit", "").strip()
        inherit_memory_raw = attrs.get("inherit_memory", "true").strip().lower()
        inherit_memory = inherit_memory_raw != "false"

        if collab_ws.status != "setup":
            log.warning(
                "[COLLAB_SETUP_COMPLETE] ignored for %s: status=%s (expected 'setup')",
                collab_ws.agent_name, collab_ws.status,
            )
            return stripped

        if not purpose:
            log.warning(
                "[COLLAB_SETUP_COMPLETE] malformed for %s: missing purpose",
                collab_ws.agent_name,
            )
            return stripped

        # Order matters: rewrite the agent .md file BEFORE flipping status
        # (matches the race-closing rule at handlers.py Flow B). If the
        # write fails, the workspace stays in "setup" and the user can retry.
        from config import AGENTS_DIR
        inherit_label = inherit if inherit else "none"
        agent_file = AGENTS_DIR / ("%s.md" % collab_ws.agent_name)
        try:
            AGENTS_DIR.mkdir(parents=True, exist_ok=True)
            agent_file.write_text(
                "# %s\n\n"
                "%s\n\n"
                "(Inherits from: %s; memory inherit: %s)\n" % (
                    collab_ws.display_name,
                    purpose,
                    inherit_label,
                    "true" if inherit_memory else "false",
                )
            )
        except OSError as e:
            log.error(
                "[COLLAB_SETUP_COMPLETE] agent file rewrite failed for %s: %s — "
                "leaving status as 'setup'",
                collab_ws.agent_name, e,
            )
            try:
                await platform.send_message(
                    chat_id=_native_delivery_chat_id(collab_ws.chat_ref),
                    text=STRINGS["collab_setup_failed_group"],
                    parse_mode="markdown",
                )
            except Exception as send_e:
                log.warning("Failed to surface setup-failure to group: %s", send_e)
            return stripped

        if not collab_store.finalize_setup(
            collab_ws.id,
            parent_workspace=inherit or None,
            inherit_memory=inherit_memory,
        ):
            log.warning(
                "[COLLAB_SETUP_COMPLETE] finalize_setup refused for %s "
                "(status=%s) — agent file rewritten but store not flipped",
                collab_ws.id, collab_ws.status,
            )
            return stripped

        # Post the real HQ notification (FR-009).
        hq_chat_id = getattr(_config, "CHAT_ID", None) or 0
        try:
            await platform.send_message(
                chat_id=hq_chat_id,
                text=STRINGS["collab_setup_complete_hq"] % (
                    collab_ws.display_name,
                    collab_ws.name,
                    purpose,
                    inherit_label,
                    "true" if inherit_memory else "false",
                    collab_ws.chat_id,
                ),
                thread_id=platform.control_room_id,
                parse_mode="markdown",
            )
        except Exception as e:
            log.warning("HQ notification (setup_complete) failed: %s", e)

        log.info(
            "collab.setup.complete ws_id=%s purpose=%r inherit=%r inherit_memory=%s",
            collab_ws.id, purpose, inherit, inherit_memory,
        )
        return stripped

    async def _handle_collab_send(response, chat_id, platform):
        """Process ``[COLLAB_SEND ...]`` from the orchestrator in HQ.

        Only runs in the robyx branch of ``_process_and_send``. Resolves
        each target via ``collab_store.get_by_agent_name`` (which already
        filters on ``status=="active"``), delivers the text via
        ``platform.send_message``, and replaces every marker with an
        ok / error trailer so the orchestrator sees the outcome.
        """
        matches = list(COLLAB_SEND_PATTERN.finditer(response))
        if not matches:
            return response

        if collab_store is None:
            log.warning("[COLLAB_SEND] ignored: collab_store not configured")
            return COLLAB_SEND_PATTERN.sub("", response).strip()

        out = response
        for match in matches:
            attrs = parse_collab_attrs(match.group(1))
            name = attrs.get("name", "").strip()
            text = attrs.get("text", "")
            if not name or not text:
                log.warning(
                    "[COLLAB_SEND] malformed: missing name or text (attrs=%s)", attrs,
                )
                out = out.replace(
                    match.group(0),
                    STRINGS["collab_send_error"] % "missing required attribute",
                    1,
                )
                continue

            ws = collab_store.get_by_agent_name(name)
            if ws is None:
                # get_by_agent_name filters to status=="active"; a miss can
                # mean either "unknown name" or "known but not active".
                # Scan list_all to give a precise error.
                any_ws = next(
                    (w for w in collab_store.list_all() if w.agent_name == name),
                    None,
                )
                if any_ws is None:
                    reason = "unknown group %s" % name
                else:
                    reason = "group %s not active (status=%s)" % (name, any_ws.status)
                log.info("collab.send ok=False target=%s reason=%r", name, reason)
                out = out.replace(
                    match.group(0),
                    STRINGS["collab_send_error"] % reason,
                    1,
                )
                continue

            try:
                delivery_chat_id = _native_delivery_chat_id(ws.chat_ref)
                await platform.send_message(
                    chat_id=delivery_chat_id,
                    text=text,
                    thread_id=None,
                )
            except Exception as e:
                log.error(
                    "[COLLAB_SEND] delivery to %s (chat_id=%s) failed: %s",
                    name, ws.chat_id, e, exc_info=True,
                )
                log.info("collab.send ok=False target=%s reason='delivery failed'", name)
                out = out.replace(
                    match.group(0),
                    STRINGS["collab_send_error"] % ("delivery failed: %s" % e),
                    1,
                )
                continue

            log.info("collab.send ok=True target=%s chars=%d", name, len(text))
            out = out.replace(
                match.group(0),
                STRINGS["collab_send_ok"] % name,
                1,
            )

        return out.strip()

    async def _handle_get_events(response: str, agent_name: str) -> str:
        """Process ``[GET_EVENTS ...]`` macros emitted by any executive-
        authorised agent (orchestrator, workspace agent, collab-executive).

        Each macro is replaced in-place with a compact markdown table of
        matching events. The query contract is defined in
        ``specs/006-continuous-task-robustness/contracts/events-macro.md``.
        Attributes:

            since  — REQUIRED; duration (``30m``, ``2h``, ``1d``, ``3600s``)
                     or ISO-8601 UTC timestamp
            task   — optional; filter to a single task name
            type   — optional; filter to a single event_type
            limit  — optional; 1–1000, default 200

        On malformed input the macro is replaced with a short
        user-visible error note (the agent should apologise and retry
        with corrected attributes).
        """
        from ai_invoke import GET_EVENTS_PATTERN

        if not response:
            return response
        matches = list(GET_EVENTS_PATTERN.finditer(response))
        if not matches:
            return response

        import events as events_mod

        from datetime import datetime, timedelta, timezone

        def _parse_since(raw: str) -> datetime | None:
            raw = (raw or "").strip()
            if not raw:
                return None
            # Duration forms: "30m", "2h", "1d", "3600s"
            try:
                if raw[-1:] in ("s", "m", "h", "d") and raw[:-1].isdigit():
                    n = int(raw[:-1])
                    unit = raw[-1]
                    seconds = n * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
                    return datetime.now(timezone.utc) - timedelta(seconds=seconds)
            except (ValueError, KeyError):
                pass
            # ISO-8601
            try:
                dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt
            except ValueError:
                return None

        def _render(entries: list[dict]) -> str:
            if not entries:
                return "_No events in the requested window._"
            lines = [
                "| ts | task | type | outcome |",
                "|---|---|---|---|",
            ]
            for e in entries:
                ts = e.get("ts", "")
                # Compact to HH:MM:SS + date prefix for readability.
                ts_display = ts[:19].replace("T", " ") if len(ts) >= 19 else ts
                lines.append(
                    "| %s | %s | %s | %s |"
                    % (
                        ts_display,
                        e.get("task_name") or "-",
                        e.get("event_type") or "-",
                        e.get("outcome") or "-",
                    )
                )
            return "\n".join(lines)

        def _error(code: str, human: str, attrs: dict) -> str:
            # Deliberately avoid the ``[GET_EVENTS …]`` shape so the
            # rendered error cannot be re-matched as a macro on a
            # subsequent pass.
            attr_str = " ".join('%s=%r' % (k, v) for k, v in attrs.items()) or "(none)"
            return (
                "_events-query error: %s — %s_\n\n"
                "_Attributes received: %s_"
                % (code, human, attr_str)
            )

        out = response
        # Replace in reverse order so offsets stay valid.
        for match in reversed(matches):
            raw_attrs = (match.group(1) or "").strip()
            attrs = parse_collab_attrs(raw_attrs) if raw_attrs else {}

            since_raw = attrs.get("since", "")
            task_filter = attrs.get("task") or None
            type_filter = attrs.get("type") or None
            limit_raw = attrs.get("limit")

            since_dt = _parse_since(since_raw) if since_raw else None
            if since_dt is None:
                rendered = _error(
                    "INVALID_DURATION",
                    "`since` must be a duration (30m, 2h, 1d) or ISO-8601",
                    attrs,
                )
            else:
                try:
                    limit = int(limit_raw) if limit_raw else 200
                    if not 1 <= limit <= 1000:
                        raise ValueError
                except ValueError:
                    rendered = _error(
                        "INVALID_LIMIT",
                        "`limit` must be an integer in [1, 1000]",
                        attrs,
                    )
                else:
                    try:
                        entries = events_mod.query(
                            since=since_dt,
                            task_name=task_filter,
                            event_type=type_filter,
                            limit=limit,
                        )
                    except Exception as exc:
                        log.error(
                            "[GET_EVENTS] query failed for %s: %s",
                            agent_name, exc, exc_info=True,
                        )
                        rendered = _error("QUERY_FAILED", str(exc), attrs)
                    else:
                        rendered = "**Events since %s** (%d entries):\n\n%s" % (
                            since_dt.isoformat(timespec="seconds"),
                            len(entries),
                            _render(entries),
                        )
                        log.info(
                            "handlers.get_events agent=%s since=%s task=%s type=%s returned=%d",
                            agent_name, since_raw, task_filter, type_filter,
                            len(entries),
                        )

            out = out[: match.start()] + rendered + out[match.end():]

        return out

    async def _handle_get_archive(response: str, agent_name: str) -> str:
        """Spec 007.1 — process ``[GET_ARCHIVE since="…" name="…" limit="…"]``
        macros. Returns the response with each macro replaced by the
        concatenated markdown bodies of the matching archive files.

        Attributes:

        - ``since`` — REQUIRED; duration (``30m``, ``2h``, ``1d``,
          ``3600s``) or ISO-8601 UTC timestamp.
        - ``name`` — optional; defaults to the calling agent (so an
          agent can pull its own past conversations without naming
          itself explicitly).
        - ``limit`` — optional integer in [1, 50]; default 10.
        """
        from ai_invoke import GET_ARCHIVE_PATTERN
        from conversations import query_archives

        if not response:
            return response
        matches = list(GET_ARCHIVE_PATTERN.finditer(response))
        if not matches:
            return response

        from datetime import datetime, timedelta, timezone

        def _parse_since(raw: str) -> datetime | None:
            raw = (raw or "").strip()
            if not raw:
                return None
            try:
                if raw[-1:] in ("s", "m", "h", "d") and raw[:-1].isdigit():
                    n = int(raw[:-1])
                    unit = raw[-1]
                    seconds = n * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
                    return datetime.now(timezone.utc) - timedelta(seconds=seconds)
            except (ValueError, KeyError):
                pass
            try:
                dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt
            except ValueError:
                return None

        def _error(code: str, human: str, attrs: dict) -> str:
            attr_str = " ".join('%s=%r' % (k, v) for k, v in attrs.items()) or "(none)"
            return (
                "_archive-query error: %s — %s_\n\n"
                "_Attributes received: %s_"
                % (code, human, attr_str)
            )

        out = response
        for match in reversed(matches):
            raw_attrs = (match.group(1) or "").strip()
            attrs = parse_collab_attrs(raw_attrs) if raw_attrs else {}

            since_raw = attrs.get("since", "")
            target_name = (attrs.get("name") or agent_name).strip().lower()
            limit_raw = attrs.get("limit")

            since_dt = _parse_since(since_raw) if since_raw else None
            if since_dt is None:
                rendered = _error(
                    "INVALID_DURATION",
                    "`since` must be a duration (30m, 2h, 1d) or ISO-8601",
                    attrs,
                )
            else:
                try:
                    limit = int(limit_raw) if limit_raw else 10
                    if not 1 <= limit <= 50:
                        raise ValueError
                except ValueError:
                    rendered = _error(
                        "INVALID_LIMIT",
                        "`limit` must be an integer in [1, 50]",
                        attrs,
                    )
                else:
                    try:
                        archives = query_archives(
                            target_name, since=since_dt, limit=limit,
                        )
                    except Exception as exc:
                        log.error(
                            "[GET_ARCHIVE] query failed for %s: %s",
                            target_name, exc, exc_info=True,
                        )
                        rendered = _error("QUERY_FAILED", str(exc), attrs)
                    else:
                        if not archives:
                            rendered = (
                                "_No conversation archives for *%s* since %s._"
                                % (target_name, since_dt.isoformat(timespec="seconds"))
                            )
                        else:
                            blocks = []
                            for a in archives:
                                blocks.append(a["body"])
                            rendered = (
                                "**Archives for %s** (%d file%s since %s):\n\n%s"
                                % (
                                    target_name, len(archives),
                                    "" if len(archives) == 1 else "s",
                                    since_dt.isoformat(timespec="seconds"),
                                    "\n\n---\n\n".join(blocks),
                                )
                            )
                        log.info(
                            "handlers.get_archive agent=%s target=%s since=%s returned=%d",
                            agent_name, target_name, since_raw, len(archives),
                        )

            out = out[: match.start()] + rendered + out[match.end():]

        return out

    async def _handle_notify_hq(response, collab_ws, platform):
        """Process ``[NOTIFY_HQ ...]`` from a collaborative-workspace agent.

        Delivers the text to HQ's control room (``CHAT_ID`` +
        ``platform.control_room_id``) prefixed with the group name, and
        strips the marker from the group-facing response. Delivery
        failure logs a WARNING but does not surface back to the group —
        the agent can retry on a subsequent turn.
        """
        matches = list(NOTIFY_HQ_PATTERN.finditer(response))
        if not matches:
            return response

        stripped = NOTIFY_HQ_PATTERN.sub("", response).strip()
        hq_chat_id = getattr(_config, "CHAT_ID", None) or 0

        for match in matches:
            attrs = parse_collab_attrs(match.group(1))
            text = attrs.get("text", "")
            if not text:
                log.warning(
                    "[NOTIFY_HQ] malformed from %s: missing text", collab_ws.agent_name,
                )
                continue
            # Contract: truncate to 2000 chars with ellipsis; log truncation.
            if len(text) > 2000:
                log.info(
                    "[NOTIFY_HQ] truncating from %s: %d → 2000 chars",
                    collab_ws.agent_name, len(text),
                )
                text = text[:1997] + "..."
            body = "*[%s]* (`%s`): %s" % (
                collab_ws.display_name, collab_ws.name, text,
            )
            try:
                await platform.send_message(
                    chat_id=hq_chat_id,
                    text=body,
                    thread_id=platform.control_room_id,
                    parse_mode="markdown",
                )
            except Exception as e:
                log.warning("[NOTIFY_HQ] delivery failed for %s: %s", collab_ws.agent_name, e)
                continue
            log.info(
                "collab.notify_hq ws=%s chars=%d", collab_ws.agent_name, len(text),
            )

        return stripped

    async def _handle_workspace_commands(
        response, chat_id, platform, thread_id, *, task_scope=None,
    ):
        """Parse and execute workspace/specialist creation/closure commands from Robyx."""
        # Handle CREATE_WORKSPACE (supports multiple in one response)
        ws_matches = list(CREATE_WORKSPACE_PATTERN.finditer(response))
        instr_matches = list(AGENT_INSTRUCTIONS_PATTERN.finditer(response))
        if ws_matches:
            response = CREATE_WORKSPACE_PATTERN.sub("", response)
            response = AGENT_INSTRUCTIONS_PATTERN.sub("", response)
            response = response.strip()

            for i, ws_match in enumerate(ws_matches):
                ws_name = ws_match.group(1)
                ws_type = ws_match.group(2)
                ws_freq = ws_match.group(3)
                ws_model = ws_match.group(4)
                ws_sched = ws_match.group(5)
                ws_backend = ws_match.group(6)  # None when backend="..." omitted
                instructions = instr_matches[i].group(1).strip() if i < len(instr_matches) else ""

                if len(ws_matches) > 1:
                    try:
                        await platform.send_message(
                            chat_id=chat_id,
                            text="_%d/%d — Creating workspace %s..._" % (i + 1, len(ws_matches), ws_name),
                            thread_id=thread_id,
                            parse_mode="markdown",
                        )
                    except Exception:
                        pass

                rejection_reason: str | None = None
                try:
                    result = await create_workspace(
                        name=ws_name,
                        task_type=ws_type,
                        frequency=ws_freq,
                        model=ws_model,
                        scheduled_at=ws_sched,
                        instructions=instructions,
                        manager=manager,
                        work_dir=str(WORKSPACE),
                        platform=platform,
                        backend=ws_backend,
                        workspace_scope=task_scope,
                    )
                except ValueError as e:
                    # Reserved name / duplicate name — surface the reason
                    # verbatim so Robyx can explain it to the user instead
                    # of the generic failure message.
                    log.warning("create_workspace(%s) rejected: %s", ws_name, e)
                    result = None
                    rejection_reason = str(e)
                except Exception as e:
                    log.error("create_workspace(%s) raised: %s", ws_name, e, exc_info=True)
                    result = None

                if result:
                    response += "\n\nWorkspace *%s* created (topic #%s)." % (
                        result["display_name"], result["thread_id"]
                    )
                elif rejection_reason:
                    response += "\n\nWorkspace *%s* not created: %s." % (
                        ws_name, rejection_reason,
                    )
                else:
                    response += "\n\nFailed to create workspace *%s*." % ws_name

        # Handle CLOSE_WORKSPACE
        close_match = CLOSE_WORKSPACE_PATTERN.search(response)
        if close_match:
            ws_name = close_match.group(1).lower()
            success = await close_workspace(ws_name, manager, platform=platform)
            response = CLOSE_WORKSPACE_PATTERN.sub("", response).strip()
            if success:
                response += "\n\nWorkspace *%s* closed." % ws_name
            else:
                response += "\n\nWorkspace '%s' not found." % ws_name

        # Handle CREATE_SPECIALIST (supports multiple in one response)
        spec_matches = list(CREATE_SPECIALIST_PATTERN.finditer(response))
        spec_instr_matches = list(SPECIALIST_INSTRUCTIONS_PATTERN.finditer(response))
        if spec_matches:
            response = CREATE_SPECIALIST_PATTERN.sub("", response)
            response = SPECIALIST_INSTRUCTIONS_PATTERN.sub("", response)
            response = response.strip()

            for i, spec_match in enumerate(spec_matches):
                spec_name = spec_match.group(1)
                spec_model = spec_match.group(2)
                spec_backend = spec_match.group(3)  # None when backend="..." omitted
                instructions = spec_instr_matches[i].group(1).strip() if i < len(spec_instr_matches) else ""

                rejection_reason = None
                try:
                    result = await create_specialist(
                        name=spec_name,
                        model=spec_model,
                        instructions=instructions,
                        manager=manager,
                        work_dir=str(WORKSPACE),
                        platform=platform,
                        backend=spec_backend,
                    )
                except ValueError as e:
                    log.warning("create_specialist(%s) rejected: %s", spec_name, e)
                    result = None
                    rejection_reason = str(e)
                except Exception as e:
                    log.error("create_specialist(%s) raised: %s", spec_name, e, exc_info=True)
                    result = None

                if result:
                    response += "\n\nSpecialist *%s* created (topic #%s)." % (
                        result["display_name"], result["thread_id"]
                    )
                elif rejection_reason:
                    response += "\n\nSpecialist *%s* not created: %s." % (
                        spec_name, rejection_reason,
                    )
                else:
                    response += "\n\nFailed to create specialist *%s*." % spec_name

        # CREATE_CONTINUOUS interception has moved to
        # `_process_and_send` → `apply_continuous_macros` so both the
        # orchestrator and workspace-agent paths get covered uniformly.

        return response

    def _validate_image_path(raw_path: str, agent_work_dir: str | None) -> bool:
        """Return True iff ``raw_path`` resolves under an allowed root.

        Allowed roots: the agent's ``work_dir`` (its own workspace), the bot's
        ``DATA_DIR``, the system tempdir, and — on POSIX — ``/tmp`` (which on
        macOS lives at ``/private/tmp`` and resolves there). Any other path —
        absolute or escaping via ``..`` — is rejected. This prevents a
        prompt-injection ``[SEND_IMAGE path="/etc/passwd"]`` from exfiltrating
        arbitrary files.
        """
        import tempfile as _tempfile
        from config import DATA_DIR as _DATA_DIR
        try:
            resolved = Path(raw_path).expanduser().resolve()
        except (OSError, ValueError):
            return False
        roots: list[Path] = [
            _DATA_DIR.resolve(),
            Path(_tempfile.gettempdir()).resolve(),
        ]
        if os.name == "posix":
            try:
                roots.append(Path("/tmp").resolve())
            except (OSError, ValueError):
                pass
        if agent_work_dir:
            try:
                roots.append(Path(agent_work_dir).resolve())
            except (OSError, ValueError):
                pass
        for root in roots:
            try:
                resolved.relative_to(root)
                return True
            except ValueError:
                continue
        return False

    async def _handle_media_commands(
        response, chat_id, platform, thread_id, *, agent_work_dir: str | None = None,
    ):
        """Parse and execute [SEND_IMAGE path="..." caption="..."] patterns.

        For each match: strip it from the response text, ask the platform
        adapter to upload the file (the adapter handles size limits via
        media.prepare_image_for_upload). On failure, append a short textual
        notice to the response so the user is never left wondering whether
        the image actually arrived.

        Image paths are validated against an allowlist of roots before any
        filesystem access (agent work_dir, DATA_DIR, tmpdir) — agent-supplied
        paths cannot escape the sandbox.

        Multiple images in one response are sent in order.
        """
        matches = list(SEND_IMAGE_PATTERN.finditer(response))
        if not matches:
            return response

        response = SEND_IMAGE_PATTERN.sub("", response).strip()
        errors = []

        for match in matches:
            path = match.group(1)
            caption = (match.group(2) or "").strip() or None
            if not _validate_image_path(path, agent_work_dir):
                log.warning(
                    "SEND_IMAGE rejected: path %r is outside allowed roots", path,
                )
                errors.append(
                    "Refused to send image `%s` (path outside allowed roots)." % path
                )
                continue
            log.info("SEND_IMAGE: path=%s caption=%r", path, caption)
            try:
                result = await platform.send_photo(
                    chat_id=chat_id,
                    path=path,
                    caption=caption,
                    thread_id=thread_id,
                )
            except Exception as e:
                log.error("SEND_IMAGE failed for %s: %s", path, e, exc_info=True)
                errors.append("Failed to send image `%s`: %s" % (path, e))
                continue
            if result is None:
                errors.append("Failed to send image `%s` (see logs)." % path)

        if errors:
            suffix = "\n\n" + "\n".join(errors)
            response = (response + suffix).strip() if response else suffix.strip()

        return response

    def _parse_remind_thread(attrs: dict) -> int | str | None:
        """Extract and coerce the ``thread=`` attribute from reminder attrs."""
        thread_attr = attrs.get("thread")
        if not thread_attr:
            return None
        return int(thread_attr) if re.fullmatch(r"-?\d+", thread_attr) else thread_attr

    def _queue_action_reminder(
        attrs: dict, text: str, fire_at, target_agent_name: str,
        target_thread, agent, now, task_scope=None,
    ) -> str | None:
        """Queue an action-mode reminder into the timed task queue.

        Returns an error string on failure, or ``None`` on success.
        """
        target_agent = manager.get(target_agent_name)
        if not target_agent:
            return "Reminder rejected: unknown agent '%s'" % target_agent_name
        if target_agent.agent_type not in ("workspace", "specialist"):
            return (
                "Reminder rejected: '%s' is not a workspace or specialist"
                % target_agent_name
            )

        if target_thread is None:
            target_thread = target_agent.thread_id or None

        agent_file_rel = (
            "specialists/%s.md" % target_agent.name
            if target_agent.agent_type == "specialist"
            else "agents/%s.md" % target_agent.name
        )
        task_entry = {
            "id": "r-" + uuid.uuid4().hex[:8],
            "name": "remind-%s-%s" % (target_agent.name, uuid.uuid4().hex[:6]),
            "agent_file": agent_file_rel,
            "prompt": text,
            "type": "one-shot",
            "scheduled_at": fire_at.isoformat(),
            "status": "pending",
            "model": target_agent.model or "balanced",
            "thread_id": str(target_thread) if target_thread is not None else "",
            "description": "REMIND action → @%s" % target_agent.name,
            "created_at": now.isoformat(),
            "source": "remind",
        }
        target_scope = None
        if task_scope is not None:
            target_scope = task_scope.for_parent_channel(target_thread)
            attach_scope(
                task_entry,
                target_scope,
            )
        try:
            _timed_add_task(task_entry, scope=target_scope)
            log.info(
                "REMIND action queued: id=%s fire_at=%s target=@%s "
                "thread=%s prompt=%r (from=%s)",
                task_entry["id"], task_entry["scheduled_at"],
                target_agent.name, target_thread, text[:60], agent.name,
            )
        except (ValueError, OSError) as e:
            log.error("REMIND action enqueue failed: %s", e, exc_info=True)
            return "Reminder could not be scheduled: %s" % e
        return None

    def _queue_text_reminder(
        text: str, fire_at, chat_id, target_thread, agent, now,
        task_scope=None,
    ) -> str | None:
        """Queue a text-mode reminder into the unified queue.

        Returns an error string on failure, or ``None`` on success.
        """
        entry = {
            "id": "r-" + uuid.uuid4().hex[:8],
            "chat_id": chat_id,
            "message": text,
            "fire_at": fire_at.isoformat(),
            "thread_id": target_thread,
            "created_at": now.isoformat(),
            "status": "pending",
        }
        reminder_scope = None
        if task_scope is not None:
            reminder_scope = TaskScope(
                task_scope.platform,
                task_scope.chat_id,
                target_thread,
            )
            attach_scope(
                entry,
                reminder_scope,
            )
        try:
            add_reminder(entry, scope=reminder_scope)
            log.info(
                "REMIND queued: id=%s fire_at=%s thread=%s text=%r (agent=%s)",
                entry["id"], entry["fire_at"], target_thread,
                text[:60], agent.name,
            )
        except (OSError, ValueError) as e:
            log.error("REMIND append failed: %s", e, exc_info=True)
            return "Reminder could not be saved: %s" % e
        return None

    def _handle_remind_commands(
        response, agent, chat_id, thread_id, *, task_scope=None,
    ):
        """Parse and queue ``[REMIND ...]`` requests from an agent response.

        Single dispatch path: parse every match, validate ``text`` and
        ``fire_at``, then route to the right queue based on whether an
        ``agent="name"`` attribute was provided.

        * **text mode** (no ``agent=``): append to the reminder queue via
          ``add_reminder``; the scheduler delivers plain text at
          ``fire_at``. Thread defaults to the channel the caller lives in.
        * **action mode** (``agent="..."``): append to the timed-task
          queue; the scheduler spawns the named workspace or specialist
          at ``fire_at`` with ``text`` as the prompt. Thread defaults to
          the target agent's own channel (so the output lands there).

        Validation failures are appended as inline notices — never
        silently dropped — so the user sees exactly which reminders
        were rejected and why.
        """
        matches = list(REMIND_PATTERN.finditer(response))
        if not matches:
            return response

        response = REMIND_PATTERN.sub("", response).strip()
        errors: list[str] = []
        now = datetime.now(timezone.utc)

        for match in matches:
            attrs = parse_remind_attrs(match.group(1))
            text = attrs.get("text", "").strip()
            if not text:
                errors.append("Reminder rejected: missing `text`.")
                continue
            try:
                fire_at = parse_remind_when(
                    attrs.get("at"), attrs.get("in"), now=now,
                )
            except ValueError as e:
                errors.append("Reminder rejected: %s" % e)
                continue

            target_agent_name = (attrs.get("agent") or "").strip().lower()
            target_thread = _parse_remind_thread(attrs)

            if target_agent_name:
                if target_thread is None:
                    target_thread = thread_id
                err = _queue_action_reminder(
                    attrs, text, fire_at, target_agent_name,
                    target_thread, agent, now, task_scope,
                )
            else:
                if target_thread is None:
                    target_thread = thread_id
                err = _queue_text_reminder(
                    text, fire_at, chat_id, target_thread, agent, now,
                    task_scope,
                )
            if err:
                errors.append(err)

        if errors:
            suffix = "\n\n" + "\n".join(errors)
            response = (response + suffix).strip() if response else suffix.strip()

        return response

    async def _send_response(chat_id, platform, agent, response, thread_id=None):
        if agent.name == "robyx":
            tag = "*Robyx*"
        elif agent.agent_type == "specialist":
            tag = "*%s* [specialist]" % agent.name
        else:
            tag = "*%s*" % agent.name

        # Defense-in-depth final-output scrub (spec 005 T007): every
        # interactive send passes through this single chokepoint, so even
        # if a future code path bypasses apply_continuous_macros the raw
        # [CREATE_CONTINUOUS …] / [CONTINUOUS_PROGRAM] / [STATUS …] tokens
        # cannot reach the user. Idempotent with upstream stripping.
        response = strip_control_tokens_for_user(response)

        if not response or not response.strip():
            log.warning("Empty response from [%s] after stripping patterns", agent.name)
            response = STRINGS["ai_empty"]

        # Use the platform's per-message ceiling (Telegram 4096, Discord 2000,
        # Slack 4000). The tag prefix consumes a few dozen chars, leave a safe
        # margin so the prefixed payload still fits the platform cap.
        max_len = max(getattr(platform, "max_message_length", 4000) - 64, 256)
        chunks = list(split_message(response, max_len=max_len))
        # Agenda-style agents answer in their own topic without a name tag:
        # the topic already says who is talking.
        untagged = (
            uses_agenda_replies(agent.name)
            and thread_id is not None
            and str(thread_id) == str(agent.thread_id)
        )
        for i, chunk in enumerate(chunks):
            try:
                await platform.send_message(
                    chat_id=chat_id,
                    text=chunk if untagged else "%s\n\n%s" % (tag, chunk),
                    thread_id=thread_id,
                    parse_mode="markdown",
                )
            except Exception:
                await platform.send_message(
                    chat_id=chat_id,
                    text=chunk if untagged else "[%s]\n\n%s" % (agent.name, chunk),
                    thread_id=thread_id,
                )
            # Each outgoing message clears Telegram's typing indicator
            # visually. Between chunks we re-assert it so the user keeps
            # seeing "writing..." while more is on the way. Skip on the
            # last chunk so the indicator doesn't linger after the
            # response is complete.
            if i < len(chunks) - 1:
                try:
                    await platform.send_typing(chat_id, thread_id)
                except Exception:
                    pass

    async def handle_voice(platform, msg, msg_ref):
        if not msg.voice_file_id:
            return

        # Voice must cross the same authorization boundary as text.  The old
        # ``@owner_only`` wrapper rejected legitimate collaborative users and,
        # more importantly, the post-transcription call to
        # ``_route_and_process`` always selected the executive invocation
        # profile. Resolve collaborative identity before downloading anything;
        # standalone chats retain the historical global-owner restriction.
        collab_ws = None
        if collab_store is not None:
            collab_ws = collab_store.get_by_chat_id(
                _message_chat_ref(platform, msg),
            )
        if collab_ws is None and not platform.is_owner(msg.user_id):
            log.warning("Rejected non-owner voice message: user=%s", msg.user_id)
            await platform.reply(msg_ref, STRINGS["unauthorized"])
            return

        # Do not pay the download/transcription cost for a turn that the AI
        # boundary is guaranteed to reject. Unknown collaborative members use
        # the same in-memory PARTICIPANT default as the text path; the global
        # owner and persisted operators remain executive. The transcript still
        # re-enters ``handle_message`` below for the authoritative routing
        # decision when participant access is explicitly enabled.
        if collab_ws is not None:
            from authorization import get_user_role
            from collaborative import Role

            voice_role, _ = get_user_role(
                msg.user_id,
                _message_chat_ref(platform, msg),
                collab_store,
                owner_id=getattr(_config, "OWNER_ID", None),
            )
            voice_role = voice_role or Role.PARTICIPANT
            if (
                voice_role is Role.PARTICIPANT
                and getattr(_config, "COLLAB_PARTICIPANT_POLICY", "disabled")
                == "disabled"
            ):
                await platform.reply(msg_ref, STRINGS["collab_participant_disabled"])
                return

        # Early check: if Whisper is not configured, tell the user immediately
        if not voice_available():
            await platform.reply(msg_ref, STRINGS["voice_no_key"])
            return

        await platform.send_typing(msg.chat_id, msg.thread_id)
        tmp_path = await platform.download_voice(msg.voice_file_id)

        try:
            text, error = await transcribe_voice(tmp_path)
        finally:
            # Unlink unconditionally. transcribe_voice catches its own
            # httpx/OS/Key/Value exceptions, but asyncio cancellation and
            # any future exception class would otherwise leak the temp.
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

        if error or not text:
            await platform.reply(msg_ref, error or STRINGS["ai_empty"])
            return

        # Show transcription so the user can see what was said without replaying
        await platform.reply(
            msg_ref,
            STRINGS["voice_transcript"] % text,
            parse_mode="markdown",
        )

        # Re-enter the ordinary message boundary with the transcript. This
        # preserves local-only secret interception and derives the typed
        # participant/operator/owner execution profile from the collaborative
        # role instead of granting voice turns implicit executive authority.
        transcribed_msg = PlatformMessage(
            user_id=msg.user_id,
            chat_id=msg.chat_id,
            text=text,
            thread_id=msg.thread_id,
            command=None,
            args=list(getattr(msg, "args", None) or []),
            user_name=getattr(msg, "user_name", None),
        )
        await handle_message(platform, transcribed_msg, msg_ref)

    async def _route_and_process(platform, msg, msg_ref, text):
        """Resolve which agent should handle *text* and dispatch.

        Routing rules (in order):
        1. Message arrives from a forum topic / thread that maps to a known
           workspace/specialist agent → route to that agent, stay in-thread.
        2. Message arrives from the platform's *main* destination → fall back
           to @mention / focus / Robyx; reply in-place (no thread rewrite).
        3. Message arrives from an un-mapped topic/thread → do NOT invoke any
           AI. Reply in the same thread telling the user the topic is orphaned.
           This prevents silent migration of the conversation to #general,
           which was the old "Robyx stops typing and typing appears in general"
           failure mode.
        """
        thread_id = msg.thread_id
        chat_id = msg.chat_id
        is_main = platform.is_main_thread(chat_id, thread_id)

        if is_main:
            agent, message = manager.resolve_agent(text)
        else:
            route_id = thread_id if thread_id is not None else chat_id
            topic_agent = manager.get_by_thread(route_id)
            if topic_agent is None:
                log.warning(
                    "Message in unmapped channel/thread chat=%s thread=%s — replying with hint",
                    chat_id, thread_id,
                )
                await platform.reply(
                    msg_ref,
                    STRINGS["unmapped_topic"],
                    parse_mode="markdown",
                )
                return
            agent = topic_agent
            message = text

        if not message.strip():
            await platform.reply(msg_ref, STRINGS["empty_message"])
            return

        await _process_and_send(
            agent, message, chat_id, platform, thread_id=thread_id,
            security_context=EXECUTIVE_INVOCATION,
            chat_ref=_message_chat_ref(platform, msg),
        )

    async def handle_message(platform, msg, msg_ref):
        text = msg.text
        if not text:
            return

        # Credential, authority and sandbox assignments are local-only. This
        # guard runs before collaborative routing and logs only the key name,
        # never the supplied value. Collaborative lanes also reject the
        # otherwise owner-HQ-editable OPENAI_API_KEY.
        if await config_commands.reject_sensitive_assignment(
            text,
            platform,
            msg_ref,
        ):
            return

        # ── Collaborative workspace messages bypass owner_only ──
        if collab_store is not None:
            collab_ws = collab_store.get_by_chat_id(
                _message_chat_ref(platform, msg),
            )
            if collab_ws:
                if await config_commands.reject_sensitive_assignment(
                    text,
                    platform,
                    msg_ref,
                    include_chat_secrets=True,
                ):
                    return
                try:
                    async with get_maintenance_gate().shared():
                        await _handle_collaborative_message(
                            platform,
                            msg,
                            msg_ref,
                            collab_ws,
                        )
                except MaintenanceActiveError:
                    await platform.reply(msg_ref, MAINTENANCE_MESSAGE)
                return

        # ── Standard HQ path: owner_only ──
        if not platform.is_owner(msg.user_id):
            log.warning("Rejected non-owner message: user=%s", msg.user_id)
            await platform.reply(msg_ref, STRINGS["unauthorized"])
            return

        # Treat bare "help" in main thread as /help command
        if text.strip().lower() == "help" and platform.is_main_thread(msg.chat_id, msg.thread_id):
            await cmd_help(platform, msg, msg_ref)
            return

        # Platform runners route unknown slash commands through this handler
        # so they are never silently dropped. Collaborative commands were
        # intercepted above; remaining slash commands are not AI prompts.
        if text.lstrip().startswith("/"):
            await platform.reply(msg_ref, STRINGS["unknown_command"])
            return

        try:
            async with get_maintenance_gate().shared():
                if await config_commands.handle_owner_update(
                    text,
                    platform,
                    msg,
                    msg_ref,
                ):
                    return
        except MaintenanceActiveError:
            await platform.reply(msg_ref, MAINTENANCE_MESSAGE)
            return

        log.info(
            "Handling message: user=%s chat=%s thread=%s chars=%d",
            msg.user_id, msg.chat_id, msg.thread_id, len(text),
        )

        async def _early_typing():
            try:
                await platform.send_typing(msg.chat_id, msg.thread_id)
            except Exception as e:
                log.warning(
                    "Early typing send failed (chat=%s thread=%s): %s",
                    msg.chat_id, msg.thread_id, e,
                )

        _spawn_tracked(_early_typing(), name="early_typing")

        await _route_and_process(platform, msg, msg_ref, text)

    async def _handle_collaborative_message(platform, msg, msg_ref, collab_ws):
        """Route a message from a collaborative workspace group.

        Authorization is role-based: owner and operators can give executive
        instructions; participants can converse but the agent treats their
        messages as non-executive context.

        Lifecycle commands (/promote, /demote, /role, /mode, /close) are
        intercepted here before reaching the AI agent.
        """
        from authorization import (
            get_user_role,
            invocation_context_for_role,
        )
        from collaborative import Role

        # OWNER_ID is None when unconfigured: pass through as-is so that
        # get_user_role never matches an unset owner. Membership of the
        # Telegram group is the only authorization signal we have for
        # otherwise-unknown users.
        owner_id = getattr(_config, "OWNER_ID", None)

        role, _ = get_user_role(
            msg.user_id, _message_chat_ref(platform, msg), collab_store,
            owner_id=owner_id,
        )

        # Unknown senders default to PARTICIPANT in-memory only — we trust
        # the OWNER's manual Telegram-group membership. Roles are NEVER
        # mutated by the agent: only /promote and /demote (owner-driven)
        # change persisted roles.
        if role is None:
            role = Role.PARTICIPANT
            log.info(
                "Collaborative [%s]: unknown sender defaulted to PARTICIPANT "
                "(user=%s chat=%s)",
                collab_ws.agent_name, msg.user_id, msg.chat_id,
            )

        # ── Lifecycle commands (intercepted before AI) ──
        text = (msg.text or "").strip()
        if text.startswith("/"):
            handled = await _handle_collab_command(
                platform, msg, msg_ref, collab_ws, role,
            )
            if handled:
                return

        agent = manager.get(collab_ws.agent_name)
        if not agent:
            log.warning(
                "Collaborative workspace %s references unknown agent %s",
                collab_ws.id, collab_ws.agent_name,
            )
            return

        user_display = msg.user_name or str(msg.user_id)
        security_context = invocation_context_for_role(
            role,
            actor_id=msg.user_id,
            collab_workspace_id=collab_ws.id,
        )
        is_executive = security_context.may_dispatch_side_effects

        # Passive mode: respond only to explicit @bot mentions or to
        # messages from executive users (owner/operator). When the
        # platform adapter can't report its handle, mentions are
        # undetectable — fall back to executive-only to fail closed.
        if collab_ws.interaction_mode == "passive":
            bot_username = platform.bot_username
            mentioned = bool(
                bot_username and ("@%s" % bot_username) in (msg.text or "")
            )
            if not mentioned and not is_executive:
                return

        exec_tag = " [EXECUTIVE]" if is_executive else ""
        formatted_text = "[%s (%s)%s] %s" % (
            user_display, role.value, exec_tag, msg.text,
        )

        log.info(
            "Collaborative message: user=%s (%s) chat=%s agent=%s chars=%d",
            msg.user_id, role.value, msg.chat_id, collab_ws.agent_name, len(msg.text),
        )

        async def _early_typing():
            try:
                await platform.send_typing(msg.chat_id, msg.thread_id)
            except Exception:
                pass

        _spawn_tracked(_early_typing(), name="early_typing_collab")

        await _process_and_send(
            agent, formatted_text, msg.chat_id, platform,
            thread_id=msg.thread_id, security_context=security_context,
            chat_ref=_message_chat_ref(platform, msg),
        )

    async def _handle_collab_command(platform, msg, msg_ref, collab_ws, role):
        """Handle lifecycle commands inside a collaborative workspace group.

        Returns True if the message was a recognized command (handled or
        rejected), False if it should be passed to the AI agent.
        """
        from authorization import can_manage_roles
        from collaborative import Role

        text = (msg.text or "").strip()
        parts = text.split(None, 1)
        cmd = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""

        if cmd == "/promote":
            if not can_manage_roles(role):
                await platform.reply(msg_ref, STRINGS["collab_not_owner"])
                return True
            if not arg:
                await platform.reply(msg_ref, STRINGS["collab_promote_usage"])
                return True
            target_id = _parse_user_id(arg)
            if target_id is None:
                await platform.reply(msg_ref, STRINGS["collab_promote_usage"])
                return True
            return await _collab_promote(platform, msg_ref, collab_ws, target_id)

        if cmd == "/demote":
            if not can_manage_roles(role):
                await platform.reply(msg_ref, STRINGS["collab_not_owner"])
                return True
            if not arg:
                await platform.reply(msg_ref, STRINGS["collab_demote_usage"])
                return True
            target_id = _parse_user_id(arg)
            if target_id is None:
                await platform.reply(msg_ref, STRINGS["collab_demote_usage"])
                return True
            return await _collab_demote(platform, msg_ref, collab_ws, target_id)

        if cmd == "/role" or cmd == "/roles":
            return await _collab_show_roles(platform, msg_ref, collab_ws)

        if cmd == "/mode":
            if not can_manage_roles(role):
                await platform.reply(msg_ref, STRINGS["collab_not_owner"])
                return True
            if arg not in ("intelligent", "passive"):
                await platform.reply(msg_ref, STRINGS["collab_mode_usage"])
                return True
            collab_store.update_interaction_mode(collab_ws.id, arg)
            await platform.reply(
                msg_ref,
                STRINGS["collab_mode_changed"] % arg,
                parse_mode="markdown",
            )
            return True

        if cmd == "/close":
            from authorization import can_close_workspace
            if not can_close_workspace(
                role, msg.user_id, collab_ws,
                owner_id=getattr(_config, "OWNER_ID", None),
            ):
                await platform.reply(msg_ref, STRINGS["collab_close_denied"])
                return True
            collab_store.close(collab_ws.id)
            await platform.reply(
                msg_ref,
                STRINGS["collab_close_confirm"] % collab_ws.display_name,
                parse_mode="markdown",
            )
            try:
                await platform.send_message(
                    chat_id=_config.CHAT_ID or 0,
                    text="Collaborative workspace *%s* has been closed." % collab_ws.display_name,
                    thread_id=getattr(platform, "control_room_id", None),
                    parse_mode="markdown",
                )
            except Exception as e:
                log.warning("Failed to notify HQ about collab close: %s", e)
            return True

        return False

    # Spec 007 — mention dialect patterns. Co-located with _parse_user_id;
    # compiled once per make_handlers call (negligible overhead).
    _DISCORD_MENTION_RE = re.compile(r"^<@!?(\d+)>$")
    _SLACK_MENTION_RE = re.compile(r"^<@(U[A-Z0-9]+)>$")

    def _parse_user_id(text: str) -> int | str | None:
        """Spec 007 — cross-platform mention parser.

        Accepts the user-id forms emitted by every supported platform:

        - ``<@123>`` / ``<@!123>`` (Discord, optionally nickname-aware) → ``int``
        - ``<@U12345>`` (Slack, reserved for spec 008) → ``str``
        - ``@123`` / bare ``123`` (Telegram legacy or numeric paste) → ``int``
        - ``@username`` (alphanumeric handle, no resolution) → ``None``
        - garbage / empty → ``None``

        Returns the parsed identifier in its platform-native type so the
        downstream callers can pass it through to
        :meth:`CollabWorkspace.set_role` / ``get_role`` (which accept
        ``int | str``). Note: Slack ids are intentionally not converted
        to int — they are opaque strings like ``"U01ABC"``.
        """
        text = (text or "").strip()
        if not text:
            return None
        # Discord mention: <@id> or <@!id> (nickname-aware).
        m = _DISCORD_MENTION_RE.match(text)
        if m:
            return int(m.group(1))
        # Slack mention: <@U...> — reserved for spec 008, accepted now to
        # avoid a second parser refactor.
        m = _SLACK_MENTION_RE.match(text)
        if m:
            return m.group(1)
        # Telegram legacy / bare numeric: strip optional leading @, parse int.
        bare = text.lstrip("@")
        try:
            return int(bare)
        except ValueError:
            return None

    async def _collab_promote(platform, msg_ref, collab_ws, target_id):
        from collaborative import Role
        current = collab_ws.get_role(target_id)
        if current is None:
            await platform.reply(
                msg_ref, STRINGS["collab_user_not_found"] % target_id,
            )
            return True
        if current == Role.OWNER:
            await platform.reply(msg_ref, STRINGS["collab_cannot_change_owner"])
            return True
        if current == Role.OPERATOR:
            await platform.reply(
                msg_ref,
                STRINGS["collab_already_role"] % (target_id, "operator"),
                parse_mode="markdown",
            )
            return True
        collab_store.update_roles(collab_ws.id, target_id, Role.OPERATOR)
        await platform.reply(
            msg_ref,
            STRINGS["collab_promoted"] % (target_id, "operator"),
            parse_mode="markdown",
        )
        return True

    async def _collab_demote(platform, msg_ref, collab_ws, target_id):
        from collaborative import Role
        current = collab_ws.get_role(target_id)
        if current is None:
            await platform.reply(
                msg_ref, STRINGS["collab_user_not_found"] % target_id,
            )
            return True
        if current == Role.OWNER:
            await platform.reply(msg_ref, STRINGS["collab_cannot_change_owner"])
            return True
        if current == Role.PARTICIPANT:
            await platform.reply(
                msg_ref,
                STRINGS["collab_already_role"] % (target_id, "participant"),
                parse_mode="markdown",
            )
            return True
        collab_store.update_roles(collab_ws.id, target_id, Role.PARTICIPANT)
        await platform.reply(
            msg_ref,
            STRINGS["collab_demoted"] % (target_id, "participant"),
            parse_mode="markdown",
        )
        return True

    async def _collab_show_roles(platform, msg_ref, collab_ws):
        from collaborative import Role
        users = collab_ws.list_users()
        if not users:
            await platform.reply(msg_ref, STRINGS["collab_no_users"])
            return True
        lines = [STRINGS["collab_roles_title"]]
        role_order = {Role.OWNER: 0, Role.OPERATOR: 1, Role.PARTICIPANT: 2}
        for uid, r in sorted(users, key=lambda x: role_order.get(x[1], 99)):
            lines.append("  %s — *%s*" % (uid, r.value))
        await platform.reply(msg_ref, "\n".join(lines), parse_mode="markdown")
        return True

    # ── Collaborative workspace: bot added to a new group ──

    async def _flow_a_post_bind(platform, ws, chat_ref, *, chat_title):
        """Spec 007: post-bind tail of Flow A. Called both by the audit-log
        success path inside ``collab_bot_added`` and by the manual claim
        path in ``_handle_im_the_owner``. Idempotent at the chat-message
        level — duplicate runs would simply re-send the welcome and HQ
        notification, which the callers prevent by gating on a successful
        ``update_chat_id`` transition.

        Steps:

        1. Generate the invite link via ``platform.get_invite_link``.
        2. Read the pre-announced purpose from the seed agent file
           (fallback to ``ws.display_name``).
        3. Post the in-group welcome message.
        4. Notify HQ with the configured purpose and the invite link.
        """
        chat_id = chat_ref.chat_id

        # Generate invite link
        try:
            link = await platform.get_invite_link(chat_id)
            if link:
                collab_store.update_invite_link(ws.id, link)
        except Exception as e:
            log.warning(
                "Failed to generate invite link for collab %s: %s", ws.id, e,
            )

        # Read back the pre-announced purpose from the seed agent file
        # so the welcome + HQ notification reflect real intent (SC-001).
        # Silent fallback to display_name keeps the flow resilient when
        # the file is missing.
        purpose = ws.display_name
        try:
            from config import AGENTS_DIR
            agent_file = AGENTS_DIR / ("%s.md" % ws.agent_name)
            if agent_file.exists():
                for line in agent_file.read_text().splitlines():
                    stripped = line.strip()
                    if not stripped or stripped.startswith("#"):
                        continue
                    purpose = stripped
                    break
        except OSError as e:
            log.warning(
                "Could not read agent file for %s: %s", ws.agent_name, e,
            )

        # Discord persists ``guild:channel`` but discord.py sends to the
        # numeric channel id. Lifecycle messages have no incoming thread id
        # from which the adapter could otherwise derive that destination.
        delivery_chat_id = _native_delivery_chat_id(chat_ref)
        try:
            await platform.send_message(
                chat_id=delivery_chat_id,
                text=STRINGS["collab_welcome_pending"] % (
                    ws.display_name, purpose,
                ),
                parse_mode="markdown",
            )
        except Exception as e:
            log.warning("Failed to send collab welcome: %s", e)

        # Notify in HQ — include purpose (FR-009, SC-001).
        link_text = (
            "\nInvite link: %s" % ws.invite_link if ws.invite_link else ""
        )
        try:
            await platform.send_message(
                chat_id=_config.CHAT_ID if hasattr(_config, "CHAT_ID") else 0,
                text=STRINGS["collab_bot_added_hq_matched"] % (
                    ws.display_name, chat_title, chat_id, purpose, link_text,
                ),
                thread_id=platform.control_room_id,
                parse_mode="markdown",
            )
        except Exception as e:
            log.warning("Failed to send collab HQ notification: %s", e)

        log.info(
            "collab.match ws_id=%s chat_id=%s title=%r purpose=%r",
            ws.id, chat_id, chat_title, purpose,
        )

    async def _handle_im_the_owner(platform, msg, msg_ref):
        """Spec 007: manual-claim escape hatch for Discord guilds where
        the audit-log inviter lookup failed (Forbidden / empty / sustained
        error). The issuing user types ``/im-the-owner <workspace-name>``
        in the target channel; if a pending workspace exists for them on
        the same platform, the bot binds the channel and triggers the
        same downstream flow as the audit-log success path.

        Refusal paths produce deterministic STRINGS so tests can assert
        them verbatim (see ``contracts/im-the-owner.md`` for the matrix).
        Identity-aware: the issuing user must match the pending
        workspace's ``expected_creator_id``.
        """
        if collab_store is None:
            return

        text = (msg.text or "").strip()
        parts = text.split(maxsplit=1)
        if len(parts) < 2:
            await platform.reply(
                msg_ref, STRINGS["im_the_owner_usage"], parse_mode="markdown",
            )
            return
        name = parts[1].strip()
        if not name:
            await platform.reply(
                msg_ref, STRINGS["im_the_owner_usage"], parse_mode="markdown",
            )
            return

        ws = next(
            (w for w in collab_store.list_all() if w.name == name), None,
        )
        if ws is None:
            await platform.reply(
                msg_ref,
                STRINGS["im_the_owner_unknown_workspace"] % name,
                parse_mode="markdown",
            )
            log.info(
                "collab.discord.manual_claim.refused reason=unknown ws=%s by=%s",
                name, msg.user_id,
            )
            return

        if ws.status != "pending":
            await platform.reply(
                msg_ref,
                STRINGS["im_the_owner_already_bound"] % (name, ws.status),
                parse_mode="markdown",
            )
            log.info(
                "collab.discord.manual_claim.refused reason=already_bound "
                "ws=%s status=%s by=%s",
                name, ws.status, msg.user_id,
            )
            return

        # The command is Discord-scoped today (spec 008 will accept Slack
        # workspaces too). Refuse if the pending workspace is bound to
        # another platform.
        if ws.platform != "discord" or (
            ws.expected_platform is not None and ws.expected_platform != "discord"
        ):
            await platform.reply(
                msg_ref,
                STRINGS["im_the_owner_platform_mismatch"] % (
                    name, ws.expected_platform or ws.platform,
                ),
                parse_mode="markdown",
            )
            log.info(
                "collab.discord.manual_claim.refused reason=platform "
                "ws=%s pending_platform=%s by=%s",
                name, ws.expected_platform or ws.platform, msg.user_id,
            )
            return

        if (
            ws.expected_creator_id is not None
            and ws.expected_creator_id != msg.user_id
        ):
            await platform.reply(
                msg_ref,
                STRINGS["im_the_owner_creator_mismatch"] % name,
                parse_mode="markdown",
            )
            log.info(
                "collab.discord.manual_claim.refused reason=creator "
                "ws=%s expected=%s got=%s",
                name, ws.expected_creator_id, msg.user_id,
            )
            return

        # The Discord runner supplies the canonical ``guild:channel`` value;
        # validate it before binding so persistence and subsequent lookups
        # share the same unambiguous identity.
        from collaborative import parse_discord_chat_id

        chat_ref = _message_chat_ref(platform, msg)
        if chat_ref.platform != "discord":
            log.warning(
                "collab.discord.manual_claim: non-Discord message chat=%s — refusing",
                msg.chat_id,
            )
            return
        try:
            parse_discord_chat_id(chat_ref.chat_id)
        except ValueError:
            log.warning(
                "collab.discord.manual_claim: malformed canonical chat_id=%r — refusing",
                chat_ref.chat_id,
            )
            return
        if not collab_store.update_chat_id(
            ws.id, chat_ref, expected_creator_id=msg.user_id,
        ):
            log.warning(
                "collab.discord.manual_claim.bind_failed ws=%s chat=%s by=%s",
                ws.id, chat_ref.chat_id, msg.user_id,
            )
            return
        collab_store.update_roles(ws.id, msg.user_id, _collab_role("owner"))

        log.info(
            "collab.discord.manual_claim ws_id=%s chat=%s by=%s",
            ws.id, chat_ref.chat_id, msg.user_id,
        )
        await _flow_a_post_bind(
            platform, ws, chat_ref, chat_title=ws.display_name,
        )
        await platform.reply(
            msg_ref,
            STRINGS["im_the_owner_success"] % ws.display_name,
            parse_mode="markdown",
        )

    async def collab_bot_added(platform, event):
        """Handle the bot being added to a new chat. Spec 007: signature
        is platform-agnostic — ``event`` is a
        :class:`bot.messaging.base.LifecycleAdded` carrying ``chat_ref``,
        ``chat_title``, ``added_by_id``, ``added_by_name``. Dispatch
        branches on ``event.chat_ref.platform`` where strictly required.

        Two flows:
        A) An agent was told in advance (status="pending") → match and configure.
        B) No pending request → start a real AI-driven setup conversation.

        Unauthorised adders trigger a refusal message, the bot leaves the
        group, HQ is notified, and no CollabWorkspace is persisted (FR-011).
        """
        if collab_store is None:
            return

        chat_ref = event.chat_ref
        chat_id = chat_ref.chat_id
        delivery_chat_id = _native_delivery_chat_id(chat_ref)
        added_by_id = event.added_by_id
        chat_title = event.chat_title or "Unnamed group"

        # Spec 007 — Discord audit-log failure advisory. When the adapter
        # could not resolve the inviter (Forbidden / empty audit log /
        # sustained transient errors) the event arrives with
        # ``added_by_id=None``. On Discord we MUST NOT fall through to
        # the unauthorised-adder refusal flow — the user may have a
        # legitimate pending workspace and needs the ``/im-the-owner``
        # escape hatch. Post the advisory in the channel and exit; the
        # workspace state is unchanged.
        if chat_ref.platform == "discord" and added_by_id is None:
            log.info(
                "collab.discord.audit_log_failed chat=%s title=%r",
                chat_id, chat_title,
            )
            try:
                await platform.send_message(
                    chat_id=delivery_chat_id,
                    text=STRINGS["discord_audit_log_unavailable"],
                    parse_mode="markdown",
                )
            except Exception as e:
                log.warning(
                    "Failed to send Discord audit-log advisory: %s", e,
                )
            return

        # Unauthorised-adder guard (FR-011). Must run BEFORE any persistence
        # so a rejected add never leaves a stale workspace behind.
        from authorization import is_authorised_adder
        owner_id = getattr(_config, "OWNER_ID", None)
        if not is_authorised_adder(added_by_id, collab_store, owner_id=owner_id):
            log.info(
                "collab.unauthorised chat=%s by=%s title=%r",
                chat_id, added_by_id, chat_title,
            )
            try:
                await platform.send_message(
                    chat_id=delivery_chat_id,
                    text=STRINGS["collab_unauthorised_adder"],
                    parse_mode="markdown",
                )
            except Exception as e:
                log.warning("Failed to send unauthorised-adder message: %s", e)

            # Spec 007 — shared-guild policy. ``guild.leave()`` on Discord
            # evicts the bot from EVERY channel in the guild simultaneously
            # (Discord has no per-channel leave). If another active or
            # setup workspace lives in this guild, leaving would orphan
            # those workspaces — refuse and let the refusal message stay
            # in the offending channel only. Telegram is unaffected: its
            # chats are 1:1 to workspaces so ``find_active_in_guild``
            # never returns peers there.
            should_leave = True
            if chat_ref.platform == "discord":
                try:
                    guild_id_str, _ = chat_ref.chat_id.split(":", 1)
                except ValueError:
                    guild_id_str = chat_ref.chat_id
                peers = collab_store.find_active_in_guild(guild_id_str)
                if peers:
                    log.info(
                        "collab.leave_chat.skipped guild=%s active_count=%d "
                        "reason=shared_guild",
                        guild_id_str, len(peers),
                    )
                    should_leave = False
            if should_leave:
                try:
                    await platform.leave_chat(chat_id)
                except NotImplementedError:
                    log.warning(
                        "leave_chat not supported on %s; cannot auto-leave "
                        "unauthorised add",
                        type(platform).__name__,
                    )
                except Exception as e:
                    log.warning(
                        "leave_chat failed for chat %s: %s", chat_id, e,
                    )
            try:
                await platform.send_message(
                    chat_id=getattr(_config, "CHAT_ID", None) or 0,
                    text=STRINGS["collab_unauthorised_adder_hq"] % (
                        chat_title, chat_id, added_by_id,
                    ),
                    thread_id=platform.control_room_id,
                    parse_mode="markdown",
                )
            except Exception as e:
                log.warning("Failed to notify HQ about unauthorised add: %s", e)
            return

        # Flow A: only match pending workspaces explicitly bound to the
        # user who added the bot AND whose ``expected_platform`` matches
        # the platform of this lifecycle event. Without the platform
        # filter, a Telegram user id ``42`` could hijack a pending
        # workspace pre-announced for a Discord user with the same id
        # (FR-013, spec 007).
        pending = (
            collab_store.list_pending_for_creator(
                added_by_id, platform=chat_ref.platform,
            )
            if added_by_id is not None else []
        )

        # FR-013: log cross-platform refusals explicitly. A pending
        # workspace exists for this creator on a different platform —
        # we leave it pending and fall through to Flow B. The orchestrator
        # can re-announce on the correct platform or the user can use
        # /im-the-owner on Discord to manually claim it.
        if not pending and added_by_id is not None:
            unfiltered = collab_store.list_pending_for_creator(added_by_id)
            for ws in unfiltered:
                if (
                    ws.expected_platform is not None
                    and ws.expected_platform != chat_ref.platform
                ):
                    log.info(
                        "collab.match.platform_mismatch ws_id=%s expected=%s got=%s",
                        ws.id, ws.expected_platform, chat_ref.platform,
                    )

        if pending:
            ws = sorted(pending, key=lambda w: w.created_at, reverse=True)[0]
            if not collab_store.update_chat_id(
                ws.id, chat_ref, expected_creator_id=added_by_id,
            ):
                log.warning(
                    "Could not bind pending workspace %s to chat %s (creator=%s)",
                    ws.id, chat_id, added_by_id,
                )
                return
            collab_store.update_roles(ws.id, added_by_id, _collab_role("owner"))
            await _flow_a_post_bind(
                platform, ws, chat_ref, chat_title=chat_title,
            )
            return

        # Flow B: no pending request — create a provisional workspace and
        # ask directly in the group what the user wants to do.
        log.info(
            "Bot added to unknown group: chat_id=%s title=%r by=%s — starting in-group setup",
            chat_id, chat_title, added_by_id,
        )
        import re as _re
        safe_name = _re.sub(r'[^a-z0-9-]', '-', chat_title.lower().strip()).strip('-') or "collab"
        safe_name = "collab-%s" % safe_name

        # Avoid name collisions
        base_name = safe_name
        counter = 1
        while manager.get(safe_name):
            safe_name = "%s-%d" % (base_name, counter)
            counter += 1

        ws_id = "collab-%s" % uuid.uuid4().hex[:8]
        ws = CollabWorkspace(
            id=ws_id,
            name=safe_name,
            display_name=chat_title,
            agent_name=safe_name,
            chat_id=chat_id,
            platform=chat_ref.platform,
            interaction_mode="intelligent",
            status="setup",
            created_by=added_by_id or 0,
            roles={str(added_by_id): "owner"} if added_by_id else {},
        )

        # Register the agent first, write its instructions, then publish the
        # workspace to the routing store. This order closes the race where a
        # message arriving between store.add() and manager.add_agent() would
        # fail to find a registered agent.
        agent = manager.add_agent(
            name=safe_name,
            work_dir=str(WORKSPACE),
            description="[Collab] %s (setup)" % chat_title,
            agent_type="workspace",
            thread_id=None,
        )
        agent.collab_workspace_id = ws_id

        from config import AGENTS_DIR
        agent_file = AGENTS_DIR / ("%s.md" % safe_name)
        try:
            AGENTS_DIR.mkdir(parents=True, exist_ok=True)
            # Minimal "setup in progress" marker so the agent's system
            # prompt is unambiguous during the setup window. The real
            # purpose is written in by `_handle_collab_setup_complete`.
            agent_file.write_text(
                "# %s\n\n"
                "Collaborative workspace in setup phase — awaiting "
                "[COLLAB_SETUP_COMPLETE purpose=\"...\" inherit=\"...\" "
                "inherit_memory=\"true|false\"] marker from the setup agent.\n"
                % chat_title
            )
        except OSError as e:
            log.error(
                "Failed to write agent file for collab workspace %s: %s — "
                "rolling back agent registration",
                ws_id, e,
            )
            # Roll back the provisional agent so the manager state is clean.
            try:
                manager.remove_agent(safe_name)
            except Exception:
                log.exception("Rollback remove_agent(%s) also failed", safe_name)
            return

        collab_store.add(ws)
        manager.save_state()

        # Generate invite link
        try:
            link = await platform.get_invite_link(chat_id)
            if link:
                collab_store.update_invite_link(ws_id, link)
        except Exception as e:
            log.warning("Failed to generate invite link for collab %s: %s", ws_id, e)

        # Light HQ notification — setup in progress. The real notification
        # (with captured purpose / inheritance) fires when the setup agent
        # emits [COLLAB_SETUP_COMPLETE].
        try:
            await platform.send_message(
                chat_id=getattr(_config, "CHAT_ID", None) or 0,
                text=STRINGS["collab_bot_added_hq_pending"] % (chat_title, chat_id),
                thread_id=platform.control_room_id,
                parse_mode="markdown",
            )
        except Exception as e:
            log.warning("Failed to notify HQ about new group: %s", e)

        log.info(
            "collab.setup.bootstrap ws_id=%s chat_id=%s title=%r by=%s",
            ws_id, chat_id, chat_title, added_by_id,
        )

        # Flow B's first in-group message is a REAL AI turn (SC-004), not
        # a byte-identical template. `_process_and_send` handles typing,
        # interrupt, marker processing, and response delivery — including
        # parsing any immediate [COLLAB_SETUP_COMPLETE] the agent emits.
        bootstrap = COLLAB_BOOTSTRAP_PROMPT.format(
            chat_title=chat_title,
            added_by_id=added_by_id if added_by_id is not None else "unknown",
        )
        try:
            await _process_and_send(
                agent, bootstrap, delivery_chat_id, platform,
                thread_id=None, security_context=SYSTEM_INVOCATION,
                chat_ref=chat_ref,
            )
        except Exception as e:
            log.error("Flow-B bootstrap AI turn failed for %s: %s", ws_id, e, exc_info=True)

    async def collab_bot_removed(platform, event):
        """Close the collaborative workspace when the bot is removed from a
        chat. Spec 007: ``event`` is a
        :class:`bot.messaging.base.LifecycleRemoved` carrying ``chat_ref``
        and ``chat_title``.

        On Discord the adapter emits a sentinel
        ``chat_ref.chat_id == "<guild>:0"`` for guild-wide removals — the
        handler iterates :meth:`CollabStore.find_active_in_guild` so every
        workspace bound to a channel of that guild is closed.

        Contract: ``contracts/lifecycle-events.md``. Persistence happens
        BEFORE the HQ notification so a crash in between keeps the
        registry correct (a missed notification is acceptable).
        """
        if collab_store is None:
            return
        chat_ref = event.chat_ref
        chat_id = chat_ref.chat_id
        chat_title = event.chat_title or "Unknown group"

        # Discord guild-remove sentinel: ``<guild>:0`` means "the bot was
        # evicted from the whole guild; close every workspace bound to any
        # of its channels". Telegram chat ids never contain a colon, so
        # this branch is Discord-only by construction.
        if chat_ref.platform == "discord" and chat_id.endswith(":0"):
            guild_id, _ = chat_id.split(":", 1)
            affected = collab_store.find_active_in_guild(guild_id)
            if not affected:
                log.info(
                    "collab.archive guild=%s title=%r — no matching workspace",
                    guild_id, chat_title,
                )
                return
            for ws in affected:
                if not collab_store.close(ws.id):
                    log.warning(
                        "collab.archive close() refused for ws=%s (chat_id=%s)",
                        ws.id, ws.chat_id,
                    )
                    continue
                log.info(
                    "collab.archive ws_id=%s chat_id=%s title=%r reason=guild_remove",
                    ws.id, ws.chat_id, chat_title,
                )
                try:
                    await platform.send_message(
                        chat_id=getattr(_config, "CHAT_ID", None) or 0,
                        text=STRINGS["collab_bot_removed_hq"] % ws.display_name,
                        thread_id=platform.control_room_id,
                        parse_mode="markdown",
                    )
                except Exception as e:
                    log.warning("HQ notification (bot_removed) failed: %s", e)
            return

        ws = collab_store.get_by_chat_id(chat_ref)
        if ws is None:
            log.info(
                "collab.archive chat_id=%s title=%r — no matching workspace",
                chat_id, chat_title,
            )
            return
        if not collab_store.close(ws.id):
            log.warning(
                "collab.archive close() refused for ws=%s (chat_id=%s)",
                ws.id, chat_id,
            )
            return
        log.info(
            "collab.archive ws_id=%s chat_id=%s title=%r reason=bot_removed",
            ws.id, chat_id, chat_title,
        )
        try:
            await platform.send_message(
                chat_id=getattr(_config, "CHAT_ID", None) or 0,
                text=STRINGS["collab_bot_removed_hq"] % ws.display_name,
                thread_id=platform.control_room_id,
                parse_mode="markdown",
            )
        except Exception as e:
            log.warning("HQ notification (bot_removed) failed: %s", e)

    async def collab_bot_migrated(platform, event):
        """Rebind a collaborative workspace on supergroup migration. Spec
        007: ``event`` is a :class:`bot.messaging.base.LifecycleMigrated`
        carrying ``old_chat_ref`` and ``new_chat_ref``. Discord does not
        emit migration events (no supergroup equivalent); this path is
        Telegram-only by construction today.

        Contract: ``contracts/lifecycle-events.md``. Status is unchanged;
        ``chat_id`` is rebound atomically via ``collab_store.migrate_chat_id``.
        """
        if collab_store is None:
            return
        old_chat_ref = event.old_chat_ref
        new_chat_ref = event.new_chat_ref
        old_chat_id = old_chat_ref.chat_id
        new_chat_id = new_chat_ref.chat_id
        ws = collab_store.get_by_chat_id(old_chat_ref)
        if ws is None:
            log.info(
                "collab.migrate old_chat_id=%s → new_chat_id=%s — no matching workspace",
                old_chat_id, new_chat_id,
            )
            return
        if not collab_store.migrate_chat_id(old_chat_ref, new_chat_ref):
            log.warning(
                "collab.migrate refused for ws=%s (%s → %s)",
                ws.id, old_chat_id, new_chat_id,
            )
            return
        log.info(
            "collab.migrate ws_id=%s old_chat_id=%s new_chat_id=%s",
            ws.id, old_chat_id, new_chat_id,
        )
        try:
            await platform.send_message(
                chat_id=getattr(_config, "CHAT_ID", None) or 0,
                text=STRINGS["collab_migrated_hq"] % (ws.display_name, new_chat_id),
                thread_id=platform.control_room_id,
                parse_mode="markdown",
            )
        except Exception as e:
            log.warning("HQ notification (bot_migrated) failed: %s", e)

    def _collab_role(role_str):
        """Coerce a stored role string to a ``Role`` enum, tolerating typos.

        Returns ``Role.PARTICIPANT`` as a safe fallback when ``role_str``
        is not a known value — prevents Flow A from crashing on a
        hand-edited ``collaborative_workspaces.json``. The anomaly is
        logged so the misconfiguration surfaces.
        """
        from collaborative import Role
        try:
            return Role(role_str)
        except ValueError:
            log.warning(
                "Unknown role string %r in collaborative store; falling back to PARTICIPANT",
                role_str,
            )
            return Role.PARTICIPANT

    result = {
        "start": _known_destination_only(_maintenance_command_only(cmd_help)),
        "help": _known_destination_only(_maintenance_command_only(cmd_help)),
        "workspaces": _known_destination_only(_maintenance_command_only(cmd_workspaces)),
        "specialists": _known_destination_only(_maintenance_command_only(cmd_specialists)),
        "status": _known_destination_only(_maintenance_command_only(cmd_status)),
        "reset": _known_destination_only(_maintenance_command_only(cmd_reset)),
        "clear": _known_destination_only(_maintenance_command_only(cmd_clear)),
        "focus": _known_destination_only(_maintenance_command_only(cmd_focus)),
        "ping": _known_destination_only(_maintenance_command_only(cmd_ping)),
        "checkupdate": _known_destination_only(_maintenance_command_only(cmd_checkupdate)),
        "doupdate": _known_destination_only(cmd_doupdate),
        "stop": _known_destination_only(_maintenance_command_only(cmd_stop)),
        "resume": _known_destination_only(_maintenance_command_only(cmd_resume)),
        "complete": _known_destination_only(_maintenance_command_only(cmd_complete)),
        "delete": _known_destination_only(_maintenance_command_only(cmd_delete)),
        "voice": _known_destination_only(_maintenance_command_only(handle_voice)),
        "message": _known_destination_only(_maintenance_command_only(handle_message)),
    }

    # Spec 006 — [GET_EVENTS] handler is always exposed; it has no
    # collab dependency and is used by every executive-authorised agent.
    result["_handle_get_events"] = _handle_get_events
    # Spec 007.1 — [GET_ARCHIVE] handler exposed for tests.
    result["_handle_get_archive"] = _handle_get_archive

    if collab_store is not None:
        result["collab_bot_added"] = _maintenance_event_only(collab_bot_added)
        result["collab_bot_removed"] = _maintenance_event_only(collab_bot_removed)
        result["collab_bot_migrated"] = _maintenance_event_only(collab_bot_migrated)
        # Spec 007 — Discord audit-log fallback. Exposed via the same
        # command dispatcher as cmd_help / cmd_status so it surfaces as
        # ``/im-the-owner`` on Discord (and on Slack post-spec-008).
        # Keyed with the hyphenated form to match the COMMANDS tuple in
        # ``_run_discord``.
        result["im-the-owner"] = _maintenance_command_only(_handle_im_the_owner)
        # Exposed for unit tests; stable internal API, not user commands.
        result["_handle_collab_announce"] = _handle_collab_announce
        result["_handle_collab_setup_complete"] = _handle_collab_setup_complete
        result["_handle_collab_send"] = _handle_collab_send
        result["_handle_notify_hq"] = _handle_notify_hq
        result["_handle_im_the_owner"] = _handle_im_the_owner
        # Spec 007 — cross-platform mention parser exposed for unit tests.
        result["_parse_user_id"] = _parse_user_id

    return result
