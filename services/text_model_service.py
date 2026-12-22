from __future__ import annotations

import os
import re
import threading
import time
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException

from utils.log import logger

if TYPE_CHECKING:
    from services.openai_backend_api import OpenAIBackendAPI


ASTRA_MODEL = "gpt-6.3-astra"
# Public name -> words its ChatGPT slug or title must contain. ChatGPT answers
# an unknown slug with its default model and reports no error, so these models
# are looked up in the account's own list and checked against the reply.
EXACT_MODELS = {ASTRA_MODEL: ("6", "3", "astra")}
SLUG_OVERRIDE_ENV = {ASTRA_MODEL: "CHATGPT2API_ASTRA_SLUG"}
FOUND_TTL_SECS = 3600.0
MISSING_TTL_SECS = 600.0

_slugs: dict[tuple[str, str], tuple[float, str]] = {}
_slugs_lock = threading.Lock()


class TextModelUnavailableError(HTTPException):
    """The requested model cannot answer, and no other model may replace it."""

    def __init__(self, model: str, reason: str) -> None:
        self.model = model
        super().__init__(
            status_code=503,
            detail={"error": {
                "message": f"{model} is not available: {reason}",
                "type": "server_error",
                "param": "model",
                "code": "model_not_available",
            }},
        )

    def __str__(self) -> str:
        return str(self.detail["error"]["message"])


def _words(value: object) -> list[str]:
    return re.findall(r"[a-z]+|\d+", str(value or "").lower())


def exact_model(model: object) -> str:
    """Return the public name when this model must never be replaced."""
    words = _words(model)
    for name in EXACT_MODELS:
        if words == _words(name):
            return name
    return ""


def _contains(words: list[str], wanted: tuple[str, ...]) -> bool:
    size = len(wanted) - 1
    version, family = list(wanted[:size]), wanted[size]
    return family in words and any(
        words[index:index + size] == version for index in range(len(words) - size + 1)
    )


def find_slug(name: str, models: list[dict[str, Any]]) -> str:
    wanted = EXACT_MODELS[name]
    matches = [
        slug
        for item in models
        if (slug := str(item.get("id") or "").strip())
        and (_contains(_words(slug), wanted) or _contains(_words(item.get("title")), wanted))
        and not {"pro", "mini"} & {*_words(slug), *_words(item.get("title"))}
    ]
    return min(matches, key=lambda slug: (len(slug), slug), default="")


def upstream_slug(backend: "OpenAIBackendAPI", name: str) -> str:
    override = str(os.getenv(SLUG_OVERRIDE_ENV[name]) or "").strip()
    if override:
        return override
    token = str(getattr(backend, "access_token", "") or "")
    if not token:
        raise TextModelUnavailableError(name, "no signed-in ChatGPT account")
    now = time.monotonic()
    with _slugs_lock:
        for key in [key for key, (expires_at, _slug) in _slugs.items() if expires_at <= now]:
            _slugs.pop(key)
        cached = _slugs.get((token, name))
    if cached is None:
        models = backend.list_models()["data"]
        slug = find_slug(name, models)
        logger.info({
            "event": "text_model_lookup",
            "model": name,
            "slug": slug,
            "available": [str(item.get("id") or "") for item in models],
        })
        cached = (now + (FOUND_TTL_SECS if slug else MISSING_TTL_SECS), slug)
        with _slugs_lock:
            _slugs[(token, name)] = cached
    if not cached[1]:
        raise TextModelUnavailableError(name, "no connected ChatGPT account offers it")
    return cached[1]


def reject_web_search(model: object) -> None:
    """Web search always runs on ChatGPT's search model, never on an exact one."""
    name = exact_model(model)
    if name:
        raise HTTPException(status_code=400, detail={"error": f"{name} does not support web_search"})


def answered_slug(event: object) -> str:
    """Read the model ChatGPT reports for its own reply from one SSE event."""
    if isinstance(event, list):
        return next((slug for item in event if (slug := answered_slug(item))), "")
    if not isinstance(event, dict):
        return ""
    author = event.get("author")
    if isinstance(author, dict) and author.get("role") != "assistant":
        return ""
    slug = event.get("model_slug")
    if isinstance(slug, str) and slug.strip():
        return slug.strip()
    if str(event.get("p") or "").endswith("/model_slug") and isinstance(event.get("v"), str):
        return event["v"].strip()
    return next(
        (slug for key in ("v", "message", "metadata") if (slug := answered_slug(event.get(key)))),
        "",
    )
