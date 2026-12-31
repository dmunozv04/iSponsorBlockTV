import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from pyytlounge.models import State

from iSponsorBlockTV.ytlounge import YtLoungeApi


class ToastTransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_toasts_use_the_current_session_and_replace_echoed_toast_device(self):
        api = YtLoungeApi(logger=Mock())
        api._sid, api._gsession = "session", "routing"
        request = MagicMock()
        request.__aenter__.return_value = Mock(status=200, text=AsyncMock(return_value="[1, 1, 0]"))
        api.session = SimpleNamespace(post=Mock(return_value=request))
        real_devices = [
            {"id": "screen", "type": "LOUNGE_SCREEN", "name": "TV"},
            {"id": "phone", "type": "REMOTE_CONTROL", "name": "Phone"},
        ]
        await api._process_event("loungeStatus", [{"devices": json.dumps(real_devices)}])

        toast_ids = []
        for offset, message in enumerate(("First countdown", "Second countdown"), start=1):
            self.assertTrue(await api.send_toast(message))
            post = api.session.post.call_args.kwargs
            body, params = post["data"], post["params"]
            self.assertEqual((params["SID"], params["gsessionid"]), ("session", "routing"))
            self.assertEqual((body["count"], body["ofs"], params["RID"]), (1, offset, offset + 1))
            self.assertEqual(body["req0__sc"], "loungeStatus")
            devices = json.loads(body["req0_devices"])
            self.assertEqual(devices[:-1], real_devices)
            self.assertEqual(devices[-1]["name"], message)
            toast_ids.append(devices[-1]["id"])
            self.assertEqual(
                json.loads(body["req0_connectionEventDetails"]),
                {"ui": "true", "deviceId": toast_ids[-1], "hasInitialPlayback": "false"},
            )
            await api._process_event("loungeStatus", [{"devices": body["req0_devices"]}])

        self.assertNotEqual(*toast_ids)
        self.assertEqual(api.session.post.call_count, 2)

    async def test_reconnect_waits_for_a_new_device_list(self):
        api = YtLoungeApi(logger=Mock())
        api.auth.screen_id, api.auth.lounge_id_token = "screen", "test-token"
        await api._process_event(
            "loungeStatus",
            [{"devices": json.dumps([{"id": "old-remote", "type": "REMOTE_CONTROL"}])}],
        )
        payload = json.dumps([[0, ["c", "new-session", "", 8]], [1, ["S", "new-routing"]]])

        class Response:
            status = 200

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                pass

            async def text(self):
                return f"{len(payload) + 1}\n{payload}\n"

        api.session = SimpleNamespace(post=Mock(return_value=Response()))
        self.assertTrue(await api.connect())
        self.assertFalse(await api.send_toast("Waiting for the new device list"))
        api.session.post.assert_called_once()


class AdReplayTimingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.clock = SimpleNamespace(monotonic=Mock(return_value=100.0))
        time_patch = patch("iSponsorBlockTV.ytlounge.time", self.clock)
        time_patch.start()
        self.addCleanup(time_patch.stop)
        self.api = YtLoungeApi(logger=Mock(), offset=0.1)
        self.api._sid, self.api._gsession = "session", "routing"

    async def test_ad_position_excludes_elapsed_ad_time_and_the_manual_offset(self):
        self.api.skip_ads, self.api.mute_ads = True, False
        self.api.api_helper = SimpleNamespace(get_segments=AsyncMock(return_value=[]))
        self.api.playback_speed = 2.0
        self.api._replay_video_after_ad = AsyncMock()
        await self.api._handle_now_playing_event(
            SimpleNamespace(current_time=50, duration=300, video_id="content", state=State.Playing)
        )
        self.clock.monotonic.return_value = 103.0

        await self.api._process_event(
            "adPlaying",
            [
                {
                    "adTitle": "Ad",
                    "isBumper": "false",
                    "isSkippable": "false",
                    "isSkipEnabled": "false",
                    "clickThroughUrl": "",
                    "adSystem": "",
                    "adNextParams": "",
                    "adState": str(State.Advertisement.value),
                    "contentVideoId": "content",
                    "duration": "30",
                    "currentTime": "2",
                }
            ],
        )

        await self.api._ad_dance_task
        self.api._replay_video_after_ad.assert_awaited_once_with(
            "content", 52.0, 3.0, reported_at=103.0
        )

    async def test_pause_and_task_scheduling_use_the_original_deadline(self):
        sleep = asyncio.sleep

        async def elapse(seconds):
            self.clock.monotonic.return_value += seconds
            await sleep(0)

        for pause_time, expected_sleep in ((0.3, 1.8), (4.0, None)):
            with self.subTest(pause_time=pause_time):
                self.clock.monotonic.return_value = 100.8

                async def pause(seconds=pause_time):
                    await elapse(seconds)

                self.api.pause = AsyncMock(side_effect=pause)
                self.api.send_toast = AsyncMock(return_value=True)
                self.api.play_video_and_force_seek = AsyncMock()

                with patch("iSponsorBlockTV.ytlounge.asyncio.sleep", side_effect=elapse) as wait:
                    await self.api._replay_video_after_ad("content", 52.0, 3.0, reported_at=100.0)

                self.api.pause.assert_awaited_once()
                self.api.play_video_and_force_seek.assert_awaited_once_with("content", 52.0)
                if expected_sleep is None:
                    wait.assert_not_awaited()
                    self.api.send_toast.assert_not_awaited()
                else:
                    wait.assert_awaited_once()
                    self.assertAlmostEqual(wait.await_args.args[0], expected_sleep)
                    self.api.send_toast.assert_awaited_once_with("Ad will be skipped in 2 seconds")
