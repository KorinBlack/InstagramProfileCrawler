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

    def test_device_ids_and_mid_have_the_shape_of_a_phone(self):
        import re
        d = device_headers("1234567")
        assert re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",
                            d["X-IG-Device-ID"])
        assert re.fullmatch(r"[0-9a-f-]{36}", d["X-IG-Family-Device-ID"])
        assert re.fullmatch(r"X[0-9a-f]{39}", d["X-MID"])

    def test_user_agent_looks_like_the_italian_app(self):
        from src.instagram.client import user_agent
        ua = user_agent()
        assert ua.startswith("Instagram 458.0.0.58.163 Android")
        assert "2160x3840" in ua and "; it_IT; " in ua and "Sony; G8141" in ua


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
        # the headers a real app always sends
        for name, value in {"X-MID": None, "X-IG-WWW-Claim": "0", "X-Bloks-Version-Id": None,
                            "X-IG-Nav-Chain": None, "X-IG-App-Locale": "it_IT",
                            "X-IG-App-Startup-Country": "IT", "X-FB-HTTP-Engine": "Tigon/MNS/TCP",
                            "X-IG-Bandwidth-Speed-KBPS": "-1.000", "X-Pigeon-Session-Id": None,
                            "IG-U-RUR": None, "IG-U-SHBID": None, "X-FB-Client-IP": "True"}.items():
            assert name in sent["headers"], name
            if value is not None:
                assert sent["headers"][name] == value
        assert sent["headers"]["X-Pigeon-Session-Id"].startswith("UFS-")
        assert sent["headers"]["Accept-Language"].startswith("it-IT")
        assert str(int(sent["headers"]["X-IG-Timezone-Offset"])) == sent["headers"]["X-IG-Timezone-Offset"]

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


class TestDeviceState:
    def _first_run(self, replies, state):
        queue, seen = replies
        queue += [FakeResponse(200, {"status": "ok"}, {"ig-set-x-mid": "mid1", "ig-set-ig-u-rur": "rur1",
                                                       "ig-set-authorization": "Bearer IGT:2:refreshed",
                                                       "x-ig-set-www-claim": "hmac.claim"})]
        with make_client(state_file=state) as ig:
            ig.api_get("/api/v1/a/")
        return seen

    def test_what_instagram_set_is_reused_on_the_next_run(self, replies, tmp_path):
        state = tmp_path / "ig_state.json"
        seen = self._first_run(replies, state)
        assert seen[0]["headers"]["X-IG-WWW-Claim"] == "0"  # fresh install
        replies[0].append(FakeResponse(200, {"status": "ok"}))
        with make_client(state_file=state) as ig:
            ig.api_get("/api/v1/b/")
        sent = {k.lower(): v for k, v in seen[1]["headers"].items()}
        assert sent["x-mid"] == "mid1" and sent["ig-u-rur"] == "rur1"
        assert sent["authorization"] == "Bearer IGT:2:refreshed"
        assert sent["x-ig-www-claim"] == "hmac.claim"

    def test_a_new_login_keeps_the_device_but_not_the_old_session(self, replies, tmp_path):
        state = tmp_path / "ig_state.json"
        seen = self._first_run(replies, state)
        replies[0].append(FakeResponse(200, {"status": "ok"}))
        other_login = "1234567%3AnEwSeSsIoN%3A12%3AAYz"
        with InstagramClient(other_login, rate_limit_delay=0, log=lambda m: None, state_file=state) as ig:
            ig.api_get("/api/v1/b/")
        sent = {k.lower(): v for k, v in seen[1]["headers"].items()}
        assert sent["x-mid"] == "mid1"
        assert sent["authorization"] == bearer_token(other_login)
        assert sent["ig-u-rur"] != "rur1" and sent["ig-u-rur"].startswith("RVA,")  # back to the canned value

    def test_resetting_the_device_keeps_the_session_but_new_ids(self, replies, tmp_path):
        from src.store import Store
        store = Store(str(tmp_path))
        account = store.save_account({"label": "a", "session_id": SESSION})
        self._first_run(replies, store.ig_state_path)
        assert store.reset_ig_device(account["id"]) is True
        assert store.reset_ig_device(account["id"]) is False  # already clean
        assert store.session_for(account["id"]) == SESSION
        replies[0].append(FakeResponse(200, {"status": "ok"}))
        with make_client(state_file=store.ig_state_path) as ig:
            ig.api_get("/api/v1/b/")
        sent = {k.lower(): v for k, v in replies[1][-1]["headers"].items()}
        assert sent["x-mid"] != "mid1" and sent["x-mid"].startswith("X")  # freshly derived device

    def test_deleting_the_account_forgets_its_token(self, replies, tmp_path):
        from src.store import Store
        store = Store(str(tmp_path))
        account = store.save_account({"label": "a", "session_id": SESSION})
        self._first_run(replies, store.ig_state_path)
        assert "1234567" in json.loads(store.ig_state_path.read_text())
        store.delete_account(account["id"])
        assert "1234567" not in json.loads(store.ig_state_path.read_text())
