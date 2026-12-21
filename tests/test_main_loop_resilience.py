"""Unit tests for main-loop SIGTERM handling, per-platform isolation, and backoff.

Covers ChiefGyk3D/Stream-Daemon#346 (graceful SIGTERM/SIGINT shutdown with
interruptible waits) and ChiefGyk3D/Stream-Daemon#347 (per-platform error
isolation, bounded exponential backoff, and unhealthy exit on threshold).

All tests are isolated: dotenv.load_dotenv is patched out, external platform
clients are replaced with in-memory fakes, and zero real sleeps occur.
"""

import importlib.util
import logging
import os
import signal
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from hypeman_social.observability import HealthState

from stream_daemon.platforms.streaming.twitch import TwitchPlatform
from stream_daemon.platforms.streaming.youtube import YouTubePlatform

ENV_VARS = [
    "DOPPLER_TOKEN",
    "SECRETS_MANAGER",
    "HEALTH_PORT",
    "CHECK_INTERVAL",
    "POST_INTERVAL",
    "MAX_CONSECUTIVE_ERRORS",
    "MAX_BACKOFF",
    "SETTINGS_CHECK_INTERVAL",
    "SETTINGS_POST_INTERVAL",
    "SETTINGS_MAX_CONSECUTIVE_ERRORS",
    "SETTINGS_MAX_BACKOFF",
    "MESSAGES_LIVE_THREADING_MODE",
    "MESSAGES_END_THREADING_MODE",
    "MESSAGES_POST_END_STREAM_MESSAGE",
    "MESSAGES_USE_PLATFORM_SPECIFIC_MESSAGES",
    "TWITCH_ENABLE",
    "TWITCH_CLIENT_ID",
    "TWITCH_CLIENT_SECRET",
    "TWITCH_USERNAME",
    "TWITCH_USERNAMES",
    "YOUTUBE_ENABLE",
    "YOUTUBE_API_KEY",
    "YOUTUBE_CHANNEL_ID",
    "YOUTUBE_USERNAME",
    "YOUTUBE_USERNAMES",
    "KICK_ENABLE",
    "KICK_USERNAME",
    "KICK_USERNAMES",
    "MASTODON_ENABLE_POSTING",
    "BLUESKY_ENABLE_POSTING",
    "DISCORD_ENABLE_POSTING",
    "MATRIX_ENABLE_POSTING",
]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SECRETS_MANAGER", "none")


def _load_main_module(monkeypatch):
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **kw: False)
    path = Path(__file__).parent.parent / "stream-daemon.py"
    spec = importlib.util.spec_from_file_location("stream_daemon_main_resilience", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeStreamingPlatform:
    def __init__(self, name: str, enabled: bool = True, is_live_fn=None):
        self.name = name
        self._enabled = enabled
        self._is_live_fn = is_live_fn or (lambda _username: (False, None))
        self.last_check_failed = False

    def authenticate(self) -> bool:
        return self._enabled

    def is_live(self, username: str):
        return self._is_live_fn(username)


class _FakeSocialPlatform:
    def __init__(self, name: str, enabled: bool = True):
        self.name = name
        self._enabled = enabled

    def authenticate(self) -> bool:
        return self._enabled


def _make_fake_social_class(name: str, enabled: bool) -> type[_FakeSocialPlatform]:
    """Return a real subclass so isinstance(..., DiscordPlatform) checks work."""

    class _FakeSocial(_FakeSocialPlatform):
        def __init__(self):
            super().__init__(name, enabled)

    _FakeSocial.__name__ = f"_Fake{name}Platform"
    return _FakeSocial


class _FakeAIGenerator:
    def authenticate(self) -> bool:
        return False

    def status(self) -> dict:
        return {"enabled": False}


class _RecordingStopEvent:
    """Test double for threading.Event that records wait timeouts without sleeping."""

    def __init__(self, on_wait=None):
        self._flag = False
        self.waits: list[float | None] = []
        self._on_wait = on_wait

    def is_set(self) -> bool:
        return self._flag

    def set(self) -> None:
        self._flag = True

    def clear(self) -> None:
        self._flag = False

    def wait(self, timeout: float | None = None) -> bool:
        self.waits.append(timeout)
        if self._on_wait is not None:
            self._on_wait(timeout, self)
        return self._flag


def _wire_main_harness(
    monkeypatch,
    module,
    *,
    twitch=None,
    youtube=None,
    kick=None,
    usernames=None,
    health_server=None,
    health_state_cls=None,
    post_fn=None,
):
    """Patch stream-daemon.py dependencies for deterministic unit testing."""
    twitch_inst = twitch or _FakeStreamingPlatform("Twitch", enabled=True)
    youtube_inst = youtube or _FakeStreamingPlatform("YouTube", enabled=False)
    kick_inst = kick or _FakeStreamingPlatform("Kick", enabled=False)

    usernames_map = (
        usernames
        if usernames is not None
        else {
            "Twitch": ["alice"],
        }
    )

    created_health: list[HealthState] = []
    base_health_cls = health_state_cls or HealthState

    def _make_health(service_name: str):
        inst = base_health_cls(service_name)
        created_health.append(inst)
        return inst

    monkeypatch.setattr(module, "enforce_required_secrets", lambda: None)
    monkeypatch.setattr(module, "TwitchPlatform", lambda: twitch_inst)
    monkeypatch.setattr(module, "YouTubePlatform", lambda: youtube_inst)
    monkeypatch.setattr(module, "KickPlatform", lambda: kick_inst)
    monkeypatch.setattr(
        module, "MastodonPlatform", _make_fake_social_class("Mastodon", True)
    )
    monkeypatch.setattr(
        module, "BlueskyPlatform", _make_fake_social_class("Bluesky", False)
    )
    monkeypatch.setattr(
        module, "DiscordPlatform", _make_fake_social_class("Discord", False)
    )
    monkeypatch.setattr(
        module, "MatrixPlatform", _make_fake_social_class("Matrix", False)
    )
    monkeypatch.setattr(module, "AIMessageGenerator", _FakeAIGenerator)
    monkeypatch.setattr(module, "HealthState", _make_health)
    monkeypatch.setattr(
        module,
        "parse_sectioned_message_file",
        lambda _path: {"DEFAULT": ["Going live!"]},
    )
    monkeypatch.setattr(
        module,
        "get_usernames",
        lambda platform_name: list(usernames_map.get(platform_name, [])),
    )

    if health_server is not None:
        monkeypatch.setenv("HEALTH_PORT", "9103")
        monkeypatch.setattr(
            module, "start_health_server", lambda _state, _port: health_server
        )

    if post_fn is not None:
        monkeypatch.setattr(module, "post_to_social_async", post_fn)
    else:
        monkeypatch.setattr(
            module,
            "post_to_social_async",
            lambda **_kwargs: {"Mastodon": "post-1"},
        )

    return created_health


class TestBackoffCalculation:
    """Bounded exponential backoff math."""

    def test_backoff_doubles_and_caps(self, monkeypatch):
        module = _load_main_module(monkeypatch)
        assert module.calculate_backoff_seconds(1, 300, 3600) == 300
        assert module.calculate_backoff_seconds(2, 300, 3600) == 600
        assert module.calculate_backoff_seconds(3, 300, 3600) == 1200
        assert module.calculate_backoff_seconds(4, 300, 3600) == 2400
        assert module.calculate_backoff_seconds(5, 300, 3600) == 3600
        assert module.calculate_backoff_seconds(6, 300, 3600) == 3600
        assert module.calculate_backoff_seconds(1000, 300, 3600) == 3600

    def test_backoff_non_positive_inputs_return_zero(self, monkeypatch):
        module = _load_main_module(monkeypatch)
        assert module.calculate_backoff_seconds(0, 300, 3600) == 0
        assert module.calculate_backoff_seconds(-2, 300, 3600) == 0
        assert module.calculate_backoff_seconds(1, 0, 3600) == 0
        assert module.calculate_backoff_seconds(1, 300, 0) == 0


class TestGracefulShutdown:
    """SIGTERM/SIGINT handling, interruptible waits, and clean teardown."""

    def test_sigterm_wakes_in_progress_wait_and_exits_zero(self, monkeypatch, caplog):
        module = _load_main_module(monkeypatch)
        monkeypatch.setenv("SETTINGS_CHECK_INTERVAL", "60")

        health_server = MagicMock()
        _wire_main_harness(monkeypatch, module, health_server=health_server)

        real_event = threading.Event()
        wait_entered = threading.Event()
        observed_timeouts: list[float | None] = []

        class _SignalWaitEvent:
            def is_set(self) -> bool:
                return real_event.is_set()

            def set(self) -> None:
                real_event.set()

            def wait(self, timeout: float | None = None) -> bool:
                observed_timeouts.append(timeout)
                wait_entered.set()
                return real_event.wait(timeout=timeout)

        stop_event = _SignalWaitEvent()
        prior_sigterm = signal.getsignal(signal.SIGTERM)
        prior_sigint = signal.getsignal(signal.SIGINT)

        def _send_sigterm_once_waiting():
            if wait_entered.wait(timeout=2.0):
                os.kill(os.getpid(), signal.SIGTERM)

        sender = threading.Thread(target=_send_sigterm_once_waiting, daemon=True)
        sender.start()

        started = time.monotonic()
        with caplog.at_level(logging.INFO), pytest.raises(SystemExit) as exc:
            module.main(stop_event=stop_event)
        elapsed = time.monotonic() - started
        sender.join(timeout=2.0)

        assert exc.value.code == 0
        assert stop_event.is_set() is True
        assert observed_timeouts == [3600]
        assert elapsed < 2.0
        assert "SIGTERM" in caplog.text
        assert "stopped cleanly" in caplog.text
        health_server.shutdown.assert_called_once()
        health_server.server_close.assert_called_once()
        assert signal.getsignal(signal.SIGTERM) == prior_sigterm
        assert signal.getsignal(signal.SIGINT) == prior_sigint

    def test_register_signal_handlers_is_safe_off_main_thread(self, monkeypatch):
        module = _load_main_module(monkeypatch)
        result: dict[str, object] = {}

        def _worker():
            result["handlers"] = module.register_signal_handlers(threading.Event())

        worker = threading.Thread(target=_worker)
        worker.start()
        worker.join(timeout=2.0)

        assert result["handlers"] == {}

    def test_signal_handler_does_not_log_and_sets_stop_event(self, monkeypatch):
        module = _load_main_module(monkeypatch)
        stop_event = threading.Event()
        received: list[str] = []

        def _forbid_log(*_args, **_kwargs):
            raise AssertionError("signal handler must not call logger")

        monkeypatch.setattr(module.logger, "info", _forbid_log)
        monkeypatch.setattr(module.logger, "warning", _forbid_log)
        monkeypatch.setattr(module.logger, "error", _forbid_log)
        monkeypatch.setattr(module.logger, "debug", _forbid_log)

        handler = module._make_signal_handler(stop_event, received)
        handler(signal.SIGTERM, None)

        assert stop_event.is_set() is True
        assert received == ["SIGTERM"]

    def test_restore_signal_handlers_skips_none_and_handles_errors(self, monkeypatch):
        module = _load_main_module(monkeypatch)
        calls: list[tuple[int, object]] = []

        def _fake_signal(sig, handler):
            calls.append((sig, handler))
            raise TypeError("non-python handler")

        monkeypatch.setattr(module.signal, "signal", _fake_signal)

        # Should skip None and absorb TypeError without raising in finally.
        module._restore_signal_handlers(
            {signal.SIGTERM: None, signal.SIGINT: signal.SIG_DFL}
        )
        assert calls == [(signal.SIGINT, signal.SIG_DFL)]

    def test_sigterm_during_post_completes_current_post_and_skips_next(
        self, monkeypatch
    ):
        module = _load_main_module(monkeypatch)
        monkeypatch.setenv("SETTINGS_CHECK_INTERVAL", "5")
        monkeypatch.setenv("MESSAGES_LIVE_THREADING_MODE", "separate")

        stream_data = {
            "title": "Live!",
            "viewer_count": 42,
            "url": "https://example.test",
        }
        twitch = _FakeStreamingPlatform(
            "Twitch", enabled=True, is_live_fn=lambda _u: (True, stream_data)
        )
        youtube = _FakeStreamingPlatform(
            "YouTube", enabled=True, is_live_fn=lambda _u: (True, stream_data)
        )

        stop_event = _RecordingStopEvent()
        posted_platforms: list[str] = []

        def _post_and_request_stop(**kwargs):
            posted_platforms.append(kwargs["platform_name"])
            # Simulate SIGTERM arriving mid-post: current post finishes returning ID,
            # then daemon stops cleanly before starting the second platform's post.
            stop_event.set()
            return {"Mastodon": "post-live-1"}

        _wire_main_harness(
            monkeypatch,
            module,
            twitch=twitch,
            youtube=youtube,
            usernames={"Twitch": ["alice"], "YouTube": ["bob"]},
            post_fn=_post_and_request_stop,
        )

        with pytest.raises(SystemExit) as exc:
            module.main(stop_event=stop_event)

        assert exc.value.code == 0
        # Cycle 1 debounces (wait 300s), cycle 2 triggers live posting for Twitch,
        # which completes and sets stop_event so YouTube post and 4s burst wait never run.
        assert posted_platforms == ["Twitch"]
        assert stop_event.waits == [300]

    def test_keyboard_interrupt_exits_zero_and_stops_health_server(self, monkeypatch):
        module = _load_main_module(monkeypatch)
        health_server = MagicMock()

        def _interrupt(_username):
            raise KeyboardInterrupt

        twitch = _FakeStreamingPlatform("Twitch", enabled=True, is_live_fn=_interrupt)
        _wire_main_harness(
            monkeypatch,
            module,
            twitch=twitch,
            health_server=health_server,
        )

        with pytest.raises(SystemExit) as exc:
            module.main(stop_event=_RecordingStopEvent())

        assert exc.value.code == 0
        health_server.shutdown.assert_called_once()
        health_server.server_close.assert_called_once()

    def test_sigterm_during_startup_auth_exits_zero_and_restores_handlers(
        self, monkeypatch, caplog
    ):
        module = _load_main_module(monkeypatch)
        poll_called: list[str] = []

        class _SigtermDuringAuthPlatform(_FakeStreamingPlatform):
            def authenticate(self) -> bool:
                os.kill(os.getpid(), signal.SIGTERM)
                return True

        twitch = _SigtermDuringAuthPlatform(
            "Twitch",
            enabled=True,
            is_live_fn=lambda u: poll_called.append(u) or (False, None),
        )
        health_server = MagicMock()
        _wire_main_harness(
            monkeypatch,
            module,
            twitch=twitch,
            health_server=health_server,
        )

        prior_sigterm = signal.getsignal(signal.SIGTERM)
        prior_sigint = signal.getsignal(signal.SIGINT)
        stop_event = threading.Event()

        with caplog.at_level(logging.INFO), pytest.raises(SystemExit) as exc:
            module.main(stop_event=stop_event)

        assert exc.value.code == 0
        assert stop_event.is_set() is True
        assert poll_called == []
        assert "SIGTERM" in caplog.text
        assert "stopped cleanly" in caplog.text
        assert signal.getsignal(signal.SIGTERM) == prior_sigterm
        assert signal.getsignal(signal.SIGINT) == prior_sigint

    def test_sigterm_after_health_server_start_stops_server_before_poll(
        self, monkeypatch, caplog
    ):
        module = _load_main_module(monkeypatch)
        poll_called: list[str] = []

        twitch = _FakeStreamingPlatform(
            "Twitch",
            enabled=True,
            is_live_fn=lambda u: poll_called.append(u) or (False, None),
        )
        health_server = MagicMock()
        _wire_main_harness(
            monkeypatch,
            module,
            twitch=twitch,
            health_server=health_server,
        )

        def _sigterm_during_message_load(_path):
            os.kill(os.getpid(), signal.SIGTERM)
            return {"DEFAULT": ["Going live!"]}

        monkeypatch.setattr(
            module, "parse_sectioned_message_file", _sigterm_during_message_load
        )

        prior_sigterm = signal.getsignal(signal.SIGTERM)
        prior_sigint = signal.getsignal(signal.SIGINT)
        stop_event = threading.Event()

        with caplog.at_level(logging.INFO), pytest.raises(SystemExit) as exc:
            module.main(stop_event=stop_event)

        assert exc.value.code == 0
        assert stop_event.is_set() is True
        assert poll_called == []
        assert "SIGTERM" in caplog.text
        assert "stopped cleanly" in caplog.text
        health_server.shutdown.assert_called_once()
        health_server.server_close.assert_called_once()
        assert signal.getsignal(signal.SIGTERM) == prior_sigterm
        assert signal.getsignal(signal.SIGINT) == prior_sigint


class TestPerPlatformIsolation:
    """An exception in one platform check must not abort remaining platforms."""

    def test_failing_platform_isolated_from_remaining_platforms(
        self, monkeypatch, caplog
    ):
        module = _load_main_module(monkeypatch)
        monkeypatch.setenv("SETTINGS_CHECK_INTERVAL", "5")

        checked: list[tuple[str, str]] = []
        secret_leak = "super_secret_token_DO_NOT_LOG_98765"

        def _twitch_boom(username):
            checked.append(("Twitch", username))
            raise RuntimeError(f"API failed with {secret_leak}")

        def _youtube_ok(username):
            checked.append(("YouTube", username))
            return False, None

        def _kick_ok(username):
            checked.append(("Kick", username))
            return False, None

        twitch = _FakeStreamingPlatform("Twitch", enabled=True, is_live_fn=_twitch_boom)
        youtube = _FakeStreamingPlatform(
            "YouTube", enabled=True, is_live_fn=_youtube_ok
        )
        kick = _FakeStreamingPlatform("Kick", enabled=True, is_live_fn=_kick_ok)

        created_health = _wire_main_harness(
            monkeypatch,
            module,
            twitch=twitch,
            youtube=youtube,
            kick=kick,
            usernames={"Twitch": ["alice"], "YouTube": ["bob"], "Kick": ["carol"]},
        )

        stop_event = _RecordingStopEvent(on_wait=lambda _t, ev: ev.set())

        with caplog.at_level(logging.ERROR), pytest.raises(SystemExit) as exc:
            module.main(stop_event=stop_event)

        assert exc.value.code == 0
        assert checked == [
            ("Twitch", "alice"),
            ("YouTube", "bob"),
            ("Kick", "carol"),
        ]
        assert "Twitch/alice" in caplog.text
        assert "RuntimeError" in caplog.text
        assert secret_leak not in caplog.text

        health = created_health[0]
        assert health.is_healthy() is True
        snap = health.snapshot()
        assert snap["components"]["loop"]["healthy"] is True
        assert snap["events"]["last_platform_error"]["detail"] == {
            "platform": "Twitch",
            "error": "RuntimeError",
        }
        assert secret_leak not in str(snap)

    def test_persistent_single_platform_failure_marks_unhealthy_and_recovers(
        self, monkeypatch
    ):
        module = _load_main_module(monkeypatch)
        monkeypatch.setenv("SETTINGS_CHECK_INTERVAL", "1")
        monkeypatch.setenv("SETTINGS_MAX_CONSECUTIVE_ERRORS", "3")

        # Cycles 1-3: Twitch fails while YouTube succeeds (Twitch flips unhealthy on cycle 3).
        # Cycle 4: Twitch succeeds again -> health recovers to True.
        twitch_outcomes = iter([False, False, False, True])
        youtube_checks: list[int] = []
        health_history: list[bool] = []
        created_health: list[HealthState] = []

        def _twitch_check(_username):
            if not next(twitch_outcomes):
                raise RuntimeError("twitch persistently failing")
            return False, None

        def _youtube_check(_username):
            youtube_checks.append(1)
            return False, None

        twitch = _FakeStreamingPlatform(
            "Twitch", enabled=True, is_live_fn=_twitch_check
        )
        youtube = _FakeStreamingPlatform(
            "YouTube", enabled=True, is_live_fn=_youtube_check
        )

        created_health = _wire_main_harness(
            monkeypatch,
            module,
            twitch=twitch,
            youtube=youtube,
            usernames={"Twitch": ["alice"], "YouTube": ["bob"]},
        )

        def _on_wait(_timeout, ev):
            health_history.append(created_health[0].is_healthy())
            if len(health_history) >= 4:
                ev.set()

        stop_event = _RecordingStopEvent(on_wait=_on_wait)

        with pytest.raises(SystemExit) as exc:
            module.main(stop_event=stop_event)

        assert exc.value.code == 0
        assert len(youtube_checks) == 4
        # Healthy on cycles 1 and 2 (< threshold 3), unhealthy on cycle 3, recovered on cycle 4.
        assert health_history == [True, True, False, True]
        snap = created_health[0].snapshot()
        assert snap["components"]["Twitch"]["healthy"] is True
        assert snap["components"]["YouTube"]["healthy"] is True
        assert snap["components"]["loop"]["healthy"] is True

    def test_two_streams_same_platform_bad_stream_marks_platform_unhealthy(
        self, monkeypatch
    ):
        module = _load_main_module(monkeypatch)
        monkeypatch.setenv("SETTINGS_CHECK_INTERVAL", "1")
        monkeypatch.setenv("SETTINGS_MAX_CONSECUTIVE_ERRORS", "3")

        # bad_stream fails cycles 1-4, then recovers on cycle 5.
        # good_stream succeeds every cycle (listed AFTER bad_stream too,
        # proving good_stream succeeding does not clear Twitch's unhealthy flag).
        bad_stream_outcomes = iter([False, False, False, False, True])
        good_stream_checks: list[int] = []
        health_history: list[bool] = []
        created_health: list[HealthState] = []

        def _twitch_check(username):
            if username == "bad_stream":
                if not next(bad_stream_outcomes):
                    raise RuntimeError("bad_stream failing")
                return False, None
            good_stream_checks.append(1)
            return False, None

        twitch = _FakeStreamingPlatform(
            "Twitch", enabled=True, is_live_fn=_twitch_check
        )
        created_health = _wire_main_harness(
            monkeypatch,
            module,
            twitch=twitch,
            usernames={"Twitch": ["bad_stream", "good_stream"]},
        )

        def _on_wait(_timeout, ev):
            health_history.append(created_health[0].is_healthy())
            if len(health_history) >= 5:
                ev.set()

        stop_event = _RecordingStopEvent(on_wait=_on_wait)

        with pytest.raises(SystemExit) as exc:
            module.main(stop_event=stop_event)

        assert exc.value.code == 0
        assert len(good_stream_checks) == 5
        # Cycles 1-2 healthy (<3), cycles 3-4 unhealthy despite good_stream succeeding,
        # cycle 5 recovers to healthy once bad_stream succeeds.
        assert health_history == [True, True, False, False, True]

    def test_discord_embed_update_error_does_not_mark_streaming_platform_unhealthy(
        self, monkeypatch, caplog
    ):
        module = _load_main_module(monkeypatch)
        monkeypatch.setenv("SETTINGS_CHECK_INTERVAL", "1")
        monkeypatch.setenv("SETTINGS_POST_INTERVAL", "1")
        monkeypatch.setenv("SETTINGS_MAX_CONSECUTIVE_ERRORS", "2")

        secret_leak = "discord_webhook_secret_DO_NOT_LOG_77777"
        discord_attempts: list[int] = []
        stream_data = {
            "title": "Live Stream",
            "viewer_count": 50,
            "url": "https://example.test/live",
        }

        class _FailingDiscordPlatform(module.DiscordPlatform):
            def __init__(self):
                self.name = "Discord"

            def authenticate(self) -> bool:
                return True

            def update_stream(self, _platform_name, _stream_data, _url):
                discord_attempts.append(1)
                raise RuntimeError(f"discord failure {secret_leak}")

        twitch = _FakeStreamingPlatform(
            "Twitch", enabled=True, is_live_fn=lambda _u: (True, stream_data)
        )
        created_health = _wire_main_harness(
            monkeypatch,
            module,
            twitch=twitch,
            usernames={"Twitch": ["alice"]},
        )
        monkeypatch.setattr(module, "DiscordPlatform", _FailingDiscordPlatform)

        cycles = {"count": 0}

        def _on_wait(_timeout, ev):
            cycles["count"] += 1
            # Cycles 1-2 debounce to LIVE; cycles 3-5 exercise Discord update_stream() 3 times (> max_consecutive_errors=2).
            if cycles["count"] >= 5:
                ev.set()

        stop_event = _RecordingStopEvent(on_wait=_on_wait)

        with caplog.at_level(logging.ERROR), pytest.raises(SystemExit) as exc:
            module.main(stop_event=stop_event)

        assert exc.value.code == 0
        assert len(discord_attempts) == 3
        assert "RuntimeError" in caplog.text
        assert secret_leak not in caplog.text
        health = created_health[0]
        assert health.is_healthy() is True
        snap = health.snapshot()
        assert snap["components"]["Twitch"]["healthy"] is True
        assert snap["components"]["loop"]["healthy"] is True


class TestLoopBackoffAndUnhealthyExit:
    """Consecutive outer-loop errors apply exponential backoff, reset, and exit 1."""

    def test_consecutive_errors_backoff_then_mark_unhealthy_and_exit_one(
        self, monkeypatch, caplog
    ):
        module = _load_main_module(monkeypatch)
        monkeypatch.setenv("SETTINGS_CHECK_INTERVAL", "1")
        monkeypatch.setenv("SETTINGS_MAX_CONSECUTIVE_ERRORS", "4")
        monkeypatch.setenv("SETTINGS_MAX_BACKOFF", "150")

        secret_leak = "loop_secret_token_DO_NOT_LOG_54321"
        health_server = MagicMock()

        class _FailingCheckHealthState(HealthState):
            def record_event(self, name, detail=None):
                if name == "last_check":
                    raise RuntimeError(f"unexpected failure {secret_leak}")
                return super().record_event(name, detail)

        created_health = _wire_main_harness(
            monkeypatch,
            module,
            health_server=health_server,
            health_state_cls=_FailingCheckHealthState,
        )
        stop_event = _RecordingStopEvent()

        with caplog.at_level(logging.ERROR), pytest.raises(SystemExit) as exc:
            module.main(stop_event=stop_event)

        assert exc.value.code == 1
        # 4 errors: waits after error 1 (60s), error 2 (120s), error 3 (capped 150s),
        # then error 4 hits threshold and exits 1 without another wait.
        assert stop_event.waits == [60, 120, 150]
        assert "RuntimeError" in caplog.text
        assert secret_leak not in caplog.text

        health = created_health[0]
        assert health.is_healthy() is False
        snap = health.snapshot()
        assert snap["components"]["loop"]["healthy"] is False
        assert snap["events"]["last_error"]["detail"] == "RuntimeError"
        assert secret_leak not in str(snap)

        health_server.shutdown.assert_called_once()
        health_server.server_close.assert_called_once()

    def test_clean_cycle_resets_consecutive_errors_and_backoff(self, monkeypatch):
        module = _load_main_module(monkeypatch)
        monkeypatch.setenv("SETTINGS_CHECK_INTERVAL", "1")
        monkeypatch.setenv("SETTINGS_MAX_CONSECUTIVE_ERRORS", "3")
        monkeypatch.setenv("SETTINGS_MAX_BACKOFF", "3600")

        # Pattern of outer-loop iterations:
        # 1: fail (backoff 60)
        # 2: fail (backoff 120)
        # 3: succeed (resets consecutive_loop_errors=0, loop healthy, sleep 60)
        # 4: fail (backoff 60 again, proving reset worked!)
        # 5: fail (backoff 120)
        # 6: fail (hits threshold 3 -> unhealthy + exit 1)
        iteration_outcomes = iter([False, False, True, False, False, False])
        loop_health_updates: list[bool] = []

        class _FlakyCheckHealthState(HealthState):
            def record_event(self, name, detail=None):
                if name == "last_check" and not next(iteration_outcomes):
                    raise ValueError("transient outer loop failure")
                return super().record_event(name, detail)

            def set_component(self, name, healthy, detail=None):
                if name == "loop":
                    loop_health_updates.append(healthy)
                return super().set_component(name, healthy, detail)

        created_health = _wire_main_harness(
            monkeypatch,
            module,
            health_state_cls=_FlakyCheckHealthState,
        )
        stop_event = _RecordingStopEvent()

        with pytest.raises(SystemExit) as exc:
            module.main(stop_event=stop_event)

        assert exc.value.code == 1
        assert stop_event.waits == [60, 120, 60, 60, 120]
        # Initial True at startup, True on clean iteration 3, False on threshold exit
        assert loop_health_updates == [True, True, False]
        assert created_health[0].is_healthy() is False

    def test_max_consecutive_errors_bounded_at_least_one(self, monkeypatch):
        module = _load_main_module(monkeypatch)
        monkeypatch.setenv("SETTINGS_CHECK_INTERVAL", "1")
        monkeypatch.setenv("SETTINGS_MAX_CONSECUTIVE_ERRORS", "0")

        class _AlwaysFailHealthState(HealthState):
            def record_event(self, name, detail=None):
                if name == "last_check":
                    raise RuntimeError("boom")
                return super().record_event(name, detail)

        created_health = _wire_main_harness(
            monkeypatch,
            module,
            health_state_cls=_AlwaysFailHealthState,
        )
        stop_event = _RecordingStopEvent()

        with pytest.raises(SystemExit) as exc:
            module.main(stop_event=stop_event)

        assert exc.value.code == 1
        assert stop_event.waits == []
        assert created_health[0].is_healthy() is False

    def test_sigterm_during_backoff_wait_exits_zero(self, monkeypatch):
        module = _load_main_module(monkeypatch)
        monkeypatch.setenv("SETTINGS_CHECK_INTERVAL", "1")
        monkeypatch.setenv("SETTINGS_MAX_CONSECUTIVE_ERRORS", "5")

        class _FailOnceHealthState(HealthState):
            def record_event(self, name, detail=None):
                if name == "last_check":
                    raise RuntimeError("transient")
                return super().record_event(name, detail)

        created_health = _wire_main_harness(
            monkeypatch,
            module,
            health_state_cls=_FailOnceHealthState,
        )
        stop_event = _RecordingStopEvent(on_wait=lambda _t, ev: ev.set())

        with pytest.raises(SystemExit) as exc:
            module.main(stop_event=stop_event)

        assert exc.value.code == 0
        assert stop_event.waits == [60]
        assert created_health[0].is_healthy() is True

    def test_all_platforms_failing_engages_backoff_and_exits_unhealthy(
        self, monkeypatch, caplog
    ):
        module = _load_main_module(monkeypatch)
        monkeypatch.setenv("SETTINGS_CHECK_INTERVAL", "1")
        monkeypatch.setenv("SETTINGS_MAX_CONSECUTIVE_ERRORS", "3")
        monkeypatch.setenv("SETTINGS_MAX_BACKOFF", "3600")

        secret_leak = "platform_outage_secret_DO_NOT_LOG_11111"

        def _always_boom(_username):
            raise RuntimeError(f"upstream down {secret_leak}")

        twitch = _FakeStreamingPlatform("Twitch", enabled=True, is_live_fn=_always_boom)
        created_health = _wire_main_harness(
            monkeypatch,
            module,
            twitch=twitch,
            usernames={"Twitch": ["alice"]},
        )
        stop_event = _RecordingStopEvent()

        with caplog.at_level(logging.ERROR), pytest.raises(SystemExit) as exc:
            module.main(stop_event=stop_event)

        assert exc.value.code == 1
        assert stop_event.waits == [60, 120]
        assert secret_leak not in caplog.text

        health = created_health[0]
        assert health.is_healthy() is False
        snap = health.snapshot()
        assert snap["components"]["loop"]["healthy"] is False
        assert snap["events"]["last_error"]["detail"] == "_AllPlatformChecksFailedError"
        assert secret_leak not in str(snap)

    def test_total_outage_recovers_when_one_platform_succeeds(self, monkeypatch):
        module = _load_main_module(monkeypatch)
        monkeypatch.setenv("SETTINGS_CHECK_INTERVAL", "1")
        monkeypatch.setenv("SETTINGS_MAX_CONSECUTIVE_ERRORS", "3")
        monkeypatch.setenv("SETTINGS_MAX_BACKOFF", "3600")

        # Cycle 1: both fail (backoff 60)
        # Cycle 2: both fail (backoff 120)
        # Cycle 3: Twitch still fails, YouTube succeeds (resets errors, normal sleep 60)
        # Cycle 4: both fail (backoff 60 again, proving reset!)
        # Cycle 5: both fail (backoff 120)
        # Cycle 6: both fail (threshold 3 -> unhealthy + exit 1)
        youtube_outcomes = iter([False, False, True, False, False, False])

        def _twitch_boom(_username):
            raise RuntimeError("twitch down")

        def _youtube_flaky(_username):
            if not next(youtube_outcomes):
                raise RuntimeError("youtube down")
            return False, None

        twitch = _FakeStreamingPlatform("Twitch", enabled=True, is_live_fn=_twitch_boom)
        youtube = _FakeStreamingPlatform(
            "YouTube", enabled=True, is_live_fn=_youtube_flaky
        )
        created_health = _wire_main_harness(
            monkeypatch,
            module,
            twitch=twitch,
            youtube=youtube,
            usernames={"Twitch": ["alice"], "YouTube": ["bob"]},
        )
        stop_event = _RecordingStopEvent()

        with pytest.raises(SystemExit) as exc:
            module.main(stop_event=stop_event)

        assert exc.value.code == 1
        assert stop_event.waits == [60, 120, 60, 60, 120]
        assert created_health[0].is_healthy() is False


class TestAdapterFailurePropagation:
    """Caught adapter errors propagate via last_check_failed to health and backoff."""

    def test_twitch_adapter_sets_and_clears_last_check_failed(self, monkeypatch):
        monkeypatch.setattr("stream_daemon.utils.net.time.sleep", lambda _delay: None)
        platform = TwitchPlatform()
        platform.enabled = True
        platform.client_id = "test_client"
        platform.client_secret = "test_secret"
        assert platform.last_check_failed is False

        def _raise_timeout(coro):
            coro.close()
            raise TimeoutError("twitch timed out")

        monkeypatch.setattr(
            "stream_daemon.platforms.streaming.twitch.asyncio.run", _raise_timeout
        )
        assert platform.is_live("alice") == (False, None)
        assert platform.last_check_failed is True
        assert platform.consecutive_errors == 1

        # Entering cooldown also keeps last_check_failed True
        platform.consecutive_errors = platform.max_consecutive_errors
        platform.error_cooldown_time = None
        assert platform.is_live("alice") == (False, None)
        assert platform.last_check_failed is True
        assert platform.error_cooldown_time is not None

        # Active cooldown keeps last_check_failed True
        assert platform.is_live("alice") == (False, None)
        assert platform.last_check_failed is True

        # Confirmed offline check clears last_check_failed and consecutive_errors
        platform.consecutive_errors = 1
        platform.error_cooldown_time = None

        def _return_offline(coro):
            coro.close()
            return (False, None)

        monkeypatch.setattr(
            "stream_daemon.platforms.streaming.twitch.asyncio.run", _return_offline
        )
        assert platform.is_live("alice") == (False, None)
        assert platform.last_check_failed is False
        assert platform.consecutive_errors == 0

    def test_youtube_adapter_sets_and_clears_last_check_failed(self):
        platform = YouTubePlatform()
        platform.enabled = True
        platform.username = "@alice"
        platform.channel_id = "UC_TEST_CHANNEL"
        assert platform.last_check_failed is False

        mock_client = MagicMock()
        mock_client.channels.return_value.list.return_value.execute.side_effect = (
            RuntimeError("quotaExceeded for YouTube Data API")
        )
        platform.client = mock_client

        # Caught quota error sets last_check_failed=True and activates quota cooldown
        assert platform.is_live("@alice") == (False, None)
        assert platform.last_check_failed is True
        assert platform.quota_exceeded is True
        assert platform.consecutive_errors == 1

        # Active quota cooldown keeps last_check_failed=True
        assert platform.is_live("@alice") == (False, None)
        assert platform.last_check_failed is True

        # Active error cooldown also keeps last_check_failed=True
        platform.quota_exceeded = False
        platform.quota_exceeded_time = None
        platform.consecutive_errors = platform.max_consecutive_errors
        platform.error_cooldown_time = datetime.now(UTC)
        assert platform.is_live("@alice") == (False, None)
        assert platform.last_check_failed is True

        # Confirmed offline response clears last_check_failed and consecutive_errors
        platform.consecutive_errors = 2
        platform.error_cooldown_time = None
        mock_client.channels.return_value.list.return_value.execute.side_effect = None
        mock_client.channels.return_value.list.return_value.execute.return_value = {
            "items": [
                {"contentDetails": {"relatedPlaylists": {"uploads": "UU_UPLOADS"}}}
            ]
        }
        mock_client.playlistItems.return_value.list.return_value.execute.return_value = {
            "items": [{"snippet": {"resourceId": {"videoId": "vid123"}}}]
        }
        mock_client.videos.return_value.list.return_value.execute.return_value = {
            "items": [{"snippet": {"liveBroadcastContent": "none"}}]
        }

        assert platform.is_live("@alice") == (False, None)
        assert platform.last_check_failed is False
        assert platform.consecutive_errors == 0

    def test_caught_adapter_failure_marks_component_unhealthy_preserves_live_and_recovers(
        self, monkeypatch
    ):
        module = _load_main_module(monkeypatch)
        monkeypatch.setenv("SETTINGS_CHECK_INTERVAL", "1")
        monkeypatch.setenv("SETTINGS_POST_INTERVAL", "1")
        monkeypatch.setenv("SETTINGS_MAX_CONSECUTIVE_ERRORS", "2")

        stream_data = {
            "title": "Live Stream",
            "viewer_count": 25,
            "url": "https://example.test/live",
        }
        # Cycles 1-2: Twitch live (debounces to LIVE).
        # Cycles 3-4: Twitch returns (False, None) with last_check_failed=True
        #   -> must stay LIVE (no offline post), increment consecutive errors to 2, flip Twitch unhealthy.
        # Cycle 5: Twitch succeeds again -> Twitch recovers healthy.
        twitch_states = iter(
            [
                (True, stream_data, False),
                (True, stream_data, False),
                (False, None, True),
                (False, None, True),
                (True, stream_data, False),
            ]
        )
        health_history: list[bool] = []
        posted_events: list[bool] = []

        twitch = _FakeStreamingPlatform("Twitch", enabled=True)

        def _twitch_check(_username):
            is_live, data, failed = next(twitch_states)
            twitch.last_check_failed = failed
            return is_live, data

        twitch._is_live_fn = _twitch_check
        youtube = _FakeStreamingPlatform(
            "YouTube", enabled=True, is_live_fn=lambda _u: (False, None)
        )

        def _record_post(**kwargs):
            posted_events.append(kwargs["is_stream_start"])
            return {"Mastodon": "post-1"}

        created_health = _wire_main_harness(
            monkeypatch,
            module,
            twitch=twitch,
            youtube=youtube,
            usernames={"Twitch": ["alice"], "YouTube": ["bob"]},
            post_fn=_record_post,
        )

        def _on_wait(_timeout, ev):
            health_history.append(created_health[0].is_healthy())
            if len(health_history) >= 5:
                ev.set()

        stop_event = _RecordingStopEvent(on_wait=_on_wait)

        with pytest.raises(SystemExit) as exc:
            module.main(stop_event=stop_event)

        assert exc.value.code == 0
        # Only the live start announcement should have posted; no false offline post!
        assert posted_events == [True]
        # Cycle 4 hits 2 consecutive adapter failures -> unhealthy; cycle 5 recovers -> healthy
        assert health_history == [True, True, True, False, True]
        snap = created_health[0].snapshot()
        assert snap["components"]["Twitch"]["healthy"] is True
        assert snap["events"]["last_platform_error"]["detail"] == {
            "platform": "Twitch",
            "error": "PlatformCheckFailed",
        }

    def test_all_adapters_reporting_last_check_failed_triggers_loop_backoff_and_exit_one(
        self, monkeypatch
    ):
        module = _load_main_module(monkeypatch)
        monkeypatch.setenv("SETTINGS_CHECK_INTERVAL", "1")
        monkeypatch.setenv("SETTINGS_MAX_CONSECUTIVE_ERRORS", "3")
        monkeypatch.setenv("SETTINGS_MAX_BACKOFF", "3600")

        twitch = _FakeStreamingPlatform("Twitch", enabled=True)

        def _twitch_caught_error(_username):
            twitch.last_check_failed = True
            return False, None

        twitch._is_live_fn = _twitch_caught_error

        created_health = _wire_main_harness(
            monkeypatch,
            module,
            twitch=twitch,
            usernames={"Twitch": ["alice"]},
        )
        stop_event = _RecordingStopEvent()

        with pytest.raises(SystemExit) as exc:
            module.main(stop_event=stop_event)

        assert exc.value.code == 1
        assert stop_event.waits == [60, 120]
        health = created_health[0]
        assert health.is_healthy() is False
        snap = health.snapshot()
        assert snap["components"]["Twitch"]["healthy"] is False
        assert snap["components"]["loop"]["healthy"] is False
        assert snap["events"]["last_error"]["detail"] == "_AllPlatformChecksFailedError"


class TestCopilotShutdownEdgeCases:
    """Regression tests for startup preflight, message validation, and offline shutdown checks."""

    def test_sigterm_during_secret_preflight_exits_zero_and_restores_handlers(
        self, monkeypatch, caplog
    ):
        module = _load_main_module(monkeypatch)
        platform_constructed: list[str] = []

        def _forbid_platform():
            platform_constructed.append("Twitch")
            return _FakeStreamingPlatform("Twitch", enabled=True)

        _wire_main_harness(monkeypatch, module)
        monkeypatch.setattr(module, "TwitchPlatform", _forbid_platform)

        def _sigterm_in_preflight():
            os.kill(os.getpid(), signal.SIGTERM)

        monkeypatch.setattr(module, "enforce_required_secrets", _sigterm_in_preflight)

        prior_sigterm = signal.getsignal(signal.SIGTERM)
        prior_sigint = signal.getsignal(signal.SIGINT)
        stop_event = threading.Event()

        with caplog.at_level(logging.INFO), pytest.raises(SystemExit) as exc:
            module.main(stop_event=stop_event)

        assert exc.value.code == 0
        assert stop_event.is_set() is True
        assert platform_constructed == []
        assert "SIGTERM" in caplog.text
        assert "stopped cleanly" in caplog.text
        assert signal.getsignal(signal.SIGTERM) == prior_sigterm
        assert signal.getsignal(signal.SIGINT) == prior_sigint

    def test_sigterm_during_empty_message_load_exits_zero_instead_of_fatal_one(
        self, monkeypatch, caplog
    ):
        module = _load_main_module(monkeypatch)
        health_server = MagicMock()
        _wire_main_harness(monkeypatch, module, health_server=health_server)

        def _sigterm_returning_empty(_path):
            os.kill(os.getpid(), signal.SIGTERM)
            return {}

        monkeypatch.setattr(
            module, "parse_sectioned_message_file", _sigterm_returning_empty
        )

        prior_sigterm = signal.getsignal(signal.SIGTERM)
        prior_sigint = signal.getsignal(signal.SIGINT)
        stop_event = threading.Event()

        with caplog.at_level(logging.INFO), pytest.raises(SystemExit) as exc:
            module.main(stop_event=stop_event)

        assert exc.value.code == 0
        assert stop_event.is_set() is True
        assert "SIGTERM" in caplog.text
        assert "stopped cleanly" in caplog.text
        health_server.shutdown.assert_called_once()
        health_server.server_close.assert_called_once()
        assert signal.getsignal(signal.SIGTERM) == prior_sigterm
        assert signal.getsignal(signal.SIGINT) == prior_sigint

    @pytest.mark.parametrize(
        "end_mode",
        ["combined", "single_when_all_end", "separate"],
    )
    def test_sigterm_during_offline_discord_update_skips_remaining_offline_posts(
        self, monkeypatch, end_mode
    ):
        module = _load_main_module(monkeypatch)
        monkeypatch.setenv("SETTINGS_CHECK_INTERVAL", "1")
        monkeypatch.setenv("SETTINGS_POST_INTERVAL", "1")
        monkeypatch.setenv("MESSAGES_LIVE_THREADING_MODE", "combined")
        monkeypatch.setenv("MESSAGES_END_THREADING_MODE", end_mode)

        stream_data = {
            "title": "Live Stream",
            "viewer_count": 30,
            "url": "https://example.test/live",
        }
        # Cycles 1-2: both LIVE (debounces to LIVE).
        # Cycles 3-4: both OFFLINE (debounces to OFFLINE -> triggers end posts).
        twitch_seq = iter(
            [
                (True, stream_data),
                (True, stream_data),
                (False, None),
                (False, None),
            ]
        )
        youtube_seq = iter(
            [
                (True, stream_data),
                (True, stream_data),
                (False, None),
                (False, None),
            ]
        )

        stop_event = _RecordingStopEvent()
        discord_end_calls: list[str] = []
        non_discord_offline_calls: list[str] = []

        class _StoppingDiscordPlatform(module.DiscordPlatform):
            def __init__(self):
                self.name = "Discord"

            def authenticate(self) -> bool:
                return True

            def update_stream(self, _platform_name, _stream_data, _url):
                return True

            def end_stream(self, platform_name, _stream_data, _url):
                discord_end_calls.append(platform_name)
                # Request shutdown during the first Discord offline embed update
                stop_event.set()
                return True

        def _record_post(**kwargs):
            if not kwargs["is_stream_start"]:
                non_discord_offline_calls.append(kwargs["platform_name"])
            return {"Mastodon": "post-id-1"}

        twitch = _FakeStreamingPlatform(
            "Twitch", enabled=True, is_live_fn=lambda _u: next(twitch_seq)
        )
        youtube = _FakeStreamingPlatform(
            "YouTube", enabled=True, is_live_fn=lambda _u: next(youtube_seq)
        )

        _wire_main_harness(
            monkeypatch,
            module,
            twitch=twitch,
            youtube=youtube,
            usernames={"Twitch": ["alice"], "YouTube": ["bob"]},
            post_fn=_record_post,
        )
        monkeypatch.setattr(module, "DiscordPlatform", _StoppingDiscordPlatform)

        with pytest.raises(SystemExit) as exc:
            module.main(stop_event=stop_event)

        assert exc.value.code == 0
        # Only the first Discord offline update ran before stop_event halted the rest
        assert len(discord_end_calls) == 1
        assert non_discord_offline_calls == []
