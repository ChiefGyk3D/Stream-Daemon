"""Network timeout configuration, bounded jittered retries, and log redaction helpers."""

import logging
import math
import os
import random
import re
import time
from collections.abc import Callable
from typing import TypeVar

logger = logging.getLogger(__name__)

T = TypeVar("T")

DEFAULT_HTTP_TIMEOUT: float = 15.0
MIN_HTTP_TIMEOUT: float = 1.0
MAX_HTTP_TIMEOUT: float = 120.0

DEFAULT_POST_TIMEOUT: float = 60.0
MIN_POST_TIMEOUT: float = 1.0
MAX_POST_TIMEOUT: float = 600.0

_JITTER_RNG = random.SystemRandom()

# Strip entire query strings containing key= (e.g. Google API URLs in HttpError).
_QUERY_WITH_KEY_RE = re.compile(r"\?[^\s'\"<>]*\bkey=[^\s'\"<>]*", re.IGNORECASE)
# Catch standalone or non-URL key=/api_key=/client_secret=/access_token= assignments.
_SECRET_ASSIGN_RE = re.compile(
    r"(\b(?:key|api_key|client_secret|access_token|token)=)[^\s&'\"<>]+",
    re.IGNORECASE,
)
# Defense-in-depth for Google API key literals.
_GOOGLE_API_KEY_RE = re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b")


def get_timeout_setting(
    env_var: str,
    default: float,
    *,
    min_value: float = MIN_HTTP_TIMEOUT,
    max_value: float = MAX_HTTP_TIMEOUT,
) -> float:
    """Read a bounded positive float timeout from an environment variable.

    Non-numeric, non-finite, or non-positive values fall back to default.
    Positive values outside [min_value, max_value] are clamped to that range.
    """
    raw = os.getenv(env_var)
    if raw is None or not raw.strip():
        return default

    try:
        parsed = float(raw.strip())
    except ValueError:
        logger.warning(
            "Invalid %s value %r; falling back to %.1fs",
            env_var,
            raw,
            default,
        )
        return default

    if not math.isfinite(parsed) or parsed <= 0:
        logger.warning(
            "Non-positive or non-finite %s value %r; falling back to %.1fs",
            env_var,
            raw,
            default,
        )
        return default

    if parsed < min_value:
        logger.warning(
            "%s value %.2fs is below minimum %.1fs; clamping to %.1fs",
            env_var,
            parsed,
            min_value,
            min_value,
        )
        return min_value

    if parsed > max_value:
        logger.warning(
            "%s value %.2fs exceeds maximum %.1fs; clamping to %.1fs",
            env_var,
            parsed,
            max_value,
            max_value,
        )
        return max_value

    return parsed


def get_http_timeout(
    default: float = DEFAULT_HTTP_TIMEOUT,
    *,
    min_value: float = MIN_HTTP_TIMEOUT,
    max_value: float = MAX_HTTP_TIMEOUT,
) -> float:
    """Return the configured outbound HTTP timeout from SETTINGS_HTTP_TIMEOUT."""
    return get_timeout_setting(
        "SETTINGS_HTTP_TIMEOUT",
        default,
        min_value=min_value,
        max_value=max_value,
    )


def get_post_timeout(
    default: float = DEFAULT_POST_TIMEOUT,
    *,
    min_value: float = MIN_POST_TIMEOUT,
    max_value: float = MAX_POST_TIMEOUT,
) -> float:
    """Return the configured social publish timeout from SETTINGS_POST_TIMEOUT."""
    return get_timeout_setting(
        "SETTINGS_POST_TIMEOUT",
        default,
        min_value=min_value,
        max_value=max_value,
    )


def redact_secret_from_text(text: str, *secrets: str | None) -> str:
    """Remove raw secrets, key= query strings, and control newlines from log text."""
    sanitized = str(text)
    for secret in secrets:
        if secret:
            sanitized = sanitized.replace(secret, "[REDACTED]")
    sanitized = _QUERY_WITH_KEY_RE.sub("?[REDACTED]", sanitized)
    sanitized = _SECRET_ASSIGN_RE.sub(r"\1[REDACTED]", sanitized)
    sanitized = _GOOGLE_API_KEY_RE.sub("[REDACTED]", sanitized)
    return sanitized.replace("\r", " ").replace("\n", " ")


def _default_retryable(exc: Exception) -> bool:
    return isinstance(exc, (TimeoutError, ConnectionError, OSError))


def bounded_retry(
    fn: Callable[[], T],
    *,
    max_attempts: int = 3,
    base_delay: float = 1.0,
    max_delay: float = 10.0,
    retryable: Callable[[Exception], bool]
    | tuple[type[Exception], ...] = _default_retryable,
    sleep_fn: Callable[[float], None] | None = None,
) -> T:
    """Execute fn with bounded exponential backoff and jitter on retryable errors.

    Each retry waits ``uniform(0.5, 1.0) * min(base_delay * 2**attempt, max_delay)``
    seconds using SystemRandom. Non-retryable exceptions propagate immediately
    without sleeping.
    """
    if max_attempts < 1:
        raise ValueError("max_attempts must be >= 1")
    if not math.isfinite(base_delay) or base_delay < 0:
        raise ValueError("base_delay must be finite and >= 0")
    if not math.isfinite(max_delay) or max_delay < 0:
        raise ValueError("max_delay must be finite and >= 0")

    if isinstance(retryable, tuple) or (
        isinstance(retryable, type) and issubclass(retryable, BaseException)
    ):
        retryable_types = retryable

        def is_retryable(exc: Exception) -> bool:
            return isinstance(exc, retryable_types)
    else:
        is_retryable = retryable

    sleeper = sleep_fn if sleep_fn is not None else time.sleep

    for attempt in range(max_attempts):
        try:
            return fn()
        except Exception as exc:
            if attempt + 1 >= max_attempts or not is_retryable(exc):
                raise
            cap = min(base_delay * (2 ** min(attempt, 60)), max_delay)
            delay = _JITTER_RNG.uniform(0.5, 1.0) * cap
            sleeper(delay)

    raise RuntimeError("bounded_retry exited without returning or raising")


__all__ = [
    "DEFAULT_HTTP_TIMEOUT",
    "DEFAULT_POST_TIMEOUT",
    "MAX_HTTP_TIMEOUT",
    "MAX_POST_TIMEOUT",
    "MIN_HTTP_TIMEOUT",
    "MIN_POST_TIMEOUT",
    "bounded_retry",
    "get_http_timeout",
    "get_post_timeout",
    "get_timeout_setting",
    "redact_secret_from_text",
]
