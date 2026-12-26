"""Run with: .venv/bin/python -m unittest discover tests"""

import asyncio
import json
import tempfile
import unittest
from datetime import date
from types import SimpleNamespace

from pyytlounge.models import State

from iSponsorBlockTV import youtube_label
from iSponsorBlockTV.content_filter import ContentFilter, same_story
from iSponsorBlockTV.main import DeviceListener, status_loop
from iSponsorBlockTV.youtube_label import VideoInfo

CHANNELS = {c: "UC" + c * 22 for c in "abcdef"}


def answer(title, channel, article=None):
    panels = []
    if article:
        link = {"urlEndpoint": {"url": f"//support.google.com/youtube/answer/{article}?hl=pt"}}
        panels = [{"x": {"howThisWasMadeSectionViewModel": {"bodyText": link}}}]
    owner = {
        "title": {
            "runs": [
                {
                    "text": channel,
                    "navigationEndpoint": {"browseEndpoint": {"browseId": CHANNELS[channel]}},
                }
            ]
        }
    }
    contents = [
        {"videoPrimaryInfoRenderer": {"title": {"runs": [{"text": title}]}}},
        {"videoSecondaryInfoRenderer": {"owner": {"videoOwnerRenderer": owner}}},
    ]
    return {"contents": contents, "engagementPanels": panels}


VIDEOS = {
    "normal": answer("Vídeo comum", "a"),
    "label": answer("Gatinho fofo", "b", 15447836),
    "dubbed": answer("Dublado", "a", 15569972),
    "camera": answer("Filmado", "a", 15446725),
    "blocked": answer("Outro", "c"),
    "title": answer("Frutas | AI ASMR", "d"),
    "allowed": answer("Teste AI ASMR", "e"),
    "listed": answer("Qualquer", "f"),
    "broken": {},
}


class FakeLounge:
    def __init__(self, reacts=True, up_next=None, duration=100.0):
        self.current_video_id, self.reacts, self.up_next = "", reacts, up_next
        self.duration, self.calls = duration, []

    def is_playing(self, video_id):
        return "pause" not in self.calls[-1:] and self.current_video_id == video_id

    async def play_video(self, video_id):
        self.calls.append(f"play {video_id}")
        if self.reacts:
            self.current_video_id = video_id

    async def seek_to(self, position):
        self.calls.append(f"seek {position:g}")
        self.current_video_id = ""

    async def pause(self):
        self.calls.append("pause")


class FilterTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.filter = ContentFilter(folder.name, None)
        self.filter.aislist_file.write_text(CHANNELS["f"])
        record = json.dumps({"ids": CHANNELS["c"] + ","})
        (self.filter.blocked_dir / "canais_bloqueados.json").write_text(record)
        self.filter.allowed_file.write_text(CHANNELS["e"])

        async def info(video_id):
            return youtube_label.parse_next(video_id, VIDEOS[video_id])

        self.filter._info = info

    async def test_decisions(self):
        expected = {
            "normal": "",
            "label": "selo de IA do YouTube",
            "dubbed": "",
            "camera": "",
            "blocked": "canal bloqueado por você",
            "title": "título",
            "allowed": "",
            "listed": "canal na AiSList",
        }
        for video_id, reason in expected.items():
            self.assertEqual((await self.filter.check(video_id)).reason, reason, video_id)
        self.assertFalse((await self.filter.check("broken")).blocked)

    async def play(self, video_id, **lounge):
        device = DeviceListener.__new__(DeviceListener)
        device.content_filter, device.name, device.recent_skips = self.filter, "TV", []
        device.filter_task = device.filtered_video = device.left_video = device.task = None
        device.status_changed, device.action, device.state_time = None, "", 0
        device.logger = self.filter.logger
        device.lounge_controller = FakeLounge(**lounge)
        device.lounge_controller.current_video_id = video_id

        async def still_playing(video, _):
            await asyncio.sleep(0)
            return device.lounge_controller.current_video_id == video

        async def process(*_):
            pass

        device.still_playing, device.process_playstatus = still_playing, process
        state = SimpleNamespace(videoId=video_id, state=State.Playing, currentTime=0)
        await device(state)
        await device(state)  # Repeated events must not check or skip twice
        await device.filter_task
        return device, state

    async def test_skips(self):
        async def feed(channel_id):
            return "2020-01-01", ["allowed"], []

        async def no_feed(channel_id):
            return "2020-01-01", [], []

        end = ["pause", "seek 99"]
        cases = [
            ("normal", {}, no_feed, []),
            ("label", {"up_next": "normal"}, no_feed, ["pause", "play normal"]),
            ("label", {"up_next": "blocked"}, feed, ["pause", "play allowed"]),
            ("label", {}, no_feed, end),
            ("label", {"reacts": False}, feed, ["pause", "play allowed", "seek 99"]),
            ("label", {"duration": 0}, no_feed, ["pause"]),
        ]
        for video_id, lounge, source, calls in cases:
            self.filter._feed = source
            device, state = await self.play(video_id, **lounge)
            self.assertEqual(device.lounge_controller.calls[: len(calls)], calls)
        await device(state)  # The same blocked video is played again
        await device.filter_task
        self.assertGreaterEqual(device.lounge_controller.calls.count("pause"), 2)

    async def test_replacement_varies(self):
        ids = ["UC" + c * 22 for c in "ghijk"]
        self.filter.allowed_file.write_text("\n".join(ids))
        self.filter.reload()

        async def feed(channel_id):
            return "2020-01-01", [f"{channel_id[2]}{n}" for n in range(3)], []

        async def info(video_id):
            return VideoInfo(video_id, "Vídeo", "UC" + video_id[0] * 22, "Canal")

        self.filter._feed, self.filter._info = feed, info
        chosen = [await self.filter.replacement() for _ in range(15)]
        for turn in (chosen[:5], chosen[5:10], chosen[10:]):  # Every channel before repeating one
            self.assertEqual({video[0] for video in turn}, set("ghijk"))
        self.assertEqual(len(set(chosen)), 15)
        self.assertIsNotNone(await self.filter.replacement())  # All seen: repeats

        # An allowed channel comes before the video YouTube suggests
        self.filter._info = lambda v: info(v) if v != "label" else self.label()
        device, _ = await self.play("label", up_next="g1")
        play = next(c for c in device.lounge_controller.calls if c.startswith("play"))
        self.assertEqual(play, f"play {self.filter._used_videos[-1]}")

    async def label(self):
        return youtube_label.parse_next("label", VIDEOS["label"])

    async def test_suspicion(self):
        today = date.today().isoformat()
        cases = [
            (725, "E se a sua avó sumisse?", today, "normal", True),
            (725, "Rotina da manhã", today, "normal", False),
            (725, "Rotina da manhã", "2015-01-01", "label", True),
            (50_000, "Rotina da manhã", "2015-01-01", "label", True),
            (5_000_000, "E se a sua avó sumisse?", today, "label", False),
        ]
        for number, (subs, title, created, recent, blocked) in enumerate(cases):

            async def feed(channel_id):
                return created, [recent] * 4, ["Rotina"] * 4

            self.filter._feed = feed
            info = VideoInfo("x", title, "UC" + str(number) * 22, "canal", subscribers=subs)
            total, _ = await self.filter._suspicion(info)
            self.assertEqual(total >= 3, blocked, (subs, title, created, recent))

    async def test_custom_criteria(self):
        async def feed(channel_id):
            return "2015-01-01", [], ["Rotina"]

        self.filter._feed = feed
        info = VideoInfo("x", "E se você sumisse?", "UC" + "k" * 22, "c", subscribers=150_000)
        self.assertEqual((await self.filter._suspicion(info))[0], 0)
        self.filter.settings_file.write_text(
            json.dumps({"canal_grande": 200000, "pesos": {"titulo_tipico": 5}})
        )
        self.filter.reload()
        points, facts = await self.filter._suspicion(info)
        self.assertEqual(points, 5)
        self.assertIn("título típico (+5)", facts)
        self.assertEqual(self.filter.settings["pesos"]["varios_selos"], 3)

    async def test_copied_stories(self):
        async def feed(channel_id):
            return "2020-02-01", [], ["Outro", titles[channel_id]]

        yuzo, drazen, fan = "UC" + "y" * 22, "UC" + "z" * 22, "UC" + "w" * 22
        titles = {
            yuzo: "E Se a Sua AVÓ Estivesse Te Treinando em SEGREDO Há 15 ANOS… Sem VOCÊ Saber?",
            drazen: "E se sua AVÓ estivesse te TREINANDO em SEGREDO por anos... SEM VOCÊ saber?",
            fan: "Rotina da manhã com a minha bebê reborn",
        }
        self.filter._feed = feed
        points = {}
        for channel, subs in ((yuzo, 435), (drazen, 14700), (fan, 435), (yuzo, 435)):
            info = VideoInfo("x", titles[channel], channel, "canal", subscribers=subs)
            points[channel] = (await self.filter._suspicion(info))[0]
        self.assertEqual(points, {yuzo: 4, drazen: 3, fan: 1})
        self.assertFalse(same_story("Rotina da manhã da bebê", "Rotina da manhã da bebê reborn"))

        async def story_feed(channel_id):
            return "2020-02-01", [], ["E se você sumisse?"] * 5 + ["Outro"] * 5

        self.filter._feed = story_feed
        info = VideoInfo("x", "E se tudo parasse?", "UC" + "v" * 22, "c", subscribers=50_000)
        self.assertEqual((await self.filter._suspicion(info))[0], 2)
        info.title = "E se você parasse?"
        self.assertEqual((await self.filter._suspicion(info))[0], 3)

    async def test_block_and_allow(self):
        info = VideoInfo("normal", "", CHANNELS["a"], "Canal A")
        self.filter.add_channel(info, allow=False)
        self.assertEqual((await self.filter.check("normal")).reason, "canal bloqueado por você")
        self.filter.add_channel(info, allow=True)
        self.assertFalse((await self.filter.check("normal")).blocked)
        self.assertIn(CHANNELS["e"], self.filter.allowed)

    def test_status(self):
        self.filter.write_status([{"nome": "TV", "conectada": True}])
        status = json.loads((self.filter.dir / "estado.json").read_text())
        self.assertEqual(status["tvs"], [{"nome": "TV", "conectada": True}])
        self.assertEqual(list(self.filter.dir.glob(".*.tmp")), [])

    async def test_now_playing(self):
        device, _ = await self.play("label")
        controller = device.lounge_controller
        controller.connected = lambda: True
        controller.playback_speed = 1.0
        controller.current_video_id = "label"
        controller.playback = SimpleNamespace(state=State.Paused, currentTime=12.5)
        now = device.status()["agora"]
        self.assertEqual((now["estado"], now["posicao"], now["duracao"]), ("paused", 12.5, 100.0))
        self.assertEqual(
            (now["title"], now["ai_label"], now["pulado"]), ("Gatinho fofo", True, True)
        )
        json.dumps(now)
        controller.current_video_id = "normal"  # The verdict of the previous video isn't used
        self.assertNotIn("title", device.status()["agora"])
        controller.connected = lambda: False
        self.assertIsNone(device.status()["agora"])

    async def test_aislist_updates(self):
        text = "! Last Modified: 2026-12-25\n" + "\n".join(f"UC{i:022d}" for i in range(1500))
        requests, answers = [], [(200, text), (304, ""), (200, "oops"), (304, "")]

        class Response:
            headers = {"ETag": '"abc"'}

            def __init__(self, status, body):
                self.status, self.body = status, body

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                pass

            def raise_for_status(self):
                pass

            async def text(self):
                return self.body

        def get(url, timeout, headers):
            requests.append(headers)
            return Response(*answers[len(requests) - 1])

        self.filter.session = SimpleNamespace(get=get)
        state = self.filter.aislist_state
        await self.filter.update_aislist()
        self.assertEqual(
            (state["canais"], state["publicada"], state["erro"]), (1500, "2026-12-25", "")
        )
        await self.filter.update_aislist()  # Not yet
        self.assertEqual(len(requests), 1)
        state["conferida"] -= 7 * 3600
        await self.filter.update_aislist()
        self.assertEqual(requests, [{}, {"If-None-Match": '"abc"'}])
        await self.filter.update_aislist(force=True)  # Bad answer: the previous list stays
        self.assertIn("incompleta", state["erro"])
        self.assertEqual(len(self.filter.aislist), 1500)
        await self.filter.update_aislist()  # Waits before trying again
        self.assertEqual(len(requests), 3)
        self.filter.aislist_request.touch()
        task = asyncio.create_task(self.filter.aislist_loop())
        await asyncio.sleep(0.05)
        task.cancel()
        self.assertFalse(self.filter.aislist_request.exists())
        saved = json.loads(self.filter.aislist_state_file.read_text())
        self.assertEqual((saved["erro"], len(requests)), ("", 4))

    async def test_new_settings_apply_to_the_current_video(self):
        async def feed(channel_id):
            return date.today().isoformat(), [], ["Rotina"]

        async def info(video_id):
            return VideoInfo(video_id, "Clipe", CHANNELS["a"], "Canal", subscribers=112_000)

        self.filter._feed, self.filter._info = feed, info
        device, _ = await self.play("medium")
        device.lounge_controller.connected = lambda: True

        async def change(**settings):
            self.filter.settings_file.write_text(json.dumps(settings))
            self.filter.reload()
            device.recheck()
            await device.filter_task

        self.assertIn("canal grande não pontua", device.verdict.points)
        await change(canal_grande=1_000_000)
        self.assertIn("(+1)", device.verdict.points)
        self.assertEqual(device.lounge_controller.calls, [])
        self.assertEqual(len(self.filter.history_file.read_text().splitlines()), 1)
        await change(canal_grande=1_000_000, pontos_para_pular=1, modo="observar")
        self.assertEqual(device.lounge_controller.calls, [])
        await change(canal_grande=1_000_000, pontos_para_pular=1)
        self.assertEqual(device.lounge_controller.calls[0], "pause")
        self.assertEqual(len(self.filter.history_file.read_text().splitlines()), 2)
        calls = list(device.lounge_controller.calls)
        await change(canal_grande=1_000_000, pontos_para_pular=2)
        self.assertEqual(device.lounge_controller.calls, calls)  # It has already left the video

    async def test_status_loop_reacts_to_changes(self):
        device, _ = await self.play("normal")
        device.lounge_controller.connected = lambda: False
        device.status_changed = asyncio.Event()
        task = asyncio.create_task(status_loop(self.filter, [device], device.status_changed))
        await asyncio.sleep(0.05)
        status_file = self.filter.dir / "estado.json"
        status_file.unlink()
        device.notify("verificando")
        await asyncio.sleep(1.2)
        self.assertTrue(status_file.exists())
        task.cancel()

    def test_counts(self):
        texts = {"725 inscritos": 725, "1,25 mil inscritos": 1250, "3,4 mi de inscritos": 3400000}
        for text, number in texts.items():
            self.assertEqual(youtube_label.parse_count(text), number)
        self.assertIsNone(youtube_label.parse_count(""))

    async def test_observe_mode_only_records(self):
        self.filter.settings_file.write_text(json.dumps({"modo": "observar"}))
        device, _ = await self.play("label")
        self.assertEqual(device.lounge_controller.calls, [])
        entry = json.loads(self.filter.history_file.read_text().splitlines()[-1])
        self.assertEqual((entry["ai_label"], entry["pulado"]), (True, False))

    def test_video_ids(self):
        for text in (
            "dQw4w9WgXcQ",
            "https://youtu.be/dQw4w9WgXcQ?t=3",
            "https://www.youtube.com/shorts/dQw4w9WgXcQ",
            "https://www.youtube.com/watch?app=x&v=dQw4w9WgXcQ",
        ):
            self.assertEqual(youtube_label.video_id_from(text), "dQw4w9WgXcQ")
        self.assertIsNone(youtube_label.video_id_from("https://www.youtube.com/@canal"))


if __name__ == "__main__":
    unittest.main()
