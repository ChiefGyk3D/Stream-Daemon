"""
Stream Daemon - Universal streaming-to-social bridge
Monitors streaming platforms and posts to social media
Configuration via .env files and environment variables only

Or in plain English: We built a fucking robot to watch other people play video games,
then tell the entire goddamn internet about it. This is what we do with Computer Science
degrees now. Your parents are so proud.
"""

import logging
import os
import signal
import sys
import threading
import time

from dotenv import load_dotenv
from hypeman_social.config.secrets import _doppler_project_values
from hypeman_social.observability import HealthState, start_health_server

from stream_daemon.ai import AIMessageGenerator

# Import from modularized package
from stream_daemon.config import (
    backend_env_names,
    get_bool_config,
    get_config,
    get_int_config,
    get_secret,
    get_usernames,
    is_placeholder,
)
from stream_daemon.config.preflight import enforce_required_secrets
from stream_daemon.config.secrets import raw_doppler_secret
from stream_daemon.models import StreamState, StreamStatus
from stream_daemon.platforms.social import (
    BlueskyPlatform,
    DiscordPlatform,
    MastodonPlatform,
    MatrixPlatform,
)
from stream_daemon.platforms.streaming import (
    KickPlatform,
    TwitchPlatform,
    YouTubePlatform,
)
from stream_daemon.publisher import post_to_social_async, reconcile_late_results
from stream_daemon.utils import parse_sectioned_message_file

# Configure logging to use local timezone instead of UTC
logging.Formatter.converter = time.localtime

# Setup logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# Load environment variables from .env file if it exists
load_dotenv()
logger.info("Environment variables loaded")


DEFAULT_MAX_CONSECUTIVE_ERRORS = 5
DEFAULT_MAX_BACKOFF_SECONDS = 3600


class _AllPlatformChecksFailedError(RuntimeError):
    """Raised when every monitored stream check in a poll cycle fails."""


def calculate_backoff_seconds(
    consecutive_errors: int,
    base_sleep: int,
    max_backoff: int = DEFAULT_MAX_BACKOFF_SECONDS,
) -> int:
    """Return bounded exponential backoff duration in seconds."""
    if consecutive_errors <= 0:
        return 0
    bounded_base = max(0, base_sleep)
    bounded_max = max(0, max_backoff)
    if bounded_base == 0 or bounded_max == 0:
        return 0
    exponent = min(consecutive_errors - 1, 30)
    return min(bounded_base * (2 ** exponent), bounded_max)


def _make_signal_handler(
    stop_event: threading.Event,
    received_signals: list[str] | None = None,
):
    """Create a signal handler that triggers graceful shutdown via stop_event.

    Avoids calling logger.* inside the signal handler to prevent reentrant
    stderr RuntimeErrors; callers log recorded signals after waking.
    """

    def _handle_shutdown(signum: int, _frame: object = None) -> None:
        stop_event.set()
        if received_signals is not None:
            try:
                sig_name = signal.Signals(signum).name
            except ValueError:
                sig_name = str(signum)
            received_signals.append(sig_name)

    return _handle_shutdown


def register_signal_handlers(
    stop_event: threading.Event,
    received_signals: list[str] | None = None,
) -> dict[int, object]:
    """Register SIGTERM and SIGINT handlers when running on the main thread.

    Returns a mapping of signals to their prior handlers so callers can
    restore them cleanly on exit.
    """
    if threading.current_thread() is not threading.main_thread():
        logger.debug("Skipping signal handler registration outside main thread")
        return {}

    handler = _make_signal_handler(stop_event, received_signals)
    previous: dict[int, object] = {}
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            previous[sig] = signal.signal(sig, handler)
        except ValueError:
            logger.debug("Could not register handler for signal %s", sig)
    return previous


def _restore_signal_handlers(previous_handlers: dict[int, object]) -> None:
    """Restore previously registered signal handlers if on the main thread."""
    if not previous_handlers or threading.current_thread() is not threading.main_thread():
        return
    for sig, prev in previous_handlers.items():
        if prev is None:
            continue
        try:
            signal.signal(sig, prev)
        except (ValueError, TypeError, OSError):
            logger.debug("Could not restore handler for signal %s", sig)


def _stop_health_server(health_server: object | None) -> None:
    """Stop the background health HTTP server cleanly if supported."""
    if health_server is None:
        return
    shutdown = getattr(health_server, 'shutdown', None)
    if callable(shutdown):
        try:
            shutdown()
        except Exception as exc:  # noqa: BLE001
            logger.debug("Health server shutdown error: %s", type(exc).__name__)
    server_close = getattr(health_server, 'server_close', None)
    if callable(server_close):
        try:
            server_close()
        except Exception as exc:  # noqa: BLE001
            logger.debug("Health server close error: %s", type(exc).__name__)


def _log_clean_shutdown(received_signals: list[str]) -> None:
    """Log recorded shutdown signals (if any) and clean exit message."""
    if received_signals:
        logger.info(
            "Received %s, initiating graceful shutdown...",
            ", ".join(received_signals),
        )
    logger.info("👋 Stream Daemon stopped cleanly")


def _has_secret_configured(platform_name: str, key: str) -> bool:
    """Return True if a non-placeholder secret exists via secrets backend or env."""
    if get_secret(platform_name, key, **backend_env_names(platform_name)):
        return True
    if os.getenv('DOPPLER_TOKEN'):
        raw_doppler = raw_doppler_secret(_doppler_project_values(), platform_name, key)
        if raw_doppler and not is_placeholder(raw_doppler):
            return True
    raw_env = os.getenv(f'{platform_name.upper()}_{key.upper()}', '').strip()
    return bool(raw_env and not is_placeholder(raw_env))


def _has_real_config_value(value: str | None) -> bool:
    """Return True if a config value is present and not a template placeholder."""
    return bool(value and str(value).strip() and not is_placeholder(value))


def _is_streaming_platform_expected(platform) -> bool:
    """Return True if a streaming platform is explicitly enabled or implicitly configured.

    Evaluated purely from configuration and secrets before authenticate() runs,
    so an early auth failure never hides a configured platform.
    """
    enable_raw = get_config(platform.name, 'enable')
    if enable_raw is not None:
        return get_bool_config(platform.name, 'enable', default=False)
    # When *_ENABLE is unset, Twitch and YouTube still start when configured.
    if platform.name == 'Twitch':
        has_creds = (
            _has_secret_configured('Twitch', 'client_id')
            and _has_secret_configured('Twitch', 'client_secret')
        )
        has_usernames = any(_has_real_config_value(u) for u in get_usernames('Twitch'))
        return has_creds or has_usernames
    if platform.name == 'YouTube':
        has_api_key = _has_secret_configured('YouTube', 'api_key')
        has_channel_id = _has_real_config_value(get_config('YouTube', 'channel_id'))
        has_usernames = _has_real_config_value(
            get_config('YouTube', 'username')
        ) or any(_has_real_config_value(u) for u in get_usernames('YouTube'))
        return has_api_key or has_channel_id or has_usernames
    return False


def _is_social_platform_expected(platform) -> bool:
    """Return True if a social platform is explicitly enabled for posting."""
    return get_bool_config(platform.name, 'enable_posting', default=False)


def _poll_stream_status(platform, status: StreamStatus) -> bool:
    """Poll one stream and update status unless the platform reported a check error."""
    is_live, stream_data = platform.is_live(status.username)
    if getattr(platform, 'last_check_failed', False):
        logger.warning(
            "⚠ Skipping status update for %s/%s due to check error; preserving state (%s)",
            status.platform_name,
            status.username,
            status.state.value,
        )
        return False
    return status.update(is_live, stream_data)


def _reconcile_late_social_posts(
    last_live_post_ids: dict[str, str],
    stream_statuses: dict[str, StreamStatus],
) -> dict[str, str]:
    """Drain any post-timeout live publish IDs into daemon state."""
    reconciled = reconcile_late_results(last_live_post_ids, stream_statuses)
    if reconciled:
        logger.info(
            "✓ Reconciled late social post IDs for: %s",
            ", ".join(sorted(reconciled)),
        )
    return reconciled


# ===========================================
# MAIN APPLICATION
# ===========================================

def main(stop_event: threading.Event | None = None):
    """Main application loop with improved state tracking and per-platform posting.
    
    Translation: An infinite loop that checks every few minutes if someone is playing games.
    Because apparently we need software to do what teenagers have been doing manually
    since 2011 on Twitter: "streaming rn!"
    
    We wrote 3,000 lines of Python for this shit.
    """
    
    stop_event = stop_event if stop_event is not None else threading.Event()
    received_signals: list[str] = []
    previous_handlers: dict[int, object] = {}
    health_server: object | None = None

    try:
        previous_handlers = register_signal_handlers(stop_event, received_signals)

        logger.info("="*60)
        logger.info("🚀 Stream Daemon Starting...")
        logger.info("="*60)

        if stop_event.is_set():
            _log_clean_shutdown(received_signals)
            sys.exit(0)

        # Refuse to start if an enabled feature has an empty or placeholder secret.
        enforce_required_secrets()

        if stop_event.is_set():
            _log_clean_shutdown(received_signals)
            sys.exit(0)

        # Initialize streaming platforms
        streaming_platforms = [
            TwitchPlatform(),
            YouTubePlatform(),
            KickPlatform()
        ]

        enabled_streaming = []
        failed_streaming = []
        for platform in streaming_platforms:
            if stop_event.is_set():
                break
            expected = _is_streaming_platform_expected(platform)
            if platform.authenticate():
                enabled_streaming.append(platform)
            elif expected:
                failed_streaming.append(platform.name)

        if stop_event.is_set():
            _log_clean_shutdown(received_signals)
            sys.exit(0)

        if failed_streaming:
            logger.error(
                "✗ Enabled streaming platform(s) failed authentication at startup: %s",
                ", ".join(failed_streaming),
            )
            logger.error("   Refusing to start in degraded state; fix connectivity or credentials.")
            sys.exit(1)

        if not enabled_streaming:
            logger.error("✗ No streaming platforms configured!")
            logger.error("   Enable at least one: Twitch, YouTube, or Kick")
            sys.exit(1)

        # Initialize social platforms
        social_platforms = [
            MastodonPlatform(),
            BlueskyPlatform(),
            DiscordPlatform(),
            MatrixPlatform()
        ]

        enabled_social = []
        failed_social = []
        for platform in social_platforms:
            if stop_event.is_set():
                break
            expected = _is_social_platform_expected(platform)
            if platform.authenticate():
                enabled_social.append(platform)
            elif expected:
                failed_social.append(platform.name)

        if stop_event.is_set():
            _log_clean_shutdown(received_signals)
            sys.exit(0)

        if failed_social:
            logger.error(
                "✗ Enabled social platform(s) failed authentication at startup: %s",
                ", ".join(failed_social),
            )
            logger.error("   Refusing to start in degraded state; fix connectivity or credentials.")
            sys.exit(1)

        if not enabled_social:
            logger.error("✗ No social platforms configured!")
            logger.error("   Enable at least one: Mastodon, Bluesky, Discord, or Matrix")
            sys.exit(1)

        # Initialize AI message generator (optional)
        ai_generator = AIMessageGenerator()
        ai_generator.authenticate()  # Will log if enabled/disabled

        if stop_event.is_set():
            _log_clean_shutdown(received_signals)
            sys.exit(0)

        # Health endpoint (optional): /healthz and /status on 127.0.0.1, served by
        # hypeman-social's observability module. A downed LLM reports degraded,
        # not unhealthy - announcements still go out from the message files.
        health = HealthState('stream-daemon')
        for platform in enabled_social:
            health.set_component(platform.name, True)
        for platform in enabled_streaming:
            health.set_component(platform.name, True)
        health.set_component('loop', True)
        health.register('llm', ai_generator.status)
        health_port = int(os.getenv('HEALTH_PORT', '0') or 0)
        health_server = start_health_server(health, health_port) if health_port else None

        # Load messages from consolidated files with platform sections
        messages_file = get_config('Messages', 'messages_file', default='messages.txt')
        end_messages_file = get_config('Messages', 'end_messages_file', default='end_messages.txt')

        # Load new threading mode configurations
        live_threading_mode = get_config('Messages', 'live_threading_mode', default='separate').lower()
        end_threading_mode = get_config('Messages', 'end_threading_mode', default='thread').lower()

        # Backwards compatibility with old config
        post_end_stream_message = get_bool_config('Messages', 'post_end_stream_message', default=True)
        if not post_end_stream_message:
            end_threading_mode = 'disabled'

        # Validate threading modes
        valid_live_modes = ['separate', 'thread', 'combined']
        valid_end_modes = ['disabled', 'separate', 'thread', 'combined', 'single_when_all_end']

        if live_threading_mode not in valid_live_modes:
            logger.warning(f"⚠ Invalid LIVE_THREADING_MODE '{live_threading_mode}', using 'separate'")
            live_threading_mode = 'separate'

        if end_threading_mode not in valid_end_modes:
            logger.warning(f"⚠ Invalid END_THREADING_MODE '{end_threading_mode}', using 'thread'")
            end_threading_mode = 'thread'

        logger.info(f"📋 Live posting mode: {live_threading_mode}")
        logger.info(f"📋 End posting mode: {end_threading_mode}")

        use_platform_specific = get_bool_config('Messages', 'use_platform_specific_messages', default=True)

        # Parse message files
        logger.info(f"📝 Loading messages from {messages_file} and {end_messages_file}")
        live_sections = parse_sectioned_message_file(messages_file)
        end_sections = parse_sectioned_message_file(end_messages_file)

        if stop_event.is_set():
            _log_clean_shutdown(received_signals)
            sys.exit(0)

        if not live_sections:
            logger.error(f"✗ Failed to load messages from {messages_file}")
            sys.exit(1)

        # Check if we have DEFAULT section
        has_default = 'DEFAULT' in live_sections
        has_end_default = 'DEFAULT' in end_sections

        # Build messages dict for each platform
        messages = {}  # platform_name -> list of messages
        end_messages = {}  # platform_name -> list of end messages

        for platform in enabled_streaming:
            platform_name = platform.name.upper()

            # Live messages
            if use_platform_specific and platform_name in live_sections:
                messages[platform.name] = live_sections[platform_name]
                logger.info(f"  • Loaded {len(messages[platform.name])} platform-specific live messages for {platform.name}")
            elif has_default:
                messages[platform.name] = live_sections['DEFAULT']
                logger.info(f"  • Using {len(messages[platform.name])} DEFAULT live messages for {platform.name}")
            else:
                logger.error(f"✗ No messages found for {platform.name} (no platform section and no DEFAULT)")
                sys.exit(1)

            # End messages (optional)
            if use_platform_specific and platform_name in end_sections:
                end_messages[platform.name] = end_sections[platform_name]
                logger.info(f"  • Loaded {len(end_messages[platform.name])} platform-specific end messages for {platform.name}")
            elif has_end_default:
                end_messages[platform.name] = end_sections['DEFAULT']
                logger.info(f"  • Using {len(end_messages[platform.name])} DEFAULT end messages for {platform.name}")
            else:
                end_messages[platform.name] = []
                logger.debug(f"  • No end messages for {platform.name} (optional)")

        # Get usernames for each platform and create StreamStatus trackers
        # Key format: "PlatformName/username" for unique identification
        stream_statuses: dict[str, StreamStatus] = {}
        for platform in enabled_streaming:
            usernames = get_usernames(platform.name)
            if usernames:
                for username in usernames:
                    # Create unique key for each stream
                    status_key = f"{platform.name}/{username}"
                    status = StreamStatus(
                        platform_name=platform.name,
                        username=username
                    )
                    stream_statuses[status_key] = status
                    logger.info(f"  • Monitoring {platform.name}/{username}")
            else:
                logger.warning(f"⚠ No username(s) configured for {platform.name}, skipping")

        if stop_event.is_set():
            _log_clean_shutdown(received_signals)
            sys.exit(0)

        if not stream_statuses:
            logger.error("✗ No usernames configured for any streaming platforms!")
            sys.exit(1)

        # Settings
        post_interval = get_int_config('Settings', 'post_interval', default=1)
        check_interval = get_int_config('Settings', 'check_interval', default=5)
        max_consecutive_errors = max(
            1,
            get_int_config(
                'Settings',
                'max_consecutive_errors',
                default=DEFAULT_MAX_CONSECUTIVE_ERRORS,
            ),
        )
        max_backoff = max(
            1,
            get_int_config(
                'Settings',
                'max_backoff',
                default=DEFAULT_MAX_BACKOFF_SECONDS,
            ),
        )
        base_sleep = max(1, check_interval * 60)

        # Track platforms that went live in this session (for single_when_all_end mode)
        platforms_that_went_live = set()
        last_live_post_ids = {}  # For combined/thread modes: social_platform -> last_post_id
        consecutive_loop_errors = 0
        stream_consecutive_errors: dict[str, int] = dict.fromkeys(stream_statuses, 0)

        if stop_event.is_set():
            _log_clean_shutdown(received_signals)
            sys.exit(0)

        logger.info("="*60)
        logger.info(f"📺 Monitoring: {', '.join([f'{s.platform_name}/{s.username}' for s in stream_statuses.values()])}")
        logger.info(f"📱 Posting to: {', '.join([p.name for p in enabled_social])}")
        logger.info(f"⏰ Check: {check_interval}min (offline) / {post_interval}min (live)")
        logger.info("="*60)

        # Main loop with improved state tracking
        while not stop_event.is_set():
            try:
                logger.info("🔍 Checking streams...")
                health.record_event('last_check')
                _reconcile_late_social_posts(last_live_post_ids, stream_statuses)

                # Collect platforms that just went live or offline in this check cycle
                platforms_went_live = []
                platforms_went_offline = []

                # Check all streaming platforms (iterate over each stream status)
                checked_streams = 0
                failed_streams = 0
                for status_key, status in stream_statuses.items():
                    if stop_event.is_set():
                        break
                    # Find the corresponding platform client
                    platform = next((p for p in enabled_streaming if p.name == status.platform_name), None)
                    if not platform:
                        continue

                    checked_streams += 1
                    try:
                        # Poll stream and update status (skip update when check failed)
                        state_changed = _poll_stream_status(platform, status)
                        if getattr(platform, 'last_check_failed', False):
                            failed_streams += 1
                            stream_consecutive_errors[status_key] = (
                                stream_consecutive_errors.get(status_key, 0) + 1
                            )
                            err_count = stream_consecutive_errors[status_key]
                            health.record_event(
                                'last_platform_error',
                                {
                                    'platform': status.platform_name,
                                    'error': 'PlatformCheckFailed',
                                },
                            )
                            if err_count >= max_consecutive_errors:
                                health.set_component(
                                    platform.name,
                                    False,
                                    detail=f"{err_count} consecutive check errors",
                                )
                            continue

                        stream_consecutive_errors[status_key] = 0
                        platform_still_unhealthy = any(
                            err_count >= max_consecutive_errors
                            for key, err_count in stream_consecutive_errors.items()
                            if stream_statuses[key].platform_name == platform.name
                        )
                        if not platform_still_unhealthy:
                            health.set_component(platform.name, True)

                        if state_changed:
                            if status.state == StreamState.LIVE:
                                platforms_went_live.append(status)
                                platforms_that_went_live.add(f"{status.platform_name}/{status.username}")
                            elif status.state == StreamState.OFFLINE:
                                platforms_went_offline.append(status)
                        else:
                            # No state change - just log current status
                            if status.state == StreamState.LIVE:
                                logger.debug(f"  {status.platform_name}/{status.username}: Still live ({status.consecutive_live_checks} checks)")

                                # Update Discord embeds with fresh stream data (viewer count, thumbnail)
                                for social in enabled_social:
                                    if stop_event.is_set():
                                        break
                                    if isinstance(social, DiscordPlatform) and status.stream_data:
                                        try:
                                            if social.update_stream(
                                                status.platform_name,
                                                status.stream_data,
                                                status.url,
                                            ):
                                                logger.info(
                                                    f"  ✓ Updated Discord embed for {status.platform_name}/{status.username} "
                                                    f"(viewers: {status.stream_data.get('viewer_count', 'N/A')})"
                                                )
                                        except Exception as discord_exc:  # noqa: BLE001  # isolate Discord embed update failures
                                            logger.error(
                                                "✗ Error updating Discord embed for %s/%s: %s",
                                                status.platform_name,
                                                status.username,
                                                type(discord_exc).__name__,
                                            )
                            else:
                                logger.debug(f"  {status.platform_name}/{status.username}: Still offline ({status.consecutive_offline_checks} checks)")
                    except Exception as exc:  # noqa: BLE001  # isolate per-platform check failures
                        failed_streams += 1
                        stream_consecutive_errors[status_key] = (
                            stream_consecutive_errors.get(status_key, 0) + 1
                        )
                        err_count = stream_consecutive_errors[status_key]
                        logger.error(
                            "✗ Error checking %s/%s: %s",
                            status.platform_name,
                            status.username,
                            type(exc).__name__,
                        )
                        health.record_event(
                            'last_platform_error',
                            {
                                'platform': status.platform_name,
                                'error': type(exc).__name__,
                            },
                        )
                        if err_count >= max_consecutive_errors:
                            health.set_component(
                                platform.name,
                                False,
                                detail=f"{err_count} consecutive check errors",
                            )

                if (
                    not stop_event.is_set()
                    and checked_streams > 0
                    and failed_streams == checked_streams
                ):
                    raise _AllPlatformChecksFailedError(
                        f"all {checked_streams} stream check(s) failed in poll cycle"
                    )

                # ================================================================
                # HANDLE PLATFORMS THAT WENT LIVE
                # ================================================================
                if platforms_went_live and not stop_event.is_set():
                    if live_threading_mode == 'combined':
                        # COMBINED MODE: Single post listing all platforms
                        platform_names = ', '.join([s.platform_name for s in platforms_went_live])
                        titles = ' | '.join([f"{s.platform_name}: {s.title}" for s in platforms_went_live])

                        # Use first platform's info for URL generation
                        first_platform = platforms_went_live[0]
                        platform_messages = messages.get(first_platform.platform_name, [])

                        logger.info(f"📢 Posting combined 'LIVE' announcement for {platform_names}")

                        # Post to all platforms asynchronously
                        post_results = post_to_social_async(
                            enabled_social=enabled_social,
                            ai_generator=ai_generator,
                            is_stream_start=True,
                            platform_name=platform_names,
                            username=first_platform.username,
                            title=titles,
                            url=first_platform.url or '',
                            fallback_messages=platform_messages,
                            stream_data=first_platform.stream_data,
                            reply_to_ids=None
                        )

                        # Process results
                        posted_count = 0
                        for social_name, post_id in post_results.items():
                            if post_id:
                                posted_count += 1
                                last_live_post_ids[social_name] = post_id
                                # Save post ID to each platform status for potential end threading
                                for status in platforms_went_live:
                                    status.last_post_ids[social_name] = post_id

                        if posted_count > 0:
                            logger.info(f"✓ Posted to {posted_count}/{len(enabled_social)} platform(s)")
                        else:
                            logger.warning("⚠ Failed to post to any platforms")

                    else:
                        # SEPARATE or THREAD MODE: Post for each platform
                        for idx, status in enumerate(platforms_went_live):
                            if stop_event.is_set():
                                break
                            platform_messages = messages.get(status.platform_name, [])
                            if not platform_messages:
                                logger.error(f"✗ No messages configured for {status.platform_name}")
                                continue

                            logger.info(f"📢 Posting 'LIVE' announcement for {status.platform_name}/{status.username}")

                            # Determine reply_to_ids for threading
                            reply_to_ids = None
                            if live_threading_mode == 'thread' and idx > 0:
                                # Thread to previous posts
                                reply_to_ids = last_live_post_ids.copy()

                            # Add delay between streaming platforms to prevent API burst
                            # Each platform posts to 4 social platforms in parallel
                            # 3-5 second delay keeps us under Gemini's burst limit
                            if idx > 0 and stop_event.wait(timeout=4):
                                break

                            # Post to all platforms asynchronously
                            post_results = post_to_social_async(
                                enabled_social=enabled_social,
                                ai_generator=ai_generator,
                                is_stream_start=True,
                                platform_name=status.platform_name,
                                username=status.username,
                                title=status.title,
                                url=status.url or '',
                                fallback_messages=platform_messages,
                                stream_data=status.stream_data,
                                reply_to_ids=reply_to_ids
                            )

                            # Process results
                            posted_count = 0
                            for social_name, post_id in post_results.items():
                                if post_id:
                                    posted_count += 1
                                    last_live_post_ids[social_name] = post_id
                                    status.last_post_ids[social_name] = post_id

                            if posted_count > 0:
                                logger.info(f"✓ Posted to {posted_count}/{len(enabled_social)} platform(s)")
                            else:
                                logger.warning("⚠ Failed to post to any platforms")

                # ================================================================
                # HANDLE PLATFORMS THAT WENT OFFLINE
                # ================================================================
                _reconcile_late_social_posts(last_live_post_ids, stream_statuses)
                if platforms_went_offline and end_threading_mode != 'disabled' and not stop_event.is_set():

                    if end_threading_mode == 'single_when_all_end':
                        # Check if ALL streams that went live are now offline
                        all_ended = all(
                            stream_statuses[status_key].state == StreamState.OFFLINE
                            for status_key in platforms_that_went_live
                        )

                        if all_ended and platforms_that_went_live:
                            # Post single "all streams ended" message
                            platform_names = ', '.join(sorted(platforms_that_went_live))

                            # Use first stream's end messages as template
                            first_status_key = next(iter(platforms_that_went_live))
                            first_status = stream_statuses[first_status_key]
                            platform_end_messages = end_messages.get(first_status.platform_name, [])

                            if platform_end_messages:
                                logger.info(f"📢 Posting final 'ALL STREAMS ENDED' announcement for {platform_names}")

                                # Handle Discord separately (update embeds)
                                discord_count = 0
                                for social in enabled_social:
                                    if stop_event.is_set():
                                        break
                                    if isinstance(social, DiscordPlatform):
                                        for status_key in platforms_that_went_live:
                                            if stop_event.is_set():
                                                break
                                            status = stream_statuses[status_key]
                                            if social.end_stream(status.platform_name, status.stream_data or {}, status.url):
                                                discord_count += 1
                                                logger.debug(f"  ✓ Updated Discord embed for {status.platform_name}/{status.username}")

                                # Post to non-Discord platforms asynchronously
                                non_discord_social = [s for s in enabled_social if not isinstance(s, DiscordPlatform)]
                                if non_discord_social and not stop_event.is_set():
                                    post_results = post_to_social_async(
                                        enabled_social=non_discord_social,
                                        ai_generator=ai_generator,
                                        is_stream_start=False,
                                        platform_name=platform_names,
                                        username=first_status.username,
                                        title=first_status.last_title or first_status.title or 'Stream',
                                        url='',
                                        fallback_messages=platform_end_messages,
                                        stream_data=None,
                                        reply_to_ids=last_live_post_ids.copy()
                                    )

                                    posted_count = discord_count + sum(1 for pid in post_results.values() if pid)
                                else:
                                    posted_count = discord_count

                                if posted_count > 0:
                                    logger.info(f"✓ Posted end message to {posted_count}/{len(enabled_social)} platform(s)")

                                # Clear tracking since all streams ended
                                if not stop_event.is_set():
                                    platforms_that_went_live.clear()
                                    last_live_post_ids.clear()
                        else:
                            logger.debug("  Waiting for all streams to end (mode: single_when_all_end)")

                    elif end_threading_mode == 'combined':
                        # COMBINED MODE: Single post for all platforms that ended
                        platform_names = ', '.join([s.platform_name for s in platforms_went_offline])

                        # Use first platform's end messages
                        first_status = platforms_went_offline[0]
                        platform_end_messages = end_messages.get(first_status.platform_name, [])

                        if platform_end_messages:
                            logger.info(f"📢 Posting combined 'OFFLINE' announcement for {platform_names}")

                            # Handle Discord separately (update embeds)
                            discord_count = 0
                            for social in enabled_social:
                                if stop_event.is_set():
                                    break
                                if isinstance(social, DiscordPlatform):
                                    for status in platforms_went_offline:
                                        if stop_event.is_set():
                                            break
                                        if social.end_stream(status.platform_name, status.stream_data or {}, status.url):
                                            discord_count += 1
                                            logger.debug(f"  ✓ Updated Discord embed for {status.platform_name}/{status.username}")

                            # Post to non-Discord platforms asynchronously
                            non_discord_social = [s for s in enabled_social if not isinstance(s, DiscordPlatform)]
                            if non_discord_social and not stop_event.is_set():
                                post_results = post_to_social_async(
                                    enabled_social=non_discord_social,
                                    ai_generator=ai_generator,
                                    is_stream_start=False,
                                    platform_name=platform_names,
                                    username=first_status.username,
                                    title=first_status.last_title or first_status.title or 'Stream',
                                    url='',
                                    fallback_messages=platform_end_messages,
                                    stream_data=None,
                                    reply_to_ids=last_live_post_ids.copy()
                                )

                                posted_count = discord_count + sum(1 for pid in post_results.values() if pid)
                            else:
                                posted_count = discord_count

                            if posted_count > 0:
                                logger.info(f"✓ Posted end message to {posted_count}/{len(enabled_social)} platform(s)")

                    else:
                        # SEPARATE or THREAD MODE: Post for each platform
                        for idx, status in enumerate(platforms_went_offline):
                            if stop_event.is_set():
                                break
                            platform_end_messages = end_messages.get(status.platform_name, [])
                            if not platform_end_messages:
                                logger.debug(f"  No end messages for {status.platform_name}")
                                continue

                            logger.info(f"📢 Posting 'OFFLINE' announcement for {status.platform_name}/{status.username}")

                            # Add delay between streaming platforms to prevent API burst
                            if idx > 0 and stop_event.wait(timeout=4):
                                break

                            # Handle Discord separately (update embed)
                            discord_count = 0
                            for social in enabled_social:
                                if stop_event.is_set():
                                    break
                                if isinstance(social, DiscordPlatform) and social.end_stream(status.platform_name, status.stream_data or {}, status.url):
                                    discord_count += 1
                                    logger.debug("  ✓ Updated Discord embed to show stream ended")

                            # Determine reply_to_ids for threading
                            reply_to_ids = None
                            if end_threading_mode == 'thread':
                                # Thread to this platform's live announcement
                                reply_to_ids = status.last_post_ids.copy()

                            # Post to non-Discord platforms asynchronously
                            non_discord_social = [s for s in enabled_social if not isinstance(s, DiscordPlatform)]
                            if non_discord_social and not stop_event.is_set():
                                post_results = post_to_social_async(
                                    enabled_social=non_discord_social,
                                    ai_generator=ai_generator,
                                    is_stream_start=False,
                                    platform_name=status.platform_name,
                                    username=status.username,
                                    title=status.last_title or status.title or 'Stream',
                                    url='',
                                    fallback_messages=platform_end_messages,
                                    stream_data=None,
                                    reply_to_ids=reply_to_ids
                                )

                                posted_count = discord_count + sum(1 for pid in post_results.values() if pid)
                            else:
                                posted_count = discord_count

                            if posted_count > 0:
                                logger.info(f"✓ Posted end message to {posted_count}/{len(enabled_social)} platform(s)")

                # Poll iteration completed cleanly
                consecutive_loop_errors = 0
                health.set_component('loop', True)

                if stop_event.is_set():
                    break

                # Determine sleep time based on any active streams
                any_live = any(s.state == StreamState.LIVE for s in stream_statuses.values())
                if any_live:
                    sleep_time = post_interval * 60  # POST_INTERVAL is now in minutes, not hours
                    live_streams = [f"{s.platform_name}/{s.username}" for s in stream_statuses.values() if s.state == StreamState.LIVE]
                    logger.info(f"⏰ Streams active ({', '.join(live_streams)}), checking again in {post_interval} minute(s)")
                else:
                    sleep_time = check_interval * 60
                    logger.info(f"⏰ No streams live, checking again in {check_interval} minute(s)")

                stop_event.wait(timeout=sleep_time)

            except KeyboardInterrupt:
                logger.info("\n👋 Stream Daemon stopped by user")
                stop_event.set()
                break
            except Exception as exc:  # noqa: BLE001  # keep the daemon alive until error threshold
                consecutive_loop_errors += 1
                err_name = type(exc).__name__
                health.record_event('last_error', err_name)
                logger.error(
                    "💥 Unexpected error in main loop (%d/%d): %s",
                    consecutive_loop_errors,
                    max_consecutive_errors,
                    err_name,
                )
                if consecutive_loop_errors >= max_consecutive_errors:
                    health.set_component(
                        'loop',
                        False,
                        detail=f"consecutive errors: {consecutive_loop_errors}/{max_consecutive_errors}",
                    )
                    logger.error(
                        "✗ Reached max consecutive loop errors (%d); marking unhealthy and exiting.",
                        max_consecutive_errors,
                    )
                    sys.exit(1)

                backoff_seconds = calculate_backoff_seconds(
                    consecutive_loop_errors,
                    base_sleep=base_sleep,
                    max_backoff=max_backoff,
                )
                logger.info("Retrying in %d second(s)...", backoff_seconds)
                stop_event.wait(timeout=backoff_seconds)

        _log_clean_shutdown(received_signals)
        sys.exit(0)
    finally:
        _stop_health_server(health_server)
        _restore_signal_handlers(previous_handlers)


if __name__ == "__main__":
    main()
