"""A small local window where the user types the NUST login once."""

import tkinter
from tkinter import ttk

from .errors import QalamError
from .login_safe import LoginSafe
from .session import STORE_NAME

TITLE = "NUST login safe"
ABOUT = (
    f"Your login is kept in {STORE_NAME} on this computer. It is used only when you ask your "
    "agent to sign you in or use the Sign in to NUST button. Your agent never sees it."
)


class SafeWindow:
    def __init__(self, root: tkinter.Tk, safe: LoginSafe):
        self.safe = safe
        root.title(TITLE)
        root.resizable(False, False)
        frame = ttk.Frame(root, padding=16)
        frame.grid()
        ttk.Label(frame, text=ABOUT, wraplength=360).grid(columnspan=2, pady=(0, 12), sticky="w")
        self.username = self._field(frame, 1, "NUST username")
        self.password = self._field(frame, 2, "Password", show="\u2022")
        self.lms_username = self._field(frame, 3, "LMS username, if different")
        buttons = ttk.Frame(frame)
        buttons.grid(row=4, columnspan=2, pady=12, sticky="e")
        ttk.Button(buttons, text="Delete saved login", command=self.delete).grid(row=0, column=0)
        ttk.Button(buttons, text="Save", command=self.save).grid(row=0, column=1, padx=(8, 0))
        self.status = ttk.Label(frame, wraplength=360)
        self.status.grid(row=5, columnspan=2, sticky="w")
        root.bind("<Return>", lambda _: self.save())
        self.username.focus_set()
        self._attempt(self._describe)

    def _field(self, frame, row: int, label: str, **options) -> ttk.Entry:
        ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", padx=(0, 12), pady=3)
        entry = ttk.Entry(frame, width=30, **options)
        entry.grid(row=row, column=1, pady=3)
        return entry

    def _attempt(self, action) -> None:
        try:
            message = action()
        except QalamError as exc:
            message = str(exc)
        self.status.config(text=message)

    def _describe(self) -> str:
        # Says whether a login is saved, never which.
        value = self.safe.read()
        if not value:
            return "No login is saved."
        if value["rejected"]:
            return "NUST did not accept the saved login. Type it again and press Save."
        return "A login is saved. Saving again replaces it."

    def save(self) -> None:
        self._attempt(self._save)

    def _save(self) -> str:
        username, password = self.username.get(), self.password.get()
        if not username.strip() or not password.strip():
            return "Type both your username and your password."
        self.safe.save(username, password, self.lms_username.get())
        for entry in (self.username, self.password, self.lms_username):
            entry.delete(0, "end")
        return "Saved. You can close this window and ask your agent to sign you in."

    def delete(self) -> None:
        self._attempt(self._delete)

    def _delete(self) -> str:
        self.safe.forget()
        return "Deleted. No login is saved now."


def main() -> None:
    root = tkinter.Tk()
    SafeWindow(root, LoginSafe())
    root.lift()
    root.mainloop()


if __name__ == "__main__":
    main()
