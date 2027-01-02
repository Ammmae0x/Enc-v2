import pytest

from bot.workers.auto import transcode_retry as tr


@pytest.mark.parametrize("proof", [
    {"http_status": 429, "reason": "Too many requests"},
    {"http_status": 503, "reason": "Service unavailable"},
    {"evidence_code": "redirect_wrong_video_identity", "reason": "Public redirect target does not match the requested video."},
    {"evidence_code": "redirect_same_site_home", "reason": "Public video page redirected to the site's home page."},
])
def test_stale_login_category_cannot_authorize_a_session(proof):
    row = {"error_category": "cookie_required", "err_type": "DOWNLOAD"} | proof
    assert not tr.is_login_eligible_for_auth_session(row)


@pytest.mark.parametrize("proof", [
    {"http_status": 401, "reason": "HTTP Error 401: Unauthorized"},
    {"reason": "Cookie, login, or password required"},
    {"http_status": 200, "reason": "Cookie, login, or password required"},
])
def test_genuine_login_evidence_remains_eligible(proof):
    row = {"error_category": "cookie_required", "err_type": "DOWNLOAD"} | proof
    assert tr.is_login_eligible_for_auth_session(row)
