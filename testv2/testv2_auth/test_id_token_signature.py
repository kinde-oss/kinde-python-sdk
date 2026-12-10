"""
The callback verifies the ID token's signature against Kinde's JWKS.

These tests put the real key lookup back (the autouse ``kinde_signing_key``
fixture replaces it for the rest of the suite). The ``http`` fixture serves
Kinde's JWKS at ``{HOST}/.well-known/jwks``, holding the test signing key.
"""

import base64
import hashlib
import hmac
import json
import threading
import time

import jwt
import pytest
import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from kinde_sdk.auth import jwks as jwks_module
from kinde_sdk.auth.oauth import OAuth
from kinde_sdk.core.exceptions import KindeLoginException
from kinde_sdk.core.storage.storage_manager import StorageManager
from testv2 import id_token_signing
from testv2.id_token_signing import sign
from testv2.step_up_helpers import CLIENT_ID, HOST, query, token_response

USER_ID = "session_1"
JWKS_URL = f"{HOST}/.well-known/jwks"
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(autouse=True)
def real_key_lookup(monkeypatch):
    monkeypatch.setattr("kinde_sdk.auth.oauth.get_signing_key", jwks_module.get_signing_key)


@pytest.fixture
def oauth(http):
    return OAuth(
        client_id=CLIENT_ID,
        client_secret="test_client_secret",
        redirect_uri="http://localhost:8000/callback",
        host=HOST,
    )


def jwks_requests(http):
    return [c for c in http.get.call_args_list if c.args[0] == JWKS_URL]


def id_claims(nonce):
    return {
        "sub": "kp_user",
        "iss": HOST,
        "aud": [CLIENT_ID],
        "exp": int(time.time()) + 3600,
        "nonce": nonce,
    }


async def sign_in(oauth, http, id_token=None):
    """Start a login and finish it with ``id_token`` (signed correctly by default)."""
    url = await oauth.login()
    response = token_response("login")
    response["id_token"] = id_token(query(url)["nonce"]) if id_token else sign(
        id_claims(query(url)["nonce"])
    )
    http.token_responses.append(response)
    return await oauth.handle_redirect("auth_code", USER_ID, query(url)["state"])


def hs256_with_public_key(nonce):
    """Kinde's public key used as an HMAC secret (algorithm confusion)."""
    def b64(data):
        return base64.urlsafe_b64encode(data).rstrip(b"=")

    header = {"alg": "HS256", "typ": "JWT", "kid": id_token_signing.KID}
    signing_input = b64(json.dumps(header).encode()) + b"." + b64(json.dumps(id_claims(nonce)).encode())
    secret = id_token_signing.PUBLIC_KEY.public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    signature = hmac.new(secret, signing_input, hashlib.sha256).digest()
    return (signing_input + b"." + b64(signature)).decode()


def assert_rejected(oauth):
    assert StorageManager().get(USER_ID) is None
    assert oauth.is_authenticated() is False


async def test_token_signed_with_kindes_key_is_accepted(oauth, http):
    result = await sign_in(oauth, http)

    assert result["tokens"]["id_token"]
    assert len(jwks_requests(http)) == 1


@pytest.mark.parametrize(
    "make_token",
    [
        pytest.param(lambda nonce: sign(id_claims(nonce), key=OTHER_KEY), id="other-key-same-kid"),
        pytest.param(lambda nonce: sign(id_claims(nonce), key=OTHER_KEY, kid="unknown"), id="unknown-kid"),
        pytest.param(lambda nonce: sign(id_claims(nonce), kid=None), id="no-kid"),
        pytest.param(
            lambda nonce: jwt.encode(
                id_claims(nonce), None, algorithm="none", headers={"kid": id_token_signing.KID}
            ),
            id="alg-none",
        ),
        pytest.param(hs256_with_public_key, id="hs256-with-public-key"),
    ],
)
async def test_token_not_signed_by_kinde_is_rejected(oauth, http, make_token):
    with pytest.raises(KindeLoginException, match="Invalid ID token"):
        await sign_in(oauth, http, id_token=make_token)
    assert_rejected(oauth)


async def test_keys_are_cached_between_logins(oauth, http):
    await sign_in(oauth, http)
    await sign_in(oauth, http)

    # A second client for the same host shares the cache too
    other = OAuth(
        client_id=CLIENT_ID,
        client_secret="test_client_secret",
        redirect_uri="http://localhost:8000/callback",
        host=HOST,
    )
    await sign_in(other, http)

    assert len(jwks_requests(http)) == 1


@pytest.mark.parametrize(
    "fail",
    [
        pytest.param(lambda http: setattr(http, "jwks_status", 503), id="http-error"),
        pytest.param(lambda http: setattr(http, "jwks", {"keys": []}), id="no-keys"),
        pytest.param(lambda http: setattr(http, "jwks", ["not", "a", "jwks"]), id="not-a-jwks"),
    ],
)
async def test_failed_jwks_fetch_rejects_the_login(oauth, http, fail):
    fail(http)

    with pytest.raises(KindeLoginException, match="signing keys are unavailable"):
        await sign_in(oauth, http)
    assert_rejected(oauth)


async def test_network_error_fetching_jwks_rejects_the_login(oauth, http):
    get = http.get.side_effect

    def failing_get(url, **kwargs):
        if url == JWKS_URL:
            raise requests.ConnectionError("down")
        return get(url, **kwargs)

    http.get.side_effect = failing_get

    with pytest.raises(KindeLoginException, match="signing keys are unavailable"):
        await sign_in(oauth, http)
    assert_rejected(oauth)


async def test_key_lookup_runs_off_the_event_loop(oauth, http, monkeypatch):
    threads = []

    def lookup(jwks_url, kid):
        threads.append(threading.get_ident())
        return jwks_module.get_signing_key(jwks_url, kid)

    monkeypatch.setattr("kinde_sdk.auth.oauth.get_signing_key", lookup)
    await sign_in(oauth, http)

    assert threads and threads[0] != threading.get_ident()


# ---------------------------------------------------------------------------
# The key cache itself


class FakeJwksEndpoint:
    def __init__(self, document):
        self.document = document
        self.status = 200
        self.calls = 0

    def __call__(self, url, **kwargs):
        assert url == JWKS_URL
        assert kwargs.get("timeout"), "the JWKS request must have a timeout"
        self.calls += 1
        response = type("Response", (), {})()
        response.status_code = self.status
        response.json = lambda: self.document
        return response


@pytest.fixture
def endpoint(monkeypatch):
    fake = FakeJwksEndpoint(id_token_signing.jwks())
    monkeypatch.setattr(jwks_module.requests, "get", fake)
    return fake


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(jwks_module.time, "monotonic", lambda: now[0])
    return now


def other_jwks(kid="rotated"):
    jwk = jwt.algorithms.RSAAlgorithm.to_jwk(OTHER_KEY.public_key(), as_dict=True)
    return {"keys": [{**jwk, "kid": kid, "use": "sig"}]}


def test_keys_are_refetched_after_an_hour(endpoint, clock):
    jwks_module.get_signing_key(JWKS_URL, id_token_signing.KID)
    clock[0] += jwks_module._JWKS_CACHE_SECONDS - 1
    jwks_module.get_signing_key(JWKS_URL, id_token_signing.KID)
    assert endpoint.calls == 1

    clock[0] += 1
    jwks_module.get_signing_key(JWKS_URL, id_token_signing.KID)
    assert endpoint.calls == 2


def test_failed_refresh_keeps_the_cached_keys(endpoint, clock):
    expected = jwks_module.get_signing_key(JWKS_URL, id_token_signing.KID)

    clock[0] += jwks_module._JWKS_CACHE_SECONDS
    endpoint.document = {"keys": []}

    assert jwks_module.get_signing_key(JWKS_URL, id_token_signing.KID) is expected
    assert endpoint.calls == 2


def test_rotated_key_is_fetched_but_unknown_kids_are_rate_limited(endpoint, clock):
    jwks_module.get_signing_key(JWKS_URL, id_token_signing.KID)

    # Kinde rotates its key: a token with the new kid triggers one fetch
    endpoint.document = other_jwks("rotated")
    clock[0] += 1
    assert jwks_module.get_signing_key(JWKS_URL, "rotated") is not None
    assert endpoint.calls == 2

    # Made-up kids don't turn into a request each
    for _ in range(5):
        with pytest.raises(jwks_module.UnknownSigningKeyError):
            jwks_module.get_signing_key(JWKS_URL, "made-up")
    assert endpoint.calls == 2

    clock[0] += jwks_module._JWKS_UNKNOWN_KID_REFETCH_SECONDS
    with pytest.raises(jwks_module.UnknownSigningKeyError):
        jwks_module.get_signing_key(JWKS_URL, "made-up")
    assert endpoint.calls == 3


def test_failed_first_fetch_is_retried_after_a_pause(endpoint, clock):
    endpoint.status = 500
    with pytest.raises(jwks_module.JwksUnavailableError):
        jwks_module.get_signing_key(JWKS_URL, id_token_signing.KID)
    with pytest.raises(jwks_module.JwksUnavailableError):
        jwks_module.get_signing_key(JWKS_URL, id_token_signing.KID)
    assert endpoint.calls == 1

    endpoint.status = 200
    clock[0] += jwks_module._JWKS_RETRY_SECONDS
    assert jwks_module.get_signing_key(JWKS_URL, id_token_signing.KID) is not None
    assert endpoint.calls == 2


def test_retry_pause_starts_when_a_slow_fetch_finishes(endpoint, clock):
    # Kinde's JWKS endpoint is down and each request takes the full timeout
    endpoint.status = 503
    real_call = FakeJwksEndpoint.__call__

    def slow(self, url, **kwargs):
        clock[0] += 30
        return real_call(self, url, **kwargs)

    endpoint.__class__ = type("SlowEndpoint", (FakeJwksEndpoint,), {"__call__": slow})

    with pytest.raises(jwks_module.JwksUnavailableError):
        jwks_module.get_signing_key(JWKS_URL, id_token_signing.KID)
    # A login that waited for that fetch doesn't start another one at once
    with pytest.raises(jwks_module.JwksUnavailableError):
        jwks_module.get_signing_key(JWKS_URL, id_token_signing.KID)
    assert endpoint.calls == 1

    clock[0] += jwks_module._JWKS_RETRY_SECONDS
    with pytest.raises(jwks_module.JwksUnavailableError):
        jwks_module.get_signing_key(JWKS_URL, id_token_signing.KID)
    assert endpoint.calls == 2


def test_unknown_kid_interval_starts_when_a_slow_fetch_finishes(endpoint, clock):
    jwks_module.get_signing_key(JWKS_URL, id_token_signing.KID)
    real_call = FakeJwksEndpoint.__call__

    def slow(self, url, **kwargs):
        clock[0] += 30
        return real_call(self, url, **kwargs)

    endpoint.__class__ = type("SlowEndpoint", (FakeJwksEndpoint,), {"__call__": slow})

    with pytest.raises(jwks_module.UnknownSigningKeyError):
        jwks_module.get_signing_key(JWKS_URL, "made-up")
    assert endpoint.calls == 2

    # 61 seconds after the fetch started, but only 31 after it finished
    clock[0] += jwks_module._JWKS_UNKNOWN_KID_REFETCH_SECONDS - 29
    with pytest.raises(jwks_module.UnknownSigningKeyError):
        jwks_module.get_signing_key(JWKS_URL, "made-up")
    assert endpoint.calls == 2
