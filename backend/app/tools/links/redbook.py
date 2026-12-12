"""复用旧项目的小红书初始状态、流选择及分离音视频合并逻辑。"""
from __future__ import annotations

import json
import re
import tempfile
from html.parser import HTMLParser
from pathlib import Path

from ..errors import ServiceException
from .url_security import download, read_page

PAGE_HOSTS = {"xhslink.com", "xhslink.cn", "xiaohongshu.com", "rednote.com"}
MEDIA_HOSTS = {"xhscdn.com", "xiaohongshu.com", "xhslink.com", "xhslink.cn"}


class VideoMeta(HTMLParser):
    url = ""

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "meta" and (values.get("property") or values.get("name")) in {"og:video", "og:video:url"}:
            self.url = values.get("content") or ""


def parse_video(html: str) -> dict:
    match = re.search(r"window\.__INITIAL_STATE__\s*=\s*(\{.*?\})\s*</script>", html, re.S)
    if not match:
        return {}
    try:
        state = json.loads(re.sub(r"\bundefined\b(?=\s*[,}\]])", "null", match.group(1)))
    except json.JSONDecodeError:
        return {}
    data = ((state.get("noteData") or {}).get("data") or {}).get("noteData") or {}
    if not data:
        notes = (state.get("note") or {}).get("noteDetailMap") or {}
        data = next(((v.get("note") or {}) for v in notes.values() if isinstance(v, dict)), {})
    return data.get("video") or {}


def choose_streams(video: dict) -> list[str]:
    items = []
    groups = [video.get("media") or {}]
    media_v2 = video.get("mediaV2") or {}
    if isinstance(media_v2, str):
        try:
            media_v2 = json.loads(media_v2)
        except json.JSONDecodeError:
            media_v2 = {}
    groups.append(media_v2)
    for media in groups:
        for streams in (media.get("stream") or {}).values():
            for raw in streams if isinstance(streams, list) else []:
                if not isinstance(raw, dict):
                    continue
                backups = raw.get("backupUrls") or raw.get("backup_urls") or []
                url = raw.get("masterUrl") or raw.get("master_url") or next(iter(backups), "")
                if url:
                    item = {**raw, "url": url}
                    for camel, snake in (("videoCodec", "video_codec"), ("audioCodec", "audio_codec"),
                                         ("audioDuration", "audio_duration"), ("audioBitrate", "audio_bitrate"),
                                         ("streamType", "stream_type")):
                        if item.get(camel) is None:
                            item[camel] = item.get(snake)
                    items.append(item)
    videos, audios, muxed = [], [], []
    for item in items:
        url, fmt = item["url"].split("?", 1)[0].lower(), str(item.get("format") or "").lower()
        if fmt == "m4s" or url.endswith(".m4s") or (item.get("videoCodec") and not item.get("audioCodec") and not item.get("audioDuration")):
            videos.append(item)
        elif fmt == "m4a" or url.endswith(".m4a") or (item.get("audioCodec") and not item.get("videoCodec") and not item.get("width")):
            audios.append(item)
        else:
            muxed.append(item)
    if videos and audios:
        return [max(videos, key=lambda x: int(x.get("width") or 0) * int(x.get("height") or 0))["url"],
                max(audios, key=lambda x: int(x.get("audioBitrate") or 0))["url"]]
    if muxed:
        return [min(muxed, key=lambda x: (x.get("streamType") == 259, -int(x.get("width") or 0)))["url"]]
    origin = (video.get("consumer") or {}).get("originVideoKey")
    return ["https://sns-video-bd.xhscdn.com/" + origin.lstrip("/")] if origin else []


def download_video(url: str, output: Path, run_ffmpeg) -> None:
    html = read_page(url, PAGE_HOSTS)
    urls = choose_streams(parse_video(html))
    if not urls:
        meta = VideoMeta()
        meta.feed(html)
        urls = [meta.url] if meta.url else []
    if not urls:
        raise ServiceException("未找到小红书视频，请使用公开的视频笔记分享链接，或上传原视频")
    if len(urls) == 1:
        download(urls[0], output, MEDIA_HOSTS)
        return
    with tempfile.TemporaryDirectory(dir=output.parent, prefix="streams-") as temp:
        video, audio = Path(temp) / "video.m4s", Path(temp) / "audio.m4a"
        download(urls[0], video, MEDIA_HOSTS)
        download(urls[1], audio, MEDIA_HOSTS)
        run_ffmpeg(["-protocol_whitelist", "file", "-i", str(video), "-protocol_whitelist", "file", "-i", str(audio),
                    "-map", "0:v:0", "-map", "1:a:0", "-c", "copy", "-movflags", "+faststart", str(output)])
