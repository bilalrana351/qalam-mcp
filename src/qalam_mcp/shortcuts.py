"""Something to click for signing in and for the login safe, without a terminal window."""

import plistlib
import re
import shlex
import sys
from importlib.util import find_spec
from pathlib import Path

from platformdirs import user_data_path, user_desktop_path

from .errors import QalamError

SHORTCUTS = {"Sign in to NUST": "signin", "NUST login safe": "safe_window"}
ABOUT = "Personal NUST Qalam and LMS sign-in"


def command(module: str) -> list[str]:
    return [sys.executable, "-P", "-m", f"qalam_mcp.{module}"]


def windows(folder: Path | None = None) -> list[Path]:
    """Shortcuts on the Desktop."""
    from win32com.client import Dispatch

    shell = Dispatch("WScript.Shell")
    python = Path(sys.executable).with_name("pythonw.exe")
    paths = []
    for name, module in SHORTCUTS.items():
        path = Path(folder or shell.SpecialFolders("Desktop")) / f"{name}.lnk"
        link = shell.CreateShortcut(str(path))
        link.TargetPath = str(python)
        link.Arguments = " ".join(command(module)[1:])
        link.WorkingDirectory = str(python.parent)
        link.Description = ABOUT
        link.Save()
        paths.append(path)
    return paths


def macos(folder: Path | None = None) -> list[Path]:
    """Small apps on the Desktop. A .command file would open Terminal."""
    paths = []
    for name, module in SHORTCUTS.items():
        path = (folder or user_desktop_path()) / f"{name}.app"
        program = path / "Contents" / "MacOS" / "start"
        program.parent.mkdir(parents=True, exist_ok=True)
        program.write_text(f"#!/bin/sh\nexec {shlex.join(command(module))}\n", encoding="utf-8")
        program.chmod(0o755)
        info = {
            "CFBundleName": name,
            "CFBundleIdentifier": f"local.qalam-mcp.{module.replace('_', '-')}",
            "CFBundleExecutable": program.name,
            "CFBundlePackageType": "APPL",
            "CFBundleVersion": "1",
            "NSHighResolutionCapable": True,
        }
        (path / "Contents" / "Info.plist").write_bytes(plistlib.dumps(info))
        paths.append(path)
    return paths


def linux(folder: Path | None = None) -> list[Path]:
    """Entries in the applications menu. Desktops ask before running icons placed on them."""
    folder = folder or user_data_path("applications")
    folder.mkdir(parents=True, exist_ok=True)
    paths = []
    for name, module in SHORTCUTS.items():
        # Quoted as an argument first, then escaped again as a value in the file.
        quoted = " ".join(
            '"' + re.sub(r'(["`$\\])', r"\\\1", part).replace("%", "%%") + '"'
            for part in command(module)
        )
        path = folder / f"qalam-mcp-{module}.desktop"
        path.write_text(
            "[Desktop Entry]\nType=Application\n"
            f"Name={name}\nComment={ABOUT}\n"
            "Exec=" + quoted.replace("\\", "\\\\") + "\n"
            "Terminal=false\nCategories=Education;\n",
            encoding="utf-8",
        )
        paths.append(path)
    return paths


def create(folder: Path | None = None) -> list[Path]:
    if not find_spec("_tkinter"):
        raise QalamError(
            "UNSUPPORTED",
            "This Python has no Tk, which the login safe window needs. Install python3-tk, or "
            "let uv provide Python (uv python install 3.12), then try again.",
        )
    makers = {"win32": windows, "darwin": macos}
    return makers.get(sys.platform, linux)(folder)
