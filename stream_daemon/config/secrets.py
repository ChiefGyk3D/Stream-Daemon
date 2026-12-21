# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Secret management, now provided by hypeman-social.

Priority: Doppler -> AWS Secrets Manager -> Vault -> env/.env -> default.
A production secrets manager now genuinely overrides local .env values.
This module keeps the old import path working.
"""

import logging
import os
import re

from hypeman_social.config.secrets import get_secret as _library_get_secret
from hypeman_social.config.secrets import (
    load_secrets_from_aws,
    load_secrets_from_doppler,
    load_secrets_from_vault,
)

logger = logging.getLogger(__name__)

# The one placeholder rule for this project. Case-insensitive. The library
# only rejects the upper-case 'YOUR_' prefix, so the lower-case your_* values
# in the example file used to be accepted as real secrets.
_PLACEHOLDER_PREFIXES = (
    'your_', 'your-', 'changeme', 'xxx', 'placeholder', 'dp.st.your',
)
_PLACEHOLDER_WORDS = ('example', 'placeholder', 'yourchannelhandle')


def is_placeholder(value: str | None) -> bool:
    """True if VALUE is empty, unset, or an unedited template placeholder.

    Matches (case-insensitive): empty or whitespace (or bare '@'), a value
    (optionally prefixed with '@') starting with your_, your-, changeme, xxx,
    placeholder or dp.st.your, the bare words example, placeholder or
    yourchannelhandle, <...>, and any URL or path segment starting with your_
    (the Discord webhook template).
    """
    if value is None:
        return True
    text = str(value).strip().lower()
    if not text:
        return True
    normalized = text.lstrip('@').strip()
    if not normalized or normalized in _PLACEHOLDER_WORDS:
        return True
    if normalized.startswith(_PLACEHOLDER_PREFIXES):
        return True
    if normalized.startswith('<') and normalized.endswith('>'):
        return True
    return any(seg.startswith('your_') for seg in re.split(r'[/:?&=]', normalized))


def secret_env_name(platform: str, key: str) -> str:
    """Name of the plain environment variable for a secret, e.g. MASTODON_ACCESS_TOKEN."""
    return f"{platform.upper()}_{key.upper()}"


# platform -> secret keys the daemon asks for. For the social platforms,
# 'all' must each be usable; 'one_of' needs at least one usable; 'optional'
# may be empty but never a placeholder.
SOCIAL_SECRETS = {
    'Mastodon': {'all': ['access_token'], 'optional': ['client_id', 'client_secret']},
    'Bluesky': {'all': ['app_password']},
    'Discord': {'one_of': ['webhook_url', 'webhook_youtube', 'webhook_tiktok',
                           'webhook_twitch', 'webhook_kick']},
    'Matrix': {'one_of': ['password', 'access_token']},
}
STREAMING_SECRETS = {
    'Twitch': ['client_id', 'client_secret'],
    'Kick': ['client_id', 'client_secret'],
    'YouTube': ['api_key'],
}
LLM_SECRETS = {'LLM': ['gemini_api_key']}


def _all_secret_keys():
    for platform, spec in SOCIAL_SECRETS.items():
        for keys in spec.values():
            for key in keys:
                yield platform, key
    for table in (STREAMING_SECRETS, LLM_SECRETS):
        for platform, keys in table.items():
            for key in keys:
                yield platform, key


# The closed set of secret variable names, built from the tables above and
# nothing else. Log lines take their variable name from here, never from an
# argument or the environment, so no secret lookup can reach a log sink.
_KNOWN_ENV_NAMES = {(p, k): secret_env_name(p, k) for p, k in _all_secret_keys()}
GENERIC_VARIABLE = "a required variable"


def known_env_name(platform: str, key: str) -> str | None:
    """The constant env var name for a table entry, or None if not in the tables."""
    return _KNOWN_ENV_NAMES.get((platform, key))


def get_secret(platform: str, key: str, default: str | None = None, **backends) -> str | None:
    """hypeman-social's get_secret, plus this project's placeholder rule.

    A value that is_placeholder() is treated as not set: the default comes
    back and the log names the variable (never the value).
    """
    value = _library_get_secret(platform, key, default, **backends)
    if value is not None and value != default and is_placeholder(value):
        logger.warning(
            "⚠ %s is empty or still a template placeholder; treating it as not set",
            known_env_name(platform, key) or GENERIC_VARIABLE,
        )
        return default
    return value


def backend_env_names(platform: str) -> dict[str, str]:
    """Name the environment variables that tell each secrets backend where
    PLATFORM's credentials live, for ``get_secret(..., **backend_env_names('Kick'))``.

    These are variable names, not credential values: ``SECRETS_AWS_KICK_SECRET_NAME``
    holds the name of the AWS secret, ``SECRETS_VAULT_KICK_SECRET_PATH`` the Vault
    path and ``SECRETS_DOPPLER_KICK_SECRET_NAME`` the name of the Doppler secret.
    Every platform follows the same pattern, so the platform modules derive the
    names here instead of each spelling out the same three literals.
    """
    name = platform.upper()
    return {
        'secret_name_env': f'SECRETS_AWS_{name}_SECRET_NAME',
        'secret_path_env': f'SECRETS_VAULT_{name}_SECRET_PATH',
        'doppler_secret_env': f'SECRETS_DOPPLER_{name}_SECRET_NAME',
    }


def raw_doppler_secret(doppler_values: dict, platform: str, key: str) -> str:
    """Return the raw stripped Doppler value for PLATFORM.KEY, or empty string.

    Mirrors hypeman-social's Doppler lookup (configured prefix first, then
    direct unprefixed key) so callers can distinguish an upper-case YOUR_*
    placeholder dropped by hypeman-social from a genuinely unset secret.
    """
    if not doppler_values:
        return ''
    doppler_env = backend_env_names(platform)['doppler_secret_env']
    prefix = (os.getenv(doppler_env) or platform.lower()).upper()
    prefixed_target = f'{prefix}_{key.upper()}'
    direct_target = key.upper()
    for dkey, dval in doppler_values.items():
        if dkey.upper() == prefixed_target and dval is not None:
            return str(dval).strip()
    for dkey, dval in doppler_values.items():
        if dkey.upper() == direct_target and dval is not None:
            return str(dval).strip()
    return ''


__all__ = [
    'backend_env_names',
    'get_secret',
    'is_placeholder',
    'known_env_name',
    'load_secrets_from_aws',
    'load_secrets_from_doppler',
    'load_secrets_from_vault',
    'raw_doppler_secret',
    'secret_env_name',
]
