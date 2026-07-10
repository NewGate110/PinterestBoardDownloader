"""Pinterest public board scraping — no auth, board metadata + paginated pins."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Iterator, Optional
from urllib.parse import urlparse

import requests

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

BOARD_RESOURCE_URL = "https://www.pinterest.com/resource/BoardResource/get/"
BOARD_FEED_URL = "https://www.pinterest.com/resource/BoardFeedResource/get/"
END_CURSOR = "-end-"


class PinterestError(Exception):
    """Base class for Pinterest client errors."""


class BoardNotFoundError(PinterestError):
    """Board does not exist or is private."""


class PinterestAPIError(PinterestError):
    """Pinterest returned an unexpected payload shape."""

    def __init__(self, message: str, payload: object = None):
        super().__init__(message)
        self.payload = payload


@dataclass(frozen=True)
class Board:
    id: str
    name: str
    pin_count: int


@dataclass(frozen=True)
class Pin:
    id: str
    image_url: str


def parse_board_url(url: str) -> tuple[str, str]:
    """Extract (username, board_slug) from a Pinterest board URL."""
    if not url or not isinstance(url, str):
        raise ValueError("URL is empty")
    parsed = urlparse(url.strip())
    host = (parsed.netloc or "").lower()
    if "pinterest." not in host:
        raise ValueError(f"Not a Pinterest URL: {url!r}")
    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) < 2:
        raise ValueError(f"URL does not point to a board: {url!r}")
    username, slug = parts[0], parts[1]
    if not re.fullmatch(r"[A-Za-z0-9_\-\.]+", username):
        raise ValueError(f"Invalid username in URL: {username!r}")
    if not re.fullmatch(r"[A-Za-z0-9_\-]+", slug):
        raise ValueError(f"Invalid board slug in URL: {slug!r}")
    return username, slug


def sanitize_folder_name(name: str) -> str:
    """Make a string safe for use as a Windows/Unix folder name."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    return cleaned or "board"


class PinterestClient:
    def __init__(self, session: Optional[requests.Session] = None, timeout: float = 20.0):
        self.session = session or requests.Session()
        self.session.headers.update({
            "User-Agent": USER_AGENT,
            "Accept": "application/json, text/javascript, */*, q=0.01",
            "X-Requested-With": "XMLHttpRequest",
            "X-Pinterest-AppState": "active",
        })
        self.timeout = timeout
        self._seeded_paths: set[str] = set()
        self._app_version: Optional[str] = None

    def _seed(self, source_url: str) -> None:
        """Hit the board page so Pinterest sets cookies; capture appVersion."""
        if source_url in self._seeded_paths:
            return
        try:
            r = self.session.get(
                f"https://www.pinterest.com{source_url}",
                timeout=self.timeout,
            )
            if self._app_version is None:
                m = re.search(
                    r'<script[^>]*id="__PWS_DATA__"[^>]*>(.*?)</script>',
                    r.text,
                    re.S,
                )
                if m:
                    try:
                        self._app_version = json.loads(m.group(1)).get("appVersion")
                    except ValueError:
                        pass
        except requests.RequestException:
            pass
        self._seeded_paths.add(source_url)

    def _api_headers(self, source_url: str) -> dict:
        headers = {
            "Referer": f"https://www.pinterest.com{source_url}",
            "X-Pinterest-Source-Url": source_url,
            "X-Pinterest-PWS-Handler": "www/[username]/[slug].js",
            "Accept-Language": "en-US,en;q=0.9",
        }
        token = self.session.cookies.get("csrftoken")
        if token:
            headers["X-CSRFToken"] = token
        if self._app_version:
            headers["X-APP-VERSION"] = self._app_version
        return headers

    def fetch_board(self, username: str, slug: str) -> Board:
        source_url = f"/{username}/{slug}/"
        self._seed(source_url)
        data = {
            "options": {"slug": slug, "username": username, "field_set_key": "detailed"},
            "context": {},
        }
        params = {"source_url": source_url, "data": json.dumps(data, separators=(",", ":"))}
        r = self.session.get(BOARD_RESOURCE_URL, params=params, headers=self._api_headers(source_url), timeout=self.timeout)
        if r.status_code == 404:
            raise BoardNotFoundError(f"Board not found: {username}/{slug}")
        r.raise_for_status()
        try:
            payload = r.json()
            board_data = payload["resource_response"]["data"]
        except (ValueError, KeyError, TypeError) as e:
            raise PinterestAPIError(f"Unexpected board payload: {e}", payload=r.text[:500])
        if not board_data:
            raise BoardNotFoundError(f"Board not found: {username}/{slug}")
        try:
            return Board(
                id=str(board_data["id"]),
                name=board_data.get("name") or slug,
                pin_count=int(board_data.get("pin_count", 0)),
            )
        except (KeyError, TypeError, ValueError) as e:
            raise PinterestAPIError(f"Board fields missing: {e}", payload=board_data)

    def iter_pins(self, board: Board, source_url: str = "/") -> Iterator[Pin]:
        self._seed(source_url)
        bookmark: Optional[str] = None
        while True:
            options = {
                "board_id": board.id,
                "page_size": 25,
                "prepend": False,
                "field_set_key": "react_grid_pin",
            }
            if bookmark:
                options["bookmarks"] = [bookmark]
            data = {"options": options, "context": {}}
            params = {"source_url": source_url, "data": json.dumps(data, separators=(",", ":"))}
            r = self.session.get(BOARD_FEED_URL, params=params, headers=self._api_headers(source_url), timeout=self.timeout)
            r.raise_for_status()
            try:
                payload = r.json()
                pins = payload["resource_response"]["data"] or []
                next_bookmarks = payload["resource"]["options"].get("bookmarks", [])
            except (ValueError, KeyError, TypeError) as e:
                raise PinterestAPIError(f"Unexpected feed payload: {e}", payload=r.text[:500])

            for raw in pins:
                pin = _extract_pin(raw)
                if pin is not None:
                    yield pin

            if not next_bookmarks or next_bookmarks[0] == END_CURSOR:
                return
            bookmark = next_bookmarks[0]


def _extract_pin(raw: dict) -> Optional[Pin]:
    """Pull id + best image URL out of a raw pin dict; skip non-image entries."""
    pin_id = raw.get("id")
    images = raw.get("images") or {}
    orig = images.get("orig") or images.get("736x") or images.get("564x")
    if not pin_id or not orig or "url" not in orig:
        return None
    return Pin(id=str(pin_id), image_url=orig["url"])
