"""Structured agenda replies for a personal-assistant workspace.

Opt-in per agent through ``ROBYX_AGENDA_REPLY_AGENTS`` (see
:mod:`operator_instructions`); Claude backend only, because it relies on
``--json-schema`` structured output.

The model fills a small JSON object instead of free text, and Robyx renders
it. A plain day-planning question ("cosa devo fare domani?") can only produce
an agenda, so the reply cannot drift into a report on which sources were
searched. Other requests use a free-text branch.

The rendered sentences are Italian, the language this mode was designed for.
"""

from __future__ import annotations

import re
from typing import Any

# Simple agenda questions always get an agenda payload. Follow-ups and
# requests for an explanation can also use the conversational branch.
DIRECT = re.compile(
    r"(?:(?:ciao|senti|scusa|allora|per favore)[\s,!.]*)*"
    r"(?:(?:che )?cosa (?:devo fare|ho)(?: in (?:agenda|programma))?|"
    r"(?:che|quali) (?:impegni|appuntamenti)(?: (?:ho|ci sono))?|"
    r"ho (?:impegni|appuntamenti|qualcosa)(?: in (?:agenda|programma))?|"
    r"(?:qual [èe] |com[’']è )?(?:la )?mia agenda(?: di| per)?)"
    r"\s+(oggi|domani|dopodomani)[\s?!.]*",
    re.I,
)

PERIODS = ("oggi", "domani", "dopodomani", "altro")

_UNAVAILABLE_TEXT = {
    "calendario": "il calendario",
    "Gmail": "Gmail",
    "calendario e Gmail": "il calendario e Gmail",
}

FALLBACK_TEXT = "Non sono riuscito a preparare la risposta. Riprova tra poco."


def _record(properties: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


def schema(question: str) -> dict[str, Any]:
    """JSON schema for the reply to ``question``."""
    match = DIRECT.fullmatch(question.strip())
    period = [match[1].lower()] if match else list(PERIODS)
    agenda = _record({
        "kind": {"type": "string", "enum": ["agenda"]},
        "period": {"type": "string", "enum": period},
        "date_label": {
            "type": "string",
            "description": "Only for altro: the requested date or period in Italian.",
        },
        "unavailable": {
            "type": "string",
            "enum": ["", *_UNAVAILABLE_TEXT],
            "description": (
                "An actual source access failure after retry. Ignored offers "
                "and irrelevant previews are not failures."
            ),
        },
        "items": {
            "type": "array",
            "description": (
                "Only real commitments, dated deadlines, material changes or "
                "genuinely actionable invitations for the requested period. "
                "An empty day MUST have an empty array. Omit research notes "
                "and non-events."
            ),
            "items": _record({
                "when": {"type": "string", "description": "Time or day, if applicable."},
                "what": {"type": "string", "description": "One concise actionable item in Italian."},
            }),
        },
    })
    if match:
        return _record({"reply": agenda})
    other = _record({
        "kind": {"type": "string", "enum": ["other"]},
        "text": {"type": "string"},
    })
    return _record({
        "reply": {
            "anyOf": [agenda, other],
            "description": (
                "Use agenda for day-planning questions. Use other for different "
                "requests, including explicit questions about how the check "
                "was performed."
            ),
        },
    })


def render(payload: dict[str, Any]) -> str:
    """Render a structured reply as the text sent to the user.

    Raises ``KeyError``/``TypeError``/``ValueError`` on a malformed payload;
    the caller replaces it with :data:`FALLBACK_TEXT`.
    """
    reply = payload["reply"]
    if reply["kind"] == "other":
        return reply["text"].strip()
    period = reply["period"]
    if period not in PERIODS:
        raise ValueError("unknown period")
    lines = [
        " · ".join(field.strip() for field in (item["when"], item["what"]) if field.strip())
        for item in reply["items"]
    ]
    lines = [line for line in lines if line]
    if reply["unavailable"]:
        lines.append("Non ho potuto verificare %s." % _UNAVAILABLE_TEXT[reply["unavailable"]])
    if lines:
        return "\n".join(lines)
    if period == "altro":
        day = " ".join(reply.get("date_label", "").split())
        return "Nessun appuntamento%s." % ((" per " + day) if day else "")
    return "%s non hai nessun appuntamento." % period.capitalize()
