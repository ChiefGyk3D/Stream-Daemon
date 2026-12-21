"""Unit tests for fail-closed startup, Doppler boot retries, and Kick OAuth/public API handling.

Covers regression cases for ChiefGyk3D/Stream-Daemon#359:
- Doppler configured + unreachable at startup fails closed after bounded retries.
- Explicitly enabled streaming or social platforms failing auth at startup fail closed.
- Streaming platform secrets are validated in preflight when enabled.
- Kick authenticate() never masks placeholder credentials, Doppler outages, or OAuth errors
  with a silent public API fallback.
- Kick _check_authenticated() refreshes expired OAuth tokens once on HTTP 401.
- Kick _check_public() logs warnings and increments consecutive_errors on non-200 responses.
"""

import importlib.util
import logging
from pathlib import Path
from unittest.mock import MagicMock
from urllib.parse import urlparse

import pytest
import requests
from hypeman_social.config.secrets import reset_secret_cache

from stream_daemon.config import preflight
from stream_daemon.config.preflight import Finding, Reason
from stream_daemon.models import StreamState, StreamStatus
from stream_daemon.platforms.streaming.kick import KickPlatform
from stream_daemon.platforms.streaming.twitch import TwitchPlatform
from stream_daemon.platforms.streaming.youtube import YouTubePlatform

REAL = "k3Jd9sLq2VxP7mTz"
REAL_DOPPLER = "dp.st.prd.k3Jd9sLq2VxP7mTz"

ENV_VARS = [
    "DOPPLER_TOKEN",
    "DOPPLER_STARTUP_RETRIES",
    "DOPPLER_STARTUP_RETRY_DELAY",
    "SECRETS_MANAGER",
    "SECRETS_VAULT_TOKEN",
    "SECRETS_DOPPLER_KICK_SECRET_NAME",
    "TWITCH_ENABLE",
    "TWITCH_CLIENT_ID",
    "TWITCH_CLIENT_SECRET",
    "TWITCH_USERNAME",
    "TWITCH_USERNAMES",
    "YOUTUBE_ENABLE",
    "YOUTUBE_API_KEY",
    "YOUTUBE_USERNAME",
    "YOUTUBE_USERNAMES",
    "YOUTUBE_CHANNEL_ID",
    "KICK_ENABLE",
    "KICK_CLIENT_ID",
    "KICK_CLIENT_SECRET",
    "KICK_USERNAME",
    "MASTODON_ENABLE_POSTING",
    "MASTODON_ACCESS_TOKEN",
    "BLUESKY_ENABLE_POSTING",
    "BLUESKY_APP_PASSWORD",
    "DISCORD_ENABLE_POSTING",
    "DISCORD_WEBHOOK_URL",
    "MATRIX_ENABLE_POSTING",
    "MATRIX_PASSWORD",
    "MATRIX_ACCESS_TOKEN",
    "LLM_ENABLE",
    "LLM_PROVIDER",
    "LLM_FALLBACK_PROVIDER",
    "LLM_GEMINI_API_KEY",
    "GEMINI_API_KEY",
]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    reset_secret_cache()
    for name in ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SECRETS_MANAGER", "none")
    yield
    reset_secret_cache()


def _load_main_module(monkeypatch):
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **kw: False)
    path = Path(__file__).parent.parent / "stream-daemon.py"
    spec = importlib.util.spec_from_file_location("stream_daemon_entry", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _make_response(status_code: int, json_data: dict | None = None):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = json_data if json_data is not None else {}
    return resp


class TestDopplerStartupFailClosed:
    """Doppler configured + unreachable must fail closed instead of booting degraded."""

    def test_doppler_unreachable_retries_and_fails_closed(self, monkeypatch, caplog):
        monkeypatch.setenv("DOPPLER_TOKEN", REAL_DOPPLER)

        fetch_calls = []
        reset_calls = []
        sleeps = []

        def fake_fetch():
            fetch_calls.append(1)
            return {}

        def fake_reset():
            reset_calls.append(1)

        monkeypatch.setattr(preflight, "_doppler_project_values", fake_fetch)
        monkeypatch.setattr(preflight, "reset_secret_cache", fake_reset)

        with caplog.at_level(logging.WARNING):
            findings = preflight.check_required_secrets(
                doppler_attempts=3,
                doppler_retry_delay=1.5,
                sleep_fn=sleeps.append,
            )

        assert findings == [Finding("DOPPLER_TOKEN", Reason.UNREACHABLE)]
        assert len(fetch_calls) == 3
        assert len(reset_calls) == 3
        assert sleeps == [1.5, 3.0]
        assert REAL_DOPPLER not in caplog.text

    def test_doppler_recovers_on_retry(self, monkeypatch):
        monkeypatch.setenv("DOPPLER_TOKEN", REAL_DOPPLER)

        attempts = {"count": 0}
        sleeps = []

        def fake_fetch():
            attempts["count"] += 1
            if attempts["count"] < 2:
                return {}
            return {"TWITCH_CLIENT_ID": REAL, "TWITCH_CLIENT_SECRET": REAL}

        reset_calls = []
        monkeypatch.setattr(preflight, "_doppler_project_values", fake_fetch)
        monkeypatch.setattr(
            preflight, "reset_secret_cache", lambda: reset_calls.append(1)
        )

        findings = preflight.check_required_secrets(
            doppler_attempts=3,
            doppler_retry_delay=0.5,
            sleep_fn=sleeps.append,
        )

        assert findings == []
        assert attempts["count"] == 2
        assert len(reset_calls) == 1
        assert sleeps == [0.5]

    def test_enforce_exits_nonzero_when_doppler_unreachable(self, monkeypatch, caplog):
        monkeypatch.setenv("DOPPLER_TOKEN", REAL_DOPPLER)
        monkeypatch.setenv("DOPPLER_STARTUP_RETRIES", "2")
        monkeypatch.setenv("DOPPLER_STARTUP_RETRY_DELAY", "0")
        monkeypatch.setattr(preflight, "_doppler_project_values", dict)
        monkeypatch.setattr(preflight, "reset_secret_cache", lambda: None)

        with caplog.at_level(logging.ERROR), pytest.raises(SystemExit) as exc:
            preflight.enforce_required_secrets()

        assert exc.value.code == 1
        assert "DOPPLER_TOKEN" in caplog.text
        assert REAL_DOPPLER not in caplog.text

    def test_secrets_manager_doppler_without_token_fails_closed(self, monkeypatch):
        monkeypatch.setenv("SECRETS_MANAGER", "doppler")
        findings = preflight.check_required_secrets()
        assert findings == [Finding("DOPPLER_TOKEN", Reason.MISSING)]

    def test_whitespace_only_doppler_token_fails_closed(self, monkeypatch):
        monkeypatch.setenv("DOPPLER_TOKEN", "   ")
        findings = preflight.check_required_secrets()
        assert findings == [Finding("DOPPLER_TOKEN", Reason.UNUSABLE)]
        assert preflight.ensure_doppler_loaded(max_attempts=1, retry_delay=0) is False


class TestStreamingPreflightSecrets:
    """Enabled streaming platforms validate required secrets in preflight."""

    def test_twitch_enabled_missing_secrets_fails(self, monkeypatch):
        monkeypatch.setenv("TWITCH_ENABLE", "True")
        findings = preflight.check_required_secrets()
        assert findings == [
            Finding("TWITCH_CLIENT_ID", Reason.MISSING),
            Finding("TWITCH_CLIENT_SECRET", Reason.MISSING),
        ]

    def test_twitch_enabled_placeholder_fails_and_real_passes(self, monkeypatch):
        monkeypatch.setenv("TWITCH_ENABLE", "True")
        monkeypatch.setenv("TWITCH_CLIENT_ID", "YOUR_TWITCH_CLIENT_ID")
        monkeypatch.setenv("TWITCH_CLIENT_SECRET", REAL)
        findings = preflight.check_required_secrets()
        assert findings == [Finding("TWITCH_CLIENT_ID", Reason.PLACEHOLDER)]

        monkeypatch.setenv("TWITCH_CLIENT_ID", REAL)
        assert preflight.check_required_secrets() == []

    def test_youtube_enabled_missing_or_placeholder_fails(self, monkeypatch):
        monkeypatch.setenv("YOUTUBE_ENABLE", "True")
        assert preflight.check_required_secrets() == [
            Finding("YOUTUBE_API_KEY", Reason.MISSING)
        ]

        monkeypatch.setenv("YOUTUBE_API_KEY", "your_youtube_api_key")
        assert preflight.check_required_secrets() == [
            Finding("YOUTUBE_API_KEY", Reason.PLACEHOLDER)
        ]

        monkeypatch.setenv("YOUTUBE_API_KEY", REAL)
        assert preflight.check_required_secrets() == []

    def test_kick_enabled_allows_unconfigured_public_api_but_rejects_placeholder_or_half_pair(
        self, monkeypatch
    ):
        monkeypatch.setenv("KICK_ENABLE", "True")
        assert preflight.check_required_secrets() == []

        monkeypatch.setenv("KICK_CLIENT_ID", "YOUR_KICK_CLIENT_ID")
        assert preflight.check_required_secrets() == [
            Finding("KICK_CLIENT_ID", Reason.PLACEHOLDER)
        ]

        monkeypatch.setenv("KICK_CLIENT_ID", REAL)
        assert preflight.check_required_secrets() == [
            Finding("KICK_CLIENT_SECRET", Reason.MISSING)
        ]

        monkeypatch.setenv("KICK_CLIENT_SECRET", REAL)
        assert preflight.check_required_secrets() == []

    def test_disabled_streaming_placeholder_is_ignored(self, monkeypatch):
        monkeypatch.setenv("TWITCH_CLIENT_ID", "your_twitch_client_id")
        monkeypatch.setenv("YOUTUBE_API_KEY", "your_youtube_key")
        monkeypatch.setenv("KICK_CLIENT_ID", "your_kick_client_id")
        assert preflight.check_required_secrets() == []

    def test_kick_doppler_uppercase_placeholder_detected_in_preflight(
        self, monkeypatch
    ):
        monkeypatch.setenv("DOPPLER_TOKEN", REAL_DOPPLER)
        monkeypatch.setenv("KICK_ENABLE", "True")
        doppler_values = {"KICK_CLIENT_ID": "YOUR_KICK_CLIENT_ID"}
        monkeypatch.setattr(
            preflight, "_doppler_project_values", lambda: doppler_values
        )
        monkeypatch.setattr(
            "hypeman_social.config.secrets._doppler_project_values",
            lambda: doppler_values,
        )

        assert preflight.check_required_secrets(
            doppler_attempts=1, doppler_retry_delay=0
        ) == [Finding("KICK_CLIENT_ID", Reason.PLACEHOLDER)]

    def test_kick_doppler_custom_prefix_uppercase_placeholder_detected_in_preflight(
        self, monkeypatch
    ):
        monkeypatch.setenv("DOPPLER_TOKEN", REAL_DOPPLER)
        monkeypatch.setenv("KICK_ENABLE", "True")
        monkeypatch.setenv("SECRETS_DOPPLER_KICK_SECRET_NAME", "kick_prod")
        doppler_values = {"KICK_PROD_CLIENT_ID": "YOUR_KICK_CLIENT_ID"}
        monkeypatch.setattr(
            preflight, "_doppler_project_values", lambda: doppler_values
        )
        monkeypatch.setattr(
            "hypeman_social.config.secrets._doppler_project_values",
            lambda: doppler_values,
        )

        assert preflight.check_required_secrets(
            doppler_attempts=1, doppler_retry_delay=0
        ) == [Finding("KICK_CLIENT_ID", Reason.PLACEHOLDER)]


class TestMainStartupFailClosed:
    """stream-daemon.py must exit non-zero if any enabled platform fails startup auth."""

    def _stub_platform(self, name: str, auth_result: bool, **attrs):
        class _Stub:
            def __init__(self):
                self.name = name
                self.enabled = False
                for key, val in attrs.items():
                    setattr(self, key, val)

            def authenticate(self):
                self.enabled = auth_result
                return auth_result

        return _Stub

    def test_enabled_streaming_auth_failure_exits_instead_of_running_degraded(
        self, monkeypatch, caplog
    ):
        module = _load_main_module(monkeypatch)
        monkeypatch.setenv("TWITCH_ENABLE", "True")
        monkeypatch.setenv("KICK_ENABLE", "True")

        monkeypatch.setattr(module, "enforce_required_secrets", lambda: None)
        monkeypatch.setattr(
            module, "TwitchPlatform", self._stub_platform("Twitch", False)
        )
        monkeypatch.setattr(
            module, "YouTubePlatform", self._stub_platform("YouTube", False)
        )
        monkeypatch.setattr(module, "KickPlatform", self._stub_platform("Kick", True))

        with caplog.at_level(logging.ERROR), pytest.raises(SystemExit) as exc:
            module.main()

        assert exc.value.code == 1
        assert "Twitch" in caplog.text

    def test_implicit_twitch_with_credentials_fails_closed_on_auth_error(
        self, monkeypatch, caplog
    ):
        module = _load_main_module(monkeypatch)
        monkeypatch.setenv("TWITCH_CLIENT_ID", REAL)
        monkeypatch.setenv("TWITCH_CLIENT_SECRET", REAL)
        monkeypatch.setenv("KICK_ENABLE", "True")

        monkeypatch.setattr(module, "enforce_required_secrets", lambda: None)
        # authenticate() fails before populating client_id/client_secret on instance.
        monkeypatch.setattr(
            module,
            "TwitchPlatform",
            self._stub_platform("Twitch", False, client_id=None, client_secret=None),
        )
        monkeypatch.setattr(
            module, "YouTubePlatform", self._stub_platform("YouTube", False)
        )
        monkeypatch.setattr(module, "KickPlatform", self._stub_platform("Kick", True))

        with caplog.at_level(logging.ERROR), pytest.raises(SystemExit) as exc:
            module.main()

        assert exc.value.code == 1
        assert "Twitch" in caplog.text

    def test_implicit_twitch_with_username_fails_closed_before_attr_assignment(
        self, monkeypatch, caplog
    ):
        module = _load_main_module(monkeypatch)
        monkeypatch.setenv("TWITCH_USERNAME", "real_streamer")
        monkeypatch.setenv("KICK_ENABLE", "True")

        monkeypatch.setattr(module, "enforce_required_secrets", lambda: None)
        monkeypatch.setattr(
            module,
            "TwitchPlatform",
            self._stub_platform("Twitch", False, client_id=None, client_secret=None),
        )
        monkeypatch.setattr(
            module, "YouTubePlatform", self._stub_platform("YouTube", False)
        )
        monkeypatch.setattr(module, "KickPlatform", self._stub_platform("Kick", True))

        with caplog.at_level(logging.ERROR), pytest.raises(SystemExit) as exc:
            module.main()

        assert exc.value.code == 1
        assert "Twitch" in caplog.text

    def test_implicit_youtube_with_credentials_fails_closed_on_auth_error(
        self, monkeypatch, caplog
    ):
        module = _load_main_module(monkeypatch)
        monkeypatch.setenv("KICK_ENABLE", "True")
        monkeypatch.setenv("YOUTUBE_API_KEY", REAL)

        monkeypatch.setattr(module, "enforce_required_secrets", lambda: None)
        monkeypatch.setattr(
            module, "TwitchPlatform", self._stub_platform("Twitch", False)
        )
        # authenticate() fails before assigning username on instance.
        monkeypatch.setattr(
            module,
            "YouTubePlatform",
            self._stub_platform("YouTube", False, username=None),
        )
        monkeypatch.setattr(module, "KickPlatform", self._stub_platform("Kick", True))

        with caplog.at_level(logging.ERROR), pytest.raises(SystemExit) as exc:
            module.main()

        assert exc.value.code == 1
        assert "YouTube" in caplog.text

    @pytest.mark.parametrize(
        ("env_var", "value"),
        [
            ("YOUTUBE_USERNAME", "@real_channel"),
            ("YOUTUBE_USERNAMES", "@channel_one,@channel_two"),
        ],
    )
    def test_implicit_youtube_with_username_and_no_api_key_fails_closed(
        self, monkeypatch, caplog, env_var, value
    ):
        module = _load_main_module(monkeypatch)
        monkeypatch.setenv("KICK_ENABLE", "True")
        monkeypatch.setenv(env_var, value)

        monkeypatch.setattr(module, "enforce_required_secrets", lambda: None)
        monkeypatch.setattr(
            module, "TwitchPlatform", self._stub_platform("Twitch", False)
        )
        monkeypatch.setattr(
            module,
            "YouTubePlatform",
            self._stub_platform("YouTube", False, username=None),
        )
        monkeypatch.setattr(module, "KickPlatform", self._stub_platform("Kick", True))

        with caplog.at_level(logging.ERROR), pytest.raises(SystemExit) as exc:
            module.main()

        assert exc.value.code == 1
        assert "YouTube" in caplog.text

    @pytest.mark.parametrize(
        "username",
        [
            "your_youtube_username",
            "@your_youtube_username",
            "@YourChannelHandle",
            "YourChannelHandle",
            "   ",
            "@",
        ],
    )
    def test_placeholder_youtube_username_does_not_mark_youtube_expected(
        self, monkeypatch, username
    ):
        module = _load_main_module(monkeypatch)
        monkeypatch.setenv("YOUTUBE_USERNAME", username)
        monkeypatch.setenv("KICK_ENABLE", "True")

        assert module._is_streaming_platform_expected(YouTubePlatform()) is False

    @pytest.mark.parametrize(
        "username",
        [
            "@real_channel",
            "@yourrealchannel",
        ],
    )
    def test_real_youtube_username_marks_youtube_expected(self, monkeypatch, username):
        module = _load_main_module(monkeypatch)
        monkeypatch.setenv("YOUTUBE_USERNAME", username)
        monkeypatch.setenv("KICK_ENABLE", "True")

        assert module._is_streaming_platform_expected(YouTubePlatform()) is True

    def test_explicit_false_disables_twitch_and_youtube_even_with_credentials(
        self, monkeypatch
    ):
        module = _load_main_module(monkeypatch)
        monkeypatch.setenv("TWITCH_ENABLE", "False")
        monkeypatch.setenv("TWITCH_CLIENT_ID", REAL)
        monkeypatch.setenv("TWITCH_CLIENT_SECRET", REAL)
        monkeypatch.setenv("YOUTUBE_ENABLE", "False")
        monkeypatch.setenv("YOUTUBE_API_KEY", REAL)
        monkeypatch.setenv("YOUTUBE_USERNAME", "@streamer")
        monkeypatch.setenv("KICK_ENABLE", "True")
        monkeypatch.setenv("MASTODON_ENABLE_POSTING", "True")

        # Direct platform authenticate() respects explicit False without network calls.
        assert TwitchPlatform().authenticate() is False
        assert YouTubePlatform().authenticate() is False

        monkeypatch.setattr(module, "enforce_required_secrets", lambda: None)
        monkeypatch.setattr(
            module,
            "TwitchPlatform",
            self._stub_platform("Twitch", False, client_id=REAL, client_secret=REAL),
        )
        monkeypatch.setattr(
            module,
            "YouTubePlatform",
            self._stub_platform("YouTube", False, username="@streamer"),
        )
        monkeypatch.setattr(module, "KickPlatform", self._stub_platform("Kick", True))
        monkeypatch.setattr(
            module, "MastodonPlatform", self._stub_platform("Mastodon", True)
        )
        monkeypatch.setattr(
            module, "BlueskyPlatform", self._stub_platform("Bluesky", False)
        )
        monkeypatch.setattr(
            module, "DiscordPlatform", self._stub_platform("Discord", False)
        )
        monkeypatch.setattr(
            module, "MatrixPlatform", self._stub_platform("Matrix", False)
        )

        class _StopAfterAuth(Exception):
            pass

        def stop_at_ai():
            raise _StopAfterAuth

        monkeypatch.setattr(module, "AIMessageGenerator", stop_at_ai)

        with pytest.raises(_StopAfterAuth):
            module.main()

    def test_enabled_social_auth_failure_exits_instead_of_running_degraded(
        self, monkeypatch, caplog
    ):
        module = _load_main_module(monkeypatch)
        monkeypatch.setenv("KICK_ENABLE", "True")
        monkeypatch.setenv("MASTODON_ENABLE_POSTING", "True")
        monkeypatch.setenv("BLUESKY_ENABLE_POSTING", "True")
        monkeypatch.setenv("DISCORD_ENABLE_POSTING", "True")
        monkeypatch.setenv("MATRIX_ENABLE_POSTING", "True")

        monkeypatch.setattr(module, "enforce_required_secrets", lambda: None)
        monkeypatch.setattr(
            module, "TwitchPlatform", self._stub_platform("Twitch", False)
        )
        monkeypatch.setattr(
            module, "YouTubePlatform", self._stub_platform("YouTube", False)
        )
        monkeypatch.setattr(module, "KickPlatform", self._stub_platform("Kick", True))

        monkeypatch.setattr(
            module, "MastodonPlatform", self._stub_platform("Mastodon", True)
        )
        monkeypatch.setattr(
            module, "BlueskyPlatform", self._stub_platform("Bluesky", False)
        )
        monkeypatch.setattr(
            module, "DiscordPlatform", self._stub_platform("Discord", True)
        )
        monkeypatch.setattr(
            module, "MatrixPlatform", self._stub_platform("Matrix", False)
        )

        with caplog.at_level(logging.ERROR), pytest.raises(SystemExit) as exc:
            module.main()

        assert exc.value.code == 1
        assert "Bluesky" in caplog.text
        assert "Matrix" in caplog.text

    def test_disabled_platforms_do_not_trigger_fail_closed(self, monkeypatch):
        module = _load_main_module(monkeypatch)
        monkeypatch.setenv("KICK_ENABLE", "True")
        monkeypatch.setenv("MASTODON_ENABLE_POSTING", "True")

        monkeypatch.setattr(module, "enforce_required_secrets", lambda: None)
        monkeypatch.setattr(
            module, "TwitchPlatform", self._stub_platform("Twitch", False)
        )
        monkeypatch.setattr(
            module, "YouTubePlatform", self._stub_platform("YouTube", False)
        )
        monkeypatch.setattr(module, "KickPlatform", self._stub_platform("Kick", True))

        monkeypatch.setattr(
            module, "MastodonPlatform", self._stub_platform("Mastodon", True)
        )
        monkeypatch.setattr(
            module, "BlueskyPlatform", self._stub_platform("Bluesky", False)
        )
        monkeypatch.setattr(
            module, "DiscordPlatform", self._stub_platform("Discord", False)
        )
        monkeypatch.setattr(
            module, "MatrixPlatform", self._stub_platform("Matrix", False)
        )

        class _StopAfterAuth(Exception):
            pass

        def stop_at_ai():
            raise _StopAfterAuth

        monkeypatch.setattr(module, "AIMessageGenerator", stop_at_ai)

        with pytest.raises(_StopAfterAuth):
            module.main()


class TestKickAuthenticationAndRefresh:
    """KickPlatform auth fail-closed, 401 token refresh, and _check_public error tracking."""

    @pytest.fixture(autouse=True)
    def no_retry_sleep(self, monkeypatch):
        monkeypatch.setattr("stream_daemon.utils.net.time.sleep", lambda _delay: None)

    def test_kick_authenticate_refuses_public_fallback_when_doppler_failed(
        self, monkeypatch, caplog
    ):
        monkeypatch.setenv("KICK_ENABLE", "True")
        monkeypatch.setenv("DOPPLER_TOKEN", REAL_DOPPLER)
        monkeypatch.setattr(
            "stream_daemon.platforms.streaming.kick._doppler_project_values",
            dict,
        )

        platform = KickPlatform()
        with caplog.at_level(logging.ERROR):
            assert platform.authenticate() is False

        assert platform.enabled is False
        assert platform.use_auth is False
        assert REAL_DOPPLER not in caplog.text

    def test_kick_authenticate_refuses_public_fallback_on_placeholder_credentials(
        self, monkeypatch
    ):
        monkeypatch.setenv("KICK_ENABLE", "True")
        monkeypatch.setenv("KICK_CLIENT_ID", "YOUR_KICK_CLIENT_ID")
        monkeypatch.setenv("KICK_CLIENT_SECRET", "YOUR_KICK_CLIENT_SECRET")

        platform = KickPlatform()
        assert platform.authenticate() is False
        assert platform.enabled is False
        assert platform.use_auth is False

    def test_kick_authenticate_refuses_public_fallback_on_half_pair(self, monkeypatch):
        monkeypatch.setenv("KICK_ENABLE", "True")
        monkeypatch.setenv("KICK_CLIENT_ID", REAL)

        platform = KickPlatform()
        assert platform.authenticate() is False
        assert platform.enabled is False

    def test_kick_authenticate_fails_closed_on_oauth_network_error(self, monkeypatch):
        monkeypatch.setenv("KICK_ENABLE", "True")
        monkeypatch.setenv("KICK_CLIENT_ID", REAL)
        monkeypatch.setenv("KICK_CLIENT_SECRET", REAL)

        def raise_conn(*args, **kwargs):
            raise requests.ConnectionError("DNS resolution failed")

        monkeypatch.setattr(requests, "post", raise_conn)

        platform = KickPlatform()
        assert platform.authenticate() is False
        assert platform.enabled is False
        assert platform.use_auth is False
        assert platform.access_token is None

    def test_kick_authenticate_fails_closed_on_oauth_non_200(self, monkeypatch):
        monkeypatch.setenv("KICK_ENABLE", "True")
        monkeypatch.setenv("KICK_CLIENT_ID", REAL)
        monkeypatch.setenv("KICK_CLIENT_SECRET", REAL)
        monkeypatch.setattr(requests, "post", lambda *a, **kw: _make_response(500))

        platform = KickPlatform()
        assert platform.authenticate() is False
        assert platform.enabled is False
        assert platform.use_auth is False

    def test_kick_authenticate_allows_public_api_when_no_credentials_exist(
        self, monkeypatch
    ):
        monkeypatch.setenv("KICK_ENABLE", "True")

        platform = KickPlatform()
        assert platform.authenticate() is True
        assert platform.enabled is True
        assert platform.use_auth is False

    def test_kick_oauth_401_triggers_token_refresh_and_succeeds_on_retry(
        self, monkeypatch
    ):
        monkeypatch.setenv("KICK_ENABLE", "True")
        monkeypatch.setenv("KICK_CLIENT_ID", REAL)
        monkeypatch.setenv("KICK_CLIENT_SECRET", REAL)

        token_responses = iter(
            [
                _make_response(200, {"access_token": "expired-token"}),
                _make_response(200, {"access_token": "fresh-token"}),
            ]
        )
        post_calls = []

        def fake_post(url, data=None, headers=None, timeout=None):
            post_calls.append(url)
            return next(token_responses)

        get_headers = []
        channel_responses = iter(
            [
                _make_response(401),
                _make_response(
                    200,
                    {
                        "data": [
                            {
                                "stream_title": "Live After Refresh",
                                "stream": {
                                    "is_live": True,
                                    "viewer_count": 42,
                                    "thumbnail": "https://example.com/thumb.jpg",
                                },
                                "category": {"name": "Just Chatting"},
                            }
                        ]
                    },
                ),
            ]
        )

        def fake_get(url, headers=None, params=None, timeout=None):
            get_headers.append((url, headers["Authorization"]))
            return next(channel_responses)

        monkeypatch.setattr(requests, "post", fake_post)
        monkeypatch.setattr(requests, "get", fake_get)

        platform = KickPlatform()
        assert platform.authenticate() is True
        assert platform.access_token == "expired-token"

        is_live, stream_data = platform.is_live("streamer")
        assert is_live is True
        assert stream_data == {
            "title": "Live After Refresh",
            "viewer_count": 42,
            "thumbnail_url": "https://example.com/thumb.jpg",
            "game_name": "Just Chatting",
        }
        assert platform.access_token == "fresh-token"
        assert platform.consecutive_errors == 0
        assert len(post_calls) == 2
        assert get_headers == [
            ("https://api.kick.com/public/v1/channels", "Bearer expired-token"),
            ("https://api.kick.com/public/v1/channels", "Bearer fresh-token"),
        ]

    def test_kick_oauth_401_does_not_loop_or_fallback_if_retry_also_returns_401(
        self, monkeypatch
    ):
        platform = KickPlatform()
        platform.enabled = True
        platform.use_auth = True
        platform.client_id = REAL
        platform.client_secret = REAL
        platform.access_token = "old-token"

        post_calls = []
        monkeypatch.setattr(
            requests,
            "post",
            lambda *a, **kw: (
                post_calls.append(1),
                _make_response(200, {"access_token": "still-bad-token"}),
            )[1],
        )

        get_urls = []

        def fake_get(url, headers=None, params=None, timeout=None):
            get_urls.append(url)
            if urlparse(url).hostname == "api.kick.com":
                return _make_response(401)
            raise AssertionError("public API must not be called in OAuth mode")

        monkeypatch.setattr(requests, "get", fake_get)

        is_live, stream_data = platform.is_live("streamer")
        assert (is_live, stream_data) == (False, None)
        assert len(post_calls) == 1
        assert get_urls == [
            "https://api.kick.com/public/v1/channels",
            "https://api.kick.com/public/v1/channels",
        ]
        assert platform.consecutive_errors == 1

    def test_kick_check_public_non_200_logs_warning_and_increments_errors(
        self, monkeypatch, caplog
    ):
        platform = KickPlatform()
        platform.enabled = True
        platform.use_auth = False

        monkeypatch.setattr(requests, "get", lambda *a, **kw: _make_response(403))

        with caplog.at_level(logging.WARNING):
            is_live, data = platform.is_live("streamer")

        assert (is_live, data) == (False, None)
        assert platform.consecutive_errors == 1
        assert "HTTP 403" in caplog.text
        assert "Cloudflare" in caplog.text

    def test_kick_check_public_repeated_403_triggers_cooldown(self, monkeypatch):
        platform = KickPlatform()
        platform.enabled = True
        platform.use_auth = False

        get_calls = []
        monkeypatch.setattr(
            requests,
            "get",
            lambda *a, **kw: (get_calls.append(1), _make_response(403))[1],
        )

        for expected in range(1, platform.max_consecutive_errors + 1):
            assert platform.is_live("streamer") == (False, None)
            assert platform.consecutive_errors == expected

        # Next call enters cooldown without issuing another HTTP request.
        assert platform.is_live("streamer") == (False, None)
        assert len(get_calls) == platform.max_consecutive_errors
        assert platform.error_cooldown_time is not None

    def test_kick_check_public_200_resets_consecutive_errors(self, monkeypatch):
        platform = KickPlatform()
        platform.enabled = True
        platform.use_auth = False
        platform.consecutive_errors = 3

        monkeypatch.setattr(
            requests, "get", lambda *a, **kw: _make_response(200, {"data": None})
        )
        assert platform.is_live("streamer") == (False, None)
        assert platform.consecutive_errors == 0

    def test_kick_authenticate_rejects_whitespace_doppler_token(self, monkeypatch):
        monkeypatch.setenv("KICK_ENABLE", "True")
        monkeypatch.setenv("DOPPLER_TOKEN", "   ")

        platform = KickPlatform()
        assert platform.authenticate() is False
        assert platform.enabled is False

    def test_kick_authenticate_rejects_doppler_uppercase_placeholder_and_custom_prefix(
        self, monkeypatch
    ):
        monkeypatch.setenv("KICK_ENABLE", "True")
        monkeypatch.setenv("DOPPLER_TOKEN", REAL_DOPPLER)
        monkeypatch.setenv("SECRETS_DOPPLER_KICK_SECRET_NAME", "kick_prod")
        doppler_values = {"KICK_PROD_CLIENT_ID": "YOUR_KICK_CLIENT_ID"}
        monkeypatch.setattr(
            "stream_daemon.platforms.streaming.kick._doppler_project_values",
            lambda: doppler_values,
        )
        monkeypatch.setattr(
            "hypeman_social.config.secrets._doppler_project_values",
            lambda: doppler_values,
        )

        platform = KickPlatform()
        assert platform.authenticate() is False
        assert platform.enabled is False

    def test_kick_authenticated_401_refresh_failure_never_calls_public_api(
        self, monkeypatch
    ):
        platform = KickPlatform()
        platform.enabled = True
        platform.use_auth = True
        platform.client_id = REAL
        platform.client_secret = REAL
        platform.access_token = "expired-token"

        monkeypatch.setattr(requests, "post", lambda *a, **kw: _make_response(500))

        public_called = []

        def fake_get(url, headers=None, params=None, timeout=None):
            if urlparse(url).hostname == "api.kick.com":
                return _make_response(401)
            public_called.append(url)
            return _make_response(200, {"data": None})

        monkeypatch.setattr(requests, "get", fake_get)

        assert platform.is_live("streamer") == (False, None)
        assert public_called == []
        assert platform.consecutive_errors == 1

    def test_kick_authenticated_503_never_calls_public_and_triggers_cooldown(
        self, monkeypatch
    ):
        platform = KickPlatform()
        platform.enabled = True
        platform.use_auth = True
        platform.access_token = "valid-token"
        platform.max_attempts = 1

        auth_calls = []
        public_calls = []

        def fake_get(url, headers=None, params=None, timeout=None):
            if urlparse(url).hostname == "api.kick.com":
                auth_calls.append(url)
                return _make_response(503)
            public_calls.append(url)
            return _make_response(200, {"data": None})

        monkeypatch.setattr(requests, "get", fake_get)

        for expected in range(1, platform.max_consecutive_errors + 1):
            assert platform.is_live("streamer") == (False, None)
            assert platform.consecutive_errors == expected

        # Next call enters cooldown without issuing another HTTP request.
        assert platform.is_live("streamer") == (False, None)
        assert len(auth_calls) == platform.max_consecutive_errors
        assert public_calls == []
        assert platform.error_cooldown_time is not None

    def test_kick_auth_errors_do_not_log_raw_exception_details(
        self, monkeypatch, caplog
    ):
        secret_marker = "super_secret_kick_token_leak_check"
        monkeypatch.setenv("KICK_ENABLE", "True")
        monkeypatch.setenv("KICK_CLIENT_ID", REAL)
        monkeypatch.setenv("KICK_CLIENT_SECRET", REAL)

        def raise_with_secret(*args, **kwargs):
            raise requests.ConnectionError(f"failed with {secret_marker}")

        monkeypatch.setattr(requests, "post", raise_with_secret)

        platform = KickPlatform()
        with caplog.at_level(logging.WARNING):
            assert platform.authenticate() is False

            platform.client_id = REAL
            platform.client_secret = REAL
            assert platform._refresh_access_token() is False

            platform.enabled = True
            platform.use_auth = True
            platform.access_token = "tok"
            public_calls = []

            def fake_get(url, **kw):
                if urlparse(url).hostname == "api.kick.com":
                    raise requests.ConnectionError(f"bearer {secret_marker}")
                public_calls.append(url)
                return _make_response(200, {"data": None})

            monkeypatch.setattr(requests, "get", fake_get)
            assert platform.is_live("streamer") == (False, None)

        assert public_calls == []
        assert platform.consecutive_errors == 1
        assert secret_marker not in caplog.text
        assert "ConnectionError" in caplog.text

    def test_kick_public_request_exception_logs_type_only_without_url_or_secret(
        self, monkeypatch, caplog
    ):
        synthetic_secret = "YOUR_KICK_TEST_TOKEN"
        synthetic_url = f"https://kick.com/api/v2/channels/streamer/livestream?token={synthetic_secret}"

        platform = KickPlatform()
        platform.enabled = True
        platform.use_auth = False

        def raise_request_error(*args, **kwargs):
            raise requests.RequestException(f"Request failed for {synthetic_url}")

        monkeypatch.setattr(requests, "get", raise_request_error)

        with caplog.at_level(logging.ERROR):
            assert platform.is_live("streamer") == (False, None)

        assert platform.last_check_failed is True
        assert platform.consecutive_errors == 1
        assert "RequestException" in caplog.text
        assert synthetic_secret not in caplog.text
        assert synthetic_url not in caplog.text
        assert "/api/v2/channels/streamer/livestream" not in caplog.text

        caplog.clear()

        def raise_http_error(*args, **kwargs):
            err = requests.HTTPError(
                f"502 Server Error for url: {synthetic_url}",
                response=_make_response(502),
            )
            raise err

        monkeypatch.setattr(requests, "get", raise_http_error)

        with caplog.at_level(logging.ERROR):
            assert platform.is_live("streamer") == (False, None)

        assert platform.last_check_failed is True
        assert platform.consecutive_errors == 2
        assert "HTTPError" in caplog.text
        assert "HTTP 502" in caplog.text
        assert synthetic_secret not in caplog.text
        assert synthetic_url not in caplog.text
        assert "/api/v2/channels/streamer/livestream" not in caplog.text

    @pytest.mark.parametrize("bad_status", [True, False, "502"])
    def test_kick_exception_non_int_or_bool_status_code_uses_fallback_log(
        self, monkeypatch, caplog, bad_status
    ):
        platform = KickPlatform()
        platform.enabled = True
        platform.use_auth = False

        bad_response = MagicMock()
        bad_response.status_code = bad_status

        def raise_http_error(*args, **kwargs):
            raise requests.HTTPError("unexpected error", response=bad_response)

        monkeypatch.setattr(requests, "get", raise_http_error)

        with caplog.at_level(logging.ERROR):
            assert platform.is_live("streamer") == (False, None)

        assert platform.last_check_failed is True
        assert platform.consecutive_errors == 1
        assert "Error checking Kick/streamer (HTTPError)" in caplog.text
        assert "HTTP " not in caplog.text

    def test_live_kick_stream_survives_consecutive_api_errors_without_false_offline(
        self, monkeypatch
    ):
        module = _load_main_module(monkeypatch)
        platform = KickPlatform()
        platform.enabled = True
        platform.use_auth = True
        platform.access_token = "valid-token"
        platform.max_attempts = 1

        status = StreamStatus(
            platform_name="Kick",
            username="streamer",
            state=StreamState.LIVE,
            title="Live Show",
        )

        responses = iter(
            [
                _make_response(503),
                _make_response(503),
                _make_response(200, {"data": [{"stream": {"is_live": False}}]}),
                _make_response(200, {"data": [{"stream": {"is_live": False}}]}),
            ]
        )
        monkeypatch.setattr(requests, "get", lambda *a, **kw: next(responses))

        # Two consecutive 503 errors must not mark a LIVE stream offline.
        for expected_errors in (1, 2):
            assert module._poll_stream_status(platform, status) is False
            assert platform.last_check_failed is True
            assert platform.consecutive_errors == expected_errors
            assert status.state == StreamState.LIVE
            assert status.consecutive_offline_checks == 0

        # Subsequent valid HTTP 200 offline responses clear last_check_failed
        # and restore normal 2-check LIVE -> OFFLINE debouncing.
        assert module._poll_stream_status(platform, status) is False
        assert platform.last_check_failed is False
        assert platform.consecutive_errors == 0
        assert status.state == StreamState.LIVE
        assert status.consecutive_offline_checks == 1

        assert module._poll_stream_status(platform, status) is True
        assert platform.last_check_failed is False
        assert status.state == StreamState.OFFLINE
        assert status.consecutive_offline_checks == 2

    def test_live_kick_stream_survives_cooldown_without_false_offline(
        self, monkeypatch
    ):
        module = _load_main_module(monkeypatch)
        platform = KickPlatform()
        platform.enabled = True
        platform.use_auth = True
        platform.access_token = "valid-token"
        platform.consecutive_errors = platform.max_consecutive_errors

        status = StreamStatus(
            platform_name="Kick",
            username="streamer",
            state=StreamState.LIVE,
            title="Live Show",
        )

        # Entering and staying in cooldown must keep last_check_failed=True
        # and preserve LIVE state without making HTTP requests.
        monkeypatch.setattr(
            requests,
            "get",
            lambda *a, **kw: (_ for _ in ()).throw(
                AssertionError("cooldown should skip HTTP request")
            ),
        )
        assert module._poll_stream_status(platform, status) is False
        assert platform.last_check_failed is True
        assert status.state == StreamState.LIVE
        assert status.consecutive_offline_checks == 0

        assert module._poll_stream_status(platform, status) is False
        assert platform.last_check_failed is True
        assert status.state == StreamState.LIVE
        assert status.consecutive_offline_checks == 0
