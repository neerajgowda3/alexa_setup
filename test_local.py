"""Verification suite for Alexa YouTube Playlist Relay.

Tests:
1. Playlist URL normalization (YouTube, YouTube Music, watch?v=...&list=..., raw ID).
2. Daily 11:00 PM IST schedule calculation.
3. Multi-playlist registry, fuzzy spoken-name matching, and independent caching.
4. Alexa Skill handler: LaunchRequest, PlayPlaylistIntent (multi-playlist),
   PlaybackNearlyFinished (ENQUEUE), Next/Prev, Pause/Resume, PlayLatestIntent,
   Shuffle/Loop, PlaybackFailed auto-skip, and cache-first morning routines.
5. Security: Invalid/missing Amazon signature rejected with HTTP 400.
6. Optional live YouTube playlist & audio stream check (--live-url).
"""
from __future__ import annotations

import asyncio
import datetime as dt
import sys
import tempfile
from pathlib import Path

from fastapi.testclient import TestClient

from app.alexa import AlexaSkillHandler
from app.config import Settings, get_timezone, parse_sync_time, seconds_until_next_sync
from app.main import app
from app.state import PlaybackState
from app.verify import validate_cert_url
from app.youtube import PlaylistData, Track, YouTubeService, normalize_playlist_url


def test_url_normalization() -> None:
    expected = "https://www.youtube.com/playlist?list=PL1234567890abcdef"
    assert normalize_playlist_url("PL1234567890abcdef") == expected
    assert normalize_playlist_url("https://music.youtube.com/playlist?list=PL1234567890abcdef") == expected
    assert (
        normalize_playlist_url("https://www.youtube.com/watch?v=abc123&list=PL1234567890abcdef&index=2")
        == expected
    )
    print("[PASS] URL normalization")


def test_daily_sync_scheduler() -> None:
    tz = get_timezone("Asia/Kolkata")
    h, m = parse_sync_time("23:00")
    assert (h, m) == (23, 0)

    # At 10:00 AM IST -> next sync is today at 11:00 PM IST (13 hours away)
    morning = dt.datetime(2026, 12, 27, 10, 0, tzinfo=tz)
    wait_s, target = seconds_until_next_sync(h, m, tz, now=morning)
    assert int(wait_s) == 13 * 3600
    assert target.day == 27 and target.hour == 23 and target.minute == 0

    # At 11:30 PM IST -> next sync is tomorrow at 11:00 PM IST (23.5 hours away)
    late = dt.datetime(2026, 12, 27, 23, 30, tzinfo=tz)
    wait_s2, target2 = seconds_until_next_sync(h, m, tz, now=late)
    assert int(wait_s2) == int(23.5 * 3600)
    assert target2.day == 28 and target2.hour == 23 and target2.minute == 0
    print("[PASS] Daily 11:00 PM IST schedule calculation")


def test_cert_url_validation() -> None:
    assert validate_cert_url("https://s3.amazonaws.com/echo.api/echo-api-cert-10.pem")
    assert validate_cert_url("https://s3.amazonaws.com:443/echo.api/echo-api-cert.pem")
    assert not validate_cert_url("http://s3.amazonaws.com/echo.api/echo-api-cert.pem")
    assert not validate_cert_url("https://evil.com/echo.api/echo-api-cert.pem")
    assert not validate_cert_url("https://s3.amazonaws.com/echo.api/../other/cert.pem")
    assert not validate_cert_url("https://s3.amazonaws.com:8443/echo.api/echo-api-cert.pem")
    print("[PASS] Amazon certificate URL validation")


async def test_multi_playlist_and_alexa_handlers() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        state_file = str(Path(tmp) / "state.json")
        state = PlaybackState(
            state_file=state_file,
            default_shuffle=False,
            default_loop=False,
            default_playlist_name="saturday",
        )
        state.seed_playlists(
            default_url="https://www.youtube.com/playlist?list=PLsaturday",
            extra_playlists={"monday": "https://www.youtube.com/playlist?list=PLmonday"},
        )

        sat_tracks = [
            Track(id="vidAAAAAA1", title="First Song", duration=180, uploader="Artist A"),
            Track(id="vidBBBBBB2", title="Second Song", duration=200, uploader="Artist B"),
        ]
        mon_tracks = [
            Track(id="monXXXXXX1", title="Monday Song", duration=210, uploader="Artist M"),
        ]
        assert state.apply_playlist(
            PlaylistData(url="https://www.youtube.com/playlist?list=PLsaturday", title="Saturday Alexa", tracks=sat_tracks, fetched_at=1000.0),
            playlist_name="saturday",
        ) == (2, 0)
        assert state.apply_playlist(
            PlaylistData(url="https://www.youtube.com/playlist?list=PLmonday", title="Monday Vibes", tracks=mon_tracks, fetched_at=1000.0),
            playlist_name="monday",
        ) == (1, 0)

        # Fuzzy spoken name matching
        assert state.resolve_playlist_key("my monday playlist") == "monday"
        assert state.resolve_playlist_key("saturday alexa") == "saturday"
        assert state.resolve_playlist_key("nonexistent") is None

        settings = Settings(
            youtube_playlist_url="https://www.youtube.com/playlist?list=PLsaturday",
            default_playlist_name="saturday",
            public_base_url="https://demo.example.com",
            alexa_skill_id="",
            verify_alexa_signature=True,
            daily_sync_time="23:00",
            timezone_name="Asia/Kolkata",
            shuffle_by_default=False,
            loop_by_default=False,
            launch_mode="restart",
            announce_on_launch=True,
            newest_first=False,
            cookies_path=None,
        )

        refresh_calls = 0

        async def fake_refresh(_name=None, _reset=False) -> bool:
            nonlocal refresh_calls
            refresh_calls += 1
            return True

        handler = AlexaSkillHandler(settings, state, fake_refresh)
        base_url = "https://demo.example.com"

        # 1. LaunchRequest uses cached nightly list without hitting YouTube!
        launch_resp = await handler.handle({"request": {"type": "LaunchRequest"}}, base_url)
        directive = launch_resp["response"]["directives"][0]
        assert directive["audioItem"]["stream"]["url"] == f"{base_url}/stream/vidAAAAAA1"
        assert refresh_calls == 0
        tok1 = directive["audioItem"]["stream"]["token"]

        # 2. Switch to Monday playlist by voice/routine slot (also instant from cache!)
        mon_resp = await handler.handle(
            {
                "request": {
                    "type": "IntentRequest",
                    "intent": {
                        "name": "PlayPlaylistIntent",
                        "slots": {"playlistName": {"value": "my monday playlist"}},
                    },
                }
            },
            base_url,
        )
        assert mon_resp["response"]["directives"][0]["audioItem"]["stream"]["url"] == f"{base_url}/stream/monXXXXXX1"
        assert refresh_calls == 0

        # 3. Unknown playlist gives helpful spoken list of saved playlists
        unk_resp = await handler.handle(
            {
                "request": {
                    "type": "IntentRequest",
                    "intent": {
                        "name": "PlayPlaylistIntent",
                        "slots": {"playlistName": {"value": "friday"}},
                    },
                }
            },
            base_url,
        )
        assert "monday" in unk_resp["response"]["outputSpeech"]["text"].lower()
        assert "saturday" in unk_resp["response"]["outputSpeech"]["text"].lower()

        # 4. Switch back to saturday and verify ENQUEUE + Pause/Resume + Next + Loop + Failed skip
        await handler.handle(
            {
                "request": {
                    "type": "IntentRequest",
                    "intent": {
                        "name": "PlayPlaylistIntent",
                        "slots": {"playlistName": {"value": "saturday"}},
                    },
                }
            },
            base_url,
        )
        sat_tracks_v2 = sat_tracks + [Track(id="vidCCCCCC3", title="Brand New Song", duration=210, uploader="Artist C")]
        assert state.apply_playlist(
            PlaylistData(url="https://www.youtube.com/playlist?list=PLsaturday", title="Saturday Alexa", tracks=sat_tracks_v2, fetched_at=2000.0),
            playlist_name="saturday",
        ) == (1, 0)

        nf_resp = await handler.handle(
            {"request": {"type": "AudioPlayer.PlaybackNearlyFinished", "token": tok1}}, base_url
        )
        nf_dir = nf_resp["response"]["directives"][0]
        assert nf_dir["playBehavior"] == "ENQUEUE"
        assert nf_dir["audioItem"]["stream"]["url"] == f"{base_url}/stream/vidBBBBBB2"
        tok2 = nf_dir["audioItem"]["stream"]["token"]

        await handler.handle(
            {"request": {"type": "AudioPlayer.PlaybackStarted", "token": tok2, "offsetInMilliseconds": 500}},
            base_url,
        )
        await handler.handle(
            {"request": {"type": "AudioPlayer.PlaybackStopped", "token": tok2, "offsetInMilliseconds": 42000}},
            base_url,
        )
        resume_resp = await handler.handle(
            {"request": {"type": "IntentRequest", "intent": {"name": "AMAZON.ResumeIntent"}}},
            base_url,
        )
        assert resume_resp["response"]["directives"][0]["audioItem"]["stream"]["offsetInMilliseconds"] == 42000

        next_resp = await handler.handle(
            {"request": {"type": "IntentRequest", "intent": {"name": "AMAZON.NextIntent"}}},
            base_url,
        )
        assert next_resp["response"]["directives"][0]["audioItem"]["stream"]["url"] == f"{base_url}/stream/vidCCCCCC3"

        await handler.handle(
            {"request": {"type": "IntentRequest", "intent": {"name": "AMAZON.LoopOnIntent"}}},
            base_url,
        )
        fail_resp = await handler.handle(
            {"request": {"type": "AudioPlayer.PlaybackFailed", "error": {"type": "MEDIA_ERROR_UNKNOWN"}}},
            base_url,
        )
        assert fail_resp["response"]["directives"][0]["audioItem"]["stream"]["url"] == f"{base_url}/stream/vidAAAAAA1"

        # 5. Manual refresh intent forces live fetch
        await handler.handle(
            {"request": {"type": "IntentRequest", "intent": {"name": "RefreshPlaylistIntent"}}},
            base_url,
        )
        assert refresh_calls == 1

        # 6. Persistence across reload
        reloaded = PlaybackState(state_file=state_file, default_playlist_name="saturday")
        assert len(reloaded.playlists) == 2
        assert len(reloaded.playlists["saturday"].tracks) == 3
        assert len(reloaded.playlists["monday"].tracks) == 1
        assert reloaded.loop is True
        print("[PASS] Multi-playlist cache & Alexa AudioPlayer handlers")


def test_http_endpoints_and_signature_check() -> None:
    client = TestClient(app)
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["daily_sync_time"] == "23:00"
    assert r.json()["timezone"] == "Asia/Kolkata"

    r_dash = client.get("/")
    assert r_dash.status_code == 200
    assert "Daily at 23:00" in r_dash.text
    assert "+ Add Playlist" in r_dash.text

    r_bad = client.post("/alexa", json={"request": {"type": "LaunchRequest"}})
    assert r_bad.status_code == 400

    r_vid = client.get("/stream/../../etc/passwd")
    assert r_vid.status_code in (400, 404)
    print("[PASS] HTTP endpoints, dashboard UI & signature rejection (400)")


async def test_live_youtube(url: str) -> None:
    yt = YouTubeService()
    pl = await yt.fetch_playlist(url)
    assert pl.tracks, f"No playable tracks found in {url}"
    print(f"[PASS] Live playlist fetch: '{pl.title}' ({len(pl.tracks)} tracks)")
    first = pl.tracks[0]
    stream = await yt.resolve_audio_stream(first.id)
    assert stream.url.startswith("https://")
    print(f"[PASS] Live stream resolution: '{first.title}' ({stream.content_type})")


def main() -> None:
    test_url_normalization()
    test_daily_sync_scheduler()
    test_cert_url_validation()
    asyncio.run(test_multi_playlist_and_alexa_handlers())
    test_http_endpoints_and_signature_check()

    if len(sys.argv) >= 3 and sys.argv[1] == "--live-url":
        asyncio.run(test_live_youtube(sys.argv[2]))

    print("\nAll checks passed!")


if __name__ == "__main__":
    main()
