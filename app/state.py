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


@dataclass
class DeviceSession:
    """Independent playback state for one Echo device so multiple Echos never collide."""

    active_playlist_name: str
    queue: List[str] = field(default_factory=list)
    current_index: int = 0
    current_token: str = ""
    offset_ms: int = 0
    is_playing: bool = False
    playlist_finished: bool = False
    shuffle: bool = False
    loop: bool = False
    consecutive_skips: int = 0
    last_played_at: float = 0.0

    def to_dict(self) -> dict:
        return {
            "active_playlist_name": self.active_playlist_name,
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

    @classmethod
    def from_dict(cls, data: dict, fallback_playlist: str) -> "DeviceSession":
        return cls(
            active_playlist_name=str(data.get("active_playlist_name") or fallback_playlist),
            queue=[str(x) for x in data.get("queue") or []],
            current_index=int(data.get("current_index") or 0),
            current_token=str(data.get("current_token") or ""),
            offset_ms=int(data.get("offset_ms") or 0),
            is_playing=bool(data.get("is_playing") or False),
            playlist_finished=bool(data.get("playlist_finished") or False),
            shuffle=bool(data.get("shuffle") or False),
            loop=bool(data.get("loop") or False),
            consecutive_skips=int(data.get("consecutive_skips") or 0),
            last_played_at=float(data.get("last_played_at") or 0.0),
        )


class PlaybackState:
    """Thread-safe multi-playlist cache with independent per-Echo device sessions."""

    def __init__(
        self,
        state_file: str,
        default_shuffle: bool = False,
        default_loop: bool = False,
        default_playlist_name: str = "default",
    ):
        self.path = Path(state_file)
        self._lock = threading.RLock()

        self.default_shuffle = default_shuffle
        self.default_loop = default_loop
        self.default_playlist_name: str = normalize_playlist_name(default_playlist_name) or "default"
        self.playlists: Dict[str, CachedPlaylist] = {}
        self.devices: Dict[str, DeviceSession] = {}
        self.last_global_sync: float = 0.0

        self._load()

    def _session(self, device_id: str = "default") -> DeviceSession:
        key = (device_id or "default").strip() or "default"
        sess = self.devices.get(key)
        if sess is None:
            initial_pl = (
                self.default_playlist_name
                if self.default_playlist_name in self.playlists
                else next(iter(self.playlists), self.default_playlist_name)
            )
            sess = DeviceSession(
                active_playlist_name=initial_pl,
                shuffle=self.default_shuffle,
                loop=self.default_loop,
            )
            self.devices[key] = sess
        return sess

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

            if self.playlists:
                for sess in self.devices.values():
                    if sess.active_playlist_name not in self.playlists:
                        sess.active_playlist_name = (
                            self.default_playlist_name
                            if self.default_playlist_name in self.playlists
                            else next(iter(self.playlists))
                        )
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
            for sess in self.devices.values():
                if sess.active_playlist_name == key:
                    sess.active_playlist_name = self.default_playlist_name
                    sess.queue = []
                    sess.current_index = 0
                    sess.offset_ms = 0
                    sess.is_playing = False
            self._save()
            return True

    def list_playlists(self) -> List[CachedPlaylist]:
        with self._lock:
            return list(self.playlists.values())

    def get_playlist(self, name: Optional[str] = None, device_id: str = "default") -> Optional[CachedPlaylist]:
        with self._lock:
            if name:
                key = normalize_playlist_name(name)
                return self.playlists.get(key) or self.playlists.get(self.default_playlist_name)
            sess = self._session(device_id)
            return self.playlists.get(sess.active_playlist_name) or self.playlists.get(
                self.default_playlist_name
            )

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

            # Word-subset match (handles e.g. "bedroom monday" vs "monday bedroom")
            q_words = set(query.split())
            if q_words:
                for key, pl in self.playlists.items():
                    key_words = set(key.split())
                    if q_words == key_words:
                        return key
                for key, pl in self.playlists.items():
                    title_words = set(normalize_playlist_name(pl.title).split())
                    if title_words and q_words == title_words:
                        return key

            # Prefer the longest matching key/title substring so "monday two" beats "monday"
            best_key: Optional[str] = None
            best_score = 0
            for key, pl in self.playlists.items():
                title_norm = normalize_playlist_name(pl.title)
                if query in key or key in query:
                    score = len(key) if key in query else len(query)
                    if score > best_score:
                        best_score = score
                        best_key = key
                if title_norm and (query in title_norm or title_norm in query):
                    score = len(title_norm) if title_norm in query else len(query)
                    if score > best_score:
                        best_score = score
                        best_key = key

            return best_key

    def active_playlist(self, device_id: str = "default") -> Optional[CachedPlaylist]:
        with self._lock:
            return self.playlists.get(self._session(device_id).active_playlist_name)

    def active_playlist_name_for(self, device_id: str = "default") -> str:
        with self._lock:
            return self._session(device_id).active_playlist_name

    # Convenience properties mapped to default session (dashboard / tests)
    @property
    def active_playlist_name(self) -> str:
        return self._session("default").active_playlist_name

    @property
    def playlist_title(self) -> str:
        pl = self.active_playlist("default")
        return (pl.title or pl.name) if pl else "YouTube Playlist"

    def playlist_title_for(self, device_id: str = "default") -> str:
        pl = self.active_playlist(device_id)
        return (pl.title or pl.name) if pl else "YouTube Playlist"

    @property
    def tracks(self) -> List[Track]:
        pl = self.active_playlist("default")
        return pl.tracks if pl else []

    def tracks_for(self, device_id: str = "default") -> List[Track]:
        pl = self.active_playlist(device_id)
        return pl.tracks if pl else []

    @property
    def last_refreshed(self) -> float:
        pl = self.active_playlist("default")
        return pl.last_refreshed if pl else 0.0

    @property
    def last_error(self) -> str:
        pl = self.active_playlist("default")
        return pl.last_error if pl else ""

    @property
    def loop(self) -> bool:
        return self._session("default").loop

    def loop_for(self, device_id: str = "default") -> bool:
        return self._session(device_id).loop

    def playlist_finished_for(self, device_id: str = "default") -> bool:
        return self._session(device_id).playlist_finished

    def current_index_for(self, device_id: str = "default") -> int:
        return self._session(device_id).current_index

    def _track_map(self, device_id: str = "default") -> Dict[str, Track]:
        return {t.id: t for t in self.tracks_for(device_id)}

    def _build_queue_for(self, sess: DeviceSession, tracks: List[Track], keep_current_id: Optional[str] = None) -> None:
        ids = [t.id for t in tracks]
        if not ids:
            sess.queue = []
            sess.current_index = 0
            return

        if sess.shuffle:
            if keep_current_id and keep_current_id in ids:
                rest = [i for i in ids if i != keep_current_id]
                random.shuffle(rest)
                sess.queue = [keep_current_id] + rest
                sess.current_index = 0
            else:
                random.shuffle(ids)
                sess.queue = ids
                sess.current_index = 0
        else:
            sess.queue = ids
            if keep_current_id and keep_current_id in sess.queue:
                sess.current_index = sess.queue.index(keep_current_id)
            else:
                sess.current_index = min(max(sess.current_index, 0), len(sess.queue) - 1)

    def switch_active_playlist(self, name: str, device_id: str = "default") -> bool:
        key = normalize_playlist_name(name)
        with self._lock:
            if key not in self.playlists:
                return False
            sess = self._session(device_id)
            if sess.active_playlist_name != key or not sess.queue:
                sess.active_playlist_name = key
                sess.offset_ms = 0
                sess.playlist_finished = False
                sess.consecutive_skips = 0
                self._build_queue_for(sess, self.playlists[key].tracks, keep_current_id=None)
                self._save()
            return True

    def apply_playlist(
        self,
        data: PlaylistData,
        playlist_name: Optional[str] = None,
        reset_position: bool = False,
    ) -> Tuple[int, int]:
        """Store fetched tracks and update queues of ALL devices playing this playlist."""
        with self._lock:
            key = normalize_playlist_name(playlist_name or self.default_playlist_name)
            existing = self.playlists.get(key)
            old_ids = {t.id for t in existing.tracks} if existing else set()
            new_ids = {t.id for t in data.tracks}
            added = len(new_ids - old_ids)
            removed = len(old_ids - new_ids)

            self.playlists[key] = CachedPlaylist(
                name=key,
                url=data.url,
                title=data.title,
                tracks=list(data.tracks),
                last_refreshed=data.fetched_at,
                last_error="",
            )

            for sess in self.devices.values():
                if sess.active_playlist_name != key:
                    continue
                current_id = None
                if not reset_position and 0 <= sess.current_index < len(sess.queue):
                    current_id = sess.queue[sess.current_index]

                if reset_position:
                    sess.offset_ms = 0
                    sess.playlist_finished = False
                    sess.consecutive_skips = 0
                    self._build_queue_for(sess, data.tracks, keep_current_id=None)
                elif sess.shuffle:
                    kept = [vid for vid in sess.queue if vid in new_ids]
                    new_additions = [t.id for t in data.tracks if t.id not in set(kept)]
                    random.shuffle(new_additions)
                    sess.queue = kept + new_additions
                    if current_id and current_id in sess.queue:
                        sess.current_index = sess.queue.index(current_id)
                    elif sess.queue:
                        sess.current_index = min(sess.current_index, len(sess.queue) - 1)
                    else:
                        sess.current_index = 0
                else:
                    self._build_queue_for(sess, data.tracks, keep_current_id=current_id)

            self._save()
            return added, removed

    def mark_global_sync(self) -> None:
        with self._lock:
            self.last_global_sync = time.time()
            self._save()

    def set_error(self, message: str, playlist_name: Optional[str] = None) -> None:
        with self._lock:
            key = normalize_playlist_name(playlist_name or self.default_playlist_name)
            pl = self.playlists.get(key)
            if pl:
                pl.last_error = message
            self._save()

    # ------------------------------------------------------------------
    # Queue & playback control (per device_id)
    # ------------------------------------------------------------------

    def current_video_id(self, device_id: str = "default") -> Optional[str]:
        with self._lock:
            sess = self._session(device_id)
            if 0 <= sess.current_index < len(sess.queue):
                return sess.queue[sess.current_index]
            return None

    def get_track(self, video_id: Optional[str], device_id: str = "default") -> Optional[Track]:
        if not video_id:
            return None
        with self._lock:
            return self._track_map(device_id).get(video_id)

    def current_track(self, device_id: str = "default") -> Optional[Track]:
        with self._lock:
            return self.get_track(self.current_video_id(device_id), device_id)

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

    def start_from_beginning(self, device_id: str = "default") -> Optional[Tuple[int, Track, str]]:
        with self._lock:
            sess = self._session(device_id)
            tracks = self.tracks_for(device_id)
            if not tracks:
                return None
            self._build_queue_for(sess, tracks, keep_current_id=None)
            sess.current_index = 0
            sess.offset_ms = 0
            sess.playlist_finished = False
            sess.consecutive_skips = 0
            vid = sess.queue[0]
            track = {t.id: t for t in tracks}.get(vid)
            if not track:
                return None
            token = self.make_token(0, vid)
            sess.current_token = token
            sess.is_playing = True
            sess.last_played_at = time.time()
            self._save()
            return 0, track, token

    def start_latest(self, device_id: str = "default") -> Optional[Tuple[int, Track, str]]:
        with self._lock:
            sess = self._session(device_id)
            tracks = self.tracks_for(device_id)
            if not tracks:
                return None
            sess.queue = [t.id for t in tracks]
            idx = len(sess.queue) - 1
            sess.current_index = idx
            sess.offset_ms = 0
            sess.playlist_finished = False
            sess.consecutive_skips = 0
            vid = sess.queue[idx]
            track = {t.id: t for t in tracks}.get(vid)
            if not track:
                return None
            token = self.make_token(idx, vid)
            sess.current_token = token
            sess.is_playing = True
            sess.last_played_at = time.time()
            self._save()
            return idx, track, token

    def resume_current(self, device_id: str = "default") -> Optional[Tuple[int, Track, str, int]]:
        with self._lock:
            sess = self._session(device_id)
            if not sess.queue:
                return None
            if sess.playlist_finished or not (0 <= sess.current_index < len(sess.queue)):
                res = self.start_from_beginning(device_id)
                if not res:
                    return None
                idx, track, token = res
                return idx, track, token, 0
            vid = sess.queue[sess.current_index]
            track = self._track_map(device_id).get(vid)
            if not track:
                return None
            token = self.make_token(sess.current_index, vid)
            sess.current_token = token
            sess.is_playing = True
            sess.last_played_at = time.time()
            offset = max(0, int(sess.offset_ms))
            self._save()
            return sess.current_index, track, token, offset

    def peek_next_after_token(self, token: str, device_id: str = "default") -> Optional[Tuple[int, Track, str]]:
        with self._lock:
            sess = self._session(device_id)
            if not sess.queue:
                return None
            idx, vid = self.parse_token(token)
            if idx is None or not (0 <= idx < len(sess.queue)) or sess.queue[idx] != vid:
                if vid and vid in sess.queue:
                    idx = sess.queue.index(vid)
                else:
                    idx = sess.current_index
            next_idx = idx + 1
            if next_idx >= len(sess.queue):
                if not sess.loop:
                    return None
                next_idx = 0
            next_vid = sess.queue[next_idx]
            track = self._track_map(device_id).get(next_vid)
            if not track:
                return None
            next_token = self.make_token(next_idx, next_vid)
            return next_idx, track, next_token

    def advance(
        self,
        step: int = 1,
        allow_wrap: Optional[bool] = None,
        device_id: str = "default",
    ) -> Optional[Tuple[int, Track, str]]:
        with self._lock:
            sess = self._session(device_id)
            if not sess.queue:
                return None
            wrap = sess.loop if allow_wrap is None else allow_wrap
            next_idx = sess.current_index + step
            if next_idx >= len(sess.queue):
                if wrap:
                    next_idx = 0
                else:
                    sess.playlist_finished = True
                    sess.is_playing = False
                    sess.offset_ms = 0
                    self._save()
                    return None
            elif next_idx < 0:
                next_idx = len(sess.queue) - 1 if wrap else 0

            sess.current_index = next_idx
            sess.offset_ms = 0
            sess.playlist_finished = False
            vid = sess.queue[next_idx]
            track = self._track_map(device_id).get(vid)
            if not track:
                return None
            token = self.make_token(next_idx, vid)
            sess.current_token = token
            sess.is_playing = True
            sess.last_played_at = time.time()
            self._save()
            return next_idx, track, token

    def mark_started(self, token: str, offset_ms: int = 0, device_id: str = "default") -> None:
        with self._lock:
            sess = self._session(device_id)
            idx, vid = self.parse_token(token)
            if idx is not None and 0 <= idx < len(sess.queue) and sess.queue[idx] == vid:
                sess.current_index = idx
            elif vid and vid in sess.queue:
                sess.current_index = sess.queue.index(vid)
            sess.current_token = token
            sess.offset_ms = max(0, int(offset_ms))
            sess.is_playing = True
            sess.playlist_finished = False
            sess.consecutive_skips = 0
            sess.last_played_at = time.time()
            self._save()

    def mark_stopped(self, token: str, offset_ms: int = 0, device_id: str = "default") -> None:
        with self._lock:
            sess = self._session(device_id)
            if token:
                sess.current_token = token
            sess.offset_ms = max(0, int(offset_ms))
            sess.is_playing = False
            self._save()

    def mark_finished(self, token: str, device_id: str = "default") -> None:
        with self._lock:
            sess = self._session(device_id)
            idx, vid = self.parse_token(token)
            if idx is not None and idx == len(sess.queue) - 1 and not sess.loop:
                sess.playlist_finished = True
                sess.is_playing = False
                sess.offset_ms = 0
                sess.current_index = 0
            elif vid and sess.queue and sess.current_token == token:
                sess.offset_ms = 0
            self._save()

    def set_shuffle(self, enabled: bool, device_id: str = "default") -> None:
        with self._lock:
            sess = self._session(device_id)
            current_id = self.current_video_id(device_id)
            sess.shuffle = enabled
            self._build_queue_for(sess, self.tracks_for(device_id), keep_current_id=current_id)
            self._save()

    def set_loop(self, enabled: bool, device_id: str = "default") -> None:
        with self._lock:
            sess = self._session(device_id)
            sess.loop = enabled
            self._save()

    def record_skip(self, device_id: str = "default") -> int:
        with self._lock:
            sess = self._session(device_id)
            sess.consecutive_skips += 1
            self._save()
            return sess.consecutive_skips

    def snapshot(self) -> dict:
        with self._lock:
            # Show most recently active device session in top-level summary
            latest_id = "default"
            latest_ts = -1.0
            for did, sess in self.devices.items():
                if sess.last_played_at > latest_ts:
                    latest_ts = sess.last_played_at
                    latest_id = did
            sess = self._session(latest_id)
            cur = self.current_track(latest_id)
            active = self.active_playlist(latest_id)
            return {
                "default_playlist_name": self.default_playlist_name,
                "playlist_name": sess.active_playlist_name,
                "playlist_title": (active.title or active.name) if active else "YouTube Playlist",
                "playlist_url": active.url if active else "",
                "track_count": len(active.tracks) if active else 0,
                "last_refreshed": active.last_refreshed if active else 0.0,
                "last_global_sync": self.last_global_sync,
                "last_error": active.last_error if active else "",
                "is_playing": sess.is_playing,
                "playlist_finished": sess.playlist_finished,
                "current_index": sess.current_index,
                "current_track": cur.to_dict() if cur else None,
                "offset_ms": sess.offset_ms,
                "shuffle": sess.shuffle,
                "loop": sess.loop,
                "device_count": len(self.devices),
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
                "last_global_sync": self.last_global_sync,
                "playlists": {k: v.to_dict() for k, v in self.playlists.items()},
                "devices": {k: v.to_dict() for k, v in self.devices.items()},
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
            self.last_global_sync = float(data.get("last_global_sync") or 0.0)

            raw_playlists = data.get("playlists")
            if isinstance(raw_playlists, dict):
                self.playlists = {
                    str(k): CachedPlaylist.from_dict(v) for k, v in raw_playlists.items()
                }
            elif data.get("tracks"):
                key = self.default_playlist_name
                self.playlists[key] = CachedPlaylist(
                    name=key,
                    url=str(data.get("active_playlist_url") or ""),
                    title=str(data.get("playlist_title") or key),
                    tracks=[Track.from_dict(t) for t in data.get("tracks") or []],
                    last_refreshed=float(data.get("last_refreshed") or 0.0),
                    last_error=str(data.get("last_error") or ""),
                )

            raw_devices = data.get("devices")
            if isinstance(raw_devices, dict):
                self.devices = {
                    str(k): DeviceSession.from_dict(v, self.default_playlist_name)
                    for k, v in raw_devices.items()
                }
            elif data.get("queue"):
                # Migrate legacy single-session state file
                self.devices["default"] = DeviceSession.from_dict(data, self.default_playlist_name)
        except Exception as exc:
            logger.warning("Could not load state from %s: %s", self.path, exc)
