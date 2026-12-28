"""NUST turned off Moodle's mobile service, so the LMS is read through a web session."""

import json

import httpx
import pytest
from conftest import NOW, TOKEN, WEB_SESSION

from qalam_mcp.errors import QalamError
from qalam_mcp.lms.service import LmsService
from qalam_mcp.session import LmsSessionStore


@pytest.fixture
def web(lms, tmp_path):
    lms.mobile_service = 0
    store = LmsSessionStore(tmp_path / "private")
    service = LmsService(store, httpx.MockTransport(lms.handler), clock=lambda: NOW)
    service.save_web_session(**WEB_SESSION, user_id=7)
    return service


def test_web_session_reads_courses_deadlines_and_notifications(web, lms):
    assert [c["code"] for c in web.list_courses()["courses"]] == ["CS-101", "CS-102"]
    assert web.deadlines()["deadlines"][0]["activity"] == "Assignment 1"
    assert lms.forms[-1]["timesortto"] - lms.forms[-1]["timesortfrom"] == 104 * 86400
    web.deadlines(include_all=True)
    assert "timesortto" not in lms.forms[-1]
    assert lms.forms[-1]["limittononsuspendedevents"] is True
    status = web.status()
    assert status["authenticated"] is True
    assert "synthetic-cookie" not in json.dumps(status)


def test_web_session_file_holds_only_the_session(web):
    saved = json.loads((web.store.directory / "lms-session.json").read_text())
    assert saved["cookies"] == WEB_SESSION["cookies"]
    assert saved["sesskey"] == WEB_SESSION["sesskey"]
    assert "token" not in saved


def test_a_session_the_lms_rejects_is_not_saved(lms, tmp_path):
    lms.web_signed_in = False
    store = LmsSessionStore(tmp_path / "private")
    with pytest.raises(QalamError) as caught:
        LmsService(store, httpx.MockTransport(lms.handler)).save_web_session(
            **WEB_SESSION, user_id=7
        )
    assert caught.value.code == "AUTH_REQUIRED"
    assert store.load() is None


@pytest.mark.parametrize("cause", ["signed out", "stale sesskey"])
def test_expired_web_session_asks_for_a_browser_login(web, lms, cause):
    if cause == "signed out":
        lms.web_signed_in = False
    else:
        web.store.save({**WEB_SESSION, "sesskey": "old", "user_id": 7})
    assert web.status()["authenticated"] is False
    with pytest.raises(QalamError) as caught:
        web.deadlines()
    assert caught.value.code == "AUTH_REQUIRED"
    assert "login --only lms --browser" in str(caught.value)


def test_tools_that_need_the_mobile_service_say_so_and_write_nothing(web, lms, tmp_path):
    report = tmp_path / "report.pdf"
    report.write_bytes(b"synthetic")
    for action in (
        web.assignments,
        lambda: web.assignment_status("501"),
        lambda: web.course_files("CS-101"),
        lambda: web.download_file("CS-101", "slides.pdf", str(tmp_path)),
        lambda: web.submit("501", [str(report)]),
    ):
        with pytest.raises(QalamError) as caught:
            action()
        assert caught.value.code == "LMS_SERVICE_DISABLED"
    assert not {"upload", "mod_assign_save_submission", "download"} & set(lms.calls)


def test_password_is_not_sent_when_the_mobile_service_is_off(lms, tmp_path):
    lms.mobile_service = 0
    store = LmsSessionStore(tmp_path / "private")
    with pytest.raises(QalamError) as caught:
        LmsService(store, httpx.MockTransport(lms.handler)).login(
            "fixture-user", "fixture-password"
        )
    assert caught.value.code == "LMS_BROWSER_LOGIN_REQUIRED"
    assert "login" not in lms.calls
    assert store.load() is None


def test_token_login_still_works_where_the_mobile_service_is_on(lms, tmp_path):
    store = LmsSessionStore(tmp_path / "private")
    service = LmsService(store, httpx.MockTransport(lms.handler), clock=lambda: NOW)
    assert service.login("fixture-user", "fixture-password")["authenticated"]
    assert store.load()["token"] == TOKEN
    assert len(service.assignments()["assignments"]) == 4
