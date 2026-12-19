import asyncio
import hashlib
import json
import os
import random
import sys
import time
from typing import Any, List

import pyytlounge
from aiohttp import ClientSession

from pyytlounge.event_listener import EventListener
from pyytlounge.events import NowPlayingEvent, PlaybackStateEvent
from pyytlounge.models import State
from pyytlounge.wrapper import NotLinkedException, api_base, as_aiter, Dict
from uuid import uuid4

from .constants import youtube_client_blacklist

create_task = asyncio.create_task

# Seconds to wait before pressing Skip Ad (picked at random each time)
SKIP_DELAY_MIN = float(os.getenv("SKIP_DELAY_MIN", "1.5"))
SKIP_DELAY_MAX = float(os.getenv("SKIP_DELAY_MAX", "7.0"))
# Seconds before the expected end of an ad to send the unmute (0 disables this)
UNMUTE_LEAD = float(os.getenv("UNMUTE_LEAD", "0.4"))
# Identical mute commands inside this window are dropped
MUTE_REPEAT_WINDOW = 2.0


class PlaybackState:
    def __init__(self):
        self.currentTime = 0.0
        self.duration = 0.0
        self.videoId = ""
        self.state = State.Stopped


class _CallbackListener(EventListener):
    def __init__(self, lounge: "YtLoungeApi"):
        super().__init__()
        self._lounge = lounge

    async def playback_state_changed(self, event: PlaybackStateEvent) -> None:
        await self._lounge._handle_playback_state_event(event)

    async def now_playing_changed(self, event: NowPlayingEvent) -> None:
        await self._lounge._handle_now_playing_event(event)


class YtLoungeApi(pyytlounge.YtLoungeApi):
    def __init__(
        self,
        screen_id=None,
        config=None,
        api_helper=None,
        logger=None,
    ):
        self._callback_listener = _CallbackListener(self)
        super().__init__(
            config.join_name if config else "iSponsorBlockTV",
            event_listener=self._callback_listener,
            logger=logger,
        )
        self.auth.screen_id = screen_id
        self.auth.lounge_id_token = None
        # Unique device_id for iSponsorBlockTV, allows other clients to connect simultaneously
        self.auth.device_id = hashlib.md5(f"iSponsorBlockTV{screen_id or ''}".encode()).hexdigest()
        self.api_helper = api_helper
        self.volume_state = {}
        self.playback_speed = 1.0
        self.subscribe_task = None
        self.subscribe_task_watchdog = None
        self.callback = None
        self._state_callback = None
        self._playback_state = PlaybackState()
        self.logger = logger
        self.shorts_disconnected = False
        self.auto_play = True
        self.last_event_time = 0
        if config:
            self.mute_ads = config.mute_ads
            self.skip_ads = config.skip_ads
            self.auto_play = config.auto_play
        self._command_mutex = asyncio.Lock()
        self._skip_task = None
        self._mute_lock = asyncio.Lock()
        self._mute_want = None
        self._mute_sent = 0.0
        self._unmute_task = None
        self._ad_duration = 0.0
        self._hold_unmuted_until = 0.0

    async def _handle_playback_state_event(self, event: PlaybackStateEvent) -> None:
        self._playback_state.currentTime = event.current_time
        self._playback_state.duration = event.duration
        self._playback_state.state = event.state
        if self._state_callback:
            await self._state_callback(self._playback_state)

    async def _handle_now_playing_event(self, event: NowPlayingEvent) -> None:
        if event.current_time is not None:
            self._playback_state.currentTime = event.current_time
        if event.duration is not None:
            self._playback_state.duration = event.duration
        self._playback_state.videoId = event.video_id or ""
        self._playback_state.state = event.state
        if self._state_callback:
            await self._state_callback(self._playback_state)

    # Ensures that we still are subscribed to the lounge
    async def _watchdog(self):
        """
        Continuous watchdog that monitors for connection health.
        If no events are received within the expected timeframe,
        it cancels the current subscription.
        """
        while self.subscribe_task and not self.subscribe_task.done():
            await asyncio.sleep(10)
            current_time = asyncio.get_running_loop().time()
            time_since_last_event = current_time - self.last_event_time

            # YouTube sends a message at least every 30 seconds
            if time_since_last_event > 60:
                self.logger.debug(
                    f"Watchdog triggered: No events for {time_since_last_event:.1f} seconds"
                )

                # Cancel current subscription
                if self.subscribe_task and not self.subscribe_task.done():
                    self.subscribe_task.cancel()
                    return

    # Subscribe to the lounge and start the watchdog
    async def subscribe_monitored(self, callback):
        self.callback = callback
        self._state_callback = callback

        # Stop existing watchdog if running
        if self.subscribe_task_watchdog and not self.subscribe_task_watchdog.done():
            self.subscribe_task_watchdog.cancel()
            try:
                await self.subscribe_task_watchdog
            except asyncio.CancelledError:
                pass

        # Start new subscription
        if self.subscribe_task and not self.subscribe_task.done():
            self.subscribe_task.cancel()
            try:
                await self.subscribe_task
            except (asyncio.CancelledError, Exception):
                pass

        self.last_event_time = asyncio.get_running_loop().time()
        self.subscribe_task = asyncio.create_task(super().subscribe())
        self.subscribe_task_watchdog = asyncio.create_task(self._watchdog())
        return self.subscribe_task

    # Process a lounge subscription event
    # skipcq: PY-R1000
    async def _process_event(self, event_type: str, args: List[Any]):
        self.logger.debug(f"process_event({event_type}, {args})")
        # Update last event time for the watchdog
        self.last_event_time = asyncio.get_running_loop().time()

        # A bunch of events useful to detect ads playing,
        # and the next video before it starts playing
        # (that way we can get the segments)
        if event_type == "onStateChange":
            data = args[0]
            # print(data)
            # Unmute when the video starts playing
            if self.mute_ads and data["state"] == "1":
                self._set_ad_mute(False)
        elif event_type == "nowPlaying":
            data = args[0]
            # Unmute when the video starts playing
            if self.mute_ads and data.get("state", "0") == "1":
                self.logger.info("Ad has ended, unmuting")
                self._set_ad_mute(False)
        elif event_type == "onAdStateChange":
            data = args[0]
            self._schedule_unmute(data)
            if (data["adState"] in {"0", "1082"}) and data[
                "currentTime"
            ] != "0":  # Ad is not playing, or has just been skipped (1082)
                self._cancel_skip()
                self._cancel_unmute()
                self.logger.info("Ad has ended, unmuting")
                self._set_ad_mute(False)
            elif (
                self.skip_ads and data["isSkipEnabled"] == "true"
            ):  # YouTube uses strings for booleans
                self.logger.info("Ad can be skipped, skipping shortly")
                if self.mute_ads:  # Keep the ad silent while waiting to skip
                    self._mute_for_ad()
                self._schedule_skip()
            elif self.mute_ads:  # Seen multiple other adStates, assuming they are all ads
                self.logger.info("Ad has started, muting")
                self._mute_for_ad()
        # Manages volume, useful since YouTube wants to know the volume
        # when unmuting (even if they already have it)
        elif event_type == "onVolumeChanged":
            self.volume_state = args[0]
        # Gets segments for the next video before it starts playing
        elif event_type == "autoplayUpNext":
            if len(args) > 0 and (vid_id := args[0]["videoId"]):  # if video id is not empty
                self.logger.info(f"Getting segments for next video: {vid_id}")
                create_task(self.api_helper.get_segments(vid_id))

        # #Used to know if an ad is skippable or not
        elif event_type == "adPlaying":
            data = args[0]
            self._ad_duration = float(data.get("duration") or 0)
            if float(data.get("currentTime") or 0) < 1:  # A new ad has started
                self._hold_unmuted_until = 0.0
            self._schedule_unmute(data)
            # Gets segments for the next video (after the ad) before it starts playing
            if vid_id := data["contentVideoId"]:
                self.logger.info(f"Getting segments for next video: {vid_id}")
                create_task(self.api_helper.get_segments(vid_id))

            if (
                self.skip_ads and data["isSkipEnabled"] == "true"
            ):  # YouTube uses strings for booleans
                self.logger.info("Ad can be skipped, skipping shortly")
                if self.mute_ads:  # Keep the ad silent while waiting to skip
                    self._mute_for_ad()
                self._schedule_skip()
            elif self.mute_ads:  # Seen multiple other adStates, assuming they are all ads
                self.logger.info("Ad has started, muting")
                self._mute_for_ad()

        elif event_type == "loungeStatus":
            data = args[0]
            devices = json.loads(data["devices"])
            for device in devices:
                if device["type"] == "LOUNGE_SCREEN":
                    device_info = json.loads(device.get("deviceInfo", "{}"))
                    if device_info.get("clientName", "") in youtube_client_blacklist:
                        self._sid = None
                        self._gsession = None  # Force disconnect
                        return

        elif event_type == "onSubtitlesTrackChanged":
            if self.shorts_disconnected:
                data = args[0]
                video_id_saved = data.get("videoId", None)
                self.shorts_disconnected = False
                create_task(self.play_video(video_id_saved))
        elif event_type == "loungeScreenDisconnected":
            if args:  # Sometimes it's empty
                data = args[0]
                if data["reason"] == "disconnectedByUserScreenInitiated":  # Short playing?
                    self.shorts_disconnected = True
        elif event_type == "onAutoplayModeChanged":
            create_task(self.set_auto_play_mode(self.auto_play))

        elif event_type == "onPlaybackSpeedChanged":
            data = args[0]
            self.playback_speed = float(data.get("playbackSpeed", "1"))

        await super()._process_event(event_type, args)

    def _schedule_skip(self) -> None:
        # Several events arrive per ad, so only keep one pending skip
        if self._skip_task is None or self._skip_task.done():
            self._skip_task = create_task(self._delayed_skip())

    def _cancel_skip(self) -> None:
        if self._skip_task and not self._skip_task.done():
            self._skip_task.cancel()

    async def _delayed_skip(self) -> None:
        await asyncio.sleep(random.uniform(SKIP_DELAY_MIN, SKIP_DELAY_MAX))
        self._cancel_unmute()
        if self.mute_ads:  # Unmute first so the video's opening is not clipped
            # Stops a late event for this ad from muting again before the skip lands
            self._hold_unmuted_until = time.monotonic() + 2
            self._set_ad_mute(False)
            await asyncio.sleep(0)
        await self.skip_ad()

    def _set_ad_mute(self, want: bool) -> None:
        now = time.monotonic()
        if want == self._mute_want and now - self._mute_sent < MUTE_REPEAT_WINDOW:
            return
        self._mute_want = want
        self._mute_sent = now
        create_task(self._apply_mute(want))

    async def _apply_mute(self, want: bool) -> None:
        async with self._mute_lock:
            if want != self._mute_want:  # A newer request has replaced this one
                return
            try:
                await self.mute(want, override=True)
            except Exception:
                self._mute_want = None  # Let the next event try again
                raise

    def _mute_for_ad(self) -> None:
        if time.monotonic() >= self._hold_unmuted_until:
            self._set_ad_mute(True)

    def _cancel_unmute(self) -> None:
        if self._unmute_task and not self._unmute_task.done():
            self._unmute_task.cancel()

    def _schedule_unmute(self, data: Dict[str, Any]) -> None:
        # Re-timed on every ad event, so pausing the ad stops the timer
        self._cancel_unmute()
        if not self.mute_ads or UNMUTE_LEAD <= 0 or data.get("adState") != "1":
            return
        left = self._ad_duration - float(data.get("currentTime") or 0)
        if self._ad_duration > 0 and left > UNMUTE_LEAD:
            self._unmute_task = create_task(self._unmute_at_end(left - UNMUTE_LEAD))

    async def _unmute_at_end(self, delay: float) -> None:
        await asyncio.sleep(delay)
        self._hold_unmuted_until = time.monotonic() + UNMUTE_LEAD + 1
        self._set_ad_mute(False)

    # Set the volume to a specific value (0-100)
    async def set_volume(self, volume: int) -> None:
        await self._command("setVolume", {"volume": volume})

    async def mute(self, mute: bool, override: bool = False) -> None:
        """
        Mute or unmute the device (if the device already
        is in the desired state, nothing happens)

        :param bool mute: True to mute, False to unmute
        :param bool override: If True, the command is sent even if the
        device already is in the desired state

        TODO: Only works if the device is subscribed to the lounge
        """
        if mute:
            mute_str = "true"
        else:
            mute_str = "false"
        if override or not self.volume_state.get("muted", "false") == mute_str:
            self.volume_state["muted"] = mute_str
            # YouTube wants the volume when unmuting, so we send it
            await self._command(
                "setVolume",
                {"volume": self.volume_state.get("volume", 100), "muted": mute_str},
            )

    async def play_video(self, video_id: str) -> bool:
        return await self._command("setPlaylist", {"videoId": video_id})

    async def get_now_playing(self):
        return await self._command("getNowPlaying")

    # Test to wrap the command function in a mutex to avoid race conditions with
    # the _command_offset (TODO: move to upstream if it works)
    async def _command(self, command: str, command_parameters: dict = None) -> bool:
        async with self._command_mutex:
            return await super()._command(command, command_parameters)

    async def change_web_session(self, web_session: ClientSession):
        if self.session is not None:
            await self.session.close()
        if self.conn is not None:
            await self.conn.close()
        self.session = web_session

    def _common_connection_parameters(self) -> Dict[str, Any]:
        return {
            "name": self.device_name,
            "loungeIdToken": self.auth.lounge_id_token,
            "SID": self._sid,
            "AID": self._last_event_id,
            "gsessionid": self._gsession,
            "device": "REMOTE_CONTROL",
            "app": "ytios-phone-20.15.1",
            "VER": "8",
            "v": "2",
        }

    async def connect(self) -> bool:
        """Attempt to connect using the previously set tokens"""
        if not self.linked():
            raise NotLinkedException("Not linked")

        connect_body = {
            "id": self.auth.device_id,
            "mdx-version": "3",
            "TYPE": "xmlhttp",
            "theme": "cl",
            "sessionSource": "MDX_SESSION_SOURCE_UNKNOWN",
            "connectParams": '{"setStatesParams": "{"playbackSpeed":0}"}',
            "RID": "1",
            "CVER": "1",
            "capabilities": "que,dsdtr,atp,vsp",
            "ui": "false",
            "app": "ytios-phone-20.15.1",
            "pairing_type": "manual",
            "VER": "8",
            "loungeIdToken": self.auth.lounge_id_token,
            "device": "REMOTE_CONTROL",
            "name": self.device_name,
        }
        connect_url = f"{api_base}/bc/bind"
        async with self.session.post(url=connect_url, data=connect_body) as resp:
            try:
                text = await resp.text()
                if resp.status == 401:
                    if "Connection denied" in text:
                        self._logger.warning(
                            "Connection denied, attempting to circumvent the issue"
                        )
                        await self.connect_as_screen()
                    # self._lounge_token_expired()
                    return False

                if resp.status != 200:
                    self._logger.warning("Unknown reply to connect %i %s", resp.status, resp.reason)
                    return False
                lines = text.splitlines()
                async for events in self._parse_event_chunks(as_aiter(lines)):
                    await self._process_events(events)
                self._command_offset = 1
                return self.connected()
            except:
                self._logger.exception(
                    "Handle connect failed, status %s reason %s",
                    resp.status,
                    resp.reason,
                )
                raise

    async def connect_as_screen(self) -> bool:
        """Attempt to connect using the previously set tokens"""
        if not self.linked():
            raise NotLinkedException("Not linked")

        connect_body = {
            "id": str(uuid4()),
            "mdx-version": "3",
            "TYPE": "xmlhttp",
            "theme": "cl",
            "sessionSource": "MDX_SESSION_SOURCE_UNKNOWN",
            "connectParams": '{"setStatesParams": "{"playbackSpeed":0}"}',
            "sessionNonce": str(uuid4()),
            "RID": "1",
            "CVER": "1",
            "capabilities": "que,dsdtr,atp,vsp",
            "ui": "false",
            "app": "ytios-phone-20.15.1",
            "pairing_type": "manual",
            "VER": "8",
            "loungeIdToken": self.auth.lounge_id_token,
            "device": "LOUNGE_SCREEN",
            "name": self.device_name,
        }
        connect_url = f"{api_base}/bc/bind"
        async with self.session.post(url=connect_url, data=connect_body) as resp:
            try:
                await resp.text()
                self.logger.error(
                    "Connected as screen: please force close the app on the device for iSponsorBlockTV to work properly"
                )
                self.logger.warn("Exiting in 5 seconds")
                await asyncio.sleep(5)
                sys.exit(0)
            except:
                self._logger.exception(
                    "Handle connect failed, status %s reason %s",
                    resp.status,
                    resp.reason,
                )
                raise
