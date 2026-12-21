import asyncio
import logging
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from aiohttp import ClientTimeout
from pyytlounge.models import DpadCommand
from textual.widgets import Checkbox

from iSponsorBlockTV import constants
from iSponsorBlockTV.api_helpers import ApiHelper
from iSponsorBlockTV.helpers import Config
from iSponsorBlockTV.main import DeviceListener
from iSponsorBlockTV.setup_wizard import ShoppingOverlayManager
from iSponsorBlockTV.shopping_overlays import (
    ShoppingOverlay,
    parse_shopping_overlays,
    select_next_overlay,
    shopping_dismiss_delay,
)
from iSponsorBlockTV.ytlounge import YtLoungeApi


def _shopping_entry(
    trigger_ms,
    timeout_ms,
    title,
    action_type="TIMELY_ACTION_TYPE_SHOPPING",
    action_buttons=None,
):
    renderer = {
        "type": action_type,
        "triggerTimeMs": trigger_ms,
        "timeoutMs": timeout_ms,
    }
    if action_buttons is None:
        action_buttons = [
            {
                "shoppingTimelyActionRenderer": {
                    "title": {"content": title},
                    "subtitle": {"content": "Unavailable"},
                }
            }
        ]
    renderer["actionButtons"] = action_buttons
    return {"timelyActionRenderer": renderer}


def _shopping_response(title="Example Shopping Mat"):
    return {
        "playerOverlays": {
            "playerOverlayRenderer": {
                "timelyActionRenderers": [_shopping_entry(58661, 55422, title)]
            }
        }
    }


class SetupWizardOptionTest(unittest.TestCase):
    """Tests and helpers for SetupWizardOptionTest."""

    def test_checkbox_reads_and_writes_dismiss_option(self):
        """Test that checkbox reads and writes dismiss option."""
        config = SimpleNamespace(dismiss_shopping_overlays=False)
        manager = ShoppingOverlayManager(config)

        widgets = list(manager.compose())

        checkbox = widgets[-1]
        self.assertIsInstance(checkbox, Checkbox)
        self.assertFalse(checkbox.value)
        self.assertEqual(checkbox.id, "dismiss-shopping-switch")
        manager.changed_dismiss_shopping(SimpleNamespace(checkbox=SimpleNamespace(value=True)))
        self.assertTrue(config.dismiss_shopping_overlays)


class ConfigTest(unittest.TestCase):
    """Tests and helpers for ConfigTest."""

    def test_shopping_overlay_flag_defaults_off_and_persists(self):
        """Test that shopping overlay flag defaults off and persists."""
        with tempfile.TemporaryDirectory() as data_dir:
            config = Config(data_dir)
            self.assertFalse(config.dismiss_shopping_overlays)
            config.dismiss_shopping_overlays = True
            config.save()
            self.assertTrue(Config(data_dir).dismiss_shopping_overlays)


class ParseShoppingOverlaysTest(unittest.TestCase):
    """Tests and helpers for ParseShoppingOverlaysTest."""

    def test_extracts_and_sorts_shopping_only(self):
        """Test that extracts and sorts shopping only."""
        response = {
            "playerOverlays": {
                "playerOverlayRenderer": {
                    "timelyActionRenderers": [
                        _shopping_entry(114084, 41625, "Example Product Two"),
                        _shopping_entry(58661, 55422, "Example Shopping Mat"),
                        _shopping_entry(90000, 10000, "Survey", "TIMELY_ACTION_TYPE_SURVEY"),
                        {"timelyActionRenderer": {"type": "TIMELY_ACTION_TYPE_SHOPPING"}},
                        "not-a-dict",
                    ]
                }
            }
        }

        overlays = parse_shopping_overlays(response)

        self.assertEqual(
            overlays,
            [
                ShoppingOverlay(58661, 55422, "Example Shopping Mat"),
                ShoppingOverlay(114084, 41625, "Example Product Two"),
            ],
        )
        self.assertAlmostEqual(overlays[0].trigger_seconds, 58.661)
        self.assertAlmostEqual(overlays[0].end_seconds, 114.083)

    def test_missing_or_malformed_response_is_empty(self):
        """Test that missing or malformed response is empty."""
        for response in (None, [], {}, {"playerOverlays": None}, {"playerOverlays": {}}):
            self.assertEqual(parse_shopping_overlays(response), [])

    def test_malformed_action_buttons_and_timestamps_are_ignored(self):
        """Test that malformed action buttons and timestamps are ignored."""
        response = {
            "playerOverlays": {
                "playerOverlayRenderer": {
                    "timelyActionRenderers": [
                        _shopping_entry(1000, 1000, "Bad Buttons", action_buttons=123),
                        _shopping_entry(1000, 1000, "Bad Type", action_type="OTHER"),
                        _shopping_entry(True, 1000, "Bool Trigger"),
                        _shopping_entry(-1, 1000, "Negative Trigger"),
                        _shopping_entry(2000, -1, "Negative Timeout"),
                    ]
                }
            }
        }

        overlays = parse_shopping_overlays(response)

        self.assertEqual(overlays, [ShoppingOverlay(2000, 0, "Negative Timeout")])

    def test_title_shapes(self):
        """Test that title shapes."""
        cases = (
            ("Plain title", "Plain title"),
            ({"simpleText": "Simple title"}, "Simple title"),
            ({"content": {"simpleText": "Nested title"}}, "Nested title"),
            ({"runs": [{"text": "Run "}, {"text": "title"}]}, "Run title"),
            ({"simpleText": "", "content": "Content title"}, "Content title"),
        )
        for title_value, expected in cases:
            response = {
                "playerOverlays": {
                    "playerOverlayRenderer": {
                        "timelyActionRenderers": [
                            _shopping_entry(
                                1000,
                                1000,
                                "",
                                action_buttons=[
                                    {"shoppingTimelyActionRenderer": {"title": title_value}}
                                ],
                            )
                        ]
                    }
                }
            }
            overlays = parse_shopping_overlays(response)
            self.assertEqual(len(overlays), 1)
            self.assertEqual(overlays[0].title, expected)


class SelectAndDelayTest(unittest.TestCase):
    """Tests and helpers for SelectAndDelayTest."""

    def setUp(self):
        """Handle setUp."""
        self.overlays = [
            ShoppingOverlay(58661, 55422, "Example Shopping Mat"),
            ShoppingOverlay(114084, 41625, "Example Product Two"),
        ]

    def test_select_next_overlay(self):
        """Test that select next overlay."""
        self.assertEqual(select_next_overlay(self.overlays, 0).title, "Example Shopping Mat")
        self.assertEqual(select_next_overlay(self.overlays, 100).title, "Example Shopping Mat")
        self.assertEqual(select_next_overlay(self.overlays, 120).title, "Example Product Two")
        self.assertIsNone(select_next_overlay(self.overlays, 155.8))

    def test_select_zero_timeout_at_trigger_instant(self):
        """Test that select zero timeout at trigger instant."""
        overlay = ShoppingOverlay(0, 0, "No Timeout")
        self.assertEqual(select_next_overlay([overlay], 0.0), overlay)

    def test_delay_before_trigger(self):
        """Test that delay before trigger."""
        delay = shopping_dismiss_delay(self.overlays[0], 0.0, 0.0, 1.0)
        self.assertAlmostEqual(delay, 58.661 + 0.75)

    def test_delay_accounts_for_elapsed_and_speed(self):
        """Test that delay accounts for elapsed and speed."""
        delay = shopping_dismiss_delay(self.overlays[0], 0.0, 1.0, 2.0)
        self.assertAlmostEqual(delay, (58.661 - 2.0) / 2.0 + 0.75)

    def test_delay_inside_active_range_is_settle_only(self):
        """Test that delay inside active range is settle only."""
        delay = shopping_dismiss_delay(self.overlays[0], 60.0, 0.0, 1.0)
        self.assertAlmostEqual(delay, 0.75)
        self.assertAlmostEqual(shopping_dismiss_delay(self.overlays[0], 60.0, 2.0, 1.0), 0.75)

    def test_settle_time_is_not_divided_by_playback_speed(self):
        """Test that settle time is not divided by playback speed."""
        overlay = ShoppingOverlay(10000, 5000, "Example")
        before = shopping_dismiss_delay(overlay, 9.999, 0.0, 2.0)
        after = shopping_dismiss_delay(overlay, 10.0, 0.0, 2.0)
        self.assertAlmostEqual(before, 0.001 / 2.0 + 0.75)
        self.assertAlmostEqual(after, 0.75)


class FakeResponse:
    """Tests and helpers for FakeResponse."""

    def __init__(self, status=200, payload=None, error=None):
        self.status = status
        self.payload = payload
        self.error = error

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def json(self, content_type=None):
        """Handle json."""
        if self.error:
            raise self.error
        return self.payload


class FakeSession:
    """Tests and helpers for FakeSession."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def post(self, url, **kwargs):
        """Handle post."""
        self.calls.append((url, kwargs))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class ApiHelperShoppingTest(unittest.IsolatedAsyncioTestCase):
    """Tests and helpers for ApiHelperShoppingTest."""

    @staticmethod
    def _make_helper(session):
        """Build an ApiHelper with a fake HTTP session."""
        config = SimpleNamespace(
            apikey="",
            skip_categories=["sponsor"],
            channel_whitelist=[],
            skip_count_tracking=True,
            devices=[],
            minimum_skip_length=1,
            sponsorblock_api_url="https://sponsor.ajay.app/api/",
        )
        return ApiHelper(config, session)

    async def test_fetches_parses_and_passes_timeout(self):
        """Test that fetches parses and passes timeout."""
        session = FakeSession([FakeResponse(payload=_shopping_response())])
        helper = self._make_helper(session)

        overlays = await helper.get_shopping_overlays("api-success-case")

        self.assertIsInstance(overlays, tuple)
        self.assertEqual(overlays, (ShoppingOverlay(58661, 55422, "Example Shopping Mat"),))
        url, kwargs = session.calls[0]
        self.assertEqual(url, constants.Youtube_next_api)
        self.assertEqual(kwargs["json"]["videoId"], "api-success-case")
        self.assertEqual(
            kwargs["json"]["context"]["client"]["clientVersion"],
            constants.Youtube_next_client_version,
        )
        self.assertIn("timeout", kwargs)
        self.assertIsInstance(kwargs["timeout"], ClientTimeout)
        self.assertEqual(kwargs["timeout"].total, 5.0)

    async def test_http_failure_is_not_cached(self):
        """Test that http failure is not cached."""
        session = FakeSession(
            [
                FakeResponse(status=500),
                FakeResponse(payload=_shopping_response()),
            ]
        )
        helper = self._make_helper(session)

        self.assertEqual(await helper.get_shopping_overlays("api-retry-case"), ())
        overlays = await helper.get_shopping_overlays("api-retry-case")
        self.assertEqual(len(overlays), 1)
        self.assertEqual(len(await helper.get_shopping_overlays("api-retry-case")), 1)
        self.assertEqual(len(session.calls), 2)

    async def test_network_failure_is_not_cached(self):
        """Test that network failure is not cached."""
        session = FakeSession(
            [
                OSError("offline"),
                FakeResponse(payload=_shopping_response()),
            ]
        )
        helper = self._make_helper(session)

        self.assertEqual(await helper.get_shopping_overlays("api-network-case"), ())
        self.assertEqual(len(await helper.get_shopping_overlays("api-network-case")), 1)
        self.assertEqual(len(session.calls), 2)


class FakeLounge:
    """Tests and helpers for FakeLounge."""

    playback_speed = 1.0

    def __init__(self, responses=None):
        self.commands = []
        self.responses = list(responses or [])
        self.ad_playing = False
        self.seek_calls = []
        self.subscribe_task = None
        self.subscribe_task_watchdog = None
        self.on_command = None

    async def send_dpad_command(self, command):
        """Handle send dpad command."""
        self.commands.append(command)
        if self.on_command:
            self.on_command(command)
        if self.responses:
            response = self.responses.pop(0)
            if isinstance(response, Exception):
                raise response
            return response
        return True

    async def seek_to(self, position):
        """Handle seek to."""
        self.seek_calls.append(position)
        return True

    @staticmethod
    async def disconnect():
        """Pretend to disconnect from the TV."""
        return True


class FakeApi:
    """Tests and helpers for FakeApi."""

    def __init__(self, overlays, segments=None):
        self.overlays = overlays
        self.segments = segments or []
        self.segment_calls = 0
        self.overlay_calls = 0
        self.viewed = []

    async def get_segments(self, _video_id):
        """Handle get segments."""
        self.segment_calls += 1
        return self.segments

    async def get_shopping_overlays(self, _video_id):
        """Handle get shopping overlays."""
        self.overlay_calls += 1
        return self.overlays

    async def mark_viewed_segments(self, uuids):
        """Handle mark viewed segments."""
        self.viewed.append(uuids)


class SlowOverlayApi(FakeApi):
    """Tests and helpers for SlowOverlayApi."""

    def __init__(self, overlays, segments=None):
        super().__init__(overlays, segments)
        self.overlay_started = asyncio.Event()
        self.overlay_release = asyncio.Event()

    async def get_shopping_overlays(self, _video_id):
        """Handle get shopping overlays."""
        self.overlay_calls += 1
        self.overlay_started.set()
        await self.overlay_release.wait()
        return self.overlays


class BlockingFirstOverlayApi(FakeApi):
    """Tests and helpers for BlockingFirstOverlayApi."""

    def __init__(self, overlays):
        super().__init__(overlays)
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.first = True

    async def get_shopping_overlays(self, _video_id):
        """Handle get shopping overlays."""
        self.overlay_calls += 1
        if self.first:
            self.first = False
            self.started.set()
            await self.release.wait()
        return self.overlays


def _state(video_id="vid1", current_time=0.0, state_value=1):
    return SimpleNamespace(
        videoId=video_id,
        state=SimpleNamespace(value=state_value),
        currentTime=current_time,
    )


class DeviceListenerShoppingTest(unittest.IsolatedAsyncioTestCase):
    """Tests and helpers for DeviceListenerShoppingTest."""

    @staticmethod
    def _make_listener(enabled=True, overlays=None, lounge=None, api=None):
        """Create a listener with fake API, Lounge, and config objects."""
        config = SimpleNamespace(
            join_name="test",
            mute_ads=True,
            skip_ads=True,
            auto_play=True,
            dismiss_shopping_overlays=enabled,
        )
        device = SimpleNamespace(screen_id="screen", name="Test TV", offset=0)
        if overlays is None:
            overlays = [ShoppingOverlay(0, 10000, "Example Shopping Mat")]
        if api is None:
            api = FakeApi(overlays)
        listener = DeviceListener(api, config, device, False, None)
        listener.lounge_controller = lounge or FakeLounge()
        return listener, api

    @staticmethod
    async def _process(listener, state, time_start=None):
        """Run process_playstatus without waiting for real timing delays."""
        with (
            patch("iSponsorBlockTV.main.shopping_dismiss_delay", return_value=0.0),
            patch("iSponsorBlockTV.main.DEFAULT_KEY_GAP_SECONDS", 0.0),
        ):
            await listener.process_playstatus(state, time_start or time.monotonic())

    async def test_dismisses_once_per_video_with_down_then_enter(self):
        """Test that dismisses once per video with down then enter."""
        listener, api = self._make_listener()
        state = _state()
        await self._process(listener, state)
        await self._process(listener, state)
        self.assertEqual(listener.lounge_controller.commands, [DpadCommand.DOWN, DpadCommand.ENTER])
        self.assertEqual(api.overlay_calls, 1)
        self.assertEqual(listener._shopping_dismissed_video, "vid1")

    async def test_effective_position_selects_next_cue_after_slow_lookup(self):
        """Test that effective position selects next cue after slow lookup."""
        overlays = [
            ShoppingOverlay(0, 1000, "Expired"),
            ShoppingOverlay(1500, 10000, "Next"),
        ]
        listener, _ = self._make_listener(overlays=overlays)
        listener._last_video_id = "vid1"
        with (
            patch("iSponsorBlockTV.main.shopping_dismiss_delay", return_value=0.0),
            patch("iSponsorBlockTV.main.DEFAULT_KEY_GAP_SECONDS", 0.0),
        ):
            await listener.dismiss_shopping_overlay(overlays, 0.0, time.monotonic() - 1.0, "vid1")
        self.assertEqual(listener.lounge_controller.commands, [DpadCommand.DOWN, DpadCommand.ENTER])

    async def test_uses_first_cue_when_video_has_several(self):
        """Test that uses first cue when video has several."""
        overlays = [
            ShoppingOverlay(0, 10000, "First Cue"),
            ShoppingOverlay(20000, 10000, "Second Cue"),
        ]
        listener, api = self._make_listener(overlays=overlays)
        await self._process(listener, _state())
        self.assertEqual(listener.lounge_controller.commands, [DpadCommand.DOWN, DpadCommand.ENTER])
        self.assertEqual(api.overlay_calls, 1)

    async def test_new_video_gets_its_own_dismissal(self):
        """Test that new video gets its own dismissal."""
        listener, _ = self._make_listener()
        for video_id in ("vid1", "vid2"):
            await self._process(listener, _state(video_id))
        self.assertEqual(
            listener.lounge_controller.commands,
            [
                DpadCommand.DOWN,
                DpadCommand.ENTER,
                DpadCommand.DOWN,
                DpadCommand.ENTER,
            ],
        )

    async def test_replaying_after_stop_clears_dismissed_state(self):
        """Test that replaying after stop clears dismissed state."""
        listener, api = self._make_listener()
        await self._process(listener, _state("vid1"))
        await self._process(listener, _state("", state_value=0))
        await self._process(listener, _state("vid1"))
        self.assertEqual(
            listener.lounge_controller.commands,
            [
                DpadCommand.DOWN,
                DpadCommand.ENTER,
                DpadCommand.DOWN,
                DpadCommand.ENTER,
            ],
        )
        self.assertEqual(api.overlay_calls, 2)

    async def test_disabled_does_not_fetch_or_press(self):
        """Test that disabled does not fetch or press."""
        listener, api = self._make_listener(enabled=False)
        await self._process(listener, _state())
        self.assertEqual(api.overlay_calls, 0)
        self.assertEqual(listener.lounge_controller.commands, [])

    async def test_paused_state_does_not_fetch_overlays_or_press(self):
        """Test that paused state does not fetch overlays or press."""
        listener, api = self._make_listener()
        await self._process(listener, _state(state_value=2))
        self.assertEqual(api.overlay_calls, 0)
        self.assertEqual(listener.lounge_controller.commands, [])

    async def test_skips_keys_while_ad_is_playing(self):
        """Test that skips keys while ad is playing."""
        listener, api = self._make_listener()
        listener.lounge_controller.ad_playing = True
        await self._process(listener, _state())
        self.assertEqual(listener.lounge_controller.commands, [])
        self.assertIsNone(listener._shopping_dismissed_video)
        self.assertEqual(api.overlay_calls, 1)

    async def test_failed_down_does_not_send_enter_or_mark_dismissed(self):
        """Test that failed down does not send enter or mark dismissed."""
        lounge = FakeLounge([False])
        listener, api = self._make_listener(lounge=lounge)
        await self._process(listener, _state())
        self.assertEqual(lounge.commands, [DpadCommand.DOWN])
        self.assertIsNone(listener._shopping_dismissed_video)

        await self._process(listener, _state())
        self.assertEqual(lounge.commands, [DpadCommand.DOWN, DpadCommand.DOWN, DpadCommand.ENTER])
        self.assertEqual(listener._shopping_dismissed_video, "vid1")
        self.assertEqual(api.overlay_calls, 2)

    async def test_failed_enter_is_not_retried_with_second_down(self):
        """Test that failed enter is not retried with second down."""
        lounge = FakeLounge([True, False])
        listener, _ = self._make_listener(lounge=lounge)
        await self._process(listener, _state())
        self.assertEqual(lounge.commands, [DpadCommand.DOWN, DpadCommand.ENTER])
        self.assertIsNone(listener._shopping_dismissed_video)
        self.assertEqual(listener._shopping_down_video, "vid1")

        await self._process(listener, _state())
        self.assertEqual(lounge.commands, [DpadCommand.DOWN, DpadCommand.ENTER])

    async def test_ad_playing_flip_during_key_gap_prevents_enter(self):
        """Test that ad playing flip during key gap prevents enter."""
        lounge = FakeLounge()
        lounge.on_command = lambda command: setattr(
            lounge,
            "ad_playing",
            command == DpadCommand.DOWN,
        )
        listener, _ = self._make_listener(lounge=lounge)
        with (
            patch("iSponsorBlockTV.main.shopping_dismiss_delay", return_value=0.0),
            patch("iSponsorBlockTV.main.DEFAULT_KEY_GAP_SECONDS", 0.01),
        ):
            await listener.process_playstatus(_state(), time.monotonic())
        self.assertEqual(lounge.commands, [DpadCommand.DOWN])
        self.assertIsNone(listener._shopping_dismissed_video)

    async def test_video_change_during_key_gap_prevents_enter(self):
        """Test that video change during key gap prevents enter."""
        listener, _ = self._make_listener()
        listener.lounge_controller.on_command = lambda command: setattr(
            listener, "_last_video_id", "other"
        )
        with (
            patch("iSponsorBlockTV.main.shopping_dismiss_delay", return_value=0.0),
            patch("iSponsorBlockTV.main.DEFAULT_KEY_GAP_SECONDS", 0.01),
        ):
            await listener.process_playstatus(_state(), time.monotonic())
        self.assertEqual(listener.lounge_controller.commands, [DpadCommand.DOWN])
        self.assertIsNone(listener._shopping_dismissed_video)

    async def test_cancel_stops_in_flight_key_task(self):
        """Test that cancel stops in flight key task."""
        listener, _ = self._make_listener()
        with (
            patch("iSponsorBlockTV.main.shopping_dismiss_delay", return_value=0.0),
            patch("iSponsorBlockTV.main.DEFAULT_KEY_GAP_SECONDS", 0.2),
        ):
            task = asyncio.create_task(listener.process_playstatus(_state(), time.monotonic()))
            for _ in range(100):
                if listener.lounge_controller.commands:
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(listener.lounge_controller.commands, [DpadCommand.DOWN])
            await listener.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(listener.lounge_controller.commands, [DpadCommand.DOWN])
        self.assertIsNone(listener._shopping_key_task)

    async def test_device_listener_call_replaces_cancelled_lookup(self):
        """Test that device listener call replaces cancelled lookup."""
        api = BlockingFirstOverlayApi([ShoppingOverlay(0, 10000, "Example Shopping Mat")])
        listener, _ = self._make_listener(api=api)
        state = _state()
        with (
            patch("iSponsorBlockTV.main.shopping_dismiss_delay", return_value=0.0),
            patch("iSponsorBlockTV.main.DEFAULT_KEY_GAP_SECONDS", 0.0),
        ):
            await listener(state)
            await asyncio.wait_for(api.started.wait(), 1.0)
            await listener(state)
            for _ in range(100):
                if listener.lounge_controller.commands:
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(
                listener.lounge_controller.commands,
                [DpadCommand.DOWN, DpadCommand.ENTER],
            )
            self.assertEqual(api.overlay_calls, 2)
            api.release.set()
            await asyncio.gather(listener.task, return_exceptions=True)
            await asyncio.sleep(0.01)
        self.assertEqual(listener._shopping_dismissed_video, "vid1")

    async def test_slow_overlay_lookup_does_not_delay_segment_skip(self):
        """Test that slow overlay lookup does not delay segment skip."""
        segments = [{"start": 0.05, "end": 10, "UUID": "segment-1"}]
        api = SlowOverlayApi([ShoppingOverlay(0, 10000, "Example Shopping Mat")], segments=segments)
        listener, _ = self._make_listener(api=api)
        task = None
        with (
            patch("iSponsorBlockTV.main.shopping_dismiss_delay", return_value=0.0),
            patch("iSponsorBlockTV.main.DEFAULT_KEY_GAP_SECONDS", 0.0),
        ):
            task = asyncio.create_task(listener.process_playstatus(_state(), time.monotonic()))
            await asyncio.wait_for(api.overlay_started.wait(), 1.0)
            for _ in range(100):
                if listener.lounge_controller.seek_calls:
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(listener.lounge_controller.seek_calls, [10])
            self.assertEqual(api.viewed, ["segment-1"])
            api.overlay_release.set()
            await asyncio.wait_for(task, 1.0)
        self.assertEqual(listener.lounge_controller.commands, [DpadCommand.DOWN, DpadCommand.ENTER])

    async def test_send_exception_does_not_mark_dismissed(self):
        """Test that send exception does not mark dismissed."""
        lounge = FakeLounge([RuntimeError("remote failed")])
        listener, _ = self._make_listener(lounge=lounge)
        await self._process(listener, _state())
        self.assertEqual(lounge.commands, [DpadCommand.DOWN])
        self.assertIsNone(listener._shopping_dismissed_video)

    async def test_expired_overlay_is_not_dismissed(self):
        """Test that expired overlay is not dismissed."""
        overlays = [ShoppingOverlay(0, 1000, "Expired")]
        listener, _ = self._make_listener(overlays=overlays)
        await self._process(listener, _state(), time.monotonic() - 2.0)
        self.assertEqual(listener.lounge_controller.commands, [])
        self.assertIsNone(listener._shopping_dismissed_video)

    async def test_overlay_expiring_before_key_sequence_is_skipped(self):
        """Test that overlay expiring before key sequence is skipped."""
        overlays = [ShoppingOverlay(0, 2000, "Almost Expired")]
        listener, _ = self._make_listener(overlays=overlays)
        time_start = time.monotonic() - 1.89
        with (
            patch("iSponsorBlockTV.main.shopping_dismiss_delay", return_value=0.0),
            patch("iSponsorBlockTV.main.DEFAULT_KEY_GAP_SECONDS", 0.2),
        ):
            await listener.process_playstatus(_state(), time_start)
        self.assertEqual(listener.lounge_controller.commands, [])

    async def test_cancellation_between_keys_finishes_sequence_once(self):
        """Test that cancellation between keys finishes sequence once."""
        listener, _ = self._make_listener()
        state = _state()
        with (
            patch("iSponsorBlockTV.main.shopping_dismiss_delay", return_value=0.0),
            patch("iSponsorBlockTV.main.DEFAULT_KEY_GAP_SECONDS", 0.05),
        ):
            task = asyncio.create_task(listener.process_playstatus(state, time.monotonic()))
            for _ in range(100):
                if listener.lounge_controller.commands:
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(listener.lounge_controller.commands, [DpadCommand.DOWN])
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            await asyncio.sleep(0.08)
        self.assertEqual(listener.lounge_controller.commands, [DpadCommand.DOWN, DpadCommand.ENTER])
        self.assertEqual(listener._shopping_dismissed_video, "vid1")

        await self._process(listener, state)
        self.assertEqual(listener.lounge_controller.commands, [DpadCommand.DOWN, DpadCommand.ENTER])


class YtLoungeAdStateTest(unittest.IsolatedAsyncioTestCase):
    """Tests and helpers for YtLoungeAdStateTest."""

    @staticmethod
    def _make_api():
        """Build a YtLoungeApi with ads not muted or skipped."""
        config = SimpleNamespace(
            join_name="test",
            mute_ads=False,
            skip_ads=False,
            auto_play=True,
        )
        return YtLoungeApi(
            "screen",
            config,
            None,
            logging.getLogger("test-ytlounge-ad-state"),
        )

    async def test_ad_playing_resets_when_content_plays_without_mute_ads(self):
        """Test that ad playing resets when content plays without mute ads."""
        api = self._make_api()
        await api._process_event(
            "adPlaying",
            [
                {
                    "adTitle": "Test ad",
                    "isBumper": "false",
                    "isSkippable": "false",
                    "isSkipEnabled": "false",
                    "clickThroughUrl": "",
                    "adSystem": "",
                    "adNextParams": "",
                    "adState": "1",
                    "contentVideoId": "",
                    "duration": "15",
                    "currentTime": "0",
                }
            ],
        )
        self.assertTrue(api.ad_playing)
        await api._process_event("nowPlaying", [{"state": "1"}])
        self.assertFalse(api.ad_playing)

    async def test_on_state_change_playing_clears_ad_flag(self):
        """Test that on state change playing clears ad flag."""
        api = self._make_api()
        api.ad_playing = True
        await api._process_event(
            "onStateChange",
            [{"currentTime": "0", "duration": "100", "state": "1"}],
        )
        self.assertFalse(api.ad_playing)

    async def test_on_ad_state_change_tracks_ads_without_mute_or_skip(self):
        """Test that on ad state change tracks ads without mute or skip."""
        api = self._make_api()
        await api._process_event(
            "onAdStateChange",
            [{"adState": "2", "currentTime": "5", "isSkipEnabled": "false"}],
        )
        self.assertTrue(api.ad_playing)
        await api._process_event(
            "onAdStateChange",
            [{"adState": "0", "currentTime": "0", "isSkipEnabled": "false"}],
        )
        self.assertFalse(api.ad_playing)


if __name__ == "__main__":
    unittest.main()
