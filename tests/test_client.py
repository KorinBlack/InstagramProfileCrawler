"""
Tests for the Instagram app-API client: session header, device identity, error handling.
No network: requests.Session.get is replaced by canned responses.
"""

import base64
import json

import pytest

from src.instagram import client as client_mod
from src.instagram.client import (
    InstagramClient,
    InstagramError,
    SessionInvalid,
    bearer_token,
    device_headers,
    parse_session,
)

SESSION = "1234567%3AAbCdEf%3A12%3AAYx"  # as copied from the browser: URL-encoded


class FakeResponse:
    def __init__(self, status, body=None, headers=None):
        self.status_code = status
        self.text = body if isinstance(body, str) else json.dumps(body or {})
        self.headers = headers or {}


@pytest.fixture
def replies(monkeypatch):
    """Queue of responses returned by requests.Session.get, plus the requests that were made."""
    queue, seen = [], []

    def get(session, url, timeout=None):
        seen.append({"url": url, "headers": dict(session.headers)})
        return queue.pop(0)

    monkeypatch.setattr(client_mod.requests.Session, "get", get)
    monkeypatch.setattr(client_mod.time, "sleep", lambda s: None)
    return queue, seen


def make_client(**kw):
    return InstagramClient(SESSION, rate_limit_delay=0, log=lambda m: None, **kw)


class TestSession:
    def test_bearer_token_carries_the_decoded_web_session(self):
        token = bearer_token(SESSION)
        assert token.startswith("Bearer IGT:2:")
        payload = json.loads(base64.b64decode(token.split(":", 2)[2]))
        assert payload == {"ds_user_id": "1234567", "sessionid": "1234567:AbCdEf:12:AYx"}

    def test_rejects_a_session_without_user_id(self):
        with pytest.raises(SessionInvalid):
            parse_session("not-a-session")

    def test_same_account_same_device(self):
        assert device_headers("1") == device_headers("1")
        assert device_headers("1")["X-IG-Device-ID"] != device_headers("2")["X-IG-Device-ID"]
        assert device_headers("1")["X-IG-Android-ID"].startswith("android-")


class TestApiGet:
    def test_sends_the_app_headers(self, replies):
        queue, seen = replies
        queue.append(FakeResponse(200, {"user": {"pk": 1234567, "username": "me"}, "status": "ok"}))
        with make_client() as ig:
            assert ig.check_session() == {"user_id": "1234567", "username": "me"}
        sent = seen[0]
        assert sent["url"] == "https://i.instagram.com/api/v1/accounts/current_user/?edit=true"
        assert sent["headers"]["X-IG-App-ID"] == client_mod.APP_ID
        assert sent["headers"]["User-Agent"].startswith(f"Instagram {client_mod.APP_VERSION} Android")
        assert sent["headers"]["Authorization"] == bearer_token(SESSION)
        assert sent["headers"]["IG-U-DS-USER-ID"] == "1234567"

    def test_echoes_ig_set_headers(self, replies):
        queue, seen = replies
        queue += [FakeResponse(200, {"status": "ok"}, {"ig-set-authorization": "Bearer IGT:2:new",
                                                       "ig-set-x-mid": "mid1",
                                                       "ig-set-password-encryption-key-id": "9"}),
                  FakeResponse(200, {"status": "ok"})]
        with make_client() as ig:
            ig.api_get("/api/v1/a/")
            ig.api_get("/api/v1/b/")
        assert seen[1]["headers"]["authorization"] == "Bearer IGT:2:new"
        assert seen[1]["headers"]["x-mid"] == "mid1"
        assert "password-encryption-key-id" not in {k.lower() for k in seen[1]["headers"]}

    @pytest.mark.parametrize("status,body", [
        (403, {"message": "login_required", "status": "fail"}),
        (400, {"message": "challenge_required", "status": "fail"}),
        (400, {"message": "checkpoint_required", "status": "fail"}),
        (401, ""),
    ])
    def test_session_problems(self, replies, status, body):
        replies[0].append(FakeResponse(status, body))
        with make_client() as ig, pytest.raises(SessionInvalid):
            ig.api_get("/api/v1/users/x/usernameinfo/")

    def test_not_found(self, replies):
        replies[0].append(FakeResponse(404, {"message": "User not found", "status": "fail"}))
        with make_client() as ig, pytest.raises(InstagramError, match="^Not found"):
            ig.api_get("/api/v1/users/nope/usernameinfo/")

    def test_retries_rate_limits_then_succeeds(self, replies):
        queue, seen = replies
        queue += [FakeResponse(429, ""), FakeResponse(400, {"message": "Please wait a few minutes", "status": "fail"}),
                  FakeResponse(200, {"items": [], "status": "ok"})]
        with make_client() as ig:
            assert ig.api_get("/api/v1/feed/user/1/") == {"items": [], "status": "ok"}
        assert len(seen) == 3

    def test_gives_up_after_max_retries(self, replies):
        replies[0].extend(FakeResponse(500, "") for _ in range(3))
        with make_client(max_retries=2) as ig, pytest.raises(InstagramError, match="after 2 retries"):
            ig.api_get("/api/v1/feed/user/1/")
