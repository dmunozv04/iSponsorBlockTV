import asyncio
import logging
import os
import time
from signal import SIGINT, SIGTERM, signal
from typing import Optional

import aiohttp

from . import api_helpers, ytlounge
from .content_filter import ContentFilter
from .debug_helpers import AiohttpTracer


class DeviceListener:
    def __init__(self, api_helper, config, device, debug: bool, web_session, content_filter=None):
        self.content_filter = content_filter
        self.filter_task: Optional[asyncio.Task] = None
        self.filtered_video = None
        self.recent_skips = []
        self.left_video = None
        self.verdict = None
        self.action = ""
        self.state_time = time.time()
        self.status_changed: Optional[asyncio.Event] = None
        self.task: Optional[asyncio.Task] = None
        self.api_helper = api_helper
        self.offset = device.offset
        self.name = device.name
        self.cancelled = False
        self.logger = logging.getLogger(f"iSponsorBlockTV-{device.name}")
        self.web_session = web_session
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
        self.state_time = time.time()
        self.notify()
        if self.left_video and state.videoId == self.left_video and state.state.value == 1:
            self.left_video = self.filtered_video = None  # Played again after leaving it
        self.start_filter(state.videoId)
        try:
            self.task.cancel()
        except BaseException:
            pass
        self.task = asyncio.create_task(self.process_playstatus(state, time_start))

    def notify(self, action=None):
        """Something shown in the control panel changed"""
        if action is not None:
            self.action = action
        if self.status_changed:
            self.status_changed.set()

    def status(self):
        controller = self.lounge_controller
        connected = controller.connected()
        status = {"nome": self.name, "conectada": connected, "agora": None}
        if not connected or not controller.current_video_id:
            return status
        verdict = self.verdict
        if verdict and verdict.info.video_id != controller.current_video_id:
            verdict = None  # Still checking the new video
        playback = controller.playback
        status["agora"] = {
            "video_id": controller.current_video_id,
            "estado": playback.state.name.lower(),
            "posicao": playback.currentTime or 0,
            "duracao": controller.duration,
            "velocidade": controller.playback_speed,
            "medido": self.state_time,
            "acao": self.action,
            **(self.content_filter.entry(verdict, self.name) if verdict else {}),
        }
        return status

    # Checks each new video once. It has its own task because self.task is
    # cancelled every time the playback state changes
    def start_filter(self, video_id):
        if not self.content_filter or video_id == self.filtered_video:
            return
        self.filtered_video = video_id
        self.verdict = None
        self.notify("verificando" if video_id else "")
        if self.filter_task:
            self.filter_task.cancel()
            self.filter_task = None
        if video_id:
            self.filter_task = asyncio.create_task(self.filter_video(video_id))

    def recheck(self):
        """The settings or the lists changed: the video being played is judged again"""
        video_id = self.lounge_controller.current_video_id
        if (
            self.lounge_controller.connected()
            and self.verdict
            and self.verdict.info.video_id == video_id
            and self.filter_task.done()
            and not self.action  # Already being replaced or ended
        ):
            self.filter_task = asyncio.create_task(self.filter_video(video_id, self.verdict))

    async def filter_video(self, video_id, previous=None):
        try:
            verdict = await self.content_filter.check(video_id)
            if previous and not verdict.info.channel_id:
                return  # No data this time: keep what is known
            # A new check only goes to the history if the outcome is another one
            if not previous or verdict.blocked != previous.blocked:
                self.content_filter.record(verdict, self.name)
            self.verdict = verdict
            self.notify("")
            if previous == verdict and not self.content_filter.should_skip(verdict):
                return
            mode = (
                ""
                if self.content_filter.should_skip(verdict) or not verdict.blocked
                else ("\n  (só registrado: o filtro está desligado ou em modo observar)")
            )
            self.logger.info("Assistindo: %s%s", verdict.describe(), mode)
            if self.content_filter.should_skip(verdict):
                await self.skip_video(video_id)
        except Exception:
            self.logger.exception("Filter failed for video %s", video_id)

    async def still_playing(self, video_id, seconds):
        await asyncio.sleep(seconds)
        return self.lounge_controller.current_video_id == video_id

    async def skip_video(self, video_id):
        controller = self.lounge_controller
        self.notify("trocando")
        await controller.pause()  # Hold it while looking for something else
        now = time.monotonic()
        self.recent_skips = [t for t in self.recent_skips if now - t < 120] + [now]
        if len(self.recent_skips) <= self.content_filter.settings["max_pulos_seguidos"]:
            target = await self.content_filter.replacement()
            if not target:  # No allowed channel available: what YouTube would play next
                target = controller.up_next
                if target and (await self.content_filter.check(target)).blocked:
                    target = None
            if target and target != video_id:
                self.logger.info("Playing %s instead of %s", target, video_id)
                await controller.play_video(target)
                if not await self.still_playing(video_id, 6):
                    return
        # Nothing to play instead, or too many skips in a row: jump to the end
        self.notify("encerrando")
        self.logger.info("Ending blocked video %s", video_id)
        if controller.duration > 5:
            await controller.seek_to(controller.duration - 1)
            await self.still_playing(video_id, 3)
        if controller.is_playing(video_id):
            await controller.pause()
        self.left_video = video_id
        self.notify("encerrado")

    # Processes the playback state change
    async def process_playstatus(self, state, time_start):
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
        if self.filter_task:
            self.filter_task.cancel()
        if self.lounge_controller.subscribe_task_watchdog:
            self.lounge_controller.subscribe_task_watchdog.cancel()
        if self.lounge_controller.subscribe_task:
            self.lounge_controller.subscribe_task.cancel()
        await asyncio.gather(
            self.task,
            self.lounge_controller.subscribe_task_watchdog,
            self.lounge_controller.subscribe_task,
            return_exceptions=True,
        )

    async def initialize_web_session(self):
        await self.lounge_controller.change_web_session(self.web_session)


async def finish(devices, web_session, tcp_connector):
    await asyncio.gather(*(device.cancel() for device in devices), return_exceptions=True)
    await web_session.close()
    await tcp_connector.close()


async def shut_down(devices):
    """Leaves the TVs and ends the process. The device loops swallow their cancellation,
    so waiting for them would hang until systemd killed the process (90 s)"""
    try:
        await asyncio.wait_for(
            asyncio.gather(
                *(device.lounge_controller.disconnect() for device in devices),
                return_exceptions=True,
            ),
            3,
        )
    except asyncio.TimeoutError:
        pass
    print("Exited", flush=True)
    logging.shutdown()
    os._exit(0)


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
    content_filter = ContentFilter(config.data_dir, web_session)
    status_changed = asyncio.Event()
    for i in config.devices:
        device = DeviceListener(api_helper, config, i, debug, web_session, content_filter)
        device.status_changed = status_changed
        devices.append(device)
        await device.initialize_web_session()
        tasks.append(loop.create_task(device.loop()))
        tasks.append(loop.create_task(device.refresh_auth_loop()))
    tasks.append(loop.create_task(status_loop(content_filter, devices, status_changed)))
    tasks.append(loop.create_task(content_filter.aislist_loop()))
    tasks.append(loop.create_task(settings_loop(content_filter, devices)))
    ending = []

    def handle_signal(*_):
        if not ending:
            ending.append(asyncio.run_coroutine_threadsafe(shut_down(devices), loop))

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


# Written when something changes, and every 15 s as a heartbeat. The control panel
# works out the position in between, which spares the SD card
async def status_loop(content_filter, devices, changed):
    while True:
        changed.clear()
        try:
            content_filter.write_status([d.status() for d in devices])
        except Exception as error:  # Never stop the filter because of the panel
            content_filter.logger.warning("Não consegui gravar o estado: %s", error)
        await asyncio.sleep(1)
        try:
            await asyncio.wait_for(changed.wait(), 14)
        except asyncio.TimeoutError:
            pass


async def settings_loop(content_filter, devices):
    generation = content_filter.generation
    while True:
        await asyncio.sleep(3)
        try:
            content_filter.reload()
            if content_filter.generation != generation:
                generation = content_filter.generation
                for device in devices:
                    device.recheck()
        except Exception:
            content_filter.logger.exception("Could not apply the new settings")


def main(config, debug, http_tracing):
    asyncio.run(main_async(config, debug, http_tracing))
