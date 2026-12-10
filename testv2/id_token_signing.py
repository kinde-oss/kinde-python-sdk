"""
A stand-in for Kinde's signing key, for tests.

The SDK verifies the ID token's signature (RS256) against Kinde's JWKS. Tests
sign their tokens with ``sign()`` and, through the autouse fixture in
``testv2/conftest.py``, the SDK looks the key up here instead of fetching
Kinde's JWKS. The key is generated per test run, so no private key is kept
in the repository. It's passed to worker processes started by the run through
an environment variable, so they can verify each other's tokens.
"""

import os

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from kinde_sdk.auth.jwks import UnknownSigningKeyError

KID = "test-signing-key"
_KEY_ENV = "KINDE_SDK_TEST_SIGNING_KEY"


def _load_or_create_key():
    pem = os.environ.get(_KEY_ENV)
    if pem:
        return serialization.load_pem_private_key(pem.encode(), password=None)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    os.environ[_KEY_ENV] = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    return key


PRIVATE_KEY = _load_or_create_key()
PUBLIC_KEY = PRIVATE_KEY.public_key()


def sign(claims, key=PRIVATE_KEY, kid=KID):
    """A JWT with ``claims``, signed like Kinde signs its tokens."""
    headers = {"kid": kid} if kid else {}
    return jwt.encode(claims, key, algorithm="RS256", headers=headers)


def jwks():
    """A JWKS document holding the test key, as Kinde's endpoint serves it."""
    jwk = jwt.algorithms.RSAAlgorithm.to_jwk(PUBLIC_KEY, as_dict=True)
    return {"keys": [{**jwk, "kid": KID, "use": "sig", "alg": "RS256"}]}


def get_signing_key(jwks_url, kid):
    """Stands in for ``kinde_sdk.auth.jwks.get_signing_key``."""
    if kid != KID:
        raise UnknownSigningKeyError(f"No Kinde signing key matches kid {kid!r}")
    return PUBLIC_KEY
