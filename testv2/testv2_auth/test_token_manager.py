import unittest
import pytest
from unittest.mock import patch, MagicMock
import time
import threading
import jwt

from kinde_sdk.auth.token_manager import TokenManager
from kinde_sdk.auth.user_session import UserSession
from testv2 import id_token_signing
from testv2.id_token_signing import sign


class TestTokenManagerExtended(unittest.TestCase):
    def setUp(self):
        # Also patched by conftest under pytest; repeated here so the file runs
        # with unittest too
        patcher = patch("kinde_sdk.auth.token_manager.get_signing_key", id_token_signing.get_signing_key)
        patcher.start()
        self.addCleanup(patcher.stop)
        # Clear the singleton instances before each test
        TokenManager.reset_instances()
        
        # Set up a token manager for testing
        self.token_manager = TokenManager(
            "test_user_id",
            "test_client_id",
            "test_client_secret",
            "https://example.com/oauth2/token"
        )

    def test_reset_instances(self):
        """Test the reset_instances class method"""
        # Create a token manager instance
        manager1 = TokenManager(
            "user1",
            "client_id",
            "client_secret",
            "token_url"
        )
        
        # Create another token manager instance with different user_id
        manager2 = TokenManager(
            "user2",
            "client_id",
            "client_secret",
            "token_url"
        )
        
        # Verify we have multiple instances
        self.assertEqual(len(TokenManager._instances), 3)  # includes test_user_id from setUp
        
        # Reset instances
        TokenManager.reset_instances()
        
        # Verify instances were cleared
        self.assertEqual(len(TokenManager._instances), 0)
        
        # Creating a new instance should create a fresh one
        manager3 = TokenManager(
            "user1",
            "new_client_id",
            "new_secret",
            "new_url"
        )
        
        # Should have different properties than the original
        self.assertEqual(manager3.client_id, "new_client_id")
        self.assertNotEqual(manager3.client_id, manager1.client_id)

    def test_thread_safety(self):
        """Test thread safety of singleton pattern"""
        # This test creates multiple threads that try to create TokenManager instances
        # simultaneously, then verifies that we still get proper singleton behavior
        
        # List to store created managers
        managers = []
        
        # Function for thread to create a TokenManager
        def create_manager():
            manager = TokenManager(
                "shared_user_id",
                "client_id",
                "secret",
                "url"
            )
            managers.append(manager)
        
        # Create and start multiple threads
        threads = []
        for _ in range(10):
            thread = threading.Thread(target=create_manager)
            threads.append(thread)
            thread.start()
        
        # Wait for all threads to complete
        for thread in threads:
            thread.join()
        
        # Verify all managers are the same instance
        for i in range(1, len(managers)):
            self.assertIs(managers[0], managers[i])

    def test_set_redirect_uri(self):
        """Test setting redirect URI"""
        redirect_uri = "https://example.com/callback"
        
        # Set redirect URI
        self.token_manager.set_redirect_uri(redirect_uri)
        
        # Verify it was set correctly
        self.assertEqual(self.token_manager.redirect_uri, redirect_uri)

    def test_get_id_token(self):
        """Test get_id_token method"""
        # Initially should be None
        self.assertIsNone(self.token_manager.get_id_token())
        
        # Set a token
        self.token_manager.tokens = {"id_token": "test_id_token"}
        
        # Now should return the token
        self.assertEqual(self.token_manager.get_id_token(), "test_id_token")

    def test_set_tokens_with_invalid_id_token(self):
        """Test set_tokens with an ID token that can't be decoded"""
        # Token data with ID token
        token_data = {
            "access_token": "test_access_token",
            "id_token": "invalid_id_token",
            "expires_in": 3600
        }
        
        # Mock jwt.decode to raise an exception
        with patch('jwt.decode') as mock_decode:
            mock_decode.side_effect = Exception("Invalid token")
            
            # Should handle the exception and set empty claims
            self.token_manager.set_tokens(token_data)
            
            # Verify both claims dicts are empty
            self.assertEqual(self.token_manager.tokens.get("access_token_claims", {}), {})
            self.assertEqual(self.token_manager.tokens.get("id_token_claims", {}), {})

    def test_exchange_code_missing_redirect_uri(self):
        """Test exchange_code_for_token without setting redirect URI"""
        # Don't set redirect_uri
        
        # Should raise ValueError
        with self.assertRaises(ValueError) as context:
            asyncio_test(self.token_manager.exchange_code_for_token("code"))
        
        self.assertIn("Redirect URI is not set", str(context.exception))

    def test_exchange_code_no_client_secret(self):
        """Test exchange_code_for_token without client_secret"""
        # Create manager with no client_secret
        manager = TokenManager(
            "user_without_secret",
            "client_id",
            None,  # No client_secret
            "https://example.com/token"
        )
        
        # Set redirect URI
        manager.set_redirect_uri("http://localhost/callback")
        
        # Mock requests.post
        with patch('requests.post') as mock_post:
            mock_response = MagicMock()
            mock_response.raise_for_status = MagicMock()
            mock_response.json.return_value = {
                "access_token": "new_token",
                "expires_in": 3600
            }
            mock_post.return_value = mock_response
            
            # Call the exchange method
            token = asyncio_test(manager.exchange_code_for_token("auth_code"))
            
            # Verify the request was made without client_secret
            args, kwargs = mock_post.call_args
            self.assertEqual(args[0], "https://example.com/token")
            self.assertNotIn("client_secret", kwargs["data"])
            self.assertEqual(token, "new_token")

    def test_get_access_token_no_token(self):
        """Test get_access_token when no token is available"""
        # Empty tokens dictionary
        self.token_manager.tokens = {}
        
        # Should raise ValueError
        with self.assertRaises(ValueError) as context:
            self.token_manager.get_access_token()
        
        self.assertIn("No access token available", str(context.exception))

    def test_refresh_access_token_no_refresh_token(self):
        """Test refresh_access_token when no refresh token is available"""
        # Set tokens without refresh token
        self.token_manager.tokens = {
            "access_token": "test_access_token"
        }
        
        # Should raise ValueError
        with self.assertRaises(ValueError) as context:
            self.token_manager.refresh_access_token()
        
        self.assertIn("No refresh token available", str(context.exception))

    def test_revoke_token_no_token(self):
        """Test revoke_token when no token is available"""
        # Empty tokens dictionary
        self.token_manager.tokens = {}
        
        # Should not raise exception, just return
        self.token_manager.revoke_token()  # This should not raise

    def test_refresh_token_without_client_secret(self):
        """Test refreshing token without client secret"""
        # Create manager with no client_secret
        manager = TokenManager(
            "refresh_without_secret",
            "client_id",
            None,  # No client_secret
            "https://example.com/token"
        )
        
        # Set tokens
        manager.tokens = {
            "access_token": "old_token",
            "refresh_token": "refresh_token"
        }
        
        # Mock requests.post
        with patch('requests.post') as mock_post:
            mock_response = MagicMock()
            mock_response.raise_for_status = MagicMock()
            mock_response.json.return_value = {
                "access_token": "new_token",
                "refresh_token": "new_refresh",
                "expires_in": 3600
            }
            mock_post.return_value = mock_response
            
            # Refresh token
            token = manager.refresh_access_token()
            
            # Verify request was made without client_secret
            args, kwargs = mock_post.call_args
            self.assertEqual(args[0], "https://example.com/token")
            self.assertNotIn("client_secret", kwargs["data"])
            self.assertEqual(token, "new_token")

    def test_revoke_token_with_error(self):
        """Test revoking token when the request fails"""
        # Set token
        self.token_manager.tokens = {
            "access_token": "token_to_revoke"
        }
        
        # Mock requests.post to raise an exception
        with patch('requests.post') as mock_post:
            mock_post.side_effect = Exception("Network error")
            
            # Should not raise exception
            self.token_manager.revoke_token()  # This should not raise
            
            # Tokens should be cleared
            self.assertEqual(self.token_manager.tokens, {})

    def test_revoke_token_without_client_secret(self):
        """Test revoking token without client secret"""
        # Create manager with no client_secret
        manager = TokenManager(
            "revoke_without_secret",
            "client_id",
            None,  # No client_secret
            "https://example.com/token"
        )
        
        # Set token
        manager.tokens = {
            "access_token": "token_to_revoke"
        }
        
        # Mock requests.post
        with patch('requests.post') as mock_post:
            mock_response = MagicMock()
            mock_response.raise_for_status = MagicMock()
            mock_post.return_value = mock_response
            
            # Revoke token
            manager.revoke_token()
            
            # Verify request was made without client_secret
            args, kwargs = mock_post.call_args
            self.assertEqual(args[0], "https://example.com/revoke")
            self.assertNotIn("client_secret", kwargs["data"])

    def test_get_claims(self):
        """Test get_claims returns the verified claims of the token"""
        # Initially should be empty
        self.assertEqual(self.token_manager.get_claims(), {})

        test_claims = {"sub": "123", "name": "Test User", "iss": "https://example.kinde.com"}
        self.token_manager.tokens = {"access_token": sign(test_claims)}

        with patch.dict(UserSession.client_hosts, {"test_client_id": "https://example.kinde.com"}):
            self.assertEqual(self.token_manager.get_claims(), test_claims)

    def test_set_tokens_with_valid_id_token(self):
        """Test set_tokens with a valid ID token that can be decoded"""
        # Create a mock ID token with claims
        test_claims = {"sub": "123", "name": "Test User", "email": "test@example.com"}
        
        # Token data with ID token
        token_data = {
            "access_token": "test_access_token",
            "id_token": "valid_id_token",
            "expires_in": 3600
        }
        
        # Mock jwt.decode to return our test claims
        with patch('jwt.decode') as mock_decode:
            mock_decode.return_value = test_claims
            
            # Set tokens with the mock
            self.token_manager.set_tokens(token_data)
            
            # Verify claims were set correctly
            self.assertEqual(self.token_manager.tokens.get("access_token_claims"), test_claims)
            self.assertEqual(self.token_manager.tokens.get("id_token_claims"), test_claims)

    def test_exchange_code_with_code_verifier(self):
        """Test exchange_code_for_token with code_verifier (PKCE flow)"""
        # Set redirect URI
        self.token_manager.set_redirect_uri("https://example.com/callback")
        
        # Mock requests.post
        with patch('requests.post') as mock_post:
            mock_response = MagicMock()
            mock_response.raise_for_status = MagicMock()
            mock_response.json.return_value = {
                "access_token": "test_access_token",
                "expires_in": 3600
            }
            mock_post.return_value = mock_response
            
            # Exchange code with code_verifier
            code_verifier = "test_code_verifier"
            token = asyncio_test(self.token_manager.exchange_code_for_token("auth_code", code_verifier))
            
            # Verify the code_verifier was included in the request
            args, kwargs = mock_post.call_args
            self.assertEqual(args[0], "https://example.com/oauth2/token")
            self.assertEqual(kwargs["data"]["code_verifier"], code_verifier)
            self.assertEqual(token, "test_access_token")

    def test_get_access_token_expired_with_refresh(self):
        """Test get_access_token when token is expired but refresh token is available"""
        # Set expired token with refresh token
        self.token_manager.tokens = {
            "access_token": "expired_token",
            "refresh_token": "refresh_token",
            "expires_at": time.time() - 100  # Expired
        }
        
        # Mock refresh_access_token
        with patch.object(self.token_manager, 'refresh_access_token') as mock_refresh:
            mock_refresh.return_value = "new_token"
            
            # Get token - should call refresh
            token = self.token_manager.get_access_token()
            
            # Verify refresh was called and returned the new token
            mock_refresh.assert_called_once()
            self.assertEqual(token, "new_token")

    def test_get_access_token_expired_no_refresh(self):
        """Test get_access_token when token is expired and no refresh token is available"""
        # Set expired token without refresh token
        self.token_manager.tokens = {
            "access_token": "expired_token",
            "expires_at": time.time() - 100  # Expired
        }
        
        # Should raise ValueError
        with self.assertRaises(ValueError) as context:
            self.token_manager.get_access_token()
        
        self.assertIn("Access token expired and no refresh token available", str(context.exception))

    def test_get_access_token_refreshes_without_deadlock(self):
        """Test that an expired access token is refreshed through the real refresh path"""
        # get_access_token() holds the lock while refresh_access_token() stores
        # the new tokens through set_tokens(), which takes the same lock
        self.token_manager.tokens = {
            "access_token": "expired_token",
            "refresh_token": "refresh_token",
            "expires_at": time.time() - 100  # Expired
        }
        new_token = jwt.encode({"sub": "user123"}, "k" * 32, algorithm="HS256")
        result = []

        with patch('requests.post') as mock_post:
            mock_post.return_value.json.return_value = {"access_token": new_token, "expires_in": 3600}

            thread = threading.Thread(
                target=lambda: result.append(self.token_manager.get_access_token()),
                daemon=True
            )
            thread.start()
            thread.join(timeout=5)

        self.assertFalse(thread.is_alive(), "get_access_token() deadlocked while refreshing")
        self.assertEqual(result, [new_token])
        self.assertEqual(mock_post.call_args.kwargs["data"]["grant_type"], "refresh_token")
        self.assertEqual(mock_post.call_args.kwargs["data"]["refresh_token"], "refresh_token")
        # The refresh response had no refresh token, so the current one is kept
        self.assertEqual(self.token_manager.tokens["refresh_token"], "refresh_token")

    def test_set_tokens_merges_by_default(self):
        """Test that set_tokens keeps the refresh and ID tokens a response doesn't include"""
        first_id_token = jwt.encode({"sub": "user123", "jti": "first"}, "k" * 32, algorithm="HS256")
        self.token_manager.set_tokens({
            "access_token": jwt.encode({"sub": "user123"}, "k" * 32, algorithm="HS256"),
            "refresh_token": "first_refresh_token",
            "id_token": first_id_token,
            "expires_in": 3600
        })

        # A refresh response without a refresh token or an ID token
        second_access_token = jwt.encode({"sub": "user123", "jti": "second"}, "k" * 32, algorithm="HS256")
        self.token_manager.set_tokens({"access_token": second_access_token, "expires_in": 3600})

        self.assertEqual(self.token_manager.tokens["access_token"], second_access_token)
        self.assertEqual(self.token_manager.tokens["refresh_token"], "first_refresh_token")
        self.assertEqual(self.token_manager.tokens["id_token"], first_id_token)

    def test_set_tokens_replace_drops_older_tokens(self):
        """Test that set_tokens(replace=True) keeps nothing from an earlier authorization"""
        self.token_manager.set_tokens({
            "access_token": jwt.encode({"sub": "user123"}, "k" * 32, algorithm="HS256"),
            "refresh_token": "first_refresh_token",
            "id_token": jwt.encode({"sub": "user123", "jti": "first"}, "k" * 32, algorithm="HS256"),
            "expires_in": 3600
        })
        tokens = self.token_manager.tokens

        second_access_token = jwt.encode({"sub": "user123", "jti": "second"}, "k" * 32, algorithm="HS256")
        self.token_manager.set_tokens({"access_token": second_access_token, "expires_in": 3600}, replace=True)

        self.assertEqual(self.token_manager.tokens["access_token"], second_access_token)
        self.assertNotIn("refresh_token", self.token_manager.tokens)
        self.assertNotIn("id_token", self.token_manager.tokens)
        self.assertNotIn("id_token_claims", self.token_manager.tokens)
        # Replaced in place: the session keeps a reference to this dict
        self.assertIs(self.token_manager.tokens, tokens)

    def test_exchange_code_drops_tokens_from_an_earlier_authorization(self):
        """Test that a code exchange keeps no ID or refresh token from before it"""
        self.token_manager.set_tokens({
            "access_token": jwt.encode({"sub": "user123"}, "k" * 32, algorithm="HS256"),
            "refresh_token": "first_refresh_token",
            "id_token": jwt.encode({"sub": "user123", "acr": "mfa"}, "k" * 32, algorithm="HS256"),
            "expires_in": 3600
        })
        self.token_manager.set_redirect_uri("http://localhost/callback")
        second_access_token = jwt.encode({"sub": "user123", "jti": "second"}, "k" * 32, algorithm="HS256")

        with patch('requests.post') as mock_post:
            mock_response = MagicMock()
            mock_response.raise_for_status = MagicMock()
            # The new response has no ID token and no refresh token
            mock_response.json.return_value = {"access_token": second_access_token, "expires_in": 3600}
            mock_post.return_value = mock_response

            token = asyncio_test(self.token_manager.exchange_code_for_token("auth_code"))

        self.assertEqual(token, second_access_token)
        self.assertNotIn("refresh_token", self.token_manager.tokens)
        self.assertNotIn("id_token", self.token_manager.tokens)
        self.assertEqual(self.token_manager.get_claims("id_token"), {})

    def test_set_tokens_replace_keeps_the_old_tokens_when_the_response_is_invalid(self):
        """Test that a response that can't be stored leaves the current tokens alone"""
        self.token_manager.set_tokens({
            "access_token": jwt.encode({"sub": "user123"}, "k" * 32, algorithm="HS256"),
            "refresh_token": "first_refresh_token",
            "expires_in": 3600
        })
        before = dict(self.token_manager.tokens)

        with self.assertRaises(TypeError):
            self.token_manager.set_tokens({"access_token": "new", "expires_in": None}, replace=True)

        self.assertEqual(self.token_manager.tokens, before)

    def test_refresh_checks_tokens_adopted_from_the_session(self):
        """Test that expired tokens adopted during a refresh are not returned as valid"""
        self.token_manager.set_tokens({"access_token": "old", "refresh_token": "old_refresh", "expires_in": -10})

        def adopt_expired_tokens(refreshed):
            # The session found a newer authorization in storage, already expired
            self.token_manager.tokens = {"access_token": "adopted", "expires_at": time.time() - 5}

        self.token_manager.on_tokens_changed = adopt_expired_tokens
        with patch('requests.post') as mock_post:
            mock_response = MagicMock()
            mock_response.json.return_value = {"access_token": "refreshed", "expires_in": 3600}
            mock_post.return_value = mock_response

            with self.assertRaises(ValueError):
                self.token_manager.get_access_token()
            self.assertEqual(mock_post.call_count, 1)

# Helper function to run async tests
def asyncio_test(coro):
    """Run a coroutine in the event loop and return its result."""
    import asyncio
    return asyncio.run(coro)


if __name__ == "__main__":
    unittest.main()