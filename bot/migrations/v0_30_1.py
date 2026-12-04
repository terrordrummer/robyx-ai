"""0.30.0 → 0.30.1 — per-agent file folders (no-op migration).

Every agent gets ``data/files/<agent>/`` for the files it attaches or
uploads, created on first use. No persisted state is rewritten; the
changed system prompt reaches existing agents through the updater's
session invalidation (``bot/agent_files.py`` is a global trigger). The
migration keeps multi-version update jumps continuous.
"""

from __future__ import annotations

from .base import Migration, MigrationContext


async def upgrade(ctx: MigrationContext) -> None:
    return None


MIGRATION = Migration(
    from_version="0.30.0",
    to_version="0.30.1",
    description="per-agent file folders for attachments and uploads",
    upgrade=upgrade,
)
