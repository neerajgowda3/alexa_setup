from __future__ import annotations

import asyncio
import datetime as dt
import html
import logging
from contextlib import asynccontextmanager
from typing import AsyncIterator, Optional
from urllib.parse import quote

import httpx
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel

from .alexa import AlexaSkillHandler
from .config import get_timezone, load_settings, parse_sync_time, seconds_until_next_sync
from .state import PlaybackState
from .verify import verify_alexa_request
from .youtube import YouTubeService, is_valid_video_id, normalize_playlist_url

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("alexa_yt")

settings = load_settings()
sync_hour, sync_minute = parse_sync_time(settings.daily_sync_time, "23:00")
sync_tz = get_timezone(settings.timezone_name)

youtube = YouTubeService(
    cookies_path=settings.cookies_path,
    cache_ttl_seconds=settings.stream_cache_ttl_seconds,
)
state = PlaybackState(
    state_file=settings.state_file,
    default_shuffle=settings.shuffle_by_default,
    default_loop=settings.loop_by_default,
    default_playlist_name=settings.default_playlist_name,
)
state.seed_playlists(settings.youtube_playlist_url, settings.extra_playlists)

_refresh_lock = asyncio.Lock()


class AddPlaylistRequest(BaseModel):
    name: str
    url: str
    set_default: bool = False


def _require_admin(x_admin_token: Optional[str]) -> None:
    if settings.admin_token and x_admin_token != settings.admin_token:
        raise HTTPException(status_code=403, detail="Invalid admin token")


async def refresh_playlist(playlist_name: Optional[str] = None, reset_position: bool = False) -> bool:
    pl = state.get_playlist(playlist_name)
    if not pl or not pl.url or "REPLACE_WITH_YOUR_PLAYLIST_ID" in pl.url:
        if pl:
            state.set_error("Set a valid YouTube playlist URL.", pl.name)
        return False

    async with _refresh_lock:
        try:
            data = await youtube.fetch_playlist(pl.url, newest_first=settings.newest_first)
            added, removed = state.apply_playlist(
                data,
                playlist_name=pl.name,
                reset_position=reset_position,
            )
            logger.info(
                "Playlist [%s] '%s' synced (%d tracks, +%d / -%d)",
                pl.name,
                data.title,
                len(data.tracks),
                added,
                removed,
            )
            return True
        except Exception as exc:
            logger.exception("Playlist [%s] refresh failed: %s", pl.name, exc)
            state.set_error(str(exc), pl.name)
            return False


async def refresh_all_playlists() -> dict:
    results = {}
    for pl in state.list_playlists():
        ok = await refresh_playlist(pl.name, False)
        results[pl.name] = ok
    state.mark_global_sync()
    logger.info("Daily sync completed for %d playlist(s): %s", len(results), results)
    return results


alexa_handler = AlexaSkillHandler(
    settings=settings,
    state=state,
    refresh_playlist_fn=refresh_playlist,
)


async def _daily_sync_loop() -> None:
    """Sync any uncached playlists once on startup, then once every day at DAILY_SYNC_TIME."""
    uncached = [pl.name for pl in state.list_playlists() if not pl.tracks]
    if uncached:
        logger.info("Initial load for uncached playlist(s): %s", uncached)
        for name in uncached:
            await refresh_playlist(name, False)
        state.mark_global_sync()

    while True:
        wait_secs, next_dt = seconds_until_next_sync(sync_hour, sync_minute, sync_tz)
        logger.info(
            "Next scheduled daily sync: %s (in %.1f hours)",
            next_dt.strftime("%Y-%m-%d %H:%M:%S %Z"),
            wait_secs / 3600.0,
        )
        await asyncio.sleep(wait_secs)
        try:
            await refresh_all_playlists()
        except Exception as exc:
            logger.warning("Scheduled daily sync error: %s", exc)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    task = asyncio.create_task(_daily_sync_loop())
    try:
        yield
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


app = FastAPI(title="Alexa YouTube Playlist Relay", lifespan=lifespan)


def _public_base_url(request: Request) -> str:
    if settings.public_base_url:
        return settings.public_base_url
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme or "https"
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc
    return f"{proto}://{host}".rstrip("/")


def _format_ts(ts: float) -> str:
    if not ts:
        return "Never"
    return dt.datetime.fromtimestamp(ts, tz=sync_tz).strftime("%d %b %Y, %I:%M %p %Z")


def _next_sync_label() -> str:
    _, next_dt = seconds_until_next_sync(sync_hour, sync_minute, sync_tz)
    return next_dt.strftime("%d %b %Y, %I:%M %p %Z")


@app.get("/health")
async def health() -> dict:
    snap = state.snapshot()
    return {
        "status": "ok",
        "playlists": len(snap["playlists"]),
        "active_playlist": snap["playlist_name"],
        "tracks": snap["track_count"],
        "last_global_sync": snap["last_global_sync"],
        "daily_sync_time": settings.daily_sync_time,
        "timezone": settings.timezone_name,
        "next_sync": _next_sync_label(),
        "has_error": any(p["last_error"] for p in snap["playlists"]),
    }


@app.get("/api/status")
async def api_status(request: Request) -> dict:
    snap = state.snapshot()
    base = _public_base_url(request)
    snap["public_base_url"] = base
    snap["alexa_endpoint"] = f"{base}/alexa"
    snap["daily_sync_time"] = settings.daily_sync_time
    snap["timezone"] = settings.timezone_name
    snap["next_sync"] = _next_sync_label()
    snap["signature_verification"] = settings.verify_alexa_signature
    return snap


@app.post("/api/refresh")
async def api_refresh(
    name: Optional[str] = None,
    x_admin_token: Optional[str] = Header(default=None),
) -> JSONResponse:
    _require_admin(x_admin_token)
    if name:
        ok = await refresh_playlist(name, False)
        pl = state.get_playlist(name)
        return JSONResponse(
            status_code=200 if ok else 502,
            content={
                "ok": ok,
                "playlist": name,
                "track_count": len(pl.tracks) if pl else 0,
                "last_error": pl.last_error if pl else "",
            },
        )
    results = await refresh_all_playlists()
    all_ok = all(results.values()) if results else False
    return JSONResponse(
        status_code=200 if all_ok else 502,
        content={"ok": all_ok, "results": results},
    )


@app.post("/api/playlists")
async def api_add_playlist(
    body: AddPlaylistRequest,
    x_admin_token: Optional[str] = Header(default=None),
) -> JSONResponse:
    _require_admin(x_admin_token)
    try:
        normalized_url = normalize_playlist_url(body.url)
        pl = state.register_playlist(body.name, normalized_url, set_default=body.set_default)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    ok = await refresh_playlist(pl.name, False)
    updated = state.get_playlist(pl.name)
    return JSONResponse(
        status_code=200 if ok else 502,
        content={
            "ok": ok,
            "name": pl.name,
            "title": updated.title if updated else pl.name,
            "track_count": len(updated.tracks) if updated else 0,
            "last_error": updated.last_error if updated else "",
        },
    )


@app.delete("/api/playlists/{name}")
async def api_delete_playlist(
    name: str,
    x_admin_token: Optional[str] = Header(default=None),
) -> dict:
    _require_admin(x_admin_token)
    removed = state.remove_playlist(name)
    if not removed:
        raise HTTPException(status_code=404, detail="Playlist not found")
    return {"ok": True, "removed": name}


@app.post("/api/test-alexa/{name}")
async def api_test_alexa(name: str, request: Request) -> dict:
    """Dry-run what Alexa will receive when a routine plays this playlist (no signature needed)."""
    base = _public_base_url(request)
    if name == state.default_playlist_name:
        payload = {"request": {"type": "LaunchRequest"}}
    else:
        payload = {
            "request": {
                "type": "IntentRequest",
                "intent": {
                    "name": "PlayPlaylistIntent",
                    "slots": {"playlistName": {"name": "playlistName", "value": name}},
                },
            }
        }
    return await alexa_handler.handle(payload, base)


@app.post("/alexa")
async def alexa_endpoint(request: Request) -> JSONResponse:
    raw_body = await request.body()
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")

    if settings.verify_alexa_signature:
        try:
            await verify_alexa_request(
                raw_body=raw_body,
                headers=dict(request.headers),
                payload=payload,
                expected_skill_id=settings.alexa_skill_id,
            )
        except Exception as exc:
            logger.warning("Rejected Alexa request: %s", exc)
            raise HTTPException(status_code=400, detail=str(exc))

    base_url = _public_base_url(request)
    response_payload = await alexa_handler.handle(payload, base_url)
    return JSONResponse(content=response_payload)


_UPSTREAM_CHUNK_BYTES = 512 * 1024  # 512 KB chunks bypass YouTube's single-GET throttling (~8 KB/s -> 500+ KB/s)


def _parse_range_header(range_header: Optional[str], total_size: int) -> tuple[int, int, bool]:
    """Parse HTTP Range header -> (start, end_inclusive, is_partial)."""
    if not range_header or not range_header.strip().lower().startswith("bytes="):
        return 0, total_size - 1, False
    spec = range_header.strip()[6:].split(",", 1)[0].strip()
    if "-" not in spec:
        return 0, total_size - 1, False
    start_s, end_s = spec.split("-", 1)
    start_s, end_s = start_s.strip(), end_s.strip()
    try:
        if not start_s and end_s:
            # Suffix range: bytes=-N
            suffix = int(end_s)
            start = max(0, total_size - suffix)
            return start, total_size - 1, True
        start = int(start_s) if start_s else 0
        end = int(end_s) if end_s else (total_size - 1)
        start = max(0, min(start, total_size - 1))
        end = max(start, min(end, total_size - 1))
        return start, end, True
    except ValueError:
        return 0, total_size - 1, False


async def _probe_total_size(client: httpx.AsyncClient, video_id: str) -> tuple[int, str]:
    """Return (total_size_bytes, content_type), probing byte 0-0 only if clen is missing."""
    for attempt in range(2):
        resolved = await youtube.resolve_audio_stream(video_id, force_refresh=(attempt == 1))
        if resolved.filesize and resolved.filesize > 0:
            return resolved.filesize, resolved.content_type
        headers = dict(resolved.headers)
        headers["Range"] = "bytes=0-0"
        headers["Accept-Encoding"] = "identity"
        resp = await client.get(resolved.url, headers=headers)
        if resp.status_code in {403, 410} and attempt == 0:
            youtube.invalidate_stream(video_id)
            continue
        cr = resp.headers.get("content-range") or ""
        if "/" in cr:
            total_str = cr.rsplit("/", 1)[-1].strip()
            if total_str.isdigit():
                resolved.filesize = int(total_str)
                return resolved.filesize, resp.headers.get("content-type") or resolved.content_type
        cl = resp.headers.get("content-length") or ""
        if cl.isdigit():
            return int(cl), resp.headers.get("content-type") or resolved.content_type
        raise HTTPException(status_code=502, detail=f"Could not determine stream size (HTTP {resp.status_code})")
    raise HTTPException(status_code=502, detail="Could not resolve YouTube audio stream.")


@app.api_route("/stream/{video_id}", methods=["GET", "HEAD"])
async def stream_audio(video_id: str, request: Request) -> Response:
    if not is_valid_video_id(video_id):
        raise HTTPException(status_code=400, detail="Invalid video ID")

    client = httpx.AsyncClient(
        follow_redirects=True,
        timeout=httpx.Timeout(connect=10.0, read=30.0, write=30.0, pool=10.0),
    )
    try:
        total_size, content_type = await _probe_total_size(client, video_id)
    except HTTPException:
        await client.aclose()
        raise
    except Exception as exc:
        await client.aclose()
        logger.error("Stream extraction failed for %s: %s", video_id, exc)
        raise HTTPException(status_code=502, detail=f"Stream error: {exc}")

    start, end, is_partial = _parse_range_header(request.headers.get("range"), total_size)
    length = (end - start) + 1
    status_code = 206 if is_partial else 200

    out_headers = {
        "Content-Type": content_type,
        "Accept-Ranges": "bytes",
        "Content-Length": str(length),
        "Cache-Control": "no-store",
    }
    if is_partial:
        out_headers["Content-Range"] = f"bytes {start}-{end}/{total_size}"

    if request.method == "HEAD":
        await client.aclose()
        return Response(status_code=status_code, headers=out_headers)

    async def body_iterator() -> AsyncIterator[bytes]:
        pos = start
        try:
            while pos <= end:
                chunk_end = min(pos + _UPSTREAM_CHUNK_BYTES - 1, end)
                delivered = False
                for attempt in range(2):
                    resolved = await youtube.resolve_audio_stream(video_id, force_refresh=(attempt == 1))
                    headers = dict(resolved.headers)
                    headers["Range"] = f"bytes={pos}-{chunk_end}"
                    headers["Accept-Encoding"] = "identity"
                    async with client.stream("GET", resolved.url, headers=headers) as upstream:
                        if upstream.status_code in {403, 410} and attempt == 0:
                            youtube.invalidate_stream(video_id)
                            logger.info("Got %d for %s at byte %d; re-resolving", upstream.status_code, video_id, pos)
                            continue
                        if upstream.status_code >= 400:
                            logger.error("Upstream %d for %s at %d-%d", upstream.status_code, video_id, pos, chunk_end)
                            return
                        chunk_bytes = 0
                        async for data in upstream.aiter_bytes(chunk_size=64 * 1024):
                            chunk_bytes += len(data)
                            yield data
                        if chunk_bytes == 0:
                            return
                        pos += chunk_bytes
                        delivered = True
                        break
                if not delivered:
                    return
        except Exception as exc:
            logger.warning("Stream interrupted for %s at byte %d: %s", video_id, pos, exc)
        finally:
            await client.aclose()

    return StreamingResponse(
        body_iterator(),
        status_code=status_code,
        headers=out_headers,
    )


def _format_duration(seconds: Optional[int]) -> str:
    if not seconds:
        return "--:--"
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


@app.get("/", response_class=HTMLResponse)
async def dashboard(request: Request, playlist: Optional[str] = None) -> HTMLResponse:
    snap = state.snapshot()
    base_url = _public_base_url(request)
    endpoint = f"{base_url}/alexa"

    selected = state.get_playlist(playlist) if playlist else state.active_playlist()
    sel_name = selected.name if selected else snap["playlist_name"]
    sel_title = (selected.title or selected.name) if selected else snap["playlist_title"]
    sel_tracks = selected.tracks if selected else []
    sel_err = selected.last_error if selected else ""

    playlist_rows = []
    for p in snap["playlists"]:
        is_sel = p["name"] == sel_name
        cmd = (
            "open my youtube playlist"
            if p["is_default"]
            else f"ask my youtube playlist to play {p['name']} playlist"
        )
        badge = " <span class='tag'>default</span>" if p["is_default"] else ""
        status_txt = f"<span class='bad'>Error</span>" if p["last_error"] else f"<span class='ok'>{p['track_count']} songs</span>"
        playlist_rows.append(
            f"<tr class='{'active' if is_sel else ''}'>"
            f"<td><a href='/?playlist={quote(p['name'])}'>{html.escape(p['name'])}</a>{badge}<div class='muted'>{html.escape(p['title'])}</div></td>"
            f"<td>{status_txt}</td>"
            f"<td><code>{html.escape(cmd)}</code></td>"
            f"<td class='actions'>"
            f"<button class='sm' onclick=\"simulateAlexa('{html.escape(p['name'])}')\">Check Alexa</button> "
            f"<button class='sm danger' onclick=\"deletePlaylist('{html.escape(p['name'])}')\">Remove</button>"
            f"</td></tr>"
        )
    pl_table = "\n".join(playlist_rows) if playlist_rows else "<tr><td colspan='4' class='muted'>No playlists added yet.</td></tr>"

    track_rows = []
    for idx, t in enumerate(sel_tracks, start=1):
        safe_title = html.escape(t.title).replace("'", "")
        track_rows.append(
            f"<tr>"
            f"<td>{idx}</td>"
            f"<td>{html.escape(t.title)}</td>"
            f"<td>{_format_duration(t.duration)}</td>"
            f"<td><button class='sm' onclick=\"testPlay('{html.escape(t.id)}', '{safe_title}')\">Test</button></td>"
            f"</tr>"
        )
    table_body = "\n".join(track_rows) if track_rows else "<tr><td colspan='4' class='muted'>No songs loaded yet.</td></tr>"

    err_html = (
        f"<div class='err'><strong>Error ({html.escape(sel_name)}):</strong> {html.escape(sel_err)}</div>"
        if sel_err
        else ""
    )

    page = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>Alexa YouTube Playlist Relay</title>
  <style>
    body {{ font-family: system-ui, -apple-system, sans-serif; background: #0f172a; color: #e2e8f0; margin: 0; padding: 24px; }}
    .wrap {{ max-width: 960px; margin: 0 auto; }}
    .card {{ background: #1e293b; border: 1px solid #334155; border-radius: 12px; padding: 18px 20px; margin-bottom: 18px; }}
    h1 {{ margin: 0 0 4px; font-size: 22px; }}
    h2 {{ margin: 0 0 10px; font-size: 16px; }}
    .muted {{ color: #94a3b8; font-size: 12px; }}
    a {{ color: #7dd3fc; text-decoration: none; font-weight: 600; }}
    .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); gap: 12px; margin-top: 12px; }}
    .stat {{ background: #0f172a; border-radius: 8px; padding: 10px 12px; }}
    .stat b {{ display: block; font-size: 14px; margin-top: 3px; }}
    code {{ background: #0f172a; padding: 2px 6px; border-radius: 5px; color: #38bdf8; word-break: break-all; font-size: 12px; }}
    button {{ background: #2563eb; color: #fff; border: 0; border-radius: 6px; padding: 8px 14px; cursor: pointer; font-weight: 600; }}
    button:hover {{ background: #1d4ed8; }}
    button.sm {{ padding: 4px 10px; font-size: 12px; }}
    button.danger {{ background: #991b1b; }}
    button.danger:hover {{ background: #7f1d1d; }}
    input {{ background: #0f172a; color: #e2e8f0; border: 1px solid #334155; border-radius: 6px; padding: 8px 10px; font-size: 13px; }}
    .form-row {{ display: flex; gap: 8px; flex-wrap: wrap; margin-top: 10px; }}
    .form-row input.name {{ width: 160px; }}
    .form-row input.url {{ flex: 1; min-width: 240px; }}
    .err {{ background: #7f1d1d; border: 1px solid #ef4444; border-radius: 8px; padding: 10px 12px; margin-bottom: 16px; }}
    .ok {{ color: #4ade80; font-weight: 600; }}
    .bad {{ color: #f87171; font-weight: 600; }}
    .tag {{ background: #0369a1; color: #e0f2fe; border-radius: 4px; padding: 1px 6px; font-size: 10px; margin-left: 4px; text-transform: uppercase; }}
    table {{ width: 100%; border-collapse: collapse; margin-top: 8px; }}
    th, td {{ text-align: left; padding: 8px 10px; border-bottom: 1px solid #334155; font-size: 13px; vertical-align: middle; }}
    tr.active td {{ background: #1e3a5f; }}
    td.actions {{ white-space: nowrap; }}
    audio {{ width: 100%; margin-top: 10px; }}
    pre {{ background: #0f172a; border-radius: 8px; padding: 10px; font-size: 12px; overflow-x: auto; max-height: 220px; display: none; }}
    .row {{ display: flex; gap: 10px; align-items: center; justify-content: space-between; flex-wrap: wrap; }}
  </style>
</head>
<body>
  <div class="wrap">
    <div class="card">
      <div class="row">
        <div>
          <h1>Alexa YouTube Playlist Relay</h1>
          <div class="muted">Syncs automatically once every night — no 60-second polling, no Bluetooth</div>
        </div>
        <button onclick="syncAll()">Sync All Playlists Now</button>
      </div>
      <div class="grid">
        <div class="stat"><span class="muted">Daily Sync Schedule</span><b>Daily at {html.escape(settings.daily_sync_time)} ({html.escape(settings.timezone_name)})</b></div>
        <div class="stat"><span class="muted">Last Sync</span><b>{_format_ts(snap["last_global_sync"])}</b></div>
        <div class="stat"><span class="muted">Next Scheduled Sync</span><b>{_next_sync_label()}</b></div>
      </div>
      <p class="muted" style="margin-top:12px">
        Alexa Skill Endpoint: <code>{html.escape(endpoint)}</code>
      </p>
    </div>

    {err_html}

    <div class="card">
      <h2>Your Playlists ({len(snap["playlists"])})</h2>
      <table>
        <thead><tr><th>Spoken Name</th><th>Status</th><th>Alexa Routine Custom Command</th><th>Actions</th></tr></thead>
        <tbody>{pl_table}</tbody>
      </table>
      <form class="form-row" onsubmit="addPlaylist(event)">
        <input class="name" id="plName" placeholder="Short name (e.g. monday)" required />
        <input class="url" id="plUrl" placeholder="https://www.youtube.com/playlist?list=..." required />
        <button type="submit">+ Add Playlist</button>
      </form>
      <pre id="alexaOut"></pre>
    </div>

    <div class="card">
      <div class="row">
        <strong>Audio Stream Tester</strong>
        <span id="now" class="muted">Click "Test" on any song below to verify playback.</span>
      </div>
      <audio id="player" controls preload="none"></audio>
    </div>

    <div class="card">
      <h2>Songs in "{html.escape(sel_title)}" ({len(sel_tracks)})</h2>
      <table>
        <thead><tr><th>#</th><th>Title</th><th>Length</th><th>Stream</th></tr></thead>
        <tbody>{table_body}</tbody>
      </table>
    </div>
  </div>
  <script>
    function testPlay(id, title) {{
      const p = document.getElementById('player');
      document.getElementById('now').textContent = 'Testing: ' + title;
      p.src = '/stream/' + encodeURIComponent(id);
      p.play().catch(err => {{ document.getElementById('now').textContent = 'Playback error: ' + err; }});
    }}
    async function syncAll() {{
      const res = await fetch('/api/refresh', {{ method: 'POST' }});
      const data = await res.json();
      if (!data.ok) alert('Some playlists failed to sync: ' + JSON.stringify(data));
      location.reload();
    }}
    async function addPlaylist(e) {{
      e.preventDefault();
      const name = document.getElementById('plName').value.trim();
      const url = document.getElementById('plUrl').value.trim();
      const res = await fetch('/api/playlists', {{
        method: 'POST',
        headers: {{ 'Content-Type': 'application/json' }},
        body: JSON.stringify({{ name, url }})
      }});
      const data = await res.json();
      if (!res.ok || !data.ok) alert('Could not add/sync playlist: ' + (data.last_error || data.detail || JSON.stringify(data)));
      location.reload();
    }}
    async function deletePlaylist(name) {{
      if (!confirm('Remove playlist "' + name + '"?')) return;
      await fetch('/api/playlists/' + encodeURIComponent(name), {{ method: 'DELETE' }});
      location.reload();
    }}
    async function simulateAlexa(name) {{
      const res = await fetch('/api/test-alexa/' + encodeURIComponent(name), {{ method: 'POST' }});
      const data = await res.json();
      const pre = document.getElementById('alexaOut');
      pre.style.display = 'block';
      pre.textContent = JSON.stringify(data, null, 2);
    }}
  </script>
</body>
</html>"""
    return HTMLResponse(content=page)
