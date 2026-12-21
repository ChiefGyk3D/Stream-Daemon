"""Social media publishing utilities for stream announcements.

The part where we spray your "I'm playing video games!" message across 4 different
platforms simultaneously, because apparently one wasn't enough. Gotta saturate that market.
"""

import logging
import math
import threading
from concurrent.futures import Future, ThreadPoolExecutor, as_completed

from stream_daemon.ai import AIMessageGenerator
from stream_daemon.messaging import get_message_for_stream
from stream_daemon.utils.net import get_post_timeout

logger = logging.getLogger(__name__)

_MAX_PUBLISH_WORKERS = 8
_STATE_LOCK = threading.Lock()
_SHARED_EXECUTOR: ThreadPoolExecutor | None = None
_IN_FLIGHT_PLATFORMS: dict[str, Future] = {}


def _get_executor_locked() -> ThreadPoolExecutor:
    """Return the shared bounded executor for social publishing (caller holds _STATE_LOCK)."""
    global _SHARED_EXECUTOR
    if _SHARED_EXECUTOR is None:
        _SHARED_EXECUTOR = ThreadPoolExecutor(
            max_workers=_MAX_PUBLISH_WORKERS,
            thread_name_prefix="social-post",
        )
    return _SHARED_EXECUTOR


def _reset_publisher_state(*, wait: bool = True) -> None:
    """Reset the shared publisher executor and in-flight slot tracking (for tests)."""
    global _SHARED_EXECUTOR
    with _STATE_LOCK:
        executor = _SHARED_EXECUTOR
        _SHARED_EXECUTOR = None
        _IN_FLIGHT_PLATFORMS.clear()
    if executor is not None:
        executor.shutdown(wait=wait, cancel_futures=True)


def post_to_social_async(
    enabled_social: list,
    ai_generator: AIMessageGenerator,
    is_stream_start: bool,
    platform_name: str,
    username: str,
    title: str,
    url: str,
    fallback_messages: list[str],
    stream_data: dict | None = None,
    reply_to_ids: dict[str, str] | None = None,
    timeout: float | None = None,
    late_results: dict[str, str] | None = None,
) -> dict[str, str | None]:
    """Post to all social platforms asynchronously using a shared bounded executor.

    At most one in-flight publish worker per social platform name is permitted at any
    time, preventing unbounded thread accumulation across repeated publish timeouts.
    If the publish deadline expires while a message is still being generated, the
    post call is aborted before hitting the remote social API. If an already in-flight
    post finishes after the deadline, its post ID is logged and recorded into
    ``late_results`` (when provided) for reconciliation.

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
        late_results: Optional mapping populated with ``{social_name: post_id}`` if an
                      already in-flight post completes after ``timeout``

    Returns:
        Dict mapping social platform names to post IDs (or None if failed/timed out/skipped)
    """
    if not enabled_social:
        return {}

    if timeout is None or not math.isfinite(timeout) or timeout <= 0:
        effective_timeout = get_post_timeout()
    else:
        effective_timeout = float(timeout)

    deadline_expired = threading.Event()
    results_lock = threading.Lock()
    recorded_on_time: set[str] = set()
    results: dict[str, str | None] = {}

    def post_to_single_platform(social):
        """Generate message and post to a single social platform."""
        try:
            if deadline_expired.is_set():
                logger.warning(
                    "⚠ Aborting %s post: publish deadline already expired",
                    social.name,
                )
                return (social.name, None)

            # Generate message with AI or fallback
            message = get_message_for_stream(
                ai_generator=ai_generator,
                is_stream_start=is_stream_start,
                platform_name=platform_name,
                username=username,
                title=title,
                url=url,
                social_platform_name=social.name.lower(),
                fallback_messages=fallback_messages,
            )

            # Abort before calling social.post() if message generation exceeded deadline
            if deadline_expired.is_set():
                logger.warning(
                    "⚠ Aborting %s post: publish deadline expired during message generation",
                    social.name,
                )
                return (social.name, None)

            # Get reply_to_id if threading
            reply_to_id = None
            if reply_to_ids:
                reply_to_id = reply_to_ids.get(social.name)

            # Post to platform
            post_id = social.post(
                message,
                reply_to_id=reply_to_id,
                platform_name=platform_name,
                stream_data=stream_data,
            )

            if post_id:
                logger.debug(f"  ✓ Posted to {social.name} (ID: {post_id})")
            else:
                logger.debug(f"  ✗ Failed to post to {social.name}")

            return (social.name, post_id)
        except Exception as e:  # noqa: BLE001  # one platform failing must not block the others; error is logged
            logger.error(f"✗ Error posting to {social.name}: {e}")
            return (social.name, None)

    def make_done_callback(social_name: str):
        def _on_done(done_fut: Future) -> None:
            with _STATE_LOCK:
                if _IN_FLIGHT_PLATFORMS.get(social_name) is done_fut:
                    _IN_FLIGHT_PLATFORMS.pop(social_name, None)

            if not deadline_expired.is_set() or done_fut.cancelled():
                return

            try:
                completed_name, post_id = done_fut.result()
            except Exception as exc:  # noqa: BLE001  # best-effort late reconciliation
                logger.error(
                    "✗ Late publish worker error for %s (%s)",
                    social_name,
                    type(exc).__name__,
                )
                return

            if not post_id:
                return

            with results_lock:
                if completed_name in recorded_on_time:
                    return
                if late_results is not None:
                    late_results[completed_name] = post_id

            logger.warning(
                "⚠ Late publish completed after timeout for %s (ID: %s)",
                completed_name,
                post_id,
            )

        return _on_done

    # Reserve at most one in-flight worker slot per platform under _STATE_LOCK.
    future_to_name: dict[Future, str] = {}
    with _STATE_LOCK:
        executor = _get_executor_locked()
        for social in enabled_social:
            name = social.name
            existing = _IN_FLIGHT_PLATFORMS.get(name)
            if existing is not None and not existing.done():
                logger.warning(
                    "⚠ Skipping %s publish: previous publish worker is still in flight",
                    name,
                )
                results[name] = None
                continue

            fut = executor.submit(post_to_single_platform, social)
            _IN_FLIGHT_PLATFORMS[name] = fut
            future_to_name[fut] = name

    # Register callbacks outside _STATE_LOCK to avoid lock re-entry on fast completion.
    for fut, name in future_to_name.items():
        fut.add_done_callback(make_done_callback(name))

    if not future_to_name:
        return results

    try:
        for future in as_completed(future_to_name, timeout=effective_timeout):
            social_name = future_to_name[future]
            try:
                completed_name, post_id = future.result()
            except Exception as e:  # noqa: BLE001  # one platform failing must not block the others
                logger.error(
                    "✗ Unexpected future error posting to %s (%s)",
                    social_name,
                    type(e).__name__,
                )
                completed_name, post_id = social_name, None
            with results_lock:
                results[completed_name] = post_id
                recorded_on_time.add(completed_name)
    except TimeoutError:
        deadline_expired.set()
        pending = []
        for fut, name in future_to_name.items():
            if fut.done():
                with results_lock:
                    already_recorded = name in recorded_on_time
                if not already_recorded:
                    try:
                        completed_name, post_id = fut.result()
                    except Exception as e:  # noqa: BLE001  # keep returning completed results
                        logger.error(
                            "✗ Unexpected future error posting to %s (%s)",
                            name,
                            type(e).__name__,
                        )
                        completed_name, post_id = name, None
                    with results_lock:
                        results[completed_name] = post_id
                        recorded_on_time.add(completed_name)
            else:
                fut.cancel()
                pending.append(name)
                with results_lock:
                    results.setdefault(name, None)

        logger.error(
            "⚠ Social publishing timed out after %.1fs; timed-out platforms: %s",
            effective_timeout,
            ", ".join(sorted(pending)) if pending else "unknown",
        )

    return results
