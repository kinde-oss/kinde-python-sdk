"""
Security regression tests for the OAuth callback (``OAuth.handle_redirect``).

Covers:
  * state is always required: a callback is rejected unless a login was
    started by the SDK in this session (state stored) and the callback
    presents the same state (login CSRF / authorization code injection),
  * a nonce must have been stored for the login, the token response must
    contain an ID token, and its ``nonce`` claim must match the nonce sent
    in the authorization request,
  * stored state / nonce are single-use and cleared after the callback.

The standalone tests use the real in-memory storage path (null framework);
the Flask / FastAPI tests drive the real ``/login`` and ``/callback`` routes.
Only the network calls (token endpoint, userinfo) are mocked.
"""
import asyncio
import base64
import hashlib
import tempfile
import time
import warnings
from collections import deque
from unittest.mock import patch, MagicMock, AsyncMock
from urllib.parse import urlparse, parse_qs

import jwt
import pytest

from kinde_sdk.auth.oauth import OAuth, PENDING_LOGIN_TTL, pending_login_key
from kinde_sdk.core.exceptions import KindeLoginException
from kinde_sdk.core.framework.framework_factory import FrameworkFactory
from kinde_sdk.core.storage.storage_manager import StorageManager

CLIENT_ID = "test_client_id"
REDIRECT_URI = "http://localhost/callback"


def _id_token(**claims):
    payload = {"sub": "kp_user", "aud": CLIENT_ID, "iss": "https://example.kinde.com",
               "exp": int(time.time()) + 3600}
    payload.update(claims)
    # A claim passed as None is left out of the token
    payload = {k: v for k, v in payload.items() if v is not None}
    # Signature is irrelevant here: the SDK doesn't verify the ID token's
    # signature (the token comes straight from the token endpoint).
    return jwt.encode(payload, "test-secret-key-of-sufficient-length-123", algorithm="HS256")


def _token_response(id_token=None, include_id_token=True):
    resp = MagicMock()
    resp.status_code = 200
    body = {
        "access_token": jwt.encode({"sub": "kp_user"}, "test-secret-key-of-sufficient-length-123", algorithm="HS256"),
        "token_type": "bearer",
        "expires_in": 3600,
    }
    if include_id_token:
        body["id_token"] = id_token
    resp.json.return_value = body
    resp.text = "ok"
    return resp


def _query(url):
    return {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}


@pytest.fixture
def isolated_singletons():
    """Isolate the process-wide StorageManager / FrameworkFactory singletons."""
    sm = StorageManager()
    saved = (sm._storage, sm._device_id, sm._storage_type)
    with patch.object(FrameworkFactory, "_framework_instance", None):
        yield
    sm._storage, sm._device_id, sm._storage_type = saved


@pytest.fixture
def standalone_oauth(isolated_singletons):
    oauth = OAuth(
        client_id=CLIENT_ID,
        client_secret="test_client_secret",
        redirect_uri=REDIRECT_URI,
        host="https://example.kinde.com",
    )
    return oauth


@pytest.fixture
def network():
    """Mock the token endpoint and userinfo lookup."""
    with patch("kinde_sdk.auth.oauth.requests.post") as post, \
         patch("kinde_sdk.auth.oauth.helper_get_user_details", new=AsyncMock(return_value={"id": "kp_user"})):
        yield post


def _storage():
    return StorageManager()


def _pending():
    """The standalone sign-ins in progress, as stored (one record per state)."""
    return [
        value
        for key, value in _storage()._storage._storage.items()
        if key.startswith("user:pending:")
    ]


# ---------------------------------------------------------------------------
# Standalone (null framework, real memory storage)
# ---------------------------------------------------------------------------

class TestCallbackStateStandalone:

    def test_callback_without_state_rejected_when_state_stored(self, standalone_oauth, network):
        """(a) A callback with no `state` param must not reach token exchange."""
        asyncio.run(standalone_oauth.login())
        assert len(_pending()) == 1

        network.return_value = _token_response(_id_token(nonce="whatever"))
        with pytest.raises(KindeLoginException):
            asyncio.run(standalone_oauth.handle_redirect("attacker_code", "victim", None))
        network.assert_not_called()

    def test_callback_with_empty_state_rejected_when_state_stored(self, standalone_oauth, network):
        asyncio.run(standalone_oauth.login())
        network.return_value = _token_response(_id_token(nonce="whatever"))
        with pytest.raises(KindeLoginException):
            asyncio.run(standalone_oauth.handle_redirect("attacker_code", "victim", ""))
        network.assert_not_called()

    def test_callback_with_wrong_state_rejected(self, standalone_oauth, network):
        asyncio.run(standalone_oauth.login())
        network.return_value = _token_response(_id_token(nonce="whatever"))
        with pytest.raises(KindeLoginException):
            asyncio.run(standalone_oauth.handle_redirect("code", "victim", "not-the-state"))
        network.assert_not_called()

    def test_state_is_single_use(self, standalone_oauth, network):
        q = _query(asyncio.run(standalone_oauth.login()))
        network.return_value = _token_response(_id_token(nonce=q["nonce"]))
        asyncio.run(standalone_oauth.handle_redirect("code", "u1", q["state"]))
        assert _pending() == []

        network.reset_mock()
        with pytest.raises(KindeLoginException):
            asyncio.run(standalone_oauth.handle_redirect("code", "u1", q["state"]))
        network.assert_not_called()

    def test_forged_callback_cannot_clear_pending_state(self, standalone_oauth, network):
        """A rejected callback must not consume the pending state; otherwise an
        attacker could send one forged callback to clear it and a second,
        state-less one that would then be accepted."""
        q = _query(asyncio.run(standalone_oauth.login()))
        with pytest.raises(KindeLoginException):
            asyncio.run(standalone_oauth.handle_redirect("code", "victim", "not-the-state"))
        with pytest.raises(KindeLoginException):
            asyncio.run(standalone_oauth.handle_redirect("attacker_code", "victim", None))
        network.assert_not_called()

        # The victim's genuine callback still completes.
        network.return_value = _token_response(_id_token(nonce=q["nonce"]))
        asyncio.run(standalone_oauth.handle_redirect("code", "victim", q["state"]))
        assert network.call_count == 1
        assert _pending() == []


def _challenge(verifier):
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


class TestOverlappingSignInsStandalone:
    """Standalone storage is shared by every user, so each sign-in in progress
    is kept under its own state instead of one fixed set of keys."""

    def test_overlapping_sign_ins_both_complete(self, standalone_oauth, network):
        first = _query(asyncio.run(standalone_oauth.login()))
        second = _query(asyncio.run(standalone_oauth.login()))

        for user_id, q in (("u1", first), ("u2", second)):
            network.return_value = _token_response(_id_token(nonce=q["nonce"]))
            asyncio.run(standalone_oauth.handle_redirect("code", user_id, q["state"]))
            # Each callback redeems its code with its own PKCE verifier
            sent = network.call_args.kwargs["data"]
            assert _challenge(sent["code_verifier"]) == q["code_challenge"]

        assert network.call_count == 2
        assert _pending() == []

    def test_sign_ins_that_interleave_keep_their_own_verifier(self, standalone_oauth):
        """login() awaits between choosing the state and the PKCE verifier."""
        import kinde_sdk.auth.oauth as oauth_module
        generate = oauth_module.generate_pkce_pair

        async def both():
            first_can_finish = asyncio.Event()
            calls = []

            async def first_finishes_last(length):
                calls.append(length)
                pair = await generate(length)
                if len(calls) == 1:
                    await first_can_finish.wait()
                return pair

            with patch.object(oauth_module, "generate_pkce_pair", first_finishes_last):
                first = asyncio.create_task(standalone_oauth.login())
                await asyncio.sleep(0)
                second = await standalone_oauth.login()
                first_can_finish.set()
                return await first, second

        for url in asyncio.run(both()):
            q = _query(url)
            login = _storage().get(pending_login_key(q["state"]))
            assert login["nonce"] == q["nonce"]
            assert _challenge(login["code_verifier"]) == q["code_challenge"]

    def test_sign_in_that_was_never_finished_expires(self, standalone_oauth, network):
        q = _query(asyncio.run(standalone_oauth.login()))
        key = pending_login_key(q["state"])
        expired = time.time() - PENDING_LOGIN_TTL - 1
        _storage().setItems(key, {**_storage().get(key), "created_at": expired})

        network.return_value = _token_response(_id_token(nonce=q["nonce"]))
        with pytest.raises(KindeLoginException):
            asyncio.run(standalone_oauth.handle_redirect("code", "u1", q["state"]))
        network.assert_not_called()
        assert _pending() == []

    def test_abandoned_sign_ins_are_removed_by_a_later_login(self, standalone_oauth):
        asyncio.run(standalone_oauth.login())
        asyncio.run(standalone_oauth.login())
        assert len(_pending()) == 2
        # Both were started more than the time limit ago
        standalone_oauth._pending_logins = deque(
            (started - PENDING_LOGIN_TTL - 1, key) for started, key in standalone_oauth._pending_logins
        )

        latest = _query(asyncio.run(standalone_oauth.login()))

        assert [login["state"] for login in _pending()] == [latest["state"]]


class TestCallbackBoundToBrowserStandalone:
    """Without a framework the SDK has no browser session, so the app passes the
    state it saved in the browser (`expected_state`) and the SDK compares."""

    def test_callback_in_the_browser_that_started_it_is_accepted(self, standalone_oauth, network):
        q = _query(asyncio.run(standalone_oauth.login({"state": "state-chosen-by-the-app"})))
        assert q["state"] == "state-chosen-by-the-app"
        network.return_value = _token_response(_id_token(nonce=q["nonce"]))

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            asyncio.run(standalone_oauth.handle_redirect(
                "code", "u1", q["state"], expected_state="state-chosen-by-the-app"
            ))

        assert standalone_oauth._session_manager.get_token_manager("u1") is not None

    @pytest.mark.parametrize("in_this_browser", ["another-sign-in", "", None])
    def test_callback_delivered_to_another_browser_is_rejected(self, standalone_oauth, network, in_this_browser):
        """A callback link that someone else started: the state is valid, but
        this browser was never given it (it has another one, or no cookie)."""
        q = _query(asyncio.run(standalone_oauth.login()))
        network.return_value = _token_response(_id_token(nonce=q["nonce"]))

        with pytest.raises(KindeLoginException):
            asyncio.run(standalone_oauth.handle_redirect(
                "code", "victim", q["state"], expected_state=in_this_browser
            ))

        network.assert_not_called()
        assert standalone_oauth._session_manager.get_token_manager("victim") is None
        # The sign-in is still there for the browser that started it
        assert [login["state"] for login in _pending()] == [q["state"]]

    def test_error_callback_delivered_to_another_browser_is_rejected(self, standalone_oauth):
        q = _query(asyncio.run(standalone_oauth.login()))

        with pytest.raises(KindeLoginException, match="Invalid state"):
            asyncio.run(standalone_oauth.handle_redirect(
                None, None, q["state"], error="access_denied", expected_state=None
            ))

        assert len(_pending()) == 1

    def test_callback_without_expected_state_warns_once(self, standalone_oauth, network):
        for user_id in ("u1", "u2"):
            q = _query(asyncio.run(standalone_oauth.login()))
            network.return_value = _token_response(_id_token(nonce=q["nonce"]))
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                asyncio.run(standalone_oauth.handle_redirect("code", user_id, q["state"]))
            messages = [str(w.message) for w in caught if w.category is RuntimeWarning]
            # Still accepted; the advice is given on the first callback only
            assert len([m for m in messages if "expected_state" in m]) == (1 if user_id == "u1" else 0)


class TestCallbackNoLoginInProgressStandalone:
    """Nothing stored (no SDK-started login in this session / already logged in)."""

    @pytest.mark.parametrize("state", [None, "", "attacker-state"])
    def test_callback_rejected_when_no_login_in_progress(self, standalone_oauth, network, state):
        assert _pending() == []
        network.return_value = _token_response(_id_token(nonce="x"))
        with pytest.raises(KindeLoginException):
            asyncio.run(standalone_oauth.handle_redirect("attacker_code", "victim", state))
        network.assert_not_called()
        assert standalone_oauth._session_manager.get_token_manager("victim") is None

    def test_callback_rejected_after_completed_login(self, standalone_oauth, network):
        """Once a login has completed, a further (forged) callback is rejected
        and does not replace the established session."""
        q = _query(asyncio.run(standalone_oauth.login()))
        network.return_value = _token_response(_id_token(nonce=q["nonce"]))
        asyncio.run(standalone_oauth.handle_redirect("code", "victim", q["state"]))
        network.reset_mock()

        for state in (None, q["state"]):
            with pytest.raises(KindeLoginException):
                asyncio.run(standalone_oauth.handle_redirect("attacker_code", "victim", state))
        network.assert_not_called()


class TestCallbackNonceStandalone:

    def test_valid_state_and_nonce_accepted(self, standalone_oauth, network):
        q = _query(asyncio.run(standalone_oauth.login()))
        verifier = _pending()[0]["code_verifier"]
        network.return_value = _token_response(_id_token(nonce=q["nonce"]))

        result = asyncio.run(standalone_oauth.handle_redirect("code", "u1", q["state"]))

        assert result["user"] == {"id": "kp_user"}
        sent = network.call_args.kwargs["data"]
        assert sent["code"] == "code"
        assert sent["code_verifier"] == verifier

    def test_id_token_with_wrong_nonce_rejected(self, standalone_oauth, network):
        """(b) An ID token whose nonce doesn't match the stored nonce is rejected."""
        q = _query(asyncio.run(standalone_oauth.login()))
        network.return_value = _token_response(_id_token(nonce="attacker-nonce"))
        with pytest.raises(KindeLoginException):
            asyncio.run(standalone_oauth.handle_redirect("code", "u1", q["state"]))
        # No session must have been established for the user
        assert standalone_oauth._session_manager.get_token_manager("u1") is None
        assert _pending() == []

    def test_id_token_without_nonce_rejected(self, standalone_oauth, network):
        """(b) An ID token with no nonce claim is rejected when a nonce was sent."""
        q = _query(asyncio.run(standalone_oauth.login()))
        network.return_value = _token_response(_id_token())
        with pytest.raises(KindeLoginException):
            asyncio.run(standalone_oauth.handle_redirect("code", "u1", q["state"]))
        assert standalone_oauth._session_manager.get_token_manager("u1") is None

    def test_undecodable_id_token_rejected(self, standalone_oauth, network):
        q = _query(asyncio.run(standalone_oauth.login()))
        network.return_value = _token_response("not-a-jwt")
        with pytest.raises(KindeLoginException):
            asyncio.run(standalone_oauth.handle_redirect("code", "u1", q["state"]))

    def test_token_response_without_id_token_rejected(self, standalone_oauth, network):
        """Without an ID token the nonce can't be checked, so a swapped code from an
        authorization request without `openid` must not establish a session."""
        q = _query(asyncio.run(standalone_oauth.login()))
        network.return_value = _token_response(include_id_token=False)
        with pytest.raises(KindeLoginException):
            asyncio.run(standalone_oauth.handle_redirect("code", "u1", q["state"]))
        assert standalone_oauth._session_manager.get_token_manager("u1") is None

    def test_missing_stored_nonce_rejected_before_token_exchange(self, standalone_oauth, network):
        """Losing the stored nonce must not turn nonce validation off."""
        q = _query(asyncio.run(standalone_oauth.login()))
        key = pending_login_key(q["state"])
        _storage().setItems(key, {**_storage().get(key), "nonce": None})
        network.return_value = _token_response(_id_token(nonce=q["nonce"]))
        with pytest.raises(KindeLoginException):
            asyncio.run(standalone_oauth.handle_redirect("code", "u1", q["state"]))
        network.assert_not_called()
        assert standalone_oauth._session_manager.get_token_manager("u1") is None

    @pytest.mark.parametrize("claims", [
        {"iss": "https://attacker.example"},
        {"aud": "another_client"},
        {"exp": int(time.time()) - 3600},
        {"exp": None},
    ], ids=["wrong-issuer", "wrong-audience", "expired", "no-expiry"])
    def test_id_token_with_bad_issuer_audience_or_expiry_rejected(self, standalone_oauth, network, claims):
        """The signature isn't checked, but the issuer, audience and expiry are."""
        q = _query(asyncio.run(standalone_oauth.login()))
        network.return_value = _token_response(_id_token(nonce=q["nonce"], **claims))
        with pytest.raises(KindeLoginException):
            asyncio.run(standalone_oauth.handle_redirect("code", "u1", q["state"]))
        assert standalone_oauth._session_manager.get_token_manager("u1") is None

    def test_id_token_issuer_with_trailing_slash_accepted(self, standalone_oauth, network):
        q = _query(asyncio.run(standalone_oauth.login()))
        network.return_value = _token_response(_id_token(nonce=q["nonce"], iss="https://example.kinde.com/"))
        result = asyncio.run(standalone_oauth.handle_redirect("code", "u1", q["state"]))
        assert result["user"] == {"id": "kp_user"}


# ---------------------------------------------------------------------------
# Flask routes
# ---------------------------------------------------------------------------

@pytest.fixture
def flask_client(isolated_singletons, monkeypatch):
    from flask import Flask
    monkeypatch.setenv("SECRET_KEY", "test-secret")
    monkeypatch.setenv("SESSION_FILE_DIR", tempfile.mkdtemp(prefix="kinde_cb_test_"))
    app = Flask(__name__)
    OAuth(
        client_id=CLIENT_ID,
        client_secret="test_client_secret",
        redirect_uri=REDIRECT_URI,
        host="https://example.kinde.com",
        framework="flask",
        app=app,
    )
    app.config["TESTING"] = True
    return app.test_client()


class TestFlaskCallback:

    def test_built_in_callback_does_not_ask_for_expected_state(self, flask_client, network):
        q = _query(flask_client.get("/login").headers["Location"])
        network.return_value = _token_response(_id_token(nonce=q["nonce"]))

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            r = flask_client.get(f"/callback?code=code&state={q['state']}")

        assert r.status_code == 302
        assert not [w for w in caught if "expected_state" in str(w.message)]

    def test_callback_without_state_rejected(self, flask_client, network):
        r = flask_client.get("/login")
        assert r.status_code == 302
        network.return_value = _token_response(_id_token(nonce="x"))

        r = flask_client.get("/callback?code=attacker_code")

        assert r.status_code == 400
        network.assert_not_called()

    @pytest.mark.parametrize("qs", ["code=attacker_code", "code=attacker_code&state=attacker-state"])
    def test_callback_rejected_when_no_login_in_progress(self, flask_client, network, qs):
        network.return_value = _token_response(_id_token(nonce="x"))
        r = flask_client.get(f"/callback?{qs}")
        assert r.status_code == 400
        network.assert_not_called()

    def test_callback_wrong_nonce_rejected(self, flask_client, network):
        q = _query(flask_client.get("/login").headers["Location"])
        network.return_value = _token_response(_id_token(nonce="attacker-nonce"))
        r = flask_client.get(f"/callback?code=c&state={q['state']}")
        assert r.status_code == 400

    def test_callback_without_code_rejected_and_keeps_pending_login(self, flask_client, network):
        q = _query(flask_client.get("/login").headers["Location"])
        r = flask_client.get(f"/callback?state={q['state']}")
        assert r.status_code == 400
        network.assert_not_called()

        network.return_value = _token_response(_id_token(nonce=q["nonce"]))
        r = flask_client.get(f"/callback?code=c&state={q['state']}")
        assert r.status_code == 302
        assert network.call_args.kwargs["data"].get("code_verifier")

    def test_callback_happy_path(self, flask_client, network):
        q = _query(flask_client.get("/login").headers["Location"])
        network.return_value = _token_response(_id_token(nonce=q["nonce"]))
        r = flask_client.get(f"/callback?code=c&state={q['state']}")
        assert r.status_code == 302
        assert network.call_count == 1

    def test_unexpected_callback_error_returns_500_without_details(self, flask_client, network):
        q = _query(flask_client.get("/login").headers["Location"])
        failure = AsyncMock(side_effect=RuntimeError("internal-detail-do-not-show"))

        with patch.object(OAuth, "handle_redirect", failure):
            r = flask_client.get(f"/callback?code=c&state={q['state']}")

        assert failure.await_count == 1
        assert r.status_code == 500
        body = r.get_data(as_text=True)
        assert "internal-detail-do-not-show" not in body
        assert "RuntimeError" not in body
        with flask_client.session_transaction() as session:
            assert "user_id" not in session


# ---------------------------------------------------------------------------
# FastAPI routes
# ---------------------------------------------------------------------------

@pytest.fixture
def fastapi_client(isolated_singletons):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from starlette.middleware.sessions import SessionMiddleware
    app = FastAPI()
    OAuth(
        client_id=CLIENT_ID,
        client_secret="test_client_secret",
        redirect_uri=REDIRECT_URI,
        host="https://example.kinde.com",
        framework="fastapi",
        app=app,
    )
    app.add_middleware(SessionMiddleware, secret_key="test-secret")
    return TestClient(app, raise_server_exceptions=False, follow_redirects=False)


class TestFastAPICallback:

    def test_callback_without_state_rejected(self, fastapi_client, network):
        r = fastapi_client.get("/login")
        assert r.status_code in (302, 307)
        network.return_value = _token_response(_id_token(nonce="x"))

        r = fastapi_client.get("/callback?code=attacker_code")

        assert r.status_code == 400
        network.assert_not_called()

    @pytest.mark.parametrize("qs", ["code=attacker_code", "code=attacker_code&state=attacker-state"])
    def test_callback_rejected_when_no_login_in_progress(self, fastapi_client, network, qs):
        network.return_value = _token_response(_id_token(nonce="x"))
        r = fastapi_client.get(f"/callback?{qs}")
        assert r.status_code == 400
        network.assert_not_called()

    def test_callback_wrong_nonce_rejected(self, fastapi_client, network):
        q = _query(fastapi_client.get("/login").headers["location"])
        network.return_value = _token_response(_id_token(nonce="attacker-nonce"))
        r = fastapi_client.get(f"/callback?code=c&state={q['state']}")
        assert r.status_code == 400

    def test_callback_without_code_rejected_and_keeps_pending_login(self, fastapi_client, network):
        q = _query(fastapi_client.get("/login").headers["location"])
        r = fastapi_client.get(f"/callback?state={q['state']}")
        assert r.status_code == 400
        network.assert_not_called()

        # State, nonce and code verifier weren't consumed: the genuine callback still completes
        network.return_value = _token_response(_id_token(nonce=q["nonce"]))
        r = fastapi_client.get(f"/callback?code=c&state={q['state']}")
        assert r.status_code in (302, 307)
        assert network.call_args.kwargs["data"].get("code_verifier")

    def test_callback_happy_path(self, fastapi_client, network):
        q = _query(fastapi_client.get("/login").headers["location"])
        network.return_value = _token_response(_id_token(nonce=q["nonce"]))
        r = fastapi_client.get(f"/callback?code=c&state={q['state']}")
        assert r.status_code in (302, 307)
        assert network.call_count == 1

    def test_unexpected_callback_error_returns_500_without_details(self, fastapi_client, network):
        q = _query(fastapi_client.get("/login").headers["location"])
        failure = AsyncMock(side_effect=RuntimeError("internal-detail-do-not-show"))

        with patch.object(OAuth, "handle_redirect", failure):
            r = fastapi_client.get(f"/callback?code=c&state={q['state']}")

        assert failure.await_count == 1
        assert r.status_code == 500
        assert "internal-detail-do-not-show" not in r.text
        assert "RuntimeError" not in r.text
