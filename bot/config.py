"""Robyx — Configuration loader.

All configuration comes from .env — no hardcoded paths, tokens, or IDs.
"""

import json
import logging
import os
from pathlib import Path

from dotenv import load_dotenv

from config_schema import typed_env

try:  # PyYAML is optional at import time so the test suite can stub it.
    import yaml  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - exercised only when dep is missing
    yaml = None  # type: ignore[assignment]

_log = logging.getLogger("robyx.config")

# Project root is one level up from bot/
PROJECT_ROOT = Path(__file__).parent.parent
BOT_DIR = Path(__file__).parent


TEMPLATES_DIR = PROJECT_ROOT / "templates"


def _load_prompt(filename: str) -> str:
    """Load a system prompt from ``templates/``, stripped of surrounding blanks.

    Prompts are stored as standalone ``.md`` files so they can be diffed,
    edited, and version-controlled without touching Python. The three
    canonical ones (orchestrator, workspace agent, focused agent) are
    required at import time; other callers may add more over time.
    """
    return (TEMPLATES_DIR / filename).read_text().strip()


load_dotenv(PROJECT_ROOT / ".env")


def _env(new_key, old_key, default=None):
    """Read an env var with legacy-name fallback for kael-ops → robyx migration."""
    return os.environ.get(new_key) or os.environ.get(old_key) or default


def _int_env(new_key: str, old_key: str, default: int = 0):
    """Read an integer env var with legacy fallback.  Non-numeric values → None."""
    raw = _env(new_key, old_key, str(default))
    try:
        return int(raw)
    except (ValueError, TypeError):
        _log.warning("Non-integer value for %s/%s: %r — using None", new_key, old_key, raw)
        return None


# ── Required ──
BOT_TOKEN = _env("ROBYX_BOT_TOKEN", "KAELOPS_BOT_TOKEN")
CHAT_ID = _int_env("ROBYX_CHAT_ID", "KAELOPS_CHAT_ID")
OWNER_ID = _int_env("ROBYX_OWNER_ID", "KAELOPS_OWNER_ID")
AI_BACKEND = typed_env("AI_BACKEND", os.environ.get("AI_BACKEND", "claude"))
AI_CLI_PATH = typed_env(
    "AI_CLI_PATH", os.environ.get("AI_CLI_PATH", ""),
)  # empty → auto-detected lazily in ai_backend.create_backend()
CLAUDE_PERMISSION_MODE = typed_env(
    "CLAUDE_PERMISSION_MODE", os.environ.get("CLAUDE_PERMISSION_MODE", ""),
)
PLATFORM = typed_env(
    "ROBYX_PLATFORM", _env("ROBYX_PLATFORM", "KAELOPS_PLATFORM", "telegram"),
)

_collab_participant_policy_raw = os.environ.get(
    "COLLAB_PARTICIPANT_POLICY", "disabled",
).strip().lower()
if _collab_participant_policy_raw in {"read-only", "disabled"}:
    COLLAB_PARTICIPANT_POLICY = _collab_participant_policy_raw
else:
    # Security-sensitive and deliberately local-only: unlike chat-editable
    # settings this invalid value fails closed instead of blocking startup.
    _log.error(
        "Invalid COLLAB_PARTICIPANT_POLICY=%r — participant AI turns disabled",
        _collab_participant_policy_raw,
    )
    COLLAB_PARTICIPANT_POLICY = "disabled"

# ── Slack ──
SLACK_BOT_TOKEN = os.environ.get("SLACK_BOT_TOKEN", "")  # xoxb-...
SLACK_APP_TOKEN = os.environ.get("SLACK_APP_TOKEN", "")   # xapp-... (Socket Mode)
SLACK_CHANNEL_ID = os.environ.get("SLACK_CHANNEL_ID", "")  # control room channel ID
SLACK_OWNER_ID = os.environ.get("SLACK_OWNER_ID", "")

# ── Discord (used when PLATFORM=discord) ──
DISCORD_BOT_TOKEN = os.environ.get("DISCORD_BOT_TOKEN", "")
DISCORD_GUILD_ID = _int_env("DISCORD_GUILD_ID", "", 0)
DISCORD_OWNER_ID = _int_env("DISCORD_OWNER_ID", "", 0)
DISCORD_CONTROL_CHANNEL_ID = _int_env("DISCORD_CONTROL_CHANNEL_ID", "", 0)


def _int_env_with_default(name: str, default: int) -> int:
    """Read an integer env var, falling back to ``default`` on missing,
    non-numeric, or negative values (with a WARN log on the bad-value
    path). Spec 007: used for the ``DISCORD_INVITE_*`` knobs where
    ``0`` is the operator's "no limit" sentinel — accepted — but a
    negative value is operator error and must fall back rather than
    propagate into ``channel.create_invite(max_age=...)``.
    """
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        _log.warning(
            "Invalid integer value for %s: %r — falling back to default %d",
            name, raw, default,
        )
        return default
    if value < 0:
        _log.warning(
            "Negative value for %s: %d — falling back to default %d",
            name, value, default,
        )
        return default
    return value


# Spec 007 — Discord invite-link knobs. ``0`` is the operator-allowed
# "no limit" sentinel per Discord's create_invite API; negative values
# are operator errors and fall back to the defaults with a WARN log.
DISCORD_INVITE_TTL_DAYS = _int_env_with_default("DISCORD_INVITE_TTL_DAYS", 7)
DISCORD_INVITE_MAX_USES = _int_env_with_default("DISCORD_INVITE_MAX_USES", 10)

# ── Optional ──
WORKSPACE = typed_env(
    "ROBYX_WORKSPACE",
    _env("ROBYX_WORKSPACE", "KAELOPS_WORKSPACE", os.path.expanduser("~/Workspace")),
    as_type=Path,
)
OPENAI_API_KEY = typed_env("OPENAI_API_KEY", os.environ.get("OPENAI_API_KEY", ""))
SCHEDULER_INTERVAL = typed_env(
    "SCHEDULER_INTERVAL", os.environ.get("SCHEDULER_INTERVAL", "60"), as_type=int,
)  # unified scheduler tick
UPDATE_CHECK_INTERVAL = typed_env(
    "UPDATE_CHECK_INTERVAL",
    os.environ.get("UPDATE_CHECK_INTERVAL", "3600"),
    as_type=int,
)  # 1 hour
# Keep the AI CLI current from inside Robyx (daily, verified, rolled back on
# failure), so a stale CLI never needs an operator at the machine.
AI_CLI_AUTO_UPDATE = typed_env(
    "AI_CLI_AUTO_UPDATE", os.environ.get("AI_CLI_AUTO_UPDATE", "true"),
) == "true"
AI_CLI_UPDATE_INTERVAL_SECONDS = 86_400


# ── Model preferences ─────────────────────────────────────────────────────
#
# Model selection lives in ``models.yaml`` at the repo root. Robyx loads
# it once at startup, with two layers of fallback:
#
#   1. ``models.yaml``                       (preferred — versioned, shared)
#   2. ``AI_MODEL_DEFAULTS`` / ``AI_MODEL_ALIASES`` env vars  (JSON; legacy)
#   3. Hard-coded ``DEFAULT_MODEL_*``        (always-safe baseline)
#
# This means the bot still boots even on a brand-new clone with no
# ``models.yaml``, while letting power users override per-machine via env.

def _load_json_env(name: str, default: dict) -> dict:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        _log.warning("Ignoring malformed JSON in env var %s", name)
        return default


def _load_yaml_file(path: Path) -> dict:
    if not path.exists() or yaml is None:
        return {}
    try:
        loaded = yaml.safe_load(path.read_text())
    except yaml.YAMLError as exc:  # type: ignore[attr-defined]
        _log.warning("Failed to parse %s: %s", path, exc)
        return {}
    return loaded if isinstance(loaded, dict) else {}


DEFAULT_MODEL_DEFAULTS = {
    "orchestrator": "balanced",
    "workspace": "balanced",
    "specialist": "powerful",
    "scheduled": "fast",
    "one-shot": "fast",
}

DEFAULT_MODEL_ALIASES = {
    "fast": {
        "claude": "haiku",
        "codex": "gpt-5-mini",
        "opencode": "openai/gpt-5-mini",
    },
    "balanced": {
        "claude": "sonnet",
        "codex": "gpt-5",
        "opencode": "openai/gpt-5",
    },
    "powerful": {
        "claude": "opus",
        "codex": "gpt-5.4",
        "opencode": "openai/gpt-5.4",
    },
}

MODELS_CONFIG_FILE = PROJECT_ROOT / "models.yaml"
_models_config = _load_yaml_file(MODELS_CONFIG_FILE)


def _log_models_fallback_source(
    models_config: dict,
    models_file: Path,
    yaml_available: bool,
    env_defaults: str,
    env_aliases: str,
    logger: logging.Logger = _log,
) -> None:
    """Log which model-preference layer is actually in effect.

    Surfaces silent surprises about *which model is being billed* to the
    log file at startup. Three cases:
      - models.yaml present and parsed → log the path.
      - models.yaml missing but env JSON present → log env override and reason.
      - neither → log hardcoded defaults and reason, so a fresh clone with
        no config doesn't quietly bill the wrong tier.
    Extracted so it can be exercised deterministically by the test suite.
    """
    if models_config:
        logger.info("Model preferences loaded from %s", models_file)
        return

    if not models_file.exists():
        reason = "not found"
    elif not yaml_available:
        reason = "PyYAML not installed"
    else:
        reason = "empty or unparseable"

    if env_defaults.strip() or env_aliases.strip():
        logger.info(
            "models.yaml %s at %s — falling back to AI_MODEL_* env vars",
            reason, models_file,
        )
    else:
        logger.info(
            "models.yaml %s at %s — falling back to hardcoded defaults "
            "(orchestrator=%s, workspace=%s, specialist=%s)",
            reason, models_file,
            DEFAULT_MODEL_DEFAULTS["orchestrator"],
            DEFAULT_MODEL_DEFAULTS["workspace"],
            DEFAULT_MODEL_DEFAULTS["specialist"],
        )


_log_models_fallback_source(
    _models_config,
    MODELS_CONFIG_FILE,
    yaml is not None,
    os.environ.get("AI_MODEL_DEFAULTS", ""),
    os.environ.get("AI_MODEL_ALIASES", ""),
)

AI_MODEL_DEFAULTS = _models_config.get(
    "defaults",
    _load_json_env("AI_MODEL_DEFAULTS", DEFAULT_MODEL_DEFAULTS),
)
AI_MODEL_ALIASES = _models_config.get(
    "aliases",
    _load_json_env("AI_MODEL_ALIASES", DEFAULT_MODEL_ALIASES),
)


# ── Paths ──
DATA_DIR = PROJECT_ROOT / "data"
STATE_FILE = DATA_DIR / "state.json"
TASKS_FILE = DATA_DIR / "tasks.md"
SPECIALISTS_FILE = DATA_DIR / "specialists.md"
LOG_FILE = PROJECT_ROOT / "bot.log"
AGENTS_DIR = DATA_DIR / "agents"
SPECIALISTS_DIR = DATA_DIR / "specialists"
TIMED_QUEUE_FILE = DATA_DIR / "timed_queue.json"  # legacy — kept for migration
QUEUE_FILE = DATA_DIR / "queue.json"
CONTINUOUS_DIR = DATA_DIR / "continuous"
VERSION_FILE = PROJECT_ROOT / "VERSION"
RELEASES_DIR = PROJECT_ROOT / "releases"
UPDATES_STATE_FILE = DATA_DIR / "updates.json"

# ── Limits ──
MAX_MESSAGE_LEN = 4000
MAX_AI_RETRIES = 3
AI_IDLE_TIMEOUT = int(
    os.environ.get("AI_IDLE_TIMEOUT", "600")
)  # streaming-path liveness: max seconds without any output from the AI
#  subprocess before we treat it as hung and kill. A responsive agent that
#  keeps emitting stream-json lines stays alive indefinitely (up to
#  AI_TIMEOUT). Default 10 min covers long tool calls (e.g. heavy pytest
#  runs) while still catching real hangs.
AI_TIMEOUT = int(
    os.environ.get("AI_TIMEOUT", "7200")
)  # hard wall-clock cap per invocation. Safety net for runaway processes
#  and the only timeout applied to the non-streaming path where we have no
#  intermediate visibility. Default 2 h.
CLAIM_TIMEOUT_SECONDS = int(
    os.environ.get("CLAIM_TIMEOUT_SECONDS", "600")
)  # stale-claim reset timeout. Previously 300s; raised to reduce the window
#  in which a slow delivery watcher plus a reset can cause token-mismatch
#  double-dispatch (see review H2).
MAX_REMINDER_ATTEMPTS = 10  # max delivery attempts before marking a reminder failed
REMINDER_MAX_AGE_SECONDS = typed_env(
    "REMINDER_MAX_AGE_SECONDS",
    os.environ.get("REMINDER_MAX_AGE_SECONDS", "604800"),
    as_type=int,
)  # reject reminders whose fire_at is older than this (default: 7 days).
#  A bot offline for 2–3 days used to drop legitimate reminders at 24 h.

# ── Spec 006 — Continuous-Task Observability & Lifecycle Robustness ──

LOCK_HEARTBEAT_INTERVAL_SECONDS = int(
    os.environ.get("LOCK_HEARTBEAT_INTERVAL_SECONDS", "30")
)  # subprocess refreshes the lock file's heartbeat line every N seconds
#  while alive. Half the stale threshold so a single missed refresh never
#  triggers false-positive stale detection.

LOCK_STALE_THRESHOLD_SECONDS = int(
    os.environ.get("LOCK_STALE_THRESHOLD_SECONDS", "300")
)  # scheduler considers a lock stale when its heartbeat is older than N
#  seconds. Default 5 min = 10 expected heartbeats, safe tolerance for
#  transient GC/disk stalls.

ORPHAN_INCIDENT_THRESHOLD = int(
    os.environ.get("ORPHAN_INCIDENT_THRESHOLD", "3")
)  # number of consecutive scheduler cycles detecting an orphan before
#  escalating to a single incident message + journal entry + state=error.

EVENT_RETENTION_DAYS = int(
    os.environ.get("EVENT_RETENTION_DAYS", "7")
)  # event journal: rotated shards older than N days are pruned.

EVENT_MAX_HOT_BYTES = int(
    os.environ.get("EVENT_MAX_HOT_BYTES", str(10 * 1024 * 1024))
)  # event journal: size-based rotation threshold for data/events.jsonl
#  (default 10 MB) on top of hourly rotation.

AWAITING_REMINDER_SECONDS = int(
    os.environ.get("AWAITING_REMINDER_SECONDS", "86400")
)  # awaiting-input reminder: if a continuous task has been waiting for
#  user input longer than N seconds, post one (and only one) reminder in
#  its dedicated topic. Default 24 h.

DRAIN_TIMEOUT_DEFAULT_SECONDS = int(
    os.environ.get("DRAIN_TIMEOUT_DEFAULT_SECONDS", "3600")
)  # default per-task drain window on workspace-close. Tasks may override
#  via [CONTINUOUS drain_timeout="…"]. Default 60 min — above the P95 of
#  observed long research-loop steps (~28 min on zeus-rd-172).

TOPIC_UNREACHABLE_RETRY_WINDOW_SECONDS = int(
    os.environ.get("TOPIC_UNREACHABLE_RETRY_WINDOW_SECONDS", "300")
)  # when a dedicated topic becomes unreachable, the scheduler retries
#  silent recreation for N seconds before engaging the FR-002a last-resort
#  HQ surface path.

EVENTS_DIR = DATA_DIR / "events"
EVENTS_HOT_FILE = DATA_DIR / "events.jsonl"

# ── System Prompts ──

ROBYX_SYSTEM_PROMPT = _load_prompt("prompt_orchestrator.md")
WORKSPACE_AGENT_SYSTEM_PROMPT = _load_prompt("prompt_workspace_agent.md")
FOCUSED_AGENT_SYSTEM_PROMPT = _load_prompt("prompt_focused_agent.md")
COLLABORATIVE_AGENT_SYSTEM_PROMPT = _load_prompt("prompt_collaborative_agent.md")
