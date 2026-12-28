"""Classify provider failures without treating arbitrary exceptions as quota errors."""

import hashlib
import json
import logging
import math
import re
import time
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import llm

from .credentials import credential_context

logger = logging.getLogger("datasette_model_fallback")

_CODES = {"usage_limit_reached", "insufficient_quota", "rate_limit_exceeded"}
_MESSAGE = re.compile(
    r"^(?:HTTP(?:/\d(?:\.\d)?)? 429|429 too many requests|"
    r"usage_limit_reached|insufficient_quota|rate_limit_exceeded|"
    r"you(?: have|['’]ve)? (?:hit|reached|exceeded) (?:your |the |a )?"
    r"(?:(?:chatgpt|codex|subscription|current) )?(?:usage limit|quota)|"
    r"(?:codex |subscription )?usage limit reached|rate limit (?:reached|exceeded))\b",
    re.IGNORECASE,
)
_REJECT = re.compile(
    r"authenticat|unauthorized|invalid[_ ](?:api[_ ]?key|request|option|credential|token)|"
    r"permission|forbidden|content[_ ](?:policy|filter)|unsupported",
    re.IGNORECASE,
)


def _number(value):
    try:
        result = float(value)
        if math.isfinite(result) and result >= 0:
            return result
    except (ValueError, TypeError, OverflowError):
        pass
    return None


def _delay(exc, response, error, default):
    if not default:
        return 0
    headers = {
        k.lower(): v for k, v in (getattr(response, "headers", None) or {}).items()
    }
    after = headers.get("retry-after")
    for value in (
        after,
        getattr(exc, "retry_after", None),
        error.get("retry_after"),
        error.get("resets_in_seconds"),
    ):
        seconds = _number(value)
        if seconds is not None and seconds <= 366 * 86400:
            return seconds
    if after:
        try:
            return max(
                0, (parsedate_to_datetime(after) - datetime.now(UTC)).total_seconds()
            )
        except (TypeError, ValueError, OverflowError):
            pass
    reset = _number(
        error.get("resets_at")
        or error.get("reset_at")
        or getattr(exc, "resets_at", None)
        or headers.get("x-ratelimit-reset")
    )
    if reset and 0 < reset - time.time() < 366 * 86400:
        return max(0, reset - time.time())
    return default


def quota_failure(exc, attempt, default):
    """Return a safe reason and delay, or None for failures we must propagate."""
    if isinstance(exc, (PermissionError, llm.NeedsKeyException, ValueError, TypeError)):
        return None
    response = getattr(exc, "response", None)
    status = getattr(exc, "status_code", None) or getattr(response, "status_code", None)
    body = getattr(exc, "body", None) or attempt.response_json or {}
    if not body and response is not None and hasattr(response, "json"):
        try:
            body = response.json()
        except (ValueError, RuntimeError):
            pass
    if not isinstance(body, dict):
        body = {}
    error = body.get("error") or body
    if not isinstance(error, dict):
        error = {}
    labels = [
        getattr(exc, "code", None),
        getattr(exc, "type", None),
        error.get("code"),
        error.get("type"),
    ]
    codes = {label.lower() for label in labels if isinstance(label, str)}
    message = str(error.get("message") or exc).strip()
    if _REJECT.search(" ".join([type(exc).__name__, *codes, message])):
        return None
    if status is None and getattr(exc, "code", None) == 429:
        status = 429
    if status is not None and str(status) != "429":
        return None
    if status:
        reason = "HTTP 429"
    elif codes & _CODES:
        reason = min(codes & _CODES)
    elif isinstance(exc, (llm.ModelError, RuntimeError)) and _MESSAGE.match(message):
        reason = "usage limit"
    else:
        return None
    return reason, _delay(exc, response, error, default)


class Cooldowns:
    def __init__(self):
        self.until = {}

    def context(self, model, actor, key):
        actor = actor or {}
        identity = actor.get("id") or actor
        return (
            model.model_id,
            hashlib.sha256(
                json.dumps(identity, sort_keys=True, default=str).encode()
            ).digest(),
            credential_context(model, key),
        )

    def active(self, context):
        expiry = self.until.get(context)
        if expiry is None:
            return False
        if expiry > time.monotonic():
            return True
        del self.until[context]
        logger.info("Cooldown expired provider=%s", context[0])
        return False

    def start(self, context, seconds):
        if seconds:
            now = time.monotonic()
            self.until = {k: v for k, v in self.until.items() if v > now}
            self.until[context] = now + seconds
            logger.info("Cooldown started provider=%s seconds=%s", context[0], seconds)
