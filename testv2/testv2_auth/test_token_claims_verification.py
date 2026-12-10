"""
TokenManager.get_claims() returns only claims whose signature is verified.

Permission, role, feature flag and step-up checks all read claims through
get_claims(). Claims saved in session storage next to the tokens (which may be
a cookie) are never trusted: the token itself is verified against Kinde's keys.
The autouse ``kinde_signing_key`` fixture stands in for Kinde's JWKS.
"""

import time
from unittest.mock import patch

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from kinde_sdk.auth import jwks as jwks_module
from kinde_sdk.auth.token_manager import TokenManager
from kinde_sdk.auth.user_session import UserSession
from testv2 import id_token_signing
from testv2.id_token_signing import sign

HOST = "https://example.kinde.com"
CLIENT_ID = "claims_client"
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def manager(monkeypatch):
    TokenManager.reset_instances()
    monkeypatch.delenv("KINDE_HOST", raising=False)
    monkeypatch.setitem(UserSession.client_hosts, CLIENT_ID, HOST)
    yield TokenManager("user_1", CLIENT_ID, None, f"{HOST}/oauth2/token")
    TokenManager.reset_instances()


def access_claims(**claims):
    return {"sub": "kp_user", "iss": HOST, "permissions": ["read"], **claims}


def id_claims(**claims):
    return {"sub": "kp_user", "iss": HOST, "aud": [CLIENT_ID], "acr": "mfa", **claims}


def test_verified_claims_are_returned(manager):
    manager.set_tokens({"access_token": sign(access_claims()), "id_token": sign(id_claims())})

    assert manager.get_claims()["permissions"] == ["read"]
    assert manager.get_claims("id_token")["acr"] == "mfa"


def test_claims_saved_with_a_restored_session_are_not_trusted(manager):
    # A stored session whose saved claims were edited: they grant more than
    # the token does
    manager.tokens = {
        "access_token": sign(access_claims()),
        "access_token_claims": access_claims(permissions=["read", "admin"]),
        "id_token": sign(id_claims(acr="pwd")),
        "id_token_claims": id_claims(acr="mfa"),
    }

    assert manager.get_claims()["permissions"] == ["read"]
    assert manager.get_claims("id_token")["acr"] == "pwd"


@pytest.mark.parametrize(
    "token",
    [
        pytest.param(sign(access_claims(), key=OTHER_KEY), id="other-key"),
        pytest.param(sign(access_claims(), key=OTHER_KEY, kid="unknown"), id="unknown-kid"),
        pytest.param(sign(access_claims(), kid=None), id="no-kid"),
        pytest.param(
            jwt.encode(access_claims(), None, algorithm="none", headers={"kid": id_token_signing.KID}),
            id="alg-none",
        ),
        pytest.param(sign(access_claims(iss="https://attacker.example")), id="other-issuer"),
        pytest.param(sign({"sub": "kp_user", "permissions": ["read"]}), id="no-issuer"),
        pytest.param("not-a-jwt", id="malformed"),
    ],
)
def test_access_token_that_fails_verification_has_no_claims(manager, token):
    manager.tokens = {"access_token": token, "access_token_claims": access_claims()}

    assert manager.get_claims() == {}
    assert manager.get_claim("permissions") == {"name": "permissions", "value": None}


def test_id_token_for_another_client_has_no_claims(manager):
    manager.tokens = {"id_token": sign(id_claims(aud=["other_client"]))}

    assert manager.get_claims("id_token") == {}


def test_access_token_needs_no_audience(manager):
    manager.tokens = {"access_token": sign(access_claims(aud=["https://api.example.com"]))}

    assert manager.get_claims()["permissions"] == ["read"]


def test_expired_token_still_has_claims(manager):
    # Expiry is get_access_token()'s job: it refreshes the token
    manager.tokens = {"access_token": sign(access_claims(exp=int(time.time()) - 60))}

    assert manager.get_claims()["permissions"] == ["read"]


def test_no_configured_host_means_no_claims(manager, monkeypatch):
    monkeypatch.delitem(UserSession.client_hosts, CLIENT_ID)
    manager.tokens = {"access_token": sign(access_claims())}

    assert manager.get_claims() == {}


def test_kinde_host_from_the_environment_is_used(manager, monkeypatch):
    monkeypatch.delitem(UserSession.client_hosts, CLIENT_ID)
    monkeypatch.setenv("KINDE_HOST", f"{HOST}/")
    manager.tokens = {"access_token": sign(access_claims())}

    assert manager.get_claims()["permissions"] == ["read"]


def test_keys_unavailable_means_no_claims_until_they_are_back(manager, monkeypatch):
    def unavailable(jwks_url, kid):
        raise jwks_module.JwksUnavailableError("down")

    manager.tokens = {"access_token": sign(access_claims())}
    monkeypatch.setattr("kinde_sdk.auth.token_manager.get_signing_key", unavailable)
    assert manager.get_claims() == {}

    monkeypatch.setattr(
        "kinde_sdk.auth.token_manager.get_signing_key", id_token_signing.get_signing_key
    )
    assert manager.get_claims()["permissions"] == ["read"]


def test_verified_claims_are_cached_per_token(manager):
    lookups = []

    def lookup(jwks_url, kid):
        lookups.append((jwks_url, kid))
        return id_token_signing.get_signing_key(jwks_url, kid)

    with patch("kinde_sdk.auth.token_manager.get_signing_key", lookup):
        manager.set_tokens({"access_token": sign(access_claims(jti="first"))})
        for _ in range(3):
            assert manager.get_claims()["jti"] == "first"
        assert lookups == [(f"{HOST}/.well-known/jwks", id_token_signing.KID)]

        # A refresh brings a new token: it's verified again
        manager.set_tokens({"access_token": sign(access_claims(jti="second"))})
        assert manager.get_claims()["jti"] == "second"
        assert len(lookups) == 2
