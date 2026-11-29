from __future__ import annotations

from typing import Any


def normalize_thinking_effort(value: object) -> str:
    """Map an OpenAI reasoning effort to ChatGPT Web's ``thinking_effort`` enum.

    ChatGPT Web only accepts ``standard`` / ``extended`` / ``max``; sending
    OpenAI's ``low`` / ``medium`` / ``high`` makes ``/backend-api/conversation``
    answer 422 "Invalid conversation body". Empty means "omit the field".
    """
    normalized = str(value or "").strip().lower()
    if normalized in {"minimal", "low", "standard"}:
        return "standard"
    if normalized in {"medium", "extended"}:
        return "extended"
    if normalized in {"high", "xhigh", "max"}:
        return "max"
    return ""


def thinking_effort_from_body(body: dict[str, Any]) -> str:
    if "thinking_effort" in body:
        return normalize_thinking_effort(body.get("thinking_effort"))
    if "reasoning_effort" in body:
        return normalize_thinking_effort(body.get("reasoning_effort"))
    reasoning = body.get("reasoning")
    if isinstance(reasoning, dict):
        return normalize_thinking_effort(reasoning.get("effort"))
    return ""
