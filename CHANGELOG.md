# Changelog

All notable changes to the Kinde Python SDK will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- **Standalone sign-in**: `handle_redirect()` takes an optional `expected_state`, the state your
  app saved in the user's browser when it started the sign-in. The callback is rejected unless it
  carries the same state. Use it whenever you handle the callback without the Flask or FastAPI
  integration; leaving it out there now gives a one-time `RuntimeWarning`, and it will be required
  in the next major version. See "Sign-in without Flask or FastAPI" in the README.

### Fixed
- **Standalone sign-ins that overlap**: without a framework integration, the `state`, `nonce` and
  PKCE verifier of a sign-in in progress were stored under fixed keys shared by every user, so a
  second `login()` before the first callback made one or both fail ("Invalid state parameter", or
  a rejected code exchange). Each standalone sign-in is now stored under its own state and expires
  after an hour. Flask and FastAPI are unchanged: there the values live in each browser's session.
- **Management API token errors**: a failed token or introspection request raised a bare
  `Exception`. It now raises `kinde_sdk.management.exceptions.ApiException`, or the subclass the
  API client uses for that HTTP status (`UnauthorizedException`, `NotFoundException` and so on;
  `status` is `0` for a timeout or connection error), so the same `except ApiException` covers
  credentials and API calls. The reason includes Kinde's OAuth error code, such as
  `invalid_client`; the rest of the response body is not included. `except Exception` still
  catches it, and the original `requests` error is chained in every case, including timeouts.
- **SmartOAuth**: the warning for a sync method called from async code suggested
  `<method>_async`, which exists only for `get_user_info`. Other methods now get advice that works.
  The warning is now a `RuntimeWarning`, which Python shows by default, not a `DeprecationWarning`.

## [2.5.0] - 2026-12-08

### Breaking
- **Management client**: Regenerated from the latest OpenAPI spec. Three typed models changed in
  ways that can break existing code:
  - `CreateMeterUsageRecordRequest.meter_value` is now an integer, not a string. Pass `10`, not `"10"`.
  - `Directory.secret_token` is removed. The secret is returned only when a directory is created
    (`DirectoryWithSecretToken`) or by the new `directories_api.rotate_directory_secret()`.
  - The `ReplaceConnectionRequestOptionsOneOf*` classes are renumbered: `OneOf` is now Social (was
    Azure AD), `OneOf1` is Azure AD (was SAML), `OneOf2` is SAML, and `OneOf3` is new (OpenID Connect).

### Added
- **Step-up authentication (RFC 9470)**: `LoginOptions.ACR_VALUES` and `LoginOptions.MAX_AGE` on
  `login()` and `register()`; `step_up()`, `get_authentication_context()`,
  `has_authentication_context()` and `is_step_up_supported()` on `OAuth`, `AsyncOAuth` and
  `SmartOAuth`; `UnmetAuthenticationRequirementsError` and `LoginRequiredError`, raised by
  `handle_redirect()` and by the Flask and FastAPI `/callback` routes after `state` is validated.
  Opt-in: existing login URLs are unchanged. See "Step-up authentication" in the README.
- **Management client**: New endpoints for organization roles and permissions, application native
  apps, environment policies, API application scopes, identities, billing meter usage, and deleting
  or reverting the cancellation of billing agreements; a new `billing_one_time_purchases_api`; and
  new enum values `dcr_application`, `oidc:custom` and `boolean`.

### Security
- **Secrets in session storage**: `client_secret` is no longer written to session storage
  (which may be a browser cookie); it is kept in process memory. Legacy sessions that still
  contain it are cleaned on load and save.
- **Secrets in logs**: the SDK no longer logs the token-exchange payload or response, the OAuth
  `state`, session contents, user details or storage values, and no longer raises its own
  loggers to INFO.
- **Token endpoint errors**: a failed code exchange now reports only the HTTP status and the
  standard OAuth `error` code. The response body is no longer included in exceptions, logs, or
  the Flask / FastAPI callback responses, which now return a generic HTTP 400.
- **OAuth callback validation**: `state` is always required and must match the login started
  in the same session; the ID token `nonce` is verified. Both are single-use. The ID token's
  issuer must match the configured Kinde host, its audience must include the client ID, and it
  must not be expired.
- **FastAPI**: the callback no longer forwards the consumed `state` to the post-login URL, and
  logout now clears the user's server-side tokens (previously only the session cookie was
  cleared).
- **Flask**: the session is bound to a user only after a successful callback.
- **Logout after a restart or on another worker**: the Flask and FastAPI `/logout` routes cleared
  the session before logging out, so the SDK couldn't find the user's tokens there: the access
  token wasn't revoked and the logout URL had no `id_token_hint`. They now log out first.
- **Legacy Account API helpers**: the helper functions in `kinde_sdk.core.helpers` now log only
  the HTTP status and the standard OAuth `error` code when a request fails, not the response's
  `error_description`.
- **Account API errors**: the permissions, roles and feature flag helpers log only the
  exception type and HTTP status when an Account API call fails, not the response body.

### Changed
- Callbacks without a `state` parameter, and token responses without an ID token (e.g. custom
  scopes that omit `openid`), are now rejected.
- **Auth**: The tokens from an authorization callback now replace the session's access, ID and
  refresh tokens. Previously a refresh token from an earlier sign-in was kept when the new
  response had none.
- **Auth**: `acr_values` and `max_age` inside `auth_params` are no longer sent when unset
  (`None` or empty). An invalid `max_age`, or an `acr_values` that is not a string or a list
  of strings, raises `ValueError`.
- **Auth**: Top-level `acr_values` and `max_age` keys in the login options were silently
  ignored and are now sent, after validation. `max_age` must be an `int`, so for example
  `login({"max_age": "300"})` now raises `ValueError`.

### Fixed
- **Token refresh deadlock**: `TokenManager.get_access_token()` hung forever when the access
  token had expired and a refresh token was available (non-reentrant lock re-acquired in
  `set_tokens`).
- **Account API host**: permission, role and feature flag lookups with `force_api=True` were sent
  to the generated client's placeholder host (`your_kinde_subdomain.kinde.com`) and silently
  returned empty results. They now use the configured Kinde host (`OAuth(host=...)` or
  `KINDE_HOST`). The access token's `iss` is used only when it exactly matches a configured
  host; otherwise the configured host is used and a warning is logged.
- **Account API permissions**: with `force_api=True`, `get_permission()` never granted anything
  because the API's `{id, name, key}` objects were compared with the key string;
  `get_permissions()` now returns keys, as in token mode.
- **Account API feature flags**: with `force_api=True`, flags were read from a non-existent
  `data.flags` attribute and always came back empty; the `data.feature_flags` list is now parsed.
- **Management API feature flags**: `environments_api.get_environement_feature_flags()` and
  `organizations_api.get_organization_feature_flags()` raised a `ValidationError` for any
  boolean or integer flag, because the published spec declares every flag value as a string.
  Values are now `bool`, `int` or `str`, and the generator re-applies the correction
  (`SPEC_ERRATA` in `generate_management_sdk.py`) until the spec is fixed upstream.
- **Signed out after a restart or on another worker**: session data is keyed by a device ID that
  was generated per process and never saved (there is no request at startup), so after a restart,
  or with several workers (e.g. `gunicorn -w 4`), the tokens in a user's session couldn't be found.
  The device ID is now stored in the user's session and read from there. Sessions created
  before this fix will need to sign in once more.
- **Refreshed tokens persisted**: tokens from a refresh were only kept in process memory, so with
  server-side or cookie sessions, a restart or another worker kept using (and refreshing with) the
  old ones. `UserSession` now writes them back to session storage after every refresh.
- **Session tokens across workers**: tokens are now saved in the session with a revision, and
  each worker process follows the newest one. A worker that had cached a session picks up tokens
  stored by another worker (a step-up, a refresh or a later sign-in), and an older copy of the
  session written back by an overlapping request is ignored and repaired.
- **Flask**: The `/callback` route keeps the post-login redirect location when it rejects a
  callback, instead of dropping it before the callback is validated.
- **StorageManager.reset() deadlock**: `reset()` held the class lock while calling `initialize()`,
  which takes the same non-reentrant lock; the lock is now reentrant.
- **KindeSessionManagement**: the standalone-only guard never fired, because constructing the
  `NullFramework` singleton always marks it initialized; it now raises inside Flask / FastAPI
  apps as documented, and requires a standalone `OAuth` client to exist.
- **Feature flag codes**: `get_all_flags()` in token mode returned flags with an empty `code`.
- **Logout redirect**: the logout URL now includes the `redirect` parameter that Kinde's
  `/logout` endpoint reads (`redirect_uri` is still sent). The target is
  `post_logout_redirect_uri`, then the new `KINDE_POST_LOGOUT_REDIRECT_URI` environment
  variable, then `KINDE_REDIRECT_URI` as before, so the built-in `/logout` routes can return
  users to your home page instead of the callback.
- Previously unbounded `requests` calls now use a 30 second timeout.
- **CI**: Hardened `renovate.json` so Renovate can no longer re-propose bumping the Python
  `<3.12` `django` pin in `requirements.txt` to Django 6.x (Django 6.0+ requires Python
  3.12+). Django is a test-only dependency for this SDK (no runtime usage), and the
  `>=4.2.0,<5.0.0` pin for `python_version < "3.12"` is intentional; the same breaking
  bump was already rejected once in PR #198 and recurred in PR #200.

## [2.4.0] - 2026-08-20

### Added
- **Management client**: Regenerated from the latest OpenAPI spec, adding the `directories_api`
  and `environments_api` namespaces, plus expanded `organizations_api`, `roles_api`, `users_api`
  and `applications_api` surfaces (including application access roles and billing customer
  endpoints/models)

### Improved
- **Documentation**: Refreshed `README_management_client.md` examples to use the namespaced
  management client accessors (e.g. `client.users_api.get_users()`,
  `client.environments_api.get_environement_feature_flags()`) instead of the flattened,
  deprecated top-level methods
- **CI**: Bumped `actions/setup-python` to v7

## [2.3.1] - 2026-07-06

### Fixed
- **Dependencies (security)**: Updated `cryptography` (v48, then v49), `requests` (2.33.1, 2.34.0, then 2.34.2 with Python-version-specific pins), and `pytest` (^9.0.3, addressing CVE-2025-71176)
- **CI**: Fixed the test suite for Django 6 on Python 3.9–3.11 and corrected the `requests` marker for Python 3.9

### Improved
- **Dependencies**: Upgraded `django` to v6 and `pylint` to v4 for the development toolchain; bumped `actions/checkout` and `codecov/codecov-action` to v7
- **Versioning**: Consolidated the SDK version into a single source of truth in `kinde_sdk/_version.py`, extracted shared helpers into `_sdk_generator_utils.py`, and made the OpenAPI generator configs derived artifacts via an `SDK_VERSION` placeholder
- **Housekeeping**: Removed an incidental `poetry.lock` (the project uses setuptools)

## [2.3.0] - 2026-04-16

### Added
- **OAuth & management**: Invitation codes in the OAuth login flow; management client regenerated from the latest spec (OpenAPI Generator 7.19) with improved dynamic OpenAPI class generation
- **Documentation**: README development setup and refreshed management client examples

### Fixed
- **Auth & frameworks**: OAuth fixes for FastAPI and Flask (including call signatures and namespaced state keys), hardened example apps, and more reliable Flask async handling and tests
- **Management client**: Wrapper and token handling corrections, plus fetching the OpenAPI spec from the canonical URL
- **Build & tests**: Dependency and security alignment (`requirements.txt` / Snyk), pytest-cov v7–compatible coverage configuration

### Improved
- **Management client**: DRYer delegation over the generated management API
- **Dependencies & CI**: Wider compatible ranges (including Python-specific `requests` pins), routine dependency bumps, updated GitHub Actions, Python 3.9–friendly pylint tooling, and removal of unused generated OpenAPI test stubs

## [2.2.0] - 2025-10-14

### Fixed
- **Security Improvements**: Fixed XSS vulnerabilities by properly escaping JSON user data and HTML error messages
- **Cookie Security**: Enhanced cookie security and code quality in OAuth server
- **Storage Initialization**: Improved storage initialization with enhanced security logging
- **Error Handling**: Better error handling across multiple modules with proper exception chaining
- **Framework Support**: Fixed framework support for null framework with improved error handling

### Improved
- **Code Quality**: Enhanced error handling, thread safety, and code organization across the SDK
- **Cookie Parsing**: Improved OAuth server functionality with better cookie handling and security
- **Session Management**: Added KindeSessionManagement for standalone mode
- **Configuration**: Simplified configuration error messages and parameter masking logic

## [2.1.1] - 2025-09-04

### Fixed
- **Management API**: Fixed users get/update/delete endpoints to use correct `/api/v1/user?id=...` format
- **Project Configuration**: Updated project configuration and dependencies

### Improved
- **Dependency Management**: Configured Renovate for automated dependency updates

## [2.1.0] - 2025-08-28

### Added
- **Entitlements Support**: Enhanced entitlements functionality with improved API integration
- **Force API Configuration**: Added SDK-level force_api configuration support

## [2.0.10] - 2025-08-07

### Added
- **Reauth Functionality**: Implemented reauth functionality in FastAPI and Flask frameworks
- **HTTPX Upgrade**: Upgraded httpx dependency version for better performance and security

### Improved
- **Code Structure**: Restructured kinde_client_api for improved modularity

## [2.0.9] - 2025-07-15

### Added
- **Token Management**: Enhanced token manager with comprehensive testing and introspection logic
- **Management API**: Improved management API client with better token handling

## [2.0.8] - 2025-07-08

### Fixed
- **Management API**: Resolved mapping and claims logic issues in management and auth modules

## [2.0.6] - 2025-07-08

### Fixed
- **User Details Bug**: Resolved user details bug in SDK components
- **Management API**: Fixed management API client issues and endpoint configurations
- **Project Configuration**: Updated project configuration and dependencies

## [2.0.1] - 2025-07-04

### Added
- **Permissions, Claims, and Feature Flags**: Added comprehensive permissions, claims, and feature flags functionality
- **Billing Profile Support**: Added billing profile support with pricing table key parameter
- **Portal Implementation**: Converted profiles to portals implementation with improved URL handling
- **Management Client**: Added management client wrapper with comprehensive documentation
- **Migration Documentation**: Added detailed migration documentation from v1 to v2

### Fixed
- **Token Claims Handling**: Improved token claims handling with enhanced tests and examples
- **URL Handling**: Improved URL handling in portals authentication
- **Deadlock Issues**: Resolved deadlock issues in management module
- **Dependencies**: Updated project dependencies and requirements
- **Import Issues**: Fixed management client import issues in OpenAPI build process

### Improved
- **Code Coverage**: Enhanced test coverage and added edge cases
- **Framework Support**: Better support for Flask and FastAPI frameworks
- **Error Handling**: Improved error handling across multiple modules