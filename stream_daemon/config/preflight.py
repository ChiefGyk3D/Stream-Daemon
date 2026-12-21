# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Startup check for required secrets.

A feature the operator turned on needs its secret. If that secret is empty,
unset, or still the template placeholder, the daemon refuses to start and says
which variable to fix. The message names the variable and never its value.

hypeman-social reads the social and LLM secrets itself, with a placeholder
rule that only catches the upper-case YOUR_ prefix, so this check runs first
and applies stream_daemon.config.secrets.is_placeholder to the same lookups.
"""

import logging
import os
import sys
import time
from dataclasses import dataclass
from enum import Enum

from hypeman_social.config.secrets import (
    _doppler_project_values,
    reset_secret_cache,
)
from hypeman_social.config.secrets import get_secret as _library_get_secret

from .config import get_bool_config, get_config
from .secrets import (
    LLM_SECRETS,
    SOCIAL_SECRETS,
    STREAMING_SECRETS,
    backend_env_names,
    is_placeholder,
    known_env_name,
    raw_doppler_secret,
    secret_env_name,
)

logger = logging.getLogger(__name__)

_OK, _MISSING, _PLACEHOLDER = 'ok', 'missing', 'placeholder'

DEFAULT_DOPPLER_STARTUP_ATTEMPTS = 3
DEFAULT_DOPPLER_RETRY_DELAY = 2.0


class Reason(Enum):
    MISSING = 'missing'
    PLACEHOLDER = 'placeholder'
    UNUSABLE = 'unusable'
    NEEDS_ONE_OF = 'needs_one_of'
    UNREACHABLE = 'unreachable'


# The only text a finding can log. Fixed strings, no formatting.
REASON_TEXT = {
    Reason.MISSING: "is required but is empty or unset",
    Reason.PLACEHOLDER: "is still a template placeholder; set the real value or clear it",
    Reason.UNUSABLE: "is required but is empty, unset, or a template placeholder",
    Reason.NEEDS_ONE_OF: "at least one of these must be set to a real value",
    Reason.UNREACHABLE: "Doppler is configured, but no secrets could be loaded (check network/DNS and credentials)",
}

# Names of the secrets-manager credential variables (names only, never values).
_DOPPLER_VAR = 'DOPPLER_TOKEN'
_VAULT_VAR = 'SECRETS_VAULT_TOKEN'
_GEMINI_FALLBACK = 'GEMINI_API_KEY'


def _one_of_label(platform: str) -> str:
    return ' or '.join(secret_env_name(platform, k) for k in SOCIAL_SECRETS[platform]['one_of'])


# Every legal Finding.variable: constants from the tables, nothing else.
_ALLOWED_VARIABLES = frozenset(
    {_DOPPLER_VAR, _VAULT_VAR, _GEMINI_FALLBACK}
    | {known_env_name(p, k)
       for p, spec in SOCIAL_SECRETS.items() for keys in spec.values() for k in keys}
    | {known_env_name(p, k)
       for p, keys in STREAMING_SECRETS.items() for k in keys}
    | {known_env_name(p, k) for p, keys in LLM_SECRETS.items() for k in keys}
    | {_one_of_label(p) for p, spec in SOCIAL_SECRETS.items() if 'one_of' in spec}
)


@dataclass(frozen=True)
class Finding:
    """One start-up problem: a constant variable name and a fixed reason.

    Neither field is ever derived from a secret value or a secret lookup;
    the variable must come from the closed set built from the constant tables.
    """
    variable: str
    reason: Reason

    def __post_init__(self):
        if self.variable not in _ALLOWED_VARIABLES:
            raise ValueError("finding variable is not in the constant name set")
        if not isinstance(self.reason, Reason):
            raise TypeError("finding reason must be a Reason")


def _finding(platform: str, key: str, reason: Reason) -> Finding:
    return Finding(known_env_name(platform, key), reason)


def _status(platform: str, key: str) -> str:
    raw = os.getenv(secret_env_name(platform, key))
    # Resolve through the same chain the library uses (Doppler, AWS, Vault,
    # env), so a value held in a secrets manager counts.
    value = _library_get_secret(platform, key, **backend_env_names(platform))
    if value is None:
        # The library drops upper-case YOUR_ placeholders in both Doppler and
        # env, so check raw Doppler values (when Doppler is active) and raw
        # env values to report placeholders instead of missing.
        if os.getenv(_DOPPLER_VAR):
            doppler_raw = raw_doppler_secret(_doppler_project_values(), platform, key)
            if doppler_raw:
                return _PLACEHOLDER
        return _PLACEHOLDER if (raw and raw.strip()) else _MISSING
    return _PLACEHOLDER if is_placeholder(value) else _OK


def _check_social(platform: str, spec: dict) -> list[Finding]:
    found = []
    keys = spec.get('all', []) + spec.get('one_of', []) + spec.get('optional', [])
    states = {key: _status(platform, key) for key in keys}
    for key in keys:
        if states[key] == _PLACEHOLDER:
            found.append(_finding(platform, key, Reason.PLACEHOLDER))
    for key in spec.get('all', []):
        if states[key] == _MISSING:
            found.append(_finding(platform, key, Reason.MISSING))
    one_of = spec.get('one_of', [])
    if one_of and not any(states[k] == _OK for k in one_of) \
            and not any(states[k] == _PLACEHOLDER for k in one_of):
        found.append(Finding(_one_of_label(platform), Reason.NEEDS_ONE_OF))
    return found


def _llm_providers() -> list[str]:
    names = [get_config('LLM', 'provider', default='gemini') or '']
    names += (get_config('LLM', 'fallback_provider', default='') or '').split(',')
    return [n.strip().lower() for n in names if n.strip()]


def _check_gemini() -> list[Finding]:
    # hypeman-social reads LLM_GEMINI_API_KEY (or a secrets manager), then the
    # unprefixed GEMINI_API_KEY.
    state = _status('LLM', 'gemini_api_key')
    if state == _MISSING:
        raw = os.getenv('GEMINI_API_KEY')
        if raw and raw.strip():
            state = _PLACEHOLDER if is_placeholder(raw) else _OK
    if state == _OK:
        return []
    return [Finding(_GEMINI_FALLBACK, Reason.UNUSABLE)]


def _doppler_startup_attempts(override: int | None) -> int:
    if override is not None:
        return max(1, int(override))
    raw = os.getenv('DOPPLER_STARTUP_RETRIES')
    if raw is None or not raw.strip():
        return DEFAULT_DOPPLER_STARTUP_ATTEMPTS
    try:
        return max(1, min(10, int(raw)))
    except ValueError:
        return DEFAULT_DOPPLER_STARTUP_ATTEMPTS


def _doppler_retry_delay(override: float | None) -> float:
    if override is not None:
        return max(0.0, float(override))
    raw = os.getenv('DOPPLER_STARTUP_RETRY_DELAY')
    if raw is None or not raw.strip():
        return DEFAULT_DOPPLER_RETRY_DELAY
    try:
        return max(0.0, min(30.0, float(raw)))
    except ValueError:
        return DEFAULT_DOPPLER_RETRY_DELAY


def ensure_doppler_loaded(
    max_attempts: int = DEFAULT_DOPPLER_STARTUP_ATTEMPTS,
    retry_delay: float = DEFAULT_DOPPLER_RETRY_DELAY,
    sleep_fn=time.sleep,
) -> bool:
    """Verify Doppler returns secrets when DOPPLER_TOKEN is set.

    Retries with bounded backoff and clears hypeman-social's Doppler cache
    between attempts so a container booting ahead of host DNS can recover.
    Returns True when Doppler is not configured or returns at least one value,
    and False if Doppler remains unreachable/empty after all attempts.
    """
    doppler_token = os.getenv(_DOPPLER_VAR)
    if not doppler_token:
        return True
    if not doppler_token.strip():
        return False

    attempts = max(1, int(max_attempts))
    delay = max(0.0, float(retry_delay))

    for attempt in range(1, attempts + 1):
        if _doppler_project_values():
            return True

        reset_secret_cache()
        if attempt < attempts:
            wait_seconds = delay * attempt
            logger.warning(
                "⚠ Doppler secrets unavailable (attempt %d/%d); retrying in %.1fs",
                attempt,
                attempts,
                wait_seconds,
            )
            if wait_seconds > 0:
                sleep_fn(wait_seconds)

    return False


def _check_streaming(platform: str, keys: list[str]) -> list[Finding]:
    found = []
    states = {key: _status(platform, key) for key in keys}

    if platform == 'Kick':
        # Kick supports public API only when both OAuth keys are genuinely unset.
        # Any placeholder or half-configured pair fails closed.
        for key in keys:
            if states[key] == _PLACEHOLDER:
                found.append(_finding(platform, key, Reason.PLACEHOLDER))
        if any(states[k] == _OK for k in keys):
            for key in keys:
                if states[key] == _MISSING:
                    found.append(_finding(platform, key, Reason.MISSING))
        return found

    for key in keys:
        if states[key] == _PLACEHOLDER:
            found.append(_finding(platform, key, Reason.PLACEHOLDER))
        elif states[key] == _MISSING:
            found.append(_finding(platform, key, Reason.MISSING))
    return found


def check_required_secrets(
    doppler_attempts: int | None = None,
    doppler_retry_delay: float | None = None,
    sleep_fn=time.sleep,
) -> list[Finding]:
    """Return one finding per problem; an empty list means start-up may go on."""
    found = []

    doppler = os.getenv(_DOPPLER_VAR)
    if doppler:
        if not doppler.strip():
            found.append(Finding(_DOPPLER_VAR, Reason.UNUSABLE))
        elif is_placeholder(doppler):
            found.append(Finding(_DOPPLER_VAR, Reason.PLACEHOLDER))
    elif os.getenv('SECRETS_MANAGER', 'none').lower() == 'doppler':
        found.append(Finding(_DOPPLER_VAR, Reason.MISSING))
    if os.getenv('SECRETS_MANAGER', 'none').lower() == 'vault' \
            and is_placeholder(os.getenv(_VAULT_VAR)):
        found.append(Finding(_VAULT_VAR, Reason.UNUSABLE))
    if found:
        # A bad manager token would make every lookup below call out with it.
        return found

    if doppler:
        loaded = ensure_doppler_loaded(
            max_attempts=_doppler_startup_attempts(doppler_attempts),
            retry_delay=_doppler_retry_delay(doppler_retry_delay),
            sleep_fn=sleep_fn,
        )
        if not loaded:
            return [Finding(_DOPPLER_VAR, Reason.UNREACHABLE)]

    for platform, keys in STREAMING_SECRETS.items():
        if get_bool_config(platform, 'enable', default=False):
            found += _check_streaming(platform, keys)

    for platform, spec in SOCIAL_SECRETS.items():
        if get_bool_config(platform, 'enable_posting', default=False):
            found += _check_social(platform, spec)

    if get_bool_config('LLM', 'enable', default=False) and 'gemini' in _llm_providers():
        found += _check_gemini()
    return found


def enforce_required_secrets() -> None:
    """Log every finding and exit 1 if any required secret is unusable."""
    failed = False
    for finding in check_required_secrets():
        logger.error("✗ %s: %s", finding.variable, REASON_TEXT[finding.reason])
        failed = True
    if not failed:
        return
    logger.error("   Refusing to start. Fix the variable(s) above in .env or your secrets manager.")
    sys.exit(1)
