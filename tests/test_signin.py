"""The double-click sign-in: no console, only NUST's pages and plain messages."""

import os
import sys
from pathlib import Path

import pytest
from filelock import FileLock

from qalam_mcp import signin
from qalam_mcp.errors import QalamError


@pytest.fixture
def button(monkeypatch, tmp_path):
    """Runs the button with the given sign-in state; returns (systems asked for, messages)."""
    monkeypatch.setenv("QALAM_STATE_DIR", str(tmp_path))

    def press(signed_in=(), outcome=None):
        asked, messages = [], []
        state = {n: {"ok": True, "authenticated": n in signed_in} for n in ("qalam", "lms")}
        monkeypatch.setattr(signin.auth, "status", lambda *_: {"ok": True, **state})

        async def window(store, service, systems, timeout, login=None):
            asked.extend(systems)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome or {name: {"ok": True} for name in systems}

        monkeypatch.setattr(signin, "sign_in_window", window)
        monkeypatch.setattr(signin, "show", messages.append)
        signin.main()
        return asked, messages

    return press


def test_both_working_closes_without_a_message(button):
    assert button() == (["qalam", "lms"], [])


def test_only_what_needs_signing_in_is_opened(button):
    # Leaves a remembered Qalam login alone when only the hourly LMS session has ended.
    assert button(signed_in=["qalam"]) == (["lms"], [])


def test_already_signed_in_says_so_instead_of_doing_nothing(button):
    asked, messages = button(signed_in=["qalam", "lms"])
    assert asked == [] and "already signed in" in messages[0]


def test_failure_is_a_plain_message_naming_what_failed(button):
    _, (message,) = button(
        outcome={"qalam": {"ok": True}, "lms": QalamError("LOGIN_TIMEOUT", "raw text").as_dict()}
    )
    assert "Qalam: signed in" in message
    assert "LMS: not signed in" in message and "too long" in message
    assert "LOGIN_TIMEOUT" not in message and "raw text" not in message


def test_closing_the_window_reports_both(button):
    _, (message,) = button(outcome={"qalam": QalamError("LOGIN_CANCELLED", "x").as_dict()})
    assert message.count("not signed in") == 2


def test_unexpected_errors_do_not_show_their_details(button):
    _, (message,) = button(outcome=RuntimeError("cookie=secret-value"))
    assert "secret-value" not in message and "RuntimeError" in message


def test_a_second_click_does_not_open_a_second_window(button, tmp_path):
    with FileLock(str(tmp_path / "sign-in.lock")):
        asked, messages = button()
    assert asked == [] and "already open" in messages[0]


@pytest.mark.skipif(os.name != "nt", reason="Windows shortcut")
def test_shortcuts_start_without_a_console(tmp_path):
    from win32com.client import Dispatch

    expected = {"Sign in to NUST": "signin", "NUST login safe": "safe_window"}
    assert signin.create_shortcuts(tmp_path) == [tmp_path / f"{n}.lnk" for n in expected]
    for name, module in expected.items():
        link = Dispatch("WScript.Shell").CreateShortcut(str(tmp_path / f"{name}.lnk"))
        assert Path(link.TargetPath) == Path(sys.executable).with_name("pythonw.exe")
        assert link.Arguments == f"-P -m qalam_mcp.{module}"
