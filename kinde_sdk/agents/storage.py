"""
Pluggable storage for the agent client: tokens and dynamic client registrations.

Tokens are keyed by resource and account, and carry the issuer they came from.
Registrations are keyed by issuer and redirect URI. Values are plain JSON-safe
dicts so any store (a database, an encrypted session, a keychain) can hold them.
"""

import asyncio
import contextlib
import json
import os
import tempfile
from typing import Any, Callable, Dict, Iterator, Optional, Protocol

try:  # POSIX
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]
    import msvcrt


class AgentClientStorage(Protocol):
    """Where an agent keeps its tokens and DCR registrations.

    A store can also define these conditional methods, each one atomic step.
    The client uses them when present. Without them it reads, compares and then
    writes, and another change can land in between: even within one process, a
    sign-in or ``disconnect()`` during a refresh can be overwritten or undone.
    Define them if the store is shared between processes or clients, or if one
    client may refresh, sign in or disconnect at the same time. The built-in
    stores all have them:

    - ``async delete_registration_if_client(key, client_id)`` deletes the
      registration only if it still has that ``client_id``.
    - ``async delete_tokens_if_refresh_token(key, refresh_token)`` deletes the
      tokens only if they still hold that ``refresh_token``, so a failed refresh
      never removes a newer pair another process just saved.
    - ``async delete_tokens_if_access_token(key, access_token)`` deletes the
      tokens only if they still hold that ``access_token``, so a refused token
      never takes a newer sign-in with it.
    - ``async set_tokens_if_refresh_token(key, refresh_token, tokens)`` saves
      ``tokens`` only if the stored tokens still hold that ``refresh_token``, so a
      slow refresh never overwrites a newer sign-in or undoes a sign-out.
    """

    async def get_tokens(self, key: str) -> Optional[Dict[str, Any]]: ...

    async def set_tokens(self, key: str, tokens: Dict[str, Any]) -> None: ...

    async def delete_tokens(self, key: str) -> None: ...

    async def get_registration(self, key: str) -> Optional[Dict[str, Any]]: ...

    async def set_registration(self, key: str, registration: Dict[str, Any]) -> None: ...

    async def delete_registration(self, key: str) -> None: ...


class InMemoryAgentStorage:
    """Keeps everything in the process. For tests and short-lived agents."""

    def __init__(self):
        self._tokens: Dict[str, Dict[str, Any]] = {}
        self._registrations: Dict[str, Dict[str, Any]] = {}

    async def get_tokens(self, key: str) -> Optional[Dict[str, Any]]:
        """Return a copy of the stored tokens, or ``None``."""
        value = self._tokens.get(key)
        return dict(value) if value is not None else None

    async def set_tokens(self, key: str, tokens: Dict[str, Any]) -> None:
        self._tokens[key] = dict(tokens)

    async def delete_tokens(self, key: str) -> None:
        self._tokens.pop(key, None)

    async def get_registration(self, key: str) -> Optional[Dict[str, Any]]:
        """Return a copy of the stored registration, or ``None``."""
        value = self._registrations.get(key)
        return dict(value) if value is not None else None

    async def set_registration(self, key: str, registration: Dict[str, Any]) -> None:
        self._registrations[key] = dict(registration)

    async def delete_registration(self, key: str) -> None:
        self._registrations.pop(key, None)

    async def delete_registration_if_client(self, key: str, client_id: Optional[str]) -> None:
        """Delete the registration only if it still belongs to ``client_id``."""
        if (self._registrations.get(key) or {}).get("client_id") == client_id:
            self._registrations.pop(key, None)

    async def delete_tokens_if_refresh_token(self, key: str, refresh_token: Optional[str]) -> None:
        """Delete the tokens only if they still hold ``refresh_token``."""
        if (self._tokens.get(key) or {}).get("refresh_token") == refresh_token:
            self._tokens.pop(key, None)

    async def delete_tokens_if_access_token(self, key: str, access_token: str) -> None:
        """Delete the tokens only if they still hold ``access_token``."""
        if (self._tokens.get(key) or {}).get("access_token") == access_token:
            self._tokens.pop(key, None)

    async def set_tokens_if_refresh_token(self, key: str, refresh_token: str, tokens: Dict[str, Any]) -> None:
        """Save ``tokens`` only if the stored tokens still hold ``refresh_token``."""
        stored = self._tokens.get(key)
        if stored is not None and stored.get("refresh_token") == refresh_token:
            self._tokens[key] = dict(tokens)


class FileAgentStorage:
    """Keeps everything in one JSON file readable only by the current user (mode 0600).

    Suitable for CLI agents on a single-user machine. The file holds refresh
    tokens and client secrets in plain text, so prefer the OS keychain or an
    encrypted store where one is available.

    On Windows the 0600 mode has no effect: the file gets the folder's access
    rules instead. Keep it in a folder only you can read, such as one under
    your user profile, never a shared folder.

    File reads, writes and lock waits run in a worker thread, so a lock held by
    another process never blocks the event loop. A cancelled save or delete still
    finishes before the cancellation is raised.

    Several processes may share one file: each update holds an OS lock on a
    ``<path>.lock`` file next to it, so one process never overwrites another's
    rotated refresh token or registration.
    """

    def __init__(self, path: str):
        self.path = os.path.expanduser(path)
        self._lock: Optional[asyncio.Lock] = None

    def _read(self) -> Dict[str, Dict[str, Any]]:
        """Load the file, or empty sections when it doesn't exist yet."""
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except FileNotFoundError:
            return {"tokens": {}, "registrations": {}}
        data.setdefault("tokens", {})
        data.setdefault("registrations", {})
        return data

    def _write(self, data: Dict[str, Dict[str, Any]]) -> None:
        """Write the file atomically with mode 0600."""
        directory = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(directory, mode=0o700, exist_ok=True)
        # Write then rename so a crash never leaves a half-written file
        fd, temp_path = tempfile.mkstemp(dir=directory, prefix=".kinde-agent-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                # Inside the with, so a failure here still closes the file
                os.chmod(temp_path, 0o600)
                json.dump(data, handle)
            os.replace(temp_path, self.path)
        except BaseException:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
            raise

    @contextlib.contextmanager
    def _file_lock(self) -> Iterator[None]:
        """Hold an exclusive OS lock on ``<path>.lock`` for one read-modify-write."""
        # Serializes read-modify-write across processes; the asyncio lock covers this process
        directory = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(directory, mode=0o700, exist_ok=True)
        fd = os.open(self.path + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            # Lock before the inner try, so a failed lock (Windows gives up after about 10 seconds)
            # is never followed by an unlock of a region this process doesn't hold
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX)
            else:  # pragma: no cover - Windows
                msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                else:  # pragma: no cover - Windows
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        finally:
            os.close(fd)

    def _guard(self) -> asyncio.Lock:
        """Return the in-process lock, created lazily so it binds to the running event loop (Python 3.9)."""
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    async def _get(self, section: str, key: str) -> Optional[Dict[str, Any]]:
        async with self._guard():
            return (await asyncio.to_thread(self._read))[section].get(key)

    async def _set(self, section: str, key: str, value: Optional[Dict[str, Any]]) -> None:
        await self._transaction(lambda data: True, section, key, value)

    async def _transaction(
        self, condition: Callable[[Dict[str, Dict[str, Any]]], bool], section: str, key: str, value: Any
    ) -> None:
        """Under both locks, set or delete one entry if ``condition(data)`` holds, off the event loop."""

        def run() -> None:
            # Lock, read, check, write and unlock all happen in this one worker thread
            with self._file_lock():
                data = self._read()
                if condition(data):
                    if value is None:
                        data[section].pop(key, None)
                    else:
                        data[section][key] = value
                    self._write(data)

        async with self._guard():
            # A started thread can't be stopped, so if this call is cancelled, wait for the thread before
            # releasing the lock: otherwise its late write could undo the next caller's change.
            # A plain future, not a task, so shutting the loop down doesn't cancel it early.
            worker = asyncio.get_running_loop().run_in_executor(None, run)
            cancelled: Optional[asyncio.CancelledError] = None
            while not worker.done():
                try:
                    await asyncio.wait([worker])
                except asyncio.CancelledError as exc:
                    cancelled = exc
            if cancelled is not None:
                worker.exception()  # mark any error as seen; the cancellation is what the caller gets
                raise cancelled
            worker.result()

    async def get_tokens(self, key: str) -> Optional[Dict[str, Any]]:
        return await self._get("tokens", key)

    async def set_tokens(self, key: str, tokens: Dict[str, Any]) -> None:
        await self._set("tokens", key, tokens)

    async def delete_tokens(self, key: str) -> None:
        await self._set("tokens", key, None)

    async def get_registration(self, key: str) -> Optional[Dict[str, Any]]:
        return await self._get("registrations", key)

    async def set_registration(self, key: str, registration: Dict[str, Any]) -> None:
        await self._set("registrations", key, registration)

    async def delete_registration(self, key: str) -> None:
        await self._set("registrations", key, None)

    async def delete_registration_if_client(self, key: str, client_id: Optional[str]) -> None:
        """Delete the registration only if it still belongs to ``client_id``, under the file lock."""
        await self._transaction(
            lambda data: (data["registrations"].get(key) or {}).get("client_id") == client_id,
            "registrations",
            key,
            None,
        )

    async def delete_tokens_if_refresh_token(self, key: str, refresh_token: Optional[str]) -> None:
        """Delete the tokens only if they still hold ``refresh_token``, under the file lock."""
        await self._transaction(
            lambda data: (data["tokens"].get(key) or {}).get("refresh_token") == refresh_token, "tokens", key, None
        )

    async def delete_tokens_if_access_token(self, key: str, access_token: str) -> None:
        """Delete the tokens only if they still hold ``access_token``, under the file lock."""
        await self._transaction(
            lambda data: (data["tokens"].get(key) or {}).get("access_token") == access_token, "tokens", key, None
        )

    async def set_tokens_if_refresh_token(self, key: str, refresh_token: str, tokens: Dict[str, Any]) -> None:
        """Save ``tokens`` only if the stored tokens still hold ``refresh_token``, under the file lock."""

        def still_current(data: Dict[str, Dict[str, Any]]) -> bool:
            stored = data["tokens"].get(key)
            return stored is not None and stored.get("refresh_token") == refresh_token

        await self._transaction(still_current, "tokens", key, tokens)
