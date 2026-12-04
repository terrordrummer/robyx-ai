"""Robyx — per-agent file folders for attachments and uploads.

AI CLIs keep the files their tools save (an email attachment downloaded
by a connector, a fetched document) inside their own private folder, for
example ``~/.claude/`` for Claude Code. The same CLIs refuse to attach or
upload a file from that folder by reference, so an agent that downloads
an attachment and then tries to put it in an email draft fails with a
vague "cannot be attached by reference from here".

Robyx therefore gives every agent a plain folder of its own under
``data/files/<agent>/`` and tells it, in its system prompt, to copy such
files there before attaching or uploading them. The folder is private to
the Robyx user (mode 0700) and temporary: files older than
``ROBYX_FILES_RETENTION_DAYS`` (default 7) are deleted.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import time
from pathlib import Path

import config

log = logging.getLogger("robyx.agent_files")

DEFAULT_RETENTION_DAYS = 7
PURGE_INTERVAL_SECONDS = 3600

_SAFE_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_last_purge = 0.0


def retention_days() -> int:
    """Days a file may stay in an agent's folder (``ROBYX_FILES_RETENTION_DAYS``)."""
    raw = os.environ.get("ROBYX_FILES_RETENTION_DAYS", "").strip()
    if not raw:
        return DEFAULT_RETENTION_DAYS
    try:
        days = int(raw)
    except ValueError:
        log.warning("ROBYX_FILES_RETENTION_DAYS=%r is not a whole number; using %d",
                    raw, DEFAULT_RETENTION_DAYS)
        return DEFAULT_RETENTION_DAYS
    return max(1, days)


def files_root() -> Path:
    """The folder that holds every agent's file folder: ``data/files/``."""
    return Path(config.DATA_DIR) / "files"


def _folder_name(agent_name: str) -> str:
    name = (agent_name or "").strip().lower()
    if _SAFE_NAME.match(name) and name not in (".", ".."):
        return name
    slug = re.sub(r"[^a-z0-9._-]+", "-", name).strip(".-")[:48] or "agent"
    digest = hashlib.sha256((agent_name or "").encode("utf-8")).hexdigest()[:8]
    return "%s-%s" % (slug, digest)


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        path.chmod(0o700)
    except OSError as exc:
        log.debug("Could not restrict %s to its owner: %s", path, exc)


def agent_files_dir(agent_name: str) -> Path:
    """Create (if needed) and return the file folder of one agent."""
    root = files_root()
    _ensure_private_dir(root)
    folder = root / _folder_name(agent_name)
    _ensure_private_dir(folder)
    return folder


def purge_expired(now: float | None = None) -> int:
    """Delete files older than the retention period; return how many went.

    Agent folders themselves stay; empty folders inside them are removed.
    Symbolic links are removed by their own age and never followed.
    """
    root = files_root()
    if not root.is_dir():
        return 0
    cutoff = (time.time() if now is None else now) - retention_days() * 86400
    removed = 0
    for agent_dir in root.iterdir():
        if agent_dir.is_symlink() or not agent_dir.is_dir():
            continue
        for current, dirs, files in os.walk(agent_dir, topdown=False):
            base = Path(current)
            for name in files:
                path = base / name
                try:
                    if path.lstat().st_mtime < cutoff:
                        path.unlink()
                        removed += 1
                except OSError as exc:
                    log.debug("Could not remove expired file %s: %s", path, exc)
            for name in dirs:
                path = base / name
                try:
                    if path.is_symlink():
                        if path.lstat().st_mtime < cutoff:
                            path.unlink()
                            removed += 1
                    elif not any(path.iterdir()):
                        path.rmdir()
                except OSError as exc:
                    log.debug("Could not tidy %s: %s", path, exc)
    if removed:
        log.info("Removed %d expired file(s) from %s", removed, root)
    return removed


def _purge_now_and_then() -> None:
    global _last_purge
    now = time.time()
    if now - _last_purge < PURGE_INTERVAL_SECONDS:
        return
    _last_purge = now
    try:
        purge_expired(now)
    except OSError as exc:
        log.warning("Could not purge expired agent files: %s", exc)


def prompt_block(agent_name: str) -> str:
    """The system-prompt section that tells an agent where its files go.

    Returns an empty string when the folder cannot be created, so a
    read-only or full disk never blocks a turn.
    """
    try:
        folder = agent_files_dir(agent_name)
    except OSError as exc:
        log.warning("No file folder for agent %r: %s", agent_name, exc)
        return ""
    _purge_now_and_then()
    return (
        "## Files to attach or upload\n\n"
        "Your file folder is `%s/`. Keep in it every file you are going to "
        "attach, upload or send: an attachment for an email draft, a document "
        "for an upload tool, a picture for the chat.\n\n"
        "A file that a tool saved for you (an email attachment you downloaded, "
        "a document you fetched) usually sits in the AI CLI's own private "
        "folder, such as `~/.claude/` for Claude Code. Tools refuse to attach "
        "or upload a file from there by reference. Copy it into your file "
        "folder first, keeping its original file name, and attach or upload "
        "the copy.\n\n"
        "Delete a copy once the draft or upload is done. Files left in this "
        "folder are deleted after %d days."
    ) % (folder, retention_days())
