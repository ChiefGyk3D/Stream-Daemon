"""Social media publishing utilities for stream announcements.

The part where we spray your "I'm playing video games!" message across 4 different
platforms simultaneously, because apparently one wasn't enough. Gotta saturate that market.
"""

import logging
import math
import threading
import time
from collections.abc import Iterable
from concurrent.futures import Future, ThreadPoolExecutor, as_completed

from stream_daemon.ai import AIMessageGenerator
from stream_daemon.messaging import get_message_for_stream
from stream_daemon.utils.net import get_post_timeout, redact_secret_from_text

logger = logging.getLogger(__name__)

_MAX_PUBLISH_WORKERS = 8
_MAX_PENDING_LATE_RESULTS = 64
_STATE_LOCK = threading.Lock()
_SHARED_EXECUTOR: ThreadPoolExecutor | None = None
_IN_FLIGHT_PLATFORMS: dict[str, Future] = {}
# Each entry: (is_stream_start, platform_name, username, social_name, post_id)
_PENDING_LATE_RESULTS: list[tuple[bool, str, str, str, str]] = []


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
    """Reset the shared publisher executor, in-flight slots, and late results (for tests)."""
    global _SHARED_EXECUTOR
    with _STATE_LOCK:
        executor = _SHARED_EXECUTOR
        _SHARED_EXECUTOR = None
        _IN_FLIGHT_PLATFORMS.clear()
        _PENDING_LATE_RESULTS.clear()
    if executor is not None:
        executor.shutdown(wait=wait, cancel_futures=True)


def _record_late_result_locked(
    *,
    is_stream_start: bool,
    platform_name: str,
    username: str,
    social_name: str,
    post_id: str,
    late_results: dict[str, str] | None = None,
) -> None:
    """Record a post-timeout publish result (caller holds _STATE_LOCK)."""
    if len(_PENDING_LATE_RESULTS) >= _MAX_PENDING_LATE_RESULTS:
        del _PENDING_LATE_RESULTS[0]
    _PENDING_LATE_RESULTS.append(
        (is_stream_start, platform_name, username, social_name, post_id)
    )
    if late_results is not None:
        late_results[social_name] = post_id


def drain_late_results(
    late_results: dict[str, str] | None = None,
) -> list[dict[str, object]]:
    """Atomically drain late publish results recorded after timeouts.

    When ``late_results`` is provided, drains that mapping under ``_STATE_LOCK``
    so callers never race with background completion callbacks.
    """
    with _STATE_LOCK:
        pending = list(_PENDING_LATE_RESULTS)
        _PENDING_LATE_RESULTS.clear()
        extra = dict(late_results) if late_results is not None else {}
        if late_results is not None:
            late_results.clear()

    records: list[dict[str, object]] = []
    seen_pairs: set[tuple[str, str]] = set()
    for is_stream_start, platform_name, username, social_name, post_id in pending:
        records.append(
            {
                "is_stream_start": is_stream_start,
                "platform_name": platform_name,
                "username": username,
                "social_name": social_name,
                "post_id": post_id,
            }
        )
        seen_pairs.add((social_name, post_id))

    for social_name, post_id in extra.items():
        if post_id and (social_name, post_id) not in seen_pairs:
            records.append(
                {
                    "is_stream_start": True,
                    "platform_name": "",
                    "username": "",
                    "social_name": social_name,
                    "post_id": post_id,
                }
            )

    return records


def reconcile_late_results(
    last_live_post_ids: dict[str, str],
    stream_statuses: dict | Iterable | None = None,
    *,
    late_results: dict[str, str] | None = None,
) -> dict[str, str]:
    """Drain late stream-start publish results and merge them into daemon state.

    Updates ``last_live_post_ids[social_name] = post_id`` for every late
    stream-start publish that completed after ``post_to_social_async`` timed out,
    and updates ``status.last_post_ids[social_name] = post_id`` on matching
    ``StreamStatus`` entries (supporting both single-platform and comma-separated
    combined announcements).

    Late stream-end publishes (``is_stream_start=False``) are drained and ignored
    so they never overwrite live announcement IDs used for end-of-stream threading.

    Args:
        last_live_post_ids: Daemon's shared ``{social_name: post_id}`` mapping.
        stream_statuses: Optional ``stream_statuses`` dict or iterable of
            ``StreamStatus`` instances with ``platform_name``, ``username``, and
            ``last_post_ids`` attributes.
        late_results: Optional dict previously passed to ``post_to_social_async``
            to drain thread-safely alongside the internal late-results buffer.

    Returns:
        Dict of ``{social_name: post_id}`` entries reconciled into state.
    """
    records = drain_late_results(late_results=late_results)
    if not records:
        return {}

    if stream_statuses is None:
        statuses = []
    elif isinstance(stream_statuses, dict):
        statuses = list(stream_statuses.values())
    else:
        statuses = list(stream_statuses)

    reconciled: dict[str, str] = {}
    for record in records:
        if not record["is_stream_start"]:
            continue

        social_name = str(record["social_name"])
        post_id = str(record["post_id"])
        platform_name = str(record["platform_name"])
        username = str(record["username"])

        last_live_post_ids[social_name] = post_id
        reconciled[social_name] = post_id

        target_platforms = {p.strip() for p in platform_name.split(",") if p.strip()}
        for status in statuses:
            status_post_ids = getattr(status, "last_post_ids", None)
            if not isinstance(status_post_ids, dict):
                continue

            if not target_platforms:
                status_post_ids[social_name] = post_id
            elif "," not in platform_name:
                if getattr(status, "platform_name", None) == next(
                    iter(target_platforms)
                ) and (not username or getattr(status, "username", None) == username):
                    status_post_ids[social_name] = post_id
            elif getattr(status, "platform_name", None) in target_platforms:
                status_post_ids[social_name] = post_id

    return reconciled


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
    Each worker checks both ``deadline_expired`` and an absolute ``time.monotonic()``
    deadline immediately before calling ``social.post()`` so slow message generation
    cannot publish after the timeout even before the caller sets the event. If an
    already in-flight post finishes after the deadline, its post ID is logged and
    buffered for thread-safe reconciliation via ``reconcile_late_results()`` (and
    mirrored into ``late_results`` under ``_STATE_LOCK`` when provided).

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
        late_results: Optional mapping populated under ``_STATE_LOCK`` with
                      ``{social_name: post_id}`` if an already in-flight post
                      completes after ``timeout``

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
    deadline_monotonic = time.monotonic() + effective_timeout
    results_lock = threading.Lock()
    recorded_on_time: set[str] = set()
    recorded_late: set[str] = set()
    results: dict[str, str | None] = {}

    def _is_deadline_expired() -> bool:
        return deadline_expired.is_set() or time.monotonic() >= deadline_monotonic

    def post_to_single_platform(social):
        """Generate message and post to a single social platform."""
        try:
            if _is_deadline_expired():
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

            # Get reply_to_id if threading
            reply_to_id = None
            if reply_to_ids:
                reply_to_id = reply_to_ids.get(social.name)

            # Abort immediately before calling social.post() if deadline elapsed
            if _is_deadline_expired():
                logger.warning(
                    "⚠ Aborting %s post: publish deadline expired during message generation",
                    social.name,
                )
                return (social.name, None)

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
        except Exception as e:  # noqa: BLE001  # one platform failing must not block the others; error is sanitized
            logger.error(
                "✗ Error posting to %s (%s): %s",
                social.name,
                type(e).__name__,
                redact_secret_from_text(str(e)),
            )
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
                recorded_late.add(completed_name)

            with _STATE_LOCK:
                _record_late_result_locked(
                    is_stream_start=is_stream_start,
                    platform_name=platform_name,
                    username=username,
                    social_name=completed_name,
                    post_id=post_id,
                    late_results=late_results,
                )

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
        remaining_timeout = max(0.0, deadline_monotonic - time.monotonic())
        for future in as_completed(future_to_name, timeout=remaining_timeout):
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
                    already_handled = name in recorded_on_time or name in recorded_late
                    if already_handled:
                        results.setdefault(name, None)
                if not already_handled:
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
                        if completed_name not in recorded_late:
                            results[completed_name] = post_id
                            recorded_on_time.add(completed_name)
                        else:
                            results.setdefault(completed_name, None)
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
