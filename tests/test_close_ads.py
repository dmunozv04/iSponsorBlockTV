import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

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
