from __future__ import annotations

import logging
from typing import Awaitable, Callable, Optional

from .config import Settings
from .state import PlaybackState
from .youtube import Track

logger = logging.getLogger(__name__)


def _extract_device_id(payload: dict) -> str:
    return (
        (((payload.get("context") or {}).get("System") or {}).get("device") or {}).get("deviceId")
        or "default"
    )


def _build_play_directive(
    stream_url: str,
    token: str,
    title: str,
    subtitle: str = "YouTube Playlist",
    offset_ms: int = 0,
    play_behavior: str = "REPLACE_ALL",
    expected_previous_token: Optional[str] = None,
) -> dict:
    stream: dict = {
        "url": stream_url,
        "token": token,
        "offsetInMilliseconds": max(0, int(offset_ms)),
    }
    if expected_previous_token:
        stream["expectedPreviousToken"] = expected_previous_token

    return {
        "type": "AudioPlayer.Play",
        "playBehavior": play_behavior,
        "audioItem": {
            "stream": stream,
            "metadata": {
                "title": title[:128],
                "subtitle": subtitle[:128],
            },
        },
    }


def _build_response(
    speech: Optional[str] = None,
    directives: Optional[list] = None,
    should_end_session: Optional[bool] = True,
    reprompt: Optional[str] = None,
) -> dict:
    resp: dict = {}
    if speech:
        resp["outputSpeech"] = {"type": "PlainText", "text": speech}
    if reprompt:
        resp["reprompt"] = {"outputSpeech": {"type": "PlainText", "text": reprompt}}
    if directives:
        resp["directives"] = directives
    if should_end_session is not None:
        resp["shouldEndSession"] = should_end_session
    return {"version": "1.0", "response": resp}


def _empty_response() -> dict:
    return {"version": "1.0", "response": {}}


def _slot_value(intent: dict, slot_name: str) -> str:
    slot = ((intent.get("slots") or {}).get(slot_name)) or {}
    # Prefer canonical entity resolution name (maps short aliases like "h mon" -> "hassan monday")
    for res in ((slot.get("resolutions") or {}).get("resolutionsPerAuthority") or []):
        status = ((res.get("status") or {}).get("code")) or ""
        if status == "ER_SUCCESS_MATCH":
            values = res.get("values") or []
            if values:
                canonical = ((values[0].get("value") or {}).get("name")) or ""
                if canonical:
                    return str(canonical).strip()
    return str(slot.get("value") or "").strip()


class AlexaSkillHandler:
    def __init__(
        self,
        settings: Settings,
        state: PlaybackState,
        refresh_playlist_fn: Callable[[Optional[str], bool], Awaitable[bool]],
    ):
        self.settings = settings
        self.state = state
        self.refresh_playlist_fn = refresh_playlist_fn

    def _stream_url(self, base_url: str, video_id: str) -> str:
        return f"{base_url.rstrip('/')}/stream/{video_id}"

    async def _ensure_playlist_ready(
        self,
        playlist_name: Optional[str] = None,
        force: bool = False,
        device_id: str = "default",
    ) -> None:
        """Use the nightly 11 PM cache directly. Only hit YouTube on-demand if empty or forced."""
        target = (
            playlist_name
            or self.state.active_playlist_name_for(device_id)
            or self.state.default_playlist_name
        )
        switching = target != self.state.active_playlist_name_for(device_id)
        if switching:
            self.state.switch_active_playlist(target, device_id=device_id)
        pl = self.state.get_playlist(target, device_id=device_id)
        needs_fetch = force or pl is None or len(pl.tracks) == 0
        if needs_fetch:
            await self.refresh_playlist_fn(target, switching)

    def _play_directive_for(
        self,
        base_url: str,
        track: Track,
        token: str,
        device_id: str = "default",
        offset_ms: int = 0,
        play_behavior: str = "REPLACE_ALL",
        expected_previous_token: Optional[str] = None,
    ) -> dict:
        subtitle = track.uploader or self.state.playlist_title_for(device_id) or "YouTube Playlist"
        return _build_play_directive(
            stream_url=self._stream_url(base_url, track.id),
            token=token,
            title=track.title,
            subtitle=subtitle,
            offset_ms=offset_ms,
            play_behavior=play_behavior,
            expected_previous_token=expected_previous_token,
        )

    async def handle(self, payload: dict, base_url: str) -> dict:
        req = payload.get("request") or {}
        req_type = str(req.get("type") or "")
        device_id = _extract_device_id(payload)

        if req_type == "LaunchRequest":
            return await self._on_launch(base_url, device_id)

        if req_type == "IntentRequest":
            intent = req.get("intent") or {}
            name = str(intent.get("name") or "")
            return await self._on_intent(name, intent, base_url, device_id)

        if req_type == "AudioPlayer.PlaybackStarted":
            self.state.mark_started(
                str(req.get("token") or ""),
                int(req.get("offsetInMilliseconds") or 0),
                device_id=device_id,
            )
            return _empty_response()

        if req_type == "AudioPlayer.PlaybackNearlyFinished":
            token = str(req.get("token") or "")
            nxt = self.state.peek_next_after_token(token, device_id=device_id)
            if not nxt:
                logger.info("No next track to enqueue after token %s (device %s)", token, device_id[:12])
                return _empty_response()
            _, next_track, next_token = nxt
            logger.info("Enqueueing next track: %s (%s) on device %s", next_track.title, next_track.id, device_id[:12])
            return _build_response(
                directives=[
                    self._play_directive_for(
                        base_url=base_url,
                        track=next_track,
                        token=next_token,
                        device_id=device_id,
                        offset_ms=0,
                        play_behavior="ENQUEUE",
                        expected_previous_token=token,
                    )
                ],
                should_end_session=None,
            )

        if req_type == "AudioPlayer.PlaybackStopped":
            self.state.mark_stopped(
                str(req.get("token") or ""),
                int(req.get("offsetInMilliseconds") or 0),
                device_id=device_id,
            )
            return _empty_response()

        if req_type == "AudioPlayer.PlaybackFinished":
            self.state.mark_finished(str(req.get("token") or ""), device_id=device_id)
            return _empty_response()

        if req_type == "AudioPlayer.PlaybackFailed":
            err = req.get("error") or {}
            logger.error("Alexa PlaybackFailed (device %s): %s", device_id[:12], err)
            skips = self.state.record_skip(device_id=device_id)
            if skips <= self.settings.max_consecutive_skips:
                nxt = self.state.advance(1, allow_wrap=self.state.loop_for(device_id), device_id=device_id)
                if nxt:
                    _, next_track, next_token = nxt
                    logger.warning(
                        "Skipping failed track (%d/%d) -> %s (device %s)",
                        skips,
                        self.settings.max_consecutive_skips,
                        next_track.title,
                        device_id[:12],
                    )
                    return _build_response(
                        directives=[
                            self._play_directive_for(
                                base_url=base_url,
                                track=next_track,
                                token=next_token,
                                device_id=device_id,
                                offset_ms=0,
                                play_behavior="REPLACE_ALL",
                            )
                        ],
                        should_end_session=None,
                    )
            return _empty_response()

        if req_type == "System.ExceptionEncountered":
            logger.error("Alexa System.ExceptionEncountered: %s", req.get("error"))
            return _empty_response()

        if req_type == "SessionEndedRequest":
            return _empty_response()

        logger.info("Unhandled Alexa request type: %s", req_type)
        return _empty_response()

    async def _on_launch(self, base_url: str, device_id: str) -> dict:
        await self._ensure_playlist_ready(self.state.default_playlist_name, force=False, device_id=device_id)
        if not self.state.tracks_for(device_id):
            return _build_response(
                speech=(
                    "I could not find any playable songs in your YouTube playlist yet. "
                    "Please check that your playlist link is set and marked public or unlisted."
                ),
                should_end_session=True,
            )

        if self.settings.launch_mode == "continue" and not self.state.playlist_finished_for(device_id):
            res = self.state.resume_current(device_id=device_id)
            if res:
                _, track, token, offset_ms = res
                speech = f"Resuming {track.title}." if self.settings.announce_on_launch else None
                return _build_response(
                    speech=speech,
                    directives=[self._play_directive_for(base_url, track, token, device_id=device_id, offset_ms=offset_ms)],
                    should_end_session=True,
                )

        res = self.state.start_from_beginning(device_id=device_id)
        if not res:
            return _build_response(
                speech="Your YouTube playlist is empty.",
                should_end_session=True,
            )
        _, track, token = res
        title = self.state.playlist_title_for(device_id)
        speech = (
            f"Playing {title}, starting with {track.title}."
            if self.settings.announce_on_launch
            else None
        )
        return _build_response(
            speech=speech,
            directives=[self._play_directive_for(base_url, track, token, device_id=device_id, offset_ms=0)],
            should_end_session=True,
        )

    async def _on_intent(self, name: str, intent: dict, base_url: str, device_id: str) -> dict:
        if name == "PlayPlaylistIntent":
            requested_name = _slot_value(intent, "playlistName")
            target_key = self.state.resolve_playlist_key(requested_name)
            if not target_key:
                available = ", ".join(p.name for p in self.state.list_playlists()) or "none"
                return _build_response(
                    speech=(
                        f"I couldn't find a playlist named {requested_name}. "
                        f"Your saved playlists are: {available}."
                    ),
                    should_end_session=True,
                )

            await self._ensure_playlist_ready(target_key, force=False, device_id=device_id)
            res = self.state.start_from_beginning(device_id=device_id)
            if not res:
                return _build_response(
                    speech=f"I couldn't load any playable songs from {target_key}.",
                    should_end_session=True,
                )
            _, track, token = res
            title = self.state.playlist_title_for(device_id)
            speech = (
                f"Playing {title}, starting with {track.title}."
                if self.settings.announce_on_launch
                else None
            )
            return _build_response(
                speech=speech,
                directives=[self._play_directive_for(base_url, track, token, device_id=device_id, offset_ms=0)],
                should_end_session=True,
            )

        if name == "PlayLatestIntent":
            active = self.state.active_playlist_name_for(device_id)
            await self._ensure_playlist_ready(active, force=True, device_id=device_id)
            res = self.state.start_latest(device_id=device_id)
            if not res:
                return _build_response(
                    speech="Your YouTube playlist is empty.",
                    should_end_session=True,
                )
            _, track, token = res
            return _build_response(
                speech=f"Playing the latest song, {track.title}.",
                directives=[self._play_directive_for(base_url, track, token, device_id=device_id, offset_ms=0)],
                should_end_session=True,
            )

        if name == "RefreshPlaylistIntent":
            active = self.state.active_playlist_name_for(device_id)
            ok = await self.refresh_playlist_fn(active, False)
            if ok:
                count = len(self.state.tracks_for(device_id))
                title = self.state.playlist_title_for(device_id)
                return _build_response(
                    speech=f"Refreshed {title}. It now has {count} songs.",
                    should_end_session=True,
                )
            return _build_response(
                speech="Sorry, I could not refresh the playlist right now.",
                should_end_session=True,
            )

        if name == "AMAZON.NextIntent":
            nxt = self.state.advance(1, device_id=device_id)
            if not nxt:
                return _build_response(
                    speech="You've reached the end of your YouTube playlist.",
                    directives=[{"type": "AudioPlayer.Stop"}],
                    should_end_session=True,
                )
            _, track, token = nxt
            return _build_response(
                directives=[self._play_directive_for(base_url, track, token, device_id=device_id, offset_ms=0)],
                should_end_session=True,
            )

        if name == "AMAZON.PreviousIntent":
            prev = self.state.advance(-1, device_id=device_id)
            if not prev:
                return _build_response(
                    speech="Your playlist is empty.",
                    should_end_session=True,
                )
            _, track, token = prev
            return _build_response(
                directives=[self._play_directive_for(base_url, track, token, device_id=device_id, offset_ms=0)],
                should_end_session=True,
            )

        if name in {"AMAZON.PauseIntent", "AMAZON.StopIntent", "AMAZON.CancelIntent"}:
            return _build_response(
                directives=[{"type": "AudioPlayer.Stop"}],
                should_end_session=True,
            )

        if name == "AMAZON.ResumeIntent":
            active = self.state.active_playlist_name_for(device_id)
            await self._ensure_playlist_ready(active, force=False, device_id=device_id)
            res = self.state.resume_current(device_id=device_id)
            if not res:
                return _build_response(
                    speech="Your YouTube playlist is empty.",
                    should_end_session=True,
                )
            _, track, token, offset_ms = res
            return _build_response(
                directives=[self._play_directive_for(base_url, track, token, device_id=device_id, offset_ms=offset_ms)],
                should_end_session=True,
            )

        if name == "AMAZON.StartOverIntent":
            cur = self.state.current_track(device_id)
            if not cur:
                return _build_response(speech="Nothing is queued right now.", should_end_session=True)
            token = self.state.make_token(self.state.current_index_for(device_id), cur.id)
            return _build_response(
                directives=[self._play_directive_for(base_url, cur, token, device_id=device_id, offset_ms=0)],
                should_end_session=True,
            )

        if name == "AMAZON.ShuffleOnIntent":
            self.state.set_shuffle(True, device_id=device_id)
            return _build_response(speech="Shuffle is on.", should_end_session=True)

        if name == "AMAZON.ShuffleOffIntent":
            self.state.set_shuffle(False, device_id=device_id)
            return _build_response(speech="Shuffle is off. Playing in order.", should_end_session=True)

        if name == "AMAZON.LoopOnIntent":
            self.state.set_loop(True, device_id=device_id)
            return _build_response(speech="Loop is on.", should_end_session=True)

        if name == "AMAZON.LoopOffIntent":
            self.state.set_loop(False, device_id=device_id)
            return _build_response(speech="Loop is off.", should_end_session=True)

        if name == "AMAZON.HelpIntent":
            names = ", ".join(p.name for p in self.state.list_playlists())
            hint = f" Your playlists are: {names}." if names else ""
            return _build_response(
                speech=(
                    "You can say play my playlist, play the latest song, refresh playlist, "
                    "next, previous, pause, resume, shuffle on, or loop on." + hint
                ),
                reprompt="What would you like to play?",
                should_end_session=False,
            )

        return _build_response(
            speech="Sorry, I didn't understand that. Say next, pause, resume, or play my playlist.",
            should_end_session=False,
        )
