"""The remembered Qalam password lives in Windows Credential Manager and never in a file."""

import os

import httpx
import pytest
from test_reauthentication import Portal

from qalam_mcp import session
from qalam_mcp.client import QalamClient
from qalam_mcp.errors import QalamError
from qalam_mcp.session import QalamCredentials, SessionStore

PASSWORD = "synthetic-password"
windows_only = pytest.mark.skipif(os.name != "nt", reason="Windows Credential Manager")


def assert_not_on_disk(directory):
    files = [p for p in directory.rglob("*") if p.is_file()]
    assert files, "expected the session file to exist"
    for path in files:
        content = path.read_bytes()
        assert PASSWORD.encode() not in content, path.name
        assert PASSWORD.encode("utf-16-le") not in content, path.name
    assert not (directory / "qalam-credentials.json").exists()


@windows_only
@pytest.mark.real_vault
def test_real_credential_manager_holds_the_password_and_no_file_does(tmp_path, fixtures):
    from keyring.backends.Windows import WinVaultKeyring

    store = SessionStore(tmp_path / "private")
    portal = Portal(fixtures)
    client = QalamClient(store, httpx.MockTransport(portal))
    try:
        result = client.login("synthetic-user", PASSWORD, remember=True)
        assert result["auto_login_enabled"]
        assert_not_on_disk(store.directory)
        assert isinstance(session.credential_vault(), WinVaultKeyring)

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


def test_without_credential_manager_remembering_is_refused_not_downgraded(store, monkeypatch):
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
