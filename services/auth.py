import hashlib
import json
import os
import tempfile
import time
from pathlib import Path

import keyring
from cryptography.fernet import Fernet, InvalidToken
from keyring.backends.chainer import ChainerBackend
from keyring.errors import PasswordDeleteError
from playwright.async_api import StorageState

from config import SESSIONS

SERVICE = "OpenFeed MCP"
SECURE_BACKENDS = {
    "keyring.backends.Windows",
    "keyring.backends.macOS",
    "keyring.backends.SecretService",
    "keyring.backends.kwallet",
}

INSTAGRAM_DOMAINS = {"instagram.com", "www.instagram.com"}
INSTAGRAM_ORIGINS = {f"https://{domain}" for domain in INSTAGRAM_DOMAINS}


def has_session_cookie(state: StorageState) -> bool:
    now = time.time()
    for cookie in state.get("cookies", []):
        if (
            cookie.get("name") == "sessionid"
            and cookie.get("value")
            and cookie.get("domain", "").lstrip(".") in INSTAGRAM_DOMAINS
        ):
            expires = cookie.get("expires", -1)
            if expires == -1 or expires > now:
                return True
    return False


class SessionStore:
    def __init__(self):
        self.path = SESSIONS / "instagram.enc"
        self.account = hashlib.sha256(str(self.path.resolve()).encode()).hexdigest()[
            :24
        ]

    def _backend(self):
        backend = keyring.get_keyring()
        candidates = (
            backend.backends if isinstance(backend, ChainerBackend) else (backend,)
        )
        for candidate in candidates:
            if type(candidate).__module__ in SECURE_BACKENDS:
                return candidate
        raise RuntimeError(
            "An OS credential store is required. Run 'python -m keyring diagnose'; "
            "enable Windows Credential Locker, macOS Keychain, or a Linux "
            "Secret Service/KWallet. Plaintext keyring backends are refused."
        )

    def _cipher(self, create: bool = False) -> Fernet:
        backend = self._backend()
        try:
            key = backend.get_password(SERVICE, self.account)
            if key is None and not create:
                raise ValueError("Missing session key.")
            if key is None:
                key = Fernet.generate_key().decode("ascii")
                backend.set_password(SERVICE, self.account, key)
            return Fernet(key.encode("ascii"))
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
        filtered_state: StorageState = {
            "cookies": [
                cookie
                for cookie in state.get("cookies", [])
                if cookie.get("domain", "").lstrip(".") in INSTAGRAM_DOMAINS
            ],
            "origins": [
                origin
                for origin in state.get("origins", [])
                if origin.get("origin") in INSTAGRAM_ORIGINS
            ],
        }
        encrypted = self._cipher(create=True).encrypt(
            json.dumps(filtered_state).encode()
        )
        self.path.parent.mkdir(
            parents=True, exist_ok=True, mode=0o777 if os.name == "nt" else 0o700
        )
        descriptor, temporary = tempfile.mkstemp(dir=self.path.parent, suffix=".tmp")
        temp_path = Path(temporary)
        try:
            with os.fdopen(descriptor, "wb") as output:
                output.write(encrypted)
            if os.name != "nt":
                temp_path.chmod(0o600)
            os.replace(temp_path, self.path)
        finally:
            temp_path.unlink(missing_ok=True)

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
        try:
            backend.delete_password(SERVICE, self.account)
        except PasswordDeleteError:
            pass
        self.path.unlink(missing_ok=True)
