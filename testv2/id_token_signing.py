"""
A stand-in for Kinde's signing key, for tests.

The SDK verifies the ID token's signature (RS256) against Kinde's JWKS. Tests
sign their tokens with ``sign()`` and, through the autouse fixture in
``testv2/conftest.py``, the SDK looks the key up here instead of fetching
Kinde's JWKS. The key is generated per process, so no private key is kept in
the repository.
"""

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

from kinde_sdk.auth.jwks import UnknownSigningKeyError

KID = "test-signing-key"
PRIVATE_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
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
