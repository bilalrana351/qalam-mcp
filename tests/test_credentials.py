"""The remembered Qalam password lives in the system's credential store and never in a file."""

import json
import sys

import httpx
import pytest
from keyring.errors import PasswordDeleteError
from test_reauthentication import Portal

from qalam_mcp import session
from qalam_mcp.client import QalamClient
from qalam_mcp.errors import QalamError
from qalam_mcp.login_safe import LoginSafe
from qalam_mcp.session import QalamCredentials, SessionStore

PASSWORD = "synthetic-password"
BACKENDS = {
    "win32": "keyring.backends.Windows",
    "darwin": "keyring.backends.macOS",
    "linux": "keyring.backends.SecretService",
}
needs_store = pytest.mark.skipif(session.credential_vault() is None, reason="no credential store")


def assert_not_on_disk(directory):
    files = [p for p in directory.rglob("*") if p.is_file()]
    assert files, "expected the session file to exist"
    for path in files:
        content = path.read_bytes()
        assert PASSWORD.encode() not in content, path.name
        assert PASSWORD.encode("utf-16-le") not in content, path.name
    assert not (directory / "qalam-credentials.json").exists()


@needs_store
@pytest.mark.real_vault
def test_real_store_holds_the_password_and_no_file_does(tmp_path, fixtures):
    store = SessionStore(tmp_path / "private")
    portal = Portal(fixtures)
    client = QalamClient(store, httpx.MockTransport(portal))
    try:
        result = client.login("synthetic-user", PASSWORD, remember=True)
        assert result["auto_login_enabled"]
        assert_not_on_disk(store.directory)
        assert type(session.credential_vault()).__module__ == BACKENDS[sys.platform]

        # A separate client, as a separate agent process would be, can still renew.
        other = QalamClient(SessionStore(store.directory), httpx.MockTransport(portal))
        assert other.credentials.read()["password"] == PASSWORD
        portal.expired = True
        assert other.list_courses()["courses"] and portal.posts == 2
        assert_not_on_disk(store.directory)

        # Another state directory is another account.
        assert QalamCredentials(tmp_path / "elsewhere").read() is None
    finally:
        client.credentials.forget()
    # Saving repeatedly must not leave a second copy behind in the vault.
    assert client.credentials.read() is None
    client.credentials.forget()  # nothing stored is not an error


def test_password_stays_off_disk_when_login_is_blocked_or_rejected(store, fixtures):
    portal = Portal(fixtures)
    client = QalamClient(store, httpx.MockTransport(portal))
    client.login("synthetic-user", PASSWORD, remember=True)
    portal.expired, portal.expiry_status = True, 401
    portal.login_error = httpx.Response(503, text="down")
    with pytest.raises(QalamError):
        client.list_courses()
    assert client.credentials.read()["retry_after"] > 0
    assert_not_on_disk(store.directory)
    portal.login_error, portal.bad_password = None, True
    with pytest.raises(QalamError):
        client.login("synthetic-user", PASSWORD, remember=True)
    assert client.credentials.read() is None
    assert_not_on_disk(store.directory)


def test_vault_failure_is_reported_without_the_password_or_a_file(store, monkeypatch):
    class Broken:
        def set_password(self, *args):
            raise RuntimeError(f"CredWrite failed for {args}")

    monkeypatch.setattr(session, "credential_vault", lambda: Broken())
    with pytest.raises(QalamError) as caught:
        QalamCredentials(store.directory).save("synthetic-user", PASSWORD)
    assert caught.value.code == "CREDENTIALS_UNAVAILABLE"
    assert PASSWORD not in str(caught.value.as_dict())
    assert caught.value.__suppress_context__
    assert not store.directory.exists() or not list(store.directory.iterdir())


def test_without_a_credential_store_remembering_is_refused_not_downgraded(store, monkeypatch):
    monkeypatch.setattr(session, "credential_vault", lambda: None)
    credentials = QalamCredentials(store.directory)
    assert credentials.read() is None
    credentials.forget()
    with pytest.raises(QalamError) as caught:
        credentials.save("synthetic-user", PASSWORD)
    assert caught.value.code == "AUTO_LOGIN_UNSUPPORTED"


def test_corrupt_vault_entry_is_reported(store):
    credentials = QalamCredentials(store.directory)
    credentials.save("synthetic-user", PASSWORD)
    session.credential_vault().set_password(credentials.service, credentials.account, "not json")
    with pytest.raises(QalamError) as caught:
        credentials.read()
    assert caught.value.code == "SESSION_INVALID"


class Untouchable:
    def __getattr__(self, name):
        raise AssertionError(f"the credential store was asked to {name}")


def test_store_is_never_opened_for_users_who_did_not_opt_in(store, fixtures, monkeypatch):
    # A locked keyring would prompt, or fail where there is no desktop, on every read.
    monkeypatch.setattr(session, "credential_vault", lambda: Untouchable())
    portal = Portal(fixtures)
    client = QalamClient(store, httpx.MockTransport(portal))
    client.login("synthetic-user", PASSWORD)
    assert client.status()["auto_login_enabled"] is False
    portal.expired = True
    with pytest.raises(QalamError) as caught:
        client.list_courses()
    assert caught.value.code == "AUTH_REQUIRED"
    client.logout()


def test_failed_removal_is_not_reported_as_removed(store, vault, monkeypatch):
    # The macOS backend raises the same error for "denied" as for "not found".
    credentials = QalamCredentials(store.directory)
    credentials.save("synthetic-user", PASSWORD)

    def denied(*_):
        raise PasswordDeleteError("denied")

    monkeypatch.setattr(vault, "delete_password", denied)
    with pytest.raises(QalamError) as caught:
        credentials.forget()
    assert caught.value.code == "CREDENTIALS_UNAVAILABLE"
    assert credentials.read()["password"] == PASSWORD


def old_file(store):
    """What versions before the credential store wrote for --remember-qalam."""
    path = store.directory / "qalam-credentials.json"
    value = {"version": 1, "username": "synthetic-user", "password": PASSWORD, "retry_after": 0}
    store.write_private(path.name, json.dumps(value))
    return path


def test_password_file_of_an_earlier_version_moves_into_the_store(store):
    path = old_file(store)
    credentials = QalamCredentials(store.directory)
    assert credentials.read()["password"] == PASSWORD
    assert not path.exists()
    assert credentials.read()["username"] == "synthetic-user"


def test_password_file_is_kept_when_it_cannot_be_moved_and_logout_removes_it(
    store, fixtures, monkeypatch
):
    path = old_file(store)
    monkeypatch.setattr(session, "credential_vault", lambda: None)
    client = QalamClient(store, httpx.MockTransport(Portal(fixtures)))
    assert client.status(check_online=False)["auto_login_enabled"] is False
    assert path.exists()
    client.logout()
    assert not path.exists()


def test_removal_is_an_error_while_the_store_is_missing_and_can_be_retried(
    store, fixtures, vault, monkeypatch
):
    client = QalamClient(store, httpx.MockTransport(Portal(fixtures)))
    client.login("synthetic-user", PASSWORD, remember=True)
    LoginSafe(store.directory).save("synthetic-user", PASSWORD)
    with monkeypatch.context() as gone:
        gone.setattr(session, "credential_vault", lambda: None)
        for remove in (client.logout, LoginSafe(store.directory).forget):
            with pytest.raises(QalamError) as caught:
                remove()
            assert caught.value.code == "CREDENTIALS_UNAVAILABLE"
        assert client.store.load() is None  # the session itself is gone either way
    client.logout()
    LoginSafe(store.directory).forget()
    assert vault.entries == {}
