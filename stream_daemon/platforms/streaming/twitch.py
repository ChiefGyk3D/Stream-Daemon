"""Twitch streaming platform integration.

Pollution check if someone is playing video games on the internet.
Then tell other parts of the internet about it.

Revolutionary stuff. We're really pushing the boundaries of human achievement here.
Forget curing cancer - someone needs to know when xXGamerBoi420Xx starts his Fortnite stream.
"""

import asyncio
import logging
import re
from datetime import UTC

from twitchAPI.twitch import Twitch

from stream_daemon.config import (
    backend_env_names,
    get_bool_config,
    get_config,
    get_secret,
)
from stream_daemon.platforms.base import StreamingPlatform
from stream_daemon.utils.net import bounded_retry, get_http_timeout

logger = logging.getLogger(__name__)

_NON_RETRYABLE_STATUS_RE = re.compile(r"\b(?:400|401|403|404)\b")

try:
    from twitchAPI.type import TwitchBackendException as _TwitchBackendException
except ImportError:  # pragma: no cover
    _TwitchBackendException = None

try:
    import aiohttp as _aiohttp
except ImportError:  # pragma: no cover
    _aiohttp = None


def _collect_exception_types(
    module, names: tuple[str, ...]
) -> tuple[type[BaseException], ...]:
    if module is None:
        return ()
    return tuple(
        cls
        for name in names
        if isinstance((cls := getattr(module, name, None)), type)
        and issubclass(cls, BaseException)
    )


_AIOHTTP_NON_RETRYABLE_ERRORS = _collect_exception_types(
    _aiohttp,
    ("ClientConnectorCertificateError", "ClientConnectorSSLError"),
)
_AIOHTTP_RETRYABLE_ERRORS = _collect_exception_types(
    _aiohttp,
    (
        "ServerDisconnectedError",
        "ServerConnectionError",
        "ClientPayloadError",
        "ClientConnectionError",
    ),
)
_NON_RETRYABLE_TYPE_NAMES = frozenset(
    {
        "ClientConnectorCertificateError",
        "ClientConnectorSSLError",
    }
)
_TRANSIENT_TYPE_NAMES = frozenset(
    {
        "TwitchBackendException",
        "ServerDisconnectedError",
        "ServerConnectionError",
        "ClientPayloadError",
        "ClientConnectionError",
    }
)


def _is_twitch_retryable(exc: Exception) -> bool:
    """Return True only for transient network/timeout/backend errors, never 401/403/404 or TLS cert errors."""
    status = getattr(exc, "status", None) or getattr(exc, "code", None)
    if status in (400, 401, 403, 404):
        return False
    if isinstance(status, int) and (status == 429 or 500 <= status < 600):
        return True

    error_lower = str(exc).lower()
    if _NON_RETRYABLE_STATUS_RE.search(error_lower) or any(
        marker in error_lower for marker in ("unauthorized", "forbidden", "not found")
    ):
        return False

    if _AIOHTTP_NON_RETRYABLE_ERRORS and isinstance(exc, _AIOHTTP_NON_RETRYABLE_ERRORS):
        return False

    mro_names = {cls.__name__ for cls in type(exc).__mro__}
    if mro_names & _NON_RETRYABLE_TYPE_NAMES:
        return False

    if _TwitchBackendException is not None and isinstance(exc, _TwitchBackendException):
        return True

    if _AIOHTTP_RETRYABLE_ERRORS and isinstance(exc, _AIOHTTP_RETRYABLE_ERRORS):
        return True

    if mro_names & _TRANSIENT_TYPE_NAMES:
        return True

    return isinstance(exc, (TimeoutError, ConnectionError, OSError))


async def _collect_async_iter(async_iter) -> list:
    """Collect all items from an async iterator."""
    items = []
    async for item in async_iter:
        items.append(item)
    return items


class TwitchPlatform(StreamingPlatform):
    """Twitch streaming platform with enhanced error handling and retry logic."""

    def __init__(self):
        super().__init__("Twitch")
        self.client = None
        self.client_id = None
        self.client_secret = None
        self.consecutive_errors = 0
        self.max_consecutive_errors = 5
        self.error_cooldown_time = None  # Track when error cooldown started
        self.last_check_failed = False
        self.timeout = get_http_timeout()
        self.max_attempts = 3

    def authenticate(self) -> bool:
        """Authenticate with Twitch API with error handling."""
        enable_raw = get_config("Twitch", "enable")
        if enable_raw is not None and not get_bool_config(
            "Twitch", "enable", default=False
        ):
            self.enabled = False
            return False

        try:
            self.client_id = get_secret(
                "Twitch", "client_id", **backend_env_names("Twitch")
            )
            self.client_secret = get_secret(
                "Twitch", "client_secret", **backend_env_names("Twitch")
            )
            if not all([self.client_id, self.client_secret]):
                logger.warning("✗ Twitch credentials not found")
                return False

            # Test authentication by creating a client
            async def test_auth():
                client = None
                try:
                    client = await asyncio.wait_for(
                        Twitch(self.client_id, self.client_secret),
                        timeout=self.timeout,
                    )
                    return True
                finally:
                    if client:
                        try:
                            await asyncio.wait_for(client.close(), timeout=self.timeout)
                        except Exception as close_err:  # noqa: BLE001  # best-effort cleanup
                            logger.debug(
                                "Error closing Twitch client (%s)",
                                type(close_err).__name__,
                            )

            bounded_retry(
                lambda: asyncio.run(test_auth()),
                max_attempts=self.max_attempts,
                retryable=_is_twitch_retryable,
            )
            self.enabled = True
            self.consecutive_errors = 0
            self.last_check_failed = False
            logger.info("✓ Twitch authenticated")
            return True

        except Exception as e:  # noqa: BLE001  # keep the daemon alive; only error type is logged
            logger.error("✗ Twitch authentication failed (%s)", type(e).__name__)
            self.enabled = False
            return False

    def is_live(self, username: str) -> tuple[bool, dict | None]:
        """
        Check if Twitch stream is live with retry logic and error handling.

        The digital equivalent of walking past someone's house to see if they're home,
        except we do it every 3 minutes and tell everyone on social media when we spot them.

        Args:
            username: Twitch username to check

        Returns:
            tuple: (is_live, stream_data) or (False, None) on error
        """
        if not self.enabled or not self.client_id:
            self.last_check_failed = False
            return False, None

        # Check if we're in error cooldown period (10 minutes after hitting max errors)
        if self.consecutive_errors >= self.max_consecutive_errors:
            if self.error_cooldown_time:
                from datetime import datetime, timedelta

                time_since_error = datetime.now(UTC) - self.error_cooldown_time
                if time_since_error < timedelta(minutes=10):
                    # Still in cooldown period
                    remaining_min = 10 - (time_since_error.seconds // 60)
                    logger.debug(
                        f"Twitch in error cooldown (cooldown: {remaining_min} min remaining)"
                    )
                    self.last_check_failed = True
                    return False, None
                else:
                    # Cooldown expired, reset and try again
                    logger.info(
                        "Twitch error cooldown expired, resetting error count and resuming checks"
                    )
                    self.consecutive_errors = 0
                    self.error_cooldown_time = None
            else:
                # First time hitting max errors - start cooldown
                from datetime import datetime

                self.error_cooldown_time = datetime.now(UTC)
                logger.warning(
                    f"⚠ Twitch disabled temporarily due to {self.consecutive_errors} consecutive errors (10 minute cooldown)"
                )
                self.last_check_failed = True
                return False, None

        self.last_check_failed = False
        try:
            # Run async check synchronously with bounded timeout per API operation
            async def check_live():
                client = None
                try:
                    client = await asyncio.wait_for(
                        Twitch(self.client_id, self.client_secret),
                        timeout=self.timeout,
                    )

                    # Get user info with timeout protection
                    users = await asyncio.wait_for(
                        _collect_async_iter(client.get_users(logins=[username])),
                        timeout=self.timeout,
                    )

                    if not users:
                        logger.debug(f"Twitch user '{username}' not found")
                        return False, None

                    user_id = users[0].id

                    # Check stream status with timeout protection
                    streams = await asyncio.wait_for(
                        _collect_async_iter(client.get_streams(user_id=[user_id])),
                        timeout=self.timeout,
                    )

                    live_streams = [s for s in streams if s.type == "live"]

                    if live_streams:
                        stream = live_streams[0]
                        # Return stream data with safe field access
                        stream_data = {
                            "title": getattr(stream, "title", "Untitled Stream"),
                            "viewer_count": getattr(stream, "viewer_count", 0),
                            "thumbnail_url": stream.thumbnail_url.replace(
                                "{width}", "1280"
                            ).replace("{height}", "720")
                            if hasattr(stream, "thumbnail_url") and stream.thumbnail_url
                            else None,
                            "game_name": getattr(stream, "game_name", "Unknown"),
                        }
                        return True, stream_data
                    return False, None

                except TimeoutError:
                    logger.debug("Twitch API timeout checking %s", username)
                    raise
                except Exception as e:
                    logger.debug(
                        "Error in Twitch async check for %s (%s)",
                        username,
                        type(e).__name__,
                    )
                    raise
                finally:
                    if client:
                        try:
                            await asyncio.wait_for(client.close(), timeout=self.timeout)
                        except Exception as close_err:  # noqa: BLE001  # best-effort cleanup
                            logger.debug(
                                "Error closing Twitch client (%s)",
                                type(close_err).__name__,
                            )

            result = bounded_retry(
                lambda: asyncio.run(check_live()),
                max_attempts=self.max_attempts,
                retryable=_is_twitch_retryable,
            )
            self.consecutive_errors = 0  # Reset on success
            self.last_check_failed = False
            return result

        except TimeoutError:
            self.last_check_failed = True
            self.consecutive_errors += 1
            logger.error(f"⚠ Twitch API timeout for {username}")
            logger.error(
                f"   Consecutive errors: {self.consecutive_errors}/{self.max_consecutive_errors}"
            )
            logger.error(
                "   → Network timeout: Check internet connection and firewall settings"
            )
            logger.error("   → Consider increasing timeout or check Twitch API status")
            if self.consecutive_errors >= self.max_consecutive_errors:
                logger.error("   ⏰ Twitch will enter cooldown to prevent API abuse")
            return False, None
        except Exception as e:  # noqa: BLE001  # keep the daemon alive; only sanitized error type is logged
            self.last_check_failed = True
            self.consecutive_errors += 1
            error_str = str(e)
            error_type = type(e).__name__

            logger.error("⚠ Error checking Twitch/%s (%s)", username, error_type)
            logger.error(
                f"   Consecutive errors: {self.consecutive_errors}/{self.max_consecutive_errors}"
            )

            # Provide specific guidance based on error type
            if "401" in error_str or "unauthorized" in error_str.lower():
                logger.error("   → 401 Unauthorized: OAuth token invalid or expired")
                logger.error(
                    "   → Re-authenticate or check TWITCH_CLIENT_ID/CLIENT_SECRET"
                )
            elif "403" in error_str or "forbidden" in error_str.lower():
                logger.error(
                    "   → 403 Forbidden: Check OAuth scopes or API permissions"
                )
            elif "404" in error_str or "not found" in error_str.lower():
                logger.error(f"   → 404 Not Found: User '{username}' may not exist")
            elif "rate limit" in error_str.lower() or "429" in error_str:
                logger.error(
                    "   → Rate Limited: Too many API requests, will retry with backoff"
                )
            elif "connection" in error_str.lower():
                logger.error(
                    "   → Connection error: Check network connectivity to twitch.tv"
                )
            else:
                logger.error("   → Check Twitch credentials and network configuration")

            if self.consecutive_errors >= self.max_consecutive_errors:
                logger.error("   ⏰ Twitch will enter cooldown to prevent API abuse")
            return False, None
