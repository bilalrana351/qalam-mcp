"""Something to click on every system, with no terminal window."""

import os
import plistlib
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

import pytest

from qalam_mcp import shortcuts
from qalam_mcp.errors import QalamError

EXPECTED = {"Sign in to NUST": "signin", "NUST login safe": "safe_window"}
# Characters that a shell or a desktop entry would otherwise act on.
AWKWARD = '/opt/a b/$HOME `x` 100% "q" it\'s/bin/python'


@pytest.mark.skipif(sys.platform != "win32", reason="Windows shortcut")
def test_windows_shortcuts_start_without_a_console(tmp_path):
    from win32com.client import Dispatch

    assert shortcuts.create(tmp_path) == [tmp_path / f"{n}.lnk" for n in EXPECTED]
    for name, module in EXPECTED.items():
        link = Dispatch("WScript.Shell").CreateShortcut(str(tmp_path / f"{name}.lnk"))
        assert Path(link.TargetPath) == Path(sys.executable).with_name("pythonw.exe")
        assert link.Arguments == f"-P -m qalam_mcp.{module}"


def test_macos_apps_start_python_without_a_terminal(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "executable", AWKWARD)
    for _ in range(2):  # running it again replaces them
        paths = shortcuts.macos(tmp_path)
    assert paths == [tmp_path / f"{n}.app" for n in EXPECTED]
    for path, (name, module) in zip(paths, EXPECTED.items(), strict=True):
        info = plistlib.loads((path / "Contents" / "Info.plist").read_bytes())
        assert info["CFBundleName"] == name and info["CFBundlePackageType"] == "APPL"
        program = path / "Contents" / "MacOS" / info["CFBundleExecutable"]
        shebang, command = program.read_text(encoding="utf-8").splitlines()
        assert shebang == "#!/bin/sh"
        assert shlex.split(command) == ["exec", AWKWARD, "-P", "-m", f"qalam_mcp.{module}"]
        if os.name == "posix":
            assert os.access(program, os.X_OK)


def desktop_exec(line):
    """Undoes the two layers of escaping that the desktop entry specification asks for."""
    value = line.removeprefix("Exec=").replace("\\\\", "\\")
    parts = re.findall(r'"((?:[^"\\]|\\.)*)"', value)
    return [re.sub(r"\\(.)", r"\1", part).replace("%%", "%") for part in parts]


def test_linux_menu_entries_start_python_without_a_terminal(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "executable", AWKWARD)
    paths = shortcuts.linux(tmp_path)
    assert [p.name for p in paths] == [
        "qalam-mcp-signin.desktop",
        "qalam-mcp-safe_window.desktop",
    ]
    for path, (name, module) in zip(paths, EXPECTED.items(), strict=True):
        lines = path.read_text(encoding="utf-8").splitlines()
        assert lines[0] == "[Desktop Entry]"
        assert f"Name={name}" in lines and "Terminal=false" in lines
        (command,) = [line for line in lines if line.startswith("Exec=")]
        assert desktop_exec(command) == [AWKWARD, "-P", "-m", f"qalam_mcp.{module}"]


def test_a_python_without_tk_is_reported_when_creating_not_when_clicking(tmp_path, monkeypatch):
    monkeypatch.setattr(shortcuts, "find_spec", lambda name: None)
    with pytest.raises(QalamError) as caught:
        shortcuts.create(tmp_path)
    assert caught.value.code == "UNSUPPORTED" and "python3-tk" in str(caught.value)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.skipif(
    sys.platform == "win32" or not os.environ.get("CI"), reason="opens a real window; CI only"
)
def test_clicking_the_safe_really_opens_it(tmp_path):
    safe = shortcuts.create(tmp_path)[1]
    opener = ["open"] if sys.platform == "darwin" else ["gio", "launch"]
    subprocess.run([*opener, str(safe)], check=True, timeout=30)
    running = ["pgrep", "-f", "qalam_mcp.safe_window"]
    try:
        deadline = time.monotonic() + 20
        while subprocess.run(running, capture_output=True).returncode:
            assert time.monotonic() < deadline, "the window did not start"
            time.sleep(0.5)
        time.sleep(3)  # an import or display error would end it by now
        assert subprocess.run(running, capture_output=True).returncode == 0
    finally:
        subprocess.run(["pkill", "-f", "qalam_mcp.safe_window"])
