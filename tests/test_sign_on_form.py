"""Fills the single sign-on form in a real headless browser. Every page is served from here, so
nothing reaches NUST."""

from unittest.mock import MagicMock
from urllib.parse import parse_qsl

import pytest
import pytest_asyncio
from playwright.async_api import Error as BrowserError
from playwright.async_api import async_playwright

from qalam_mcp import browser_auth
from qalam_mcp.errors import QalamError

pytestmark = pytest.mark.asyncio(loop_scope="module")

LMS = "https://lms.nust.edu.pk"
AMS = "https://ams.nust.edu.pk"
LOGIN = """<form method="post" action="{action}"><input type="hidden" name="_csrf" value="c">
<input name="username"><input name="password" type="password">
<input name="nx_hp_field" readonly><button type="submit">Sign in</button></form>"""
# Browsers turn http into https by themselves; the insecure case below has to stay insecure.
PLAIN_HTTP = ["--disable-features=HttpsUpgrades,HttpsFirstBalancedModeAutoEnable"]
SIGNED_IN = '<script>window.M = {cfg: {sesskey: "k3y", userId: 7}}</script>'


def go(url):
    return f'<script>location.replace("{url}")</script>'


class Nust:
    def __init__(self):
        self.sign_on = AMS + "/login.php"
        self.action = "login.php"
        self.after = "verify"
        self.forms = []

    async def serve(self, route):
        request = route.request
        url = request.url
        if request.method == "POST":
            self.forms.append((url, dict(parse_qsl(request.post_data, keep_blank_values=True))))
            body = (
                "Enter your code"
                + f"<script>setTimeout(() => location.replace('{LMS}/in'), 60)</script>"
            )
            if self.after == "rejected":
                body = LOGIN.format(action=self.action)
        elif url == LMS + "/in":
            body = SIGNED_IN
        elif url.startswith(LMS):
            body = go(self.sign_on)
        elif url == self.sign_on:
            body = LOGIN.format(action=self.action)
        else:
            body = ""
        await route.fulfill(status=200, content_type="text/html", body=body)


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def browser():
    # Shared, because closing Edge takes seconds. Every test gets its own context.
    async with async_playwright() as p:
        try:
            browser = await p.chromium.launch(channel="msedge", args=PLAIN_HTTP)
        except BrowserError:
            try:
                browser = await p.chromium.launch(args=PLAIN_HTTP)
            except BrowserError:
                pytest.skip("no browser installed")
        yield browser
        await browser.close()


@pytest_asyncio.fixture(loop_scope="module")
async def nust(browser, monkeypatch):
    site = Nust()
    monkeypatch.setattr(browser_auth, "POLL_SECONDS", 0.05)
    site.context = await browser.new_context(ignore_https_errors=True)
    await site.context.route("**/*", site.serve)
    site.page = await site.context.new_page()
    yield site
    await site.context.close()


async def sign_in(nust, timeout=10):
    service = MagicMock()
    await browser_auth.lms_sign_in(
        nust.context, nust.page, service, timeout, login=("synthetic-user", "synthetic-password")
    )
    return service


async def test_fills_the_form_once_and_leaves_the_code_to_the_user(nust):
    service = await sign_in(nust)
    assert nust.forms == [
        (
            AMS + "/login.php",
            {
                "_csrf": "c",
                "username": "synthetic-user",
                "password": "synthetic-password",
                "nx_hp_field": "",
            },
        )
    ]
    assert service.save_web_session.call_args.kwargs["user_id"] == 7


async def test_a_rejected_password_is_sent_only_once(nust):
    nust.after = "rejected"
    with pytest.raises(QalamError) as caught:
        await sign_in(nust)
    assert caught.value.code == "LOGIN_FAILED"
    assert "synthetic" not in str(caught.value)
    assert len(nust.forms) == 1


@pytest.mark.parametrize(
    "sign_on,action",
    [
        ("https://ams.nust.edu.pk.evil.test/login.php", "login.php"),
        ("https://evil.test/ams.nust.edu.pk/login.php", "login.php"),
        ("http://ams.nust.edu.pk/login.php", "login.php"),
        ("https://ams.nust.edu.pk:8443/login.php", "login.php"),
        (AMS + "/login.php", "https://evil.test/collect"),
    ],
)
async def test_the_password_goes_nowhere_else(nust, sign_on, action):
    nust.sign_on, nust.action = sign_on, action
    with pytest.raises(QalamError) as caught:
        await sign_in(nust, timeout=1.5)
    assert caught.value.code == "LOGIN_TIMEOUT"
    assert nust.forms == []
    # Typed nowhere either, not just not sent.
    assert nust.page.url == sign_on
    assert await nust.page.input_value("input[name=password]", timeout=2000) == ""
