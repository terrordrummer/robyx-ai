"""Instance-level operator settings that live outside the code tree.

An installation sometimes needs rules that belong to its owner rather than to
any workspace: an e-mail policy, a list of tools scheduled runs must never
use, or a reply style for one agent. Keeping those rules in local files and
environment variables lets the installation update to any release without
carrying local code changes.

All settings here are local-only (never chat-editable) and are read at call
time so a service restart is the only step needed after changing them.

* ``ROBYX_OPERATOR_INSTRUCTIONS``: path of a Markdown file prepended to every
  agent prompt (interactive, scheduled and continuous).
* ``ROBYX_UNATTENDED_INSTRUCTIONS``: path of a Markdown file prepended as well
  when nobody is at the keyboard: scheduled and continuous runs, and turns
  started by anyone other than the owner.
* ``ROBYX_CLAUDE_SCHEDULED_DENIED_TOOLS``: space- or comma-separated Claude
  tool names passed to ``--disallowedTools`` for scheduled Claude runs.
* ``ROBYX_AGENDA_REPLY_AGENTS``: space- or comma-separated agent names whose
  interactive replies use the structured agenda format of
  :mod:`agenda_reply`.

A configured instruction file that cannot be read is logged and skipped. The
agent still answers: a missing policy file must never take an installation
offline.
"""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path

log = logging.getLogger("robyx.operator")

OPERATOR_INSTRUCTIONS_ENV = "ROBYX_OPERATOR_INSTRUCTIONS"
UNATTENDED_INSTRUCTIONS_ENV = "ROBYX_UNATTENDED_INSTRUCTIONS"
SCHEDULED_DENIED_TOOLS_ENV = "ROBYX_CLAUDE_SCHEDULED_DENIED_TOOLS"
AGENDA_REPLY_AGENTS_ENV = "ROBYX_AGENDA_REPLY_AGENTS"

_LIST_SPLIT = re.compile(r"[\s,]+")


def _env_list(key: str) -> list[str]:
    raw = os.environ.get(key, "")
    return [item for item in _LIST_SPLIT.split(raw.strip()) if item]


def _read_section(key: str) -> str:
    raw = os.environ.get(key, "").strip()
    if not raw:
        return ""
    path = Path(os.path.expanduser(raw))
    try:
        return path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        log.error(
            "%s points to %s, which cannot be read (%s); continuing without it",
            key, path, exc.__class__.__name__,
        )
        return ""


def operator_prompt(prompt: str | None, *, unattended: bool = False) -> str | None:
    """Prepend the configured operator sections to ``prompt``.

    Returns ``prompt`` unchanged when no section is configured or readable.
    """
    keys = [OPERATOR_INSTRUCTIONS_ENV]
    if unattended:
        keys.append(UNATTENDED_INSTRUCTIONS_ENV)
    sections = [section for section in (_read_section(key) for key in keys) if section]
    if not sections:
        return prompt
    return "\n\n".join(section for section in [*sections, prompt or ""] if section)


def scheduled_denied_tools() -> list[str]:
    """Claude tool names that scheduled runs must never use."""
    return _env_list(SCHEDULED_DENIED_TOOLS_ENV)


def agenda_reply_agents() -> frozenset[str]:
    """Agent names that answer with the structured agenda format."""
    return frozenset(name.lower() for name in _env_list(AGENDA_REPLY_AGENTS_ENV))


def uses_agenda_replies(agent_name: str) -> bool:
    return agent_name.lower() in agenda_reply_agents()
