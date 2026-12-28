"""Interactive browser authentication; no password is written to disk."""

import asyncio
import time
from collections.abc import Callable
from contextlib import asynccontextmanager

from playwright.async_api import Error as BrowserError
from playwright.async_api import async_playwright
from playwright.sync_api import Error as SyncBrowserError
from playwright.sync_api import sync_playwright

from . import parsers
from .client import now
from .errors import QalamError
from .lms.moodle import base_url
from .lms.service import LmsService
from .session import HOST, ORIGIN, QalamCredentials, SessionStore

POLL_SECONDS = 1
GUEST_USER_ID = 1
SIGN_ON_ORIGIN = "https://ams.nust.edu.pk"
# Runs in one step inside the page, so the address checked is the address filled. Only the two
# named fields are set, and the page's own button submits them.
SIGN_ON = """({origin, username, password}) => {
  if (location.origin !== origin) return "absent";
  if (window.nustSubmitted) return "pending";
  const secret = document.querySelector('form input[type="password"][name="password"]');
  const name = secret && secret.form.elements.namedItem("username");
  const button = secret && secret.form.querySelector('button[type="submit"]');
  if (!name || !button) return "absent";
  const target = new URL(secret.form.getAttribute("action") || "", location.href);
  if (target.origin !== origin) return "absent";
  if (password === null) return "form";
  name.value = username;
  secret.value = password;
  window.nustSubmitted = true;
  setTimeout(() => secret.form.requestSubmit(button), 50);  // after this answer is delivered
  return "submitted";
}"""
LMS_IDENTITY = "() => window.M && M.cfg ? {sesskey: M.cfg.sesskey, userId: M.cfg.userId} : null"


def browser_read(cdp_url: str, path: str) -> tuple[str, list[dict], str]:
    """Use an already signed-in Chromium browser when Cloudflare binds verification to it.

    Called on an MCP worker thread. Only a new temporary tab is operated; existing tabs
    and the user's running browser are left open.
    """
    from .client import validate_url

    validate_url(ORIGIN + path)
    try:
        with sync_playwright() as p:
            browser = p.chromium.connect_over_cdp(cdp_url, timeout=10000)
            if not browser.contexts:
                raise QalamError("AUTH_REQUIRED", "Sign into Qalam in the attached browser first.")
            context = browser.contexts[0]
            page = context.new_page()
            redirect_error = []

            def route_navigation(route):
                if route.request.is_navigation_request() and route.request.frame == page.main_frame:
                    try:
                        validate_url(route.request.url)
                    except QalamError as exc:
                        redirect_error.append(exc)
                        route.abort()
                        return
                route.continue_()

            page.route("**/*", route_navigation)
            try:
                response = page.goto(ORIGIN + path, wait_until="domcontentloaded", timeout=30000)
                html = page.content()
                if parsers.page_state(html) == "blocked":
                    raise QalamError(
                        "PORTAL_BLOCKED",
                        "Cloudflare blocked Qalam in the browser. Try your own network or "
                        "contact Qalam support. Repeated password logins will not fix this.",
                    )
                if parsers.page_state(html) == "challenge":
                    raise QalamError(
                        "BROWSER_LOGIN_REQUIRED",
                        "Complete verification using qalam-mcp login --browser --cdp-url "
                        "with the same endpoint as QALAM_CDP_URL, then retry.",
                    )
                if parsers.page_state(html) == "login" or "/web/login" in page.url:
                    raise QalamError(
                        "AUTH_REQUIRED", "Sign in again in the attached Qalam browser."
                    )
                if not response or response.status >= 400:
                    raise QalamError(
                        "PORTAL_ERROR", "Qalam could not load this page in the browser."
                    )
                if not parsers.is_student_page(html):
                    raise QalamError("PORTAL_CHANGED", "Could not verify the student page.")
                cookies = context.cookies(ORIGIN)
                for cookie in cookies:
                    if cookie.get("expires", -1) < 0:
                        cookie["expires"] = None
                return html, cookies, page.evaluate("navigator.userAgent")
            except SyncBrowserError:
                if redirect_error:
                    raise redirect_error[0] from None
                raise
            finally:
                page.close()
    except SyncBrowserError as exc:
        raise QalamError(
            "BROWSER_UNAVAILABLE",
            "Cannot reach the Chromium debug endpoint in QALAM_CDP_URL. Keep your browser "
            "running, or remove QALAM_CDP_URL to use the saved session over HTTPS.",
        ) from exc


async def launch_visible(playwright):
    """An installed Edge or Chrome, or else Playwright's own Chromium."""
    for channel in ("msedge", "chrome"):
        try:
            return await playwright.chromium.launch(headless=False, channel=channel)
        except BrowserError:
            continue
    return await playwright.chromium.launch(headless=False)


@asynccontextmanager
async def visible_window(cdp_url: str | None = None):
    """Yields (context, page). An attached browser is left running, a launched one is closed."""
    try:
        async with async_playwright() as p:
            if cdp_url:
                browser = await p.chromium.connect_over_cdp(cdp_url)
                context = browser.contexts[0] if browser.contexts else await browser.new_context()
            else:
                browser = await launch_visible(p)
                context = await browser.new_context()
            page = await context.new_page()
            try:
                yield context, page
            finally:
                if cdp_url:
                    await page.close()
                else:
                    await browser.close()
    except BrowserError as exc:
        raise QalamError(
            "BROWSER_UNAVAILABLE",
            "Could not start or use a browser. Install Chrome or Edge, or run "
            "`uv run playwright install chromium`, and sign in on a machine with a desktop. "
            "Alternatively pass --cdp-url for a browser you already launched.",
        ) from exc


async def open_page(page, url: str) -> None:
    try:
        await page.goto(url, wait_until="domcontentloaded")
    except BrowserError as exc:
        if page.is_closed():
            raise cancelled() from exc
        raise QalamError("NETWORK_ERROR", "Could not open the sign-in page.") from exc


def cancelled() -> QalamError:
    return QalamError("LOGIN_CANCELLED", "Browser login was closed before completion.")


async def until_signed_in(context, look: Callable, timeout: int) -> dict:
    """Asks `look` about every open tab until one answers."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        # Single sign-on may continue in another tab.
        pages = [tab for tab in context.pages if not tab.is_closed()]
        if not pages:
            raise cancelled()
        for tab in pages:
            try:
                result = await look(tab)
            except BrowserError:
                continue  # navigating or closing; look again
            if result:
                return result
        await asyncio.sleep(POLL_SECONDS)
    raise QalamError("LOGIN_TIMEOUT", "Browser sign-in timed out. Try again.")


async def qalam_sign_in(context, page, store: SessionStore, timeout: int) -> dict:
    """The user signs in on Qalam's own page. Its content is never read, only its title, which
    is where a Cloudflare block shows."""

    async def look(tab):
        if not tab.url.startswith(ORIGIN + "/student/"):
            title = (await tab.title()).lower()
            if "cloudflare" in title and "attention required" in title:
                raise QalamError(
                    "PORTAL_BLOCKED",
                    "Cloudflare blocked Qalam in the browser. Try your own network "
                    "or contact Qalam support; credentials have not been checked.",
                )
            return None
        html = await tab.content()
        if parsers.page_state(html) != "content" or not parsers.is_student_page(html):
            return None
        return {"user_agent": await tab.evaluate("navigator.userAgent")}

    await open_page(page, ORIGIN + "/web/login")
    found = await until_signed_in(context, look, timeout)
    # Retain browser cookie attributes supported by the HTTP client.
    cookies = [c for c in await context.cookies(ORIGIN) if c["domain"].lstrip(".") == HOST]
    for cookie in cookies:
        if cookie.get("expires", -1) < 0:
            cookie["expires"] = None

    def save():
        with store.locked():
            store.write({**found, "cookies": cookies, "username": None, "authenticated_at": now()})
            QalamCredentials(store.directory).forget()

    await asyncio.to_thread(save)
    return {
        "ok": True,
        "authenticated": True,
        "message": "Browser session saved. You can now use any agent.",
    }


class SignOn:
    """Fills NUST's single sign-on form at most once. Codes and other checks stay with the user."""

    def __init__(self, username: str, password: str):
        self.login = {"username": username, "password": password}
        self.sent = False
        self.certain = True

    async def look(self, tab) -> None:
        if not tab.url.startswith(SIGN_ON_ORIGIN + "/"):
            return
        nothing = {"username": None, "password": None}
        state = await self._run(tab, nothing)
        if state != "form":
            return
        if self.sent:
            if self.certain:
                raise QalamError("LOGIN_FAILED", "NUST did not accept the saved login.")
            return  # never a second try; the user can finish in the open window
        # Counted before it runs: if the answer is lost, it must not be sent again.
        self.sent, self.certain = True, False
        state = await self._run(tab, self.login)
        self.sent = self.certain = state == "submitted"

    async def _run(self, tab, login: dict) -> str:
        try:
            return await tab.evaluate(SIGN_ON, {"origin": SIGN_ON_ORIGIN, **login})
        except BrowserError:
            # Not chained: a browser error could quote what it was asked to type.
            raise BrowserError("The sign-in page changed.") from None


async def lms_sign_in(
    context, page, service: LmsService, timeout: int, login: tuple[str, str] | None = None
) -> dict:
    """The user signs in on NUST's single sign-on. Without a saved login, pages outside the LMS
    are never read; with one, only its form is filled."""
    base = base_url()
    sign_on = SignOn(*login) if login else None

    async def look(tab):
        if not tab.url.startswith(base + "/"):
            if sign_on:
                await sign_on.look(tab)
            return None
        identity = await tab.evaluate(LMS_IDENTITY)
        if not identity or not identity.get("sesskey"):
            return None
        return identity if int(identity.get("userId") or 0) > GUEST_USER_ID else None

    await open_page(page, base + "/my/")
    identity = await until_signed_in(context, look, timeout)
    return await asyncio.to_thread(
        service.save_web_session,
        cookies={c["name"]: c["value"] for c in await context.cookies(base)},
        sesskey=identity["sesskey"],
        user_id=int(identity["userId"]),
    )


async def browser_login(
    store: SessionStore, timeout: int = 300, cdp_url: str | None = None
) -> dict:
    async with visible_window(cdp_url) as (context, page):
        return await qalam_sign_in(context, page, store, timeout)


async def lms_browser_login(service: LmsService, timeout: int = 300) -> dict:
    async with visible_window() as (context, page):
        return await lms_sign_in(context, page, service, timeout)


async def sign_in_window(
    store: SessionStore,
    service: LmsService,
    systems: list[str],
    timeout: int = 300,
    login: tuple[str, str] | None = None,
) -> dict[str, dict]:
    """One window, one system after the other. Closing it leaves out the systems not reached.
    `login` is filled in for the LMS only; Qalam's page is always left to the user."""
    results = {}
    async with visible_window() as (context, page):
        for name in systems:
            try:
                if name == "qalam":
                    results[name] = await qalam_sign_in(context, page, store, timeout)
                else:
                    results[name] = await lms_sign_in(context, page, service, timeout, login)
            except QalamError as exc:
                results[name] = exc.as_dict()
                if exc.code == "LOGIN_CANCELLED":
                    break
    return results
