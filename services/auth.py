import hashlib
import json
import os
import tempfile
import time
from pathlib import Path

import keyring
from cryptography.fernet import Fernet, InvalidToken
from keyring.backends.chainer import ChainerBackend
from playwright.async_api import StorageState

SERVICE = "OpenFeed MCP"
SECURE_BACKENDS = {
    "keyring.backends.Windows",
    "keyring.backends.macOS",
    "keyring.backends.SecretService",
    "keyring.backends.kwallet",
}


def has_session_cookie(state: StorageState) -> bool:
    return any(
        cookie.get("name") == "sessionid"
        and cookie.get("value")
        and cookie.get("domain", "").lstrip(".")
        in {"instagram.com", "www.instagram.com"}
        and (cookie.get("expires", -1) == -1 or cookie.get("expires", 0) > time.time())
        for cookie in state.get("cookies", [])
    )


class SessionStore:
    def __init__(self, settings: dict):
        self.path = settings["sessions"] / "instagram.enc"
        # Different storage directories have separate keys; no username is needed.
        self.account = hashlib.sha256(str(self.path.resolve()).encode()).hexdigest()[
            :24
        ]

    def _backend(self):
        backend = keyring.get_keyring()
        if isinstance(backend, ChainerBackend):
            backend = next(
                (
                    item
                    for item in backend.backends
                    if type(item).__module__ in SECURE_BACKENDS
                ),
                None,
            )
        if backend is None or type(backend).__module__ not in SECURE_BACKENDS:
            raise RuntimeError(
                "An OS credential store is required. Run 'python -m keyring diagnose'; "
                "enable Windows Credential Locker, macOS Keychain, or a Linux "
                "Secret Service/KWallet. Plaintext keyring backends are refused."
            )
        return backend

    def _cipher(self, create: bool = False) -> Fernet:
        try:
            backend = self._backend()
            key = backend.get_password(SERVICE, self.account)
            if key is None and create:
                key = Fernet.generate_key().decode("ascii")
                backend.set_password(SERVICE, self.account, key)
            if key is None:
                raise ValueError("Missing session key.")
            return Fernet(key.encode("ascii"))
        except RuntimeError:
            raise
        except Exception:
            raise RuntimeError(
                "Cannot unlock the session key. Run 'python server.py login'."
            ) from None

    def save(self, state: StorageState) -> None:
        if not has_session_cookie(state):
            raise ValueError(
                "Login was not completed. No valid Instagram session cookie found."
            )
        # Persist only Instagram data; never a complete browser profile.
        state = {
            "cookies": [
                cookie
                for cookie in state.get("cookies", [])
                if cookie.get("domain", "").lstrip(".")
                in {"instagram.com", "www.instagram.com"}
            ],
            "origins": [
                origin
                for origin in state.get("origins", [])
                if origin.get("origin")
                in {"https://www.instagram.com", "https://instagram.com"}
            ],
        }
        encrypted = self._cipher(create=True).encrypt(json.dumps(state).encode())
        self.path.parent.mkdir(
            parents=True, exist_ok=True, mode=0o777 if os.name == "nt" else 0o700
        )
        descriptor, temporary = tempfile.mkstemp(dir=self.path.parent, suffix=".tmp")
        try:
            with os.fdopen(descriptor, "wb") as output:
                output.write(encrypted)
            if os.name != "nt":
                Path(temporary).chmod(0o600)
            os.replace(temporary, self.path)
        finally:
            Path(temporary).unlink(missing_ok=True)

    def load(self) -> StorageState:
        if not self.path.is_file():
            raise RuntimeError(
                "No saved session. First run 'python server.py login' locally."
            )
        cipher = self._cipher()
        try:
            state: StorageState = json.loads(cipher.decrypt(self.path.read_bytes()))
            if not has_session_cookie(state):
                raise ValueError("Expired cookie")
            return state
        except (InvalidToken, ValueError, TypeError, AttributeError):
            raise RuntimeError(
                "Saved session is expired or unreadable. Run 'python server.py login'."
            ) from None

    def forget(self) -> None:
        # Obtain the backend first so a locked keyring does not cause silent partial logout.
        backend = self._backend()
        if backend.get_password(SERVICE, self.account) is not None:
            backend.delete_password(SERVICE, self.account)
        self.path.unlink(missing_ok=True)
