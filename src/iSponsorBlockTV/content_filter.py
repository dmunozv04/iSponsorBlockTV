"""Decides whether a video must be skipped: AI label, blocked channels and title rules.

Everything lives in <data dir>/filtro. Settings and lists are re-read when they change,
so there is no need to restart. If YouTube can't be reached the video is allowed.
"""

import asyncio
import json
import logging
import os
import random
import re
import time
import xml.etree.ElementTree as ET
from collections import OrderedDict, deque
from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path

import aiohttp

from . import youtube_label
from .youtube_label import VideoInfo

CHANNEL_ID = re.compile(r"UC[\w-]{22}")
AISLIST = (
    "https://raw.githubusercontent.com/Override92/AiSList/main/AiSList/"
    "aislist_blocklist_channelids.txt"
)
FEED = "https://www.youtube.com/feeds/videos.xml?channel_id="
AISLIST_RETRY = 15 * 60
NS = {"a": "http://www.w3.org/2005/Atom", "y": "http://www.youtube.com/xml/schemas/2015"}
MANUAL_FILE = "manual.txt"
DEFAULTS = {
    "ativo": True,
    "modo": "pular",
    "pular_com_selo_ia": True,
    "usar_aislist": True,
    "aislist_horas": 6,
    "titulos_regex": [
        r"\bAI ASMR\b",
        r"#(ia|ai|aivideo|aigenerated|inteligenciaartificial|veo ?3|sora2?)\b",
        r"(feito|gerado|criado|animados?) (com|por) ia\b",
    ],
    "pontos_para_pular": 3,
    "poucos_inscritos": 10000,
    "canal_grande": 100000,
    "canal_novo_dias": 365,
    "pesos": {
        "poucos_inscritos": 1,
        "canal_novo": 1,
        "titulo_tipico": 1,
        "titulos_recentes": 2,
        "roteiro_copiado": 2,
        "um_selo": 2,
        "varios_selos": 3,
    },
    "titulos_suspeitos_regex": [
        r"^e se (a|o|os|as|um|uma|voc[eê]|seu|sua|ningu[eé]m|todo|cada)\b",
        r"\bness[ae] (cidade|mundo)\b",
        r"milion[aá]ri[ao]",
        r"sem (voc[eê] )?(saber|imaginar)",
        r"\b(neymar|ronaldo|messi|yamal|mavie)\b",
    ],
    "selos_para_bloquear_canal": 3,
    "max_pulos_seguidos": 6,
    "versao_cliente_youtube": youtube_label.CLIENT_VERSION,
}


@dataclass
class Verdict:
    info: VideoInfo
    blocked: bool = False
    reason: str = ""
    points: str = ""

    def describe(self):
        """The details shown both by the check command and while the TV is playing"""
        info = self.info
        why = self.reason or "abaixo do limite para pular"
        return "\n".join(
            (
                info.title or info.video_id,
                f"  link: https://www.youtube.com/watch?v={info.video_id}",
                f"  canal: {info.channel} ({info.channel_id})",
                f"  indícios: {self.points or '-'}",
                f"  selo de IA: {'sim' if info.ai_label else 'não'}",
                f"  decisão: {'PULAR' if self.blocked else 'liberar'} ({why})",
            )
        )


def write_atomic(path, text, temp_dir):
    """The control panel uses the same files: it must never see one half written"""
    temp = temp_dir / f".{path.name}.{os.getpid()}.tmp"
    temp.write_text(text, encoding="utf-8")
    temp.replace(path)


def _words(title):
    return set(re.findall(r"\w+", title.lower()))


def same_story(title, other):
    """Nearly the same long title, as in channels that copy each other's scripts"""
    a, b = _words(title), _words(other)
    common = len(a & b)
    return common >= 7 and common / len(a | b) >= 0.6


class ContentFilter:
    def __init__(self, data_dir, web_session):
        self.dir = Path(data_dir) / "filtro"
        self.session = web_session
        self.logger = logging.getLogger("iSponsorBlockTV-filtro")
        self.settings_file = self.dir / "filtro.json"
        self.allowed_file = self.dir / "permitidos.txt"
        self.blocked_dir = self.dir / "bloqueados"
        self.auto_file = self.dir / "canais_com_selo.json"
        self.aislist_file = self.dir / "aislist.txt"
        self.history_file = self.dir / "historico.jsonl"
        self.settings = dict(DEFAULTS)
        self.allowed, self.blocked, self.aislist = set(), set(), set()
        self.title_rules = []
        self.suspect_rules = []
        self.profile_file = self.dir / "perfis.json"
        self._stamp = None
        self.generation = 0  # Goes up when the settings or the lists change
        self._infos = OrderedDict()
        self._used_channels = deque(maxlen=200)  # Replacements, the latest at the end
        self._used_videos = deque(maxlen=200)
        self._lock = asyncio.Lock()
        self._aislist_lock = asyncio.Lock()
        self.aislist_state_file = self.dir / "aislist.json"
        self.aislist_request = self.dir / "aislist.atualizar"
        self.aislist_state = {}
        self._prepare()

    def _prepare(self):
        self.blocked_dir.mkdir(parents=True, exist_ok=True)
        if not self.settings_file.exists():
            self.settings_file.write_text(
                json.dumps(DEFAULTS, indent=2, ensure_ascii=False), encoding="utf-8"
            )
        if not self.allowed_file.exists():
            self.allowed_file.write_text(
                "# Canais que nunca devem ser bloqueados: um ID (UC...) por linha\n",
                encoding="utf-8",
            )
        try:
            self.auto = json.loads(self.auto_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.auto = {}
        try:
            self.profiles = json.loads(self.profile_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.profiles = {}
        try:
            self.aislist_state = dict(json.loads(self.aislist_state_file.read_text("utf-8")))
        except (OSError, ValueError, TypeError):
            self.aislist_state = {}
        if self.aislist_file.exists():
            self.aislist = self._ids(self.aislist_file)
        self.reload()

    def reload(self):
        files = [self.settings_file, self.allowed_file, *sorted(self.blocked_dir.glob("*"))]
        files = [f for f in files if f.is_file()]
        stamp = tuple((str(f), f.stat().st_mtime_ns) for f in files)
        if stamp == self._stamp:
            return
        self._stamp = stamp
        self.generation += 1
        try:
            loaded = json.loads(self.settings_file.read_text(encoding="utf-8"))
            settings = {**DEFAULTS, **loaded}
            settings["pesos"] = {**DEFAULTS["pesos"], **settings["pesos"]}
            rules = [re.compile(r, re.IGNORECASE) for r in settings["titulos_regex"]]
            suspect = [re.compile(r, re.IGNORECASE) for r in settings["titulos_suspeitos_regex"]]
            self.settings, self.title_rules, self.suspect_rules = settings, rules, suspect
        except (OSError, ValueError, TypeError, re.error) as error:
            self.logger.error("filtro.json inválido, mantendo o anterior: %s", error)
        # Any file with channel ids works: MacroDroid's JSON, a CSV, a plain list
        self.allowed = self._ids(self.allowed_file)
        self.blocked = set().union(*(self._ids(f) for f in files if f.parent == self.blocked_dir))
        self.logger.info(
            "Filtro: modo %s, %d canais bloqueados, %d permitidos",
            self.settings["modo"] if self.settings["ativo"] else "desligado",
            len(self.blocked),
            len(self.allowed),
        )

    @staticmethod
    def _ids(path):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
            return set(CHANNEL_ID.findall(re.sub(r"#.*", "", text)))
        except OSError:
            return set()

    def _aislist_due(self):
        state, now = self.aislist_state, time.time()
        if not self.aislist_file.exists():
            return now - state.get("tentativa", 0) > 60
        if state.get("erro"):
            return now - state.get("tentativa", 0) > AISLIST_RETRY
        return now - state.get("conferida", 0) > max(1, self.settings["aislist_horas"]) * 3600

    async def update_aislist(self, force=False):
        """Downloads the list when it's time, and only if it has changed (304 otherwise)"""
        async with self._aislist_lock:
            if not force and not (self.settings["usar_aislist"] and self._aislist_due()):
                return
            state = self.aislist_state
            state["tentativa"] = time.time()
            known = state.get("etag") if self.aislist_file.exists() else None
            try:
                async with self.session.get(
                    AISLIST,
                    timeout=aiohttp.ClientTimeout(total=60),
                    headers={"If-None-Match": known} if known else {},
                ) as response:
                    if response.status != 304:
                        response.raise_for_status()
                        text = await response.text()
                        channels = set(CHANNEL_ID.findall(text))
                        if len(channels) < 1000:
                            raise ValueError("a lista veio vazia ou incompleta")
                        write_atomic(self.aislist_file, text, self.dir)
                        published = re.search(r"^! Last Modified: (\S+)", text, re.MULTILINE)
                        if channels != self.aislist:
                            state["mudou"] = time.time()
                            self.generation += 1
                        self.aislist = channels
                        state["canais"] = len(channels)
                        state["publicada"] = published.group(1) if published else ""
                        state["etag"] = response.headers.get("ETag", "")
                state["conferida"], state["erro"] = time.time(), ""
                self.logger.info("AiSList conferida: %s canais", state.get("canais"))
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError) as error:
                state["erro"] = str(error) or type(error).__name__
                self.logger.warning("Não consegui atualizar a AiSList: %s", state["erro"])
            write_atomic(self.aislist_state_file, json.dumps(state, ensure_ascii=False), self.dir)

    async def aislist_loop(self):
        """Keeps the list up to date even when nobody is watching"""
        while True:
            try:
                # Created by the control panel ("Atualizar agora")
                force = self.aislist_request.exists()
                await self.update_aislist(force)
                if force:
                    self.aislist_request.unlink(missing_ok=True)
            except Exception:
                self.logger.exception("Could not update AiSList")
            await asyncio.sleep(3)

    async def _load_aislist(self):
        if not self.aislist_file.exists():
            await self.update_aislist()
        if not self.aislist and self.aislist_file.exists():
            self.aislist = self._ids(self.aislist_file)

    async def _info(self, video_id):
        async with self._lock:
            if video_id in self._infos:
                self._infos.move_to_end(video_id)
                return self._infos[video_id]
            body = youtube_label.request_body(video_id, self.settings["versao_cliente_youtube"])
            async with self.session.post(
                youtube_label.NEXT_URL,
                json=body,
                headers=youtube_label.HEADERS,
                timeout=aiohttp.ClientTimeout(total=10),
            ) as response:
                response.raise_for_status()
                info = youtube_label.parse_next(video_id, await response.json(content_type=None))
            self._infos[video_id] = info
            if len(self._infos) > 500:
                self._infos.popitem(last=False)
            return info

    async def _feed(self, channel_id):
        timeout = aiohttp.ClientTimeout(total=10)
        async with self.session.get(FEED + channel_id, timeout=timeout) as response:
            response.raise_for_status()
            root = ET.fromstring(await response.text())
        created = (root.findtext("a:published", namespaces=NS) or "")[:10]
        entries = root.findall("a:entry", NS)
        videos = [e.findtext("y:videoId", namespaces=NS) for e in entries]
        titles = [e.findtext("a:title", namespaces=NS) or "" for e in entries]
        return created, [v for v in videos if v], titles

    async def _profile(self, channel_id):
        """Creation date and how many of the 4 latest videos have the label (kept 30 days)"""
        saved = self.profiles.get(channel_id)
        if saved and "titulos" in saved and time.time() - saved["em"] < 30 * 86400:
            return saved
        created, videos, titles = await self._feed(channel_id)
        labels = 0
        for video_id in videos[:4]:
            try:
                labels += (await self._info(video_id)).ai_label
            except ValueError:
                pass  # Removed or restricted video
        saved = {"em": time.time(), "criado": created, "selos": labels, "titulos": titles}
        self.profiles[channel_id] = saved
        self.profile_file.write_text(json.dumps(self.profiles), encoding="utf-8")
        return saved

    async def _suspicion(self, info):
        """Weak signals added up, only for channels that aren't big. Returns (points, text)"""
        if not info.channel_id or info.subscribers is None:
            return 0, "número de inscritos não disponível, não pontua"
        if info.subscribers >= self.settings["canal_grande"]:
            return 0, f"{info.subscribers} inscritos, canal grande não pontua"
        weights = self.settings["pesos"]
        points, facts = 0, []

        def add(name, fact):
            nonlocal points
            points += weights[name]
            facts.append(f"{fact} (+{weights[name]})" if weights[name] else fact)

        if info.subscribers < self.settings["poucos_inscritos"]:
            add("poucos_inscritos", f"{info.subscribers} inscritos")
        else:
            facts.append(f"{info.subscribers} inscritos")
        if self._is_typical(info.title):
            add("titulo_tipico", "título típico")
        try:
            profile = await self._profile(info.channel_id)
        except (aiohttp.ClientError, asyncio.TimeoutError, ET.ParseError) as error:
            self.logger.warning("Sem perfil do canal %s: %s", info.channel, error)
            return points, ", ".join(facts)
        if profile["criado"]:
            age = (date.today() - date.fromisoformat(profile["criado"])).days
            if age < self.settings["canal_novo_dias"]:
                add("canal_novo", f"criado em {profile['criado']}")
            else:
                facts.append(f"criado em {profile['criado']}")
        titles = profile["titulos"]
        typical = sum(map(self._is_typical, titles))
        if typical >= 4 and typical / len(titles) >= 0.4:
            add("titulos_recentes", f"{typical} de {len(titles)} títulos recentes são típicos")
        if any(
            same_story(info.title, title)
            for channel_id, other in self.profiles.items()
            if channel_id != info.channel_id
            for title in other.get("titulos", [])
        ):
            add("roteiro_copiado", "título quase igual ao de outro canal")
        if profile["selos"]:
            name = "um_selo" if profile["selos"] == 1 else "varios_selos"
            add(name, f"selo em {profile['selos']} dos 4 vídeos recentes")
        return points, ", ".join(facts)

    def _is_typical(self, title):
        return any(rule.search(title) for rule in self.suspect_rules)

    def add_channel(self, info, allow):
        """Adds the channel to one list and removes it from the other"""
        manual = self.blocked_dir / MANUAL_FILE
        add, remove = (self.allowed_file, manual) if allow else (manual, self.allowed_file)
        for path in (add, remove):
            lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
            lines = [x for x in lines if info.channel_id not in x.split("#")[0]]
            if path == add:
                lines.append(f"{info.channel_id}  # {info.channel}")
            write_atomic(path, "".join(x + "\n" for x in lines), self.dir)

    async def replacement(self):
        """A recent video from a random allowed channel, or None. Avoids the latest choices"""
        channels = random.sample(sorted(self.allowed), len(self.allowed))
        # The channels used most recently go last, so they only repeat when there are few
        used = list(self._used_channels)
        channels.sort(key=lambda c: used.index(c) + 1 if c in used else 0)
        for channel_id in channels[:6]:
            try:
                videos = (await self._feed(channel_id))[1]
            except (aiohttp.ClientError, asyncio.TimeoutError, ET.ParseError) as error:
                self.logger.warning("Sem os vídeos do canal %s: %s", channel_id, error)
                continue
            fresh = [v for v in videos if v not in self._used_videos] or videos
            for video_id in random.sample(fresh, min(2, len(fresh))):
                verdict = await self.check(video_id)
                if verdict.info.channel_id and not verdict.blocked:
                    if channel_id in self._used_channels:
                        self._used_channels.remove(channel_id)
                    self._used_channels.append(channel_id)
                    self._used_videos.append(video_id)
                    return video_id
        return None

    def _auto_blocked(self, channel_id):
        limit = self.settings["selos_para_bloquear_canal"]
        return limit > 0 and len(self.auto.get(channel_id, {}).get("videos", [])) >= limit

    def _count_label(self, info):
        if not info.channel_id:
            return
        entry = self.auto.setdefault(info.channel_id, {"canal": info.channel, "videos": []})
        if info.video_id not in entry["videos"]:
            entry["videos"].append(info.video_id)
            self.auto_file.write_text(
                json.dumps(self.auto, indent=2, ensure_ascii=False), encoding="utf-8"
            )

    async def check(self, video_id):
        self.reload()
        try:
            info = await self._info(video_id)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as error:
            self.logger.warning("Sem dados do vídeo %s, liberado: %s", video_id, error)
            return Verdict(VideoInfo(video_id), reason=f"sem dados: {error}")
        if self.settings["usar_aislist"]:
            await self._load_aislist()
        reason = ""
        if info.ai_label:
            self._count_label(info)
        if info.ai_label and self.settings["pular_com_selo_ia"]:
            reason = "selo de IA do YouTube"
        elif info.channel_id not in self.allowed:
            if info.channel_id in self.blocked:
                reason = "canal bloqueado por você"
            elif self.settings["usar_aislist"] and info.channel_id in self.aislist:
                reason = "canal na AiSList"
            elif self._auto_blocked(info.channel_id):
                reason = "canal com vários vídeos com selo de IA"
            elif any(rule.search(info.title) for rule in self.title_rules):
                reason = "título"
        points = ""
        if not reason and info.channel_id in self.allowed:
            points = "canal permitido, não pontua"
        elif not reason:
            limit = self.settings["pontos_para_pular"]
            if limit > 0:
                total, facts = await self._suspicion(info)
                points = f"{total} pontos: {facts}" if facts else ""
                if total >= limit:
                    reason = f"perfil suspeito ({points})"
        return Verdict(info, bool(reason), reason, points)

    def write_status(self, devices):
        """Heartbeat for the control panel: {"quando": epoch, "tvs": [...]}"""
        status = {"quando": time.time(), "tvs": devices, "pesos": self.settings["pesos"]}
        write_atomic(self.dir / "estado.json", json.dumps(status, ensure_ascii=False), self.dir)

    def should_skip(self, verdict):
        return verdict.blocked and self.settings["ativo"] and self.settings["modo"] == "pular"

    def entry(self, verdict, device):
        return {
            "quando": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "tv": device,
            **asdict(verdict.info),
            "motivo": verdict.reason,
            "indicios": verdict.points,
            "pulado": self.should_skip(verdict),
        }

    def record(self, verdict, device):
        entry = self.entry(verdict, device)
        with self.history_file.open("a", encoding="utf-8") as file:
            file.write(json.dumps(entry, ensure_ascii=False) + "\n")
