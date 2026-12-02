from typing import Optional
from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse, HTMLResponse, PlainTextResponse
from kinde_sdk.core.framework.framework_interface import FrameworkInterface
from kinde_sdk.core.exceptions import (
    CALLBACK_ERRORS,
    KindeCallbackError,
    UnmetAuthenticationRequirementsError,
)
from kinde_sdk.auth.oauth import OAuth
from kinde_sdk.core.exceptions import KindeLoginException, KindeTokenException
from ..middleware.framework_middleware import FrameworkMiddleware
import os
import uuid
import logging
import base64
import json
from urllib.parse import urlparse, parse_qs
from urllib.parse import urlencode, urlunparse

logger = logging.getLogger(__name__)

class FastAPIFramework(FrameworkInterface):
    """
    FastAPI framework implementation.
    This class provides FastAPI-specific functionality and integration.
    """
    
    def __init__(self, app: Optional[FastAPI] = None):
        """
        Initialize the FastAPI framework.
        
        Args:
            app (Optional[FastAPI]): The FastAPI application instance.
                If not provided, a new instance will be created.
        """
        self.app = app or FastAPI()
        self._initialized = False
        self._oauth = None
        self._logger = logging.getLogger(__name__)
    
    def get_name(self) -> str:
        """
        Get the name of the framework.
        
        Returns:
            str: The name of the framework
        """
        return "fastapi"
    
    def get_description(self) -> str:
        """
        Get a description of the framework.
        
        Returns:
            str: A description of the framework
        """
        return "FastAPI framework implementation for Kinde authentication"
    
    def start(self) -> None:
        """
        Start the framework.
        This method initializes any necessary FastAPI components and registers Kinde routes.
        """
        if not self._initialized:
            # Add framework middleware
            self.app.add_middleware(FrameworkMiddleware)
            
            # Register Kinde routes
            self._register_kinde_routes()

            # Default page for errors the callback hands to the app
            self._register_error_handlers()
            
            self._initialized = True
    
    def stop(self) -> None:
        """
        Stop the framework.
        This method cleans up any FastAPI resources.
        """
        if self._initialized:
            self._initialized = False
    
    def get_app(self) -> FastAPI:
        """
        Get the FastAPI application instance.
        
        Returns:
            FastAPI: The FastAPI application instance
        """
        return self.app
    
    def get_request(self) -> Optional[Request]:
        """
        Get the current request object.
        
        Returns:
            Optional[Request]: The current FastAPI request object, if available
        """
        from kinde_sdk.core.framework.framework_context import FrameworkContext
        return FrameworkContext.get_request()
    
    def get_user_id(self) -> Optional[str]:
        """
        Get the user ID from the current request.
        
        Returns:
            Optional[str]: The user ID, or None if not available
        """
        request = self.get_request()
        if not request:
            return None
        return request.session.get("user_id")
    
    def set_oauth(self, oauth: OAuth) -> None:
        """
        Set the OAuth instance for this framework.
        
        Args:
            oauth (OAuth): The OAuth instance
        """
        self._oauth = oauth
    
    def set_post_login_redirect_url(self, url: Optional[str] = None) -> None:
        """
        Remember where the callback route sends the user after the next
        sign-in or step-up.

        Args:
            url: The URL to return to. If None, the current page is used when
                the current request is a GET. For any other method nothing is
                remembered (a POST is never replayed), and a location left by
                an earlier, abandoned request is cleared.
        """
        request = self.get_request()
        if request is None:
            return
        if url is None:
            if request.method != "GET":
                request.session.pop('post_login_redirect_url', None)
                return
            url = str(request.url)
        request.session['post_login_redirect_url'] = {'url': url}

    def _register_error_handlers(self) -> None:
        """
        Register the default page for callback errors.

        The callback route raises UnmetAuthenticationRequirementsError and
        LoginRequiredError. Handle them with ``@app.exception_handler(...)``.
        This default only applies when the application has no handler of its own.
        """
        if KindeCallbackError not in self.app.exception_handlers:
            self.app.add_exception_handler(KindeCallbackError, self._default_callback_error_page)

    @staticmethod
    async def _default_callback_error_page(request: Request, error: KindeCallbackError):
        """Explain a callback error in plain words. The user stays signed in."""
        if isinstance(error, UnmetAuthenticationRequirementsError):
            message = (
                "We couldn't complete the extra verification needed for this action. "
                "Your account may not have a second sign-in method (such as an "
                "authenticator app) or a passkey set up yet."
            )
            status_code = 403
        else:
            message = "You need to sign in again to continue."
            status_code = 401
        if error.error_description:
            message = f"{message}\n\nDetails: {error.error_description}"
        return PlainTextResponse(message, status_code=status_code)

    def _register_kinde_routes(self) -> None:
        """
        Register all Kinde-specific routes with the FastAPI application.
        """
        # Helper function to get current user
        async def get_current_user():
            if not self._oauth.is_authenticated():
                return None
            try:
                return self._oauth.get_user_info()
            except ValueError:
                return None
        
        # Login route
        @self.app.get("/login")
        async def login(request: Request):
            """Redirect to Kinde login page."""
            # Build login options from query parameters
            login_options = {}
            
            # Check for invitation_code in query parameters
            invitation_code = request.query_params.get('invitation_code')
            if invitation_code:
                login_options['invitation_code'] = invitation_code
            
            url = await self._oauth.login(login_options)
            return RedirectResponse(url=url)
        
        # Callback route
        @self.app.get("/callback")
        async def callback(request: Request, code: Optional[str] = None, state: Optional[str] = None):
            """Handle the OAuth callback from Kinde."""
            error = request.query_params.get('error')
            if error and error.lower() == 'login_link_expired':
                reauth_state = request.query_params.get('reauth_state')
                if reauth_state:
                    try:
                        decoded_auth_state = base64.b64decode(reauth_state).decode('utf-8')
                        reauth_dict = json.loads(decoded_auth_state)

                        # Get the redirect URL from config
                        redirect_url = os.getenv("KINDE_REDIRECT_URI")
                        base_url = redirect_url.replace("/callback", "")

                        # Build the login route URL
                        login_route_url = f"{base_url}/login"

                        # Parse and add parameters properly
                        parsed = urlparse(login_route_url)
                        query_dict = parse_qs(parsed.query)

                        # Add reauth parameters
                        for key, value in reauth_dict.items():
                            query_dict[key] = [value]

                        # Build final URL
                        new_query = urlencode(query_dict, doseq=True)
                        login_url = urlunparse((
                            parsed.scheme,
                            parsed.netloc,
                            parsed.path,
                            parsed.params,
                            new_query,
                            parsed.fragment
                        ))

                        return RedirectResponse(login_url)
                    except Exception as ex:
                        self._logger.warning("Invalid reauth state: %s", type(ex).__name__)
                        return HTMLResponse("Error parsing reauth state", status_code=400)

            # A step-up the user cannot meet (or login_required after prompt=none)
            # is a final answer. Hand it to the app: the core validates the state
            # and raises the error. Never redirect to login or retry from here.
            if error in CALLBACK_ERRORS:
                assert self._oauth is not None
                try:
                    await self._oauth.handle_redirect(
                        code,
                        request.session.get('user_id'),
                        state,
                        error=error,
                        error_description=request.query_params.get('error_description'),
                    )
                except KindeCallbackError:
                    # The state was valid, so this answers the pending request
                    # and its return location is finished with. A callback
                    # with a wrong state leaves it for the genuine one.
                    request.session.pop('post_login_redirect_url', None)
                    raise
                except KindeLoginException:
                    self._logger.warning("OAuth error callback rejected")
                    return PlainTextResponse(
                        "Authentication failed: invalid or expired login request", status_code=400
                    )
                except Exception as e:
                    # Logged by type only, and never returned to the browser
                    self._logger.error("OAuth error callback failed: %s", type(e).__name__)
                    return PlainTextResponse("Authentication failed", status_code=400)
                return PlainTextResponse("Authentication failed", status_code=400)

            # Reject before handle_redirect, which would consume the pending state
            if not code:
                return HTMLResponse("Authentication failed: Missing authorization code", status_code=400)

            user_id = request.session.get('user_id') or str(uuid.uuid4())

            # Exception messages can carry token-endpoint details, so they are
            # logged by type only and never returned to the browser
            try:
                assert self._oauth is not None
                await self._oauth.handle_redirect(code, user_id, state)
            except KindeLoginException:
                # Missing, forged or stale callbacks are client errors, as in the Flask route
                self._logger.warning("OAuth callback rejected")
                return HTMLResponse("Authentication failed: invalid or expired login request", status_code=400)
            except KindeTokenException:
                # Kinde rejected the authorization code; the message is already logged by type and status
                self._logger.warning("OAuth callback token exchange failed")
                return HTMLResponse("Authentication failed", status_code=400)
            except Exception as e:
                # Anything else is a server-side fault, not a bad request
                self._logger.error("OAuth callback failed: %s", type(e).__name__)
                return HTMLResponse("Authentication failed", status_code=500)

            request.session['user_id'] = user_id

            # Initialize post_login_redirect
            post_login_redirect = request.session.pop('post_login_redirect_url', None)
            if post_login_redirect:
                post_login_redirect = post_login_redirect.get('url', '/')
            else:
                post_login_redirect = '/'

            if not post_login_redirect.startswith('http'):
                post_login_redirect = str(request.base_url).rstrip('/') + post_login_redirect

            # The consumed OAuth state is not forwarded: it would only end up in
            # browser history, Referer headers and access logs
            return RedirectResponse(post_login_redirect)
        
        # Logout route
        @self.app.get("/logout")
        async def logout(request: Request):
            """Logout the user and redirect to Kinde logout page."""
            # Pass the user_id so the SDK also drops the server-side tokens
            user_id = request.session.get('user_id')
            # Log out before clearing the session: after a restart, or on another worker,
            # the SDK reads the user's tokens from the session to revoke them and to build
            # the logout URL
            try:
                logout_url = await self._oauth.logout(user_id)
            except Exception as e:
                # Still sign the user out here and at Kinde. Returning a response (not
                # raising) is what saves the cleared session to the cookie
                self._logger.error("Logout failed: %s", type(e).__name__)
                try:
                    logout_url = await self._oauth.logout()
                except Exception as e:
                    # The Kinde logout URL can't be built either: sign out locally only
                    self._logger.error("Logout URL failed: %s", type(e).__name__)
                    logout_url = "/"
            request.session.clear()
            return RedirectResponse(url=logout_url)
        
        # Register route
        @self.app.get("/register")
        async def register():
            """Redirect to Kinde registration page."""
            return RedirectResponse(url=await self._oauth.register())
        
        # User info route
        @self.app.get("/user")
        async def get_user():
            """Get the current user's information."""
            if not self._oauth.is_authenticated():
                return RedirectResponse(url=await self._oauth.login())
            return self._oauth.get_user_info()
    
    def can_auto_detect(self) -> bool:
        """
        Check if this framework can be auto-detected.
        
        Returns:
            bool: True if FastAPI is installed and available
        """
        try:
            import fastapi
            _ = fastapi  # Import check only
            return True
        except ImportError:
            return False 