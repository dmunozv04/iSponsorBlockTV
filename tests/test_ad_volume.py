import asyncio
import logging
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, call, patch

from iSponsorBlockTV.ytlounge import YtLoungeApi


class AdVolumeTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        config = SimpleNamespace(join_name="test", mute_ads=True, skip_ads=True, auto_play=True)
        self.tv = YtLoungeApi(config=config, logger=logging.getLogger(__name__))
        self.tv._command = AsyncMock(return_value=True)
        self.now = 10
        clock = self.enterContext(patch("iSponsorBlockTV.ytlounge.asyncio", wraps=asyncio))
        clock.get_running_loop.return_value = SimpleNamespace(time=lambda: self.now)

    async def event(self, name, **data):
        self.now += 0.03
        await self.tv._process_event(name, [data])
        await asyncio.sleep(0)

    async def volume(self, level, muted="false"):
        await self.event("onVolumeChanged", volume=str(level), muted=muted)

    async def ad(self, state, skippable="false"):
        await self.event("onAdStateChange", adState=state, currentTime="5", isSkipEnabled=skippable)

    async def fade(self):
        for level in range(64, -1, -2):
            await self.volume(level)

    def assert_unmuted_at(self, level):
        self.tv._command.assert_awaited_with("setVolume", {"volume": str(level), "muted": "false"})

    async def test_skip_restores_volume_once_despite_late_fade_reports(self):
        await self.fade()
        await self.ad("1")
        await self.volume(0, "true")
        await self.ad("1", "true")
        await self.volume(5)
        await self.ad("1082")
        await self.volume(0)
        await self.event("nowPlaying", state="1")
        await self.event("onStateChange", state="1", currentTime="5", duration="30")
        self.assertEqual(
            self.tv._command.await_args_list,
            [
                call("setVolume", {"volume": "0", "muted": "true"}),
                call("skipAd"),
                call("setVolume", {"volume": "64", "muted": "false"}),
            ],
        )

    async def test_ad_end_restores_volume_after_repeated_mute(self):
        await self.fade()
        await self.ad("1")
        await self.volume(0, "true")
        await self.ad("1")
        await self.ad("0")
        self.assert_unmuted_at(64)

    async def test_volume_change_during_ad_wins(self):
        await self.fade()
        await self.ad("1")
        await self.volume(12, "true")
        await self.ad("0")
        self.assert_unmuted_at(12)

    async def test_direct_volume_change_to_zero_is_preserved(self):
        await self.volume(64)
        await self.volume(0)
        await self.ad("1")
        await self.ad("0")
        self.assert_unmuted_at(0)

    async def test_already_muted_before_ad_stays_muted(self):
        await self.event("nowPlaying", videoId="video", state="2")
        await self.volume(64, "true")
        await self.ad("1")
        await self.ad("0")
        await self.event("nowPlaying", videoId="video", state="1")
        self.tv._command.assert_not_awaited()

    async def test_changing_volume_then_choosing_zero_cancels_restore(self):
        await self.fade()
        await self.ad("1")
        await self.volume(19, "true")
        await self.volume(0, "true")
        await self.ad("0")
        self.assert_unmuted_at(0)

    async def test_missing_ad_state_cannot_trigger_mute_or_restore(self):
        await self.fade()
        for event in ("adPlaying", "onAdStateChange"):
            for args in ([], [None], [{}], [{"currentTime": "5", "isSkipEnabled": "false"}]):
                await self.tv._process_event(event, args)
        await asyncio.sleep(0)
        self.tv._command.assert_not_awaited()

    async def test_failed_mute_does_not_authorize_raising_volume(self):
        await self.fade()
        self.tv._command.return_value = False
        await self.ad("1")
        self.tv._command.return_value = True
        await self.ad("0")
        self.assert_unmuted_at(0)

    async def test_fade_without_an_ad_mute_does_not_raise_volume(self):
        await self.fade()
        await self.event("nowPlaying", state="1")
        self.assert_unmuted_at(0)

    async def test_disabled_ad_muting_does_not_restore(self):
        self.tv.mute_ads = False
        await self.fade()
        await self.ad("1")
        await self.ad("0")
        for command in self.tv._command.await_args_list:
            self.assertEqual(command.args[1]["volume"], "0")

    async def test_malformed_reports_cancel_restore(self):
        for args in (
            [],
            [None],
            [{}],
            [{"muted": "false"}],
            [{"volume": "80"}],
            [{"volume": "5", "muted": None}],
            [{"volume": "invalid", "muted": "true"}],
            [{"volume": "101", "muted": "false"}],
        ):
            with self.subTest(args=args):
                await self.fade()
                await self.ad("1")
                await self.tv._process_event("onVolumeChanged", args)
                await self.ad("0")
                self.assert_unmuted_at(0)

    async def test_canceled_mute_cannot_restore_volume(self):
        await self.fade()
        self.tv._command.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await self.tv.mute(True, override=True)
        self.tv._command.side_effect = None
        await self.ad("0")
        self.assert_unmuted_at(0)

    async def test_stale_fade_or_ad_cannot_restore_volume(self):
        for before, during in [(10, 5), (1, 180)]:
            with self.subTest(before=before, during=during):
                await self.fade()
                self.now += before
                await self.ad("1")
                self.now += during
                await self.ad("0")
                self.assert_unmuted_at(0)

    async def test_restore_cannot_cross_video_or_connection(self):
        await self.event("nowPlaying", videoId="first")
        await self.fade()
        await self.ad("1")
        await self.event("nowPlaying", videoId="next", state="1")
        self.assert_unmuted_at(0)
        await self.fade()
        await self.ad("1")
        await self.event("loungeScreenDisconnected", reason="screenClosed")
        await self.event("nowPlaying", videoId="next", state="1")
        self.assert_unmuted_at(0)

    async def test_manual_volume_steps_to_zero_are_preserved(self):
        for level in range(10, -1, -2):
            self.now += 0.4
            await self.volume(level)
        await self.ad("1")
        await self.ad("0")
        self.assert_unmuted_at(0)
