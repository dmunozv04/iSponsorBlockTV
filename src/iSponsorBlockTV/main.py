import asyncio
import logging
import time
from signal import SIGINT, SIGTERM, signal
from typing import Optional

import aiohttp
from pyytlounge.models import DpadCommand

from . import api_helpers, ytlounge
from .debug_helpers import AiohttpTracer
from .shopping_overlays import (
    DEFAULT_KEY_GAP_SECONDS,
    select_next_overlay,
    shopping_dismiss_delay,
)


class DeviceListener:
    def __init__(self, api_helper, config, device, debug: bool, web_session):
        self.task: Optional[asyncio.Task] = None
        self.api_helper = api_helper
        self.offset = device.offset
        self.name = device.name
        self.cancelled = False
        self.logger = logging.getLogger(f"iSponsorBlockTV-{device.screen_id}")
        self.web_session = web_session
        self.dismiss_shopping_overlays = bool(getattr(config, "dismiss_shopping_overlays", False))
        self._last_video_id: Optional[str] = None
        self._shopping_dismissed_video: Optional[str] = None
        self._shopping_down_video: Optional[str] = None
        self._shopping_key_video_id: Optional[str] = None
        self._shopping_key_task: Optional[asyncio.Task] = None
        self.lounge_controller = ytlounge.YtLoungeApi(
            device.screen_id, config, api_helper, self.logger
        )

    # Ensures that we have a valid auth token
    async def refresh_auth_loop(self):
        while True:
            await asyncio.sleep(60 * 60 * 24)  # Refresh every 24 hours
            try:
                await self.lounge_controller.refresh_auth()
            except BaseException:
                pass

    async def is_available(self):
        try:
            return await self.lounge_controller.is_available()
        except BaseException:
            return False

    # Main subscription loop
    async def loop(self):
        lounge_controller = self.lounge_controller
        while not self.cancelled:
            while not lounge_controller.linked():
                try:
                    self.logger.debug("Refreshing auth")
                    await lounge_controller.refresh_auth()
                except BaseException:
                    await asyncio.sleep(10)
            while not (await self.is_available()) and not self.cancelled:
                self.logger.debug("Waiting for device to be available")
                await asyncio.sleep(10)
            try:
                await lounge_controller.connect()
            except BaseException:
                pass
            while not lounge_controller.connected() and not self.cancelled:
                # Doesn't connect to the device if it's a kids profile (it's broken)
                self.logger.debug("Waiting for device to be connected")
                await asyncio.sleep(10)
                try:
                    await lounge_controller.connect()
                except BaseException:
                    pass
            self.logger.info(
                "Connected to device %s (%s)", lounge_controller.screen_name, self.name
            )
            while lounge_controller.connected() and not self.cancelled:
                try:
                    self.logger.debug("Subscribing to lounge")
                    sub = await lounge_controller.subscribe_monitored(self)
                    await sub
                    if lounge_controller.connected() and not self.cancelled:
                        self.logger.debug(
                            "Lounge subscription ended; reopening it on the existing session"
                        )
                except BaseException:
                    break

    # Method called on playback state change
    async def __call__(self, state):
        time_start = time.monotonic()
        try:
            self.task.cancel()
        except BaseException:
            pass
        self.task = asyncio.create_task(self.process_playstatus(state, time_start))

    # Processes the playback state change
    async def process_playstatus(self, state, time_start):
        segments = []
        if state.videoId != self._last_video_id:
            self._last_video_id = state.videoId
            self._shopping_dismissed_video = None
            self._shopping_down_video = None
        if state.videoId:
            segments = await self.api_helper.get_segments(state.videoId)
        if state.state.value == 1:  # Playing
            self.logger.info("Playing video %s with %d segments", state.videoId, len(segments))
            tasks = []
            if segments:  # If there are segments
                tasks.append(self.time_to_segment(segments, state.currentTime, time_start))
            # The card's close action is DISMISS_ALL_SHOPPING_TIMELY_ACTIONS, so
            # one confirmed dismissal per video is intentional. Sending keys at
            # later cues when YouTube has already cleared them would hit other
            # player controls.
            if (
                self.dismiss_shopping_overlays
                and state.videoId
                and state.videoId != self._shopping_dismissed_video
                and state.videoId != self._shopping_down_video
                and state.videoId != self._shopping_key_video_id
            ):
                tasks.append(
                    self.dismiss_shopping_overlay_for_video(
                        state.videoId, state.currentTime, time_start
                    )
                )
            if tasks:
                await asyncio.gather(*tasks)

    async def dismiss_shopping_overlay_for_video(self, video_id, position, time_start):
        """Fetch Shopping cues for a video and schedule its dismissal."""
        try:
            overlays = await self.api_helper.get_shopping_overlays(video_id)
        except Exception:
            self.logger.debug("Shopping overlay lookup failed for %s", video_id, exc_info=True)
            return
        if not overlays:
            return
        await self.dismiss_shopping_overlay(overlays, position, time_start, video_id)

    async def dismiss_shopping_overlay(self, overlays, position, time_start, video_id):
        """Wait for the selected Shopping cue and press Down/OK."""
        playback_speed = self.lounge_controller.playback_speed
        if playback_speed <= 0:
            playback_speed = 1.0
        elapsed = time.monotonic() - time_start
        effective_position = position + elapsed * playback_speed
        overlay = select_next_overlay(overlays, effective_position)
        if overlay is None:
            return
        delay = shopping_dismiss_delay(
            overlay,
            position,
            elapsed,
            playback_speed,
        )
        if overlay.timeout_ms > 0:
            key_position = effective_position + (delay + DEFAULT_KEY_GAP_SECONDS) * playback_speed
            if key_position >= overlay.end_seconds:
                self.logger.debug("Shopping overlay %r expires before dismissal", overlay.title)
                return
        self.logger.debug(
            "Shopping overlay %r starts at %.3fs; dismissing in %.2fs",
            overlay.title,
            overlay.trigger_seconds,
            delay,
        )
        await asyncio.sleep(delay)
        if self.cancelled:
            return
        if getattr(self.lounge_controller, "ad_playing", False):
            self.logger.debug("Shopping overlay dismissal skipped while ad is playing")
            return
        if self._last_video_id != video_id:
            return
        if overlay.timeout_ms > 0:
            position_at_enter = (
                position
                + (time.monotonic() - time_start + DEFAULT_KEY_GAP_SECONDS) * playback_speed
            )
            if position_at_enter >= overlay.end_seconds:
                self.logger.debug("Shopping overlay %r expired before dismissal", overlay.title)
                return
        self.logger.info("Dismissing YouTube Shopping overlay: %s", overlay.title or "shopping QR")
        self._shopping_key_video_id = video_id
        key_task = asyncio.create_task(self._dismiss_shopping_keys(video_id))
        self._shopping_key_task = key_task
        await asyncio.shield(key_task)

    async def _dismiss_shopping_keys(self, video_id):
        """Send Down then OK, guarding cancellation and ad state between keys."""
        try:
            try:
                down_ok = await self.lounge_controller.send_dpad_command(DpadCommand.DOWN)
            except Exception:
                self.logger.warning(
                    "Failed to send DOWN for YouTube Shopping overlay", exc_info=True
                )
                return
            if down_ok is False:
                self.logger.warning("Failed to send DOWN for YouTube Shopping overlay")
                return
            self._shopping_down_video = video_id
            await asyncio.sleep(DEFAULT_KEY_GAP_SECONDS)
            if self.cancelled:
                return
            if getattr(self.lounge_controller, "ad_playing", False):
                self.logger.debug("Shopping overlay dismissal skipped while ad is playing")
                return
            if self._last_video_id != video_id:
                return
            try:
                enter_ok = await self.lounge_controller.send_dpad_command(DpadCommand.ENTER)
            except Exception:
                self.logger.warning("Failed to dismiss YouTube Shopping overlay", exc_info=True)
                return
            if enter_ok is False:
                self.logger.warning("Failed to send ENTER for YouTube Shopping overlay")
                return
            self._shopping_dismissed_video = video_id
        finally:
            if self._shopping_key_video_id == video_id:
                self._shopping_key_video_id = None
            if self._shopping_key_task is asyncio.current_task():
                self._shopping_key_task = None

    # Finds the next segment to skip to and skips to it
    async def time_to_segment(self, segments, position, time_start):
        start_next_segment = None
        next_segment = None
        for segment in segments:
            segment_start = segment["start"]
            segment_end = segment["end"]
            is_within_start_range = (
                position < 1 < segment_end and segment_start <= position < segment_end
            )
            is_beyond_current_position = segment_start > position

            if is_within_start_range or is_beyond_current_position:
                next_segment = segment
                start_next_segment = position if is_within_start_range else segment_start
                break
        if start_next_segment:
            time_to_next = (
                (start_next_segment - position - (time.monotonic() - time_start))
                / self.lounge_controller.playback_speed
            ) - self.offset
            await self.skip(time_to_next, next_segment["end"], next_segment["UUID"])

    # Skips to the next segment (waits for the time to pass)
    async def skip(self, time_to, position, uuids):
        await asyncio.sleep(time_to)
        self.logger.info("Skipping segment: seeking to %s", position)
        await asyncio.gather(
            asyncio.create_task(self.lounge_controller.seek_to(position)),
            asyncio.create_task(self.api_helper.mark_viewed_segments(uuids)),
        )

    async def cancel(self):
        self.cancelled = True
        await self.lounge_controller.disconnect()
        if self.task:
            self.task.cancel()
        if self._shopping_key_task:
            self._shopping_key_task.cancel()
        if self.lounge_controller.subscribe_task_watchdog:
            self.lounge_controller.subscribe_task_watchdog.cancel()
        if self.lounge_controller.subscribe_task:
            self.lounge_controller.subscribe_task.cancel()
        pending = (
            self.task,
            self.lounge_controller.subscribe_task_watchdog,
            self.lounge_controller.subscribe_task,
            self._shopping_key_task,
        )
        await asyncio.gather(
            *(task for task in pending if task is not None),
            return_exceptions=True,
        )

    async def initialize_web_session(self):
        await self.lounge_controller.change_web_session(self.web_session)


async def finish(devices, web_session, tcp_connector):
    await asyncio.gather(*(device.cancel() for device in devices), return_exceptions=True)
    await web_session.close()
    await tcp_connector.close()


def handle_signal(signum, frame):
    raise KeyboardInterrupt()


async def main_async(config, debug, http_tracing):
    loop = asyncio.get_running_loop()
    tasks = []  # Save the tasks so the interpreter doesn't garbage collect them
    devices = []  # Save the devices to close them later
    if debug:
        loop.set_debug(True)

    tcp_connector = aiohttp.TCPConnector(ttl_dns_cache=300)

    # Configure session with tracing if enabled
    if http_tracing:
        root_logger = logging.getLogger("aiohttp_trace")
        tracer = AiohttpTracer(root_logger)
        trace_config = aiohttp.TraceConfig()
        trace_config.on_request_start.append(tracer.on_request_start)
        trace_config.on_response_chunk_received.append(tracer.on_response_chunk_received)
        trace_config.on_request_end.append(tracer.on_request_end)
        trace_config.on_request_exception.append(tracer.on_request_exception)
        web_session = aiohttp.ClientSession(
            trust_env=config.use_proxy, connector=tcp_connector, trace_configs=[trace_config]
        )
    else:
        web_session = aiohttp.ClientSession(trust_env=config.use_proxy, connector=tcp_connector)

    api_helper = api_helpers.ApiHelper(config, web_session)
    for i in config.devices:
        device = DeviceListener(api_helper, config, i, debug, web_session)
        devices.append(device)
        await device.initialize_web_session()
        tasks.append(loop.create_task(device.loop()))
        tasks.append(loop.create_task(device.refresh_auth_loop()))
    signal(SIGTERM, handle_signal)
    signal(SIGINT, handle_signal)
    try:
        await asyncio.gather(*tasks)
    except KeyboardInterrupt:
        print("Cancelling tasks and exiting...")
        await finish(devices, web_session, tcp_connector)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        await web_session.close()
        await tcp_connector.close()
        print("Exited")


def main(config, debug, http_tracing):
    asyncio.run(main_async(config, debug, http_tracing))
