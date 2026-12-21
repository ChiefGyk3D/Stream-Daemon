"""YouTube Live streaming platform integration.

YouTube: Where Google gives you a free API key and 10,000 quota units per day.
Then you realize that checking if someone is live costs 100 units.
So you can check... 100 times a day. For free! Such fucking generosity.

Now you understand why we added retry logic and error handling.
Because Google's idea of "quota management" is about as reliable as
a drunk walking a tightrope. In the dark. On fire.
"""

import logging
import re
from datetime import UTC, datetime, timedelta

import httplib2
from googleapiclient.discovery import build

from stream_daemon.config import (
    backend_env_names,
    get_bool_config,
    get_config,
    get_secret,
)
from stream_daemon.platforms.base import StreamingPlatform
from stream_daemon.utils.net import (
    bounded_retry,
    get_http_timeout,
    redact_secret_from_text,
)

logger = logging.getLogger(__name__)

_NON_RETRYABLE_STATUS_RE = re.compile(r"\b(?:400|401|403|404)\b")

_NON_RETRYABLE_HTTPLIB2_ERRORS = tuple(
    cls
    for cls in (
        getattr(httplib2, "RelativeURIError", None),
        getattr(httplib2, "RedirectLimit", None),
        getattr(httplib2, "RedirectMissingLocation", None),
        getattr(httplib2, "UnimplementedDigestAuthOptionError", None),
        getattr(httplib2, "UnimplementedHmacDigestAuthOptionError", None),
        getattr(httplib2, "FailedToDecompressContent", None),
    )
    if isinstance(cls, type) and issubclass(cls, BaseException)
)


def _get_youtube_status_code(exc: Exception) -> int | None:
    """Extract an HTTP status code from a googleapiclient HttpError-like exception."""
    status = getattr(exc, "status_code", None)
    if isinstance(status, int) and not isinstance(status, bool):
        return status
    resp = getattr(exc, "resp", None)
    if resp is not None:
        resp_status = getattr(resp, "status", None)
        if isinstance(resp_status, int) and not isinstance(resp_status, bool):
            return resp_status
        if isinstance(resp_status, str) and resp_status.isdigit():
            return int(resp_status)
    return None


def _is_youtube_retryable(exc: Exception) -> bool:
    """Return True for transient timeout/OS/httplib2/5xx/429 errors, never 400/401/403/404 or quotaExceeded."""
    error_text = str(exc)
    content = getattr(exc, "content", b"")
    if isinstance(content, bytes):
        content_text = content.decode("utf-8", errors="replace")
    else:
        content_text = str(content) if content else ""
    combined = f"{error_text} {content_text}"
    lower = combined.lower()

    if "quotaexceeded" in lower or "dailylimitexceeded" in lower:
        return False

    status = _get_youtube_status_code(exc)
    if status is not None:
        if status in (400, 401, 403, 404):
            return False
        return status == 429 or 500 <= status < 600

    if _NON_RETRYABLE_STATUS_RE.search(lower):
        return False

    if _NON_RETRYABLE_HTTPLIB2_ERRORS and isinstance(
        exc, _NON_RETRYABLE_HTTPLIB2_ERRORS
    ):
        return False

    if isinstance(exc, (httplib2.ServerNotFoundError, httplib2.HttpLib2Error)):
        return True

    return isinstance(exc, (TimeoutError, ConnectionError, OSError))


class YouTubePlatform(StreamingPlatform):
    """YouTube Live streaming platform with enhanced error handling and quota management."""

    def __init__(self):
        super().__init__("YouTube")
        self.client = None
        self.channel_id = None
        self.username = None
        self.quota_exceeded = (
            False  # YouTube's way of saying "you checked too many times today"
        )
        self.quota_exceeded_time = None
        self.consecutive_errors = 0
        self.max_consecutive_errors = 5
        self.error_cooldown_time = None  # Track when error cooldown started
        self.last_check_failed = False
        self.timeout = get_http_timeout()
        self.max_attempts = 3

    def _execute_request(self, request):
        """Execute a YouTube API request with bounded jittered retries."""
        return bounded_retry(
            request.execute,
            max_attempts=self.max_attempts,
            retryable=_is_youtube_retryable,
        )

    def authenticate(self) -> bool:
        """Authenticate with YouTube API with error handling."""
        enable_raw = get_config("YouTube", "enable")
        if enable_raw is not None and not get_bool_config(
            "YouTube", "enable", default=False
        ):
            self.enabled = False
            return False

        api_key = None
        try:
            api_key = get_secret("YouTube", "api_key", **backend_env_names("YouTube"))
            self.username = get_config("YouTube", "username")

            # Optional: Channel ID for direct lookup (faster, but username works too)
            self.channel_id = get_config("YouTube", "channel_id")

            if not api_key:
                logger.warning("✗ YouTube API key not found")
                return False

            if not self.username:
                logger.warning("✗ YouTube username not configured")
                return False

            self.client = bounded_retry(
                lambda: build(
                    "youtube",
                    "v3",
                    developerKey=api_key,
                    http=httplib2.Http(timeout=self.timeout),
                ),
                max_attempts=self.max_attempts,
                retryable=_is_youtube_retryable,
            )

            # If channel_id not provided, look it up by username/handle
            if not self.channel_id:
                self.channel_id = self._get_channel_id_from_username()
                if not self.channel_id:
                    logger.warning(
                        f"✗ Could not find YouTube channel for username: {self.username}"
                    )
                    return False

            self.enabled = True
            self.consecutive_errors = 0
            self.last_check_failed = False
            logger.info("✓ YouTube authenticated")
            return True

        except Exception as e:  # noqa: BLE001  # keep the daemon alive; error is sanitized
            safe_error = redact_secret_from_text(str(e), api_key)
            logger.error(
                "✗ YouTube authentication failed (%s): %s",
                type(e).__name__,
                safe_error,
            )
            self.enabled = False
            return False

    def _get_channel_id_from_username(self) -> str | None:
        """Convert username/handle to channel ID with error handling."""
        try:
            # Ensure username has @ prefix for handle-based lookup
            lookup_username = (
                self.username if self.username.startswith("@") else f"@{self.username}"
            )

            # Try modern handle format first (@username)
            try:
                request = self.client.channels().list(
                    part="id", forHandle=lookup_username
                )

                response = self._execute_request(request)
                if response.get("items"):
                    channel_id = response["items"][0]["id"]
                    logger.info(f"✓ Resolved YouTube channel ID: {channel_id}")
                    return channel_id
            except Exception as e:  # noqa: BLE001  # fall through to the next lookup; error is sanitized
                logger.debug(
                    "Handle lookup failed for %s (%s): %s",
                    lookup_username,
                    type(e).__name__,
                    redact_secret_from_text(str(e)),
                )

            # If handle didn't work and original didn't have @, try legacy username
            if not self.username.startswith("@"):
                try:
                    request = self.client.channels().list(
                        part="id", forUsername=self.username
                    )
                    response = self._execute_request(request)
                    if response.get("items"):
                        channel_id = response["items"][0]["id"]
                        logger.info(f"✓ Resolved YouTube channel ID: {channel_id}")
                        return channel_id
                except Exception as e:  # noqa: BLE001  # fall through to the next lookup; error is sanitized
                    logger.debug(
                        "Username lookup failed for %s (%s): %s",
                        self.username,
                        type(e).__name__,
                        redact_secret_from_text(str(e)),
                    )

            return None

        except Exception as e:  # noqa: BLE001  # keep the daemon alive; error is sanitized
            logger.error(
                "Error resolving YouTube channel ID (%s): %s",
                type(e).__name__,
                redact_secret_from_text(str(e)),
            )
            return None

    def is_live(self, username: str | None = None) -> tuple[bool, dict | None]:
        """
        Check if a YouTube channel is live with comprehensive error handling.

        Args:
            username: Optional username/handle to check. If not provided, uses self.username.
                     Can be in format '@handle' or 'channelname'

        Returns:
            tuple: (is_live, stream_data) or (False, None) on error
        """
        if not self.enabled or not self.client:
            self.last_check_failed = False
            return False, None

        # Check if we're in error cooldown period (10 minutes after hitting max errors)
        if self.consecutive_errors >= self.max_consecutive_errors:
            if self.error_cooldown_time:
                time_since_error = datetime.now(UTC) - self.error_cooldown_time
                if time_since_error < timedelta(minutes=10):
                    # Still in cooldown period
                    remaining_min = 10 - (time_since_error.seconds // 60)
                    logger.debug(
                        f"YouTube in error cooldown (cooldown: {remaining_min} min remaining)"
                    )
                    self.last_check_failed = True
                    return False, None
                else:
                    # Cooldown expired, reset and try again
                    logger.info(
                        "YouTube error cooldown expired, resetting error count and resuming checks"
                    )
                    self.consecutive_errors = 0
                    self.error_cooldown_time = None
            else:
                # First time hitting max errors - start cooldown
                self.error_cooldown_time = datetime.now(UTC)
                logger.warning(
                    f"⚠ YouTube disabled temporarily due to {self.consecutive_errors} consecutive errors (10 minute cooldown)"
                )
                self.last_check_failed = True
                return False, None

        # Check if quota was exceeded recently (skip checks for 1 hour to avoid spam)
        if self.quota_exceeded and self.quota_exceeded_time:
            time_since_quota_error = datetime.now(UTC) - self.quota_exceeded_time
            if time_since_quota_error < timedelta(hours=1):
                # Still in cooldown period
                logger.debug(
                    f"YouTube API quota exceeded, skipping check (cooldown: {60 - time_since_quota_error.seconds // 60} min remaining)"
                )
                self.last_check_failed = True
                return False, None
            else:
                # Cooldown expired, try again
                logger.info("YouTube API quota cooldown expired, resuming checks")
                self.quota_exceeded = False
                self.quota_exceeded_time = None
                self.consecutive_errors = 0

        self.last_check_failed = False

        # Determine which channel to check
        channel_id_to_check = None

        try:
            if username and username != self.username:
                # Different username provided - need to resolve it
                channel_id_to_check = self._resolve_channel_id(username)
                if not channel_id_to_check:
                    logger.warning(
                        f"Could not resolve YouTube channel ID for: {username}"
                    )
                    return False, None
            else:
                # Use the authenticated channel
                channel_id_to_check = self.channel_id

            if not channel_id_to_check:
                logger.error("No YouTube channel ID available")
                self.last_check_failed = True
                return False, None

        except Exception as e:  # noqa: BLE001  # keep the daemon alive; error is sanitized
            self.last_check_failed = True
            self.consecutive_errors += 1
            logger.error(
                "Error resolving YouTube channel (%s): %s",
                type(e).__name__,
                redact_secret_from_text(str(e)),
            )
            return False, None

        try:
            # OPTIMIZED API USAGE (3 units total vs 101 units before!)
            # Old: search().list(eventType=live) = 100 units + videos().list() = 1 unit = 101 total
            # New: channels().list() = 1 + playlistItems().list(maxResults=5) = 1 + videos().list(id=...) = 1 = 3 total
            # Checking the 5 most recent uploads in one batched videos().list() call keeps
            # quota usage at 3 units while ensuring Shorts or scheduled uploads do not hide
            # an active livestream.

            # Step 1: Get channel's uploads playlist (1 unit)
            request = self.client.channels().list(
                part="contentDetails", id=channel_id_to_check
            )
            response = self._execute_request(request)

            if not response.get("items"):
                logger.debug(f"No YouTube channel found for ID: {channel_id_to_check}")
                self.consecutive_errors = 0
                self.last_check_failed = False
                return False, None

            # Step 2: Get the 5 most recent videos from uploads playlist (1 unit)
            uploads_playlist_id = response["items"][0]["contentDetails"][
                "relatedPlaylists"
            ]["uploads"]

            playlist_request = self.client.playlistItems().list(
                part="snippet", playlistId=uploads_playlist_id, maxResults=5
            )
            playlist_response = self._execute_request(playlist_request)

            playlist_items = playlist_response.get("items") or []
            if not playlist_items:
                logger.debug("No uploads found for YouTube channel")
                self.consecutive_errors = 0
                self.last_check_failed = False
                return False, None

            video_ids = []
            for item in playlist_items:
                vid = item.get("snippet", {}).get("resourceId", {}).get("videoId")
                if vid and vid not in video_ids:
                    video_ids.append(vid)

            if not video_ids:
                logger.debug("No video IDs found in YouTube uploads playlist")
                self.consecutive_errors = 0
                self.last_check_failed = False
                return False, None

            # Step 3: Check all candidate videos in one call (1 unit total)
            video_request = self.client.videos().list(
                part="liveStreamingDetails,snippet", id=",".join(video_ids)
            )
            video_response = self._execute_request(video_request)

            for video_data in video_response.get("items") or []:
                snippet = video_data.get("snippet", {})

                # Check liveBroadcastContent flag for explicit live status
                # "live" = currently streaming
                # "upcoming" = scheduled stream (not live yet)
                # "none" = regular on-demand video
                live_broadcast_content = snippet.get("liveBroadcastContent", "none")

                if live_broadcast_content != "live":
                    continue

                # Double-check with liveStreamingDetails (has actualEndTime = stream ended)
                live_details = video_data.get("liveStreamingDetails")
                if not live_details or live_details.get("actualEndTime"):
                    logger.debug(
                        "YouTube video marked as live but has no streaming details or already ended"
                    )
                    continue

                # Safe field access with defaults
                title = snippet.get("title", "Untitled Stream")
                thumbnails = snippet.get("thumbnails", {})
                thumbnail_url = thumbnails.get("high", {}).get("url") or thumbnails.get(
                    "medium", {}
                ).get("url")

                # Get concurrent viewers if available
                viewer_count = live_details.get("concurrentViewers")
                if viewer_count is not None:
                    try:
                        viewer_count = int(viewer_count)
                    except (ValueError, TypeError):
                        viewer_count = None

                stream_data = {
                    "title": title,
                    "viewer_count": viewer_count,
                    "thumbnail_url": thumbnail_url,
                    "game_name": None,  # YouTube doesn't have game/category in API
                }

                # Reset error counter on success
                self.consecutive_errors = 0
                self.last_check_failed = False
                return True, stream_data

            self.consecutive_errors = 0
            self.last_check_failed = False
            return False, None

        except Exception as e:  # noqa: BLE001  # keep the daemon alive; error is sanitized
            # Check if it's a quota exceeded error
            self.last_check_failed = True
            self.consecutive_errors += 1
            error_str = str(e)
            content = getattr(e, "content", b"")
            content_text = (
                content.decode("utf-8", errors="replace")
                if isinstance(content, bytes)
                else str(content or "")
            )
            combined_error = f"{error_str} {content_text}"
            safe_error = redact_secret_from_text(error_str)
            error_type = type(e).__name__

            if "quotaExceeded" in combined_error or "quota" in combined_error.lower():
                if not self.quota_exceeded:
                    # First time hitting quota limit
                    self.quota_exceeded = True
                    self.quota_exceeded_time = datetime.now(UTC)
                    logger.error(
                        "❌ YouTube API quota exceeded! Pausing YouTube checks for 1 hour."
                    )
                    logger.error("   YouTube has strict daily quotas. Consider:")
                    logger.error(
                        "   • Increasing check interval (SETTINGS_CHECK_INTERVAL)"
                    )
                    logger.error("   • Disabling YouTube monitoring temporarily")
                    logger.error(
                        "   • Requesting quota increase from Google Cloud Console"
                    )
                else:
                    logger.debug("YouTube quota still exceeded (cooldown active)")
            else:
                # Enhanced error logging with error type and sanitized details
                logger.error(
                    "⚠ Error checking YouTube (%s): %s", error_type, safe_error
                )
                logger.error(
                    f"   Consecutive errors: {self.consecutive_errors}/{self.max_consecutive_errors}"
                )

                # Provide specific guidance based on error type
                if "403" in error_str or "forbidden" in error_str.lower():
                    logger.error(
                        "   → 403 Forbidden: Check API key is valid and YouTube Data API v3 is enabled"
                    )
                elif "401" in error_str or "unauthorized" in error_str.lower():
                    logger.error(
                        "   → 401 Unauthorized: Verify API key is correct (should start with 'AIza')"
                    )
                elif "404" in error_str or "not found" in error_str.lower():
                    logger.error(
                        f"   → 404 Not Found: Channel '{self.username}' may not exist or username is incorrect"
                    )
                elif "timeout" in error_str.lower() or "timed out" in error_str.lower():
                    logger.error(
                        "   → Network timeout: Check internet connection and firewall settings"
                    )
                elif "connection" in error_str.lower():
                    logger.error(
                        "   → Connection error: Check network connectivity to googleapis.com"
                    )
                else:
                    logger.error("   → Check YouTube credentials and API configuration")

                if self.consecutive_errors >= self.max_consecutive_errors:
                    logger.error(
                        "   ⏰ YouTube will enter 10-minute cooldown to prevent API abuse"
                    )
            return False, None

    def _resolve_channel_id(self, username: str) -> str | None:
        """Resolve a channel ID from a username/handle (for any user, not just authenticated one)."""
        try:
            # Ensure username has @ prefix for handle-based lookup
            lookup_username = username if username.startswith("@") else f"@{username}"

            # Try modern handle format first (@username)
            request = self.client.channels().list(part="id", forHandle=lookup_username)

            response = self._execute_request(request)
            if response.get("items"):
                channel_id = response["items"][0]["id"]
                logger.debug(
                    f"✓ Resolved YouTube channel ID for {username}: {channel_id}"
                )
                return channel_id

            # If handle didn't work and original didn't have @, try legacy username
            if not username.startswith("@"):
                request = self.client.channels().list(part="id", forUsername=username)
                response = self._execute_request(request)
                if response.get("items"):
                    channel_id = response["items"][0]["id"]
                    logger.debug(
                        f"✓ Resolved YouTube channel ID for {username}: {channel_id}"
                    )
                    return channel_id

            return None
        except Exception as e:  # noqa: BLE001  # keep the daemon alive; error is sanitized
            self.last_check_failed = True
            self.consecutive_errors += 1
            logger.warning(
                "Error resolving YouTube channel ID for %s (%s): %s",
                username,
                type(e).__name__,
                redact_secret_from_text(str(e)),
            )
            return None
