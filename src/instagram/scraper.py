"""
Instagram scraper - posts (all pages), story highlights and current stories.

Every network call goes through one InstagramClient (one HTTP session for the whole run), on the
Android app's endpoints: users/<name>/usernameinfo, feed/user/<id>, highlights/<id>/highlights_tray,
feed/reels_media and feed/user/<id>/story.
"""

from dataclasses import asdict, dataclass
from typing import Any, Callable, Dict, Iterable, List, Optional, Set
from urllib.parse import quote

from .client import InstagramClient, InstagramError, SessionInvalid

# media_type values used by the Instagram API
MEDIA_IMAGE = 1
MEDIA_VIDEO = 2
MEDIA_CAROUSEL = 8


@dataclass
class MediaRef:
    """One downloadable image."""
    id: str            # media pk (unique, stable -> used as filename)
    url: str
    source: str        # "post", "highlight" or "story"
    caption: str = ""
    taken_at: int = 0
    width: int = 0
    height: int = 0
    code: str = ""     # post shortcode, if any
    parent_id: str = ""  # carousel / highlight id
    is_video_cover: bool = False

    @property
    def filename(self) -> str:
        return f"{self.source}_{self.id}.jpg"

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["filename"] = self.filename
        return data


@dataclass
class ScrapeOptions:
    max_posts: int = 0                 # 0 = all posts
    include_posts: bool = True
    include_highlights: bool = True
    include_stories: bool = False      # current 24h stories
    include_video_covers: bool = False  # take the cover frame of videos/reels
    known_post_ids: Optional[Set[str]] = None  # stop paging once only known posts appear
    page_size: int = 33


def best_candidate(item: Dict[str, Any]) -> Dict[str, Any]:
    """Return the largest image candidate of a media item."""
    candidates = (item.get("image_versions2") or {}).get("candidates") or []
    if not candidates:
        return {}
    return max(candidates, key=lambda c: (c.get("width") or 0) * (c.get("height") or 0))


def _caption_text(item: Dict[str, Any]) -> str:
    caption = item.get("caption")
    if isinstance(caption, dict):
        return caption.get("text", "") or ""
    return ""


def extract_media(item: Dict[str, Any], source: str, include_video_covers: bool = False,
                  caption: Optional[str] = None, parent_id: str = "") -> List[MediaRef]:
    """Turn one API media item (image, carousel or video) into MediaRefs."""
    caption = _caption_text(item) if caption is None else caption
    media_type = item.get("media_type")
    refs: List[MediaRef] = []

    if media_type == MEDIA_CAROUSEL:
        parent = str(item.get("pk") or item.get("id") or "")
        for child in item.get("carousel_media") or []:
            refs.extend(extract_media(child, source, include_video_covers,
                                      caption=caption, parent_id=parent))
        for ref in refs:
            ref.code = item.get("code", "") or ref.code  # the post's link is the parent's
            ref.taken_at = ref.taken_at or int(item.get("taken_at") or 0)
        return refs

    if media_type == MEDIA_VIDEO and not include_video_covers:
        return refs

    candidate = best_candidate(item)
    if not candidate.get("url"):
        return refs

    media_id = str(item.get("pk") or item.get("id") or "").split("_")[0]
    refs.append(MediaRef(
        id=media_id,
        url=candidate["url"],
        source=source,
        caption=caption,
        taken_at=int(item.get("taken_at") or 0),
        width=int(candidate.get("width") or 0),
        height=int(candidate.get("height") or 0),
        code=item.get("code", "") or "",
        parent_id=parent_id,
        is_video_cover=media_type == MEDIA_VIDEO,
    ))
    return refs


class InstagramScraper:
    """Scrapes one profile through an open InstagramClient."""

    def __init__(self, client: InstagramClient, log: Callable[[str], None] = print,
                 should_stop: Callable[[], bool] = lambda: False):
        self.client = client
        self.log = log
        self.should_stop = should_stop

    # ------------------------------------------------------------------ #
    # Profile
    # ------------------------------------------------------------------ #

    def get_profile(self, username: str) -> Dict[str, Any]:
        try:
            data = self.client.api_get(f"/api/v1/users/{quote(username)}/usernameinfo/")
        except InstagramError as e:
            if str(e).startswith("Not found"):
                raise InstagramError(f"Profile @{username} not found") from e
            raise
        user = data.get("user")
        if not user or not user.get("pk"):
            raise InstagramError(f"Profile @{username} not found")
        return user

    def is_followed(self, user_id: str) -> bool:
        try:
            data = self.client.api_get(f"/api/v1/friendships/show/{user_id}/")
        except SessionInvalid:
            raise
        except InstagramError as e:
            self.log(f"  ⚠ could not check whether the profile is followed ({e})")
            return False
        return bool(data.get("following"))

    # ------------------------------------------------------------------ #
    # Posts (paginated)
    # ------------------------------------------------------------------ #

    def iter_post_items(self, username: str, user_id: str, opts: ScrapeOptions) -> Iterable[Dict[str, Any]]:
        """Yield raw feed items, page by page, until the end, max_posts or known posts."""
        count = 0
        max_id = ""
        page = 0
        known = opts.known_post_ids or set()

        while True:
            if self.should_stop():
                return
            page += 1
            path = f"/api/v1/feed/user/{user_id}/?count={opts.page_size}"
            if max_id:
                path += f"&max_id={quote(max_id)}"
            feed = self.client.api_get(path)

            items = feed.get("items") or []
            new_on_page = 0
            for item in items:
                item_id = str(item.get("pk") or item.get("id") or "").split("_")[0]
                if item_id not in known:
                    new_on_page += 1
                yield item
                count += 1
                if opts.max_posts and count >= opts.max_posts:
                    return

            self.log(f"  page {page}: {len(items)} posts ({count} total)")

            if known and items and new_on_page == 0:
                self.log("  reached posts already downloaded in a previous run, stopping")
                return
            max_id = feed.get("next_max_id") or ""
            if not feed.get("more_available") or not max_id or not items:
                self.feed_complete = True
                return

    # ------------------------------------------------------------------ #
    # Highlights and stories
    # ------------------------------------------------------------------ #

    def get_highlight_ids(self, user_id: str) -> List[Dict[str, Any]]:
        """Return [{"id": "highlight:123", "title": ..., "media_count": ...}] from the profile's tray."""
        data = self.client.api_get(f"/api/v1/highlights/{user_id}/highlights_tray/")
        tray = data.get("tray") or []
        if data.get("has_fetched_all_remaining_highlights") is False:
            self.log(f"  ⚠ Instagram returned only the first {len(tray)} highlights")
        return [{"id": str(h.get("id")), "title": h.get("title", ""),
                 "media_count": h.get("media_count", 0)} for h in tray if h.get("id")]

    def get_reels_media(self, reel_ids: List[str]) -> Dict[str, List[Dict[str, Any]]]:
        """Fetch the items of several highlights in batches of 10."""
        result: Dict[str, List[Dict[str, Any]]] = {}
        for i in range(0, len(reel_ids), 10):
            if self.should_stop():
                break
            batch = reel_ids[i:i + 10]
            query = "&".join(f"reel_ids={quote(rid, safe=':')}" for rid in batch)
            data = self.client.api_get(f"/api/v1/feed/reels_media/?{query}")
            for rid, reel in (data.get("reels") or {}).items():
                result[str(rid)] = reel.get("items") or []
        return result

    def scrape_highlights(self, user_id: str, opts: ScrapeOptions) -> List[MediaRef]:
        highlights = self.get_highlight_ids(user_id)
        self.log(f"⭐ {len(highlights)} highlights")
        if not highlights:
            return []

        ids = [h["id"] for h in highlights]
        reels = self.get_reels_media(ids)
        refs: List[MediaRef] = []
        for hid in ids:
            items = reels.get(hid)
            if items is None:
                self.log(f"  ⚠ highlight {hid}: no items returned")
                continue
            for item in items:
                refs.extend(extract_media(item, "highlight", opts.include_video_covers,
                                          caption="", parent_id=hid))
        return refs

    def scrape_stories(self, user_id: str, opts: ScrapeOptions) -> List[MediaRef]:
        data = self.client.api_get(f"/api/v1/feed/user/{user_id}/story/")
        refs: List[MediaRef] = []
        for item in (data.get("reel") or {}).get("items") or []:
            refs.extend(extract_media(item, "story", opts.include_video_covers, caption=""))
        return refs

    # ------------------------------------------------------------------ #
    # Everything
    # ------------------------------------------------------------------ #

    def scrape(self, username: str, opts: ScrapeOptions) -> Dict[str, Any]:
        """
        Scrape a profile. Returns {"profile": {...}, "media": [MediaRef], "feed_complete": bool}.
        Parts that fail are logged and skipped, so one failing section never loses the others.
        """
        self.feed_complete = False
        self.log(f"🔍 @{username}")
        user = self.get_profile(username)
        user_id = str(user.get("pk"))
        posts_total = int(user.get("media_count") or 0)
        is_private = bool(user.get("is_private"))
        profile = {
            "id": user_id,
            "username": user.get("username", username),
            "full_name": user.get("full_name", ""),
            "is_private": is_private,
            # One extra call, only where it matters: a private profile is readable only if followed
            "followed_by_viewer": self.is_followed(user_id) if is_private else False,
            "posts_count": posts_total,
            "followers": int(user.get("follower_count") or 0),
        }
        if profile["is_private"] and not profile["followed_by_viewer"]:
            self.log("⚠ Private profile not followed by this account: only public parts are reachable")

        media: List[MediaRef] = []
        errors: List[str] = []

        if opts.include_posts:
            self.log(f"📸 Posts ({posts_total} on profile, limit: {opts.max_posts or 'all'})")
            try:
                for item in self.iter_post_items(username, user_id, opts):
                    media.extend(extract_media(item, "post", opts.include_video_covers))
            except InstagramError as e:
                errors.append(f"posts: {e}")
                self.log(f"✗ Posts: {e}")

        if opts.include_highlights and not self.should_stop():
            try:
                media.extend(self.scrape_highlights(user_id, opts))
            except InstagramError as e:
                errors.append(f"highlights: {e}")
                self.log(f"✗ Highlights: {e}")

        if opts.include_stories and not self.should_stop():
            try:
                stories = self.scrape_stories(user_id, opts)
                self.log(f"🕒 {len(stories)} images in current stories")
                media.extend(stories)
            except InstagramError as e:
                errors.append(f"stories: {e}")
                self.log(f"✗ Stories: {e}")

        # The same image can show up twice (e.g. a post re-shared in a highlight)
        unique: Dict[str, MediaRef] = {}
        for ref in media:
            unique.setdefault(ref.filename, ref)

        return {
            "profile": profile,
            "media": list(unique.values()),
            "feed_complete": self.feed_complete,
            "errors": errors,
        }
