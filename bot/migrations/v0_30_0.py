"""0.29.4 → 0.30.0 — self-maintaining installations (no-op migration).

The release adds the AI CLI self-update, sets conflicting local code changes
aside instead of rolling an update back, and moves instance-level policy
(operator instructions, scheduled tool limits, agenda replies, daily task
time zones) into supported settings. None of this rewrites persisted state;
the migration keeps multi-version update jumps continuous.
"""

from __future__ import annotations

from .base import Migration, MigrationContext


async def upgrade(ctx: MigrationContext) -> None:
    return None


MIGRATION = Migration(
    from_version="0.29.4",
    to_version="0.30.0",
    description="self-maintaining installations: AI CLI self-update, parked local changes",
    upgrade=upgrade,
)
