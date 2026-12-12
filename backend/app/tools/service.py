"""持久工具任务、媒体处理及生命周期管理。"""
from __future__ import annotations

import base64
import fcntl
import importlib.util
import json
import logging
import math
import re
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from .. import config, pipeline, store
from ..providers import cos_store, volc_asr
from .errors import ServiceException
from .links import douyin, redbook

logger = logging.getLogger("koubo.tools")
MEDIA_LIMIT = 512 * 1024 * 1024
IMAGE_LIMIT = 10 * 1024 * 1024
MIN_FREE = 2 * 1024 * 1024 * 1024
QUEUE_LIMIT = 20
EXTENSIONS = {
    "audio": {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".opus", ".wma", ".amr"},
    "video": {".mp4", ".mov", ".m4v", ".mkv", ".avi", ".webm"},
    "image": {".jpg", ".jpeg", ".png", ".webp", ".bmp"},
}
ACTIVE = ("uploading", "queued", "running")
LINK_PATTERN = re.compile(r'https?://[^\s<>"，。；]+', re.I)


class ToolsService:
    def __init__(self):
        self.lock = threading.RLock()
        self.stopping = threading.Event()
        self.workers: list[threading.Thread] = []
        self.processes: set[subprocess.Popen] = set()
        self.downloads: dict[str, int] = {}
        self.lock_file = None
        self.accepting = False
        self.deleting: set[str] = set()

    @property
    def root(self) -> Path:
        return store.STORAGE / "tools"

    def directory(self, task_id: str) -> Path:
        return self.root / task_id

    def get(self, task_id: str) -> dict:
        rows = store._rows("SELECT * FROM tool_tasks WHERE id = ?", (task_id,))
        if not rows or rows[0]["status"] == "deleting":
            raise ServiceException("任务不存在或正在删除", 404)
        return rows[0]

    def view(self, task: dict, detail: bool = True) -> dict:
        result = {**task}
        result.pop("link", None)
        if not detail:
            result.pop("text", None)
        directory = self.directory(task["id"])
        names = {"source": task["source_name"]}
        if task["status"] == "done":
            names.update({"audio": "audio.mp3", "text": "result.txt"})
        result["files"] = {kind: f"/api/tools/tasks/{task['id']}/files/{kind}"
                           for kind, name in names.items()
                           if name and task["status"] in {"done", "error", "interrupted"}
                           and self._available(directory, name)}
        return result

    @staticmethod
    def _available(directory: Path, name: str) -> bool:
        if cos_store.enabled():
            return bool(cos_store.has_file(directory, name))
        return (directory / name).is_file()

    @staticmethod
    def _save(path: Path) -> None:
        if not cos_store.enabled():
            return
        key = cos_store.version_key(f"tools/{path.parent.name}/{path.name}")
        try:
            cos_store.put_file(path, key, meta_dir=path.parent)
            if cos_store.has_file(path.parent, path.name) != key:
                raise cos_store.CosError("未写入文件索引")
        except (OSError, cos_store.CosError) as exc:
            raise ServiceException("保存至 COS 失败，请稍后重试", 503) from exc

    @staticmethod
    def _clear_temp(directory: Path) -> None:
        if not cos_store.enabled() or not directory.exists():
            return
        for path in directory.iterdir():
            if path.name != cos_store.META_FILE and path.is_file():
                path.unlink(missing_ok=True)

    def list(self) -> list[dict]:
        return [self.view(t, False) for t in store._rows(
            "SELECT * FROM tool_tasks WHERE status != 'deleting' ORDER BY created_at DESC LIMIT 100")]

    def update(self, task_id: str, **fields) -> None:
        store._update("tool_tasks", task_id, {**fields, "updated_at": time.time()})

    def capabilities(self) -> dict:
        ffmpeg = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
        asr = ffmpeg and bool(config.VOLC_SPEECH_API_KEY)
        pillow = importlib.util.find_spec("PIL") is not None
        ocr = pillow and bool(config.BAIDU_OCR_API_KEY and config.BAIDU_OCR_SECRET_KEY)
        chrome, driver = douyin.browser_paths()
        browser = bool(chrome and driver and importlib.util.find_spec("selenium"))
        return {
            "audio": {"available": asr, "reason": "" if asr else "需要 FFmpeg 和语音识别配置"},
            "video": {"available": ffmpeg, "reason": "" if ffmpeg else "服务器未安装 FFmpeg"},
            "transcribe": {"available": asr, "reason": "" if asr else "未配置语音识别服务"},
            "image": {"available": ocr, "reason": "" if ocr else "需要 Pillow 和百度 OCR 配置"},
            "douyin": {"available": asr and browser, "reason": "" if asr and browser else "需要语音识别、Selenium、Chromium 和 chromedriver"},
            "redbook": {"available": asr, "reason": "" if asr else "需要 FFmpeg 和语音识别配置"},
            "limits": {"media_bytes": MEDIA_LIMIT, "image_bytes": IMAGE_LIMIT, "duration_seconds": 1800, "queue": QUEUE_LIMIT},
        }

    def require_capability(self, kind: str, action: str) -> None:
        capabilities = self.capabilities()
        item = capabilities.get(kind)
        if not item or not item.get("available"):
            raise ServiceException((item or {}).get("reason", "工具类型无效"), 503)
        if action == "transcribe" and kind != "image" and not capabilities["transcribe"]["available"]:
            raise ServiceException(capabilities["transcribe"]["reason"], 503)

    def _capacity(self) -> None:
        if not self.accepting:
            raise ServiceException("工具服务正在启动或停止，请稍后重试", 503)
        count = store._rows("SELECT COUNT(*) AS n FROM tool_tasks WHERE status IN ('uploading','queued','running')")[0]["n"]
        if count >= QUEUE_LIMIT:
            raise ServiceException("任务队列已满，请等待部分任务完成", 429)
        if store.disk_free() < MIN_FREE + MEDIA_LIMIT:
            raise ServiceException("服务器可用空间不足，请清理历史文件", 507)

    def reserve(self, kind: str, action: str, filename: str, link: str = "") -> dict:
        if action not in {"transcribe", "extract"} or (action == "extract" and kind != "video"):
            raise ServiceException("该工具不支持此处理方式")
        self.require_capability(kind, action)
        filename = Path(filename.replace("\\", "/")).name[:200]
        ext = Path(filename).suffix.lower()
        if not link and ext not in EXTENSIONS.get(kind, set()):
            raise ServiceException("文件格式不受支持")
        with self.lock:
            self._capacity()
            if not link and store._rows("SELECT COUNT(*) AS n FROM tool_tasks WHERE status = 'uploading'")[0]["n"] >= 2:
                raise ServiceException("同时上传数量已达上限，请稍后再试", 429)
            task_id, now = uuid.uuid4().hex, time.time()
            source_name = "source.mp4" if link else "source" + ext
            status = "queued" if link else "uploading"
            self.directory(task_id).mkdir(parents=True)
            try:
                store._exec("INSERT INTO tool_tasks (id,kind,action,filename,source_name,link,status,stage,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                            (task_id, kind, action, filename, source_name, link, status, "等待处理" if link else "上传中", now, now))
            except BaseException:
                shutil.rmtree(self.directory(task_id), ignore_errors=True)
                raise
            return self.get(task_id)

    def submit_link(self, text: str) -> dict:
        match = LINK_PATTERN.search(text)
        if not match:
            raise ServiceException("请粘贴抖音或小红书的分享链接或分享文案")
        url = match.group().rstrip(".,;，。；)）]")
        host = (urlsplit(url).hostname or "").lower()
        if host == "douyin.com" or host.endswith(".douyin.com"):
            kind, name = "douyin", "抖音分享视频.mp4"
        elif any(host == h or host.endswith("." + h) for h in redbook.PAGE_HOSTS):
            kind, name = "redbook", "小红书分享视频.mp4"
        else:
            raise ServiceException("目前支持抖音和小红书分享链接")
        if len(url) > 2048:
            raise ServiceException("分享链接过长")
        return self.view(self.reserve(kind, "transcribe", name, url))

    def abort_upload(self, task_id: str) -> None:
        with self.lock:
            with store._lock:
                removed = store.db().execute("DELETE FROM tool_tasks WHERE id = ? AND status = 'uploading'", (task_id,)).rowcount
            # 完成上传后的响应断连不能清理已交给工作线程的源文件。
            if removed:
                shutil.rmtree(self.directory(task_id), ignore_errors=True)

    def finish_upload(self, task: dict, size: int) -> dict:
        if not size:
            raise ServiceException("文件为空")
        source = self.directory(task["id"]) / task["source_name"]
        duration = self.validate_source(source, task["kind"])
        self._save(source)
        with self.lock:
            self.update(task["id"], status="queued", stage="等待处理", duration=duration)
        return self.view(self.get(task["id"]))

    def validate_source(self, path: Path, kind: str) -> float | None:
        if kind == "image":
            from PIL import Image
            try:
                with Image.open(path) as img:
                    if img.format not in {"JPEG", "PNG", "WEBP", "BMP"} or img.width * img.height > 40_000_000:
                        raise ServiceException("图片格式不受支持或超过 4000 万像素")
                    img.verify()
            except (OSError, ValueError, Image.DecompressionBombError) as exc:
                raise ServiceException("图片内容无效，请重新选择图片") from exc
            return None
        with pipeline.ffmpeg_sem:
            result = self.run_process(["ffprobe", "-v", "error", "-protocol_whitelist", "file", "-show_format", "-show_streams", "-of", "json", str(path)], 30)
        try:
            data = json.loads(result)
            duration = float((data.get("format") or {}).get("duration") or max(float(s.get("duration") or 0) for s in data.get("streams", [])))
            streams = {s.get("codec_type") for s in data.get("streams", [])}
        except (ValueError, TypeError) as exc:
            raise ServiceException("无法识别媒体文件或时长") from exc
        if not math.isfinite(duration) or duration <= 0 or duration > 1800:
            raise ServiceException("支持时长在 30 分钟以内的音视频")
        if "audio" not in streams or (kind in {"video", "douyin", "redbook"} and "video" not in streams):
            raise ServiceException("媒体缺少有效的音轨或视频轨道")
        return duration

    def run_process(self, command: list[str], timeout: int) -> str:
        with self.lock:
            if self.stopping.is_set():
                raise ServiceException("服务停止，任务已中断")
            process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.processes.add(process)
        try:
            stdout, _ = process.communicate(timeout=timeout)
            if process.returncode:
                raise ServiceException("媒体解析失败，请确认文件完整且包含有效音轨")
            return stdout.decode("utf-8", errors="replace")
        except subprocess.TimeoutExpired as exc:
            process.kill()
            process.communicate()
            raise ServiceException("媒体处理超时，请尝试较短的文件") from exc
        finally:
            with self.lock:
                self.processes.discard(process)

    def ffmpeg(self, args: list[str]) -> None:
        with pipeline.ffmpeg_sem:
            self.run_process(["ffmpeg", "-nostdin", "-v", "error", "-y", "-threads", "2", *args], 300)

    def ocr(self, source: Path) -> str:
        from PIL import Image, ImageOps
        import io
        with Image.open(source) as img:
            img = ImageOps.exif_transpose(img).convert("RGB")
            img.thumbnail((4096, 4096))
            buffer = io.BytesIO()
            img.save(buffer, "JPEG", quality=85)
        with httpx.Client(timeout=60, trust_env=False) as client:
            response = client.post("https://aip.baidubce.com/oauth/2.0/token", data={
                "grant_type": "client_credentials", "client_id": config.BAIDU_OCR_API_KEY,
                "client_secret": config.BAIDU_OCR_SECRET_KEY})
            if response.status_code != 200:
                raise ServiceException("图片识别授权失败，请检查百度 OCR 配置")
            token = response.json().get("access_token")
            if not token:
                raise ServiceException("图片识别授权失败，请检查百度 OCR 配置")
            response = client.post("https://aip.baidubce.com/rest/2.0/ocr/v1/accurate_basic",
                                   params={"access_token": token}, data={"image": base64.b64encode(buffer.getvalue()).decode()})
            if response.status_code != 200:
                raise ServiceException("图片识别服务暂时不可用")
            data = response.json()
            if data.get("error_code"):
                code = data["error_code"]
                raise ServiceException(f"百度 OCR 识别失败（错误码 {code}），请检查额度、接口权限和图片内容")
        return "\n".join(row.get("words", "") for row in data.get("words_result", []))

    def process(self, task: dict) -> None:
        try:
            if self.stopping.is_set():
                raise ServiceException("服务停止，任务已中断")
            self.require_capability(task["kind"], task["action"])
            if store.disk_free() < MIN_FREE:
                raise ServiceException("服务器可用空间不足，请清理历史文件后重试", 507)
            self._process(task)
        finally:
            self._clear_temp(self.directory(task["id"]))

    def _process(self, task: dict) -> None:
        task_id = task["id"]
        directory = self.directory(task_id)
        source = directory / task["source_name"]
        key = cos_store.has_file(directory, source.name)
        if key and not source.exists():
            try:
                cos_store.pull_to_local(key, source)
            except cos_store.CosError as exc:
                raise ServiceException("读取 COS 原文件失败，请确认文件尚未过期", 503) from exc
        elif not key and task["link"]:
            self.update(task_id, stage="正在获取平台视频")
            if task["kind"] == "douyin":
                douyin.download_video(task["link"], source)
            else:
                redbook.download_video(task["link"], source, self.ffmpeg)
            duration = self.validate_source(source, task["kind"])
            self._save(source)
            self.update(task_id, duration=duration)
        if not source.is_file():
            raise ServiceException("原文件已清理，请重新上传")
        if cos_store.enabled() and not key and not task["link"]:
            self._save(source)
        if task["kind"] == "image":
            self.update(task_id, stage="正在识别图片文字")
            text = self.ocr(source)
        else:
            self.update(task_id, stage="正在提取音频")
            mp3 = directory / "audio.mp3"
            self.ffmpeg(["-protocol_whitelist", "file", "-i", str(source), "-t", "1800", "-vn", "-ac", "1", "-ar", "16000", "-c:a", "libmp3lame", "-b:a", "64k", str(mp3)])
            text = ""
            if task["action"] == "transcribe":
                wav = directory / "recognition.wav"
                try:
                    self.ffmpeg(["-protocol_whitelist", "file", "-i", str(mp3), "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav)])
                    self.update(task_id, stage="正在识别语音")
                    result = volc_asr.transcribe(wav)
                    text = result["text"]
                    store.write_json(directory / "transcript.json", result)
                finally:
                    wav.unlink(missing_ok=True)
        if task["action"] == "transcribe":
            temp = directory / "result.txt.tmp"
            temp.write_text(text, encoding="utf-8")
            temp.replace(directory / "result.txt")
        if cos_store.enabled():
            self.update(task_id, stage="正在保存至 COS")
            for name in ("audio.mp3", "transcript.json", "result.txt"):
                if (directory / name).is_file():
                    self._save(directory / name)
            self._clear_temp(directory)
        with self.lock:
            if self.stopping.is_set():
                raise ServiceException("服务停止，任务已中断")
            self.update(task_id, status="done", stage="已完成" if text or task["action"] == "extract" else "已完成，未识别到文字", text=text, message="")

    def _worker(self) -> None:
        while not self.stopping.is_set():
            with self.lock:
                if self.stopping.is_set():
                    return
                tasks = store._rows("SELECT * FROM tool_tasks WHERE status = 'queued' ORDER BY created_at LIMIT 1")
                task = tasks[0] if tasks else None
                if task:
                    with store._lock:
                        claimed = store.db().execute("UPDATE tool_tasks SET status='running',stage='开始处理',updated_at=? WHERE id=? AND status='queued'", (time.time(), task["id"])).rowcount
                    if not claimed:
                        task = None
            if not task:
                self.stopping.wait(0.75)
                continue
            try:
                self.process(task)
            except Exception as exc:
                if isinstance(exc, (ServiceException, volc_asr.AsrError)):
                    message = str(exc)[:500]
                elif isinstance(exc, httpx.HTTPError):
                    message = "远端服务连接失败，请稍后重试"
                else:
                    message = "处理失败，请检查文件或分享链接后重试"
                    logger.error("工具任务异常 id=%s type=%s", task["id"], type(exc).__name__)
                self.update(task["id"], status="interrupted" if self.stopping.is_set() else "error", stage="处理停止", message=message)

    def start(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock_file = (self.root / ".worker.lock").open("a")
        try:
            fcntl.flock(self.lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            self.lock_file.close()
            raise RuntimeError("工具任务调度只支持一个后端进程") from exc
        with self.lock:
            self.stopping.clear()
            for task in store._rows("SELECT * FROM tool_tasks WHERE status IN ('running','uploading','deleting')"):
                if task["status"] == "deleting":
                    if cos_store.enabled():
                        continue
                    try:
                        self._clean_deleted(task["id"])
                    except ServiceException:
                        continue
                elif task["status"] == "uploading":
                    shutil.rmtree(self.directory(task["id"]), ignore_errors=True)
                    store._exec("DELETE FROM tool_tasks WHERE id=?", (task["id"],))
                else:
                    self.update(task["id"], status="interrupted", stage="服务重启", message="服务重启导致中断，可点击重试")
            if cos_store.enabled():
                for row in store._rows("SELECT id FROM tool_tasks WHERE status IN ('done','error','interrupted')"):
                    directory = self.directory(row["id"])
                    if (directory / cos_store.META_FILE).is_file() or self.get(row["id"])["link"]:
                        self._clear_temp(directory)
            self.accepting = True
        self.workers = [threading.Thread(target=self._worker, name=f"tools-{i}", daemon=True) for i in range(2)]
        if cos_store.enabled():
            self.workers.append(threading.Thread(target=self._maintenance, name="tools-cleanup", daemon=True))
        for worker in self.workers:
            worker.start()

    def _maintenance(self) -> None:
        configured = False
        while not self.stopping.is_set():
            if not configured:
                try:
                    cos_store.ensure_lifecycle()
                    configured = True
                except Exception as exc:
                    logger.warning("COS 生命周期配置失败，将重试 type=%s", type(exc).__name__)
            try:
                cos_store.sweep_expired()
                for row in store._rows("SELECT id FROM tool_tasks WHERE status='deleting'"):
                    if self.stopping.is_set():
                        return
                    try:
                        self._clean_deleted(row["id"])
                    except ServiceException:
                        logger.warning("工具文件删除待重试 id=%s", row["id"])
            except Exception as exc:
                logger.warning("定期清理失败 type=%s", type(exc).__name__)
            self.stopping.wait(300)

    def stop(self) -> None:
        with self.lock:
            self.accepting = False
            self.stopping.set()
            for process in self.processes:
                if process.poll() is None:
                    process.kill()
        deadline = time.monotonic() + 5
        for worker in self.workers:
            worker.join(max(0, deadline - time.monotonic()))
        if self.lock_file and not any(w.is_alive() for w in self.workers):
            self.lock_file.close()
            self.lock_file = None

    def retry(self, task_id: str) -> dict:
        with self.lock:
            task = self.get(task_id)
            if task["status"] not in {"error", "interrupted"}:
                raise ServiceException("只有失败或中断的任务可以重试", 409)
            if self.downloads.get(task_id, 0):
                raise ServiceException("文件正在下载，请下载完成后重试", 409)
            self._capacity()
            self.require_capability(task["kind"], task["action"])
            if not task["link"] and not self._available(self.directory(task_id), task["source_name"]):
                raise ServiceException("原文件已丢失，请重新上传")
            self.update(task_id, status="queued", stage="等待重试", message="", text="")
            return self.view(self.get(task_id))

    def _clean_deleted(self, task_id: str) -> None:
        with self.lock:
            if task_id in self.deleting:
                raise ServiceException("任务正在删除", 409)
            self.deleting.add(task_id)
        directory = self.directory(task_id)
        try:
            if cos_store.enabled():
                cos_store.delete_task(task_id)
            if directory.exists():
                shutil.rmtree(directory)
            store._exec("DELETE FROM tool_tasks WHERE id=? AND status='deleting'", (task_id,))
        except (OSError, ValueError, cos_store.CosError) as exc:
            logger.error("工具文件清理失败 id=%s", task_id)
            raise ServiceException("文件清理失败，后台将重试", 503) from exc
        finally:
            with self.lock:
                self.deleting.discard(task_id)

    def delete(self, task_id: str) -> None:
        with self.lock:
            rows = store._rows("SELECT status FROM tool_tasks WHERE id=?", (task_id,))
            if not rows:
                return
            if rows[0]["status"] in {"running", "uploading"} or self.downloads.get(task_id, 0):
                raise ServiceException("任务正在处理、上传或下载，请稍后删除", 409)
            self.update(task_id, status="deleting")
        self._clean_deleted(task_id)

    def acquire_file(self, task_id: str, kind: str) -> tuple[Path, str]:
        with self.lock:
            task = self.get(task_id)
            view = self.view(task)
            if kind not in view["files"]:
                raise ServiceException("文件尚未生成或已清理", 404)
            names = {"source": task["source_name"], "audio": "audio.mp3", "text": "result.txt"}
            path = self.directory(task_id) / names[kind]
            download_name = task["filename"] if kind == "source" else Path(task["filename"]).stem + path.suffix
            self.downloads[task_id] = self.downloads.get(task_id, 0) + 1
            return path, download_name

    def release_file(self, task_id: str) -> None:
        with self.lock:
            remaining = self.downloads.get(task_id, 1) - 1
            if remaining:
                self.downloads[task_id] = remaining
            else:
                self.downloads.pop(task_id, None)


service = ToolsService()
