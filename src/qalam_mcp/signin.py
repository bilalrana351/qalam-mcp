"""Sign in by double-clicking a shortcut: a browser window on NUST's own pages, no console.

Run with pythonw, so there is no output stream; anything to say goes in a message box."""

import asyncio
import os
import sys
from pathlib import Path

from filelock import FileLock, Timeout

from . import auth
from .browser_auth import sign_in_window
from .client import QalamClient
from .errors import QalamError
from .lms.service import LmsService
from .session import LmsSessionStore, SessionStore

TITLE = "Sign in to NUST"
TIMEOUT_SECONDS = 600
NAMES = {"qalam": "Qalam", "lms": "LMS"}
REASONS = {
    "LOGIN_CANCELLED": "the window was closed first.",
    "LOGIN_TIMEOUT": "it took too long.",
    "NETWORK_ERROR": "the site could not be reached. Check your internet connection.",
    "PORTAL_BLOCKED": "the site blocked this computer. Try another network.",
    "BROWSER_UNAVAILABLE": "no browser window could be opened.",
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
        reason = REASONS.get(result.get("error"), "something unexpected went wrong.")
        lines.append(f"{NAMES[name]}: not signed in, because {reason}")
    if not failed:
        return None
    return "\n".join([*lines, "", "Double-click the shortcut to try again."])


def sign_in() -> str | None:
    store = SessionStore()
    store.prepare()
    try:
        with FileLock(str(store.directory / "sign-in.lock"), timeout=0):
            service = LmsService(LmsSessionStore(store.directory))
            state = auth.status(QalamClient(store), service)
            systems = [n for n in auth.SYSTEMS if not state[n].get("authenticated")]
            if not systems:
                return "You are already signed in to Qalam and the LMS."
            results = asyncio.run(sign_in_window(store, service, systems, TIMEOUT_SECONDS))
            return describe(systems, results)
    except Timeout:
        return "A sign-in window is already open."


def main() -> None:
    try:
        message = sign_in()
    except QalamError as exc:
        message = "Not signed in, because " + REASONS.get(exc.code, "something went wrong.")
    except Exception as exc:
        # Only the kind of error: its text could quote a session.
        message = f"Not signed in. The sign-in stopped unexpectedly ({type(exc).__name__})."
    if message:
        show(message)


def create_shortcut(folder: Path | None = None) -> Path:
    if os.name != "nt":
        raise QalamError("UNSUPPORTED", "The sign-in shortcut is available on Windows only.")
    from win32com.client import Dispatch

    shell = Dispatch("WScript.Shell")
    path = Path(folder or shell.SpecialFolders("Desktop")) / f"{TITLE}.lnk"
    link = shell.CreateShortcut(str(path))
    python = Path(sys.executable).with_name("pythonw.exe")
    link.TargetPath = str(python)
    link.Arguments = "-P -m qalam_mcp.signin"
    link.WorkingDirectory = str(python.parent)
    link.Description = "Opens a browser window to sign in to Qalam and the NUST LMS"
    link.Save()
    return path


if __name__ == "__main__":
    main()
