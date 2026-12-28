"""Sign in by double-clicking a shortcut, or from the login safe when the user asks an agent to.

The shortcut runs with pythonw, so there is no output stream; anything to say goes in a message
box."""

import asyncio
import os
import sys
from contextlib import contextmanager
from pathlib import Path

from filelock import FileLock, Timeout

from . import auth
from .browser_auth import sign_in_window
from .client import QalamClient
from .errors import QalamError
from .lms.service import LmsService
from .login_safe import LoginSafe
from .session import LmsSessionStore, SessionStore

TITLE = "Sign in to NUST"
SHORTCUTS = {TITLE: "signin", "NUST login safe": "safe_window"}
TIMEOUT_SECONDS = 600
AGENT_TIMEOUT_SECONDS = 300
NAMES = {"qalam": "Qalam", "lms": "LMS"}
REASONS = {
    "LOGIN_CANCELLED": "the window was closed first.",
    "LOGIN_TIMEOUT": "it took too long.",
    "NETWORK_ERROR": "the site could not be reached. Check your internet connection.",
    "PORTAL_BLOCKED": "the site blocked this computer. Try another network.",
    "BROWSER_UNAVAILABLE": "no browser window could be opened.",
    "LOGIN_FAILED": "NUST did not accept the saved login. Save it again in NUST login safe.",
    "NOT_TRIED": "it uses the same login, so it was not tried.",
    "SESSION_BUSY": "another program is using the saved sign-in. Wait a minute.",
}


def show(message: str) -> None:
    if os.name == "nt":
        import ctypes

        foreground = 0x10000
        ctypes.windll.user32.MessageBoxW(None, message, TITLE, foreground)
    else:
        print(message)


def describe(systems: list[str], results: dict[str, dict]) -> str | None:
    """Nothing when everything worked, otherwise one plain line per system."""
    lines, failed = [], False
    for name in systems:
        result = results.get(name) or {"error": "LOGIN_CANCELLED"}
        if result.get("ok"):
            lines.append(f"{NAMES[name]}: signed in.")
            continue
        failed = True
        lines.append(f"{NAMES[name]}: not signed in, because {reason(result)}")
    if not failed:
        return None
    return "\n".join([*lines, "", "Double-click the shortcut to try again."])


@contextmanager
def only_one(store: SessionStore):
    store.prepare()
    try:
        with FileLock(str(store.directory / "sign-in.lock"), timeout=0):
            yield
    except Timeout:
        raise QalamError("SIGN_IN_OPEN", "A sign-in window is already open.") from None


def needed(client: QalamClient, service: LmsService) -> list[str]:
    state = auth.status(client, service)
    return [n for n in auth.SYSTEMS if not state[n].get("authenticated")]


def use_safe(
    client: QalamClient, service: LmsService, systems: list[str], login: dict, timeout: int
) -> dict[str, dict]:
    """Signs into each system with the saved login, once. One rejection stops the rest and
    locks the safe until the user saves the login again."""
    results, in_window = {}, []
    rejected = {"ok": False, "error": "NOT_TRIED"}
    for name in systems:
        if name != "qalam":
            in_window.append(name)
            continue
        try:
            results[name] = client.login(login["username"], login["password"])
        except QalamError as exc:
            if exc.code == "BROWSER_LOGIN_REQUIRED":
                in_window.append(name)  # a check for the user, in the open window
                continue
            results[name] = exc.as_dict()
            if exc.code == "LOGIN_FAILED":
                LoginSafe(client.store.directory).mark_rejected()
                return {**{n: rejected for n in systems}, **results}
    if in_window:
        window = sign_in_window(
            client.store, service, in_window, timeout, (login["lms_username"], login["password"])
        )
        results.update(asyncio.run(window))
        if any(r.get("error") == "LOGIN_FAILED" for r in results.values()):
            LoginSafe(client.store.directory).mark_rejected()
    return results


def reason(result: dict) -> str:
    return REASONS.get(result.get("error"), "something unexpected went wrong.")


def sign_in_with_safe(client: QalamClient, service: LmsService) -> dict:
    """For an agent acting on the user's request. Returns outcomes only, never the login."""
    login = LoginSafe(client.store.directory).read()
    if not login:
        raise QalamError(
            "SAFE_EMPTY",
            "No NUST login is saved. Ask the user to open 'NUST login safe' on the Desktop and "
            "save it there. Never ask for the password in chat.",
        )
    if login["rejected"]:
        raise QalamError(
            "SAFE_LOGIN_REJECTED",
            "NUST did not accept the saved login, so it will not be tried again. Ask the user "
            "to save it again in 'NUST login safe' on the Desktop.",
        )
    with only_one(client.store):
        systems = needed(client, service)
        results = use_safe(client, service, systems, login, AGENT_TIMEOUT_SECONDS)
    report = {}
    for name in systems:
        result = results.get(name) or {"error": "LOGIN_CANCELLED"}
        report[name] = (
            {"ok": True, "signed_in": True}
            if result.get("ok")
            else {
                "ok": False,
                "error": result.get("error"),
                "message": f"Not signed in: {reason(result)}",
            }
        )
    if not report:
        return {"ok": True, "message": "Already signed in to Qalam and the LMS."}
    return {"ok": all(r["ok"] for r in report.values()), **report}


def sign_in() -> str | None:
    store = SessionStore()
    service = LmsService(LmsSessionStore(store.directory))
    client = QalamClient(store)
    with only_one(store):
        systems = needed(client, service)
        if not systems:
            return "You are already signed in to Qalam and the LMS."
        login = LoginSafe(store.directory).read()
        if login and not login["rejected"]:
            results = use_safe(client, service, systems, login, TIMEOUT_SECONDS)
        else:
            results = asyncio.run(sign_in_window(store, service, systems, TIMEOUT_SECONDS))
        return describe(systems, results)


def main() -> None:
    try:
        message = sign_in()
    except QalamError as exc:
        message = (
            str(exc)
            if exc.code == "SIGN_IN_OPEN"
            else "Not signed in, because " + reason({"error": exc.code})
        )
    except Exception as exc:
        # Only the kind of error: its text could quote a session.
        message = f"Not signed in. The sign-in stopped unexpectedly ({type(exc).__name__})."
    if message:
        show(message)


def create_shortcuts(folder: Path | None = None) -> list[Path]:
    if os.name != "nt":
        raise QalamError("UNSUPPORTED", "The sign-in shortcuts are available on Windows only.")
    from win32com.client import Dispatch

    shell = Dispatch("WScript.Shell")
    python = Path(sys.executable).with_name("pythonw.exe")
    paths = []
    for name, module in SHORTCUTS.items():
        path = Path(folder or shell.SpecialFolders("Desktop")) / f"{name}.lnk"
        link = shell.CreateShortcut(str(path))
        link.TargetPath = str(python)
        link.Arguments = f"-P -m qalam_mcp.{module}"
        link.WorkingDirectory = str(python.parent)
        link.Description = "Personal NUST Qalam and LMS sign-in"
        link.Save()
        paths.append(path)
    return paths


if __name__ == "__main__":
    main()
