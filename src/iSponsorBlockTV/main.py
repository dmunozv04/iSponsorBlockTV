import asyncio
import logging
import math
import time
from signal import SIGINT, SIGTERM, signal
from typing import Optional

import aiohttp

from . import api_helpers, ytlounge
from .debug_helpers import AiohttpTracer


class DeviceListener:
    # YouTube TV clients only honour one-second seek precision. If a seek lands
    # inside the same segment again, retrying it forever traps playback, so
    # space retries out and eventually give up on that segment.
    SKIP_RETRY_COOLDOWN = 30.0
    MAX_SKIP_ATTEMPTS = 3

    def __init__(self, api_helper, config, device, debug: bool, web_session):
        self.task: Optional[asyncio.Task] = None
        self.api_helper = api_helper
        self.offset = device.offset
        self.name = device.name
        self.cancelled = False
        self.logger = logging.getLogger(f"iSponsorBlockTV-{device.screen_id}")
        self.web_session = web_session
        self.lounge_controller = ytlounge.YtLoungeApi(
            device.screen_id, config, api_helper, self.logger
        )
        self._current_video_id = None
        self._last_skip_key = None
        self._last_skip_at = 0.0
        self._skip_attempts = 0

    async def refresh_auth_loop(self):
        """Refresh the lounge authentication token daily until cancelled."""
        while not self.cancelled:
            try:
                await asyncio.sleep(60 * 60 * 24)  # Refresh every 24 hours
                await self.lounge_controller.refresh_auth()
            except Exception:
                pass

    async def is_available(self):
        """Return whether the device is available, treating request errors as unavailable."""
        try:
            return await self.lounge_controller.is_available()
        except Exception:
            return False

    async def _ensure_linked(self):
        """Refresh authentication until the lounge is linked."""
        lounge_controller = self.lounge_controller
        while not lounge_controller.linked():
            try:
                self.logger.debug("Refreshing auth")
                await lounge_controller.refresh_auth()
            except Exception:
                self.logger.debug("Failed to refresh auth, retrying", exc_info=True)
                await asyncio.sleep(10)

    async def _wait_until_available(self):
        """Wait for the device to become available or the listener to be cancelled."""
        while not (await self.is_available()) and not self.cancelled:
            self.logger.debug("Waiting for device to be available")
            await asyncio.sleep(10)

    async def _ensure_connected(self):
        """Connect to the lounge, retrying failures until connected or cancelled."""
        lounge_controller = self.lounge_controller
        try:
            await lounge_controller.connect()
        except Exception:
            self.logger.debug("Failed to connect, retrying", exc_info=True)
        while not lounge_controller.connected() and not self.cancelled:
            # Doesn't connect to the device if it's a kids profile (it's broken)
            self.logger.debug("Waiting for device to be connected")
            await asyncio.sleep(10)
            try:
                await lounge_controller.connect()
            except Exception:
                self.logger.debug("Failed to connect, retrying", exc_info=True)
        self.logger.info("Connected to device %s (%s)", lounge_controller.screen_name, self.name)

    async def _run_subscription(self):
        """Keep the lounge subscription open until an error, disconnect, or cancellation."""
        lounge_controller = self.lounge_controller
        while lounge_controller.connected() and not self.cancelled:
            try:
                self.logger.debug("Subscribing to lounge")
                sub = await lounge_controller.subscribe_monitored(self)
                await sub
                if lounge_controller.connected() and not self.cancelled:
                    self.logger.debug(
                        "Lounge subscription ended; reopening it on the existing session"
                    )
            except asyncio.CancelledError:
                # The watchdog may cancel only the subscription; stay in the
                # loop so it can be reopened. Propagate real shutdowns.
                if self.cancelled:
                    raise
                self.logger.debug("Subscription cancelled, reopening")
            except Exception:
                break

    async def loop(self):
        """Run the connection and subscription lifecycle until cancelled."""
        while not self.cancelled:
            await self._ensure_linked()
            await self._wait_until_available()
            await self._ensure_connected()
            await self._run_subscription()

    # Method called on playback state change
    async def __call__(self, state):
        time_start = time.monotonic()
        if self.task and not self.task.done():
            self.task.cancel()
        self.task = asyncio.create_task(self.process_playstatus(state, time_start))

    def _reset_skip_guard(self):
        self._last_skip_key = None
        self._last_skip_at = 0.0
        self._skip_attempts = 0

    def _may_retry_skip(self, key):
        """Return whether the same segment may be sought to again.

        YouTube TV only seeks with one-second precision, so a seek can land
        inside the segment it was meant to leave. Without this guard every
        playback event would retry the seek and playback would hang.
        """
        if key != self._last_skip_key:
            return True
        if self._skip_attempts >= self.MAX_SKIP_ATTEMPTS:
            self.logger.debug("Giving up on segment after %d skip attempts", self._skip_attempts)
            return False
        elapsed = time.monotonic() - self._last_skip_at
        if elapsed < self.SKIP_RETRY_COOLDOWN:
            self.logger.debug(
                "Skip already attempted %.1f seconds ago; waiting before retrying",
                elapsed,
            )
            return False
        return True

    # Processes the playback state change
    async def process_playstatus(self, state, time_start):
        if state.videoId and state.videoId != self._current_video_id:
            self._current_video_id = state.videoId
            self._reset_skip_guard()
        segments = []
        if state.videoId:
            segments = await self.api_helper.get_segments(state.videoId)
        if state.state.value == 1:  # Playing
            self.logger.info("Playing video %s with %d segments", state.videoId, len(segments))
            if segments:  # If there are segments
                await self.time_to_segment(segments, state.currentTime, time_start)

    # Finds the next segment to skip to and skips to it
    async def time_to_segment(self, segments, position, time_start):
        start_next_segment = None
        next_segment = None
        for segment in segments:
            segment_start = segment["start"]
            segment_end = segment["end"]
            is_within_start_range = segment_start <= position < segment_end
            is_beyond_current_position = segment_start > position

            if is_within_start_range or is_beyond_current_position:
                next_segment = segment
                start_next_segment = position if is_within_start_range else segment_start
                break
        if start_next_segment is not None:
            time_to_next = (
                (start_next_segment - position - (time.monotonic() - time_start))
                / self.lounge_controller.playback_speed
            ) - self.offset
            # Seek to the next whole second past the segment: TV clients only
            # honour second precision, so a fractional end could be rounded
            # back inside the segment.
            target = math.ceil(next_segment["end"])
            key = (tuple(next_segment["UUID"]), target)
            if not self._may_retry_skip(key):
                return
            await self.skip(time_to_next, target, next_segment["UUID"])

    # Skips to the next segment (waits for the time to pass)
    async def skip(self, time_to, position, uuids):
        await asyncio.sleep(time_to)
        key = (tuple(uuids), position)
        if key != self._last_skip_key:
            self._last_skip_key = key
            self._skip_attempts = 0
        self._skip_attempts += 1
        self._last_skip_at = time.monotonic()
        self.logger.info("Skipping segment: seeking to %s", position)
        await asyncio.gather(
            self.lounge_controller.seek_to(position),
            self.api_helper.mark_viewed_segments(uuids),
            return_exceptions=True,
        )

    async def cancel(self):
        self.cancelled = True
        await self.lounge_controller.disconnect()
        pending = [
            self.task,
            self.lounge_controller.subscribe_task_watchdog,
            self.lounge_controller.subscribe_task,
        ]
        pending = [task for task in pending if task is not None]
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)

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
