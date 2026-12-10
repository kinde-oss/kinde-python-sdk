"""
Kinde's public signing keys (JWKS), used to verify the signature of ID tokens.

The keys are fetched from ``{host}/.well-known/jwks`` and cached per URL for
the whole process, so a login doesn't fetch them every time.
"""

import logging
import threading
import time
from typing import Any, Dict, Optional

import jwt
import requests

from kinde_sdk.core.helpers import REQUEST_TIMEOUT

logger = logging.getLogger(__name__)

# How long fetched keys are used before they are fetched again
_JWKS_CACHE_SECONDS = 3600
# A token signed with a key we don't have triggers a fetch (Kinde may have
# rotated its keys), but no more than once in this many seconds
_JWKS_UNKNOWN_KID_REFETCH_SECONDS = 60
# After a failed fetch, wait this long before trying again
_JWKS_RETRY_SECONDS = 5


class JwksUnavailableError(Exception):
    """Kinde's signing keys could not be fetched, and none are cached."""


class UnknownSigningKeyError(Exception):
    """The token names a key (``kid``) that isn't in Kinde's JWKS."""


class _JwksCache:
    """The signing keys of one JWKS URL, cached and refreshed when stale."""

    def __init__(self, url: str):
        self.url = url
        self._keys: Dict[str, Any] = {}
        self._fetched_at: Optional[float] = None
        self._last_attempt: Optional[float] = None
        self._last_unknown_kid_fetch: Optional[float] = None
        self._lock = threading.Lock()

    def get_key(self, kid: str) -> Any:
        """
        Return the public key for ``kid``, fetching the JWKS when needed.

        Raises:
            JwksUnavailableError: The keys couldn't be fetched and none are cached.
            UnknownSigningKeyError: Kinde's keys don't include ``kid``.
        """
        with self._lock:
            now = time.monotonic()
            stale = self._fetched_at is None or now - self._fetched_at >= _JWKS_CACHE_SECONDS
            unknown = kid not in self._keys

            if stale:
                if self._may_retry(now):
                    self._refresh(now)
            elif unknown and (
                self._last_unknown_kid_fetch is None
                or now - self._last_unknown_kid_fetch >= _JWKS_UNKNOWN_KID_REFETCH_SECONDS
            ):
                # Kinde may have rotated its keys since they were fetched.
                # The interval starts when the fetch finishes: a slow fetch
                # mustn't let the next caller start another one at once.
                self._refresh(now)
                self._last_unknown_kid_fetch = time.monotonic()

            if self._fetched_at is None:
                raise JwksUnavailableError("Kinde's signing keys could not be fetched")
            if kid not in self._keys:
                raise UnknownSigningKeyError(f"No Kinde signing key matches kid {kid!r}")
            return self._keys[kid]

    def _may_retry(self, now: float) -> bool:
        return self._last_attempt is None or now - self._last_attempt >= _JWKS_RETRY_SECONDS

    def _refresh(self, now: float) -> None:
        """
        Fetch the keys. A failed fetch keeps the keys already cached.

        The retry pause is measured from when the fetch finishes, so callers
        that waited for a slow fetch that failed don't each start another.
        The keys' age is measured from ``now``, before the fetch.
        """
        try:
            keys = self._fetch()
        except JwksUnavailableError as e:
            if self._fetched_at is None:
                logger.error("Could not fetch Kinde's signing keys: %s", e)
            else:
                logger.warning("Could not refresh Kinde's signing keys, using cached keys: %s", e)
            return
        finally:
            self._last_attempt = time.monotonic()
        self._keys = keys
        self._fetched_at = now

    def _fetch(self) -> Dict[str, Any]:
        try:
            response = requests.get(self.url, timeout=REQUEST_TIMEOUT, allow_redirects=False)
        except requests.RequestException as e:
            raise JwksUnavailableError(f"request failed ({type(e).__name__})") from e
        if response.status_code != 200:
            raise JwksUnavailableError(f"HTTP {response.status_code}")
        try:
            document = response.json()
        except ValueError as e:
            raise JwksUnavailableError("response was not JSON") from e

        jwks = document.get("keys") if isinstance(document, dict) else None
        if not isinstance(jwks, list):
            raise JwksUnavailableError("response has no keys list")

        keys = {}
        for jwk in jwks:
            if not isinstance(jwk, dict) or not jwk.get("kid") or jwk.get("use", "sig") != "sig":
                continue
            try:
                keys[jwk["kid"]] = jwt.PyJWK(jwk).key
            except (jwt.PyJWKError, jwt.InvalidKeyError, ValueError, TypeError):
                logger.debug("Skipping unusable JWKS key %s", jwk.get("kid"))
        if not keys:
            raise JwksUnavailableError("response has no usable signing keys")
        return keys


_caches: Dict[str, _JwksCache] = {}
_caches_lock = threading.Lock()


def get_signing_key(jwks_url: str, kid: str) -> Any:
    """The public key for ``kid`` from the JWKS at ``jwks_url``, cached per URL."""
    with _caches_lock:
        cache = _caches.get(jwks_url)
        if cache is None:
            cache = _caches[jwks_url] = _JwksCache(jwks_url)
    return cache.get_key(kid)


def reset_cache() -> None:
    """Forget every cached key. For tests."""
    with _caches_lock:
        _caches.clear()
