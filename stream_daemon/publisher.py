"""Social media publishing utilities for stream announcements.

The part where we spray your "I'm playing video games!" message across 4 different
platforms simultaneously, because apparently one wasn't enough. Gotta saturate that market.
"""

import logging
import math
from concurrent.futures import ThreadPoolExecutor, as_completed

from stream_daemon.ai import AIMessageGenerator
from stream_daemon.messaging import get_message_for_stream
from stream_daemon.utils.net import get_post_timeout

logger = logging.getLogger(__name__)


def post_to_social_async(enabled_social: list,
                         ai_generator: AIMessageGenerator,
                         is_stream_start: bool,
                         platform_name: str,
                         username: str,
                         title: str,
                         url: str,
                         fallback_messages: list[str],
                         stream_data: dict | None = None,
                         reply_to_ids: dict[str, str] | None = None,
                         timeout: float | None = None) -> dict[str, str | None]:
    """
    Post to all social platforms asynchronously using ThreadPoolExecutor.
    
    We use threads here because when you absolutely, positively need to tell
    4 different social networks AT THE SAME TIME that someone started playing Fortnite.
    Can't risk a 200ms delay. That's 200ms someone might miss the stream start. The horror.
    
    Args:
        enabled_social: List of enabled social platform instances
        ai_generator: AI message generator
        is_stream_start: True for stream start, False for end
        platform_name: Streaming platform name
        username: Streamer username
        title: Stream title
        url: Stream URL
        fallback_messages: Fallback messages if AI fails
        stream_data: Optional stream metadata for embeds
        reply_to_ids: Optional dict of {social_name: post_id} for threading
        timeout: Optional override in seconds for waiting on all social posts
                 (defaults to SETTINGS_POST_TIMEOUT, 60.0s)
        
    Returns:
        Dict mapping social platform names to post IDs (or None if failed/timed out)
    """
    if not enabled_social:
        return {}

    if timeout is None or not math.isfinite(timeout) or timeout <= 0:
        effective_timeout = get_post_timeout()
    else:
        effective_timeout = float(timeout)
    def post_to_single_platform(social):
        """Helper function to post to a single platform."""
        try:
            # Generate message with AI or fallback
            message = get_message_for_stream(
                ai_generator=ai_generator,
                is_stream_start=is_stream_start,
                platform_name=platform_name,
                username=username,
                title=title,
                url=url,
                social_platform_name=social.name.lower(),
                fallback_messages=fallback_messages
            )
            
            # Get reply_to_id if threading
            reply_to_id = None
            if reply_to_ids:
                reply_to_id = reply_to_ids.get(social.name)
            
            # Post to platform
            post_id = social.post(
                message,
                reply_to_id=reply_to_id,
                platform_name=platform_name,
                stream_data=stream_data
            )
            
            if post_id:
                logger.debug(f"  ✓ Posted to {social.name} (ID: {post_id})")
            else:
                logger.debug(f"  ✗ Failed to post to {social.name}")
                
            return (social.name, post_id)
        except Exception as e:  # noqa: BLE001  # one platform failing must not block the others; error is logged
            logger.error(f"✗ Error posting to {social.name}: {e}")
            return (social.name, None)
    
    # Post to all platforms in parallel with a hard upper bound so a stuck
    # worker thread cannot freeze the main polling loop indefinitely.
    results: dict[str, str | None] = {}
    executor = ThreadPoolExecutor(
        max_workers=len(enabled_social),
        thread_name_prefix="social-post",
    )
    timed_out = False
    future_to_name = {
        executor.submit(post_to_single_platform, social): social.name
        for social in enabled_social
    }
    try:
        for future in as_completed(future_to_name, timeout=effective_timeout):
            social_name = future_to_name[future]
            try:
                completed_name, post_id = future.result()
                results[completed_name] = post_id
            except Exception as e:  # noqa: BLE001  # one platform failing must not block the others
                logger.error("✗ Unexpected future error posting to %s (%s)", social_name, type(e).__name__)
                results[social_name] = None
    except TimeoutError:
        timed_out = True
        pending = [name for fut, name in future_to_name.items() if not fut.done()]
        for fut, name in future_to_name.items():
            if fut.done() and name not in results:
                try:
                    completed_name, post_id = fut.result()
                    results[completed_name] = post_id
                except Exception as e:  # noqa: BLE001  # keep returning completed results
                    logger.error("✗ Unexpected future error posting to %s (%s)", name, type(e).__name__)
                    results[name] = None
        for name in pending:
            results.setdefault(name, None)
        logger.error(
            "⚠ Social publishing timed out after %.1fs; timed-out platforms: %s",
            effective_timeout,
            ", ".join(sorted(pending)) if pending else "unknown",
        )
    finally:
        executor.shutdown(wait=not timed_out, cancel_futures=True)

    return results
