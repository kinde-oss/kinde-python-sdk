from .token_manager import TokenManager
import contextlib
import logging
import threading
import time
from typing import Dict, Any, Optional
from kinde_sdk.core.storage.storage_manager import StorageManager

# Revision of a session that was stored before revisions existed
_NO_REVISION = (0, 0, 0.0)


class UserSession:
    # Keyed by client_id and populated by OAuth. Kept in process memory so the
    # secret is never written to session storage (which may be a browser cookie).
    client_secrets: Dict[str, Optional[str]] = {}
    # Configured Kinde host per client_id, also set by OAuth. The Account API
    # host is checked against it rather than trusted from a token's iss claim.
    client_hosts: Dict[str, str] = {}

    def __init__(self):
        self.user_sessions = {}  # Store user-specific session data
        self.lock = threading.Lock()  # Add a lock for thread safety
        self.storage_manager = StorageManager()  # Use the provided storage backend
        # Users loaded while their token manager was busy; see _load_from_storage()
        self._unreconciled = set()

    def set_user_data(self, user_id: str, user_info: Dict[str, Any], token_data: Dict[str, Any], replace_tokens: bool = False):
        """
        Store user session details and associate tokens.

        Args:
            replace_tokens: If True, the stored access, ID and refresh tokens
                are all replaced by ``token_data`` instead of merged with it.
        """
        with self.lock:  # Acquire the lock
            # A secret passed in user_info (e.g. without an OAuth client) belongs to this
            # session's token manager only. It isn't shared with other sessions for the
            # same client, and it's never written to session storage.
            # May be None for PKCE flow.
            client_secret = user_info.get("client_secret") or self.client_secrets.get(user_info["client_id"])

            if user_id not in self.user_sessions:
                # Create new token manager
                token_manager = TokenManager(
                    user_id,
                    user_info["client_id"],
                    client_secret,
                    user_info["token_url"]
                )
                
                # Set redirect URI if available
                if "redirect_uri" in user_info:
                    token_manager.set_redirect_uri(user_info["redirect_uri"])
                
                self.user_sessions[user_id] = {
                    "user_info": user_info,
                    "token_manager": token_manager
                }
            else:
                # Update existing user info
                self.user_sessions[user_id]["user_info"] = user_info

            # Save again whenever the token manager refreshes its tokens
            self._persist_token_changes(user_id)

            # The manager may already exist (one per user), so give it the secret if it
            # has none, but keep a secret it already has
            session = self.user_sessions[user_id]
            token_manager = session["token_manager"]
            if not token_manager.client_secret and client_secret:
                token_manager.client_secret = client_secret

        # Set the tokens and save them as a new authorization. The token
        # manager's lock is held across both, so its tokens and their
        # revision always change together (see _sync_with_storage).
        #
        # self.lock is released first: the token manager's lock can be held
        # for a whole refresh, and waiting for it under self.lock would hold
        # up every other user's requests. Nothing waits for a token manager's
        # lock while holding self.lock; self.lock is only taken inside it.
        with token_manager.lock:
            with self.lock:
                # A logout may have removed the session while this waited.
                # This sign-in comes after it, so the session is put back.
                current = self.user_sessions.get(user_id)
                if current is None or current.get("token_manager") is not token_manager:
                    self.user_sessions[user_id] = session

            if replace_tokens:
                token_manager.set_tokens(token_data, replace=True)
            else:
                token_manager.set_tokens(token_data)

            self._commit_token_change(user_id, refreshed=False)

    def _save_to_storage(self, user_id: str):
        """Save session data to storage, under the revision its tokens have now."""
        session_data = self.user_sessions.get(user_id)
        if session_data:
            token_manager = session_data["token_manager"]

            # We need to serialize the session data
            # Token manager can't be directly serialized
            # Never persist client_secret, even if a caller passed it in user_info
            user_info = {k: v for k, v in session_data["user_info"].items() if k != "client_secret"}
            serialized_data = {
                "user_info": user_info,
                # A copy: the token manager updates its dict in place, and a
                # backend that keeps references must not see that as a save
                "tokens": dict(token_manager.tokens),
            }
            revision = self._as_revision(getattr(token_manager, "revision", None))
            if revision is not None:
                serialized_data["revision"] = list(revision)
            # Store with user: prefix to make it user-specific but device-independent
            # if you want device-specific sessions, remove the "user:" prefix
            self.storage_manager.setItems(user_id, serialized_data)
            token_manager.unsaved = False
            token_manager.device_id = self.storage_manager.get_device_id()

    def _persist_token_changes(self, user_id: str):
        """Save the session whenever its token manager stores new tokens (e.g. a refresh)."""
        token_manager = self.user_sessions[user_id]["token_manager"]
        token_manager.on_tokens_changed = (
            lambda refreshed=False: self._commit_token_change(user_id, refreshed=refreshed)
        )

    def _commit_token_change(self, user_id: str, refreshed: bool):
        """
        Give tokens that have just changed their revision, and save them.

        Args:
            refreshed: True when the tokens were refreshed from the previous
                ones. False when they come from a new authorization (a
                sign-in or a step-up), which outranks everything before it.

        A refresh only continues the authorization it started from. If the
        stored session moved past that point while the refresh was in flight
        (another process handled a step-up, say), the refreshed tokens are
        out of date: they are dropped and the stored ones adopted instead.
        """
        session_data = self.user_sessions.get(user_id)
        if not session_data:
            return
        token_manager = session_data["token_manager"]

        with token_manager.lock:
            cached = self._as_revision(getattr(token_manager, "revision", None)) or _NO_REVISION
            try:
                stored_session = self._stored_session(user_id)
            except Exception:
                # Not known. The revision is still advanced, so that a save
                # that fails below is repeated by _sync_with_storage().
                stored_session = None
            stored = self._stored_revision(stored_session)

            if refreshed:
                if stored > cached:
                    self._adopt_stored(token_manager, stored_session["tokens"], stored)
                    return
                token_manager.revision = (cached[0], cached[1] + 1, time.time())
            else:
                token_manager.revision = (max(cached[0], stored[0]) + 1, 0, time.time())

            # Unsaved until the write returns. If it raises, _sync_with_storage()
            # repeats it, including when the stored session has gone by then.
            token_manager.unsaved = True
            self._save_to_storage(user_id)

    def _adopt_stored(self, token_manager: TokenManager, tokens: Dict[str, Any], revision: tuple):
        """
        Replace the cached tokens with a stored copy. Call this under the
        token manager's lock.
        """
        token_manager.tokens = dict(tokens)
        token_manager.revision = revision
        token_manager.device_id = self.storage_manager.get_device_id()
        # "Unsaved" described the tokens this replaces. The adopted ones are
        # in storage already, and must not be written back if their record
        # is later removed.
        token_manager.unsaved = False

    def _cached_for_another_device(self, token_manager: TokenManager) -> bool:
        """
        Whether the cached tokens belong to another device session of this
        user. Storage is per device but the token manager is per user, so
        revisions from two devices can't be compared: the cached tokens must
        never be written to this device's record, whatever their revision.
        """
        cached_for = getattr(token_manager, "device_id", None)
        return cached_for is not None and cached_for != self.storage_manager.get_device_id()

    @staticmethod
    def _as_revision(value: Any) -> Optional[tuple]:
        """
        Read a revision: ``(authorization, refresh, saved_at)``, compared in
        that order.

        ``authorization`` counts the sign-ins and step-ups that have replaced
        the session's tokens, and ``refresh`` the refreshes since the last
        one. Tokens refreshed from an earlier authorization therefore never
        outrank a later authorization, however late the refresh finishes and
        whichever process ran it.

        The counters order changes that followed one another, whatever the
        clocks of the processes say. The time only settles a tie between two
        processes that made the same change at the same moment.
        """
        if not isinstance(value, (list, tuple)) or len(value) != 3:
            return None
        authorization, refresh, saved_at = value
        for counter in (authorization, refresh):
            if isinstance(counter, bool) or not isinstance(counter, int):
                return None
        if isinstance(saved_at, bool) or not isinstance(saved_at, (int, float)):
            return None
        return (authorization, refresh, float(saved_at))

    def _stored_session(self, user_id: str) -> Optional[Dict[str, Any]]:
        """The stored session for a user, if it holds tokens."""
        session_data = self.storage_manager.get(user_id)
        if not isinstance(session_data, dict):
            return None
        tokens = session_data.get("tokens")
        if not isinstance(tokens, dict) or "access_token" not in tokens:
            return None
        return session_data

    def _stored_revision(self, stored_session: Optional[Dict[str, Any]]) -> tuple:
        if stored_session is None:
            return _NO_REVISION
        return self._as_revision(stored_session.get("revision")) or _NO_REVISION

    def _sync_with_storage(self, user_id: str, token_manager: TokenManager):
        """
        Reconcile a session cached in this process with the stored session.

        Both can be out of date. Another process may have stored newer tokens
        (a step-up, a refresh, a later sign-in). And the store may hold older
        ones: session backends write a request's whole session back when it
        ends, and a cookie session is whatever cookie the request carried, so
        a request that began before the tokens changed puts the old ones back.

        The revision saved with the tokens decides. Newer stored tokens are
        adopted. Older stored tokens are never adopted, and are overwritten
        with the current ones. Tokens changed in memory without being saved
        are left alone.

        The comparison and what follows from it happen under the token
        manager's lock. A refresh holds that lock until its tokens are saved,
        so a decision made here can't be applied over tokens that changed
        after it was made.
        """
        with token_manager.lock:
            stored_session = self._stored_session(user_id)
            other_device = self._cached_for_another_device(token_manager)
            if stored_session is None:
                # Nothing stored to compare with. If that is because a save
                # failed and the record has since gone, save again: these
                # tokens exist nowhere else. A session that was logged out is
                # no longer in user_sessions and is not written back.
                if (
                    not other_device
                    and getattr(token_manager, "unsaved", False)
                    and token_manager.tokens.get("access_token")
                    and user_id in self.user_sessions
                ):
                    self._save_to_storage(user_id)
                return

            stored_revision = self._stored_revision(stored_session)
            cached_revision = self._as_revision(getattr(token_manager, "revision", None))
            if other_device or not token_manager.tokens:
                # Nothing cached (the cold load couldn't take the lock), or
                # what is cached belongs to another device session: adopt
                self._adopt_stored(token_manager, stored_session["tokens"], stored_revision)
            elif cached_revision is None:
                # Nothing to compare with yet: keep the cached tokens
                token_manager.revision = stored_revision
            elif stored_revision > cached_revision:
                self._adopt_stored(token_manager, stored_session["tokens"], stored_revision)
            elif stored_revision < cached_revision:
                self._save_to_storage(user_id)

    def reset(self):
        """Reset all session data - useful for testing"""
        with self.lock:
            self.user_sessions = {}
            self._unreconciled = set()
            # Also reset the TokenManager instances
            from .token_manager import TokenManager
            TokenManager.reset_instances()


    def _load_from_storage(self, user_id: str) -> bool:
        """Load session data from storage if not already in memory."""
        if user_id in self.user_sessions:
            return True
            
        session_data = self.storage_manager.get(user_id)
        if not session_data:
            return False
            
        # Verify we have all the required data
        user_info = session_data.get("user_info", {})
        tokens = session_data.get("tokens", {})
        
        # Ensure we have all essential data
        if (not user_info or not tokens or 
            "client_id" not in user_info or 
            "token_url" not in user_info or
            "access_token" not in tokens):
            return False

        # Sessions saved by older SDK versions may still contain client_secret. Drop it,
        # and write the cleaned record back so it doesn't stay in the stored session
        if "client_secret" in user_info:
            user_info = {k: v for k, v in user_info.items() if k != "client_secret"}
            self.storage_manager.setItems(user_id, {**session_data, "user_info": user_info})

        token_manager = TokenManager(
            user_id,
            user_info.get("client_id"),
            self.client_secrets.get(user_info.get("client_id")),
            user_info.get("token_url")
        )
        
        # Set redirect URI if available
        if "redirect_uri" in user_info:
            token_manager.set_redirect_uri(user_info["redirect_uri"])
            
        # Set tokens. The token manager is shared by every session object in
        # this process, so it may already hold newer tokens than this stored
        # session, which can be an older copy (see _sync_with_storage).
        stored_revision = self._stored_revision(session_data)
        # Not waited for: this runs under self.lock, and the token manager's
        # lock can be held for a whole refresh by another session object.
        # Waiting would hold up every other user's lookups here. If it is
        # busy, get_token_manager() reconciles after releasing self.lock.
        if token_manager.lock.acquire(blocking=False):
            try:
                cached_revision = self._as_revision(getattr(token_manager, "revision", None))
                # Equal revisions keep the cached tokens: they may hold a
                # change that hasn't been saved yet
                if (
                    cached_revision is None
                    or not token_manager.tokens
                    or stored_revision > cached_revision
                    or self._cached_for_another_device(token_manager)
                ):
                    self._adopt_stored(token_manager, tokens, stored_revision)
            finally:
                token_manager.lock.release()
        else:
            self._unreconciled.add(user_id)

        # Store in memory
        self.user_sessions[user_id] = {
            "user_info": user_info,
            "token_manager": token_manager,
        }

        # Save again whenever the token manager refreshes its tokens
        self._persist_token_changes(user_id)
        
        return True

    def get_user_data(self, user_id: str) -> Optional[Dict[str, Any]]:
        """Retrieve stored user session details."""
        with self.lock:
            # Try to load from storage if not in memory
            if user_id not in self.user_sessions:
                if not self._load_from_storage(user_id):
                    return None
                    
            return self.user_sessions.get(user_id, {}).get("user_info")

    def get_token_manager(self, user_id: str) -> Optional[TokenManager]:
        """Get the token manager for a user."""
        with self.lock:
            # Try to load from storage if not in memory
            if user_id not in self.user_sessions:
                if not self._load_from_storage(user_id):
                    return None
                token_manager = self.user_sessions.get(user_id, {}).get("token_manager")
                if user_id not in self._unreconciled:
                    return token_manager
                self._unreconciled.discard(user_id)
            else:
                token_manager = self.user_sessions[user_id].get("token_manager")

        # Another process may have replaced the session's tokens. Checked after
        # releasing self.lock: this waits for a refresh in flight for this
        # user, which must not hold up every other user's requests.
        if token_manager is not None:
            try:
                self._sync_with_storage(user_id, token_manager)
            except Exception as e:
                # The session store can't be read or written just now. The
                # cached tokens are still good: keep them, and compare again
                # on the next call.
                logging.warning(
                    "Could not compare the cached session with the stored one, will retry: %s",
                    type(e).__name__,
                )
        return token_manager


    def is_authenticated(self, user_id: str) -> bool:
        """Check if the user is authenticated with a valid token."""
        token_manager = self.get_token_manager(user_id)
        if not token_manager:
            return False
        
        try:
            # Try to get a valid access token
            # This will handle refreshing if needed
            access_token = token_manager.get_access_token()
            return access_token is not None and len(access_token) > 0
        except ValueError:
            # Token is expired and cannot be refreshed
            return False
        except Exception:
            # Any other error means authentication failed
            return False

    def logout(self, user_id: str) -> None:
        """Clear user session and tokens."""
        with self.lock:
            # Try to load from storage if not in memory
            if user_id not in self.user_sessions:
                if not self._load_from_storage(user_id):
                    return  # No session to clear
            
            token_manager = self.user_sessions.get(user_id, {}).get("token_manager")

        # Saves run under the token manager's lock. Holding it until the
        # session is gone from memory and storage means a save already under
        # way finishes first, and one that starts later finds no session and
        # writes nothing: logout can't be undone by a save.
        #
        # self.lock is released while waiting for it (see set_user_data): a
        # refresh in flight for this user must not hold up other users.
        with (token_manager.lock if token_manager else contextlib.nullcontext()):
            if token_manager:
                # Another logout may have finished while this one waited
                current = self.user_sessions.get(user_id)
                if current is None or current.get("token_manager") is not token_manager:
                    return

                # Revoke token if possible
                try:
                    token_manager.revoke_token()
                except Exception:
                    pass  # Best effort
                # Nothing of a logged-out session is saved again later
                token_manager.unsaved = False

            with self.lock:
                self._unreconciled.discard(user_id)

                # Delete from memory
                if user_id in self.user_sessions:
                    del self.user_sessions[user_id]

                # Delete from storage
                self.storage_manager.clear_device_data()

    def cleanup_expired_sessions(self) -> None:
        """Remove expired sessions from memory and storage."""
        with self.lock:
            current_time = time.time()

            for user_id, session in list(self.user_sessions.items()):
                token_manager = session.get("token_manager")
                if token_manager is None:
                    del self.user_sessions[user_id]
                    self.storage_manager.delete(user_id)
                    continue

                # A busy token manager is being refreshed or is receiving the
                # tokens of a sign-in, so its session is left for the next
                # cleanup. Not waited for, as this runs under self.lock (see
                # _load_from_storage). Held while the session is removed, so
                # that a sign-in can't be setting its tokens meanwhile.
                if not token_manager.lock.acquire(blocking=False):
                    continue
                try:
                    tokens = token_manager.tokens
                    expired = not tokens or tokens.get("expires_at", 0) < current_time
                    # If there's a refresh token, we can keep the session
                    if expired and "refresh_token" not in tokens:
                        del self.user_sessions[user_id]
                        self.storage_manager.delete(user_id)
                finally:
                    token_manager.lock.release()
