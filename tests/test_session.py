import json
import os
from pathlib import Path

import pytest

from qalam_mcp import session
from qalam_mcp.errors import QalamError
from qalam_mcp.session import LmsSessionStore, SessionStore


def test_lms_session_schema_permissions_and_no_extra_fields(tmp_path):
    store = LmsSessionStore(tmp_path / "private")
    store.save(
        {
            "token": "synthetic-token",
            "user_id": 7,
            "full_name": "Fixture Student",
            "username": "fixture-user",
            "authenticated_at": "2026-01-01T00:00:00Z",
            "password": "must-not-be-stored",
        }
    )
    path = store.directory / "lms-session.json"
    if os.name == "posix":
        assert (store.directory.stat().st_mode & 0o777) == 0o700
        assert (path.stat().st_mode & 0o777) == 0o600
    saved = json.loads(path.read_text())
    assert set(saved) == {
        "version",
        "token",
        "user_id",
        "full_name",
        "username",
        "authenticated_at",
    }
    assert "must-not-be-stored" not in path.read_text()
    assert store.load()["token"] == "synthetic-token"
    store.clear()
    assert store.load() is None


def test_lms_and_qalam_sessions_lock_independently(tmp_path):
    qalam, lms = SessionStore(tmp_path), LmsSessionStore(tmp_path)
    with qalam.locked():
        lms.save({"token": "t", "user_id": 1})
        assert lms.load()["user_id"] == 1
    assert qalam.load() is None


def test_corrupt_lms_session_is_reported(tmp_path):
    store = LmsSessionStore(tmp_path)
    store.prepare()
    (tmp_path / "lms-session.json").write_text('{"version": 1, "token": 5}')
    with pytest.raises(QalamError) as caught:
        store.load()
    assert caught.value.code == "SESSION_INVALID"


@pytest.mark.skipif(os.name != "nt", reason="Windows only")
def test_windows_state_lives_outside_appdata(monkeypatch):
    # Packaged apps get a private copy of AppData, so a terminal login would not be shared.
    monkeypatch.delenv("QALAM_STATE_DIR", raising=False)
    assert session.state_directory() == Path.home() / ".qalam-mcp"


@pytest.mark.skipif(os.name != "nt", reason="Windows only")
def test_windows_state_of_an_earlier_version_is_moved_not_left_behind(tmp_path, monkeypatch):
    old, new = tmp_path / "AppData" / "qalam-mcp", tmp_path / ".qalam-mcp"
    monkeypatch.delenv("QALAM_STATE_DIR", raising=False)
    monkeypatch.setattr(session, "user_data_path", lambda _: old)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    names = ["session.json", "lms-session.json", "access-token", "qalam-credentials.json"]
    old.mkdir(parents=True)
    for name in names:
        (old / name).write_text("old")
    new.mkdir()
    (new / "session.json").write_text("newer")
    assert session.state_directory() == new
    assert [p.name for p in old.iterdir()] == []
    assert (new / "session.json").read_text() == "newer"
    assert [(new / name).read_text() for name in names[1:]] == ["old"] * 3

    # Moved once only: a copy that shows up later must not undo a logout.
    (new / "session.json").unlink()
    (old / "session.json").write_text("old")
    session.state_directory()
    assert not (old / "session.json").exists() and not (new / "session.json").exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows only")
def test_old_windows_state_found_after_the_first_start_is_not_used(tmp_path, monkeypatch):
    # A packaged app has its own copy of AppData, which the first start did not see.
    old = tmp_path / "AppData"
    monkeypatch.delenv("QALAM_STATE_DIR", raising=False)
    monkeypatch.setattr(session, "user_data_path", lambda _: old)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    new = session.state_directory()
    old.mkdir()
    (old / "session.json").write_text("old")
    session.state_directory()
    assert not (old / "session.json").exists() and not (new / "session.json").exists()
