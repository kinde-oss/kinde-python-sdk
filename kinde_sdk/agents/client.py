"""
Agent-client helpers: sign a user in to an MCP server or API protected by an OAuth resource server.

Works against any spec-compliant server (RFC 9728, RFC 8414, RFC 7591, RFC 7636,
RFC 8707 and the CIMD draft), with Kinde's quirks handled: no ``openid`` scope,
no ID token, a secret always returned by registration, and a refresh token that
may or may not rotate.

Agents built on the official ``mcp`` client should use
``kinde_sdk.agents.mcp.KindeOAuthClientProvider`` instead.
"""

import asyncio
import base64
import hashlib
import html
import ipaddress
import logging
import secrets
import socket
import time
import webbrowser
from dataclasses import asdict, dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import parse_qs, quote_plus, urlencode, urlsplit

import httpx

from kinde_sdk.agents.client_metadata import validate_client_metadata_url
from kinde_sdk.agents.config import (
    AUTHORIZATION_SERVER_WELL_KNOWN,
    PROTECTED_RESOURCE_WELL_KNOWN,
    is_internal_address,
    is_loopback_host,
)
from kinde_sdk.agents.errors import (
    AgentClientError,
    AgentConfigError,
    AuthorizationError,
    DiscoveryError,
    RegistrationError,
    TokenRequestError,
)
from kinde_sdk.agents.storage import AgentClientStorage, InMemoryAgentStorage
from kinde_sdk.agents.www_authenticate import find_bearer_challenge

logger = logging.getLogger("kinde_sdk.agents")

_METADATA_CACHE_SECONDS = 300
_REFRESH_MARGIN_SECONDS = 60
_REREGISTER_MARGIN_SECONDS = 86400
_DEFAULT_PORTS = {"http": 80, "https": 443}


class AuthorizationRequiredError(AgentClientError):
    """The user has to sign in, and this client can't open a browser on its own.

    Server-hosted agents handle it with :meth:`KindeAgentClient.begin_authorization`
    and :meth:`KindeAgentClient.complete_authorization`.
    """


def _origin(url: str) -> Tuple[str, str, Optional[int]]:
    """Return (scheme, host, port) with the default port filled in, for same-origin checks."""
    parts = urlsplit(url)
    return parts.scheme.lower(), (parts.hostname or "").lower(), parts.port or _DEFAULT_PORTS.get(parts.scheme.lower())


def _require_secure(url: str, what: str) -> None:
    """Raise :class:`DiscoveryError` unless ``url`` is well formed and https, or http on a loopback host."""
    try:
        parts = urlsplit(url)
        parts.port  # only checked when read
        httpx.URL(url)  # refuses some URLs urlsplit accepts
    except (ValueError, httpx.InvalidURL) as exc:
        raise DiscoveryError(f"Refusing a malformed {what}: {url!r}") from exc
    if parts.scheme == "https" and parts.hostname:
        return
    if parts.scheme == "http" and is_loopback_host(parts.hostname):
        return
    raise DiscoveryError(f"Refusing a non-https {what}: {url}")


async def _resolve_host(host: str) -> List[str]:
    """Return the IP addresses ``host`` resolves to (empty if it doesn't resolve)."""
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return []
    return [info[4][0] for info in infos]


async def _is_internal_host(host: Optional[str]) -> bool:
    """Whether ``host`` is loopback, or is or resolves to a private, link-local or other non-public address."""
    if not host or is_loopback_host(host):
        return True
    if is_internal_address(host):
        return True
    try:
        ipaddress.ip_address(host.split("%", 1)[0])
        return False  # a public IP literal
    except ValueError:
        pass
    return any(is_internal_address(address) for address in await _resolve_host(host))


def resource_covers(prm_resource: str, resource_url: str) -> bool:
    """Whether metadata for ``prm_resource`` applies to ``resource_url``: same origin, same or parent path.

    The query must match exactly, so ``/mcp?tenant=blue`` never accepts the document for ``/mcp?tenant=green``.
    """
    if _origin(prm_resource) != _origin(resource_url):
        return False
    prm_parts, parts = urlsplit(prm_resource), urlsplit(resource_url)
    if prm_parts.query != parts.query:
        return False
    base = prm_parts.path.rstrip("/")
    path = parts.path.rstrip("/")
    return path == base or path.startswith(base + "/")


def protected_resource_metadata_urls(resource_url: str) -> List[str]:
    """The resource-specific then root RFC 9728 URLs for a resource.

    The resource-specific URL keeps the resource's query (RFC 9728 §3.1); the root URL has none.
    """
    parts = urlsplit(resource_url)
    origin = f"{parts.scheme}://{parts.netloc}"
    path = parts.path.rstrip("/")
    query = f"?{parts.query}" if parts.query else ""
    urls = [origin + PROTECTED_RESOURCE_WELL_KNOWN + path + query] if path or query else []
    urls.append(origin + PROTECTED_RESOURCE_WELL_KNOWN)
    return urls


def authorization_server_metadata_urls(issuer: str) -> List[str]:
    """RFC 8414 path insertion first (what Kinde serves), then the OIDC discovery forms."""
    parts = urlsplit(issuer)
    origin = f"{parts.scheme}://{parts.netloc}"
    path = parts.path.rstrip("/")
    if not path:
        return [origin + AUTHORIZATION_SERVER_WELL_KNOWN, origin + "/.well-known/openid-configuration"]
    return [
        origin + AUTHORIZATION_SERVER_WELL_KNOWN + path,
        origin + "/.well-known/openid-configuration" + path,
        origin + path + "/.well-known/openid-configuration",
    ]


def _oauth_error(response: httpx.Response) -> Tuple[Optional[str], Optional[str]]:
    """Return the OAuth ``error`` and ``error_description`` from a response, if it has them."""
    try:
        body = response.json()
    except ValueError:
        return None, None
    if not isinstance(body, dict):
        return None, None
    return body.get("error"), body.get("error_description")


def _pkce_pair() -> Tuple[str, str]:
    # 86 characters from the unreserved set: 512 bits of entropy
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


@dataclass
class PendingAuthorization:
    """One authorization attempt. Keep it server-side (for example in the session) until the callback.

    Use :meth:`to_dict` and :meth:`from_dict` to store it. It holds the PKCE
    verifier, and may hold a new client registration's secret, so never send it to the browser.
    """

    authorization_url: str
    state: str
    redirect_uri: str
    scope: str
    issuer: str
    client_id: str
    code_verifier: str = field(repr=False)
    registration_key: Optional[str] = None
    # The RFC 8707 resource this attempt asked for, so the code exchange asks for the same one
    resource: Optional[str] = None
    # A new DCR registration (with its secret), saved only once this attempt's code exchange succeeds
    registration: Optional[Dict[str, Any]] = field(default=None, repr=False)
    created_at: float = field(default_factory=time.time)
    used: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "PendingAuthorization":
        return cls(**data)


class _LoopbackListener:
    """Accepts one browser redirect on a loopback address (RFC 8252 §7.3), then stops."""

    def __init__(self, redirect_uri: str):
        """Check the redirect URI is http on a loopback host and remember where to listen."""
        parts = urlsplit(redirect_uri)
        if parts.scheme != "http" or not is_loopback_host(parts.hostname):
            raise AgentConfigError(f"A loopback redirect URI is required, got {redirect_uri!r}")
        self._host = parts.hostname
        self._netloc_host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
        self._port = parts.port or 0
        self._bound_port = self._port
        self._path = parts.path or "/"
        self._query = parts.query
        self._server: Optional[asyncio.AbstractServer] = None
        self._result: Optional[asyncio.Future] = None
        # Open connections, so close() can drop stalled ones instead of waiting for them
        self._writers: "set[asyncio.StreamWriter]" = set()
        self._result_writer: Optional[asyncio.StreamWriter] = None
        self.redirect_uri = redirect_uri
        # Set once the authorization request exists; callbacks with any other state are ignored
        self.expected_state: Optional[str] = None

    async def start(self) -> None:
        """Start listening, on an ephemeral port when the redirect URI has none."""
        self._result = asyncio.get_running_loop().create_future()
        bind = "127.0.0.1" if self._host == "localhost" else self._host
        self._server = await asyncio.start_server(self._handle, bind, self._port)
        self._bound_port = self._server.sockets[0].getsockname()[1]
        # Keep any query: the authorization server compares the whole registered URI
        query = f"?{self._query}" if self._query else ""
        self.redirect_uri = f"http://{self._netloc_host}:{self._bound_port}{self._path}{query}"

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Answer one HTTP request; complete the sign-in only for the callback path with the expected state."""
        self._writers.add(writer)
        try:
            # One deadline for the whole request head, so a slow sender can't hold the connection open
            request_line = (await asyncio.wait_for(self._read_head(reader), 10)).decode("latin-1")
            method, _, rest = request_line.partition(" ")
            target = rest.rsplit(" ", 1)[0]
            query = parse_qs(urlsplit(target).query)
            state = (query.get("state") or [""])[0]
            if (
                method != "GET"
                or urlsplit(target).path != self._path
                or self._result.done()
                or self.expected_state is None
                or not secrets.compare_digest(state.encode(), self.expected_state.encode())
            ):
                # Another local process can't end the sign-in by calling the callback first
                writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                return
            failed = "error" in query
            message = "Sign-in failed. You can close this tab." if failed else "Signed in. You can close this tab."
            body = f"<!doctype html><title>Kinde</title><p>{html.escape(message)}</p>".encode()
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\nConnection: close\r\n"
                + f"Content-Length: {len(body)}\r\n\r\n".encode()
                + body
            )
            self._result_writer = writer
            self._result.set_result(f"http://{self._netloc_host}:{self._bound_port}{target}")
        except (asyncio.TimeoutError, ConnectionError, UnicodeDecodeError):
            pass
        finally:
            try:
                await writer.drain()
            except ConnectionError:
                pass
            writer.close()
            self._writers.discard(writer)

    @staticmethod
    async def _read_head(reader: asyncio.StreamReader) -> bytes:
        """Read the request line, then skip the headers up to the blank line."""
        request_line = await reader.readline()
        while (await reader.readline()) not in (b"\r\n", b"\n", b""):
            pass
        return request_line

    async def wait(self, timeout: float) -> str:
        """Wait for the callback URL, raising :class:`AuthorizationError` on timeout."""
        try:
            return await asyncio.wait_for(asyncio.shield(self._result), timeout)
        except asyncio.TimeoutError as exc:
            raise AuthorizationError("Timed out waiting for the browser to finish signing in") from exc

    async def close(self) -> None:
        """Stop listening, dropping any other connection still open so shutdown never waits on it."""
        if self._server is not None:
            self._server.close()
            for writer in list(self._writers):
                if writer is not self._result_writer:
                    # Lets the callback's own response finish; drops every other connection
                    writer.close()
            await self._server.wait_closed()
            self._server = None


class KindeAgentClient:
    """Signs a user in to a protected MCP server or API, then calls it with a bearer token.

    Client identity is chosen in this order: the CIMD document URL when the
    authorization server supports it, a pre-registered ``client_id``, then
    dynamic client registration.

    CLI agent with a loopback redirect::

        client = KindeAgentClient(
            "https://api.example.com/mcp",
            client_metadata_url="https://agent.example.com/oauth/client-metadata.json",
            client_name="Example Agent",
        )
        await client.connect()             # opens the browser if a sign-in is needed
        response = await client.request("POST", json={...})

    Server-hosted agent: pass ``redirect_uri`` and use :meth:`begin_authorization`
    and :meth:`complete_authorization` in your login and callback routes.
    """

    def __init__(
        self,
        resource_url: str,
        *,
        client_metadata_url: Optional[str] = None,
        client_id: Optional[str] = None,
        client_secret: Optional[str] = None,
        token_endpoint_auth_method: Optional[str] = None,
        client_name: str = "Kinde agent",
        redirect_uri: Optional[str] = None,
        scopes: Optional[Sequence[str]] = None,
        storage: Optional[AgentClientStorage] = None,
        account: str = "default",
        open_browser: Optional[Callable[[str], Any]] = None,
        authorization_handler: Optional[Callable[[str], Awaitable[str]]] = None,
        http_client: Optional[httpx.AsyncClient] = None,
        timeout_seconds: float = 10.0,
        callback_timeout_seconds: float = 300.0,
        allow_private_network: bool = False,
    ):
        """Validate the configuration and set up storage and the HTTP client.

        Discovery refuses authorization servers and endpoints on loopback, private or
        link-local addresses when the resource itself is public, so a resource can't
        point the agent at internal services. Set ``allow_private_network`` only when a
        public resource deliberately uses an authorization server on your own network.
        """
        _require_secure_resource(resource_url)
        if client_metadata_url is not None:
            validate_client_metadata_url(client_metadata_url)
        if client_secret and not client_id:
            raise AgentConfigError("client_secret needs a client_id")
        self.resource_url = resource_url
        self.client_metadata_url = client_metadata_url
        self.client_id = client_id
        self.client_secret = client_secret
        self.token_endpoint_auth_method = token_endpoint_auth_method or (
            "client_secret_post" if client_secret else "none"
        )
        self.client_name = client_name
        # No port means "pick a free one" for a loopback listener
        self.redirect_uri = redirect_uri or "http://127.0.0.1/callback"
        self.scopes = list(scopes) if scopes else ["offline"]
        self.storage = storage or InMemoryAgentStorage()
        self.account = account
        self.open_browser = open_browser or webbrowser.open
        self.authorization_handler = authorization_handler
        self.callback_timeout_seconds = callback_timeout_seconds
        self.allow_private_network = allow_private_network
        self._resource_is_internal: Optional[bool] = None
        self._http = http_client or httpx.AsyncClient(timeout=timeout_seconds)
        self._owns_http = http_client is None
        self._prm: Optional[Dict[str, Any]] = None
        self._as_metadata: Optional[Dict[str, Any]] = None
        self._metadata_at = 0.0
        self._locks: Dict[str, asyncio.Lock] = {}

    # -- Lifecycle ------------------------------------------------------------

    async def aclose(self) -> None:
        """Close the HTTP client if this client created it."""
        if self._owns_http:
            await self._http.aclose()

    async def __aenter__(self) -> "KindeAgentClient":
        return self

    async def __aexit__(self, *exc_info) -> None:
        await self.aclose()

    def _lock_for(self, name: str) -> asyncio.Lock:
        """Return the named lock, creating it lazily so it binds to the running event loop."""
        lock = self._locks.get(name)
        if lock is None:
            lock = self._locks[name] = asyncio.Lock()
        return lock

    @property
    def _token_key(self) -> str:
        return f"{self.resource_url}|{self.account}"

    @property
    def _resource_indicator(self) -> str:
        """The RFC 8707 ``resource`` to ask for: the one the metadata names, which may be a parent of the URL called."""
        resource = (self._prm or {}).get("resource")
        return resource if isinstance(resource, str) else self.resource_url

    @property
    def issuer(self) -> Optional[str]:
        """The discovered authorization server's issuer, or ``None`` before discovery."""
        return self._as_metadata.get("issuer") if self._as_metadata else None

    # -- Discovery ------------------------------------------------------------

    async def discover(
        self, challenge_response: Optional[httpx.Response] = None, *, force: bool = False
    ) -> Dict[str, Any]:
        """Find the authorization server for the resource and return its metadata (cached 5 minutes)."""
        fresh = self._as_metadata is not None and time.monotonic() - self._metadata_at < _METADATA_CACHE_SECONDS
        if fresh and not force and challenge_response is None:
            return self._as_metadata

        prm = await self._fetch_protected_resource_metadata(challenge_response)
        issuer = prm["authorization_servers"][0]
        # Not skipped like an unusable document: a public resource pointing at an internal address is refused outright
        await self._refuse_internal_from_public(issuer, "authorization server")

        metadata = await self._fetch_authorization_server_metadata(issuer)
        stored = await self.storage.get_tokens(self._token_key)
        if stored and stored.get("issuer") != issuer:
            # Tokens are bound to the issuer that granted them
            logger.info("The authorization server changed; discarding stored tokens")
            # Only the record read above: tokens another process saved since are left alone
            await self._drop_tokens_unless_replaced(stored.get("refresh_token"))
        self._prm, self._as_metadata, self._metadata_at = prm, metadata, time.monotonic()
        return metadata

    async def _get_json(self, url: str) -> Optional[Dict[str, Any]]:
        """GET a URL; return its JSON object body, or ``None`` when it isn't one."""
        try:
            # Never follow a redirect: only this URL was checked, not where it points
            response = await self._http.get(url, headers={"Accept": "application/json"}, follow_redirects=False)
        except httpx.HTTPError as exc:
            raise DiscoveryError(f"Could not fetch {url}: {type(exc).__name__}") from exc
        if response.status_code != 200:
            return None
        try:
            body = response.json()
        except ValueError:
            return None
        return body if isinstance(body, dict) else None

    async def _fetch_protected_resource_metadata(self, challenge_response: Optional[httpx.Response]) -> Dict[str, Any]:
        """Find the RFC 9728 document for this resource: challenge URL, then well-known URLs, then a probe."""
        candidates: List[str] = []
        if challenge_response is not None:
            challenge = find_bearer_challenge(challenge_response.headers.get_list("www-authenticate"))
            metadata_url = challenge.get("resource_metadata") if challenge else None
            if metadata_url and await self._may_fetch(metadata_url):
                candidates.append(metadata_url)
        for url in protected_resource_metadata_urls(self.resource_url):
            if url not in candidates:
                candidates.append(url)
        failures: List[str] = []
        for url in candidates:
            _require_secure(url, "protected resource metadata URL")
            try:
                document = await self._get_json(url)
            except DiscoveryError as exc:
                # An unreachable candidate shouldn't stop the next one being tried
                failures.append(str(exc))
                continue
            if document is None:
                continue
            # Nor should a document that can't be used
            problem = self._metadata_problem(document)
            if problem is None:
                return document
            failures.append(problem)
        if challenge_response is None:
            # No well-known document: ask the resource itself for a challenge
            try:
                probe = await self._http.get(self.resource_url, follow_redirects=False)
            except httpx.HTTPError as exc:
                failures.append(f"Could not reach {self.resource_url}: {type(exc).__name__}")
                raise DiscoveryError("; ".join(failures)) from exc
            challenge = find_bearer_challenge(probe.headers.get_list("www-authenticate"))
            metadata_url = challenge.get("resource_metadata") if challenge else None
            if (
                probe.status_code == 401
                and metadata_url not in (None, *candidates)
                and await self._may_fetch(metadata_url)
            ):
                return await self._fetch_protected_resource_metadata(probe)
        details = f" ({'; '.join(failures)})" if failures else ""
        raise DiscoveryError(f"No protected resource metadata found for {self.resource_url}{details}")

    def _metadata_problem(self, document: Dict[str, Any]) -> Optional[str]:
        """Why a protected resource metadata document can't be used for this resource, or ``None`` if it can."""
        resource = document.get("resource")
        try:
            covered = isinstance(resource, str) and resource_covers(resource, self.resource_url)
        except ValueError:
            covered = False  # a malformed URL
        if not covered:
            return f"The protected resource metadata is for a different resource: {resource!r}"
        servers = document.get("authorization_servers")
        if not isinstance(servers, list) or not servers or not isinstance(servers[0], str):
            return "The protected resource metadata lists no authorization server"
        try:
            _require_secure(servers[0], "authorization server")
        except DiscoveryError as exc:
            return str(exc)
        return None

    async def _may_fetch(self, metadata_url: str) -> bool:
        """Whether a ``resource_metadata`` URL from a challenge is safe to fetch."""
        # A public resource must not point the agent at a service on this machine or its network
        try:
            _require_secure(metadata_url, "resource_metadata URL")
            await self._refuse_internal_from_public(metadata_url, "resource_metadata URL")
        except DiscoveryError as exc:
            logger.warning("Ignoring the resource_metadata URL in the challenge: %s", exc)
            return False
        return True

    async def _refuse_internal_from_public(self, url: str, what: str) -> None:
        """Raise :class:`DiscoveryError` when a public resource's metadata points at an internal address."""
        if self.allow_private_network:
            return
        if self._resource_is_internal is None:
            # Internal targets are fine when the resource itself is local or on the same private network
            self._resource_is_internal = await _is_internal_host(urlsplit(self.resource_url).hostname)
        if self._resource_is_internal:
            return
        # The address is checked when discovered; a DNS change between this check and the request isn't caught
        if await _is_internal_host(urlsplit(url).hostname):
            raise DiscoveryError(
                f"Refusing a {what} on a loopback, private or link-local address from a public resource: {url}"
            )

    async def _fetch_authorization_server_metadata(self, issuer: str) -> Dict[str, Any]:
        """Fetch and validate the issuer's metadata (issuer match, PKCE S256, https)."""
        failures: List[str] = []
        for url in authorization_server_metadata_urls(issuer):
            try:
                metadata = await self._get_json(url)
            except DiscoveryError as exc:
                # An unreachable location shouldn't stop the next one being tried
                failures.append(str(exc))
                continue
            if metadata is None:
                continue
            # RFC 8414 §3.3: the document must name the issuer it was fetched for
            if metadata.get("issuer") != issuer:
                raise DiscoveryError(
                    f"Authorization server metadata issuer mismatch: {metadata.get('issuer')!r} != {issuer!r}"
                )
            if "S256" not in (metadata.get("code_challenge_methods_supported") or []):
                raise DiscoveryError("The authorization server does not advertise PKCE S256")
            for name in ("authorization_endpoint", "token_endpoint"):
                if not isinstance(metadata.get(name), str):
                    raise DiscoveryError(f"The authorization server metadata has no {name}")
            for name in ("authorization_endpoint", "token_endpoint", "registration_endpoint", "revocation_endpoint"):
                value = metadata.get(name)
                if value is None:
                    continue  # optional endpoints may be left out
                if not isinstance(value, str) or not value:
                    raise DiscoveryError(f"The authorization server metadata has an invalid {name}")
                _require_secure(value, name.replace("_", " "))
                await self._refuse_internal_from_public(value, name.replace("_", " "))
            return metadata
        details = f" ({'; '.join(failures)})" if failures else ""
        raise DiscoveryError(f"No authorization server metadata found for {issuer}{details}")

    # -- Client identity ------------------------------------------------------

    def _effective_scope(self, scopes: Optional[Sequence[str]] = None) -> str:
        """The scope to request: configured or given scopes, without ``openid`` if unsupported."""
        requested = list(scopes) if scopes else list(self.scopes)
        supported = (self._as_metadata or {}).get("scopes_supported")
        if isinstance(supported, list) and "openid" not in supported and "openid" in requested:
            # Kinde's agent issuer refuses openid with invalid_scope
            logger.debug("Dropping the openid scope, which the authorization server does not support")
            requested = [scope for scope in requested if scope != "openid"]
        seen: List[str] = []
        for scope in requested:
            if scope not in seen:
                seen.append(scope)
        return " ".join(seen)

    async def _client_identity(self, redirect_uri: str) -> Dict[str, Any]:
        """Pick the client identity: CIMD URL, pre-registered client, or a (re)used DCR registration."""
        metadata = self._as_metadata or {}
        if self.client_metadata_url and metadata.get("client_id_metadata_document_supported") is True:
            return {"client_id": self.client_metadata_url, "auth_method": "none"}
        if self.client_id:
            return {
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "auth_method": self.token_endpoint_auth_method,
            }
        if not metadata.get("registration_endpoint"):
            raise AgentConfigError(
                "The authorization server supports neither client ID metadata documents nor registration; "
                "configure client_id"
            )
        key = self._registration_key
        registration = await self.storage.get_registration(key)
        if (
            not registration
            # Kinde only wildcards loopback ports for CIMD, so a new redirect URI needs a new registration
            or registration.get("redirect_uri") != redirect_uri
            or registration.get("issuer") != metadata["issuer"]
            or (
                registration.get("client_secret_expires_at")
                and registration["client_secret_expires_at"] - time.time() <= _REREGISTER_MARGIN_SECONDS
            )
        ):
            if registration:
                # Replacing a registration that stored tokens may still use: saved only once this sign-in
                # succeeds, so an abandoned sign-in doesn't log the agent out
                registration = await self._register(redirect_uri, key, metadata, save=False)
                return {**_identity_from_registration(registration, key), "unsaved_registration": registration}
            # One registration slot per account, so registrations don't pile up
            registration = await self._register(redirect_uri, key, metadata)
        return _identity_from_registration(registration, key)

    @property
    def _registration_key(self) -> str:
        """Where this account's one DCR registration lives. Accounts never share a registration."""
        return f"dcr|{self.resource_url}|{self.account}"

    async def _drop_registration(self, identity: Dict[str, Any]) -> None:
        """Delete the stored registration behind ``identity``, unless it was already replaced."""
        key = identity.get("registration_key")
        if not key:
            return
        delete_if = getattr(self.storage, "delete_registration_if_client", None)
        if delete_if is not None:
            # The storage checks and deletes in one step, so a newer registration can't slip in between
            await delete_if(key, identity.get("client_id"))
            return
        stored = await self.storage.get_registration(key)
        if stored and stored.get("client_id") == identity.get("client_id"):
            await self.storage.delete_registration(key)

    async def _register(
        self, redirect_uri: str, key: str, metadata: Dict[str, Any], *, save: bool = True
    ) -> Dict[str, Any]:
        """Register this agent with DCR at the issuer in ``metadata``, and store the registration if ``save``."""
        endpoint = metadata["registration_endpoint"]
        request = {
            "redirect_uris": [redirect_uri],
            "client_name": self.client_name,
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            # Spec-correct for a public client; Kinde answers client_secret_post and a secret regardless
            "token_endpoint_auth_method": "none",
        }
        try:
            response = await self._http.post(endpoint, json=request, follow_redirects=False)
        except httpx.HTTPError as exc:
            raise RegistrationError(f"Could not reach the registration endpoint: {type(exc).__name__}") from exc
        error, description = _oauth_error(response)
        if response.status_code == 429:
            raise RegistrationError("Too many registrations; try again later", error=error or "too_many_registrations")
        if response.status_code == 404:
            # Stored tokens and registrations are left alone: they may still work, and a later
            # refresh or sign-in clears them if they don't
            raise RegistrationError("The registration endpoint was not found (HTTP 404)", error=error)
        if response.status_code not in (200, 201):
            if error == "invalid_redirect_uri":
                # The description names the host to add to the application's Trusted agent hosts
                raise RegistrationError(
                    description or "The redirect URI was refused", error=error, error_description=description
                )
            raise RegistrationError(
                f"Registration failed with HTTP {response.status_code}: {description or error or 'no details'}",
                error=error,
                error_description=description,
            )
        try:
            body = response.json()
        except ValueError as exc:
            raise RegistrationError("The registration response was not JSON") from exc
        if not isinstance(body, dict) or not isinstance(body.get("client_id"), str) or not body["client_id"]:
            raise RegistrationError("The registration response has no client_id")
        secret = body.get("client_secret")
        if secret is not None and (not isinstance(secret, str) or not secret):
            raise RegistrationError("The registration response has an invalid client_secret")
        expires_at = body.get("client_secret_expires_at") or 0
        if isinstance(expires_at, bool) or not isinstance(expires_at, (int, float)):
            raise RegistrationError("The registration response has an invalid client_secret_expires_at")
        registration = {
            "client_id": body["client_id"],
            "client_secret": secret,
            # Use what came back, not what was asked for
            "token_endpoint_auth_method": body.get("token_endpoint_auth_method")
            or ("client_secret_post" if secret else "none"),
            "client_secret_expires_at": expires_at,
            "redirect_uri": redirect_uri,
            # The issuer that handled this request, not whatever discovery found since
            "issuer": metadata["issuer"],
        }
        if self.issuer != metadata["issuer"]:
            # A newer discovery found another issuer while this request was in flight; keep its state
            raise RegistrationError("The authorization server changed during registration; start again")
        if save:
            await self.storage.set_registration(key, registration)
        return registration

    async def _identity_for(
        self, client_id: Optional[str], registration_key: Optional[str]
    ) -> Optional[Dict[str, Any]]:
        """The identity (with its secret) that a token or authorization attempt was issued to."""
        if registration_key:
            registration = await self.storage.get_registration(registration_key)
            if not registration or registration.get("client_id") != client_id:
                return None
            return _identity_from_registration(registration, registration_key)
        if self.client_id and client_id == self.client_id:
            return {
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "auth_method": self.token_endpoint_auth_method,
            }
        return {"client_id": client_id, "auth_method": "none"}

    async def _identity_for_tokens(self, tokens: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        return await self._identity_for(tokens.get("client_id"), tokens.get("registration_key"))

    @staticmethod
    def _apply_client_auth(identity: Dict[str, Any], data: Dict[str, str], headers: Dict[str, str]) -> None:
        """Add client authentication to a token request, using the method the server returned."""
        method = identity.get("auth_method") or "none"
        secret = identity.get("client_secret")
        if method == "client_secret_basic" and secret:
            raw = f"{quote_plus(identity['client_id'])}:{quote_plus(secret)}"
            headers["Authorization"] = "Basic " + base64.b64encode(raw.encode()).decode()
            return
        data["client_id"] = identity["client_id"]
        if method == "client_secret_post" and secret:
            data["client_secret"] = secret

    # -- Authorization --------------------------------------------------------

    async def begin_authorization(
        self, *, redirect_uri: Optional[str] = None, scopes: Optional[Sequence[str]] = None
    ) -> PendingAuthorization:
        """Start a sign-in: returns the URL to send the user to and the state to keep until the callback."""
        metadata = await self.discover()
        # RFC 8707, which MCP requires; Kinde ignores it and sets the audience from the path.
        # Read before any other await, so it comes from the same discovery as ``metadata``.
        resource = self._resource_indicator
        redirect_uri = redirect_uri or self.redirect_uri
        identity = await self._client_identity(redirect_uri)
        verifier, challenge = _pkce_pair()
        state = secrets.token_urlsafe(32)
        scope = self._effective_scope(scopes)
        params = {
            "response_type": "code",
            "client_id": identity["client_id"],
            "redirect_uri": redirect_uri,
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "resource": resource,
        }
        if scope:
            params["scope"] = scope
        endpoint = metadata["authorization_endpoint"]
        url = endpoint + ("&" if "?" in endpoint else "?") + urlencode(params)
        return PendingAuthorization(
            authorization_url=url,
            state=state,
            redirect_uri=redirect_uri,
            scope=scope,
            issuer=metadata["issuer"],
            client_id=identity["client_id"],
            code_verifier=verifier,
            registration_key=identity.get("registration_key"),
            resource=resource,
            registration=identity.get("unsaved_registration"),
        )

    async def complete_authorization(self, pending: PendingAuthorization, callback_url: str) -> None:
        """Finish a sign-in from the full callback URL the browser was sent to."""
        if pending.used:
            raise AuthorizationError("This authorization attempt was already used")
        query = parse_qs(urlsplit(callback_url).query)
        state = (query.get("state") or [""])[0]
        if not secrets.compare_digest(state.encode(), pending.state.encode()):
            # Leave the attempt unused, so a forged callback can't block the real one
            raise AuthorizationError("The state on the callback does not match")
        pending.used = True
        error = (query.get("error") or [None])[0]
        if error:
            description = (query.get("error_description") or [None])[0]
            message = f"Authorization failed: {error}" + (f" ({description})" if description else "")
            if error == "invalid_client" and self.client_metadata_url:
                message += ". Check the client metadata host is in the application's Trusted agent hosts."
            raise AuthorizationError(message, error=error, error_description=description)
        issuer = (query.get("iss") or [None])[0]
        if issuer is not None and issuer != pending.issuer:
            # RFC 9207: a different issuer means a mix-up attack or misconfiguration
            raise AuthorizationError("The callback came from a different authorization server")
        code = (query.get("code") or [None])[0]
        if not code:
            raise AuthorizationError("The callback has no authorization code")

        metadata = await self.discover()
        if metadata.get("issuer") != pending.issuer:
            # Never send the code and verifier to an authorization server other than the one that issued the code
            raise AuthorizationError("The authorization server changed since sign-in started; start again")
        # The code is bound to the client that started this attempt, so never re-resolve or re-register here
        if pending.registration and pending.registration_key:
            if pending.registration.get("client_id") != pending.client_id:
                raise AuthorizationError("The client registration for this attempt doesn't match; start again")
            identity = _identity_from_registration(pending.registration, pending.registration_key)
        else:
            identity = await self._identity_for(pending.client_id, pending.registration_key)
        if identity is None:
            raise AuthorizationError("The client registration for this attempt is gone; start again")
        # What the code was issued for, even if discovery has found another document since
        resource = pending.resource or self._resource_indicator
        data = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": pending.redirect_uri,
            "code_verifier": pending.code_verifier,
            "resource": resource,
        }
        headers = {"Accept": "application/json"}
        self._apply_client_auth(identity, data, headers)
        response = await self._post_token(metadata["token_endpoint"], data, headers)
        if response.status_code != 200:
            error, description = _oauth_error(response)
            if error == "invalid_client":
                await self._drop_registration(identity)
            raise TokenRequestError(
                f"The code exchange failed: {error or response.status_code}", error=error, error_description=description
            )
        tokens = self._tokens_from_response(
            response,
            identity,
            pending.redirect_uri,
            metadata["issuer"],
            resource,
            previous=None,
            requested_scope=pending.scope,
        )
        if self.issuer != metadata["issuer"]:
            # Discovery found another issuer while the code was being exchanged; don't file these under it
            raise AuthorizationError("The authorization server changed during sign-in; start again")
        if pending.registration and pending.registration_key:
            # The new registration now has tokens, so it replaces the old one
            await self.storage.set_registration(pending.registration_key, pending.registration)
        await self.storage.set_tokens(self._token_key, tokens)

    async def authorize(
        self, *, scopes: Optional[Sequence[str]] = None, challenge_response: Optional[httpx.Response] = None
    ) -> None:
        """Run a full sign-in now, through ``authorization_handler`` or a loopback listener and the system browser."""
        await self.discover(challenge_response)
        if self.authorization_handler is not None:
            pending = await self.begin_authorization(scopes=scopes)
            callback_url = await self.authorization_handler(pending.authorization_url)
            await self.complete_authorization(pending, callback_url)
            return
        parts = urlsplit(self.redirect_uri)
        if not (parts.scheme == "http" and is_loopback_host(parts.hostname)):
            raise AuthorizationRequiredError(
                "The user must sign in. Send them to begin_authorization().authorization_url, "
                "then call complete_authorization() from your callback route."
            )
        listener = _LoopbackListener(self.redirect_uri)
        await listener.start()
        try:
            pending = await self.begin_authorization(redirect_uri=listener.redirect_uri, scopes=scopes)
            listener.expected_state = pending.state
            result = self.open_browser(pending.authorization_url)
            if asyncio.iscoroutine(result):
                await result
            callback_url = await listener.wait(self.callback_timeout_seconds)
        finally:
            await listener.close()
        await self.complete_authorization(pending, callback_url)

    # -- Tokens ---------------------------------------------------------------

    async def _post_token(self, endpoint: str, data: Dict[str, str], headers: Dict[str, str]) -> httpx.Response:
        """POST to the token endpoint, turning network errors into :class:`TokenRequestError`."""
        try:
            # Never follow a redirect: it would resend the secrets to wherever it points
            return await self._http.post(endpoint, data=data, headers=headers, follow_redirects=False)
        except httpx.HTTPError as exc:
            raise TokenRequestError(f"Could not reach the token endpoint: {type(exc).__name__}") from exc

    def _tokens_from_response(
        self,
        response: httpx.Response,
        identity: Dict[str, Any],
        redirect_uri: Optional[str],
        issuer: str,
        resource: str,
        previous: Optional[Dict[str, Any]],
        requested_scope: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Build the token record from a token response, keeping the previous refresh token when none is returned.

        ``issuer`` is the one the token request went to, and ``resource`` the one it asked for.
        """
        try:
            body = response.json()
        except ValueError as exc:
            raise TokenRequestError("The token response was not JSON") from exc
        if not isinstance(body, dict) or not body.get("access_token"):
            raise TokenRequestError("The token response has no access_token")
        # No id_token is expected: Kinde's agent issuer never returns one
        expires_in = body.get("expires_in")
        tokens = {
            "access_token": body["access_token"],
            "token_type": body.get("token_type", "bearer"),
            # Replace a rotated refresh token; keep the old one when the server doesn't send one
            "refresh_token": body.get("refresh_token") or (previous or {}).get("refresh_token"),
            "expires_at": time.time() + float(expires_in) if isinstance(expires_in, (int, float)) else None,
            # Kept so the refresh margin can scale with short-lived tokens
            "expires_in": float(expires_in) if isinstance(expires_in, (int, float)) else None,
            # RFC 6749 §5.1: no scope in the response means the requested scope was granted
            "scope": body.get("scope") or requested_scope or (previous or {}).get("scope"),
            "issuer": issuer,
            "resource_url": self.resource_url,
            # Sent on refresh, so it asks for what was granted
            "resource": resource,
            "client_id": identity["client_id"],
            "registration_key": identity.get("registration_key"),
            "redirect_uri": redirect_uri,
        }
        return tokens

    @staticmethod
    def _expiring(tokens: Dict[str, Any]) -> bool:
        """Whether the access token expires within the refresh margin."""
        expires_at = tokens.get("expires_at")
        if expires_at is None:
            return False
        margin = _REFRESH_MARGIN_SECONDS
        lifetime = tokens.get("expires_in")
        if isinstance(lifetime, (int, float)) and lifetime > 0:
            # At most half the lifetime, or a token living 60 seconds or less would refresh on every call
            margin = min(margin, lifetime / 2)
        return expires_at - time.time() < margin

    async def refresh(self, *, stale_access_token: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Refresh the stored tokens. Returns ``None`` when a new sign-in is needed.

        Concurrent callers share one refresh request: whoever waits behind it
        picks up the tokens it stored.
        """
        async with self._lock_for("_refresh_lock"):
            tokens = await self.storage.get_tokens(self._token_key)
            if not tokens:
                return None
            if stale_access_token and tokens.get("access_token") != stale_access_token and not self._expiring(tokens):
                return tokens  # someone else refreshed while we waited
            if not tokens.get("refresh_token"):
                return None
            metadata = await self.discover()
            # discover() drops the tokens when the issuer changed: never send them to the new one
            tokens = await self.storage.get_tokens(self._token_key)
            if not tokens or not tokens.get("refresh_token") or tokens.get("issuer") != metadata.get("issuer"):
                return None
            identity = await self._identity_for_tokens(tokens)
            if identity is None:
                # The registration behind these tokens is gone; keep any newer pair another process saved
                return await self._drop_tokens_unless_replaced(tokens["refresh_token"])
            # What was granted at sign-in, even if discovery has found another document since
            resource = tokens.get("resource") or self._resource_indicator
            data = {
                "grant_type": "refresh_token",
                "refresh_token": tokens["refresh_token"],
                "resource": resource,
            }
            headers = {"Accept": "application/json"}
            self._apply_client_auth(identity, data, headers)
            response = await self._post_token(metadata["token_endpoint"], data, headers)
            if response.status_code == 200:
                refreshed = self._tokens_from_response(
                    response, identity, tokens.get("redirect_uri"), metadata["issuer"], resource, previous=tokens
                )
                if self.issuer != metadata["issuer"]:
                    # Another issuer was discovered meanwhile; its tokens, if any, are the current ones
                    return None
                return await self._save_refreshed_tokens(tokens["refresh_token"], refreshed)
            error, description = _oauth_error(response)
            if error == "invalid_grant":
                # Revoked, expired after 15 days, or the application was deleted. Or another client
                # sharing this storage rotated the refresh token first: then keep its newer tokens.
                return await self._drop_tokens_unless_replaced(tokens["refresh_token"])
            if error == "invalid_client":
                # The registration expired: register again and sign in again
                await self._drop_registration(identity)
                return await self._drop_tokens_unless_replaced(tokens["refresh_token"])
            raise TokenRequestError(
                f"The refresh failed: {error or response.status_code}", error=error, error_description=description
            )

    async def _save_refreshed_tokens(self, refresh_token: str, refreshed: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Save ``refreshed`` only if the stored tokens still hold ``refresh_token``; return what is stored.

        A sign-in or ``disconnect()`` that finished while the refresh was in flight wins: its tokens
        (or the cleared session) are kept and returned instead.
        """
        set_if = getattr(self.storage, "set_tokens_if_refresh_token", None)
        if set_if is not None:
            # The storage checks and writes in one step, so a newer pair can't slip in between
            await set_if(self._token_key, refresh_token, refreshed)
        else:
            stored = await self.storage.get_tokens(self._token_key)
            if stored and stored.get("refresh_token") == refresh_token:
                await self.storage.set_tokens(self._token_key, refreshed)
        return await self.storage.get_tokens(self._token_key)

    async def _drop_tokens_unless_replaced(self, refresh_token: Optional[str]) -> Optional[Dict[str, Any]]:
        """Delete the stored tokens if they still hold ``refresh_token``; return any newer tokens left."""
        delete_if = getattr(self.storage, "delete_tokens_if_refresh_token", None)
        if delete_if is not None:
            # The storage checks and deletes in one step, so a newer pair can't slip in between
            await delete_if(self._token_key, refresh_token)
        else:
            stored = await self.storage.get_tokens(self._token_key)
            if stored and stored.get("refresh_token") == refresh_token:
                await self.storage.delete_tokens(self._token_key)
        return await self.storage.get_tokens(self._token_key)

    async def _drop_refused_access_token(self, access_token: str) -> None:
        """Delete the stored tokens if they are just this refused access token, with nothing to refresh it with."""
        delete_if = getattr(self.storage, "delete_tokens_if_access_token", None)
        stored = await self.storage.get_tokens(self._token_key)
        if not stored or stored.get("access_token") != access_token or stored.get("refresh_token"):
            return
        if delete_if is not None:
            # The storage checks and deletes in one step, so a new sign-in can't slip in between
            await delete_if(self._token_key, access_token)
        else:
            await self.storage.delete_tokens(self._token_key)

    async def _usable_tokens(self) -> Dict[str, Any]:
        """Return stored tokens, refreshing or signing in first when needed."""
        tokens = await self.storage.get_tokens(self._token_key)
        if tokens and self._expiring(tokens):
            tokens = await self.refresh(stale_access_token=tokens["access_token"])
        if not tokens:
            tokens = await self._sign_in(None)
        return tokens

    async def _sign_in(
        self,
        stale_access_token: Optional[str],
        *,
        scopes: Optional[Sequence[str]] = None,
        challenge_response: Optional[httpx.Response] = None,
    ) -> Dict[str, Any]:
        """Run one sign-in for every caller that needs it, so concurrent requests open one browser, not many."""
        async with self._lock_for("_sign_in_lock"):
            tokens = await self.storage.get_tokens(self._token_key)
            if (
                tokens
                and tokens.get("access_token") != stale_access_token
                and not self._expiring(tokens)
                and set(scopes or ()) <= set((tokens.get("scope") or "").split())
            ):
                return tokens  # another caller signed in while we waited
            await self.authorize(scopes=scopes, challenge_response=challenge_response)
            tokens = await self.storage.get_tokens(self._token_key)
            if not tokens:
                raise AuthorizationRequiredError("No tokens after signing in")
            return tokens

    async def connect(self) -> None:
        """Make sure the client holds usable tokens, signing the user in if needed."""
        await self._usable_tokens()

    async def get_token_info(self) -> Optional[Dict[str, Any]]:
        """What the client holds, without the raw tokens."""
        tokens = await self.storage.get_tokens(self._token_key)
        if not tokens:
            return None
        return {
            "scopes": (tokens.get("scope") or "").split(),
            "expires_at": tokens.get("expires_at"),
            "client_id": tokens.get("client_id"),
            "issuer": tokens.get("issuer"),
            "has_refresh_token": bool(tokens.get("refresh_token")),
        }

    async def get_access_token(self) -> str:
        """A valid access token for the resource, refreshing or signing in first if needed."""
        return (await self._usable_tokens())["access_token"]

    # -- Calling the resource -------------------------------------------------

    def _resolve(self, url: str) -> str:
        """Resolve ``url`` against the resource URL, refusing other origins."""
        if not url:
            return self.resource_url
        if url.startswith("/"):
            parts = urlsplit(self.resource_url)
            return f"{parts.scheme}://{parts.netloc}{url}"
        if _origin(url) != _origin(self.resource_url):
            # The token is for this resource only
            raise AgentConfigError(f"Refusing to send the access token to another origin: {url}")
        return url

    async def request(self, method: str, url: str = "", **kwargs: Any) -> httpx.Response:
        """Call the resource with the bearer token, refreshing, re-authorizing and stepping up as needed.

        ``url`` is empty (the resource URL itself), a path on the resource's
        origin, or an absolute URL on that origin. A body that can only be read
        once (a generator as ``content`` or ``data``, or ``files``) is never resent: on a
        ``401`` the tokens are refreshed if possible and the response is returned, so send
        the request again with a fresh body. An access token with no refresh token is dropped,
        so that next call signs in. A refresh that fails for now, such as a timeout, keeps the tokens.
        """
        target = self._resolve(url)
        headers = dict(kwargs.pop("headers", None) or {})
        tokens = await self._usable_tokens()

        async def send(access_token: str) -> httpx.Response:
            return await self._http.request(
                method, target, headers={**headers, "Authorization": f"Bearer {access_token}"}, **kwargs
            )

        response = await send(tokens["access_token"])
        if not _body_is_replayable(kwargs):
            # A body that can only be read once is gone now: refresh so the caller's next try
            # works, but return this response rather than resend an empty body
            if response.status_code == 401:
                try:
                    await self.refresh(stale_access_token=tokens["access_token"])
                except (DiscoveryError, TokenRequestError) as exc:
                    # Keep the tokens, which may still refresh later, and the response the caller needs
                    logger.info("Could not refresh after a 401: %s", exc)
                else:
                    await self._drop_refused_access_token(tokens["access_token"])
            return response
        if response.status_code == 401:
            refreshed = await self.refresh(stale_access_token=tokens["access_token"])
            if refreshed:
                # So a second 401 tells _sign_in which token was just refused
                tokens = refreshed
                response = await send(tokens["access_token"])
            if response.status_code == 401:
                tokens = await self._sign_in(tokens["access_token"], challenge_response=response)
                response = await send(tokens["access_token"])
        if response.status_code == 403:
            challenge = find_bearer_challenge(response.headers.get_list("www-authenticate"))
            if challenge and challenge.get("error") == "insufficient_scope":
                # Step up once: we are signed in, but need more scope
                current = (await self.storage.get_tokens(self._token_key) or {}).get("scope") or " ".join(self.scopes)
                wanted = list(dict.fromkeys(current.split() + (challenge.get("scope") or "").split()))
                tokens = await self._sign_in(tokens["access_token"], scopes=wanted, challenge_response=response)
                response = await send(tokens["access_token"])
        return response

    async def disconnect(self, *, forget: bool = False) -> None:
        """Revoke the tokens (best effort) and clear them.

        ``forget`` also drops this account's DCR registration, even when no tokens
        are stored or the authorization server can't be reached.
        """
        tokens = await self.storage.get_tokens(self._token_key)
        if tokens:
            identity = await self._identity_for_tokens(tokens)
            try:
                metadata = await self.discover()
            except AgentClientError:
                metadata = {}
            endpoint = metadata.get("revocation_endpoint")
            # Never send the tokens or client secret to an issuer other than the one that granted them
            same_issuer = metadata.get("issuer") == tokens.get("issuer")
            if endpoint and identity and same_issuer:
                # On Kinde revoking either token of the pair revokes both
                token, hint = (
                    (tokens["refresh_token"], "refresh_token")
                    if tokens.get("refresh_token")
                    else (tokens["access_token"], "access_token")
                )
                data = {"token": token, "token_type_hint": hint}
                headers: Dict[str, str] = {}
                self._apply_client_auth(identity, data, headers)
                try:
                    response = await self._http.post(endpoint, data=data, headers=headers, follow_redirects=False)
                    if response.status_code != 200:
                        logger.info("Token revocation returned HTTP %s", response.status_code)
                except httpx.HTTPError as exc:
                    logger.info("Token revocation failed: %s", type(exc).__name__)
            await self.storage.delete_tokens(self._token_key)
        if forget:
            # Only this account's own registration: other accounts have their own
            await self.storage.delete_registration(self._registration_key)


def _body_is_replayable(kwargs: Dict[str, Any]) -> bool:
    """Whether the request body in ``kwargs`` can be sent again: no body, bytes, text, JSON or a form."""
    content, data = kwargs.get("content"), kwargs.get("data")
    if content is not None and not isinstance(content, (bytes, bytearray, str)):
        return False
    # httpx sends ``data`` that isn't a form as raw content, so it can be a generator too
    if data is not None and not isinstance(data, (Mapping, bytes, bytearray, str)):
        return False
    return not kwargs.get("files")


def _identity_from_registration(registration: Dict[str, Any], key: str) -> Dict[str, Any]:
    """Turn a stored DCR registration into a client identity."""
    return {
        "client_id": registration["client_id"],
        "client_secret": registration.get("client_secret"),
        "auth_method": registration.get("token_endpoint_auth_method") or "none",
        "registration_key": key,
    }


def _require_secure_resource(resource_url: str) -> None:
    """Raise :class:`AgentConfigError` unless the resource URL is https or http loopback."""
    try:
        _require_secure(resource_url, "resource URL")
    except DiscoveryError as exc:
        raise AgentConfigError(str(exc)) from exc
