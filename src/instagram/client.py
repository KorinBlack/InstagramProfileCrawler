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
- `ig-set-*` response headers (a refreshed token, mid, rur, www-claim) are sent back like the app does,
  and kept between runs in a state file, so the "phone" does not look freshly installed every time;
- calls are paced like a person scrolling (see pacing.py) and back off on 429 / "please wait".
"""

import base64
import hashlib
import hmac
import json
import os
import random
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Union
from urllib.parse import unquote

import requests

from .pacing import DEFAULT_PACE, Pacer

# From the APK: versionName / versionCode in the manifest, app id among the dex constants
APP_VERSION = "458.0.0.58.163"
APP_VERSION_CODE = "386421837"
APP_ID = "567067343352427"
BLOKS_VERSION_ID = "799db3e387d7a21a19c72918b8698b6cd28a1516ade363792c100ed45a0f9f0b"
CAPABILITIES = "3brTv10="
API_HOST = "https://i.instagram.com"
# A real phone with a 4K screen: the image candidates follow the resolution in the User-Agent, so a 1080p
# phone gets 1080 px at most while this one (Sony Xperia XZ Premium) gets the original upload (3024x4032).
DEVICE = {"android_version": "29", "android_release": "10", "dpi": "640dpi", "resolution": "2160x3840",
          "manufacturer": "Sony", "model": "G8141", "device": "G8141", "cpu": "qcom"}
APP_LOCALE = "it_IT"
APP_COUNTRY = "IT"

# Response headers the app stores and sends back on the next requests (ig-set-<name> -> <name>)
_ECHOED_HEADERS = {"authorization", "x-mid", "ig-u-rur", "ig-u-ds-user-id", "ig-u-shbid", "ig-u-shbts",
                   "ig-u-ig-direct-region-hint"}
# Of those, the ones that belong to the device rather than to one login
_DEVICE_HEADERS = {"x-mid"}
# The encrypted part of the IG-U-* region cookies; the app starts from a canned one and lets the server
# refresh it through the ig-set-ig-u-* response headers, which this client echoes back.
_REGION_HINT = "01f7ae1493252280d72f6d0d554447cb1dc9049b6b2c507c08605b7"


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
    """
    Stable per-account device identity: the same account is always the same phone.

    Real devices derive MID (the "X--ijg…" id Instagram stores for them) from the device ids with an
    HMAC-MD5, hex-encoded and prefixed with "X-"; the server replaces it with its own if it disagrees.
    """
    rnd = random.Random(f"instagram-profile-crawler:{user_id}")

    def uuid4() -> str:
        return str(uuid.UUID(int=rnd.getrandbits(128), version=4))

    device_id = uuid4()
    phone_id = uuid4()
    android_id = "android-%016x" % rnd.getrandbits(64)
    mid = "X" + hmac.new(str(rnd.getrandbits(64)).encode(), (android_id + device_id).encode(),
                         hashlib.md5).hexdigest() + "%023x" % rnd.getrandbits(92)
    return {
        "X-IG-Device-ID": device_id,
        # the app reports the family (phone) id here, not the app installation id
        "X-IG-Family-Device-ID": phone_id,
        "X-IG-Android-ID": android_id,
        "X-MID": mid[:40],
    }


def user_agent() -> str:
    d = DEVICE
    return (f"Instagram {APP_VERSION} Android ({d['android_version']}/{d['android_release']}; {d['dpi']}; "
            f"{d['resolution']}; {d['manufacturer']}; {d['model']}; {d['device']}; {d['cpu']}; "
            f"{APP_LOCALE}; {APP_VERSION_CODE})")


DEFAULT_USER_AGENT = user_agent()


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
                 pace: str = DEFAULT_PACE,
                 timeout: float = 30,
                 max_retries: int = 3,
                 log: Callable[[str], None] = print,
                 should_stop: Callable[[], bool] = lambda: False,
                 state_file: Optional[Union[str, Path]] = None):
        self.session_id = session_id or ""
        self.state_file = Path(state_file) if state_file else None
        self._state: Dict[str, str] = {}
        self._state_dirty = False
        self.pacer = Pacer(pace, rate_limit_delay, log=log, should_stop=should_stop)
        self.timeout = timeout
        self.max_retries = max_retries
        self.log = log
        self.should_stop = should_stop

        self.http: Optional[requests.Session] = None
        self.user_id = ""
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
        self.http.headers.update(self.headers())
        self._load_state()

    def close(self) -> None:
        self._save_state()
        if self.http is not None:
            self.http.close()
        self.http = None

    # ------------------------------------------------------------------ #
    # Headers
    # ------------------------------------------------------------------ #

    def headers(self) -> Dict[str, str]:
        """
        The headers the app sends on every request: device identity, locale and timezone of this computer,
        the Bloks version, the bandwidth counters, the Tigon transport and the region cookies.
        """
        identity = device_headers(self.user_id)
        now = int(time.time())
        expires = now + 31536000  # the app writes its cookies valid for a year
        language = APP_LOCALE.replace("_", "-")
        return {
            "User-Agent": DEFAULT_USER_AGENT,
            "X-IG-App-ID": APP_ID,
            "X-IG-Capabilities": CAPABILITIES,
            "X-IG-Connection-Type": "WIFI",
            "X-IG-Bandwidth-Speed-KBPS": "-1.000",
            "X-IG-Bandwidth-TotalBytes-B": "0",
            "X-IG-Bandwidth-TotalTime-MS": "0",
            "X-IG-App-Locale": APP_LOCALE,
            "X-IG-Device-Locale": APP_LOCALE,
            "X-IG-Mapped-Locale": APP_LOCALE,
            "X-IG-App-Startup-Country": APP_COUNTRY,
            "X-IG-Timezone-Offset": str(-time.timezone),
            "X-IG-WWW-Claim": "0",
            "X-IG-Nav-Chain": "9MV:self_profile:2,ProfileMediaTabFragment:self_profile:3,"
                              "9Xf:self_following:4",
            "X-Bloks-Version-Id": BLOKS_VERSION_ID,
            "X-Bloks-Is-Layout-RTL": "false",
            "X-Bloks-Is-Panorama-Enabled": "true",
            "X-Pigeon-Session-Id": f"UFS-{uuid.uuid4()}-0",
            "X-FB-HTTP-Engine": "Tigon/MNS/TCP",
            "X-Tigon-Is-Retry": "False",
            "X-FB-Client-IP": "True",
            "X-FB-Server-Cluster": "True",
            "X-Zero-Balance": "INIT",
            "X-Zero-State": "unknown",
            "Zero-HTTP-Network-Interface": "wifi",
            "Accept-Language": f"{language}, en-US",
            "Accept-Encoding": "gzip, deflate",
            "Connection": "keep-alive",
            "Priority": "u=3",
            "IG-INTENDED-USER-ID": self.user_id,
            "IG-U-DS-USER-ID": self.user_id,
            "IG-U-IG-DIRECT-REGION-HINT": f"LLA,{self.user_id},{expires}:{_REGION_HINT}",
            "IG-U-SHBID": f"12695,{self.user_id},{expires}:{_REGION_HINT}",
            "IG-U-SHBTS": f"{now},{self.user_id},{expires}:{_REGION_HINT}",
            "IG-U-RUR": f"RVA,{self.user_id},{expires}:{_REGION_HINT}",
            "Authorization": bearer_token(self.session_id),
            **identity,
        }

    # ------------------------------------------------------------------ #
    # State kept between runs (what Instagram told this "phone" to remember)
    # ------------------------------------------------------------------ #

    def _session_hash(self) -> str:
        return hashlib.sha256(parse_session(self.session_id)["sessionid"].encode()).hexdigest()[:16]

    def _read_states(self) -> Dict[str, Any]:
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8")) if self.state_file else {}
        except (OSError, ValueError):
            data = {}
        return data if isinstance(data, dict) else {}

    def _load_state(self) -> None:
        saved = self._read_states().get(self.user_id) or {}
        same_login = saved.get("session_hash") == self._session_hash()
        for name, value in (saved.get("headers") or {}).items():
            # A new login keeps the device (mid) but not what belonged to the old session
            if value and (same_login or name in _DEVICE_HEADERS):
                self._state[name] = value
                self.http.headers[name] = value

    def _save_state(self) -> None:
        if not (self.state_file and self._state_dirty and self.user_id):
            return
        states = self._read_states()
        states[self.user_id] = {"session_hash": self._session_hash(), "headers": self._state,
                                "updated_at": datetime.now().isoformat(timespec="seconds")}
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=self.state_file.parent, prefix=".tmp-", suffix=".json")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(states, f, indent=2)
            os.replace(tmp, self.state_file)
            self._state_dirty = False
        except OSError as e:
            self.log(f"⚠ Could not save the Instagram device state: {e}")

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

    def _remember(self, name: str, value: str) -> None:
        assert self.http is not None
        self.http.headers[name] = value
        if self._state.get(name) != value:
            self._state[name] = value
            self._state_dirty = True

    def _absorb_headers(self, response: requests.Response) -> None:
        for name, value in response.headers.items():
            name = name.lower()
            if name.startswith("ig-set-") and value and name[7:] in _ECHOED_HEADERS:
                self._remember(name[7:], value)
            elif name == "x-ig-set-www-claim" and value:
                self._remember("x-ig-www-claim", value)

    def _get(self, path: str) -> requests.Response:
        if self.http is None:
            raise InstagramError("Client not open: use it as a context manager")
        self.pacer.before_call()
        if self.should_stop():
            raise InstagramError("Stopped")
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
                raise SessionInvalid(_logged_out_message(data, status))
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
                    self.pacer.sleep(delay)
                    continue
                raise InstagramError(f"{path}: HTTP {status} after {self.max_retries} retries "
                                     f"{message or text[:120]}".strip())
            raise InstagramError(f"{path}: HTTP {status} {message or text[:200]}".strip())


def _logged_out_message(data: Dict[str, Any], status: int) -> str:
    """Explain a login_required answer: Instagram says why it ended the session, if it knows."""
    reason = data.get("logout_reason")
    if reason in (None, "", 1, 2):  # 1, 2: the session simply expired or was ended by another login
        return f"Instagram asks to log in again ({status})"
    return ("Instagram ha disconnesso questa sessione (logout_reason "
            f"{reason}): l'ha giudicata sospetta. Accedi di nuovo nel browser, incolla il nuovo sessionid "
            "(Account → Modifica) e riparti con ritmo prudente; se lo rifà, rigenera il dispositivo dell'account.")
