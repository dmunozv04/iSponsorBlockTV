"""Reads YouTube's own "Made with AI" label (standard library only).

The official Data API does not return the label, so this uses the same unofficial
endpoint as the website. The label is recognised by the Help Center article it links
to, not by its text, so it works in any language. Auto-dubbing and "captured with a
camera" notes link to other articles and are ignored.
"""

import json
import re
import urllib.request
from dataclasses import dataclass

NEXT_URL = "https://www.youtube.com/youtubei/v1/next?prettyPrint=false"
CLIENT_VERSION = "2.20260925.00.00"
AI_ARTICLE = re.compile(r"answer/15447836\b")
VIDEO_ID = re.compile(r"(?:v=|youtu\.be/|/shorts/|/embed/|/live/|^)([\w-]{11})(?![\w-])")
HEADERS = {
    "Content-Type": "application/json",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0 Safari/537.36",
}


@dataclass
class VideoInfo:
    video_id: str
    title: str = ""
    channel_id: str = ""
    channel: str = ""
    ai_label: bool = False
    subscribers: int | None = None


def video_id_from(text):
    match = VIDEO_ID.search(text.strip())
    return match[1] if match else None


def request_body(video_id, client_version=CLIENT_VERSION):
    client = {"clientName": "WEB", "clientVersion": client_version, "hl": "pt", "gl": "BR"}
    return {"context": {"client": client}, "videoId": video_id}


def _walk(node, key):
    if isinstance(node, dict):
        for k, v in node.items():
            if k == key:
                yield v
            yield from _walk(v, key)
    elif isinstance(node, list):
        for item in node:
            yield from _walk(item, key)


def _text(node):
    node = node or {}
    return node.get("simpleText") or "".join(r.get("text", "") for r in node.get("runs", []))


def parse_count(text):
    """'725 inscritos', '1,25 mil inscritos', '3,4 mi de inscritos'"""
    match = re.search(r"([\d.,]+)\s*(mil|mi|bi)?\b", text or "")
    if not match:
        return None
    number, unit = match.groups()
    if unit:
        scale = {"mil": 1e3, "mi": 1e6, "bi": 1e9}[unit]
        return round(float(number.replace(".", "").replace(",", ".")) * scale)
    return int(re.sub(r"\D", "", number))


def parse_next(video_id, data):
    """Raises ValueError if the answer has no video data (blocked, removed, format change)."""
    owner = next(_walk(data.get("contents"), "videoOwnerRenderer"), None)
    primary = next(_walk(data.get("contents"), "videoPrimaryInfoRenderer"), None)
    if not owner and not primary:
        raise ValueError("YouTube answer without video data")
    info = VideoInfo(video_id, title=_text((primary or {}).get("title")).strip())
    if owner:
        info.channel = _text(owner.get("title"))
        info.subscribers = parse_count(_text(owner.get("subscriberCountText")))
        info.channel_id = next((b for b in _walk(owner, "browseId") if str(b).startswith("UC")), "")
    info.ai_label = any(
        AI_ARTICLE.search(json.dumps(section))
        for section in _walk(data.get("engagementPanels"), "howThisWasMadeSectionViewModel")
    )
    return info


def fetch(video_id, client_version=CLIENT_VERSION, timeout=20):
    """Blocking version, for scripts."""
    body = json.dumps(request_body(video_id, client_version)).encode()
    request = urllib.request.Request(NEXT_URL, data=body, headers=HEADERS)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return parse_next(video_id, json.load(response))
