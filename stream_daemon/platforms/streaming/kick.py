"""Kick streaming platform integration.

Kick: The platform that looked at Twitch and said "what if we did that, but greener?"
Then made their API so fucking unstable we have to fall back to scraping their public pages
like it's 2005 and we're trying to steal MP3s from MySpace.

At least they're honest about it - the OAuth server doesn't always feel like working.
Sometimes it's tired. Sometimes it's hung over. Sometimes it just says "fuck you" and returns 500.
This is what cutting-edge streaming infrastructure looks like in 2026, folks.
"""

import logging
import os
from datetime import UTC

import requests
from hypeman_social.config.secrets import _doppler_project_values

from stream_daemon.config import (
    backend_env_names,
    get_bool_config,
    get_secret,
    is_placeholder,
)
from stream_daemon.config.secrets import raw_doppler_secret
from stream_daemon.platforms.base import StreamingPlatform
from stream_daemon.utils.net import bounded_retry, get_http_timeout

logger = logging.getLogger(__name__)


class _KickTransientHTTPError(Exception):
    """Internal sentinel for HTTP 5xx responses that should trigger bounded_retry."""

    def __init__(self, response):
        super().__init__(f"HTTP {response.status_code}")
        self.response = response


class KickPlatform(StreamingPlatform):
    """Kick streaming platform with optional authentication."""

    def __init__(self):
        super().__init__("Kick")
        # Note: self.enabled is set to False in parent class
        self.client_id = None
        self.client_secret = None
        self.access_token = None
        self.use_auth = False
        self.consecutive_errors = 0
        self.max_consecutive_errors = 5
        self.error_cooldown_time = None  # Track when error cooldown started
        self.last_check_failed = False
        self.timeout = get_http_timeout(default=10.0)
        self.max_attempts = 3

    def _request_with_retry(self, method_fn, *args, **kwargs):
        """Execute a requests call with bounded timeout and jittered retry on transient errors.

        Retries only requests.Timeout, requests.ConnectionError, and HTTP 5xx.
        Never retries HTTP 400, 401, 403, or 404.
        """

        def _do_request():
            response = method_fn(*args, timeout=self.timeout, **kwargs)
            status = getattr(response, "status_code", None)
            if (
                isinstance(status, int)
                and not isinstance(status, bool)
                and 500 <= status < 600
            ):
                raise _KickTransientHTTPError(response)
            return response

        try:
            return bounded_retry(
                _do_request,
                max_attempts=self.max_attempts,
                retryable=(
                    requests.Timeout,
                    requests.ConnectionError,
                    _KickTransientHTTPError,
                ),
            )
        except _KickTransientHTTPError as exc:
            return exc.response

    def _request_oauth_token(self, client_id: str, client_secret: str) -> str | None:
        """Request a fresh OAuth access token from Kick using client credentials."""
        # Use correct OAuth server endpoint (id.kick.com, not api.kick.com)
        token_url = "https://id.kick.com/oauth/token"  # noqa: S105  # not a credential, it is the OAuth endpoint URL
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        data = {
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": client_secret,
        }
        response = self._request_with_retry(
            requests.post, token_url, data=data, headers=headers
        )

        if response.status_code != 200:
            logger.error(
                f"✗ Kick OAuth token request failed (status {response.status_code})"
            )
            return None

        token_data = response.json()
        access_token = token_data.get("access_token")
        if not access_token:
            logger.error("✗ Kick OAuth token response missing access_token")
            return None

        return access_token

    def _refresh_access_token(self) -> bool:
        """Refresh the Kick OAuth access token using stored client credentials."""
        if not (self.client_id and self.client_secret):
            logger.warning(
                "⚠ Cannot refresh Kick OAuth token: client credentials not stored"
            )
            return False

        try:
            access_token = self._request_oauth_token(self.client_id, self.client_secret)
        except Exception as e:  # noqa: BLE001  # keep the daemon alive; only error type is logged
            exc_name = type(e).__name__
            logger.warning("⚠ Kick OAuth refresh failed (%s)", exc_name)
            return False

        if not access_token:
            return False

        self.access_token = access_token
        logger.info("✓ Refreshed Kick OAuth access token")
        return True

    def authenticate(self) -> bool:
        """Authenticate with Kick API (OAuth when configured; public API only when no credentials exist)."""
        if not get_bool_config("Kick", "enable", default=False):
            self.enabled = False
            return False

        # Never mask a failed Doppler secret load with public API fallback.
        doppler_values = {}
        doppler_token = os.getenv("DOPPLER_TOKEN")
        if doppler_token:
            if is_placeholder(doppler_token):
                logger.error(
                    "✗ Kick authentication aborted: DOPPLER_TOKEN is empty or a template placeholder"
                )
                self.enabled = False
                self.use_auth = False
                self.access_token = None
                return False
            doppler_values = _doppler_project_values()
            if not doppler_values:
                logger.error(
                    "✗ Kick authentication aborted: DOPPLER_TOKEN is set but Doppler secrets could not be loaded"
                )
                self.enabled = False
                self.use_auth = False
                self.access_token = None
                return False

        # Try to get credentials for authenticated API
        client_id = get_secret("Kick", "client_id", **backend_env_names("Kick"))
        client_secret = get_secret("Kick", "client_secret", **backend_env_names("Kick"))

        raw_client_id = (
            raw_doppler_secret(doppler_values, "Kick", "client_id")
            or os.getenv("KICK_CLIENT_ID", "").strip()
        )
        raw_client_secret = (
            raw_doppler_secret(doppler_values, "Kick", "client_secret")
            or os.getenv("KICK_CLIENT_SECRET", "").strip()
        )

        # Refuse public API fallback if env contains template placeholders.
        if (client_id is None and raw_client_id and is_placeholder(raw_client_id)) or (
            client_secret is None
            and raw_client_secret
            and is_placeholder(raw_client_secret)
        ):
            logger.error(
                "✗ Kick OAuth credentials contain a template placeholder; refusing public API fallback"
            )
            self.enabled = False
            self.use_auth = False
            self.access_token = None
            return False

        # Refuse public API fallback when only half of the OAuth pair is set.
        if bool(client_id) != bool(client_secret):
            logger.error(
                "✗ Kick OAuth credentials incomplete (both KICK_CLIENT_ID and KICK_CLIENT_SECRET are required)"
            )
            self.enabled = False
            self.use_auth = False
            self.access_token = None
            return False

        if client_id and client_secret:
            self.client_id = client_id
            self.client_secret = client_secret
            try:
                access_token = self._request_oauth_token(client_id, client_secret)
            except Exception as e:  # noqa: BLE001  # fail closed on startup auth error; only error type is logged
                logger.error("✗ Kick authentication error (%s)", type(e).__name__)
                self.enabled = False
                self.use_auth = False
                self.access_token = None
                return False

            if not access_token:
                self.enabled = False
                self.use_auth = False
                self.access_token = None
                return False

            self.access_token = access_token
            self.use_auth = True
            self.enabled = True
            self.consecutive_errors = 0
            logger.info("✓ Kick authenticated (using official API)")
            return True

        # Fall back to public API only when no OAuth credentials are configured.
        self.enabled = True
        self.use_auth = False
        self.access_token = None
        logger.info("✓ Kick enabled (using public API)")
        return True

    def is_live(self, username: str) -> tuple[bool, dict | None]:
        """
        Check if Kick stream is live.

        Args:
            username: Kick username to check

        Returns:
            tuple: (is_live, stream_data) or (False, None) on error
        """
        if not self.enabled:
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
                        f"Kick in error cooldown (cooldown: {remaining_min} min remaining)"
                    )
                    self.last_check_failed = True
                    return False, None
                else:
                    # Cooldown expired, reset and try again
                    logger.info(
                        "Kick error cooldown expired, resetting error count and resuming checks"
                    )
                    self.consecutive_errors = 0
                    self.error_cooldown_time = None
            else:
                # First time hitting max errors - start cooldown
                from datetime import datetime

                self.error_cooldown_time = datetime.now(UTC)
                logger.warning(
                    f"⚠ Kick disabled temporarily due to {self.consecutive_errors} consecutive errors (10 minute cooldown)"
                )
                self.last_check_failed = True
                return False, None

        self.last_check_failed = False
        try:
            if self.use_auth:
                if not self.access_token:
                    return self._record_authenticated_error(
                        "missing OAuth access token"
                    )
                # Use official authenticated API
                return self._check_authenticated(username)
            # Fall back to public scraping API when explicitly unauthenticated
            return self._check_public(username)
        except Exception as e:  # noqa: BLE001  # keep the daemon alive; only error type/status is logged
            self.last_check_failed = True
            self.consecutive_errors += 1
            error_type = type(e).__name__
            response = getattr(e, "response", None)
            status_code = getattr(response, "status_code", None)

            if isinstance(status_code, int) and not isinstance(status_code, bool):
                logger.error(
                    "⚠ Error checking Kick/%s (%s, HTTP %d)",
                    username,
                    error_type,
                    status_code,
                )
            else:
                logger.error("⚠ Error checking Kick/%s (%s)", username, error_type)
            logger.error(
                "   Consecutive errors: %d/%d",
                self.consecutive_errors,
                self.max_consecutive_errors,
            )

            # Provide specific guidance based on structured exception type/status
            if status_code == 401:
                logger.error("   → 401 Unauthorized: OAuth token invalid or expired")
                logger.error(
                    "   → Re-authenticate or check KICK_CLIENT_ID/CLIENT_SECRET"
                )
            elif status_code == 403:
                logger.error(
                    "   → 403 Forbidden: Check OAuth permissions or Cloudflare protection"
                )
            elif status_code == 404:
                logger.error("   → 404 Not Found: Channel '%s' may not exist", username)
            elif isinstance(e, requests.Timeout):
                logger.error(
                    "   → Network timeout: Check internet connection and firewall settings"
                )
            elif isinstance(e, requests.ConnectionError):
                logger.error(
                    "   → Connection error: Check network connectivity to kick.com"
                )
            else:
                logger.error("   → Check Kick credentials and network configuration")

            if self.consecutive_errors >= self.max_consecutive_errors:
                logger.error("   ⏰ Kick will enter cooldown to prevent API abuse")

            return False, None

    def _record_authenticated_error(self, reason: str) -> tuple[bool, dict | None]:
        """Increment error counter and log cooldown transition for authenticated Kick checks."""
        self.last_check_failed = True
        self.consecutive_errors += 1
        logger.warning(
            "⚠ Authenticated Kick check failed (%s) (consecutive errors: %d/%d)",
            reason,
            self.consecutive_errors,
            self.max_consecutive_errors,
        )
        if self.consecutive_errors >= self.max_consecutive_errors:
            logger.error("   ⏰ Kick will enter cooldown to prevent API abuse")
        return False, None

    def _check_authenticated(self, username: str) -> tuple[bool, dict | None]:
        """Check stream status using authenticated official Kick API.

        Does not fall back to the unauthenticated public API: an auth or API
        error increments consecutive_errors instead of letting a degraded
        public-endpoint response reset errors and trigger false offline alerts.
        """
        try:
            # Use the /channels endpoint with slug parameter (works better than searching livestreams)
            channels_url = "https://api.kick.com/public/v1/channels"
            params = {"slug": username}

            def _get_channels():
                headers = {
                    "Authorization": f"Bearer {self.access_token}",
                    "Accept": "application/json",
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                }
                return self._request_with_retry(
                    requests.get, channels_url, headers=headers, params=params
                )

            response = _get_channels()

            if response.status_code == 401:
                logger.warning(
                    "⚠ Kick channels API returned 401 Unauthorized; refreshing OAuth token and retrying once"
                )
                if not self._refresh_access_token():
                    return self._record_authenticated_error(
                        "OAuth token refresh failed"
                    )
                response = _get_channels()

            if response.status_code != 200:
                return self._record_authenticated_error(f"HTTP {response.status_code}")

            result = response.json()
            channels = result.get("data", [])

            if not channels:
                # Channel not found or offline (successful API response)
                self.consecutive_errors = 0
                self.last_check_failed = False
                return False, None

            channel = channels[0]

            # Check if livestream is active
            stream = channel.get("stream", {})
            is_live = stream.get("is_live", False)

            if not is_live:
                self.consecutive_errors = 0
                self.last_check_failed = False
                return False, None

            # Extract stream information
            stream_title = channel.get("stream_title", "Live Stream")
            viewer_count = stream.get("viewer_count")
            thumbnail_url = stream.get("thumbnail")

            category = channel.get("category", {})
            game_name = category.get("name") if isinstance(category, dict) else None

            stream_data = {
                "title": stream_title,
                "viewer_count": int(viewer_count) if viewer_count is not None else None,
                "thumbnail_url": thumbnail_url,
                "game_name": game_name,
            }

            # Reset error counter on success
            self.consecutive_errors = 0
            self.last_check_failed = False
            return True, stream_data

        except Exception as e:  # noqa: BLE001  # keep the daemon alive; only error type is logged
            return self._record_authenticated_error(type(e).__name__)

    def _check_public(self, username: str) -> tuple[bool, dict | None]:
        """Check stream status using public API (fallback)."""
        # Old public API endpoint
        url = f"https://kick.com/api/v2/channels/{username}/livestream"
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/119.0.0.0 Safari/537.36",
            "Accept": "application/json",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": "https://kick.com/",
        }
        response = self._request_with_retry(requests.get, url, headers=headers)

        if response.status_code != 200:
            self.last_check_failed = True
            self.consecutive_errors += 1
            logger.warning(
                f"⚠ Kick public API returned HTTP {response.status_code} for {username} "
                f"(consecutive errors: {self.consecutive_errors}/{self.max_consecutive_errors})"
            )
            if response.status_code == 403:
                logger.warning(
                    "   → 403 Forbidden (likely Cloudflare protection on public API); "
                    "configure KICK_CLIENT_ID and KICK_CLIENT_SECRET for official OAuth API"
                )
            if self.consecutive_errors >= self.max_consecutive_errors:
                logger.error("   ⏰ Kick will enter cooldown to prevent API abuse")
            return False, None

        data = response.json()
        if data and data.get("data"):
            livestream = data["data"]
            if livestream.get("is_live"):
                title = livestream.get("session_title", "Live Stream")
                viewer_count = livestream.get("viewer_count") or livestream.get(
                    "viewers"
                )
                thumbnail_url = (
                    livestream.get("thumbnail", {}).get("url")
                    if livestream.get("thumbnail")
                    else None
                )
                category = livestream.get("category", {})
                game_name = category.get("name") if category else None

                stream_data = {
                    "title": title,
                    "viewer_count": int(viewer_count) if viewer_count else None,
                    "thumbnail_url": thumbnail_url,
                    "game_name": game_name,
                }
                # Reset error counter on success
                self.consecutive_errors = 0
                self.last_check_failed = False
                return True, stream_data

        # Reset error counter on actual HTTP 200 offline response
        self.consecutive_errors = 0
        self.last_check_failed = False
        return False, None
