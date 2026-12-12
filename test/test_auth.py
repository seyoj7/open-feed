import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cryptography.fernet import Fernet
from keyring.backends.chainer import ChainerBackend
from keyring.errors import PasswordDeleteError

from services.auth import SessionStore, has_session_cookie


class FakeKeyringBackend:
    def __init__(self, password: str | None = None):
        self.password = password
        self.set_calls: list[tuple[str, str, str]] = []
        self.delete_calls: list[tuple[str, str]] = []

    def get_password(self, service: str, account: str) -> str | None:
        return self.password

    def set_password(self, service: str, account: str, value: str) -> None:
        self.password = value
        self.set_calls.append((service, account, value))

    def delete_password(self, service: str, account: str) -> None:
        self.delete_calls.append((service, account))
        if self.password is None:
            raise PasswordDeleteError("Password not found")
        self.password = None


class HasSessionCookieTests(unittest.TestCase):
    def test_valid_session_cookies(self) -> None:
        future = time.time() + 3600
        for domain, expires in [
            ("instagram.com", future),
            (".instagram.com", -1),
            ("www.instagram.com", None),
        ]:
            cookie = {"name": "sessionid", "value": "token", "domain": domain}
            if expires is not None:
                cookie["expires"] = expires
            self.assertTrue(has_session_cookie({"cookies": [cookie]}))

    def test_invalid_or_expired_cookies(self) -> None:
        past = time.time() - 10
        cases = [
            [],
            [{"name": "csrftoken", "value": "x", "domain": ".instagram.com", "expires": -1}],
            [{"name": "sessionid", "value": "", "domain": ".instagram.com", "expires": -1}],
            [{"name": "sessionid", "value": "x", "domain": ".example.com", "expires": -1}],
            [{"name": "sessionid", "value": "x", "domain": ".instagram.com", "expires": past}],
        ]
        for cookies in cases:
            self.assertFalse(has_session_cookie({"cookies": cookies}))


class SessionStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.store = SessionStore()
        self.store.path = Path(self.temp_dir.name) / "sessions" / "instagram.enc"

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_backend_selection_and_rejection(self) -> None:
        Insecure = type("Insecure", (), {"__module__": "keyrings.alt.file"})
        Win = type("Win", (), {"__module__": "keyring.backends.Windows"})
        Mac = type("Mac", (), {"__module__": "keyring.backends.macOS"})
        insecure, win, mac = Insecure(), Win(), Mac()

        class FakeChainer(ChainerBackend):
            def __init__(self, items):
                self._items = items

            @property
            def backends(self):
                return self._items

        with patch("services.auth.keyring.get_keyring", return_value=FakeChainer([insecure, win, mac])):
            self.assertIs(self.store._backend(), win)

        with patch("services.auth.keyring.get_keyring", return_value=FakeChainer([insecure])):
            with self.assertRaises(RuntimeError):
                self.store._backend()

        with patch("services.auth.keyring.get_keyring", return_value=mac):
            self.assertIs(self.store._backend(), mac)

        for bad in (insecure, None):
            with patch("services.auth.keyring.get_keyring", return_value=bad):
                with self.assertRaises(RuntimeError):
                    self.store._backend()

    def test_cipher_creation_reuse_and_errors(self) -> None:
        with patch.object(self.store, "_backend", side_effect=RuntimeError("OS store required")):
            with self.assertRaises(RuntimeError) as ctx:
                self.store._cipher()
            self.assertEqual(str(ctx.exception), "OS store required")

        backend = FakeKeyringBackend()
        with patch.object(self.store, "_backend", return_value=backend):
            with self.assertRaises(RuntimeError):
                self.store._cipher(create=False)

            cipher = self.store._cipher(create=True)
            self.assertIsInstance(cipher, Fernet)
            self.assertEqual(len(backend.set_calls), 1)

            cipher2 = self.store._cipher(create=False)
            self.assertEqual(len(backend.set_calls), 1)
            self.assertEqual(cipher2.decrypt(cipher.encrypt(b"hello")), b"hello")

        bad_backend = FakeKeyringBackend(password="not-a-valid-fernet-key")
        with patch.object(self.store, "_backend", return_value=bad_backend):
            with self.assertRaises(RuntimeError):
                self.store._cipher()

    def test_save_and_load_filters_domains_and_validates_session(self) -> None:
        backend = FakeKeyringBackend()
        state = {
            "cookies": [
                {"name": "sessionid", "value": "secret", "domain": ".instagram.com", "expires": -1},
                {"name": "other", "value": "drop", "domain": ".example.com", "expires": -1},
            ],
            "origins": [
                {"origin": "https://www.instagram.com", "localStorage": []},
                {"origin": "https://example.com", "localStorage": []},
            ],
        }

        with patch.object(self.store, "_backend", return_value=backend):
            with self.assertRaises(RuntimeError):
                self.store.load()

            with self.assertRaises(ValueError):
                self.store.save({"cookies": [], "origins": []})

            self.store.save(state)
            self.assertTrue(self.store.path.is_file())
            loaded = self.store.load()
            self.assertEqual(len(loaded["cookies"]), 1)
            self.assertEqual(loaded["cookies"][0]["name"], "sessionid")
            self.assertEqual(len(loaded["origins"]), 1)
            self.assertEqual(loaded["origins"][0]["origin"], "https://www.instagram.com")

            # Expired session cookie inside encrypted payload is rejected on load.
            expired_payload = json.dumps(
                {
                    "cookies": [
                        {
                            "name": "sessionid",
                            "value": "secret",
                            "domain": ".instagram.com",
                            "expires": time.time() - 60,
                        }
                    ],
                    "origins": [],
                }
            ).encode()
            self.store.path.write_bytes(Fernet(backend.password.encode("ascii")).encrypt(expired_payload))
            with self.assertRaises(RuntimeError):
                self.store.load()

            # Corrupted ciphertext is rejected on load.
            self.store.path.write_bytes(b"corrupted")
            with self.assertRaises(RuntimeError):
                self.store.load()

    def test_forget_deletes_key_and_file_and_handles_missing(self) -> None:
        self.store.path.parent.mkdir(parents=True, exist_ok=True)
        self.store.path.write_bytes(b"encrypted")

        with patch.object(self.store, "_backend", side_effect=RuntimeError("locked")):
            with self.assertRaises(RuntimeError):
                self.store.forget()
        self.assertTrue(self.store.path.exists())

        backend = FakeKeyringBackend(password=Fernet.generate_key().decode("ascii"))
        with patch.object(self.store, "_backend", return_value=backend):
            self.store.forget()
            self.assertIsNone(backend.password)
            self.assertFalse(self.store.path.exists())

            # Calling forget again when both key and file are absent succeeds cleanly.
            self.store.forget()
            self.assertEqual(len(backend.delete_calls), 2)


if __name__ == "__main__":
    unittest.main()
