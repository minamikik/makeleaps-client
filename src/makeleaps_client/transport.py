"""Authenticated HTTP transport, URL policy, retries, and safe API errors."""
from __future__ import annotations

import asyncio
import base64
from collections import deque
from email.utils import parsedate_to_datetime
import math
import time
from typing import Any
from urllib.parse import urljoin

import httpx

_ORIGIN = 'https://api.makeleaps.com'
_TOKEN_URL = _ORIGIN + '/user/oauth2/token/'
_ATTEMPTS = 4
_UNCONFIRMED_CREATE = (
    'The MakeLeaps API did not confirm the result; the {resource} may have been created. '
    'Check MakeLeaps before retrying.'
)


class MakeLeapsError(Exception):
    """A request or response failure with safe API validation details."""


class _Limiter:
    def __init__(self):
        self._recent = deque()
        self._daily = deque()
        self._lock = asyncio.Lock()
        self._blocked_until = 0.0

    def defer(self, seconds: float) -> None:
        self._blocked_until = max(self._blocked_until, time.monotonic() + seconds)

    async def acquire(self) -> None:
        async with self._lock:
            while True:
                now = time.monotonic()
                while self._recent and self._recent[0] <= now - 60:
                    self._recent.popleft()
                while self._daily and self._daily[0] <= now - 86400:
                    self._daily.popleft()
                delay = max(0.0, self._blocked_until - now)
                if len(self._recent) >= 250:
                    delay = max(delay, self._recent[0] + 60 - now)
                if len(self._daily) >= 20000:
                    delay = max(delay, self._daily[0] + 86400 - now)
                if delay > 0:
                    await asyncio.sleep(delay)
                    continue
                self._recent.append(now)
                self._daily.append(now)
                return


def _retry_after(response: httpx.Response, attempt: int) -> float:
    value = response.headers.get('Retry-After', '')
    try:
        delay = float(value)
        if math.isfinite(delay) and delay >= 0:
            return delay
    except ValueError:
        try:
            return max(0.0, parsedate_to_datetime(value).timestamp() - time.time())
        except (ValueError, TypeError, OverflowError):
            pass
    return float(2 ** attempt)


def _validation_details(value: Any, path: str = '') -> list[str] | None:
    if isinstance(value, dict):
        children = value.items()
    elif isinstance(value, list):
        if all(isinstance(item, str) for item in value):
            return [f'{path}: {"; ".join(value)}'] if value else []
        children = enumerate(value)
    else:
        return None
    details = []
    for field, messages in children:
        nested = _validation_details(messages, f'{path}.{field}' if path else str(field))
        if nested is None:
            return None
        details.extend(nested)
    return details


class Transport:
    """Share authentication and request limits for one client and event loop."""

    def __init__(self, client_id: str, client_secret: str, *, language: str = 'ja',
                 transport: httpx.AsyncBaseTransport | None = None):
        if not client_id or not client_secret:
            raise MakeLeapsError('Both client_id and client_secret are required.')
        self._credentials = httpx.BasicAuth(client_id, client_secret)
        self._sensitive_values = {
            client_id, client_secret,
            base64.b64encode(f'{client_id}:{client_secret}'.encode()).decode(),
        }
        self._http = httpx.AsyncClient(
            headers={'Accept-Language': language, 'Accept': 'application/json'},
            transport=transport, follow_redirects=False, timeout=60.0,
            trust_env=False,
        )
        self._token = None
        self._expires_at = 0.0
        self._token_lock = asyncio.Lock()
        self._limiter = _Limiter()

    async def aclose(self) -> None:
        """Close the HTTP client and discard authentication state."""
        await self._http.aclose()
        self._token = None
        self._expires_at = 0.0
        self._sensitive_values.clear()

    @staticmethod
    def resolve_url(value: str) -> httpx.URL:
        """Resolve an API URL only when it uses the permitted TLS origin."""
        try:
            # Only API-relative links can be resolved against the fixed TLS origin.
            url = httpx.URL(urljoin(_ORIGIN + '/', value))
            if (url.scheme != 'https' or url.host != 'api.makeleaps.com'
                    or url.port not in (None, 443) or url.userinfo or url.fragment):
                raise ValueError
            return url
        except (ValueError, TypeError, httpx.InvalidURL):
            raise MakeLeapsError('The API returned an unsupported resource URL.') from None

    async def _send(self, method: str, url: str | httpx.URL, **kwargs) -> httpx.Response:
        url = self.resolve_url(str(url))
        creating = method == 'POST' and str(url) != _TOKEN_URL
        resource = url.path.rstrip('/').rsplit('/', 1)[-1]
        if url.path.endswith('/archive/create/'):
            resource = 'document archive'
        unconfirmed = _UNCONFIRMED_CREATE.format(resource=resource)
        for attempt in range(_ATTEMPTS):
            await self._limiter.acquire()
            try:
                response = await self._http.request(method, url, **kwargs)
            except httpx.HTTPError as exc:
                if creating and not isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
                    raise MakeLeapsError(unconfirmed) from None
                if attempt + 1 == _ATTEMPTS:
                    raise MakeLeapsError('Unable to communicate with the MakeLeaps API.') from None
                await asyncio.sleep(2 ** attempt)
                continue
            if response.status_code == 429:
                if attempt + 1 == _ATTEMPTS:
                    raise MakeLeapsError('The MakeLeaps API rate limit persisted after retries.')
                self._limiter.defer(_retry_after(response, attempt))
                continue
            if response.status_code >= 500:
                if creating:
                    raise MakeLeapsError(f'MakeLeaps API request failed (HTTP {response.status_code}). {unconfirmed}')
                if attempt + 1 < _ATTEMPTS:
                    await asyncio.sleep(2 ** attempt)
                    continue
            return response
        raise MakeLeapsError('Unable to complete the MakeLeaps API request.')

    def redact(self, message: str) -> str:
        """Remove known credentials and tokens from a resource operation's error."""
        for secret in sorted(self._sensitive_values, key=len, reverse=True):
            message = message.replace(secret, '[redacted]')
        return message

    def _check(self, response: httpx.Response) -> None:
        if not 200 <= response.status_code < 300:
            message = f'MakeLeaps API request failed (HTTP {response.status_code}).'
            if 400 <= response.status_code < 500:
                try:
                    data = response.json()
                except (ValueError, UnicodeError):
                    data = None
                errors = data.get('response') if isinstance(data, dict) else None
                details = _validation_details(errors) if isinstance(errors, dict) else None
                if details:
                    message += ' ' + '; '.join(details)
            raise MakeLeapsError(self.redact(message))

    @staticmethod
    def _json(response: httpx.Response) -> dict[str, Any]:
        try:
            data = response.json()
            if not isinstance(data, dict):
                raise ValueError
            return data
        except (ValueError, UnicodeError):
            raise MakeLeapsError('The MakeLeaps API returned invalid JSON.') from None

    async def _access_token(self, rejected: str | None = None) -> str:
        async with self._token_lock:
            if self._token and time.monotonic() < self._expires_at and self._token != rejected:
                return self._token
            response = await self._send('POST', _TOKEN_URL, auth=self._credentials,
                                        data={'grant_type': 'client_credentials'})
            self._check(response)
            data = self._json(response)
            try:
                token = data['access_token']
                expires = float(data['expires_in'])
                if not isinstance(token, str) or not token or not math.isfinite(expires) or expires <= 0:
                    raise ValueError
            except (KeyError, TypeError, ValueError):
                raise MakeLeapsError('The MakeLeaps API returned an invalid access token response.') from None
            self._token = token
            self._sensitive_values.add(token)
            self._expires_at = time.monotonic() + expires
            return token

    async def request(self, url: str | httpx.URL, *, params=None,
                      method: str = 'GET', json=None) -> httpx.Response:
        """Send an authenticated request and reject an unsuccessful response."""
        url = self.resolve_url(str(url))
        token = await self._access_token()
        response = await self._send(method, url, params=params, json=json,
                                    headers={'Authorization': f'Bearer {token}'})
        if response.status_code == 401:
            token = await self._access_token(rejected=token)
            response = await self._send(method, url, params=params, json=json,
                                        headers={'Authorization': f'Bearer {token}'})
        self._check(response)
        return response

    async def data(self, url: str | httpx.URL, *, params=None,
                   method: str = 'GET', json=None) -> dict[str, Any]:
        """Return the validated JSON envelope containing resource data."""
        data = self._json(await self.request(url, params=params, method=method, json=json))
        if 'response' not in data:
            raise MakeLeapsError('The MakeLeaps API response is missing its resource data.')
        return data
