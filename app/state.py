from __future__ import annotations

import json
import logging
import random
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .youtube import PlaylistData, Track

logger = logging.getLogger(__name__)

_CLEAN_NAME_RE = re.compile(r"\s+")


def normalize_playlist_name(raw: str) -> str:
    value = _CLEAN_NAME_RE.sub(" ", (raw or "").strip().lower())
    for suffix in (" playlist", " songs", " music"):
        if value.endswith(suffix) and len(value) > len(suffix):
            value = value[: -len(suffix)].strip()
    for prefix in ("my ", "the "):
        if value.startswith(prefix) and len(value) > len(prefix):
            value = value[len(prefix) :].strip()
    return value


@dataclass
class CachedPlaylist:
    name: str
    url: str
    title: str = ""
    tracks: List[Track] = field(default_factory=list)
    last_refreshed: float = 0.0
    last_error: str = ""

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "url": self.url,
            "title": self.title or self.name,
            "tracks": [t.to_dict() for t in self.tracks],
            "last_refreshed": self.last_refreshed,
            "last_error": self.last_error,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "CachedPlaylist":
        return cls(
            name=str(data["name"]).strip().lower(),
            url=str(data.get("url") or "").strip(),
            title=str(data.get("title") or data["name"]).strip(),
            tracks=[Track.from_dict(t) for t in data.get("tracks") or []],
            last_refreshed=float(data.get("last_refreshed") or 0.0),
            last_error=str(data.get("last_error") or ""),
        )


class PlaybackState:
    """Thread-safe multi-playlist cache and persistent playback queue."""

    def __init__(
        self,
        state_file: str,
        default_shuffle: bool = False,
        default_loop: bool = False,
        default_playlist_name: str = "default",
    ):
        self.path = Path(state_file)
        self._lock = threading.RLock()

        self.default_playlist_name: str = normalize_playlist_name(default_playlist_name) or "default"
        self.playlists: Dict[str, CachedPlaylist] = {}
        self.last_global_sync: float = 0.0

        self.active_playlist_name: str = self.default_playlist_name
        self.queue: List[str] = []
        self.current_index: int = 0
        self.current_token: str = ""
        self.offset_ms: int = 0
        self.is_playing: bool = False
        self.playlist_finished: bool = False
        self.shuffle: bool = default_shuffle
        self.loop: bool = default_loop
        self.consecutive_skips: int = 0
        self.last_played_at: float = 0.0

        self._load()

    # ------------------------------------------------------------------
    # Playlist registry & caching
    # ------------------------------------------------------------------

    def seed_playlists(self, default_url: str, extra_playlists: Dict[str, str]) -> None:
        with self._lock:
            changed = False
            if default_url and "REPLACE_WITH_YOUR_PLAYLIST_ID" not in default_url:
                key = self.default_playlist_name
                existing = self.playlists.get(key)
                if existing is None:
                    self.playlists[key] = CachedPlaylist(name=key, url=default_url)
                    changed = True
                elif existing.url != default_url:
                    existing.url = default_url
                    changed = True

            for raw_name, url in extra_playlists.items():
                key = normalize_playlist_name(raw_name)
                if not key or not url or "REPLACE_WITH_YOUR_PLAYLIST_ID" in url:
                    continue
                existing = self.playlists.get(key)
                if existing is None:
                    self.playlists[key] = CachedPlaylist(name=key, url=url)
                    changed = True
                elif existing.url != url:
                    existing.url = url
                    changed = True

            if self.active_playlist_name not in self.playlists and self.playlists:
                if self.default_playlist_name in self.playlists:
                    self.active_playlist_name = self.default_playlist_name
                else:
                    self.active_playlist_name = next(iter(self.playlists))
                changed = True

            if changed:
                self._save()

    def register_playlist(self, raw_name: str, url: str, set_default: bool = False) -> CachedPlaylist:
        key = normalize_playlist_name(raw_name)
        if not key:
            raise ValueError("Playlist name cannot be empty.")
        url = (url or "").strip()
        if not url:
            raise ValueError("Playlist URL cannot be empty.")
        with self._lock:
            existing = self.playlists.get(key)
            if existing:
                existing.url = url
                existing.last_error = ""
                pl = existing
            else:
                pl = CachedPlaylist(name=key, url=url)
                self.playlists[key] = pl
            if set_default or len(self.playlists) == 1:
                self.default_playlist_name = key
            self._save()
            return pl

    def remove_playlist(self, raw_name: str) -> bool:
        key = normalize_playlist_name(raw_name)
        with self._lock:
            if key not in self.playlists:
                return False
            del self.playlists[key]
            if self.default_playlist_name == key:
                self.default_playlist_name = next(iter(self.playlists), "default")
            if self.active_playlist_name == key:
                self.active_playlist_name = self.default_playlist_name
                self.queue = []
                self.current_index = 0
                self.offset_ms = 0
                self.is_playing = False
            self._save()
            return True

    def list_playlists(self) -> List[CachedPlaylist]:
        with self._lock:
            return list(self.playlists.values())

    def get_playlist(self, name: Optional[str] = None) -> Optional[CachedPlaylist]:
        with self._lock:
            key = normalize_playlist_name(name or self.active_playlist_name)
            return self.playlists.get(key) or self.playlists.get(self.default_playlist_name)

    def resolve_playlist_key(self, spoken_name: str) -> Optional[str]:
        """Fuzzy-match a spoken Alexa slot against playlist keys and YouTube titles."""
        query = normalize_playlist_name(spoken_name)
        with self._lock:
            if not self.playlists:
                return None
            if not query or query in {"default", "youtube", "main"}:
                if self.default_playlist_name in self.playlists:
                    return self.default_playlist_name
                return next(iter(self.playlists))

            if query in self.playlists:
                return query

            # Exact match on YouTube playlist title
            for key, pl in self.playlists.items():
                title_norm = normalize_playlist_name(pl.title)
                if title_norm and title_norm == query:
                    return key

            # Partial substring match on key or title
            for key, pl in self.playlists.items():
                title_norm = normalize_playlist_name(pl.title)
                if query in key or key in query:
                    return key
                if title_norm and (query in title_norm or title_norm in query):
                    return key

            return None

    def active_playlist(self) -> Optional[CachedPlaylist]:
        with self._lock:
            return self.playlists.get(self.active_playlist_name)

    @property
    def playlist_title(self) -> str:
        pl = self.active_playlist()
        return (pl.title or pl.name) if pl else "YouTube Playlist"

    @property
    def tracks(self) -> List[Track]:
        pl = self.active_playlist()
        return pl.tracks if pl else []

    @property
    def last_refreshed(self) -> float:
        pl = self.active_playlist()
        return pl.last_refreshed if pl else 0.0

    @property
    def last_error(self) -> str:
        pl = self.active_playlist()
        return pl.last_error if pl else ""

    def _track_map(self) -> Dict[str, Track]:
        return {t.id: t for t in self.tracks}

    def _build_queue(self, keep_current_id: Optional[str] = None) -> None:
        ids = [t.id for t in self.tracks]
        if not ids:
            self.queue = []
            self.current_index = 0
            return

        if self.shuffle:
            if keep_current_id and keep_current_id in ids:
                rest = [i for i in ids if i != keep_current_id]
                random.shuffle(rest)
                self.queue = [keep_current_id] + rest
                self.current_index = 0
            else:
                random.shuffle(ids)
                self.queue = ids
                self.current_index = 0
        else:
            self.queue = ids
            if keep_current_id and keep_current_id in self.queue:
                self.current_index = self.queue.index(keep_current_id)
            else:
                self.current_index = min(max(self.current_index, 0), len(self.queue) - 1)

    def switch_active_playlist(self, name: str) -> bool:
        key = normalize_playlist_name(name)
        with self._lock:
            if key not in self.playlists:
                return False
            if self.active_playlist_name != key:
                self.active_playlist_name = key
                self.offset_ms = 0
                self.playlist_finished = False
                self.consecutive_skips = 0
                self._build_queue(keep_current_id=None)
                self._save()
            return True

    def apply_playlist(
        self,
        data: PlaylistData,
        playlist_name: Optional[str] = None,
        reset_position: bool = False,
    ) -> Tuple[int, int]:
        """Store fetched tracks for a playlist and update queue if it is active."""
        with self._lock:
            key = normalize_playlist_name(playlist_name or self.active_playlist_name)
            existing = self.playlists.get(key)
            old_ids = {t.id for t in existing.tracks} if existing else set()
            new_ids = {t.id for t in data.tracks}
            added = len(new_ids - old_ids)
            removed = len(old_ids - new_ids)

            is_active = key == self.active_playlist_name
            current_id = None if (reset_position or not is_active) else self.current_video_id()

            self.playlists[key] = CachedPlaylist(
                name=key,
                url=data.url,
                title=data.title,
                tracks=list(data.tracks),
                last_refreshed=data.fetched_at,
                last_error="",
            )

            if is_active:
                if reset_position:
                    self.offset_ms = 0
                    self.playlist_finished = False
                    self.consecutive_skips = 0
                    self._build_queue(keep_current_id=None)
                elif self.shuffle:
                    kept = [vid for vid in self.queue if vid in new_ids]
                    new_additions = [t.id for t in data.tracks if t.id not in set(kept)]
                    random.shuffle(new_additions)
                    self.queue = kept + new_additions
                    if current_id and current_id in self.queue:
                        self.current_index = self.queue.index(current_id)
                    elif self.queue:
                        self.current_index = min(self.current_index, len(self.queue) - 1)
                    else:
                        self.current_index = 0
                else:
                    self._build_queue(keep_current_id=current_id)

            self._save()
            return added, removed

    def mark_global_sync(self) -> None:
        with self._lock:
            self.last_global_sync = time.time()
            self._save()

    def set_error(self, message: str, playlist_name: Optional[str] = None) -> None:
        with self._lock:
            key = normalize_playlist_name(playlist_name or self.active_playlist_name)
            pl = self.playlists.get(key)
            if pl:
                pl.last_error = message
            self._save()

    # ------------------------------------------------------------------
    # Queue & playback control
    # ------------------------------------------------------------------

    def current_video_id(self) -> Optional[str]:
        with self._lock:
            if not self.queue:
                return None
            if 0 <= self.current_index < len(self.queue):
                return self.queue[self.current_index]
            return None

    def get_track(self, video_id: Optional[str]) -> Optional[Track]:
        if not video_id:
            return None
        with self._lock:
            return self._track_map().get(video_id)

    def current_track(self) -> Optional[Track]:
        with self._lock:
            return self.get_track(self.current_video_id())

    def make_token(self, index: int, video_id: str) -> str:
        return f"yt:{index}:{video_id}:{int(time.time() * 1000)}"

    @staticmethod
    def parse_token(token: str) -> Tuple[Optional[int], Optional[str]]:
        if not token or not token.startswith("yt:"):
            return None, None
        parts = token.split(":")
        if len(parts) < 3:
            return None, None
        try:
            idx = int(parts[1])
        except ValueError:
            idx = None
        return idx, parts[2]

    def start_from_beginning(self) -> Optional[Tuple[int, Track, str]]:
        with self._lock:
            if not self.tracks:
                return None
            self._build_queue(keep_current_id=None)
            self.current_index = 0
            self.offset_ms = 0
            self.playlist_finished = False
            self.consecutive_skips = 0
            vid = self.queue[0]
            track = self._track_map().get(vid)
            if not track:
                return None
            token = self.make_token(0, vid)
            self.current_token = token
            self.is_playing = True
            self.last_played_at = time.time()
            self._save()
            return 0, track, token

    def start_latest(self) -> Optional[Tuple[int, Track, str]]:
        with self._lock:
            if not self.tracks:
                return None
            self.queue = [t.id for t in self.tracks]
            idx = len(self.queue) - 1
            self.current_index = idx
            self.offset_ms = 0
            self.playlist_finished = False
            self.consecutive_skips = 0
            vid = self.queue[idx]
            track = self._track_map().get(vid)
            if not track:
                return None
            token = self.make_token(idx, vid)
            self.current_token = token
            self.is_playing = True
            self.last_played_at = time.time()
            self._save()
            return idx, track, token

    def resume_current(self) -> Optional[Tuple[int, Track, str, int]]:
        with self._lock:
            if not self.queue:
                return None
            if self.playlist_finished or not (0 <= self.current_index < len(self.queue)):
                res = self.start_from_beginning()
                if not res:
                    return None
                idx, track, token = res
                return idx, track, token, 0
            vid = self.queue[self.current_index]
            track = self._track_map().get(vid)
            if not track:
                return None
            token = self.make_token(self.current_index, vid)
            self.current_token = token
            self.is_playing = True
            self.last_played_at = time.time()
            offset = max(0, int(self.offset_ms))
            self._save()
            return self.current_index, track, token, offset

    def peek_next_after_token(self, token: str) -> Optional[Tuple[int, Track, str]]:
        with self._lock:
            if not self.queue:
                return None
            idx, vid = self.parse_token(token)
            if idx is None or not (0 <= idx < len(self.queue)) or self.queue[idx] != vid:
                if vid and vid in self.queue:
                    idx = self.queue.index(vid)
                else:
                    idx = self.current_index
            next_idx = idx + 1
            if next_idx >= len(self.queue):
                if not self.loop:
                    return None
                next_idx = 0
            next_vid = self.queue[next_idx]
            track = self._track_map().get(next_vid)
            if not track:
                return None
            next_token = self.make_token(next_idx, next_vid)
            return next_idx, track, next_token

    def advance(self, step: int = 1, allow_wrap: Optional[bool] = None) -> Optional[Tuple[int, Track, str]]:
        with self._lock:
            if not self.queue:
                return None
            wrap = self.loop if allow_wrap is None else allow_wrap
            next_idx = self.current_index + step
            if next_idx >= len(self.queue):
                if wrap:
                    next_idx = 0
                else:
                    self.playlist_finished = True
                    self.is_playing = False
                    self.offset_ms = 0
                    self._save()
                    return None
            elif next_idx < 0:
                next_idx = len(self.queue) - 1 if wrap else 0

            self.current_index = next_idx
            self.offset_ms = 0
            self.playlist_finished = False
            vid = self.queue[next_idx]
            track = self._track_map().get(vid)
            if not track:
                return None
            token = self.make_token(next_idx, vid)
            self.current_token = token
            self.is_playing = True
            self.last_played_at = time.time()
            self._save()
            return next_idx, track, token

    def mark_started(self, token: str, offset_ms: int = 0) -> None:
        with self._lock:
            idx, vid = self.parse_token(token)
            if idx is not None and 0 <= idx < len(self.queue) and self.queue[idx] == vid:
                self.current_index = idx
            elif vid and vid in self.queue:
                self.current_index = self.queue.index(vid)
            self.current_token = token
            self.offset_ms = max(0, int(offset_ms))
            self.is_playing = True
            self.playlist_finished = False
            self.consecutive_skips = 0
            self.last_played_at = time.time()
            self._save()

    def mark_stopped(self, token: str, offset_ms: int = 0) -> None:
        with self._lock:
            if token:
                self.current_token = token
            self.offset_ms = max(0, int(offset_ms))
            self.is_playing = False
            self._save()

    def mark_finished(self, token: str) -> None:
        with self._lock:
            idx, vid = self.parse_token(token)
            if idx is not None and idx == len(self.queue) - 1 and not self.loop:
                self.playlist_finished = True
                self.is_playing = False
                self.offset_ms = 0
                self.current_index = 0
            elif vid and self.queue and self.current_token == token:
                self.offset_ms = 0
            self._save()

    def set_shuffle(self, enabled: bool) -> None:
        with self._lock:
            current_id = self.current_video_id()
            self.shuffle = enabled
            self._build_queue(keep_current_id=current_id)
            self._save()

    def set_loop(self, enabled: bool) -> None:
        with self._lock:
            self.loop = enabled
            self._save()

    def record_skip(self) -> int:
        with self._lock:
            self.consecutive_skips += 1
            self._save()
            return self.consecutive_skips

    def snapshot(self) -> dict:
        with self._lock:
            cur = self.current_track()
            active = self.active_playlist()
            return {
                "default_playlist_name": self.default_playlist_name,
                "playlist_name": self.active_playlist_name,
                "playlist_title": (active.title or active.name) if active else "YouTube Playlist",
                "playlist_url": active.url if active else "",
                "track_count": len(active.tracks) if active else 0,
                "last_refreshed": active.last_refreshed if active else 0.0,
                "last_global_sync": self.last_global_sync,
                "last_error": active.last_error if active else "",
                "is_playing": self.is_playing,
                "playlist_finished": self.playlist_finished,
                "current_index": self.current_index,
                "current_track": cur.to_dict() if cur else None,
                "offset_ms": self.offset_ms,
                "shuffle": self.shuffle,
                "loop": self.loop,
                "tracks": [t.to_dict() for t in (active.tracks if active else [])],
                "playlists": [
                    {
                        "name": pl.name,
                        "url": pl.url,
                        "title": pl.title or pl.name,
                        "track_count": len(pl.tracks),
                        "last_refreshed": pl.last_refreshed,
                        "last_error": pl.last_error,
                        "is_default": pl.name == self.default_playlist_name,
                    }
                    for pl in self.playlists.values()
                ],
            }

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "default_playlist_name": self.default_playlist_name,
                "active_playlist_name": self.active_playlist_name,
                "last_global_sync": self.last_global_sync,
                "playlists": {k: v.to_dict() for k, v in self.playlists.items()},
                "queue": self.queue,
                "current_index": self.current_index,
                "current_token": self.current_token,
                "offset_ms": self.offset_ms,
                "is_playing": self.is_playing,
                "playlist_finished": self.playlist_finished,
                "shuffle": self.shuffle,
                "loop": self.loop,
                "consecutive_skips": self.consecutive_skips,
                "last_played_at": self.last_played_at,
            }
            tmp_path = self.path.with_suffix(".tmp")
            tmp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            tmp_path.replace(self.path)
        except Exception as exc:
            logger.warning("Could not persist state to %s: %s", self.path, exc)

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self.default_playlist_name = str(data.get("default_playlist_name") or self.default_playlist_name)
            self.active_playlist_name = str(data.get("active_playlist_name") or self.default_playlist_name)
            self.last_global_sync = float(data.get("last_global_sync") or 0.0)

            raw_playlists = data.get("playlists")
            if isinstance(raw_playlists, dict):
                self.playlists = {
                    str(k): CachedPlaylist.from_dict(v) for k, v in raw_playlists.items()
                }
            elif data.get("tracks"):
                # Backwards-compat migration from single-playlist state file
                key = self.default_playlist_name
                self.playlists[key] = CachedPlaylist(
                    name=key,
                    url=str(data.get("active_playlist_url") or ""),
                    title=str(data.get("playlist_title") or key),
                    tracks=[Track.from_dict(t) for t in data.get("tracks") or []],
                    last_refreshed=float(data.get("last_refreshed") or 0.0),
                    last_error=str(data.get("last_error") or ""),
                )

            self.queue = [str(x) for x in data.get("queue") or []]
            self.current_index = int(data.get("current_index") or 0)
            self.current_token = str(data.get("current_token") or "")
            self.offset_ms = int(data.get("offset_ms") or 0)
            self.is_playing = bool(data.get("is_playing") or False)
            self.playlist_finished = bool(data.get("playlist_finished") or False)
            self.shuffle = bool(data.get("shuffle", self.shuffle))
            self.loop = bool(data.get("loop", self.loop))
            self.consecutive_skips = int(data.get("consecutive_skips") or 0)
            self.last_played_at = float(data.get("last_played_at") or 0.0)
        except Exception as exc:
            logger.warning("Could not load state from %s: %s", self.path, exc)
