"""The NUST login a user saved for signing in on request."""

from .session import VaultEntry


class LoginSafe(VaultEntry):
    """Used only when the user asks to sign in, unlike QalamCredentials' automatic renewal.

    A rejected login stays unusable until it is saved again, so repeated requests cannot lock
    the user's NUST account.
    """

    prefix = "nust-login-safe"
    account = "nust-login"
    label = "the NUST login safe"

    def valid(self, value: dict) -> bool:
        return (
            super().valid(value)
            and isinstance(value.get("lms_username"), str)
            and isinstance(value.get("rejected"), bool)
        )

    def save(self, username: str, password: str, lms_username: str = "") -> None:
        username = username.strip()
        self.store(
            username=username,
            lms_username=lms_username.strip() or username,
            password=password,
            rejected=False,
        )

    def mark_rejected(self) -> None:
        value = self.read()
        if value:
            self.store(**{**value, "rejected": True})
