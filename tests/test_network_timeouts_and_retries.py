"""Unit tests for bounded network timeouts, jittered retries, YouTube maxResults, and publisher timeouts.

Covers ChiefGyk3D/Stream-Daemon#349:
- stream_daemon.utils.net: bounded_retry, timeout setting parsing/clamping, secret redaction.
- TwitchPlatform: TWITCH_ENABLE=False handling, last_check_failed tracking, asyncio.wait_for
  timeout enforcement, client.close() cleanup, bounded retry, and sanitized error logging.
- YouTubePlatform: YOUTUBE_ENABLE=False handling, last_check_failed tracking, httplib2.Http
  timeout wiring, bounded retry on 5xx/429/timeout, no retry on quotaExceeded/400/401/403/404,
  maxResults=5 live detection behind newer uploads, and API key redaction.
- KickPlatform: timeout=self.timeout (default 10s), jittered retry on 503/timeout/connection
  error, no retry on 400/401/403/404, OAuth 401 refresh without public fallback, and
  last_check_failed tracking.
- publisher.post_to_social_async: bounded as_completed timeout, per-platform in-flight slot
  cap, monotonic deadline guard before social.post(), and thread-safe late result reconciliation.
"""

import asyncio
import logging
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock
from urllib.parse import urlparse

import httplib2
import pytest
import requests

from stream_daemon import publisher
from stream_daemon.models import StreamState, StreamStatus
from stream_daemon.platforms.streaming import kick as kick_module
from stream_daemon.platforms.streaming import twitch as twitch_module
from stream_daemon.platforms.streaming import youtube as youtube_module
from stream_daemon.utils import net


class _FakeHttpError(Exception):
    """Minimal stand-in matching googleapiclient.errors.HttpError attributes."""

    def __init__(self, status: int, message: str, content: bytes = b""):
        super().__init__(message)
        self.resp = SimpleNamespace(status=status)
        self.status_code = status
        self.content = content


def _synthetic_google_key() -> str:
    """Construct a low-entropy Google-shaped test key dynamically for gitleaks safety."""
    return "AIza" + "0" * 28


def _synthetic_bearer_token() -> str:
    """Construct a low-entropy dotted bearer token dynamically for gitleaks safety."""
    return "tok." + "a" * 8 + ".sig"


class TestTimeoutSettingsAndRedaction:
    """Timeout env parsing, bounds clamping, and secret log redaction."""

    def test_get_http_timeout_defaults_and_bounds(self, monkeypatch):
        monkeypatch.delenv("SETTINGS_HTTP_TIMEOUT", raising=False)
        monkeypatch.delenv("DOPPLER_TOKEN", raising=False)
        assert net.get_http_timeout() == net.DEFAULT_HTTP_TIMEOUT == 15.0

        monkeypatch.setenv("SETTINGS_HTTP_TIMEOUT", "25.5")
        assert net.get_http_timeout() == 25.5

        monkeypatch.setenv("SETTINGS_HTTP_TIMEOUT", "0.1")
        assert net.get_http_timeout() == net.MIN_HTTP_TIMEOUT == 1.0

        monkeypatch.setenv("SETTINGS_HTTP_TIMEOUT", "999")
        assert net.get_http_timeout() == net.MAX_HTTP_TIMEOUT == 120.0

    @pytest.mark.parametrize(
        "bad_value", ["not-a-number", "0", "-5", "nan", "inf", "-inf"]
    )
    def test_get_http_timeout_rejects_invalid_values(self, monkeypatch, bad_value):
        monkeypatch.delenv("DOPPLER_TOKEN", raising=False)
        monkeypatch.setenv("SETTINGS_HTTP_TIMEOUT", bad_value)
        assert net.get_http_timeout() == net.DEFAULT_HTTP_TIMEOUT

    def test_get_post_timeout_default_and_env(self, monkeypatch):
        monkeypatch.delenv("SETTINGS_POST_TIMEOUT", raising=False)
        monkeypatch.delenv("POST_TIMEOUT", raising=False)
        monkeypatch.delenv("DOPPLER_TOKEN", raising=False)
        assert net.get_post_timeout() == net.DEFAULT_POST_TIMEOUT == 60.0

        monkeypatch.setenv("SETTINGS_POST_TIMEOUT", "45")
        assert net.get_post_timeout() == 45.0

    def test_timeout_settings_support_doppler_get_config_and_avoid_bare_shadowing(
        self, monkeypatch
    ):
        import stream_daemon.config as sd_config

        # When DOPPLER_TOKEN is set, Doppler get_config overrides local env.
        monkeypatch.setenv("DOPPLER_TOKEN", "YOUR_DOPPLER_TOKEN")
        monkeypatch.setenv("SETTINGS_HTTP_TIMEOUT", "12")
        monkeypatch.setattr(
            sd_config,
            "get_config",
            lambda section, key, default=None: {
                ("Settings", "http_timeout"): "33",
                ("Settings", "post_timeout"): "75",
            }.get((section, key), default),
        )
        assert net.get_http_timeout() == 33.0
        assert net.get_post_timeout() == 75.0

        # Without DOPPLER_TOKEN, explicit SETTINGS_HTTP_TIMEOUT is not shadowed by bare HTTP_TIMEOUT.
        monkeypatch.delenv("DOPPLER_TOKEN", raising=False)
        monkeypatch.setenv("HTTP_TIMEOUT", "99")
        monkeypatch.setenv("SETTINGS_HTTP_TIMEOUT", "20")
        assert net.get_http_timeout() == 20.0

    def test_redact_secret_from_text_strips_keys_bearer_and_query_strings(self):
        raw_key = _synthetic_google_key()
        raw_secret = "YOUR_TWITCH_TEST_SECRET"
        dev_key = "YOUR_DEV_KEY"
        bearer_tok = _synthetic_bearer_token()
        named_tok = "YOUR_TEST_BEARER_TOKEN"
        msg = (
            f"HttpError 500 requesting https://youtube.googleapis.com/youtube/v3/videos"
            f"?part=snippet&id=abc&key={raw_key}&alt=json\n"
            f"developerKey={dev_key} Authorization: Bearer {bearer_tok} "
            f"secret={raw_secret} token={named_tok}"
        )
        sanitized = net.redact_secret_from_text(msg, raw_key, raw_secret)
        assert raw_key not in sanitized
        assert raw_secret not in sanitized
        assert "key=" not in sanitized
        assert dev_key not in sanitized
        assert "developerKey=[REDACTED]" in sanitized
        assert bearer_tok not in sanitized
        assert "Bearer [REDACTED]" in sanitized
        assert named_tok not in sanitized
        assert "\n" not in sanitized

    def test_redact_query_regex_is_linear_on_repeated_question_marks(self):
        payload = "?" * 20000 + "not_a_key=1"
        started = time.monotonic()
        result = net.redact_secret_from_text(payload)
        elapsed = time.monotonic() - started
        assert result == payload
        assert elapsed < 0.5


class TestBoundedRetry:
    """bounded_retry jittered backoff, retryable filtering, and max_attempts cap."""

    def test_jittered_backoff_within_bounds_and_succeeds(self):
        attempts = 0
        sleeps: list[float] = []

        def flaky():
            nonlocal attempts
            attempts += 1
            if attempts < 3:
                raise TimeoutError("transient timeout")
            return "ok"

        result = net.bounded_retry(
            flaky,
            max_attempts=3,
            base_delay=2.0,
            max_delay=3.0,
            sleep_fn=sleeps.append,
        )

        assert result == "ok"
        assert attempts == 3
        assert len(sleeps) == 2
        # Attempt 0 cap = min(2.0 * 1, 3.0) = 2.0 -> delay in [1.0, 2.0]
        assert 1.0 <= sleeps[0] <= 2.0
        # Attempt 1 cap = min(2.0 * 2, 3.0) = 3.0 -> delay in [1.5, 3.0]
        assert 1.5 <= sleeps[1] <= 3.0

    def test_non_retryable_raises_immediately_without_sleeping(self):
        attempts = 0
        sleeps: list[float] = []

        def bad_request():
            nonlocal attempts
            attempts += 1
            raise ValueError("400 bad request")

        with pytest.raises(ValueError, match="400 bad request"):
            net.bounded_retry(
                bad_request,
                max_attempts=3,
                retryable=lambda exc: isinstance(exc, TimeoutError),
                sleep_fn=sleeps.append,
            )

        assert attempts == 1
        assert sleeps == []

    def test_exhausts_max_attempts_and_reraises_last_error(self):
        attempts = 0
        sleeps: list[float] = []

        def always_times_out():
            nonlocal attempts
            attempts += 1
            raise TimeoutError(f"timeout #{attempts}")

        with pytest.raises(TimeoutError, match="timeout #3"):
            net.bounded_retry(
                always_times_out,
                max_attempts=3,
                base_delay=1.0,
                max_delay=10.0,
                sleep_fn=sleeps.append,
            )

        assert attempts == 3
        assert len(sleeps) == 2

    def test_invalid_retry_params_raise_value_error(self):
        with pytest.raises(ValueError):
            net.bounded_retry(lambda: None, max_attempts=0)
        with pytest.raises(ValueError):
            net.bounded_retry(lambda: None, base_delay=-1.0)
        with pytest.raises(ValueError):
            net.bounded_retry(lambda: None, max_delay=float("nan"))


class TestTwitchTimeoutsAndRetries:
    """TwitchPlatform enable check, last_check_failed, asyncio.wait_for, retries, and redaction."""

    def test_authenticate_respects_explicit_twitch_enable_false(self, monkeypatch):
        monkeypatch.setattr(
            twitch_module,
            "get_config",
            lambda section, key, **kw: "False" if key == "enable" else None,
        )
        monkeypatch.setattr(
            twitch_module,
            "get_bool_config",
            lambda section, key, default=False: False,
        )

        platform = twitch_module.TwitchPlatform()
        assert platform.authenticate() is False
        assert platform.enabled is False

    def test_timeout_closes_client_and_retries_until_success(self, monkeypatch):
        sleeps: list[float] = []
        monkeypatch.setattr(net.time, "sleep", sleeps.append)

        platform = twitch_module.TwitchPlatform()
        platform.enabled = True
        platform.client_id = "YOUR_TWITCH_CLIENT_ID"
        platform.client_secret = "YOUR_TWITCH_TEST_SECRET"
        platform.timeout = 0.05

        closed_clients: list[int] = []
        attempt_counter = 0

        class FakeTwitchClient:
            def __init__(self, idx: int):
                self.idx = idx

            async def get_users(self, logins):
                if self.idx == 1:
                    await asyncio.sleep(0.5)  # Exceeds 0.05s timeout
                yield SimpleNamespace(id="user-42")

            async def get_streams(self, user_id):
                yield SimpleNamespace(
                    type="live",
                    title="Hardening Stream",
                    viewer_count=77,
                    thumbnail_url="https://example.com/{width}x{height}.jpg",
                    game_name="Linux",
                )

            async def close(self):
                closed_clients.append(self.idx)

        async def fake_twitch_factory(client_id, client_secret):
            nonlocal attempt_counter
            attempt_counter += 1
            return FakeTwitchClient(attempt_counter)

        monkeypatch.setattr(twitch_module, "Twitch", fake_twitch_factory)

        is_live, data = platform.is_live("streamer")

        assert is_live is True
        assert data["title"] == "Hardening Stream"
        assert data["viewer_count"] == 77
        assert data["thumbnail_url"] == "https://example.com/1280x720.jpg"
        assert attempt_counter == 2
        assert closed_clients == [1, 2]
        assert len(sleeps) == 1
        assert platform.consecutive_errors == 0
        assert platform.last_check_failed is False

    def test_persistent_timeout_exhausts_retries_closes_clients_and_marks_failed(
        self, monkeypatch
    ):
        sleeps: list[float] = []
        monkeypatch.setattr(net.time, "sleep", sleeps.append)

        platform = twitch_module.TwitchPlatform()
        platform.enabled = True
        platform.client_id = "YOUR_TWITCH_CLIENT_ID"
        platform.client_secret = "YOUR_TWITCH_TEST_SECRET"
        platform.timeout = 0.03

        closed_count = 0
        attempts = 0

        class HangingStreamsClient:
            async def get_users(self, logins):
                yield SimpleNamespace(id="user-42")

            async def get_streams(self, user_id):
                await asyncio.sleep(0.5)
                if False:
                    yield None

            async def close(self):
                nonlocal closed_count
                closed_count += 1

        async def fake_twitch_factory(client_id, client_secret):
            nonlocal attempts
            attempts += 1
            return HangingStreamsClient()

        monkeypatch.setattr(twitch_module, "Twitch", fake_twitch_factory)

        is_live, data = platform.is_live("streamer")

        assert is_live is False
        assert data is None
        assert attempts == 3
        assert closed_count == 3
        assert len(sleeps) == 2
        assert platform.consecutive_errors == 1
        assert platform.last_check_failed is True

        # Entering cooldown also keeps last_check_failed=True without network calls.
        platform.consecutive_errors = platform.max_consecutive_errors
        assert platform.is_live("streamer") == (False, None)
        assert platform.last_check_failed is True
        assert platform.is_live("streamer") == (False, None)
        assert platform.last_check_failed is True

    @pytest.mark.parametrize("status_code", [401, 403, 404])
    def test_non_retryable_client_errors_not_retried_and_secret_not_logged(
        self, monkeypatch, caplog, status_code
    ):
        sleeps: list[float] = []
        monkeypatch.setattr(net.time, "sleep", sleeps.append)

        secret = "YOUR_TWITCH_TEST_SECRET"
        platform = twitch_module.TwitchPlatform()
        platform.enabled = True
        platform.client_id = "YOUR_TWITCH_CLIENT_ID"
        platform.client_secret = secret
        platform.timeout = 1.0

        attempts = 0

        async def fake_twitch_factory(client_id, client_secret):
            nonlocal attempts
            attempts += 1
            raise OSError(f"HTTP {status_code} failed for client_secret={secret}")

        monkeypatch.setattr(twitch_module, "Twitch", fake_twitch_factory)

        with caplog.at_level(logging.DEBUG, logger=twitch_module.__name__):
            is_live, data = platform.is_live("streamer")

        assert is_live is False
        assert data is None
        assert attempts == 1
        assert sleeps == []
        assert platform.last_check_failed is True
        assert secret not in caplog.text

    def test_authenticate_enforces_timeout_and_sanitizes_secret(
        self, monkeypatch, caplog
    ):
        sleeps: list[float] = []
        monkeypatch.setattr(net.time, "sleep", sleeps.append)
        monkeypatch.setattr(
            twitch_module,
            "get_config",
            lambda section, key, **kw: None,
        )

        secret = "YOUR_TWITCH_TEST_SECRET"
        monkeypatch.setattr(
            twitch_module,
            "get_secret",
            lambda section, key, **kw: (
                "YOUR_TWITCH_CLIENT_ID" if key == "client_id" else secret
            ),
        )

        async def failing_twitch(client_id, client_secret):
            raise ValueError(f"401 unauthorized for client_secret={secret}")

        monkeypatch.setattr(twitch_module, "Twitch", failing_twitch)

        platform = twitch_module.TwitchPlatform()
        with caplog.at_level(logging.DEBUG, logger=twitch_module.__name__):
            assert platform.authenticate() is False

        assert platform.enabled is False
        assert sleeps == []
        assert secret not in caplog.text

    def test_authenticate_times_out_when_twitch_hangs(self, monkeypatch, caplog):
        sleeps: list[float] = []
        monkeypatch.setattr(net.time, "sleep", sleeps.append)
        monkeypatch.setattr(
            twitch_module,
            "get_config",
            lambda section, key, **kw: None,
        )

        secret = "YOUR_TWITCH_TEST_SECRET"
        monkeypatch.setattr(
            twitch_module,
            "get_secret",
            lambda section, key, **kw: (
                "YOUR_TWITCH_CLIENT_ID" if key == "client_id" else secret
            ),
        )

        attempts = 0

        async def hanging_twitch(client_id, client_secret):
            nonlocal attempts
            attempts += 1
            await asyncio.sleep(0.5)

        monkeypatch.setattr(twitch_module, "Twitch", hanging_twitch)

        platform = twitch_module.TwitchPlatform()
        platform.timeout = 0.03

        started = time.monotonic()
        with caplog.at_level(logging.ERROR, logger=twitch_module.__name__):
            result = platform.authenticate()
        elapsed = time.monotonic() - started

        assert result is False
        assert platform.enabled is False
        assert attempts == 3
        assert len(sleeps) == 2
        assert elapsed < 0.5
        assert "TimeoutError" in caplog.text
        assert secret not in caplog.text

    def test_retries_on_twitch_backend_and_aiohttp_disconnect_but_not_tls_cert_error(
        self, monkeypatch
    ):
        sleeps: list[float] = []
        monkeypatch.setattr(net.time, "sleep", sleeps.append)

        class TwitchBackendException(Exception):
            pass

        class ServerDisconnectedError(Exception):
            pass

        class ClientConnectorCertificateError(OSError):
            pass

        platform = twitch_module.TwitchPlatform()
        platform.enabled = True
        platform.client_id = "YOUR_TWITCH_CLIENT_ID"
        platform.client_secret = "YOUR_TWITCH_TEST_SECRET"
        platform.timeout = 1.0

        attempts = 0

        class OkClient:
            async def get_users(self, logins):
                yield SimpleNamespace(id="u1")

            async def get_streams(self, user_id):
                if False:
                    yield None

            async def close(self):
                return None

        async def flaky_factory(client_id, client_secret):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise TwitchBackendException("twitch 500 backend error")
            if attempts == 2:
                raise ServerDisconnectedError("server closed connection")
            return OkClient()

        monkeypatch.setattr(twitch_module, "Twitch", flaky_factory)

        is_live, data = platform.is_live("streamer")
        assert is_live is False
        assert data is None
        assert attempts == 3
        assert len(sleeps) == 2
        assert platform.last_check_failed is False

        # TLS certificate errors must never be retried even though they inherit from OSError.
        sleeps.clear()
        cert_attempts = 0

        async def cert_fail_factory(client_id, client_secret):
            nonlocal cert_attempts
            cert_attempts += 1
            raise ClientConnectorCertificateError("bad cert")

        monkeypatch.setattr(twitch_module, "Twitch", cert_fail_factory)
        is_live, data = platform.is_live("streamer")
        assert is_live is False
        assert data is None
        assert cert_attempts == 1
        assert sleeps == []
        assert platform.last_check_failed is True


class TestYouTubeTimeoutsRetriesAndMaxResults:
    """YouTube enable check, httplib2 timeout wiring, retry rules, maxResults=5, and redaction."""

    def test_authenticate_respects_explicit_youtube_enable_false(self, monkeypatch):
        monkeypatch.setattr(
            youtube_module,
            "get_config",
            lambda section, key, **kw: "False" if key == "enable" else None,
        )
        monkeypatch.setattr(
            youtube_module,
            "get_bool_config",
            lambda section, key, default=False: False,
        )

        platform = youtube_module.YouTubePlatform()
        assert platform.authenticate() is False
        assert platform.enabled is False

    def test_authenticate_wires_httplib2_timeout(self, monkeypatch):
        monkeypatch.delenv("DOPPLER_TOKEN", raising=False)
        monkeypatch.setenv("SETTINGS_HTTP_TIMEOUT", "22")
        monkeypatch.setattr(
            youtube_module,
            "get_secret",
            lambda *a, **kw: "YOUR_YOUTUBE_TEST_KEY",
        )
        monkeypatch.setattr(
            youtube_module,
            "get_config",
            lambda section, key, **kw: {
                "username": "@testchannel",
                "channel_id": "UC_TEST_0001",
            }.get(key),
        )

        captured_kwargs = {}

        def fake_build(service, version, **kwargs):
            captured_kwargs.update(kwargs)
            return MagicMock()

        monkeypatch.setattr(youtube_module, "build", fake_build)

        platform = youtube_module.YouTubePlatform()
        assert platform.authenticate() is True
        assert isinstance(captured_kwargs["http"], httplib2.Http)
        assert captured_kwargs["http"].timeout == 22.0

    @pytest.mark.parametrize(
        ("status_code", "reason", "body"),
        [
            (
                403,
                "quotaExceeded",
                b'{"error":{"errors":[{"reason":"quotaExceeded"}]}}',
            ),
            (403, "forbidden", b""),
            (400, "badRequest", b""),
            (401, "unauthorized", b""),
            (404, "notFound", b""),
        ],
    )
    def test_no_retry_on_quota_or_4xx_and_redacts_api_key_in_logs(
        self, monkeypatch, caplog, status_code, reason, body
    ):
        sleeps: list[float] = []
        monkeypatch.setattr(net.time, "sleep", sleeps.append)

        fake_key = _synthetic_google_key()
        exc = _FakeHttpError(
            status_code,
            (
                f"HttpError {status_code} "
                f"https://youtube.googleapis.com/youtube/v3/channels"
                f"?part=contentDetails&key={fake_key} {reason}"
            ),
            body,
        )

        platform = youtube_module.YouTubePlatform()
        platform.enabled = True
        platform.channel_id = "UC_TEST_0001"
        platform.username = "@tester"

        exec_calls = 0

        def fail_execute():
            nonlocal exec_calls
            exec_calls += 1
            raise exc

        fake_client = MagicMock()
        fake_client.channels.return_value.list.return_value.execute.side_effect = (
            fail_execute
        )
        platform.client = fake_client

        with caplog.at_level(logging.DEBUG, logger=youtube_module.__name__):
            is_live, data = platform.is_live()

        assert is_live is False
        assert data is None
        assert exec_calls == 1
        assert sleeps == []
        assert platform.last_check_failed is True
        assert fake_key not in caplog.text
        assert "key=" not in caplog.text

        # When quota was exceeded, subsequent cooldown skips also preserve last_check_failed=True.
        if reason == "quotaExceeded":
            assert platform.is_live() == (False, None)
            assert platform.last_check_failed is True
            assert exec_calls == 1

    @pytest.mark.parametrize(
        "transient_exc",
        [
            _FakeHttpError(503, "HttpError 503 backendError"),
            _FakeHttpError(429, "HttpError 429 tooManyRequests"),
            TimeoutError("socket timed out"),
            httplib2.ServerNotFoundError(
                "Unable to find the server at youtube.googleapis.com"
            ),
            httplib2.HttpLib2Error("transient httplib2 transport failure"),
        ],
    )
    def test_retries_on_503_429_timeout_and_httplib2_transient(
        self, monkeypatch, transient_exc
    ):
        sleeps: list[float] = []
        monkeypatch.setattr(net.time, "sleep", sleeps.append)

        platform = youtube_module.YouTubePlatform()
        platform.enabled = True
        platform.channel_id = "UC_TEST_0001"
        platform.username = "@tester"

        channel_attempts = 0

        def flaky_channels():
            nonlocal channel_attempts
            channel_attempts += 1
            if channel_attempts == 1:
                raise transient_exc
            return {
                "items": [
                    {"contentDetails": {"relatedPlaylists": {"uploads": "UU123"}}}
                ]
            }

        fake_client = MagicMock()
        fake_client.channels.return_value.list.return_value.execute.side_effect = (
            flaky_channels
        )
        fake_client.playlistItems.return_value.list.return_value.execute.return_value = {
            "items": [{"snippet": {"resourceId": {"videoId": "vid0"}}}]
        }
        fake_client.videos.return_value.list.return_value.execute.return_value = {
            "items": [
                {
                    "id": "vid0",
                    "snippet": {"liveBroadcastContent": "none", "title": "Normal VOD"},
                }
            ]
        }
        platform.client = fake_client

        is_live, data = platform.is_live()

        assert is_live is False
        assert data is None
        assert channel_attempts == 2
        assert len(sleeps) == 1
        assert platform.consecutive_errors == 0
        assert platform.last_check_failed is False

    def test_no_retry_on_permanent_httplib2_client_errors(self, monkeypatch):
        sleeps: list[float] = []
        monkeypatch.setattr(net.time, "sleep", sleeps.append)

        platform = youtube_module.YouTubePlatform()
        platform.enabled = True
        platform.channel_id = "UC_TEST_0001"
        platform.username = "@tester"

        exec_calls = 0

        def fail_relative_uri():
            nonlocal exec_calls
            exec_calls += 1
            raise httplib2.RelativeURIError("relative URI not allowed")

        fake_client = MagicMock()
        fake_client.channels.return_value.list.return_value.execute.side_effect = (
            fail_relative_uri
        )
        platform.client = fake_client

        is_live, data = platform.is_live()

        assert is_live is False
        assert data is None
        assert exec_calls == 1
        assert sleeps == []
        assert platform.last_check_failed is True

    def test_max_results_5_finds_live_stream_at_index_2_behind_short(self, monkeypatch):
        sleeps: list[float] = []
        monkeypatch.setattr(net.time, "sleep", sleeps.append)

        platform = youtube_module.YouTubePlatform()
        platform.enabled = True
        platform.channel_id = "UC_TEST_0001"
        platform.username = "@tester"

        fake_client = MagicMock()
        fake_client.channels.return_value.list.return_value.execute.return_value = {
            "items": [{"contentDetails": {"relatedPlaylists": {"uploads": "UU123"}}}]
        }
        fake_client.playlistItems.return_value.list.return_value.execute.return_value = {
            "items": [
                {"snippet": {"resourceId": {"videoId": "short_vid_0"}}},
                {"snippet": {"resourceId": {"videoId": "upcoming_vid_1"}}},
                {"snippet": {"resourceId": {"videoId": "live_vid_2"}}},
                {"snippet": {"resourceId": {"videoId": "ended_vid_3"}}},
                {"snippet": {"resourceId": {"videoId": "old_vid_4"}}},
            ]
        }
        fake_client.videos.return_value.list.return_value.execute.return_value = {
            "items": [
                {
                    "id": "short_vid_0",
                    "snippet": {"liveBroadcastContent": "none", "title": "New Short"},
                },
                {
                    "id": "upcoming_vid_1",
                    "snippet": {
                        "liveBroadcastContent": "upcoming",
                        "title": "Scheduled Stream",
                    },
                    "liveStreamingDetails": {},
                },
                {
                    "id": "live_vid_2",
                    "snippet": {
                        "liveBroadcastContent": "live",
                        "title": "Active Live Stream",
                        "thumbnails": {
                            "high": {"url": "https://img.youtube.com/live.jpg"}
                        },
                    },
                    "liveStreamingDetails": {"concurrentViewers": "321"},
                },
                {
                    "id": "ended_vid_3",
                    "snippet": {
                        "liveBroadcastContent": "live",
                        "title": "Ended Stream",
                    },
                    "liveStreamingDetails": {"actualEndTime": "2026-12-20T00:00:00Z"},
                },
            ]
        }
        platform.client = fake_client

        is_live, data = platform.is_live()

        fake_client.playlistItems.return_value.list.assert_called_once_with(
            part="snippet",
            playlistId="UU123",
            maxResults=5,
        )
        fake_client.videos.return_value.list.assert_called_once_with(
            part="liveStreamingDetails,snippet",
            id="short_vid_0,upcoming_vid_1,live_vid_2,ended_vid_3,old_vid_4",
        )
        assert is_live is True
        assert platform.last_check_failed is False
        assert data == {
            "title": "Active Live Stream",
            "viewer_count": 321,
            "thumbnail_url": "https://img.youtube.com/live.jpg",
            "game_name": None,
        }


class TestKickTimeoutsAndRetries:
    """KickPlatform default timeout, retry on 503/timeout, no retry on 4xx, and OAuth resilience."""

    def test_default_timeout_is_10s_and_retries_on_503_and_timeout(self, monkeypatch):
        monkeypatch.delenv("SETTINGS_HTTP_TIMEOUT", raising=False)
        monkeypatch.delenv("DOPPLER_TOKEN", raising=False)
        sleeps: list[float] = []
        monkeypatch.setattr(net.time, "sleep", sleeps.append)

        platform = kick_module.KickPlatform()
        assert platform.timeout == 10.0
        platform.enabled = True
        platform.use_auth = True
        platform.access_token = "YOUR_TEST_BEARER_TOKEN"

        resp_503 = MagicMock(status_code=503)
        resp_200 = MagicMock(status_code=200)
        resp_200.json.return_value = {
            "data": [
                {
                    "stream_title": "Kick Live",
                    "stream": {
                        "is_live": True,
                        "viewer_count": 42,
                        "thumbnail": "https://kick.example/thumb.jpg",
                    },
                    "category": {"name": "Security"},
                }
            ]
        }

        calls = []

        def fake_get(url, **kwargs):
            calls.append(kwargs.get("timeout"))
            if len(calls) == 1:
                raise requests.Timeout("read timed out")
            if len(calls) == 2:
                return resp_503
            return resp_200

        monkeypatch.setattr(kick_module.requests, "get", fake_get)

        is_live, data = platform.is_live("kickuser")

        assert is_live is True
        assert data["title"] == "Kick Live"
        assert data["viewer_count"] == 42
        assert calls == [10.0, 10.0, 10.0]
        assert len(sleeps) == 2
        assert platform.last_check_failed is False

    @pytest.mark.parametrize("status_code", [400, 401, 403, 404])
    def test_no_retry_on_4xx_in_public_or_authenticated_calls(
        self, monkeypatch, status_code
    ):
        sleeps: list[float] = []
        monkeypatch.setattr(net.time, "sleep", sleeps.append)

        platform = kick_module.KickPlatform()
        platform.enabled = True
        platform.use_auth = False

        calls = 0

        def fake_get(url, **kwargs):
            nonlocal calls
            calls += 1
            resp = MagicMock(status_code=status_code)
            resp.json.return_value = {}
            return resp

        monkeypatch.setattr(kick_module.requests, "get", fake_get)

        is_live, data = platform.is_live("kickuser")

        assert is_live is False
        assert data is None
        assert calls == 1
        assert sleeps == []
        assert platform.last_check_failed is True

    def test_exhausted_503_retries_stops_after_3_attempts(self, monkeypatch):
        sleeps: list[float] = []
        monkeypatch.setattr(net.time, "sleep", sleeps.append)

        platform = kick_module.KickPlatform()
        platform.enabled = True
        platform.use_auth = False

        calls = 0

        def always_503(url, **kwargs):
            nonlocal calls
            calls += 1
            return MagicMock(status_code=503)

        monkeypatch.setattr(kick_module.requests, "get", always_503)

        is_live, data = platform.is_live("kickuser")

        assert is_live is False
        assert data is None
        assert calls == 3
        assert len(sleeps) == 2
        assert platform.last_check_failed is True
        assert platform.consecutive_errors == 1

    def test_authenticated_401_refreshes_with_retry_and_never_falls_back_to_public(
        self, monkeypatch
    ):
        sleeps: list[float] = []
        monkeypatch.setattr(net.time, "sleep", sleeps.append)

        platform = kick_module.KickPlatform()
        platform.enabled = True
        platform.use_auth = True
        platform.client_id = "YOUR_KICK_CLIENT_ID"
        platform.client_secret = "YOUR_KICK_CLIENT_SECRET"
        platform.access_token = "YOUR_OLD_TEST_TOKEN"

        post_calls = []

        def fake_post(url, **kwargs):
            post_calls.append(kwargs.get("timeout"))
            if len(post_calls) == 1:
                return MagicMock(status_code=503)
            ok = MagicMock(status_code=200)
            ok.json.return_value = {"access_token": "YOUR_TEST_BEARER_TOKEN"}
            return ok

        get_auth_headers = []
        resp_200 = MagicMock(status_code=200)
        resp_200.json.return_value = {"data": [{"stream": {"is_live": False}}]}

        def fake_get(url, **kwargs):
            if urlparse(url).hostname != "api.kick.com":
                raise AssertionError("public API must not be called in OAuth mode")
            get_auth_headers.append(kwargs["headers"]["Authorization"])
            if len(get_auth_headers) == 1:
                return MagicMock(status_code=401)
            return resp_200

        monkeypatch.setattr(kick_module.requests, "post", fake_post)
        monkeypatch.setattr(kick_module.requests, "get", fake_get)

        is_live, data = platform.is_live("kickuser")

        assert (is_live, data) == (False, None)
        assert platform.last_check_failed is False
        assert platform.consecutive_errors == 0
        assert platform.access_token == "YOUR_TEST_BEARER_TOKEN"
        assert len(post_calls) == 2
        assert len(sleeps) == 1
        assert get_auth_headers == [
            "Bearer YOUR_OLD_TEST_TOKEN",
            "Bearer YOUR_TEST_BEARER_TOKEN",
        ]


class TestPublisherBoundedTimeout:
    """publisher.post_to_social_async bounds slow workers, caps in-flight slots, and reconciles late results."""

    @pytest.fixture(autouse=True)
    def reset_publisher(self):
        publisher._reset_publisher_state(wait=True)
        yield
        publisher._reset_publisher_state(wait=True)

    def test_returns_completed_platforms_and_reconciles_late_post(
        self, monkeypatch, caplog
    ):
        release_stuck = threading.Event()
        late_done = threading.Event()
        late_results: dict[str, str] = {}

        class FastSocial:
            name = "Mastodon"

            def post(self, message, **kwargs):
                return "masto-123"

        class StuckSocial:
            name = "SlowNet"

            def post(self, message, **kwargs):
                release_stuck.wait(timeout=5.0)
                return "slow-late-999"

        monkeypatch.setattr(
            publisher,
            "get_message_for_stream",
            lambda **kwargs: "Live now!",
        )

        ai_gen = MagicMock(enabled=False)
        started = time.monotonic()

        try:
            with caplog.at_level(logging.WARNING, logger=publisher.__name__):
                results = publisher.post_to_social_async(
                    enabled_social=[FastSocial(), StuckSocial()],
                    ai_generator=ai_gen,
                    is_stream_start=True,
                    platform_name="Twitch",
                    username="tester",
                    title="Stream Title",
                    url="https://twitch.tv/tester",
                    fallback_messages=["Live!"],
                    timeout=0.15,
                    late_results=late_results,
                )
            elapsed = time.monotonic() - started

            assert elapsed < 1.5
            assert results["Mastodon"] == "masto-123"
            assert results["SlowNet"] is None
            assert "SlowNet" in caplog.text

            # Now let the already in-flight SlowNet post finish and verify late reconciliation
            with publisher._STATE_LOCK:
                in_flight = publisher._IN_FLIGHT_PLATFORMS.get("SlowNet")
            assert in_flight is not None
            in_flight.add_done_callback(lambda _fut: late_done.set())

            release_stuck.set()
            assert late_done.wait(timeout=2.0)

            # Wait briefly for callback to populate late_results and clear in-flight slot
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                with publisher._STATE_LOCK:
                    slot_cleared = "SlowNet" not in publisher._IN_FLIGHT_PLATFORMS
                    has_late = "SlowNet" in late_results
                if slot_cleared and has_late:
                    break
                time.sleep(0.01)

            assert late_results == {"SlowNet": "slow-late-999"}
            assert "slow-late-999" in caplog.text
            with publisher._STATE_LOCK:
                assert "SlowNet" not in publisher._IN_FLIGHT_PLATFORMS

            # Reconcile into daemon state (matching status updated; unrelated untouched)
            last_live_post_ids = {"Mastodon": "masto-123"}
            twitch_status = StreamStatus(
                platform_name="Twitch",
                username="tester",
                state=StreamState.LIVE,
                title="Stream Title",
                last_post_ids={"Mastodon": "masto-123"},
            )
            youtube_status = StreamStatus(
                platform_name="YouTube",
                username="other",
                state=StreamState.LIVE,
                title="Other Stream",
                last_post_ids={"Mastodon": "masto-other"},
            )
            stream_statuses = {
                "Twitch/tester": twitch_status,
                "YouTube/other": youtube_status,
            }

            reconciled = publisher.reconcile_late_results(
                last_live_post_ids,
                stream_statuses,
                late_results=late_results,
            )

            assert reconciled == {"SlowNet": "slow-late-999"}
            assert last_live_post_ids == {
                "Mastodon": "masto-123",
                "SlowNet": "slow-late-999",
            }
            assert twitch_status.last_post_ids == {
                "Mastodon": "masto-123",
                "SlowNet": "slow-late-999",
            }
            assert youtube_status.last_post_ids == {"Mastodon": "masto-other"}
            assert late_results == {}
            # Subsequent drain is idempotent and empty
            assert (
                publisher.reconcile_late_results(last_live_post_ids, stream_statuses)
                == {}
            )
        finally:
            release_stuck.set()

    def test_reconcile_late_results_combined_mode_and_ignores_stream_end(
        self, monkeypatch
    ):
        release_combined = threading.Event()
        release_end = threading.Event()

        class DelayedCombinedSocial:
            name = "Bluesky"

            def post(self, message, **kwargs):
                release_combined.wait(timeout=5.0)
                return "bsky-combined-42"

        class DelayedEndSocial:
            name = "Bluesky"

            def post(self, message, **kwargs):
                release_end.wait(timeout=5.0)
                return "bsky-end-99"

        monkeypatch.setattr(
            publisher,
            "get_message_for_stream",
            lambda **kwargs: "Announcement!",
        )
        ai_gen = MagicMock(enabled=False)

        try:
            # 1. Combined live announcement times out then completes late
            res = publisher.post_to_social_async(
                enabled_social=[DelayedCombinedSocial()],
                ai_generator=ai_gen,
                is_stream_start=True,
                platform_name="Twitch, YouTube",
                username="tester",
                title="Combined Live",
                url="https://twitch.tv/tester",
                fallback_messages=["Live!"],
                timeout=0.05,
            )
            assert res == {"Bluesky": None}

            with publisher._STATE_LOCK:
                in_flight = publisher._IN_FLIGHT_PLATFORMS.get("Bluesky")
            release_combined.set()
            if in_flight is not None:
                in_flight.result(timeout=2.0)

            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                with publisher._STATE_LOCK:
                    if (
                        "Bluesky" not in publisher._IN_FLIGHT_PLATFORMS
                        and publisher._PENDING_LATE_RESULTS
                    ):
                        break
                time.sleep(0.01)

            last_live_post_ids: dict[str, str] = {}
            twitch_status = StreamStatus(
                platform_name="Twitch", username="tester", state=StreamState.LIVE
            )
            youtube_status = StreamStatus(
                platform_name="YouTube", username="@ytchan", state=StreamState.LIVE
            )
            kick_status = StreamStatus(
                platform_name="Kick", username="kicker", state=StreamState.OFFLINE
            )
            statuses = {
                "Twitch/tester": twitch_status,
                "YouTube/@ytchan": youtube_status,
                "Kick/kicker": kick_status,
            }

            reconciled = publisher.reconcile_late_results(last_live_post_ids, statuses)
            assert reconciled == {"Bluesky": "bsky-combined-42"}
            assert last_live_post_ids == {"Bluesky": "bsky-combined-42"}
            assert twitch_status.last_post_ids == {"Bluesky": "bsky-combined-42"}
            assert youtube_status.last_post_ids == {"Bluesky": "bsky-combined-42"}
            assert kick_status.last_post_ids == {}

            # 2. Stream-end late publish must NOT overwrite live thread root IDs
            end_res = publisher.post_to_social_async(
                enabled_social=[DelayedEndSocial()],
                ai_generator=ai_gen,
                is_stream_start=False,
                platform_name="Twitch",
                username="tester",
                title="Stream Ended",
                url="",
                fallback_messages=["Ended!"],
                timeout=0.05,
            )
            assert end_res == {"Bluesky": None}

            with publisher._STATE_LOCK:
                in_flight_end = publisher._IN_FLIGHT_PLATFORMS.get("Bluesky")
            release_end.set()
            if in_flight_end is not None:
                in_flight_end.result(timeout=2.0)

            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                with publisher._STATE_LOCK:
                    if (
                        "Bluesky" not in publisher._IN_FLIGHT_PLATFORMS
                        and publisher._PENDING_LATE_RESULTS
                    ):
                        break
                time.sleep(0.01)

            end_reconciled = publisher.reconcile_late_results(
                last_live_post_ids, statuses
            )
            assert end_reconciled == {}
            assert last_live_post_ids == {"Bluesky": "bsky-combined-42"}
            assert twitch_status.last_post_ids == {"Bluesky": "bsky-combined-42"}
        finally:
            release_combined.set()
            release_end.set()

    def test_reconcile_late_results_same_platform_combined_mode(self, monkeypatch):
        release_combined = threading.Event()

        class DelayedCombinedSocial:
            name = "Bluesky"

            def post(self, message, **kwargs):
                release_combined.wait(timeout=5.0)
                return "bsky-multi-twitch-77"

        monkeypatch.setattr(
            publisher,
            "get_message_for_stream",
            lambda **kwargs: "Announcement!",
        )
        ai_gen = MagicMock(enabled=False)

        try:
            res = publisher.post_to_social_async(
                enabled_social=[DelayedCombinedSocial()],
                ai_generator=ai_gen,
                is_stream_start=True,
                platform_name="Twitch, Twitch",
                username="streamer_one",
                title="Combined Twitch Live",
                url="https://twitch.tv/streamer_one",
                fallback_messages=["Live!"],
                timeout=0.05,
            )
            assert res == {"Bluesky": None}

            with publisher._STATE_LOCK:
                in_flight = publisher._IN_FLIGHT_PLATFORMS.get("Bluesky")
            release_combined.set()
            if in_flight is not None:
                in_flight.result(timeout=2.0)

            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                with publisher._STATE_LOCK:
                    if (
                        "Bluesky" not in publisher._IN_FLIGHT_PLATFORMS
                        and publisher._PENDING_LATE_RESULTS
                    ):
                        break
                time.sleep(0.01)

            last_live_post_ids: dict[str, str] = {}
            twitch_one = StreamStatus(
                platform_name="Twitch",
                username="streamer_one",
                state=StreamState.LIVE,
            )
            twitch_two = StreamStatus(
                platform_name="Twitch",
                username="streamer_two",
                state=StreamState.LIVE,
            )
            youtube_status = StreamStatus(
                platform_name="YouTube",
                username="@ytchan",
                state=StreamState.OFFLINE,
            )
            statuses = {
                "Twitch/streamer_one": twitch_one,
                "Twitch/streamer_two": twitch_two,
                "YouTube/@ytchan": youtube_status,
            }

            reconciled = publisher.reconcile_late_results(last_live_post_ids, statuses)
            assert reconciled == {"Bluesky": "bsky-multi-twitch-77"}
            assert last_live_post_ids == {"Bluesky": "bsky-multi-twitch-77"}
            assert twitch_one.last_post_ids == {"Bluesky": "bsky-multi-twitch-77"}
            assert twitch_two.last_post_ids == {"Bluesky": "bsky-multi-twitch-77"}
            assert youtube_status.last_post_ids == {}
        finally:
            release_combined.set()

    def test_repeated_timeouts_do_not_accumulate_stuck_threads(
        self, monkeypatch, caplog
    ):
        release_stuck = threading.Event()
        entered_stuck_post = threading.Event()
        stuck_calls = 0
        stuck_lock = threading.Lock()
        healthy_calls = 0

        class HealthySocial:
            name = "Mastodon"

            def post(self, message, **kwargs):
                nonlocal healthy_calls
                healthy_calls += 1
                return f"masto-{healthy_calls}"

        class StuckSocial:
            name = "StuckNet"

            def post(self, message, **kwargs):
                nonlocal stuck_calls
                with stuck_lock:
                    stuck_calls += 1
                entered_stuck_post.set()
                release_stuck.wait(timeout=5.0)
                return "stuck-id"

        monkeypatch.setattr(
            publisher,
            "get_message_for_stream",
            lambda **kwargs: "Live now!",
        )
        ai_gen = MagicMock(enabled=False)

        try:
            with caplog.at_level(logging.WARNING, logger=publisher.__name__):
                res1 = publisher.post_to_social_async(
                    enabled_social=[HealthySocial(), StuckSocial()],
                    ai_generator=ai_gen,
                    is_stream_start=True,
                    platform_name="Twitch",
                    username="tester",
                    title="Stream 1",
                    url="https://twitch.tv/tester",
                    fallback_messages=["Live!"],
                    timeout=0.1,
                )
                assert entered_stuck_post.wait(timeout=1.0)

                res2 = publisher.post_to_social_async(
                    enabled_social=[HealthySocial(), StuckSocial()],
                    ai_generator=ai_gen,
                    is_stream_start=True,
                    platform_name="Twitch",
                    username="tester",
                    title="Stream 2",
                    url="https://twitch.tv/tester",
                    fallback_messages=["Live!"],
                    timeout=0.1,
                )
                res3 = publisher.post_to_social_async(
                    enabled_social=[HealthySocial(), StuckSocial()],
                    ai_generator=ai_gen,
                    is_stream_start=True,
                    platform_name="Twitch",
                    username="tester",
                    title="Stream 3",
                    url="https://twitch.tv/tester",
                    fallback_messages=["Live!"],
                    timeout=0.1,
                )

            assert res1 == {"Mastodon": "masto-1", "StuckNet": None}
            assert res2 == {"Mastodon": "masto-2", "StuckNet": None}
            assert res3 == {"Mastodon": "masto-3", "StuckNet": None}
            # Only 1 worker ever entered StuckSocial.post across 3 consecutive calls
            assert stuck_calls == 1
            assert healthy_calls == 3
            assert "previous publish worker is still in flight" in caplog.text
        finally:
            release_stuck.set()

    def test_slow_message_generation_aborts_before_calling_post(
        self, monkeypatch, caplog
    ):
        release_llm = threading.Event()
        llm_started = threading.Event()
        post_called = threading.Event()

        def slow_message_gen(**kwargs):
            llm_started.set()
            release_llm.wait(timeout=5.0)
            return "Too-late AI message"

        class GuardedSocial:
            name = "Discord"

            def post(self, message, **kwargs):
                post_called.set()
                return "discord-should-not-post"

        monkeypatch.setattr(publisher, "get_message_for_stream", slow_message_gen)
        ai_gen = MagicMock(enabled=True)

        try:
            with caplog.at_level(logging.WARNING, logger=publisher.__name__):
                results = publisher.post_to_social_async(
                    enabled_social=[GuardedSocial()],
                    ai_generator=ai_gen,
                    is_stream_start=True,
                    platform_name="Twitch",
                    username="tester",
                    title="Stream Title",
                    url="https://twitch.tv/tester",
                    fallback_messages=["Live!"],
                    timeout=0.1,
                )
                assert llm_started.wait(timeout=1.0)
                assert results == {"Discord": None}

                # Release the slow message generator after deadline has expired
                with publisher._STATE_LOCK:
                    in_flight = publisher._IN_FLIGHT_PLATFORMS.get("Discord")
                release_llm.set()
                if in_flight is not None:
                    in_flight.result(timeout=2.0)

            assert not post_called.is_set()
            assert "publish deadline expired during message generation" in caplog.text
        finally:
            release_llm.set()

    def test_monotonic_deadline_aborts_post_before_deadline_event_is_set(
        self, monkeypatch, caplog
    ):
        """Even if the caller has not set deadline_expired yet, elapsed monotonic time aborts social.post()."""
        post_called = threading.Event()

        def slow_message_gen(**kwargs):
            time.sleep(0.12)
            return "Generated past monotonic deadline"

        class GuardedSocial:
            name = "Discord"

            def post(self, message, **kwargs):
                post_called.set()
                return "discord-late-post"

        # Wait for futures WITHOUT raising TimeoutError so deadline_expired stays unset.
        def no_timeout_as_completed(fs, timeout=None):
            for fut in fs:
                fut.result(timeout=2.0)
                yield fut

        monkeypatch.setattr(publisher, "get_message_for_stream", slow_message_gen)
        monkeypatch.setattr(publisher, "as_completed", no_timeout_as_completed)
        ai_gen = MagicMock(enabled=True)

        with caplog.at_level(logging.WARNING, logger=publisher.__name__):
            results = publisher.post_to_social_async(
                enabled_social=[GuardedSocial()],
                ai_generator=ai_gen,
                is_stream_start=True,
                platform_name="Twitch",
                username="tester",
                title="Stream Title",
                url="https://twitch.tv/tester",
                fallback_messages=["Live!"],
                timeout=0.05,
            )

        assert results == {"Discord": None}
        assert not post_called.is_set()
        assert "publish deadline expired during message generation" in caplog.text

    def test_empty_enabled_social_returns_empty_dict(self):
        ai_gen = MagicMock(enabled=False)
        results = publisher.post_to_social_async(
            enabled_social=[],
            ai_generator=ai_gen,
            is_stream_start=True,
            platform_name="Twitch",
            username="tester",
            title="Stream Title",
            url="https://twitch.tv/tester",
            fallback_messages=["Live!"],
        )
        assert results == {}

    def test_uses_settings_post_timeout_when_timeout_not_passed(self, monkeypatch):
        observed_timeout = {}

        def fake_get_post_timeout():
            observed_timeout["called"] = True
            return 0.15

        monkeypatch.setattr(publisher, "get_post_timeout", fake_get_post_timeout)
        monkeypatch.setattr(
            publisher,
            "get_message_for_stream",
            lambda **kwargs: "Live now!",
        )

        class FastSocial:
            name = "Bluesky"

            def post(self, message, **kwargs):
                return "bsky-456"

        results = publisher.post_to_social_async(
            enabled_social=[FastSocial()],
            ai_generator=MagicMock(enabled=False),
            is_stream_start=True,
            platform_name="Twitch",
            username="tester",
            title="Stream Title",
            url="https://twitch.tv/tester",
            fallback_messages=["Live!"],
        )

        assert observed_timeout.get("called") is True
        assert results == {"Bluesky": "bsky-456"}
