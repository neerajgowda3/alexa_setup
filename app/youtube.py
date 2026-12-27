from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional
from urllib.parse import parse_qs, urlparse

import yt_dlp

logger = logging.getLogger(__name__)

_SKIP_TITLES = {
    "[deleted video]",
    "[private video]",
    "deleted video",
    "private video",
}

_PLAYLIST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{10,}$")
_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,20}$")


def normalize_playlist_url(raw_url: str) -> str:
    """Normalize any YouTube / YouTube Music playlist URL (or raw playlist ID)."""
    value = (raw_url or "").strip()
    if not value:
        raise ValueError("YOUTUBE_PLAYLIST_URL is empty.")

    if _PLAYLIST_ID_RE.match(value) and "://" not in value:
        return f"https://www.youtube.com/playlist?list={value}"

    parsed = urlparse(value)
    qs = parse_qs(parsed.query)
    if "list" in qs and qs["list"]:
        list_id = qs["list"][0].strip()
        if list_id:
            return f"https://www.youtube.com/playlist?list={list_id}"

    return value


def is_valid_video_id(video_id: str) -> bool:
    return bool(_VIDEO_ID_RE.match(video_id or ""))


@dataclass
class Track:
    id: str
    title: str
    duration: Optional[int] = None
    uploader: str = ""

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "title": self.title,
            "duration": self.duration,
            "uploader": self.uploader,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Track":
        return cls(
            id=str(data["id"]),
            title=str(data.get("title") or "Untitled track"),
            duration=data.get("duration"),
            uploader=str(data.get("uploader") or ""),
        )


@dataclass
class PlaylistData:
    url: str
    title: str
    tracks: List[Track]
    fetched_at: float


@dataclass
class ResolvedStream:
    video_id: str
    url: str
    content_type: str
    headers: Dict[str, str] = field(default_factory=dict)
    resolved_at: float = field(default_factory=time.time)
    title: str = ""
    filesize: Optional[int] = None


class YouTubeService:
    """Fetches YouTube playlists and resolves direct audio stream URLs via yt-dlp."""

    def __init__(self, cookies_path: Optional[str] = None, cache_ttl_seconds: int = 5400):
        self.cookies_path = cookies_path
        self.cache_ttl_seconds = cache_ttl_seconds
        self._stream_cache: Dict[str, ResolvedStream] = {}
        self._locks: Dict[str, asyncio.Lock] = {}

    def _base_ydl_opts(self) -> dict:
        opts: dict = {
            "quiet": True,
            "no_warnings": True,
            "nocheckcertificate": False,
            "geo_bypass": True,
            "socket_timeout": 15,
            "retries": 2,
        }
        if self.cookies_path:
            opts["cookiefile"] = self.cookies_path
        return opts

    def _fetch_playlist_sync(self, playlist_url: str, newest_first: bool = False) -> PlaylistData:
        url = normalize_playlist_url(playlist_url)
        opts = self._base_ydl_opts()
        opts.update(
            {
                "extract_flat": "in_playlist",
                "skip_download": True,
                "ignoreerrors": True,
            }
        )

        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)

        if not info:
            raise RuntimeError("Could not read playlist metadata from YouTube.")

        title = str(info.get("title") or "YouTube Playlist")
        entries = info.get("entries") or []

        tracks: List[Track] = []
        seen_ids = set()
        for entry in entries:
            if not entry or not isinstance(entry, dict):
                continue
            vid = str(entry.get("id") or "").strip()
            raw_title = str(entry.get("title") or "").strip()
            if not is_valid_video_id(vid):
                continue
            if raw_title.lower() in _SKIP_TITLES:
                continue
            if not raw_title and entry.get("duration") is None:
                continue
            availability = str(entry.get("availability") or "").lower()
            if availability in {"private", "needs_auth", "subscriber_only"}:
                continue
            if vid in seen_ids:
                continue
            seen_ids.add(vid)
            tracks.append(
                Track(
                    id=vid,
                    title=raw_title or f"Track {vid}",
                    duration=entry.get("duration"),
                    uploader=str(entry.get("uploader") or entry.get("channel") or ""),
                )
            )

        if newest_first:
            tracks.reverse()

        logger.info("Fetched playlist '%s': %d playable tracks", title, len(tracks))
        return PlaylistData(url=url, title=title, tracks=tracks, fetched_at=time.time())

    async def fetch_playlist(self, playlist_url: str, newest_first: bool = False) -> PlaylistData:
        return await asyncio.to_thread(self._fetch_playlist_sync, playlist_url, newest_first)

    def _resolve_stream_sync(self, video_id: str) -> ResolvedStream:
        watch_url = f"https://www.youtube.com/watch?v={video_id}"
        opts = self._base_ydl_opts()
        # Prefer native Alexa AudioPlayer formats: AAC-LC inside MP4 container (itag 140 / m4a).
        opts.update(
            {
                "format": "140/bestaudio[ext=m4a]/bestaudio[acodec^=mp4a]/bestaudio",
                "skip_download": True,
                "noplaylist": True,
            }
        )

        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(watch_url, download=False)

        if not info:
            raise RuntimeError(f"Could not extract audio stream for {video_id}")

        stream_url = info.get("url")
        if not stream_url:
            raise RuntimeError(f"No direct audio URL returned for {video_id}")

        ext = str(info.get("ext") or "m4a").lower()
        acodec = str(info.get("acodec") or "").lower()
        if ext in {"m4a", "mp4"} or acodec.startswith("mp4a"):
            content_type = "audio/mp4"
        elif ext == "mp3":
            content_type = "audio/mpeg"
        elif ext == "webm":
            content_type = "audio/webm"
        else:
            content_type = "audio/mp4"

        raw_headers = info.get("http_headers") or {}
        headers: Dict[str, str] = {}
        for k, v in raw_headers.items():
            if k.lower() in {"user-agent", "accept-language", "referer", "origin"} and v:
                headers[k] = str(v)

        filesize = info.get("filesize") or info.get("filesize_approx")
        if filesize is not None:
            try:
                filesize = int(filesize)
            except (TypeError, ValueError):
                filesize = None
        if not filesize:
            # Extract exact byte length from googlevideo's clen query param if present
            clen_vals = parse_qs(urlparse(stream_url).query).get("clen")
            if clen_vals:
                try:
                    filesize = int(clen_vals[0])
                except ValueError:
                    filesize = None

        return ResolvedStream(
            video_id=video_id,
            url=stream_url,
            content_type=content_type,
            headers=headers,
            resolved_at=time.time(),
            title=str(info.get("title") or video_id),
            filesize=filesize,
        )

    async def resolve_audio_stream(
        self, video_id: str, force_refresh: bool = False
    ) -> ResolvedStream:
        if not is_valid_video_id(video_id):
            raise ValueError(f"Invalid YouTube video ID: {video_id}")

        lock = self._locks.setdefault(video_id, asyncio.Lock())
        async with lock:
            cached = self._stream_cache.get(video_id)
            if (
                not force_refresh
                and cached is not None
                and (time.time() - cached.resolved_at) < self.cache_ttl_seconds
            ):
                return cached

            resolved = await asyncio.to_thread(self._resolve_stream_sync, video_id)
            self._stream_cache[video_id] = resolved
            logger.info(
                "Resolved stream for %s (%s, %s)",
                video_id,
                resolved.title,
                resolved.content_type,
            )
            return resolved

    def invalidate_stream(self, video_id: str) -> None:
        self._stream_cache.pop(video_id, None)
