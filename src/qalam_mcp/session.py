"""Private, atomic session storage shared by independent agent processes."""

import json
import os
import sys
import tempfile
import time
from contextlib import contextmanager, suppress
from pathlib import Path

from filelock import FileLock, Timeout
from keyring.errors import PasswordDeleteError
from platformdirs import user_data_path

from .errors import QalamError

ORIGIN = "https://qalam.nust.edu.pk"
HOST = "qalam.nust.edu.pk"


def state_directory() -> Path:
    configured = os.environ.get("QALAM_STATE_DIR")
    if configured:
        return Path(configured).expanduser().resolve()
    if os.name == "nt":
        # Packaged apps such as Claude desktop see a private copy of AppData, so a terminal
        # login saved there would not be shared with the server they start.
        directory = Path.home() / ".qalam-mcp"
        adopt_old_state(user_data_path("qalam-mcp"), directory)
        return directory
    return user_data_path("qalam-mcp")


def adopt_old_state(old: Path, new: Path) -> None:
    """Moves what earlier versions kept in AppData, so no session or password is left there.

    Only the first start moves files. Later ones just delete, or an old session that turns up
    after a logout would sign the user in again.
    """
    done = new / "appdata-moved"
    first = not done.exists()
    for name in ("session.json", "lms-session.json", "access-token", "qalam-credentials.json"):
        if not (old / name).is_file():
            continue
        with suppress(OSError):  # in use, or another process was faster; the next start retries
            new.mkdir(parents=True, exist_ok=True)
            if first and not (new / name).exists():
                os.replace(old / name, new / name)
            else:
                (old / name).unlink()
    if first:
        new.mkdir(parents=True, exist_ok=True)
        done.touch()


class PrivateStore:
    """One 0600 JSON file in the 0700 state directory, guarded by its own lock file."""

    filename = ""
    lockname = ""
    label = ""

    def __init__(self, directory: Path | None = None):
        self.directory = directory or state_directory()

    def prepare(self) -> None:
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        if os.name == "posix":
            self.directory.chmod(0o700)

    @contextmanager
    def locked(self):
        self.prepare()
        try:
            with FileLock(str(self.directory / self.lockname), timeout=90, mode=0o600):
                yield
        except Timeout as exc:
            raise QalamError(
                "SESSION_BUSY",
                f"Another agent is using the shared {self.label} session. Retry shortly.",
            ) from exc

    def read(self) -> dict | None:
        path = self.directory / self.filename
        if not path.exists():
            return None
        try:
            value = json.loads(path.read_text())
            if not isinstance(value, dict) or value.get("version") != 1 or not self.valid(value):
                raise ValueError("Unsupported session")
            return value
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            raise QalamError(
                "SESSION_INVALID", f"Saved {self.label} session is invalid. Run qalam-mcp login."
            ) from exc

    def valid(self, value: dict) -> bool:
        raise NotImplementedError

    def write_private(self, name: str, content: str) -> None:
        self.prepare()
        fd, temporary = tempfile.mkstemp(prefix=".write-", dir=self.directory)
        try:
            with os.fdopen(fd, "w") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.directory / name)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def clear(self) -> None:
        with self.locked():
            (self.directory / self.filename).unlink(missing_ok=True)


class SessionStore(PrivateStore):
    filename = "session.json"
    lockname = "session.lock"
    label = "Qalam"

    def valid(self, value: dict) -> bool:
        return isinstance(value.get("cookies"), list)

    def load(self) -> dict | None:
        return self.read()

    def write(self, state: dict) -> None:
        # Only this explicit schema is persisted; never accept/store arbitrary password fields.
        data = {
            "version": 1,
            "cookies": [c for c in state["cookies"] if c.get("domain", "").lstrip(".") == HOST],
            "user_agent": state.get("user_agent", "QalamMCP/0.1"),
            "username": state.get("username"),
            "authenticated_at": state.get("authenticated_at"),
        }
        self.write_private(self.filename, json.dumps(data))


class LmsSessionStore(PrivateStore):
    """The Moodle mobile token, or a browser's web session (cookies and sesskey) where the
    mobile service is off. Its own lock, so LMS calls never wait on Qalam's."""

    filename = "lms-session.json"
    lockname = "lms-session.lock"
    label = "LMS"

    def valid(self, value: dict) -> bool:
        web = isinstance(value.get("cookies"), dict) and isinstance(value.get("sesskey"), str)
        return (isinstance(value.get("token"), str) or web) and isinstance(
            value.get("user_id"), int
        )

    def load(self) -> dict | None:
        with self.locked():
            return self.read()

    def save(self, session: dict) -> None:
        secret = ("token",) if "token" in session else ("cookies", "sesskey")
        data = {
            "version": 1,
            **{name: session[name] for name in secret},
            "user_id": session["user_id"],
            "full_name": session.get("full_name"),
            "username": session.get("username"),
            "authenticated_at": session.get("authenticated_at"),
        }
        with self.locked():
            self.write_private(self.filename, json.dumps(data))


STORE_NAMES = {"win32": "Windows Credential Manager", "darwin": "the macOS Keychain"}
STORE_NAME = STORE_NAMES.get(sys.platform, "the system keyring (Secret Service)")


def credential_vault():
    """This system's own credential store, or None where there is none, as on most servers.

    Named explicitly rather than through keyring's automatic choice, which could select a
    third-party backend that writes to a file.
    """
    if sys.platform == "win32":
        from keyring.backends.Windows import WinVaultKeyring

        vault = WinVaultKeyring()
        vault.persist = "local machine"  # never roams with the Windows account
        return vault
    if sys.platform == "darwin":
        from keyring.backends.macOS import Keyring
    else:
        from keyring.backends.SecretService import Keyring
    return Keyring() if Keyring.viable else None


class VaultEntry:
    """One JSON value in the system's credential store, never in a file."""

    prefix = ""
    account = ""
    label = ""

    def __init__(self, directory: Path | None = None):
        # One entry per state directory, so a second account stays separate.
        location = os.path.normcase((directory or state_directory()).resolve())
        self.service = f"{self.prefix}:{location}"

    @contextmanager
    def _vault(self):
        try:
            yield credential_vault()
        except QalamError:
            raise
        except Exception:
            # Backend errors are not repeated: they could carry the value being stored.
            raise QalamError(
                "CREDENTIALS_UNAVAILABLE",
                f"{STORE_NAME[0].upper()}{STORE_NAME[1:]} could not be used for {self.label}. "
                "Nothing was written to a file instead.",
            ) from None

    def read(self) -> dict | None:
        with self._vault() as vault:
            stored = vault.get_password(self.service, self.account) if vault else None
        if stored is None:
            return None
        try:
            value = json.loads(stored)
            if value.get("version") != 1 or not self.valid(value):
                raise ValueError("Unsupported credentials")
            return value
        except (ValueError, TypeError, AttributeError):
            raise QalamError(
                "SESSION_INVALID", f"What is saved for {self.label} is invalid. Save it again."
            ) from None

    def valid(self, value: dict) -> bool:
        return all(
            isinstance(value.get(name), str) and bool(value[name].strip())
            for name in ("username", "password")
        )

    def store(self, **value) -> None:
        with self._vault() as vault:
            if vault is None:
                raise QalamError(
                    "AUTO_LOGIN_UNSUPPORTED",
                    f"Remembering a NUST password needs {STORE_NAME}, which is not available here.",
                )
            vault.set_password(self.service, self.account, json.dumps({"version": 1, **value}))

    def forget(self) -> None:
        with self._vault() as vault:
            if vault is None:
                raise QalamError(
                    "CREDENTIALS_UNAVAILABLE",
                    f"The password saved for {self.label} could not be removed, because "
                    f"{STORE_NAME} is not available. Try again when it is.",
                )
            try:
                vault.delete_password(self.service, self.account)
            except PasswordDeleteError:
                # Usually nothing was stored, but macOS says the same when it refuses.
                if vault.get_password(self.service, self.account) is not None:
                    raise


class QalamCredentials(VaultEntry):
    """Opt-in credentials for automatic Qalam renewal. Callers hold the Qalam session lock.

    Kept separate from session.json so existing session consumers never receive passwords.
    An empty marker file records the opt-in, so that nobody else's reads open the credential
    store: a locked one prompts, and fails without a desktop.
    """

    prefix = "qalam-mcp"
    account = "qalam-auto-login"
    label = "Qalam auto-login"

    def __init__(self, directory: Path | None = None):
        super().__init__(directory)
        self.files = PrivateStore(directory)
        self.marker = self.files.directory / "qalam-auto-login"
        self.old_file = self.files.directory / "qalam-credentials.json"

    def read(self) -> dict | None:
        self._adopt_old_file()
        return super().read() if self.marker.exists() else None

    def _adopt_old_file(self) -> None:
        """Moves the password that earlier versions kept in a file into the credential store."""
        if self.old_file.is_symlink() or not self.old_file.exists():
            return
        with self._vault() as vault:
            if vault is None:
                return  # unused from now on; logout removes it
        try:
            value = json.loads(self.old_file.read_text())
            usable = self.valid(value)
        except (OSError, ValueError, AttributeError):
            usable = False
        if usable:
            self.save(value["username"], value["password"], value.get("retry_after", 0))
        self.old_file.unlink()

    def forget(self) -> None:
        self.old_file.unlink(missing_ok=True)
        if self.marker.exists():
            super().forget()
            self.marker.unlink(missing_ok=True)

    def valid(self, value: dict) -> bool:
        return super().valid(value) and isinstance(value.get("retry_after", 0), (int, float))

    def save(self, username: str, password: str, retry_after: float = 0) -> None:
        first = not self.marker.exists()
        self.files.write_private(self.marker.name, "")  # before the entry it stands for
        try:
            self.store(username=username, password=password, retry_after=retry_after)
        except QalamError:
            if first:
                self.marker.unlink(missing_ok=True)
            raise

    def defer(self, credentials: dict) -> None:
        # Shared between processes; a burst of reads must not hammer a failed login.
        self.save(credentials["username"], credentials["password"], time.time() + 300)
