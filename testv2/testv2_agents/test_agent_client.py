import asyncio
import contextlib
import json
import os
import stat
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from kinde_sdk.agents import (
    AgentConfigError,
    AuthorizationError,
    AuthorizationRequiredError,
    DiscoveryError,
    FileAgentStorage,
    InMemoryAgentStorage,
    KindeAgentClient,
    PendingAuthorization,
    RegistrationError,
    TokenRequestError,
)
from kinde_sdk.agents.client import (
    _LoopbackListener,
    authorization_server_metadata_urls,
    protected_resource_metadata_urls,
    resource_covers,
)
from testv2.testv2_agents.kinde_fake import APP_ID, DOMAIN, ISSUER, RESOURCE_URL, FakeKinde

CIMD_URL = "https://agent.onzs.co.za/oauth/client-metadata.json"
REDIRECT = "http://127.0.0.1:8765/callback"
REGISTRATION_KEY = f"dcr|{RESOURCE_URL}|default"


@pytest.fixture
def fake():
    return FakeKinde()


def make_client(fake: FakeKinde, **options) -> KindeAgentClient:
    async def browser(url: str) -> str:
        return fake.authorize(url)

    options.setdefault("authorization_handler", browser)
    options.setdefault("redirect_uri", REDIRECT)
    return KindeAgentClient(RESOURCE_URL, http_client=fake.async_client(), **options)


def client_with_handler(handler, **options) -> KindeAgentClient:
    """A CIMD client whose HTTP calls go through ``handler`` (sync or async) instead of the fake directly."""
    fake = options.pop("fake")
    client = make_client(fake, client_metadata_url=CIMD_URL, **options)
    client._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return client


def is_grant(request: httpx.Request, grant: str) -> bool:
    return request.url.path.endswith("/token") and f"grant_type={grant}".encode() in request.content


def form_of(request: httpx.Request) -> dict:
    return {k: v[0] for k, v in parse_qs(request.content.decode()).items()}


def query_of(url: str) -> dict:
    return {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}


class TestHelpers:
    def test_metadata_urls(self):
        assert protected_resource_metadata_urls("https://api.example.com/mcp/") == [
            "https://api.example.com/.well-known/oauth-protected-resource/mcp",
            "https://api.example.com/.well-known/oauth-protected-resource",
        ]
        assert authorization_server_metadata_urls(ISSUER) == [
            f"{DOMAIN}/.well-known/oauth-authorization-server/oauth2/agents/{APP_ID}",
            f"{DOMAIN}/.well-known/openid-configuration/oauth2/agents/{APP_ID}",
            f"{ISSUER}/.well-known/openid-configuration",
        ]

    @pytest.mark.parametrize(
        "prm_resource, expected",
        [
            ("https://api.example.com/mcp", True),
            ("https://api.example.com/mcp/", True),
            ("https://api.example.com/", True),
            ("https://API.example.com:443/mcp", True),
            ("https://api.example.com/other", False),
            ("https://api.example.com/mc", False),
            ("https://evil.example.com/mcp", False),
            ("http://api.example.com/mcp", False),
            ("https://api.example.com/mcp?tenant=blue", False),
        ],
    )
    def test_resource_covers(self, prm_resource, expected):
        assert resource_covers(prm_resource, RESOURCE_URL) is expected

    def test_resource_covers_compares_the_query(self):
        blue = "https://api.example.com/mcp?tenant=blue"
        assert resource_covers(blue, blue) is True
        assert resource_covers("https://api.example.com/mcp?tenant=green", blue) is False
        assert resource_covers(RESOURCE_URL, blue) is False

    def test_metadata_urls_keep_the_resource_query(self):
        assert protected_resource_metadata_urls("https://api.example.com/mcp?tenant=blue") == [
            "https://api.example.com/.well-known/oauth-protected-resource/mcp?tenant=blue",
            "https://api.example.com/.well-known/oauth-protected-resource",
        ]
        assert protected_resource_metadata_urls("https://api.example.com/?tenant=blue") == [
            "https://api.example.com/.well-known/oauth-protected-resource?tenant=blue",
            "https://api.example.com/.well-known/oauth-protected-resource",
        ]

    def test_rejects_insecure_resource(self):
        with pytest.raises(AgentConfigError):
            KindeAgentClient("http://api.example.com/mcp")


class TestCimdFlow:
    async def test_full_flow_uses_cimd_without_registration(self, fake):
        client = make_client(fake, client_metadata_url=CIMD_URL)
        response = await client.request("POST", json={"jsonrpc": "2.0"})
        assert response.status_code == 200
        assert fake.count("/register") == 0

        token_request = next(r for r in fake.requests if r.url.path.endswith("/token"))
        form = form_of(token_request)
        assert form["client_id"] == CIMD_URL
        assert "client_secret" not in form
        assert form["resource"] == RESOURCE_URL
        assert "authorization" not in token_request.headers

        info = await client.get_token_info()
        assert info["client_id"] == CIMD_URL
        assert info["scopes"] == ["offline"]
        assert info["has_refresh_token"] is True
        assert "access_token" not in info

    async def test_authorization_request(self, fake):
        client = make_client(fake, client_metadata_url=CIMD_URL)
        pending = await client.begin_authorization()
        query = query_of(pending.authorization_url)
        assert pending.authorization_url.startswith(f"{ISSUER}/authorize?")
        assert query["client_id"] == CIMD_URL
        assert query["scope"] == "offline"
        assert query["code_challenge_method"] == "S256"
        assert len(query["state"]) >= 8
        assert query["resource"] == RESOURCE_URL
        assert pending.code_verifier not in repr(pending)

    async def test_discovery_uses_path_insertion_only(self, fake):
        client = make_client(fake, client_metadata_url=CIMD_URL)
        await client.discover()
        urls = [str(r.url) for r in fake.requests]
        assert urls == [
            "https://api.example.com/.well-known/oauth-protected-resource/mcp",
            f"{DOMAIN}/.well-known/oauth-authorization-server/oauth2/agents/{APP_ID}",
        ]

    async def test_never_sends_openid(self, fake):
        client = make_client(fake, client_metadata_url=CIMD_URL, scopes=["openid", "offline", "profile"])
        pending = await client.begin_authorization()
        assert query_of(pending.authorization_url)["scope"] == "offline profile"

    async def test_falls_back_to_dcr_when_cimd_unsupported(self, fake):
        fake.as_metadata["client_id_metadata_document_supported"] = False
        client = make_client(fake, client_metadata_url=CIMD_URL)
        await client.connect()
        assert fake.count("/register") == 1


class TestDcrFlow:
    async def test_registers_and_uses_returned_secret(self, fake):
        storage = InMemoryAgentStorage()
        client = make_client(fake, storage=storage, client_name="Onzs Agent")
        await client.connect()

        register = next(r for r in fake.requests if r.url.path.endswith("/register"))
        body = json.loads(register.content)
        assert body["token_endpoint_auth_method"] == "none"
        assert body["redirect_uris"] == [REDIRECT]
        assert body["client_name"] == "Onzs Agent"
        assert "scope" not in body and "resource" not in body

        token_form = form_of(next(r for r in fake.requests if r.url.path.endswith("/token")))
        registration = await storage.get_registration(REGISTRATION_KEY)
        assert token_form["client_id"] == registration["client_id"]
        assert token_form["client_secret"] == registration["client_secret"]
        assert registration["token_endpoint_auth_method"] == "client_secret_post"

    async def test_reuses_stored_registration(self, fake):
        storage = InMemoryAgentStorage()
        await make_client(fake, storage=storage).connect()
        await storage.delete_tokens(f"{RESOURCE_URL}|default")
        await make_client(fake, storage=storage).connect()
        assert fake.count("/register") == 1

    async def test_reregisters_when_expiring_within_a_day(self, fake):
        fake.secret_expires_in = 3600
        storage = InMemoryAgentStorage()
        await make_client(fake, storage=storage).connect()
        await storage.delete_tokens(f"{RESOURCE_URL}|default")
        await make_client(fake, storage=storage).connect()
        assert fake.count("/register") == 2
        # The code is exchanged by the same client that started the attempt
        exchange = [r for r in fake.requests if b"grant_type=authorization_code" in r.content][-1]
        assert form_of(exchange)["client_id"] == list(fake.registrations)[-1]

    async def test_invalid_redirect_uri_surfaces_description(self, fake):
        fake.register_status = 400
        fake.register_error = {
            "error": "invalid_redirect_uri",
            "error_description": "redirect host agent.example.org is not a trusted agent host",
        }
        with pytest.raises(RegistrationError, match="agent.example.org is not a trusted agent host"):
            await make_client(fake).connect()

    async def test_non_json_registration_response(self, fake):
        fake._register = lambda request: httpx.Response(201, content=b"<html>ok</html>")
        with pytest.raises(RegistrationError, match="not JSON"):
            await make_client(fake).connect()

    async def test_non_string_client_id_in_registration(self, fake):
        fake._register = lambda request: httpx.Response(201, json={"client_id": 123, "client_secret": "s"})
        with pytest.raises(RegistrationError, match="no client_id"):
            await make_client(fake).connect()

    async def test_non_string_client_secret_in_registration(self, fake):
        fake._register = lambda request: httpx.Response(201, json={"client_id": "c", "client_secret": 123})
        with pytest.raises(RegistrationError, match="invalid client_secret"):
            await make_client(fake).connect()

    async def test_public_registration_without_secret(self, fake):
        storage = InMemoryAgentStorage()
        fake_register = fake._register

        def without_secret(request):
            body = fake_register(request).json()
            del body["client_secret"]
            body["token_endpoint_auth_method"] = "none"
            fake.registrations[body["client_id"]]["client_secret"] = None
            return httpx.Response(201, json=body)

        fake._register = without_secret
        await make_client(fake, storage=storage).connect()
        registration = await storage.get_registration(REGISTRATION_KEY)
        assert registration["client_secret"] is None
        assert registration["token_endpoint_auth_method"] == "none"
        exchange = next(r for r in fake.requests if b"grant_type=authorization_code" in r.content)
        assert "client_secret" not in form_of(exchange)

    async def test_accounts_get_their_own_registrations(self, fake):
        storage = InMemoryAgentStorage()
        await make_client(fake, storage=storage, account="a").connect()
        await make_client(fake, storage=storage, account="b").connect()
        a = await storage.get_registration(f"dcr|{RESOURCE_URL}|a")
        b = await storage.get_registration(f"dcr|{RESOURCE_URL}|b")
        assert a["client_id"] != b["client_id"]

    async def test_forget_leaves_other_accounts_working(self, fake):
        storage = InMemoryAgentStorage()
        await make_client(fake, storage=storage, account="a").connect()
        b = make_client(fake, storage=storage, account="b")
        await b.connect()
        await make_client(fake, storage=storage, account="a").disconnect(forget=True)
        assert await storage.get_registration(f"dcr|{RESOURCE_URL}|a") is None
        # b still refreshes with its own registration
        tokens = await storage.get_tokens(f"{RESOURCE_URL}|b")
        tokens["expires_at"] = time.time() - 10
        await storage.set_tokens(f"{RESOURCE_URL}|b", tokens)
        assert await b.refresh(stale_access_token=tokens["access_token"]) is not None
        assert fake.count("/register") == 2

    async def test_new_redirect_uri_replaces_the_registration(self, fake):
        storage = InMemoryAgentStorage()
        await make_client(fake, storage=storage, redirect_uri="http://127.0.0.1:8001/callback").connect()
        await storage.delete_tokens(f"{RESOURCE_URL}|default")
        await make_client(fake, storage=storage, redirect_uri="http://127.0.0.1:8002/callback").connect()
        assert fake.count("/register") == 2
        # One registration slot per account, holding the latest
        registration = await storage.get_registration(REGISTRATION_KEY)
        assert registration["redirect_uri"] == "http://127.0.0.1:8002/callback"
        assert set(storage._registrations) == {REGISTRATION_KEY}

    async def test_invalid_client_keeps_a_newer_registration(self, fake):
        storage = InMemoryAgentStorage()
        client = make_client(fake, storage=storage)
        await client.connect()
        tokens = await storage.get_tokens(f"{RESOURCE_URL}|default")
        # Another process re-registered this account since these tokens were issued
        newer = {**(await storage.get_registration(REGISTRATION_KEY)), "client_id": "newer"}
        await storage.set_registration(REGISTRATION_KEY, newer)
        await client._drop_registration({"client_id": tokens["client_id"], "registration_key": REGISTRATION_KEY})
        assert (await storage.get_registration(REGISTRATION_KEY))["client_id"] == "newer"

    async def test_invalid_client_on_code_exchange_drops_registration(self, fake):
        storage = InMemoryAgentStorage()

        async def browser(url: str) -> str:
            callback = fake.authorize(url)
            fake.registrations.clear()  # Kinde dropped the registration mid sign-in
            return callback

        with pytest.raises(TokenRequestError, match="invalid_client"):
            await make_client(fake, storage=storage, authorization_handler=browser).connect()
        assert await storage.get_registration(REGISTRATION_KEY) is None
        # The next sign-in registers again and works
        await make_client(fake, storage=storage).connect()
        assert fake.count("/register") == 2

    async def test_tokens_for_a_replaced_registration_need_a_new_sign_in(self, fake):
        storage = InMemoryAgentStorage()
        await make_client(fake, storage=storage, redirect_uri="http://127.0.0.1:8001/callback").connect()
        old_tokens = await storage.get_tokens(f"{RESOURCE_URL}|default")
        # Another sign-in on a new port replaced this account's registration
        await make_client(fake, storage=storage, redirect_uri="http://127.0.0.1:8002/callback").authorize()
        assert fake.count("/register") == 2
        await storage.set_tokens(f"{RESOURCE_URL}|default", {**old_tokens, "expires_at": time.time() - 10})
        client = make_client(fake, storage=storage, redirect_uri="http://127.0.0.1:8002/callback")
        assert await client.refresh(stale_access_token=old_tokens["access_token"]) is None
        assert await storage.get_tokens(f"{RESOURCE_URL}|default") is None

    async def test_abandoned_sign_in_keeps_the_registration_and_tokens(self, fake):
        storage = InMemoryAgentStorage()
        await make_client(fake, storage=storage, redirect_uri="http://127.0.0.1:8001/callback").connect()
        key = f"{RESOURCE_URL}|default"
        tokens, registration = await storage.get_tokens(key), await storage.get_registration(REGISTRATION_KEY)
        # A sign-in on a new port registers again, but the user never finishes it
        client = make_client(fake, storage=storage, redirect_uri="http://127.0.0.1:8002/callback")
        pending = await client.begin_authorization()
        assert fake.count("/register") == 2
        assert pending.registration["client_id"] == pending.client_id != registration["client_id"]
        assert await storage.get_registration(REGISTRATION_KEY) == registration
        # The existing tokens still refresh with their own registration
        await storage.set_tokens(key, {**tokens, "expires_at": time.time() - 10})
        refreshed = await client.refresh(stale_access_token=tokens["access_token"])
        assert refreshed["access_token"] != tokens["access_token"]
        assert refreshed["client_id"] == registration["client_id"]

    async def test_new_registration_is_saved_when_its_sign_in_completes(self, fake):
        storage = InMemoryAgentStorage()
        await make_client(fake, storage=storage, redirect_uri="http://127.0.0.1:8001/callback").connect()
        client = make_client(fake, storage=storage, redirect_uri="http://127.0.0.1:8002/callback")
        pending = await client.begin_authorization()
        callback = fake.authorize(pending.authorization_url)
        # A server-hosted agent stores the attempt between the login and callback routes
        restored = PendingAuthorization.from_dict(json.loads(json.dumps(pending.to_dict())))
        await client.complete_authorization(restored, callback)
        registration = await storage.get_registration(REGISTRATION_KEY)
        assert registration == pending.registration
        assert (await storage.get_tokens(f"{RESOURCE_URL}|default"))["client_id"] == registration["client_id"]
        assert "secret" not in repr(pending)

    async def test_failed_exchange_with_a_new_registration_keeps_the_old_one(self, fake):
        storage = InMemoryAgentStorage()
        await make_client(fake, storage=storage, redirect_uri="http://127.0.0.1:8001/callback").connect()
        old = await storage.get_registration(REGISTRATION_KEY)

        async def browser(url: str) -> str:
            callback = fake.authorize(url)
            del fake.registrations[query_of(url)["client_id"]]  # Kinde dropped the new registration
            return callback

        client = make_client(
            fake, storage=storage, redirect_uri="http://127.0.0.1:8002/callback", authorization_handler=browser
        )
        with pytest.raises(TokenRequestError, match="invalid_client"):
            await client.authorize()
        assert await storage.get_registration(REGISTRATION_KEY) == old

    async def test_pending_registration_must_match_its_client(self, fake):
        storage = InMemoryAgentStorage()
        await make_client(fake, storage=storage, redirect_uri="http://127.0.0.1:8001/callback").connect()
        client = make_client(fake, storage=storage, redirect_uri="http://127.0.0.1:8002/callback")
        pending = await client.begin_authorization()
        callback = fake.authorize(pending.authorization_url)
        pending.registration = {**pending.registration, "client_id": "someone-else"}
        with pytest.raises(AuthorizationError, match="doesn't match"):
            await client.complete_authorization(pending, callback)

    @pytest.mark.parametrize("value", ["2030-01-01", True, [1]])
    async def test_invalid_secret_expiry_in_registration(self, fake, value):
        fake._register = lambda request: httpx.Response(
            201, json={"client_id": "c", "client_secret": "s", "client_secret_expires_at": value}
        )
        with pytest.raises(RegistrationError, match="client_secret_expires_at"):
            await make_client(fake).connect()

    @pytest.mark.parametrize("storage_class", ["memory", "file"])
    async def test_drop_registration_is_compare_and_delete(self, fake, tmp_path, storage_class):
        storage = InMemoryAgentStorage() if storage_class == "memory" else FileAgentStorage(str(tmp_path / "t.json"))
        client = make_client(fake, storage=storage)
        await storage.set_registration(REGISTRATION_KEY, {"client_id": "newer"})
        await client._drop_registration({"client_id": "older", "registration_key": REGISTRATION_KEY})
        assert (await storage.get_registration(REGISTRATION_KEY))["client_id"] == "newer"
        await client._drop_registration({"client_id": "newer", "registration_key": REGISTRATION_KEY})
        assert await storage.get_registration(REGISTRATION_KEY) is None

    async def test_drop_registration_without_compare_and_delete(self, fake):
        class BasicStorage:
            """A custom store with only the required methods."""

            def __init__(self):
                self.inner = InMemoryAgentStorage()

            def __getattr__(self, name):
                if name == "delete_registration_if_client":
                    raise AttributeError(name)
                return getattr(self.inner, name)

        storage = BasicStorage()
        client = make_client(fake, storage=storage)
        await storage.set_registration(REGISTRATION_KEY, {"client_id": "newer"})
        await client._drop_registration({"client_id": "older", "registration_key": REGISTRATION_KEY})
        assert (await storage.get_registration(REGISTRATION_KEY))["client_id"] == "newer"
        await client._drop_registration({"client_id": "newer", "registration_key": REGISTRATION_KEY})
        assert await storage.get_registration(REGISTRATION_KEY) is None

    async def test_too_many_registrations(self, fake):
        fake.register_status = 429
        with pytest.raises(RegistrationError, match="try again later"):
            await make_client(fake).connect()

    async def test_invalid_client_on_refresh_reregisters(self, fake):
        storage = InMemoryAgentStorage()
        client = make_client(fake, storage=storage)
        await client.connect()
        fake.registrations.clear()  # Kinde forgot the registration (expired)
        tokens = await storage.get_tokens(f"{RESOURCE_URL}|default")
        tokens["expires_at"] = time.time() - 10
        await storage.set_tokens(f"{RESOURCE_URL}|default", tokens)
        response = await client.request("GET")
        assert response.status_code == 200
        assert fake.count("/register") == 2


class TestTokens:
    async def test_proactive_refresh_keeps_unrotated_refresh_token(self, fake):
        storage = InMemoryAgentStorage()
        client = make_client(fake, client_metadata_url=CIMD_URL, storage=storage)
        await client.connect()
        key = f"{RESOURCE_URL}|default"
        before = await storage.get_tokens(key)
        await storage.set_tokens(key, {**before, "expires_at": time.time() + 30})
        await client.request("GET")
        after = await storage.get_tokens(key)
        assert after["access_token"] != before["access_token"]
        assert after["refresh_token"] == before["refresh_token"]
        refresh = next(r for r in fake.requests if r.url.path.endswith("/token") and b"refresh_token" in r.content)
        assert form_of(refresh)["resource"] == RESOURCE_URL

    async def test_rotated_refresh_token_replaces_old(self, fake):
        fake.rotate_refresh_tokens = True
        storage = InMemoryAgentStorage()
        client = make_client(fake, client_metadata_url=CIMD_URL, storage=storage)
        await client.connect()
        key = f"{RESOURCE_URL}|default"
        before = await storage.get_tokens(key)
        await client.refresh()
        assert (await storage.get_tokens(key))["refresh_token"] != before["refresh_token"]

    async def test_concurrent_401s_share_one_refresh(self, fake):
        client = make_client(fake, client_metadata_url=CIMD_URL)
        await client.connect()
        stale = await client.get_access_token()
        fake.active_tokens.clear()  # the resource now rejects the access token
        rejected = []
        all_rejected = asyncio.Event()

        async def handler(request):
            if request.url.host == "api.example.com" and request.headers.get("authorization") == f"Bearer {stale}":
                # Hold every 401 until all callers have one, so they really wait on refresh together
                rejected.append(request)
                if len(rejected) == 5:
                    all_rejected.set()
                await asyncio.wait_for(all_rejected.wait(), 5)
            return fake.handle(request)

        client._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        responses = await asyncio.gather(*(client.request("GET") for _ in range(5)))
        assert all(r.status_code == 200 for r in responses)
        assert len(rejected) == 5
        assert len([r for r in fake.requests if is_grant(r, "refresh_token")]) == 1

    async def test_signs_in_again_when_the_refreshed_token_is_refused(self, fake):
        refused = set()

        def handler(request):
            response = fake.handle(request)
            if is_grant(request, "refresh_token"):
                refused.add(response.json()["access_token"])  # the resource refuses refreshed tokens too
            bearer = request.headers.get("authorization", "")[7:]
            if request.url.host == "api.example.com" and bearer in refused:
                return httpx.Response(401, headers={"WWW-Authenticate": 'Bearer error="invalid_token"'})
            return response

        client = client_with_handler(handler, fake=fake)
        await client.connect()
        refused.add(await client.get_access_token())
        response = await client.request("GET")
        assert response.status_code == 200
        assert len([r for r in fake.requests if is_grant(r, "authorization_code")]) == 2

    async def test_scope_missing_from_the_token_response_is_the_requested_scope(self, fake):
        def handler(request):
            response = fake.handle(request)
            if request.url.path.endswith("/token"):
                body = {k: v for k, v in response.json().items() if k != "scope"}
                return httpx.Response(response.status_code, json=body)
            return response

        client = client_with_handler(handler, fake=fake, scopes=["offline", "email"])
        await client.connect()
        assert (await client.get_token_info())["scopes"] == ["offline", "email"]

    async def test_short_lived_tokens_are_not_refreshed_on_every_call(self, fake):
        def handler(request):
            response = fake.handle(request)
            if request.url.path.endswith("/token") and response.status_code == 200:
                return httpx.Response(200, json={**response.json(), "expires_in": 60})
            return response

        client = client_with_handler(handler, fake=fake)
        await client.connect()
        for _ in range(3):
            assert (await client.request("GET")).status_code == 200
        assert not [r for r in fake.requests if is_grant(r, "refresh_token")]

    def test_refresh_margin_is_at_most_half_the_lifetime(self):
        now = time.time()
        assert KindeAgentClient._expiring({"expires_at": now + 40, "expires_in": 60}) is False
        assert KindeAgentClient._expiring({"expires_at": now + 20, "expires_in": 60}) is True
        # Long-lived, and tokens stored before the lifetime was kept: the usual 60 seconds
        assert KindeAgentClient._expiring({"expires_at": now + 50, "expires_in": 86400}) is True
        assert KindeAgentClient._expiring({"expires_at": now + 50}) is True
        assert KindeAgentClient._expiring({"expires_at": now + 120}) is False

    @pytest.mark.parametrize("storage_class", ["memory", "file", "basic"])
    async def test_invalid_grant_keeps_tokens_another_client_just_rotated(self, fake, tmp_path, storage_class):
        class BasicStorage:
            """A custom store with only the required methods."""

            def __init__(self):
                self.inner = InMemoryAgentStorage()

            def __getattr__(self, name):
                if name == "delete_tokens_if_refresh_token":
                    raise AttributeError(name)
                return getattr(self.inner, name)

        storage = {
            "memory": InMemoryAgentStorage,
            "file": lambda: FileAgentStorage(str(tmp_path / "t.json")),
            "basic": BasicStorage,
        }[storage_class]()
        fake.rotate_refresh_tokens = True
        other = make_client(fake, client_metadata_url=CIMD_URL, storage=storage)
        await other.connect()

        async def handler(request):
            if is_grant(request, "refresh_token"):
                # The other client (another process) rotates the same refresh token first
                await other.refresh()
            return fake.handle(request)

        client = client_with_handler(handler, fake=fake, storage=storage)
        tokens = await client.refresh()
        stored = await storage.get_tokens(f"{RESOURCE_URL}|default")
        assert stored is not None and tokens == stored
        assert stored["refresh_token"] in fake.refresh_tokens

    async def test_invalid_client_keeps_tokens_another_client_just_saved(self, fake):
        storage = InMemoryAgentStorage()
        await make_client(fake, storage=storage).connect()
        key = f"{RESOURCE_URL}|default"
        old = await storage.get_tokens(key)
        newer = {**old, "access_token": "newer-access", "refresh_token": "newer-refresh"}

        async def handler(request):
            if is_grant(request, "refresh_token"):
                # Another process signs in again and saves a new pair before Kinde answers
                await storage.set_tokens(key, newer)
                return httpx.Response(401, json={"error": "invalid_client"})
            return fake.handle(request)

        client = make_client(fake, storage=storage)
        client._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        assert await client.refresh() == newer
        assert await storage.get_tokens(key) == newer

    async def test_missing_registration_keeps_tokens_another_client_just_saved(self, fake):
        storage = InMemoryAgentStorage()
        client = make_client(fake, storage=storage)
        await client.connect()
        key = f"{RESOURCE_URL}|default"
        old = await storage.get_tokens(key)
        newer = {**old, "access_token": "newer-access", "refresh_token": "newer-refresh"}

        async def no_identity(tokens):
            # Another process replaced the registration and saved a new pair in the meantime
            await storage.set_tokens(key, newer)
            return None

        client._identity_for_tokens = no_identity
        assert await client.refresh() == newer
        assert await storage.get_tokens(key) == newer

    async def test_invalid_grant_restarts_sign_in(self, fake):
        client = make_client(fake, client_metadata_url=CIMD_URL)
        await client.connect()
        fake.active_tokens.clear()
        fake.refresh_tokens.clear()
        response = await client.request("GET")
        assert response.status_code == 200
        assert fake.count("/authorize") == 0  # the handler stands in for the browser
        assert len([r for r in fake.requests if b"authorization_code" in r.content]) == 2

    async def test_step_up_on_insufficient_scope(self, fake):
        fake.resource_required_scope = "email"
        client = make_client(fake, client_metadata_url=CIMD_URL)
        response = await client.request("GET")
        assert response.status_code == 200
        assert (await client.get_token_info())["scopes"] == ["offline", "email"]

    async def test_token_never_sent_to_another_origin(self, fake):
        client = make_client(fake, client_metadata_url=CIMD_URL)
        with pytest.raises(AgentConfigError):
            await client.request("GET", "https://evil.example.com/steal")

    async def test_relative_path_on_resource_origin(self, fake):
        client = make_client(fake, client_metadata_url=CIMD_URL)
        response = await client.request("GET", "/mcp/tools")
        assert str(response.request.url) == "https://api.example.com/mcp/tools"

    async def test_disconnect_revokes_and_clears(self, fake):
        storage = InMemoryAgentStorage()
        client = make_client(fake, storage=storage)
        await client.connect()
        refresh_token = (await storage.get_tokens(f"{RESOURCE_URL}|default"))["refresh_token"]
        await client.disconnect(forget=True)
        revoke = fake.requests[-1]
        form = form_of(revoke)
        assert str(revoke.url) == f"{ISSUER}/revoke"
        assert form["token"] == refresh_token
        assert form["token_type_hint"] == "refresh_token"
        assert "client_secret" in form  # DCR client: same auth as the token endpoint
        assert await client.get_token_info() is None
        assert await storage.get_registration(REGISTRATION_KEY) is None

    async def test_disconnect_forget_without_tokens_drops_registration(self, fake):
        storage = InMemoryAgentStorage()
        client = make_client(fake, storage=storage)
        await client.connect()
        await storage.delete_tokens(f"{RESOURCE_URL}|default")  # e.g. after invalid_grant
        await client.disconnect(forget=True)
        assert await storage.get_registration(REGISTRATION_KEY) is None

    async def test_disconnect_forget_works_without_discovery(self, fake):
        storage = InMemoryAgentStorage()
        client = make_client(fake, storage=storage)
        await client.connect()
        await storage.delete_tokens(f"{RESOURCE_URL}|default")
        fake.prm = None  # discovery now fails
        client._metadata_at = 0
        await client.disconnect(forget=True)
        assert await storage.get_registration(REGISTRATION_KEY) is None

    async def test_disconnect_forget_finds_registration_under_bound_port(self, fake):
        async def open_browser(url: str):
            callback = fake.authorize(url)

            async def follow():
                async with httpx.AsyncClient() as browser:
                    await browser.get(callback)

            asyncio.get_running_loop().create_task(follow())

        storage = InMemoryAgentStorage()
        # The default redirect has no port, so the registration is stored under the port the listener bound
        client = KindeAgentClient(
            RESOURCE_URL, storage=storage, open_browser=open_browser, http_client=fake.async_client()
        )
        await client.connect()
        key = (await storage.get_tokens(f"{RESOURCE_URL}|default"))["registration_key"]
        assert (await storage.get_registration(key))["redirect_uri"] != "http://127.0.0.1/callback"
        await storage.delete_tokens(f"{RESOURCE_URL}|default")
        await client.disconnect(forget=True)
        assert await storage.get_registration(key) is None

    async def test_disconnect_never_revokes_at_a_new_issuer(self, fake):
        storage = InMemoryAgentStorage()
        client = make_client(fake, storage=storage)
        await client.connect()
        key = f"{RESOURCE_URL}|default"
        tokens = await storage.get_tokens(key)
        await storage.set_tokens(key, {**tokens, "issuer": "https://old.example.com"})
        client._metadata_at = 0
        await client.disconnect()
        assert fake.count("/revoke") == 0
        assert await storage.get_tokens(key) is None

    async def test_refresh_never_sends_tokens_to_a_new_issuer(self, fake):
        storage = InMemoryAgentStorage()
        client = make_client(fake, client_metadata_url=CIMD_URL, storage=storage)
        await client.connect()
        key = f"{RESOURCE_URL}|default"
        tokens = await storage.get_tokens(key)
        await storage.set_tokens(key, {**tokens, "issuer": "https://old.example.com"})
        client._metadata_at = 0  # metadata cache expired, so refresh() discovers again
        assert await client.refresh() is None
        assert not [r for r in fake.requests if b"grant_type=refresh_token" in r.content]

    async def test_tokens_dropped_when_issuer_changes(self, fake):
        storage = InMemoryAgentStorage()
        client = make_client(fake, client_metadata_url=CIMD_URL, storage=storage)
        await client.connect()
        tokens = await storage.get_tokens(f"{RESOURCE_URL}|default")
        await storage.set_tokens(f"{RESOURCE_URL}|default", {**tokens, "issuer": "https://old.example.com"})
        await client.discover(force=True)
        assert await storage.get_tokens(f"{RESOURCE_URL}|default") is None


class TestDiscovery:
    async def test_remote_resource_cannot_point_metadata_at_loopback(self, fake):
        client = make_client(fake, client_metadata_url=CIMD_URL)
        challenge = httpx.Response(
            401, headers={"WWW-Authenticate": 'Bearer resource_metadata="http://127.0.0.1:9/admin"'}
        )
        await client.discover(challenge)
        assert not [r for r in fake.requests if r.url.host == "127.0.0.1"]

    async def test_remote_resource_cannot_name_a_loopback_issuer(self, fake):
        fake.prm["authorization_servers"] = ["http://127.0.0.1:9/oauth2"]
        with pytest.raises(DiscoveryError, match="authorization server on a loopback"):
            await make_client(fake, client_metadata_url=CIMD_URL).discover()
        assert not [r for r in fake.requests if r.url.host == "127.0.0.1"]

    @pytest.mark.parametrize("endpoint", ["token_endpoint", "registration_endpoint", "revocation_endpoint"])
    async def test_remote_authorization_server_cannot_name_loopback_endpoints(self, fake, endpoint):
        fake.as_metadata[endpoint] = "http://localhost:9/admin"
        with pytest.raises(DiscoveryError, match="loopback"):
            await make_client(fake).discover()

    async def test_loopback_resource_may_use_a_loopback_issuer(self):
        local = KindeAgentClient("http://localhost:3001/mcp")
        await local._refuse_internal_from_public("http://127.0.0.1:8000/oauth2", "issuer")
        with pytest.raises(DiscoveryError):
            await KindeAgentClient(RESOURCE_URL)._refuse_internal_from_public("http://127.0.0.1:8000/oauth2", "issuer")

    @pytest.mark.parametrize(
        "issuer",
        [
            "https://10.0.0.5/oauth2",
            "https://192.168.1.10/oauth2",
            "https://169.254.169.254/latest",  # cloud metadata service
            "https://[fd00::1]/oauth2",
            "https://[::ffff:10.0.0.5]/oauth2",
            "https://100.64.0.1/oauth2",
        ],
    )
    async def test_public_resource_cannot_name_a_private_issuer(self, fake, issuer):
        fake.prm["authorization_servers"] = [issuer]
        with pytest.raises(DiscoveryError, match="private or link-local"):
            await make_client(fake, client_metadata_url=CIMD_URL).discover()
        assert len(fake.requests) == 1  # only the resource's own metadata was fetched

    async def test_public_resource_cannot_name_a_hostname_that_resolves_to_a_private_address(self, fake, dns):
        dns["auth.internal.example"] = ["93.184.216.34", "10.0.0.5"]
        fake.prm["authorization_servers"] = ["https://auth.internal.example/oauth2"]
        with pytest.raises(DiscoveryError, match="private or link-local"):
            await make_client(fake, client_metadata_url=CIMD_URL).discover()

    async def test_public_resource_cannot_name_private_endpoints(self, fake, dns):
        dns["token.internal.example"] = ["192.168.0.20"]
        fake.as_metadata["token_endpoint"] = "https://token.internal.example/token"
        with pytest.raises(DiscoveryError, match="token endpoint on a loopback, private"):
            await make_client(fake).discover()

    async def test_public_resource_cannot_point_metadata_at_a_private_address(self, fake):
        client = make_client(fake, client_metadata_url=CIMD_URL)
        challenge = httpx.Response(
            401, headers={"WWW-Authenticate": 'Bearer resource_metadata="https://169.254.169.254/latest"'}
        )
        await client.discover(challenge)
        assert not [r for r in fake.requests if r.url.host == "169.254.169.254"]

    async def test_private_resource_may_use_a_private_issuer(self, dns):
        dns["mcp.corp.example"] = ["10.1.2.3"]
        client = KindeAgentClient("https://mcp.corp.example/mcp")
        await client._refuse_internal_from_public("https://10.0.0.5/oauth2", "issuer")

    async def test_allow_private_network_opts_out(self):
        client = KindeAgentClient(RESOURCE_URL, allow_private_network=True)
        await client._refuse_internal_from_public("https://10.0.0.5/oauth2", "issuer")

    async def test_unresolvable_host_is_left_to_the_request(self, dns):
        dns["nowhere.example"] = []
        await KindeAgentClient(RESOURCE_URL)._refuse_internal_from_public("https://nowhere.example/x", "issuer")

    async def test_sends_the_resource_the_metadata_names(self, fake):
        fake.prm["resource"] = "https://api.example.com/"  # a parent of the URL the agent calls
        storage = InMemoryAgentStorage()
        client = make_client(fake, client_metadata_url=CIMD_URL, storage=storage)
        authorizations = []

        async def browser(url):
            authorizations.append(url)
            return fake.authorize(url)

        client.authorization_handler = browser
        assert (await client.request("GET")).status_code == 200
        await client.refresh()
        assert query_of(authorizations[0])["resource"] == "https://api.example.com/"
        grants = [form_of(r) for r in fake.requests if r.url.path.endswith("/token")]
        assert [grant["resource"] for grant in grants] == ["https://api.example.com/"] * 2
        # Requests still go to the URL the developer gave
        assert any(str(r.url) == RESOURCE_URL for r in fake.requests)

    async def test_falls_back_to_challenge_when_well_known_missing(self, fake):
        fake.serve_prm_at_well_known = False
        client = make_client(fake, client_metadata_url=CIMD_URL)
        await client.discover()
        assert any(r.url.path == "/hidden-prm" for r in fake.requests)

    async def test_prm_for_other_resource_aborts(self, fake):
        fake.prm["resource"] = "https://other.example.com/mcp"
        with pytest.raises(DiscoveryError, match="different resource"):
            await make_client(fake).discover()

    async def test_issuer_mismatch_aborts(self, fake):
        fake.as_metadata["issuer"] = DOMAIN
        with pytest.raises(DiscoveryError, match="issuer mismatch"):
            await make_client(fake).discover()

    async def test_missing_s256_aborts(self, fake):
        del fake.as_metadata["code_challenge_methods_supported"]
        with pytest.raises(DiscoveryError, match="S256"):
            await make_client(fake).discover()

    async def test_metadata_cached(self, fake):
        client = make_client(fake, client_metadata_url=CIMD_URL)
        await client.discover()
        await client.discover()
        assert len(fake.requests) == 2


class TestAuthorizationStep:
    async def test_code_never_exchanged_with_a_new_issuer(self, fake):
        client = make_client(fake, client_metadata_url=CIMD_URL)
        pending = await client.begin_authorization()
        callback = fake.authorize(pending.authorization_url)
        other = {
            **client._as_metadata,
            "issuer": "https://evil.example.com",
            "token_endpoint": "https://evil.example.com/t",
        }

        async def discover(*args, **kwargs):
            return other

        client.discover = discover
        with pytest.raises(AuthorizationError, match="changed since sign-in started"):
            await client.complete_authorization(pending, callback)
        assert not [r for r in fake.requests if r.url.host == "evil.example.com"]

    async def test_state_mismatch(self, fake):
        client = make_client(fake, client_metadata_url=CIMD_URL)
        pending = await client.begin_authorization()
        callback = fake.authorize(pending.authorization_url).replace(pending.state, "x" * 43)
        with pytest.raises(AuthorizationError, match="state"):
            await client.complete_authorization(pending, callback)

    async def test_forged_callback_does_not_use_up_the_attempt(self, fake):
        client = make_client(fake, client_metadata_url=CIMD_URL)
        pending = await client.begin_authorization()
        for forged in (f"{REDIRECT}?code=forged", f"{REDIRECT}?code=forged&state={'x' * 43}"):
            with pytest.raises(AuthorizationError, match="state"):
                await client.complete_authorization(pending, forged)
        assert pending.used is False
        # The real callback still works
        await client.complete_authorization(pending, fake.authorize(pending.authorization_url))
        assert pending.used is True

    async def test_pending_is_single_use_and_serialisable(self, fake):
        client = make_client(fake, client_metadata_url=CIMD_URL)
        pending = PendingAuthorization.from_dict((await client.begin_authorization()).to_dict())
        callback = fake.authorize(pending.authorization_url)
        await client.complete_authorization(pending, callback)
        with pytest.raises(AuthorizationError, match="already used"):
            await client.complete_authorization(pending, callback)

    async def test_error_on_callback(self, fake):
        client = make_client(fake, client_metadata_url=CIMD_URL)
        pending = await client.begin_authorization()
        callback = f"{REDIRECT}?error=invalid_client&error_description=untrusted&state={pending.state}"
        with pytest.raises(AuthorizationError, match="Trusted agent hosts"):
            await client.complete_authorization(pending, callback)

    async def test_wrong_iss_on_callback(self, fake):
        client = make_client(fake, client_metadata_url=CIMD_URL)
        pending = await client.begin_authorization()
        callback = fake.authorize(pending.authorization_url).replace(f"iss={ISSUER}", "iss=https://evil.example.com")
        with pytest.raises(AuthorizationError, match="different authorization server"):
            await client.complete_authorization(pending, callback)

    async def test_server_hosted_agent_without_handler(self, fake):
        client = KindeAgentClient(
            RESOURCE_URL,
            client_metadata_url=CIMD_URL,
            redirect_uri="https://agent.onzs.co.za/oauth/callback",
            http_client=fake.async_client(),
        )
        with pytest.raises(AuthorizationRequiredError):
            await client.connect()
        pending = await client.begin_authorization()
        await client.complete_authorization(pending, fake.authorize(pending.authorization_url))
        assert (await client.request("GET")).status_code == 200

    async def test_loopback_listener(self, fake):
        opened = []

        forged = []

        async def open_browser(url: str):
            opened.append(url)
            callback = fake.authorize(url)

            async def follow():
                async with httpx.AsyncClient() as browser:
                    # Another local process calls the callback first: ignored, and sign-in still completes
                    redirect = query_of(url)["redirect_uri"]
                    forged.append((await browser.get(f"{redirect}?code=x&state=wrong")).status_code)
                    await browser.get(callback)

            asyncio.get_running_loop().create_task(follow())

        client = KindeAgentClient(
            RESOURCE_URL,
            client_metadata_url=CIMD_URL,
            open_browser=open_browser,
            http_client=fake.async_client(),
            callback_timeout_seconds=5,
        )
        await client.connect()
        redirect_uri = query_of(opened[0])["redirect_uri"]
        assert forged == [404]
        assert redirect_uri.startswith("http://127.0.0.1:") and redirect_uri.endswith("/callback")
        assert (await client.get_token_info())["client_id"] == CIMD_URL


async def test_loopback_listener_keeps_the_redirect_query():
    listener = _LoopbackListener("http://127.0.0.1/callback?tenant=1")
    await listener.start()
    try:
        assert listener.redirect_uri.startswith("http://127.0.0.1:")
        assert listener.redirect_uri.endswith("/callback?tenant=1")
        listener.expected_state = "s"
        async with httpx.AsyncClient() as browser:
            response = await browser.get(listener.redirect_uri + "&code=c&state=s")
        assert response.status_code == 200
        assert query_of(await listener.wait(1)) == {"tenant": "1", "code": "c", "state": "s"}
    finally:
        await listener.close()


class TestFileStorage:
    async def test_round_trip_with_private_permissions(self, tmp_path):
        path = tmp_path / "agent" / "tokens.json"
        storage = FileAgentStorage(str(path))
        await storage.set_tokens("k", {"access_token": "a"})
        await storage.set_registration("r", {"client_id": "c"})
        assert await FileAgentStorage(str(path)).get_tokens("k") == {"access_token": "a"}
        assert await storage.get_registration("r") == {"client_id": "c"}
        if os.name == "posix":
            # Windows reports 0666 for any writable file; there the folder's access rules apply
            assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
        await storage.delete_tokens("k")
        assert await storage.get_tokens("k") is None

    async def test_concurrent_processes_do_not_lose_updates(self, tmp_path):
        path = str(tmp_path / "tokens.json")
        script = (
            "import asyncio, sys\n"
            "from kinde_sdk.agents import FileAgentStorage\n"
            "async def main():\n"
            "    storage = FileAgentStorage(sys.argv[1])\n"
            "    for i in range(25):\n"
            "        await storage.set_tokens(f'{sys.argv[2]}-{i}', {'access_token': 'a'})\n"
            "asyncio.run(main())\n"
        )
        processes = [
            await asyncio.create_subprocess_exec(sys.executable, "-c", script, path, f"p{n}") for n in range(4)
        ]
        assert [await p.wait() for p in processes] == [0, 0, 0, 0]
        storage = FileAgentStorage(path)
        for n in range(4):
            for i in range(25):
                assert await storage.get_tokens(f"p{n}-{i}") is not None


    async def test_failed_lock_closes_the_file_and_keeps_the_error(self, tmp_path, monkeypatch):
        from kinde_sdk.agents import storage as storage_module

        calls = []

        class FakeMsvcrt:
            LK_LOCK, LK_UNLCK = 1, 0

            @staticmethod
            def locking(fd, mode, size):
                calls.append(mode)
                if mode == FakeMsvcrt.LK_LOCK:
                    raise OSError("lock timed out")  # what Windows does after about 10 seconds

        closed = []
        real_close = os.close
        monkeypatch.setattr(storage_module, "fcntl", None)
        monkeypatch.setattr(storage_module, "msvcrt", FakeMsvcrt, raising=False)
        monkeypatch.setattr(storage_module.os, "close", lambda fd: (closed.append(fd), real_close(fd)))
        storage = FileAgentStorage(str(tmp_path / "tokens.json"))
        with pytest.raises(OSError, match="lock timed out"):
            await storage.set_tokens("k", {"access_token": "a"})
        assert calls == [FakeMsvcrt.LK_LOCK]  # never unlocks a lock it didn't get
        assert len(closed) == 1

class TestConcurrentSignIn:
    async def test_concurrent_first_requests_sign_in_once(self, fake):
        signins = []

        async def browser(url: str) -> str:
            signins.append(url)
            await asyncio.sleep(0.01)
            return fake.authorize(url)

        client = make_client(fake, client_metadata_url=CIMD_URL, authorization_handler=browser)
        responses = await asyncio.gather(*(client.request("GET") for _ in range(5)))
        assert all(r.status_code == 200 for r in responses)
        assert len(signins) == 1

    async def test_concurrent_dead_tokens_sign_in_once(self, fake):
        signins = []

        async def browser(url: str) -> str:
            signins.append(url)
            await asyncio.sleep(0.01)
            return fake.authorize(url)

        client = make_client(fake, client_metadata_url=CIMD_URL, authorization_handler=browser)
        await client.connect()
        fake.active_tokens.clear()
        fake.refresh_tokens.clear()
        responses = await asyncio.gather(*(client.request("GET") for _ in range(5)))
        assert all(r.status_code == 200 for r in responses)
        assert len(signins) == 2  # the first connect, then one shared sign-in


class TestReviewRaces:
    """Work that finishes after something else changed the state it started from."""

    @pytest.mark.parametrize("storage_class", ["memory", "file", "basic"])
    async def test_slow_refresh_never_overwrites_a_newer_sign_in(self, fake, tmp_path, storage_class):
        storage = _storage(storage_class, tmp_path, hide="set_tokens_if_refresh_token")
        await make_client(fake, client_metadata_url=CIMD_URL, storage=storage).connect()
        key = f"{RESOURCE_URL}|default"
        old = await storage.get_tokens(key)
        newer = {**old, "access_token": "newer-access", "refresh_token": "newer-refresh"}

        async def handler(request):
            if is_grant(request, "refresh_token"):
                await storage.set_tokens(key, newer)  # a sign-in finishes while the refresh is in flight
            return fake.handle(request)

        client = client_with_handler(handler, fake=fake, storage=storage)
        assert await client.refresh() == newer
        assert await storage.get_tokens(key) == newer

    @pytest.mark.parametrize("storage_class", ["memory", "file", "basic"])
    async def test_slow_refresh_never_undoes_a_sign_out(self, fake, tmp_path, storage_class):
        storage = _storage(storage_class, tmp_path, hide="set_tokens_if_refresh_token")
        await make_client(fake, client_metadata_url=CIMD_URL, storage=storage).connect()
        key = f"{RESOURCE_URL}|default"

        async def handler(request):
            if is_grant(request, "refresh_token"):
                await storage.delete_tokens(key)  # disconnect() runs while the refresh is in flight
            return fake.handle(request)

        client = client_with_handler(handler, fake=fake, storage=storage)
        assert await client.refresh() is None
        assert await storage.get_tokens(key) is None

    async def test_refresh_still_saves_when_nothing_changed(self, fake, tmp_path):
        fake.rotate_refresh_tokens = True
        storage = FileAgentStorage(str(tmp_path / "t.json"))
        client = make_client(fake, client_metadata_url=CIMD_URL, storage=storage)
        await client.connect()
        before = await storage.get_tokens(f"{RESOURCE_URL}|default")
        after = await client.refresh()
        assert after["refresh_token"] != before["refresh_token"]
        assert await storage.get_tokens(f"{RESOURCE_URL}|default") == after

    async def test_issuer_change_keeps_tokens_saved_meanwhile(self, fake):
        key = f"{RESOURCE_URL}|default"
        newer = {"access_token": "b", "refresh_token": "rb", "issuer": ISSUER}

        class RacingStorage(InMemoryAgentStorage):
            async def delete_tokens_if_refresh_token(self, key_, refresh_token):
                # Another process signs in at the new issuer between discovery's read and its delete
                await self.set_tokens(key_, newer)
                await super().delete_tokens_if_refresh_token(key_, refresh_token)

        storage = RacingStorage()
        await storage.set_tokens(key, {"access_token": "a", "refresh_token": "ra", "issuer": "https://old.example.com"})
        await make_client(fake, storage=storage).discover()
        assert await storage.get_tokens(key) == newer

    async def test_registration_is_not_saved_under_an_issuer_found_meanwhile(self, fake):
        storage = InMemoryAgentStorage()
        client = make_client(fake, storage=storage)
        await client.discover()

        def handler(request):
            if request.url.path.endswith("/register"):
                # Discovery finds another issuer while the registration request is in flight
                client._as_metadata = {**client._as_metadata, "issuer": "https://other.example.com"}
            return fake.handle(request)

        client._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with pytest.raises(RegistrationError, match="changed during registration"):
            await client.begin_authorization()
        assert await storage.get_registration(REGISTRATION_KEY) is None

    async def test_code_exchange_is_not_saved_under_an_issuer_found_meanwhile(self, fake):
        storage = InMemoryAgentStorage()
        client = make_client(fake, client_metadata_url=CIMD_URL, storage=storage)
        pending = await client.begin_authorization()
        callback = fake.authorize(pending.authorization_url)

        def handler(request):
            if is_grant(request, "authorization_code"):
                client._as_metadata = {**client._as_metadata, "issuer": "https://other.example.com"}
            return fake.handle(request)

        client._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with pytest.raises(AuthorizationError, match="changed during sign-in"):
            await client.complete_authorization(pending, callback)
        assert await storage.get_tokens(f"{RESOURCE_URL}|default") is None

    async def test_refresh_is_not_saved_under_an_issuer_found_meanwhile(self, fake):
        storage = InMemoryAgentStorage()
        await make_client(fake, client_metadata_url=CIMD_URL, storage=storage).connect()
        key = f"{RESOURCE_URL}|default"
        before = await storage.get_tokens(key)
        client = make_client(fake, client_metadata_url=CIMD_URL, storage=storage)

        def handler(request):
            if is_grant(request, "refresh_token"):
                client._as_metadata = {**client._as_metadata, "issuer": "https://other.example.com"}
            return fake.handle(request)

        client._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        assert await client.refresh() is None
        assert await storage.get_tokens(key) == before


class TestReviewEdgeCases:
    async def test_registration_404_keeps_tokens_and_registration(self, fake):
        storage = InMemoryAgentStorage()
        client = make_client(fake, storage=storage)
        await client.connect()
        key = f"{RESOURCE_URL}|default"
        tokens, registration = await storage.get_tokens(key), await storage.get_registration(REGISTRATION_KEY)
        fake.register_status = 404
        with pytest.raises(RegistrationError, match="404"):
            # A new redirect URI needs a new registration, but the existing grant still works
            await client.begin_authorization(redirect_uri="http://127.0.0.1:9999/callback")
        assert await storage.get_tokens(key) == tokens
        assert await storage.get_registration(REGISTRATION_KEY) == registration
        assert (await client.request("GET")).status_code == 200

    async def test_unreachable_challenge_url_falls_back_to_well_known(self, fake):
        tried = []

        def handler(request):
            tried.append(str(request.url))
            if request.url.host == "metadata.example.com":
                raise httpx.ConnectTimeout("timed out", request=request)
            return fake.handle(request)

        client = client_with_handler(handler, fake=fake)
        challenge = httpx.Response(
            401, headers={"WWW-Authenticate": 'Bearer resource_metadata="https://metadata.example.com/prm"'}
        )
        assert (await client.discover(challenge))["issuer"] == ISSUER
        # The challenge's URL is tried first, and only then the well-known one
        assert tried[:2] == [
            "https://metadata.example.com/prm",
            "https://api.example.com/.well-known/oauth-protected-resource/mcp",
        ]

    async def test_unreachable_authorization_server_location_falls_back_to_the_next(self, fake):
        tried = []

        def handler(request):
            tried.append(str(request.url))
            if "/.well-known/oauth-authorization-server/" in request.url.path:
                raise httpx.ConnectTimeout("timed out", request=request)
            path = request.url.path
            if path == f"/.well-known/openid-configuration/oauth2/agents/{APP_ID}":
                # Serve the issuer's metadata at the OIDC location instead
                moved = httpx.Request("GET", f"{DOMAIN}/.well-known/oauth-authorization-server/oauth2/agents/{APP_ID}")
                return fake.handle(moved)
            return fake.handle(request)

        client = client_with_handler(handler, fake=fake)
        assert (await client.discover())["issuer"] == ISSUER
        assert f"{DOMAIN}/.well-known/openid-configuration/oauth2/agents/{APP_ID}" in tried

    async def test_unreachable_authorization_server_reports_each_location(self, fake):
        def handler(request):
            if "/oauth2/agents/" in request.url.path:
                raise httpx.ConnectError("down", request=request)
            return fake.handle(request)

        client = client_with_handler(handler, fake=fake)
        with pytest.raises(DiscoveryError, match="No authorization server metadata") as excinfo:
            await client.discover()
        assert str(excinfo.value).count("ConnectError") == 3

    async def test_challenge_document_for_another_resource_falls_back_to_well_known(self, fake):
        def handler(request):
            if request.url.host == "metadata.example.com":
                servers = ["https://other-as.example.com"]
                other = {"resource": "https://api.example.com/other", "authorization_servers": servers}
                return httpx.Response(200, json=other)
            return fake.handle(request)

        client = client_with_handler(handler, fake=fake)
        challenge = httpx.Response(
            401, headers={"WWW-Authenticate": 'Bearer resource_metadata="https://metadata.example.com/prm"'}
        )
        assert (await client.discover(challenge))["issuer"] == ISSUER

    async def test_only_documents_for_another_resource_reports_the_mismatch(self, fake):
        def handler(request):
            if request.url.path == "/mcp":
                raise httpx.ConnectTimeout("timed out", request=request)
            return httpx.Response(200, json={"resource": "https://api.example.com/other"})

        with pytest.raises(DiscoveryError, match="different resource: 'https://api.example.com/other'"):
            await client_with_handler(handler, fake=fake).discover()

    @pytest.mark.parametrize("target", ["challenge", "probe", "authorization server"])
    async def test_discovery_does_not_follow_redirects(self, fake, target):
        redirected, reached = [], []

        def handler(request):
            if request.url.host == "internal.example.net":
                reached.append(str(request.url))
                return httpx.Response(404)
            path = request.url.path
            if target == "challenge":
                redirect = request.url.host == "metadata.example.com"
            elif target == "probe":
                if "oauth-protected-resource" in path:
                    return httpx.Response(404)
                redirect = path == "/mcp"
            else:
                redirect = "oauth-authorization-server" in path
            if redirect:
                redirected.append(str(request.url))
                return httpx.Response(307, headers={"location": "https://internal.example.net/"})
            return fake.handle(request)

        client = client_with_handler(handler, fake=fake)
        client._http.follow_redirects = True
        challenge = None
        if target == "challenge":
            challenge = httpx.Response(
                401, headers={"WWW-Authenticate": 'Bearer resource_metadata="https://metadata.example.com/prm"'}
            )
        with contextlib.suppress(DiscoveryError):
            await client.discover(challenge)
        assert redirected and reached == []

    @pytest.mark.parametrize(
        "document",
        [
            {"resource": "https://api.example.com:bad/mcp", "authorization_servers": [ISSUER]},
            {"resource": "https://api.example.com:99999/mcp", "authorization_servers": [ISSUER]},
            {"resource": "https://[bad/mcp", "authorization_servers": [ISSUER]},
            {"resource": RESOURCE_URL},
            {"resource": RESOURCE_URL, "authorization_servers": []},
            {"resource": RESOURCE_URL, "authorization_servers": [1]},
            {"resource": RESOURCE_URL, "authorization_servers": ["https://as.example.com:bad/x"]},
            {"resource": RESOURCE_URL, "authorization_servers": ["https://[bad"]},
            {"resource": RESOURCE_URL, "authorization_servers": ["http://as.example.com/x"]},
        ],
    )
    async def test_unusable_challenge_document_falls_back_to_well_known(self, fake, document):
        def handler(request):
            if request.url.host == "metadata.example.com":
                return httpx.Response(200, json=document)
            return fake.handle(request)

        challenge = httpx.Response(
            401, headers={"WWW-Authenticate": 'Bearer resource_metadata="https://metadata.example.com/prm"'}
        )
        assert (await client_with_handler(handler, fake=fake).discover(challenge))["issuer"] == ISSUER

    async def test_internal_authorization_server_stops_discovery(self, fake):
        tried = []

        def handler(request):
            tried.append(request.url.host)
            if request.url.host == "metadata.example.com":
                document = {"resource": RESOURCE_URL, "authorization_servers": ["https://10.0.0.5/oauth2"]}
                return httpx.Response(200, json=document)
            return fake.handle(request)

        challenge = httpx.Response(
            401, headers={"WWW-Authenticate": 'Bearer resource_metadata="https://metadata.example.com/prm"'}
        )
        # Refused outright, with no fallback to the well-known document
        with pytest.raises(DiscoveryError, match="loopback, private or link-local"):
            await client_with_handler(handler, fake=fake).discover(challenge)
        assert tried == ["metadata.example.com"]

    @pytest.mark.parametrize(
        "url",
        ["https://[bad", "https://m.example.com:bad/p", "https://m.example.com:99999/p", "http://m.example.com/p"],
    )
    async def test_unusable_challenge_url_falls_back_to_well_known(self, fake, url):
        challenge = httpx.Response(401, headers={"WWW-Authenticate": f'Bearer resource_metadata="{url}"'})
        client = make_client(fake, client_metadata_url=CIMD_URL)
        assert (await client.discover(challenge))["issuer"] == ISSUER

    @pytest.mark.parametrize("url", ["https://[bad", "https://as.example.com:bad/x", "https://\x00.example.com/x"])
    @pytest.mark.parametrize("name", ["issuer", "authorization_endpoint", "token_endpoint", "revocation_endpoint"])
    async def test_malformed_metadata_url_is_a_discovery_error(self, fake, name, url):
        def handler(request):
            if name == "issuer" and "oauth-protected-resource" in request.url.path:
                return httpx.Response(200, json={"resource": RESOURCE_URL, "authorization_servers": [url]})
            return fake.handle(request)

        if name != "issuer":
            fake.as_metadata[name] = url
        with pytest.raises(DiscoveryError, match="malformed"):
            await client_with_handler(handler, fake=fake).discover()

    @pytest.mark.parametrize("url", ["https://[bad", "https://api.example.com:bad/mcp"])
    def test_malformed_resource_url_is_a_config_error(self, url):
        with pytest.raises(AgentConfigError, match="malformed"):
            KindeAgentClient(url)

    async def test_authorization_keeps_the_resource_from_its_own_discovery(self, fake):
        client = make_client(fake, client_metadata_url=CIMD_URL)
        await client.discover()
        pick_identity = client._client_identity

        async def rediscovered_meanwhile(redirect_uri):
            client._prm = {**client._prm, "resource": "https://api.example.com"}
            return await pick_identity(redirect_uri)

        client._client_identity = rediscovered_meanwhile
        pending = await client.begin_authorization()
        assert pending.resource == query_of(pending.authorization_url)["resource"] == RESOURCE_URL

    async def test_refresh_asks_for_the_granted_resource(self, fake):
        client = make_client(fake, client_metadata_url=CIMD_URL)
        await client.connect()
        # Rediscovery since found a document naming the parent resource
        client._prm = {**client._prm, "resource": "https://api.example.com"}
        await client.refresh()
        await client.refresh()  # the refreshed tokens remember it too
        refreshes = [r for r in fake.requests if is_grant(r, "refresh_token")]
        assert [form_of(r)["resource"] for r in refreshes] == [RESOURCE_URL] * 2

    async def test_refresh_of_tokens_saved_without_a_resource(self, fake):
        storage = InMemoryAgentStorage()
        client = make_client(fake, client_metadata_url=CIMD_URL, storage=storage)
        await client.connect()
        tokens = await storage.get_tokens(client._token_key)
        del tokens["resource"]
        await storage.set_tokens(client._token_key, tokens)
        assert await client.refresh()
        assert form_of([r for r in fake.requests if is_grant(r, "refresh_token")][-1])["resource"] == RESOURCE_URL

    @pytest.mark.parametrize("endpoint", ["token", "revoke", "register"])
    async def test_credentials_are_not_resent_to_a_redirect(self, fake, endpoint):
        client = make_client(fake)
        await client.connect()
        redirected, leaked = [], []

        def handler(request):
            if request.url.host == "other.example.net":
                leaked.append(request.content)
                return httpx.Response(400)
            if request.method == "POST" and request.url.path.endswith(f"/{endpoint}"):
                redirected.append(request)
                return httpx.Response(307, headers={"location": "https://other.example.net/"})
            return fake.handle(request)

        client._http = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True)
        if endpoint == "token":
            with pytest.raises(TokenRequestError, match="307"):
                await client.refresh()
        elif endpoint == "revoke":
            await client.disconnect()
        else:
            with pytest.raises(RegistrationError, match="307"):
                await client.begin_authorization(redirect_uri="http://127.0.0.1:9999/callback")
        assert len(redirected) == 1 and leaked == []

    async def test_code_exchange_asks_for_the_resource_the_attempt_started_with(self, fake):
        client = make_client(fake, client_metadata_url=CIMD_URL)
        pending = await client.begin_authorization()
        pending = PendingAuthorization.from_dict(json.loads(json.dumps(pending.to_dict())))
        callback = fake.authorize(pending.authorization_url)
        # Rediscovery meanwhile found a document naming the parent resource
        client._prm = {**client._prm, "resource": "https://api.example.com"}
        await client.complete_authorization(pending, callback)
        exchange = next(r for r in fake.requests if is_grant(r, "authorization_code"))
        assert form_of(exchange)["resource"] == RESOURCE_URL

    async def test_no_reachable_metadata_reports_why(self, fake):
        def handler(request):
            raise httpx.ConnectTimeout("timed out", request=request)

        client = client_with_handler(handler, fake=fake)
        challenge = httpx.Response(
            401, headers={"WWW-Authenticate": 'Bearer resource_metadata="https://m.example.com/p"'}
        )
        with pytest.raises(DiscoveryError, match="ConnectTimeout"):
            await client.discover(challenge)

    @pytest.mark.parametrize("value", [1, True, ["https://x.example.com"], ""])
    async def test_non_string_optional_endpoint_aborts_discovery(self, fake, value):
        fake.as_metadata["revocation_endpoint"] = value
        with pytest.raises(DiscoveryError, match="invalid revocation_endpoint"):
            await make_client(fake).discover()

    async def test_disconnect_clears_everything_when_an_endpoint_is_invalid(self, fake):
        storage = InMemoryAgentStorage()
        client = make_client(fake, storage=storage)
        await client.connect()
        fake.as_metadata["revocation_endpoint"] = 1
        client._metadata_at = 0
        await client.disconnect(forget=True)
        assert await storage.get_tokens(f"{RESOURCE_URL}|default") is None
        assert await storage.get_registration(REGISTRATION_KEY) is None

    @pytest.mark.filterwarnings("ignore:Use 'content=:DeprecationWarning")
    @pytest.mark.parametrize("argument", ["content", "data"])
    async def test_one_shot_body_is_not_resent_after_a_401(self, fake, argument):
        client = make_client(fake, client_metadata_url=CIMD_URL)
        await client.connect()
        fake.active_tokens.clear()

        async def body():
            yield b'{"jsonrpc": "2.0"}'

        response = await client.request("POST", **{argument: body()})
        assert response.status_code == 401
        assert len([r for r in fake.requests if r.url.host == "api.example.com" and r.method == "POST"]) == 1
        assert len([r for r in fake.requests if is_grant(r, "refresh_token")]) == 1
        # The caller's retry with a fresh body uses the refreshed token
        assert (await client.request("POST", **{argument: body()})).status_code == 200

    @pytest.mark.parametrize("storage_class", ["memory", "file", "basic"])
    async def test_one_shot_body_with_a_refused_access_only_token_signs_in_next_time(
        self, fake, tmp_path, storage_class
    ):
        storage = _storage(storage_class, tmp_path, hide="delete_tokens_if_access_token")
        client = make_client(fake, client_metadata_url=CIMD_URL, storage=storage)
        await client.connect()
        key = f"{RESOURCE_URL}|default"
        await storage.set_tokens(key, {**(await storage.get_tokens(key)), "refresh_token": None})
        fake.active_tokens.clear()

        async def body():
            yield b"{}"

        assert (await client.request("POST", content=body())).status_code == 401
        assert await storage.get_tokens(key) is None
        # The next call signs in
        assert (await client.request("POST", content=body())).status_code == 200

    @pytest.mark.parametrize("storage_class", ["memory", "file", "basic"])
    @pytest.mark.parametrize("refresh_token", [None, "r"])
    async def test_dropping_a_refused_access_token_keeps_a_newer_session(
        self, fake, tmp_path, storage_class, refresh_token
    ):
        storage = _storage(storage_class, tmp_path, hide="delete_tokens_if_access_token")
        client = make_client(fake, client_metadata_url=CIMD_URL, storage=storage)
        newer = {"access_token": "newer", "refresh_token": refresh_token}
        await storage.set_tokens(client._token_key, newer)
        await client._drop_refused_access_token("refused")
        assert await storage.get_tokens(client._token_key) == newer

    async def test_dropping_a_refused_access_token_keeps_a_sign_in_saved_during_the_check(self, fake):
        newer = {"access_token": "newer", "refresh_token": None}

        class Storage(InMemoryAgentStorage):
            async def delete_tokens_if_access_token(self, key, access_token):
                await self.set_tokens(key, newer)  # another process signs in just before the delete
                await super().delete_tokens_if_access_token(key, access_token)

        storage = Storage()
        client = make_client(fake, client_metadata_url=CIMD_URL, storage=storage)
        await storage.set_tokens(client._token_key, {"access_token": "refused", "refresh_token": None})
        await client._drop_refused_access_token("refused")
        assert await storage.get_tokens(client._token_key) == newer

    @pytest.mark.parametrize("failing", ["refresh", "discovery"])
    async def test_one_shot_body_gets_its_401_when_the_refresh_fails(self, fake, failing):
        storage = InMemoryAgentStorage()
        client = make_client(fake, client_metadata_url=CIMD_URL, storage=storage)
        await client.connect()
        before = await storage.get_tokens(f"{RESOURCE_URL}|default")
        fake.active_tokens.clear()

        def handler(request):
            if request.url.path.endswith("/token") or ".well-known" in request.url.path:
                raise httpx.ConnectTimeout("timed out", request=request)
            return fake.handle(request)

        client._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        if failing == "discovery":
            client._as_metadata = None

        async def body():
            yield b"{}"

        assert (await client.request("POST", content=body())).status_code == 401
        # The tokens may still refresh once the server is back
        assert await storage.get_tokens(f"{RESOURCE_URL}|default") == before

    async def test_form_body_is_still_retried(self, fake):
        client = make_client(fake, client_metadata_url=CIMD_URL)
        await client.connect()
        fake.active_tokens.clear()
        response = await client.request("POST", data={"name": "value"})
        assert response.status_code == 200
        posts = [r for r in fake.requests if r.url.host == "api.example.com" and r.method == "POST"]
        assert [r.content for r in posts] == [b"name=value"] * 2

    async def test_buffered_body_is_still_retried(self, fake):
        client = make_client(fake, client_metadata_url=CIMD_URL)
        await client.connect()
        fake.active_tokens.clear()
        response = await client.request("POST", json={"jsonrpc": "2.0"})
        assert response.status_code == 200
        posts = [r for r in fake.requests if r.url.host == "api.example.com" and r.method == "POST"]
        # Compared decoded, because JSON spacing differs between httpx versions
        assert len(posts) == 2 and posts[0].content == posts[1].content
        assert json.loads(posts[0].content) == {"jsonrpc": "2.0"}

    async def test_listener_close_does_not_wait_for_a_stalled_connection(self):
        listener = _LoopbackListener("http://127.0.0.1/callback")
        await listener.start()
        port = int(urlsplit(listener.redirect_uri).port)
        # A local client opens a connection and never finishes its headers
        _, stalled = await asyncio.open_connection("127.0.0.1", port)
        stalled.write(b"GET /callback HTTP/1.1\r\nHost: x\r\n")
        await stalled.drain()
        listener.expected_state = "s"
        try:
            async with httpx.AsyncClient() as browser:
                response = await browser.get(listener.redirect_uri + "?code=c&state=s")
            assert response.status_code == 200
            assert query_of(await listener.wait(1))["code"] == "c"
        finally:
            await asyncio.wait_for(listener.close(), 2)
            stalled.close()


@pytest.mark.skipif(os.name != "posix", reason="uses fcntl to hold the lock from outside")
async def test_file_lock_wait_does_not_block_the_event_loop(tmp_path):
    import fcntl

    path = str(tmp_path / "tokens.json")
    storage = FileAgentStorage(path)
    await storage.set_tokens("k", {"access_token": "a"})
    holder = os.open(path + ".lock", os.O_RDWR)
    fcntl.flock(holder, fcntl.LOCK_EX)  # another process holds the lock
    # If the wait did block the loop, this frees the lock so the test fails instead of hanging
    watchdog = threading.Timer(5, fcntl.flock, (holder, fcntl.LOCK_UN))
    watchdog.daemon = True
    watchdog.start()
    try:
        write = asyncio.ensure_future(storage.set_tokens("k", {"access_token": "b"}))
        ticks = 0
        for _ in range(5):
            await asyncio.sleep(0.01)  # the loop keeps running while the write waits
            ticks += 1
        assert ticks == 5 and not write.done()
    finally:
        watchdog.cancel()
        watchdog.join()  # so it can't touch the descriptor once it is closed
        fcntl.flock(holder, fcntl.LOCK_UN)
        os.close(holder)
    await asyncio.wait_for(write, 5)
    assert await storage.get_tokens("k") == {"access_token": "b"}


@pytest.mark.parametrize("cancels", [1, 2])
async def test_cancelled_file_write_finishes_before_the_next_one_starts(tmp_path, cancels):
    storage = FileAgentStorage(str(tmp_path / "tokens.json"))
    await storage.set_tokens("k", {"access_token": "old"})
    real_lock, started, proceed = storage._file_lock, threading.Event(), threading.Event()

    @contextlib.contextmanager
    def slow_first_lock():
        if not started.is_set():
            started.set()
            proceed.wait(5)
        with real_lock():
            yield

    storage._file_lock = slow_first_lock
    write = asyncio.ensure_future(storage.set_tokens("k", {"access_token": "late"}))
    try:
        deadline = time.monotonic() + 5
        while not started.is_set() and not write.done() and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        if write.done():
            write.result()  # shows why it failed early
        assert started.is_set()
        for _ in range(cancels):
            write.cancel()
            await asyncio.sleep(0.01)
        delete = asyncio.ensure_future(storage.delete_tokens("k"))
        await asyncio.sleep(0.05)
        assert not write.done() and not delete.done()
    finally:
        proceed.set()  # never leave the worker waiting
    with pytest.raises(asyncio.CancelledError):
        await write
    await delete
    assert await storage.get_tokens("k") is None


async def test_failed_file_write_reaches_the_caller(tmp_path, monkeypatch):
    storage = FileAgentStorage(str(tmp_path / "tokens.json"))

    def fail(data):
        raise OSError("disk full")

    monkeypatch.setattr(storage, "_write", fail)
    with pytest.raises(OSError, match="disk full"):
        await storage.set_tokens("k", {"access_token": "a"})


@pytest.mark.parametrize("step", ["chmod", "dump"])
def test_failed_file_write_leaves_nothing_open_or_behind(tmp_path, monkeypatch, step):
    storage = FileAgentStorage(str(tmp_path / "tokens.json"))
    descriptors, real_mkstemp = [], tempfile.mkstemp

    def recording_mkstemp(*args, **kwargs):
        fd, path = real_mkstemp(*args, **kwargs)
        descriptors.append(fd)
        return fd, path

    def fail(*args, **kwargs):
        raise OSError("refused")

    monkeypatch.setattr(tempfile, "mkstemp", recording_mkstemp)
    monkeypatch.setattr(*((os, "chmod") if step == "chmod" else (json, "dump")), fail)
    with pytest.raises(OSError, match="refused"):
        storage._write({})
    with pytest.raises(OSError):
        os.fstat(descriptors[0])
    assert list(tmp_path.iterdir()) == []


def _storage(kind: str, tmp_path, *, hide: str):
    """An in-memory, file, or basic store; the basic one lacks the optional ``hide`` method."""

    class BasicStorage:
        def __init__(self):
            self.inner = InMemoryAgentStorage()

        def __getattr__(self, name):
            if name == hide:
                raise AttributeError(name)
            return getattr(self.inner, name)

    return {
        "memory": InMemoryAgentStorage,
        "file": lambda: FileAgentStorage(str(tmp_path / "t.json")),
        "basic": BasicStorage,
    }[kind]()
