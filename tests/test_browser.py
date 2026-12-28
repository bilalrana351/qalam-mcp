"""Browser adapter tests use in-process fakes and never visit a student account."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from playwright.async_api import Error as BrowserError

from qalam_mcp.browser_auth import browser_read, lms_browser_login
from qalam_mcp.errors import QalamError


def attached_browser(monkeypatch, fixtures):
    playwright = MagicMock()
    monkeypatch.setattr("qalam_mcp.browser_auth.sync_playwright", lambda: playwright)
    browser = playwright.__enter__.return_value.chromium.connect_over_cdp.return_value
    context = MagicMock()
    browser.contexts = [context]
    page = context.new_page.return_value
    page.content.return_value = fixtures["attendance"]
    page.url = "https://qalam.nust.edu.pk/student/course/attendance/123"
    page.goto.return_value.status = 200
    page.evaluate.return_value = "test-user-agent"
    context.cookies.return_value = [
        {"domain": "qalam.nust.edu.pk", "expires": -1, "name": "session_id", "value": "synthetic"}
    ]
    return browser, page


def test_attached_browser_reads_temporary_tab_only(monkeypatch, fixtures):
    browser, page = attached_browser(monkeypatch, fixtures)
    html, cookies, agent = browser_read("http://127.0.0.1:9222", "/student/course/attendance/123")
    assert "Number of classes" in html
    assert cookies[0]["expires"] is None
    assert agent == "test-user-agent"
    page.close.assert_called_once()
    browser.close.assert_not_called()


def test_attached_browser_detects_expired_login(monkeypatch, fixtures):
    _, page = attached_browser(monkeypatch, fixtures)
    page.content.return_value = '<input type="password">'
    with pytest.raises(QalamError) as caught:
        browser_read("http://127.0.0.1:9222", "/student/dashboard")
    assert caught.value.code == "AUTH_REQUIRED"
    page.close.assert_called_once()


def test_attached_browser_identifies_cloudflare_access_block(monkeypatch, fixtures):
    _, page = attached_browser(monkeypatch, fixtures)
    page.content.return_value = "<title>Attention Required! | Cloudflare</title>"
    page.goto.return_value.status = 403
    with pytest.raises(QalamError) as caught:
        browser_read("http://127.0.0.1:9222", "/student/dashboard")
    assert caught.value.code == "PORTAL_BLOCKED"
    page.close.assert_called_once()


LMS = "https://lms.nust.edu.pk"
AMS = "https://ams.nust.edu.pk"


class FakePage:
    """Moves to the next (url, M.cfg) step on every look. Off the LMS it may not be read."""

    def __init__(self, *steps):
        self.steps, self.closed, self.visited = list(steps), False, []

    @property
    def url(self):
        if len(self.steps) > 1:
            self.steps.pop(0)
        return self.steps[0][0]

    def is_closed(self):
        return self.closed

    async def goto(self, url, **_):
        self.visited.append(url)

    async def evaluate(self, _):
        url, config = self.steps[0]
        assert url.startswith(LMS + "/"), "must never read the sign-in page"
        if isinstance(config, Exception):
            raise config
        return config


def lms_window(monkeypatch, *pages):
    context = MagicMock(pages=list(pages))
    context.new_page = AsyncMock(return_value=pages[0])
    context.cookies = AsyncMock(return_value=[{"name": "MoodleSession", "value": "synthetic"}])
    browser = MagicMock(new_context=AsyncMock(return_value=context), close=AsyncMock())
    playwright = MagicMock()
    playwright.chromium.launch = AsyncMock(return_value=browser)
    manager = MagicMock(__aenter__=AsyncMock(return_value=playwright), __aexit__=AsyncMock())
    manager.__aexit__.return_value = False
    monkeypatch.setattr("qalam_mcp.browser_auth.async_playwright", lambda: manager)
    monkeypatch.setattr("qalam_mcp.browser_auth.POLL_SECONDS", 0)
    return playwright, browser, context


async def test_lms_login_waits_for_the_user_and_never_reads_the_sign_in_page(monkeypatch):
    service = MagicMock()
    page = FakePage(
        (AMS + "/login.php", None),
        (AMS + "/login.php", None),
        (AMS + "/verify.php", None),
        (LMS + "/", {"sesskey": "anonymous", "userId": 0}),
        (LMS + "/my/", BrowserError("Execution context was destroyed")),
        (LMS + "/my/", {"sesskey": "k3y", "userId": 7}),
    )
    _, browser, context = lms_window(monkeypatch, page)
    await lms_browser_login(service, timeout=5)
    service.save_web_session.assert_called_once_with(
        cookies={"MoodleSession": "synthetic"}, sesskey="k3y", user_id=7
    )
    context.cookies.assert_awaited_once_with(LMS)
    browser.close.assert_awaited_once()


async def test_lms_login_notices_the_lms_opening_in_another_tab(monkeypatch):
    service = MagicMock()
    portal = FakePage((AMS + "/", None))
    tab = FakePage((LMS + "/my/", {"sesskey": "k3y", "userId": 7}))
    lms_window(monkeypatch, portal, tab)
    await lms_browser_login(service, timeout=5)
    assert service.save_web_session.call_args.kwargs["user_id"] == 7


async def test_lms_login_can_be_cancelled_or_time_out(monkeypatch):
    page = FakePage((AMS + "/login.php", None))
    lms_window(monkeypatch, page)
    with pytest.raises(QalamError) as caught:
        await lms_browser_login(MagicMock(), timeout=0)
    assert caught.value.code == "LOGIN_TIMEOUT"
    page.closed = True
    with pytest.raises(QalamError) as caught:
        await lms_browser_login(MagicMock(), timeout=5)
    assert caught.value.code == "LOGIN_CANCELLED"


async def test_lms_login_uses_an_installed_browser_when_chromium_is_missing(monkeypatch):
    page = FakePage((LMS + "/my/", {"sesskey": "k3y", "userId": 7}))
    playwright, browser, _ = lms_window(monkeypatch, page)
    playwright.chromium.launch.side_effect = [BrowserError("Executable doesn't exist"), browser]
    await lms_browser_login(MagicMock(), timeout=5)
    assert playwright.chromium.launch.await_args.kwargs == {"headless": False, "channel": "msedge"}
