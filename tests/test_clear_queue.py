import asyncio
import logging
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pyytlounge

from iSponsorBlockTV.ytlounge import YtLoungeApi

CONFIG = SimpleNamespace(join_name="test", mute_ads=False, skip_ads=False, auto_play=False)
SCREEN = '[{"type":"LOUNGE_SCREEN","name":"YouTube on TV"},{"type":"REMOTE_CONTROL","name":"iSponsorBlockTV"}]'
REMOTE_ONLY = '[{"type":"REMOTE_CONTROL","name":"iSponsorBlockTV"}]'


class ClearQueueTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        patcher = patch.object(pyytlounge.YtLoungeApi, "_process_event", AsyncMock())
        patcher.start()
        self.addCleanup(patcher.stop)
        self.api = YtLoungeApi(config=CONFIG, logger=logging.getLogger("test"))
        self.api._command = AsyncMock(return_value=True)

    async def send(self, event_type, args):
        await self.api._process_event(event_type, args)
        await asyncio.sleep(0)
        await asyncio.sleep(0)

    def clears(self):
        return [c for c in self.api._command.await_args_list if c.args == ("clearPlaylist",)]

    async def test_app_closed_clears_once(self):
        await self.send("loungeScreenDisconnected", [])
        await self.send("loungeScreenDisconnected", [])
        self.assertEqual(len(self.clears()), 1)

    async def test_app_closed_right_after_playing_still_clears(self):
        await self.send("nowPlaying", [{"videoId": "abc", "state": "1"}])
        await self.send("loungeScreenDisconnected", [])
        self.assertEqual(len(self.clears()), 1)

    async def test_shorts_disconnect_does_not_clear(self):
        await self.send(
            "loungeScreenDisconnected", [{"reason": "disconnectedByUserScreenInitiated"}]
        )
        self.assertEqual(self.clears(), [])
        self.assertTrue(self.api.shorts_disconnected)

    async def test_status_without_screen_clears(self):
        await self.send("loungeStatus", [{"devices": REMOTE_ONLY}])
        self.assertEqual(len(self.clears()), 1)

    async def test_status_with_screen_does_not_clear(self):
        await self.send("loungeStatus", [{"devices": SCREEN}])
        self.assertEqual(self.clears(), [])

    async def test_status_without_screen_during_playback_does_not_clear(self):
        await self.send("onStateChange", [{"state": "1"}])
        await self.send("loungeStatus", [{"devices": REMOTE_ONLY}])
        self.assertEqual(self.clears(), [])

    async def test_close_right_after_playing_retries_on_status(self):
        self.api._command = AsyncMock(side_effect=[False, True])
        await self.send("onStateChange", [{"state": "1"}])
        await self.send("loungeScreenDisconnected", [])
        await self.send("loungeStatus", [{"devices": REMOTE_ONLY}])
        self.assertEqual(len(self.clears()), 2)

    async def test_screen_back_restores_playback_guard(self):
        self.api._command = AsyncMock(return_value=False)
        await self.send("loungeScreenDisconnected", [])
        await self.send("loungeStatus", [{"devices": SCREEN}])
        await self.send("onStateChange", [{"state": "1"}])
        await self.send("loungeStatus", [{"devices": REMOTE_ONLY}])
        self.assertEqual(len(self.clears()), 1)

    async def test_new_video_rearms_clear(self):
        await self.send("loungeScreenDisconnected", [])
        await self.send("nowPlaying", [{"videoId": "abc", "state": "3"}])
        await self.send("loungeScreenDisconnected", [])
        self.assertEqual(len(self.clears()), 2)

    async def test_failed_clear_retries(self):
        self.api._command = AsyncMock(return_value=False)
        await self.send("loungeScreenDisconnected", [])
        await self.send("loungeScreenDisconnected", [])
        self.assertEqual(self.api._command.await_count, 2)


if __name__ == "__main__":
    unittest.main()
