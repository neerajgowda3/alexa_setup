from __future__ import annotations

import base64
import datetime as dt
import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Optional, Tuple
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

load_dotenv()


def _parse_bool(value: Optional[str], default: bool) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _parse_int(value: Optional[str], default: int) -> int:
    if value is None or value.strip() == "":
        return default
    try:
        return int(value.strip())
    except ValueError:
        return default


def parse_sync_time(raw: Optional[str], default: str = "23:00") -> Tuple[int, int]:
    value = (raw or default).strip()
    parts = value.split(":")
    try:
        hour = int(parts[0])
        minute = int(parts[1]) if len(parts) > 1 else 0
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return hour, minute
    except (ValueError, IndexError):
        pass
    return 23, 0


def get_timezone(tz_name: str) -> dt.tzinfo:
    try:
        return ZoneInfo(tz_name)
    except Exception:
        if tz_name.lower() in {"asia/kolkata", "asia/calcutta", "ist"}:
            return dt.timezone(dt.timedelta(hours=5, minutes=30), name="IST")
        return dt.timezone.utc


def seconds_until_next_sync(hour: int, minute: int, tz: dt.tzinfo, now: Optional[dt.datetime] = None) -> Tuple[float, dt.datetime]:
    """Return (seconds_remaining, next_sync_datetime) in the configured timezone."""
    current = now.astimezone(tz) if now else dt.datetime.now(tz)
    target = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= current:
        target = target + dt.timedelta(days=1)
    return max(1.0, (target - current).total_seconds()), target


def _parse_extra_playlists(raw: Optional[str]) -> Dict[str, str]:
    if not raw or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return {
                str(k).strip().lower(): str(v).strip()
                for k, v in parsed.items()
                if str(k).strip() and str(v).strip()
            }
    except json.JSONDecodeError:
        pass
    return {}


def _resolve_cookies_path(file_path: str, b64_content: str) -> Optional[str]:
    if file_path and Path(file_path).is_file():
        return file_path
    if b64_content and b64_content.strip():
        try:
            decoded = base64.b64decode(b64_content.strip())
            cookies_dir = Path(tempfile.gettempdir()) / "alexa_yt"
            cookies_dir.mkdir(parents=True, exist_ok=True)
            out_path = cookies_dir / "cookies.txt"
            out_path.write_bytes(decoded)
            return str(out_path)
        except Exception:
            return None
    return None


@dataclass
class Settings:
    youtube_playlist_url: str
    default_playlist_name: str
    public_base_url: str
    alexa_skill_id: str
    verify_alexa_signature: bool
    daily_sync_time: str
    timezone_name: str
    shuffle_by_default: bool
    loop_by_default: bool
    launch_mode: str
    announce_on_launch: bool
    newest_first: bool
    cookies_path: Optional[str]
    extra_playlists: Dict[str, str] = field(default_factory=dict)
    admin_token: str = ""
    state_file: str = "data/state.json"
    port: int = 8000
    stream_cache_ttl_seconds: int = 60 * 90  # 90 minutes (googlevideo URLs last ~6h)
    max_consecutive_skips: int = 3


def load_settings() -> Settings:
    public_base = (
        os.getenv("PUBLIC_BASE_URL")
        or os.getenv("RENDER_EXTERNAL_URL")
        or os.getenv("RAILWAY_PUBLIC_DOMAIN")
        or ""
    ).strip()
    if public_base and not public_base.startswith(("http://", "https://")):
        public_base = f"https://{public_base}"
    public_base = public_base.rstrip("/")

    launch_mode = (os.getenv("LAUNCH_MODE") or "restart").strip().lower()
    if launch_mode not in {"restart", "continue"}:
        launch_mode = "restart"

    sync_h, sync_m = parse_sync_time(os.getenv("DAILY_SYNC_TIME"), "23:00")
    tz_name = (os.getenv("TIMEZONE") or "Asia/Kolkata").strip()
    default_name = (os.getenv("DEFAULT_PLAYLIST_NAME") or "default").strip().lower()

    return Settings(
        youtube_playlist_url=(os.getenv("YOUTUBE_PLAYLIST_URL") or "").strip(),
        default_playlist_name=default_name or "default",
        public_base_url=public_base,
        alexa_skill_id=(os.getenv("ALEXA_SKILL_ID") or "").strip(),
        verify_alexa_signature=_parse_bool(os.getenv("VERIFY_ALEXA_SIGNATURE"), True),
        daily_sync_time=f"{sync_h:02d}:{sync_m:02d}",
        timezone_name=tz_name,
        shuffle_by_default=_parse_bool(os.getenv("SHUFFLE_BY_DEFAULT"), False),
        loop_by_default=_parse_bool(os.getenv("LOOP_BY_DEFAULT"), False),
        launch_mode=launch_mode,
        announce_on_launch=_parse_bool(os.getenv("ANNOUNCE_ON_LAUNCH"), True),
        newest_first=_parse_bool(os.getenv("NEWEST_FIRST"), False),
        cookies_path=_resolve_cookies_path(
            (os.getenv("YT_COOKIES_FILE") or "").strip(),
            (os.getenv("YT_COOKIES_B64") or "").strip(),
        ),
        extra_playlists=_parse_extra_playlists(os.getenv("EXTRA_PLAYLISTS_JSON")),
        admin_token=(os.getenv("ADMIN_TOKEN") or "").strip(),
        state_file=(os.getenv("STATE_FILE") or "data/state.json").strip(),
        port=_parse_int(os.getenv("PORT"), 8000),
    )
