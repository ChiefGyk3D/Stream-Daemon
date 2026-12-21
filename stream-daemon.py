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
import sys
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
from stream_daemon.publisher import post_to_social_async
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


# ===========================================
# MAIN APPLICATION
# ===========================================

def main():
    """Main application loop with improved state tracking and per-platform posting.
    
    Translation: An infinite loop that checks every few minutes if someone is playing games.
    Because apparently we need software to do what teenagers have been doing manually
    since 2011 on Twitter: "streaming rn!"
    
    We wrote 3,000 lines of Python for this shit.
    """
    
    logger.info("="*60)
    logger.info("🚀 Stream Daemon Starting...")
    logger.info("="*60)
    
    # Refuse to start if an enabled feature has an empty or placeholder secret.
    enforce_required_secrets()

    # Initialize streaming platforms
    streaming_platforms = [
        TwitchPlatform(),
        YouTubePlatform(),
        KickPlatform()
    ]
    
    enabled_streaming = []
    failed_streaming = []
    for platform in streaming_platforms:
        expected = _is_streaming_platform_expected(platform)
        if platform.authenticate():
            enabled_streaming.append(platform)
        elif expected:
            failed_streaming.append(platform.name)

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
        expected = _is_social_platform_expected(platform)
        if platform.authenticate():
            enabled_social.append(platform)
        elif expected:
            failed_social.append(platform.name)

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

    # Health endpoint (optional): /healthz and /status on 127.0.0.1, served by
    # hypeman-social's observability module. A downed LLM reports degraded,
    # not unhealthy — announcements still go out from the message files.
    health = HealthState('stream-daemon')
    for platform in enabled_social:
        health.set_component(platform.name, True)
    for platform in enabled_streaming:
        health.set_component(platform.name, True)
    health.register('llm', ai_generator.status)
    health_port = int(os.getenv('HEALTH_PORT', '0') or 0)
    if health_port:
        start_health_server(health, health_port)
    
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
    
    if not stream_statuses:
        logger.error("✗ No usernames configured for any streaming platforms!")
        sys.exit(1)
    
    # Settings
    post_interval = get_int_config('Settings', 'post_interval', default=1)
    check_interval = get_int_config('Settings', 'check_interval', default=5)
    
    # Track platforms that went live in this session (for single_when_all_end mode)
    platforms_that_went_live = set()
    last_live_post_ids = {}  # For combined/thread modes: social_platform -> last_post_id
    
    logger.info("="*60)
    logger.info(f"📺 Monitoring: {', '.join([f'{s.platform_name}/{s.username}' for s in stream_statuses.values()])}")
    logger.info(f"📱 Posting to: {', '.join([p.name for p in enabled_social])}")
    logger.info(f"⏰ Check: {check_interval}min (offline) / {post_interval}min (live)")
    logger.info("="*60)
    
    # Main loop with improved state tracking
    while True:
        try:
            logger.info("🔍 Checking streams...")
            health.record_event('last_check')
            
            # Collect platforms that just went live or offline in this check cycle
            platforms_went_live = []
            platforms_went_offline = []
            
            # Check all streaming platforms (iterate over each stream status)
            for status_key, status in stream_statuses.items():
                # Find the corresponding platform client
                platform = next((p for p in enabled_streaming if p.name == status.platform_name), None)
                if not platform:
                    continue
                
                # Poll stream and update status (skip update when check failed)
                state_changed = _poll_stream_status(platform, status)
                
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
                            if isinstance(social, DiscordPlatform) and status.stream_data and social.update_stream(status.platform_name, status.stream_data, status.url):
                                logger.info(f"  ✓ Updated Discord embed for {status.platform_name}/{status.username} (viewers: {status.stream_data.get('viewer_count', 'N/A')})")
                    else:
                        logger.debug(f"  {status.platform_name}/{status.username}: Still offline ({status.consecutive_offline_checks} checks)")
            
            # ================================================================
            # HANDLE PLATFORMS THAT WENT LIVE
            # ================================================================
            if platforms_went_live:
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
                        if idx > 0:
                            time.sleep(4)  # Wait 4 seconds between each streaming platform
                        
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
            if platforms_went_offline and end_threading_mode != 'disabled':
                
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
                                if isinstance(social, DiscordPlatform):
                                    for status_key in platforms_that_went_live:
                                        status = stream_statuses[status_key]
                                        if social.end_stream(status.platform_name, status.stream_data or {}, status.url):
                                            discord_count += 1
                                            logger.debug(f"  ✓ Updated Discord embed for {status.platform_name}/{status.username}")
                            
                            # Post to non-Discord platforms asynchronously
                            non_discord_social = [s for s in enabled_social if not isinstance(s, DiscordPlatform)]
                            if non_discord_social:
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
                            if isinstance(social, DiscordPlatform):
                                for status in platforms_went_offline:
                                    if social.end_stream(status.platform_name, status.stream_data or {}, status.url):
                                        discord_count += 1
                                        logger.debug(f"  ✓ Updated Discord embed for {status.platform_name}/{status.username}")
                        
                        # Post to non-Discord platforms asynchronously
                        non_discord_social = [s for s in enabled_social if not isinstance(s, DiscordPlatform)]
                        if non_discord_social:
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
                        platform_end_messages = end_messages.get(status.platform_name, [])
                        if not platform_end_messages:
                            logger.debug(f"  No end messages for {status.platform_name}")
                            continue
                        
                        logger.info(f"📢 Posting 'OFFLINE' announcement for {status.platform_name}/{status.username}")
                        
                        # Add delay between streaming platforms to prevent API burst
                        if idx > 0:
                            time.sleep(4)  # Wait 4 seconds between each streaming platform
                        
                        # Handle Discord separately (update embed)
                        discord_count = 0
                        for social in enabled_social:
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
                        if non_discord_social:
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
            
            # Determine sleep time based on any active streams
            any_live = any(s.state == StreamState.LIVE for s in stream_statuses.values())
            if any_live:
                sleep_time = post_interval * 60  # POST_INTERVAL is now in minutes, not hours
                live_streams = [f"{s.platform_name}/{s.username}" for s in stream_statuses.values() if s.state == StreamState.LIVE]
                logger.info(f"⏰ Streams active ({', '.join(live_streams)}), checking again in {post_interval} minute(s)")
            else:
                sleep_time = check_interval * 60
                logger.info(f"⏰ No streams live, checking again in {check_interval} minute(s)")
            
            time.sleep(sleep_time)
            
        except KeyboardInterrupt:
            logger.info("\n👋 Stream Daemon stopped by user")
            sys.exit(0)
        except Exception as e:  # noqa: BLE001  # keep the daemon alive; error is logged
            logger.error(f"💥 Unexpected error: {e}")
            import traceback
            logger.error(traceback.format_exc())
            logger.info(f"Retrying in {check_interval} minute(s)...")
            time.sleep(check_interval * 60)


if __name__ == "__main__":
    main()
