"""The login safe: typed once by the user, used only on request, never shown to an agent."""

import json
import os
import sys

import httpx
import pytest
from mcp.shared.memory import create_connected_server_and_client_session
from test_reauthentication import Portal

from qalam_mcp import session, signin
from qalam_mcp.client import QalamClient
from qalam_mcp.errors import QalamError
from qalam_mcp.login_safe import LoginSafe
from qalam_mcp.server import create_server

USER, PASSWORD = "synthetic-user", "synthetic-password"


@pytest.fixture
def safe(store):
    entry = LoginSafe(store.directory)
    entry.save(USER, PASSWORD)
    return entry


@pytest.fixture
def portal(fixtures):
    return Portal(fixtures)


@pytest.fixture
def client(store, portal):
    return QalamClient(store, httpx.MockTransport(portal))


@pytest.fixture
def service(lms, store):
    from qalam_mcp.lms.service import LmsService
    from qalam_mcp.session import LmsSessionStore

    return LmsService(LmsSessionStore(store.directory), httpx.MockTransport(lms.handler))


@pytest.fixture
def window(monkeypatch):
    """Replaces the browser window; records what it was asked to do."""
    calls, outcome = [], {}

    async def fake(store, service, systems, timeout, login=None):
        calls.append((systems, login))
        return {name: outcome.get(name, {"ok": True}) for name in systems}

    monkeypatch.setattr(signin, "sign_in_window", fake)
    fake.calls, fake.outcome = calls, outcome
    return fake


def test_signs_into_both_and_returns_no_login(client, service, portal, safe, window):
    result = signin.sign_in_with_safe(client, service)
    assert result == {
        "ok": True,
        "qalam": {"ok": True, "signed_in": True},
        "lms": {"ok": True, "signed_in": True},
    }
    assert portal.posts == 1
    assert window.calls == [(["lms"], (USER, PASSWORD))]


def test_only_signs_in_where_it_is_needed(client, service, portal, safe, window):
    client.login(USER, PASSWORD)
    result = signin.sign_in_with_safe(client, service)
    assert "qalam" not in result and portal.posts == 1
    assert window.calls[0][0] == ["lms"]


def test_a_different_lms_username_is_used_for_the_lms(client, service, safe, window):
    safe.save(USER, PASSWORD, "other-user")
    signin.sign_in_with_safe(client, service)
    assert window.calls[0][1] == ("other-user", PASSWORD)


def test_rejected_qalam_password_stops_everything_until_saved_again(
    client, service, portal, safe, window
):
    portal.bad_password = True
    result = signin.sign_in_with_safe(client, service)
    assert result["qalam"]["error"] == "LOGIN_FAILED" and result["lms"]["error"] == "NOT_TRIED"
    assert PASSWORD not in json.dumps(result) and USER not in json.dumps(result)
    for _ in range(2):
        with pytest.raises(QalamError) as caught:
            signin.sign_in_with_safe(client, service)
        assert caught.value.code == "SAFE_LOGIN_REJECTED"
    assert portal.posts == 1 and window.calls == []
    portal.bad_password = False
    safe.save(USER, PASSWORD)
    assert signin.sign_in_with_safe(client, service)["ok"]


def test_rejected_lms_password_locks_the_safe_too(client, service, safe, window):
    window.outcome["lms"] = {"ok": False, "error": "LOGIN_FAILED"}
    assert signin.sign_in_with_safe(client, service)["lms"]["error"] == "LOGIN_FAILED"
    assert safe.read()["rejected"] is True


def test_qalam_browser_check_is_left_to_the_user(client, service, portal, safe, window):
    portal.login_error = httpx.Response(403, text="<title>Just a moment...</title>")
    signin.sign_in_with_safe(client, service)
    assert portal.posts == 0
    assert window.calls[0][0] == ["qalam", "lms"]
    assert safe.read()["rejected"] is False


def test_empty_safe_points_to_the_window(client, service, window):
    with pytest.raises(QalamError) as caught:
        signin.sign_in_with_safe(client, service)
    assert caught.value.code == "SAFE_EMPTY" and "NUST login safe" in str(caught.value)


def test_safe_never_touches_the_disk_and_can_be_emptied(safe, store):
    store.prepare()
    assert [p for p in store.directory.rglob("*") if PASSWORD.encode() in p.read_bytes()] == []
    safe.forget()
    assert safe.read() is None


def test_safe_and_qalam_auto_renewal_are_separate_entries(safe, store):
    session.QalamCredentials(store.directory).save("someone", "else")
    session.QalamCredentials(store.directory).forget()
    assert safe.read()["username"] == USER


@pytest.mark.skipif(session.credential_vault() is None, reason="no credential store")
@pytest.mark.real_vault
def test_real_store_round_trip(tmp_path):
    entry = LoginSafe(tmp_path)
    try:
        entry.save(USER, PASSWORD)
        entry.mark_rejected()
        assert LoginSafe(tmp_path).read()["rejected"] is True
    finally:
        entry.forget()
    assert entry.read() is None


async def test_sign_in_tool_reports_plainly_and_hides_the_login(
    client, service, portal, safe, window
):
    server = create_server(client, lms=service)
    async with create_connected_server_and_client_session(server) as mcp:
        tool = {t.name: t for t in (await mcp.list_tools()).tools}["nust_sign_in"]
        assert tool.inputSchema["properties"] == {}
        assert tool.annotations.readOnlyHint is False
        good = await mcp.call_tool("nust_sign_in", {})
        assert not good.isError and good.structuredContent["ok"]
        safe.forget()
        client.logout()
        bad = await mcp.call_tool("nust_sign_in", {})
        assert bad.isError and "SAFE_EMPTY" in bad.content[0].text
        assert PASSWORD not in str(good) + str(bad) and USER not in str(good) + str(bad)


@pytest.fixture(scope="module")
def tk_root():
    # One per module: creating several in a process sometimes fails on Windows.
    tkinter = pytest.importorskip("tkinter")
    if sys.platform == "linux" and not os.environ.get("DISPLAY"):
        pytest.skip("no display")
    root = tkinter.Tk()
    root.withdraw()
    yield root
    root.destroy()


@pytest.fixture
def form(tk_root, store):
    from tkinter import Toplevel

    from qalam_mcp.safe_window import SafeWindow

    window = Toplevel(tk_root)
    window.withdraw()
    yield SafeWindow(window, LoginSafe(store.directory))
    window.destroy()


def test_window_hides_the_password_saves_and_clears_it(form, store):
    assert form.password.cget("show") not in ("", None)
    form.username.insert(0, f" {USER} ")
    form.password.insert(0, PASSWORD)
    form.save()
    saved = LoginSafe(store.directory).read()
    assert (saved["username"], saved["lms_username"], saved["password"]) == (USER, USER, PASSWORD)
    assert form.password.get() == "" and "Saved" in form.status.cget("text")


def test_window_deletes_and_refuses_an_incomplete_login(form, safe, store):
    form.username.insert(0, USER)
    form.save()
    assert "password" in form.status.cget("text").lower()
    assert safe.read()["password"] == PASSWORD  # the earlier login is untouched
    form.delete()
    assert LoginSafe(store.directory).read() is None
    assert "Deleted" in form.status.cget("text")


def test_window_never_shows_what_is_saved(safe, form):
    shown = [form.username.get(), form.password.get(), form.status.cget("text")]
    assert USER not in " ".join(shown) and PASSWORD not in " ".join(shown)
