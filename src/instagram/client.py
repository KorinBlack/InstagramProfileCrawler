"""
Instagram client - the Android app's private API, authenticated with the web session.

Instagram closed the www.instagram.com REST endpoints this tool used (web_profile_info,
feed/user/<name>/username, highlights_tray: 404 since December 2026) and moved its web app to
GraphQL persisted queries. The Android app still uses the REST API on i.instagram.com, so this
client talks to it the way the app does:

- endpoints, app id and version come from the official APK (com.instagram.android 458.0.0.58.163,
  versionCode 386421837, signed by Instagram / Meta Platforms);
- the web `sessionid` cookie becomes the app's `Authorization: Bearer IGT:2:<base64>` header;
- every account always looks like the same phone: its device ids are derived from its user id;
- `ig-set-*` response headers (a refreshed token, mid, rur) are sent back like the app does;
- calls are paced with a jittered delay and back off on 429 / "please wait".
"""

import base64
import json
import random
import time
import uuid
from typing import Any, Callable, Dict, Optional
from urllib.parse import unquote

import requests

# From the APK: versionName / versionCode in the manifest, app id among the dex constants
APP_VERSION = "458.0.0.58.163"
APP_VERSION_CODE = "386421837"
APP_ID = "567067343352427"
CAPABILITIES = "3brTv10="
API_HOST = "https://i.instagram.com"
# The image candidates follow the screen in the User-Agent: a 1080p phone gets 1080 px at most, a 4K
# screen (Sony Xperia XZ Premium, 2160x3840) gets the original upload (e.g. 3024x4032).
DEVICE = "28/9; 640dpi; 2160x3840; Sony; G8141; G8141; qcom"
LOCALE = "en_US"
DEFAULT_USER_AGENT = f"Instagram {APP_VERSION} Android ({DEVICE}; {LOCALE}; {APP_VERSION_CODE})"

# Response headers the app stores and sends back on the next requests (ig-set-<name> -> <name>)
_ECHOED_HEADERS = {"authorization", "x-mid", "ig-u-rur", "ig-u-ds-user-id", "ig-u-shbid", "ig-u-shbts",
                   "ig-u-ig-direct-region-hint"}


class InstagramError(Exception):
    """Raised when Instagram refuses a request for good (auth, not found, private)."""


class SessionInvalid(InstagramError):
    """The session cookie is missing, expired, logged out or waiting for a security check."""


def parse_session(session_id: str) -> Dict[str, str]:
    """Split a web `sessionid` cookie (URL-encoded or not) into the parts the app header needs."""
    session = unquote((session_id or "").strip())
    user_id = session.split(":", 1)[0]
    if not user_id.isdigit():
        raise SessionInvalid("Session ID non valido: deve iniziare con l'ID utente (es. 1234567%3A...)")
    return {"sessionid": session, "ds_user_id": user_id}


def bearer_token(session_id: str) -> str:
    parts = parse_session(session_id)
    payload = json.dumps({"ds_user_id": parts["ds_user_id"], "sessionid": parts["sessionid"]},
                         separators=(",", ":"))
    return "Bearer IGT:2:" + base64.b64encode(payload.encode()).decode()


def device_headers(user_id: str) -> Dict[str, str]:
    """Stable per-account device identity: the same account is always the same phone."""
    rnd = random.Random(f"instagram-profile-crawler:{user_id}")
    device_id = str(uuid.UUID(int=rnd.getrandbits(128), version=4))
    return {
        "X-IG-Device-ID": device_id,
        "X-IG-Family-Device-ID": device_id,
        "X-IG-Android-ID": "android-%016x" % rnd.getrandbits(64),
    }


class InstagramClient:
    """
    Context manager holding one HTTP session for a whole run.

    Usage:
        with InstagramClient(session_id, log=print) as ig:
            data = ig.api_get("/api/v1/users/nasa/usernameinfo/")
    """

    def __init__(self,
                 session_id: str,
                 rate_limit_delay: float = 1.0,
                 timeout: float = 30,
                 max_retries: int = 3,
                 log: Callable[[str], None] = print,
                 should_stop: Callable[[], bool] = lambda: False):
        self.session_id = session_id or ""
        self.rate_limit_delay = max(0.0, float(rate_limit_delay))
        self.timeout = timeout
        self.max_retries = max_retries
        self.log = log
        self.should_stop = should_stop

        self.http: Optional[requests.Session] = None
        self.user_id = ""
        self._last_call = 0.0
        self.requests_made = 0

    # ------------------------------------------------------------------ #
    # Lifecycle
    # ------------------------------------------------------------------ #

    def __enter__(self) -> "InstagramClient":
        self.open()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def open(self) -> None:
        if not self.session_id:
            raise SessionInvalid("No Instagram session id configured")
        self.user_id = parse_session(self.session_id)["ds_user_id"]
        self.http = requests.Session()
        self.http.headers.update({
            "User-Agent": DEFAULT_USER_AGENT,
            "X-IG-App-ID": APP_ID,
            "X-IG-Capabilities": CAPABILITIES,
            "X-IG-Connection-Type": "WIFI",
            "X-IG-App-Locale": LOCALE,
            "X-IG-Device-Locale": LOCALE,
            "X-IG-Mapped-Locale": LOCALE,
            "X-IG-Timezone-Offset": str(-time.timezone),
            "X-Pigeon-Session-Id": f"UFS-{uuid.uuid4()}-0",
            "X-FB-HTTP-Engine": "Liger",
            "IG-INTENDED-USER-ID": self.user_id,
            "IG-U-DS-USER-ID": self.user_id,
            "Authorization": bearer_token(self.session_id),
            "Accept-Language": LOCALE.replace("_", "-"),
            **device_headers(self.user_id),
        })

    def close(self) -> None:
        if self.http is not None:
            self.http.close()
        self.http = None

    # ------------------------------------------------------------------ #
    # Session
    # ------------------------------------------------------------------ #

    def check_session(self) -> Dict[str, Any]:
        """
        Ask for the logged-in account, like the app does at start-up.

        Returns {"user_id", "username"}. Raises SessionInvalid if Instagram refuses the session.
        """
        data = self.api_get("/api/v1/accounts/current_user/?edit=true")
        user = data.get("user") or {}
        if not user.get("pk"):
            raise SessionInvalid("Session ID is invalid or expired")
        return {"user_id": str(user["pk"]), "username": user.get("username", "")}

    # ------------------------------------------------------------------ #
    # API
    # ------------------------------------------------------------------ #

    def _pace(self) -> None:
        """Wait so that calls are at least rate_limit_delay apart, with +-30% jitter."""
        if self.rate_limit_delay <= 0:
            return
        target = self.rate_limit_delay * random.uniform(0.7, 1.3)
        wait = target - (time.monotonic() - self._last_call)
        if wait > 0:
            time.sleep(wait)

    def _absorb_headers(self, response: requests.Response) -> None:
        assert self.http is not None
        for name, value in response.headers.items():
            name = name.lower()
            if name.startswith("ig-set-") and value and name[7:] in _ECHOED_HEADERS:
                self.http.headers[name[7:]] = value

    def _get(self, path: str) -> requests.Response:
        if self.http is None:
            raise InstagramError("Client not open: use it as a context manager")
        self._pace()
        self._last_call = time.monotonic()
        self.requests_made += 1
        response = self.http.get(API_HOST + path, timeout=self.timeout)
        self._absorb_headers(response)
        return response

    def api_get(self, path: str) -> Dict[str, Any]:
        """
        GET an app API path (e.g. "/api/v1/feed/user/123/") and return its JSON.

        Retries 429, 5xx and network errors with exponential backoff; raises SessionInvalid when
        Instagram wants a new login or a security check, InstagramError for other refusals.
        """
        attempt = 0
        while True:
            if self.should_stop():
                raise InstagramError("Stopped")
            try:
                response = self._get(path)
                status, text = response.status_code, response.text
            except requests.RequestException as e:
                status, text = 0, str(e)
            try:
                data = json.loads(text) if status else None
            except ValueError:
                data = None
            data = data if isinstance(data, dict) else {}
            message = str(data.get("message") or "")

            if status == 200 and data and data.get("status", "ok") == "ok":
                return data
            if message == "login_required" or status == 401:
                raise SessionInvalid(f"Instagram asks to log in again ({status})")
            if "challenge" in message or "checkpoint" in message:
                raise SessionInvalid("Instagram wants a security check: open the app or instagram.com "
                                     "with this account, complete it, then retry")
            if status == 404:
                raise InstagramError(f"Not found: {path}")
            if status in (0, 429) or status >= 500 or "wait a few minutes" in message.lower():
                attempt += 1
                if attempt <= self.max_retries:
                    delay = min(120, 10 * (2 ** (attempt - 1))) * random.uniform(0.8, 1.2)
                    reason = f"HTTP {status}" if status else "network error"
                    self.log(f"⏳ Rate limited or unavailable ({reason}), waiting {delay:.0f}s "
                             f"(attempt {attempt}/{self.max_retries})")
                    time.sleep(delay)
                    continue
                raise InstagramError(f"{path}: HTTP {status} after {self.max_retries} retries "
                                     f"{message or text[:120]}".strip())
            raise InstagramError(f"{path}: HTTP {status} {message or text[:200]}".strip())
