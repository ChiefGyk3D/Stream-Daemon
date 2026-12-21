"""Kick streaming platform integration.

Kick: The platform that looked at Twitch and said "what if we did that, but greener?"
Then made their API so fucking unstable we have to fall back to scraping their public pages
like it's 2005 and we're trying to steal MP3s from MySpace.

At least they're honest about it - the OAuth server doesn't always feel like working.
Sometimes it's tired. Sometimes it's hung over. Sometimes it just says "fuck you" and returns 500.
This is what cutting-edge streaming infrastructure looks like in 2026, folks.
"""

import logging
from datetime import UTC

import requests

from stream_daemon.config import backend_env_names, get_bool_config, get_secret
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
        self.access_token = None
        self.use_auth = False
        self.consecutive_errors = 0
        self.max_consecutive_errors = 5
        self.error_cooldown_time = None  # Track when error cooldown started
        self.timeout = get_http_timeout(default=10.0)
        self.max_attempts = 3

    def _request_with_retry(self, method_fn, *args, **kwargs):
        """Execute a requests call with bounded timeout and jittered retry on transient errors.

        Retries only requests.Timeout, requests.ConnectionError, and HTTP 5xx.
        Never retries HTTP 400, 401, 403, or 404.
        """
        def _do_request():
            response = method_fn(*args, timeout=self.timeout, **kwargs)
            if 500 <= response.status_code < 600:
                raise _KickTransientHTTPError(response)
            return response

        try:
            return bounded_retry(
                _do_request,
                max_attempts=self.max_attempts,
                retryable=(requests.Timeout, requests.ConnectionError, _KickTransientHTTPError),
            )
        except _KickTransientHTTPError as exc:
            return exc.response
        
    def authenticate(self) -> bool:
        """Authenticate with Kick API (optional - falls back to public API)."""
        if not get_bool_config('Kick', 'enable', default=False):
            return False
        
        # Try to get credentials for authenticated API
        client_id = get_secret('Kick', 'client_id', **backend_env_names('Kick'))
        client_secret = get_secret('Kick', 'client_secret', **backend_env_names('Kick'))
        if client_id and client_secret:
            # Try to get access token using OAuth client credentials flow
            try:
                # Use correct OAuth server endpoint (id.kick.com, not api.kick.com)
                token_url = "https://id.kick.com/oauth/token"  # noqa: S105  # not a credential, it is the OAuth endpoint URL
                headers = {
                    'Content-Type': 'application/x-www-form-urlencoded'
                }
                data = {
                    'grant_type': 'client_credentials',
                    'client_id': client_id,
                    'client_secret': client_secret
                }
                response = self._request_with_retry(
                    requests.post, token_url, data=data, headers=headers
                )
                
                if response.status_code == 200:
                    token_data = response.json()
                    self.access_token = token_data.get('access_token')
                    self.use_auth = True
                    self.enabled = True
                    logger.info("✓ Kick authenticated (using official API)")
                    return True
                else:
                    logger.warning(f"⚠ Kick authentication failed (status {response.status_code}), falling back to public API")
            except Exception as e:  # noqa: BLE001  # keep the daemon alive; error is logged
                logger.warning(f"⚠ Kick authentication error: {e}, falling back to public API")
        
        # Fall back to public API
        # Translation: Their OAuth is unreliable, so we just... look at their website like a normal person
        # Sometimes the old ways are the best ways. Or the only ways that actually work.
        self.enabled = True
        self.use_auth = False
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
            return False, None
        
        # Check if we're in error cooldown period (10 minutes after hitting max errors)
        if self.consecutive_errors >= self.max_consecutive_errors:
            if self.error_cooldown_time:
                from datetime import datetime, timedelta
                time_since_error = datetime.now(UTC) - self.error_cooldown_time
                if time_since_error < timedelta(minutes=10):
                    # Still in cooldown period
                    remaining_min = 10 - (time_since_error.seconds // 60)
                    logger.debug(f"Kick in error cooldown (cooldown: {remaining_min} min remaining)")
                    return False, None
                else:
                    # Cooldown expired, reset and try again
                    logger.info("Kick error cooldown expired, resetting error count and resuming checks")
                    self.consecutive_errors = 0
                    self.error_cooldown_time = None
            else:
                # First time hitting max errors - start cooldown
                from datetime import datetime
                self.error_cooldown_time = datetime.now(UTC)
                logger.warning(f"⚠ Kick disabled temporarily due to {self.consecutive_errors} consecutive errors (10 minute cooldown)")
                return False, None
        
        try:
            if self.use_auth and self.access_token:
                # Use official authenticated API
                return self._check_authenticated(username)
            else:
                # Fall back to public scraping API
                return self._check_public(username)
        except Exception as e:  # noqa: BLE001  # keep the daemon alive; error is logged
            self.consecutive_errors += 1
            error_str = str(e)
            error_type = type(e).__name__
            
            logger.error(f"⚠ Error checking Kick/{username} ({error_type}): {e}")
            logger.error(f"   Consecutive errors: {self.consecutive_errors}/{self.max_consecutive_errors}")
            
            # Provide specific guidance based on error type
            if '401' in error_str or 'unauthorized' in error_str.lower():
                logger.error("   → 401 Unauthorized: OAuth token invalid or expired")
                logger.error("   → Re-authenticate or check KICK_CLIENT_ID/CLIENT_SECRET")
            elif '403' in error_str or 'forbidden' in error_str.lower():
                logger.error("   → 403 Forbidden: Check OAuth permissions")
            elif '404' in error_str or 'not found' in error_str.lower():
                logger.error(f"   → 404 Not Found: Channel '{username}' may not exist")
            elif 'timeout' in error_str.lower() or 'timed out' in error_str.lower():
                logger.error("   → Network timeout: Check internet connection and firewall settings")
            elif 'connection' in error_str.lower():
                logger.error("   → Connection error: Check network connectivity to kick.com")
            elif 'cloudflare' in error_str.lower() or 'captcha' in error_str.lower():
                logger.error("   → Cloudflare protection: May need OAuth authentication")
                logger.error("   → Set KICK_ENABLE_AUTH=True and configure OAuth")
            else:
                logger.error("   → Check Kick credentials and network configuration")
            
            if self.consecutive_errors >= self.max_consecutive_errors:
                logger.error("   ⏰ Kick will enter cooldown to prevent API abuse")
            
            return False, None
    
    def _check_authenticated(self, username: str) -> tuple[bool, dict | None]:
        """Check stream status using authenticated official Kick API."""
        try:
            # Use the /channels endpoint with slug parameter (works better than searching livestreams)
            channels_url = "https://api.kick.com/public/v1/channels"
            headers = {
                'Authorization': f'Bearer {self.access_token}',
                'Accept': 'application/json',
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'
            }
            
            params = {'slug': username}
            response = self._request_with_retry(
                requests.get, channels_url, headers=headers, params=params
            )
            
            if response.status_code != 200:
                logger.warning(f"Kick channels API failed: {response.status_code}, falling back to public API")
                return self._check_public(username)
            
            result = response.json()
            channels = result.get('data', [])
            
            if not channels:
                # Channel not found or offline
                return False, None
            
            channel = channels[0]
            
            # Check if livestream is active
            stream = channel.get('stream', {})
            is_live = stream.get('is_live', False)
            
            if not is_live:
                return False, None
            
            # Extract stream information
            stream_title = channel.get('stream_title', 'Live Stream')
            viewer_count = stream.get('viewer_count')
            thumbnail_url = stream.get('thumbnail')
            
            category = channel.get('category', {})
            game_name = category.get('name') if isinstance(category, dict) else None
            
            stream_data = {
                'title': stream_title,
                'viewer_count': int(viewer_count) if viewer_count is not None else None,
                'thumbnail_url': thumbnail_url,
                'game_name': game_name
            }
            
            # Reset error counter on success
            self.consecutive_errors = 0
            return True, stream_data

            
        except Exception as e:  # noqa: BLE001  # keep the daemon alive; error is logged
            error_str = str(e)
            error_type = type(e).__name__
            logger.warning(f"Authenticated Kick check failed ({error_type}): {e}")
            
            # Provide specific guidance
            if '401' in error_str or 'unauthorized' in error_str.lower():
                logger.warning("   → OAuth token may be expired, falling back to public API")
            elif '403' in error_str or 'forbidden' in error_str.lower():
                logger.warning("   → API access forbidden, falling back to public API")
            else:
                logger.warning("   → Falling back to public API")
            
            return self._check_public(username)
    
    def _check_public(self, username: str) -> tuple[bool, dict | None]:
        """Check stream status using public API (fallback)."""
        # Old public API endpoint
        url = f"https://kick.com/api/v2/channels/{username}/livestream"
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/119.0.0.0 Safari/537.36',
            'Accept': 'application/json',
            'Accept-Language': 'en-US,en;q=0.9',
            'Referer': 'https://kick.com/'
        }
        response = self._request_with_retry(requests.get, url, headers=headers)
        
        if response.status_code == 200:
            data = response.json()
            if data and data.get('data'):
                livestream = data['data']
                if livestream.get('is_live'):
                    title = livestream.get('session_title', 'Live Stream')
                    viewer_count = livestream.get('viewer_count') or livestream.get('viewers')
                    thumbnail_url = livestream.get('thumbnail', {}).get('url') if livestream.get('thumbnail') else None
                    category = livestream.get('category', {})
                    game_name = category.get('name') if category else None
                    
                    stream_data = {
                        'title': title,
                        'viewer_count': int(viewer_count) if viewer_count else None,
                        'thumbnail_url': thumbnail_url,
                        'game_name': game_name
                    }
                    # Reset error counter on success
                    self.consecutive_errors = 0
                    return True, stream_data
        
        # Reset error counter even if offline (successful API call)
        self.consecutive_errors = 0
        return False, None
