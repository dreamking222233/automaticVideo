"""网页后端：批次/视频的增删查、上传、启动处理、进度推送（SSE）、人工调整、下载。"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import re
import shutil
import threading
import time
import urllib.parse
import uuid
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import config, pipeline, store
from .core import overview as overview_mod
from .providers import cos_store

logger = logging.getLogger("koubo.auth")

FRONT_AUTH_OPEN_PATHS = {"/api/auth/status", "/api/auth/login"}
SESSION_COOKIE = "koubo_session"
SESSION_MAX_AGE = 30 * 86400
LOGIN_WINDOW_SEC = 300
LOGIN_MAX_FAILURES = 5
_login_failures: dict[str, list[float]] = {}
_auth_lock = threading.Lock()
FRONTEND_DIST = config.ROOT / "frontend" / "dist"
VIDEO_EXTS = {".mov", ".mp4", ".m4v"}


def _safe_ensure_cors() -> None:
    try:
        cos_store.ensure_cors()
        cos_store.ensure_accelerate()
        cos_store.ensure_lifecycle()
    except Exception:
        logger.exception("启动时初始化 COS CORS/全球加速/生命周期失败")


@asynccontextmanager
async def lifespan(_: FastAPI):
    store.db()
    pipeline.recover()
    if cos_store.enabled():
        pipeline.io_pool.submit(_safe_ensure_cors)
    yield


app = FastAPI(title="智能口播剪辑", lifespan=lifespan)


def _session_token() -> str:
    """基于 ACCESS_PASSWORD 派生稳定会话令牌：重启不失效，修改密码即全部失效。"""
    return hmac.new(
        config.ACCESS_PASSWORD.encode("utf-8"),
        b"koubo-web-session-v1",
        hashlib.sha256,
    ).hexdigest()


def _client_ip(request: Request) -> str:
    """提取真实客户端 IP（兼容 Nginx 反代头）。"""
    real_ip = (request.headers.get("x-real-ip") or "").strip()
    if real_ip:
        return real_ip
    xff = (request.headers.get("x-forwarded-for") or "").strip()
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _is_authenticated(request: Request) -> bool:
    """未配置 ACCESS_PASSWORD 时直接放行；否则校验会话 Cookie 或 Bearer 密码。"""
    if not config.ACCESS_PASSWORD:
        return True
    token = request.cookies.get(SESSION_COOKIE, "")
    if token and hmac.compare_digest(token, _session_token()):
        return True
    auth = (request.headers.get("authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        secret = auth[7:].strip()
        if hmac.compare_digest(secret, config.ACCESS_PASSWORD):
            return True
    return False


@app.middleware("http")
async def auth_guard(request: Request, call_next):
    """拦截未认证的 /api/* 请求；静态页面交由前端渲染密码登录门禁。"""
    path = request.url.path
    if config.ACCESS_PASSWORD and path.startswith("/api/") and path not in FRONT_AUTH_OPEN_PATHS:
        if not _is_authenticated(request):
            ip = _client_ip(request)
            logger.warning("未授权接口访问被拒绝 ip=%s path=%s", ip, path)
            return JSONResponse({"detail": "请先登录验证访问密码"}, status_code=401)
    return await call_next(request)


class LoginIn(BaseModel):
    password: str = ""


@app.get("/api/auth/status")
def auth_status(request: Request) -> dict:
    return {"enabled": bool(config.ACCESS_PASSWORD), "authenticated": _is_authenticated(request)}


@app.post("/api/auth/login")
def auth_login(body: LoginIn, request: Request) -> JSONResponse:
    if not config.ACCESS_PASSWORD:
        return JSONResponse({"ok": True})

    ip = _client_ip(request)
    now = time.time()
    with _auth_lock:
        recent = [ts for ts in _login_failures.get(ip, []) if now - ts < LOGIN_WINDOW_SEC]
        if recent:
            _login_failures[ip] = recent
        else:
            _login_failures.pop(ip, None)
        if len(recent) >= LOGIN_MAX_FAILURES:
            logger.warning("登录失败次数过多，临时限流 ip=%s count=%d", ip, len(recent))
            raise HTTPException(429, "密码错误次数过多，请 5 分钟后再试")

    if not hmac.compare_digest(body.password, config.ACCESS_PASSWORD):
        with _auth_lock:
            failures = [ts for ts in _login_failures.get(ip, []) if now - ts < LOGIN_WINDOW_SEC]
            failures.append(now)
            _login_failures[ip] = failures
            fail_count = len(failures)
        logger.warning("登录密码错误 ip=%s fail_count=%d", ip, fail_count)
        raise HTTPException(401, "访问密码错误")

    with _auth_lock:
        _login_failures.pop(ip, None)
    logger.info("访问验证通过 ip=%s", ip)
    resp = JSONResponse({"ok": True})
    resp.set_cookie(
        key=SESSION_COOKIE,
        value=_session_token(),
        max_age=SESSION_MAX_AGE,
        httponly=True,
        samesite="lax",
        path="/",
    )
    return resp


@app.post("/api/auth/logout")
def auth_logout() -> JSONResponse:
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(key=SESSION_COOKIE, path="/")
    return resp


# ---------- 工具 ----------
def need_batch(bid: str) -> dict:
    b = store.get_batch(bid)
    if b is None:
        raise HTTPException(404, "批次不存在")
    return b


def need_video(vid: str) -> dict:
    v = store.get_video(vid)
    if v is None:
        raise HTTPException(404, "视频不存在")
    return v


def _decision_summary(decisions: list[dict]) -> dict:
    """汇总 AI 片段去留决策统计，供批次总览与视频卡片直接展示。"""
    reasons: dict[str, int] = {}
    kept = 0
    edited = 0
    for d in decisions:
        if d.get("keep"):
            kept += 1
        else:
            r = d.get("reason") or "其他"
            reasons[r] = reasons.get(r, 0) + 1
        if d.get("edited"):
            edited += 1
    total = len(decisions)
    return {
        "total": total,
        "kept": kept,
        "dropped": total - kept,
        "edited": edited,
        "reasons": reasons,
    }


def _build_blades(units: list, decisions: list[dict], spans: list[dict], pauses: list[dict]) -> list[dict]:
    """根据保留区间、停顿记录与片段决策，反推每一刀在原片与成片中的精确位置及剪除内容。"""
    if len(spans) < 2:
        return []

    dec_map = {d["id"]: d for d in decisions}
    unit_map = {u.id: u for u in units}
    pause_map = {(p.get("unit_before"), p.get("unit_after")): p for p in pauses}

    blades: list[dict] = []
    cum_out = 0.0
    for i in range(len(spans) - 1):
        cur_sp = spans[i]
        nxt_sp = spans[i + 1]
        cum_out += max(0.0, cur_sp["end"] - cur_sp["start"])

        # 优先按前后边界片段编号精确匹配停顿记录；未命中时按序号兜底
        pause_item = pause_map.get((cur_sp["unit_to"], nxt_sp["unit_from"]))
        if pause_item is None and i < len(pauses):
            pause_item = pauses[i]

        # 收集夹在两段保留区间之间的所有被剪除语音片段及 AI 理由
        dropped_units = []
        for uid in range(cur_sp["unit_to"] + 1, nxt_sp["unit_from"]):
            u = unit_map.get(uid)
            if u is None:
                continue
            d = dec_map.get(uid, {})
            if d.get("keep"):
                continue
            dropped_units.append({
                "id": u.id,
                "start": u.start,
                "end": u.end,
                "text": u.text,
                "is_main": u.is_main,
                "reason": d.get("reason", "剪除"),
                "note": d.get("note", ""),
            })

        cut_start = cur_sp["end"]
        cut_end = nxt_sp["start"]
        kind = pause_item.get("kind") if pause_item else ("接缝" if dropped_units else "收紧停顿")
        raw_norm = pause_item.get("norm") if pause_item else None

        blades.append({
            "index": i + 1,
            "cut_start": cut_start,
            "cut_end": cut_end,
            "cut_duration": round(max(0.0, cut_end - cut_start), 2),
            "out_time": round(cum_out, 2),
            "kind": kind,
            "pause_before": pause_item.get("before") if pause_item else None,
            "pause_after": pause_item.get("after") if pause_item else None,
            "norm": round(raw_norm, 2) if raw_norm is not None else None,
            "unit_before": cur_sp["unit_to"],
            "unit_after": nxt_sp["unit_from"],
            "dropped_units": dropped_units,
        })
    return blades


def video_view(v: dict) -> dict:
    d = store.video_dir(v)
    cut = store.read_json(d / "cutlist.json", {"spans": [], "pauses": []})
    dec = store.read_json(d / "decision.json", {"decisions": []})
    src_name = store.source_path(v).name
    return {
        **{k: v[k] for k in ("id", "batch_id", "filename", "idx", "status", "stage", "progress", "message",
                             "raw_duration", "out_duration", "cuts", "stale")},
        "has_source": store.source_path(v).exists() or bool(cos_store.has_file(d, src_name)),
        "has_preview": (d / "preview.mp4").exists() or bool(cos_store.has_file(d, "preview.mp4")),
        "has_output": (d / "output.mp4").exists() or bool(cos_store.has_file(d, "output.mp4")),
        "has_cutlist": (d / "cutlist.json").exists(),
        "has_asr": (d / "asr.json").exists(),
        "has_decision": (d / "decision.json").exists(),
        "spans": cut.get("spans", []),
        "pauses": cut.get("pauses", []),
        "decision_summary": _decision_summary(dec.get("decisions", [])),
    }


def snapshot(bid: str) -> dict | None:
    b = store.get_batch(bid)
    if b is None:
        return None
    script = pipeline.load_script(bid)
    return {
        "batch": {k: b[k] for k in ("id", "name", "script_text", "status", "message", "created_at")},
        "running": pipeline.is_running(bid),
        "script": script,
        "videos": [video_view(v) for v in store.list_videos(bid)],
    }


def guard_idle(bid: str) -> None:
    if pipeline.is_running(bid):
        raise HTTPException(409, "这个批次正在处理中，请等它完成")


# ---------- 系统 ----------
@app.get("/api/system")
def system() -> dict:
    return {"disk_free": store.disk_free(), "storage_used": store.dir_size(store.BATCHES)}


# ---------- 批次 ----------
class BatchIn(BaseModel):
    name: str = ""
    script_text: str = ""


@app.get("/api/batches")
def list_batches() -> list[dict]:
    out = []
    for b in store.list_batches():
        vs = store.list_videos(b["id"])
        out.append({
            **{k: b[k] for k in ("id", "name", "status", "message", "created_at")},
            "video_count": len(vs),
            "done_count": sum(v["status"] == "done" for v in vs),
            "size": store.dir_size(store.batch_dir(b["id"])),
            "total_raw_duration": round(sum(v["raw_duration"] or 0 for v in vs), 2),
            "total_out_duration": round(sum(v["out_duration"] or 0 for v in vs), 2),
            "total_cuts": sum(v["cuts"] or 0 for v in vs),
        })
    return out


@app.post("/api/batches")
def create_batch(body: BatchIn) -> dict:
    import time

    name = body.name.strip() or time.strftime("%m月%d日 %H:%M 的批次")
    return snapshot(store.create_batch(name, body.script_text)["id"])


@app.get("/api/batches/{bid}")
def get_batch(bid: str) -> dict:
    need_batch(bid)
    return snapshot(bid)


@app.patch("/api/batches/{bid}")
def patch_batch(bid: str, body: BatchIn) -> dict:
    need_batch(bid)
    guard_idle(bid)
    fields = {"script_text": body.script_text}
    if body.name.strip():
        fields["name"] = body.name.strip()
    store.update_batch(bid, **fields)
    return snapshot(bid)


@app.delete("/api/batches/{bid}")
def delete_batch(bid: str) -> dict:
    need_batch(bid)
    guard_idle(bid)
    store.delete_batch(bid)
    return {"ok": True}


@app.post("/api/batches/{bid}/clean")
def clean_batch(bid: str) -> dict:
    need_batch(bid)
    guard_idle(bid)
    return {"freed": store.clean_intermediate(bid)}


class StartIn(BaseModel):
    force: bool = False  # True = 重新让 AI 判断（转写结果仍然复用）


@app.post("/api/batches/{bid}/start")
def start_batch(bid: str, body: StartIn) -> dict:
    need_batch(bid)
    if not store.list_videos(bid):
        raise HTTPException(400, "请先上传视频")
    try:
        pipeline.start_batch(bid, force=body.force)
    except pipeline.PipelineError as e:
        raise HTTPException(409, str(e))
    return snapshot(bid)


@app.get("/api/batches/{bid}/events")
async def batch_events(bid: str, request: Request) -> StreamingResponse:
    need_batch(bid)

    async def gen():
        last, idle = None, 0
        while not await request.is_disconnected():
            snap = snapshot(bid)
            if snap is None:
                yield "event: gone\ndata: {}\n\n"
                return
            key = json.dumps(snap, ensure_ascii=False, sort_keys=True)
            if key != last:
                last, idle = key, 0
                yield f"data: {key}\n\n"
            else:
                idle += 1
                if idle % 15 == 0:
                    yield ": keepalive\n\n"
            await asyncio.sleep(1)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/batches/{bid}/overview")
def batch_overview(bid: str) -> dict:
    """整批总览：稿子每一句 × 每个学生；以及每个句间位置的全班正常停顿"""
    need_batch(bid)
    script = pipeline.load_script(bid)
    sentences = script["sentences"]
    cols = []
    for v in store.list_videos(bid):
        try:
            units = pipeline.load_units(v)
            keep = [d["keep"] for d in pipeline.load_decisions(v)]
        except pipeline.PipelineError:
            continue
        cols.append({"video_id": v["id"], "filename": v["filename"],
                     "rows": overview_mod.video_overview(units, keep, sentences)})
    norms = pipeline.load_norms(bid)
    ends = [b - 1 for _, b in overview_mod.sentence_ranges(sentences)]  # 每句最后一个字的位置
    return {"sentences": sentences, "source": script.get("source", ""), "videos": cols,
            "pause_after": [norms.get(p) for p in ends]}


def _content_disposition(filename: str) -> str:
    """生成同时兼容 RFC 5987 UTF-8 中文名与 ASCII 兜底的 Content-Disposition。"""
    ext = Path(filename).suffix
    return f"attachment; filename=\"download{ext}\"; filename*=UTF-8''{urllib.parse.quote(filename)}"


@app.get("/api/batches/{bid}/download")
def download_batch(bid: str):
    b = need_batch(bid)
    bdir = store.batch_dir(bid)
    outs: list[tuple[dict, Path]] = []
    for v in store.list_videos(bid):
        vdir = store.video_dir(v)
        p = vdir / "output.mp4"
        if not p.exists():
            cos_key = cos_store.has_file(vdir, "output.mp4")
            if cos_key:
                cos_store.pull_to_local(cos_key, p)
        if p.exists():
            outs.append((v, p))
    if not outs:
        raise HTTPException(404, "还没有导出好的成片")

    # 按成片清单和时间戳生成稳定压缩包缓存，避免重复压缩并支持断点续传/COS 直下
    sig = [(v["id"], int(p.stat().st_mtime), p.stat().st_size) for v, p in outs]
    digest = hashlib.sha1(json.dumps(sig).encode("utf-8")).hexdigest()[:8]
    zname = f"outputs_{digest}.zip"
    zpath = bdir / zname
    if not zpath.exists():
        for old_zip in bdir.glob("outputs_*.zip"):
            old_zip.unlink(missing_ok=True)
        tmp = bdir / f"{zname}.tmp"
        used: set[str] = set()
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_STORED) as z:
            for v, p in outs:
                name = Path(v["filename"]).stem + ".mp4"
                while name in used:
                    name = Path(name).stem + "_" + v["id"][:4] + ".mp4"
                used.add(name)
                z.write(p, name)
        tmp.replace(zpath)

    dl_name = f"{b['name']}.zip"
    if cos_store.enabled():
        cos_key = cos_store.has_file(bdir, zname)
        if not cos_key:
            try:
                cos_key = f"batches/{bid}/{zname}"
                cos_store.put_file(zpath, cos_key, meta_dir=bdir, meta_name=zname)
            except Exception:
                logger.exception("同步打包 zip 至 COS 失败，回退 Nginx/本地发送")
                cos_key = None
        if cos_key:
            url = cos_store.presign_url(
                "GET",
                cos_key,
                {"response-content-type": "application/zip", "response-content-disposition": _content_disposition(dl_name)},
                expires=7200,
                custom_host=cos_store.browser_download_host(),
            )
            return RedirectResponse(url, status_code=302)

    if config.NGINX_ACCEL_PREFIX:
        prefix = config.NGINX_ACCEL_PREFIX.rstrip("/")
        return Response(
            status_code=200,
            media_type="application/zip",
            headers={
                "X-Accel-Redirect": f"{prefix}/batches/{bid}/{zname}",
                "Content-Disposition": _content_disposition(dl_name),
                "Accept-Ranges": "bytes",
            },
        )
    return FileResponse(zpath, filename=dl_name, media_type="application/zip")


@app.get("/api/batches/{bid}/export-urls")
def batch_export_urls(bid: str, vid: str = "") -> dict:
    """返回批次（或指定单条）已导出成片的直连下载信息，供手机端并发拉取后一键存入系统相册。"""
    b = need_batch(bid)
    items: list[dict] = []
    used: set[str] = set()
    dl_host = cos_store.browser_download_host() if cos_store.enabled() else None

    for v in store.list_videos(bid):
        name = Path(v["filename"]).stem + ".mp4"
        while name in used:
            name = Path(name).stem + "_" + v["id"][:4] + ".mp4"
        used.add(name)
        if vid and v["id"] != vid:
            continue

        vdir = store.video_dir(v)
        p = vdir / "output.mp4"
        cos_key = cos_store.has_file(vdir, "output.mp4")

        if cos_store.enabled() and not cos_key and p.exists():
            try:
                cos_key = f"batches/{bid}/{v['id']}/output.mp4"
                cos_store.put_file(p, cos_key, meta_dir=vdir, meta_name="output.mp4")
            except Exception:
                logger.exception("生成存相册链接时同步 COS 失败 vid=%s", v["id"])
                cos_key = None

        if not p.exists() and not cos_key:
            continue

        if cos_key:
            meta = cos_store.read_meta(vdir).get("output.mp4") or {}
            size = p.stat().st_size if p.exists() else int(meta.get("size") or 0)
            url = cos_store.presign_url(
                "GET",
                cos_key,
                {"response-content-type": "video/mp4"},
                expires=7200,
                custom_host=dl_host,
            )
        else:
            size = p.stat().st_size
            url = f"/api/videos/{v['id']}/output"

        items.append({"id": v["id"], "filename": name, "url": url, "size": size})

    if not items:
        raise HTTPException(404, "还没有导出好的成片")
    return {"batch_name": b["name"], "items": items}


# ---------- 视频 ----------
class CosInitIn(BaseModel):
    filename: str
    size: int


class PartItem(BaseModel):
    part_number: int
    etag: str


class CosCompleteIn(BaseModel):
    vid: str
    filename: str
    key: str
    size: int
    upload_id: str | None = None
    parts: list[PartItem] = []


class CosAbortIn(BaseModel):
    vid: str
    key: str
    upload_id: str


def _bg_pull_source(vid: str, bid: str, key: str, dst: Path) -> None:
    try:
        # 拉取前后两次校验批次/视频仍存在，防止用户删除后后台线程又把文件写回本地磁盘
        if store.get_video(vid) is None or store.get_batch(bid) is None:
            return
        cos_store.pull_to_local(key, dst)
        if store.get_batch(bid) is None:
            shutil.rmtree(store.batch_dir(bid), ignore_errors=True)
        elif store.get_video(vid) is None:
            shutil.rmtree(dst.parent, ignore_errors=True)
    except Exception:
        logger.exception("后台预拉取 COS 原片失败 key=%s", key)


@app.post("/api/batches/{bid}/videos/cos-init")
def cos_upload_init(bid: str, body: CosInitIn) -> dict:
    """初始化视频直传：优先下发腾讯云 COS 分片/直传签名 URL，未配 COS 则回退本地模式。"""
    need_batch(bid)
    guard_idle(bid)
    filename = Path(body.filename or "video.mov").name
    ext = Path(filename).suffix.lower()
    if ext not in VIDEO_EXTS:
        raise HTTPException(400, f"不支持的文件类型：{filename}（支持 mov / mp4）")
    if not cos_store.enabled():
        return {"mode": "local"}

    vid = uuid.uuid4().hex[:10]
    key = f"batches/{bid}/{vid}/source{ext}"
    size = max(0, int(body.size))
    hosts = cos_store.browser_upload_hosts()
    offset = int(vid[:4], 16)

    if size <= 4 * 1024 * 1024:
        return {
            "mode": "cos_put",
            "vid": vid,
            "key": key,
            "put_url": cos_store.presign_url("PUT", key, expires=3600, custom_host=hosts[offset % len(hosts)]),
        }

    # 分片大小不少于 4MB（同时保证总分片数 <= 500），并均匀打散到多域名突破浏览器单域名 6 连接限制
    part_size = max(4 * 1024 * 1024, ((size + 499) // 500 + 1048575) & ~1048575)
    num_parts = (size + part_size - 1) // part_size
    upload_id = cos_store.init_multipart(key)
    part_urls = [
        cos_store.presign_url(
            "PUT",
            key,
            {"partNumber": str(i + 1), "uploadId": upload_id},
            expires=7200,
            custom_host=hosts[(offset + i) % len(hosts)],
        )
        for i in range(num_parts)
    ]
    return {
        "mode": "cos_multipart",
        "vid": vid,
        "key": key,
        "upload_id": upload_id,
        "part_size": part_size,
        "part_urls": part_urls,
    }


@app.post("/api/batches/{bid}/videos/cos-complete")
def cos_upload_complete(bid: str, body: CosCompleteIn) -> dict:
    """确认 COS 直传完成并入库，同时异步预拉回服务器本地。"""
    need_batch(bid)
    guard_idle(bid)
    if not re.fullmatch(r"[0-9a-f]{10}", body.vid):
        raise HTTPException(400, "非法的视频标识")
    filename = Path(body.filename or "video.mov").name
    ext = Path(filename).suffix.lower()
    if ext not in VIDEO_EXTS:
        raise HTTPException(400, f"不支持的文件类型：{filename}（支持 mov / mp4）")
    expected_key = f"batches/{bid}/{body.vid}/source{ext}"
    if body.key != expected_key:
        raise HTTPException(400, "非法的对象路径")

    if body.upload_id:
        cos_store.complete_multipart(body.key, body.upload_id, [p.model_dump() for p in body.parts])

    v = store.add_video(bid, filename, vid=body.vid)
    vdir = store.video_dir(v)
    cos_store.record_meta(vdir, f"source{ext}", body.key, body.size)
    pipeline.io_pool.submit(_bg_pull_source, v["id"], bid, body.key, store.source_path(v))
    return video_view(store.get_video(v["id"]))


@app.post("/api/batches/{bid}/videos/cos-abort")
def cos_upload_abort(bid: str, body: CosAbortIn) -> dict:
    """取消失败的 COS 分片上传，清理残留碎片。"""
    need_batch(bid)
    if not re.fullmatch(r"[0-9a-f]{10}", body.vid) or not body.key.startswith(f"batches/{bid}/{body.vid}/"):
        raise HTTPException(400, "非法的对象路径")
    cos_store.abort_multipart(body.key, body.upload_id)
    return {"ok": True}
@app.post("/api/batches/{bid}/videos")
async def upload_video(bid: str, file: UploadFile) -> dict:
    need_batch(bid)
    guard_idle(bid)
    filename = Path(file.filename or "video.mov").name
    if Path(filename).suffix.lower() not in VIDEO_EXTS:
        raise HTTPException(400, f"不支持的文件类型：{filename}（支持 mov / mp4）")
    v = store.add_video(bid, filename)
    dst = store.source_path(v)
    try:
        with dst.open("wb") as f:
            while chunk := await file.read(4 * 1024 * 1024):
                f.write(chunk)
    except Exception:
        store.delete_video(v["id"])
        raise
    return video_view(store.get_video(v["id"]))


@app.delete("/api/videos/{vid}")
def delete_video(vid: str) -> dict:
    v = need_video(vid)
    guard_idle(v["batch_id"])
    store.delete_video(vid)
    return {"ok": True}


@app.get("/api/videos/{vid}")
def get_video(vid: str) -> dict:
    """确认页用：片段列表、每个片段的决定、剪辑表、停顿处理与逐刀明细"""
    v = need_video(vid)
    d = store.video_dir(v)
    try:
        units = pipeline.load_units(v)
        decisions = pipeline.load_decisions(v)
    except pipeline.PipelineError as e:
        raise HTTPException(409, str(e))
    info = store.read_json(d / "info.json", {})
    cut = store.read_json(d / "cutlist.json", {"spans": [], "pauses": []})
    spans = cut.get("spans", [])
    pauses = cut.get("pauses", [])
    head_trim = round(spans[0]["start"], 2) if spans else 0.0
    tail_trim = round(max(0.0, info.get("duration", 0.0) - spans[-1]["end"]), 2) if spans else 0.0
    return {
        "video": video_view(v),
        "info": info,
        "units": [{"id": u.id, "start": u.start, "end": u.end, "text": u.text, "is_main": u.is_main, "gap_before": u.gap_before} for u in units],
        "decisions": decisions,
        "spans": spans,
        "pauses": pauses,
        "blades": _build_blades(units, decisions, spans, pauses),
        "head_trim": head_trim,
        "tail_trim": tail_trim,
    }


class EditIn(BaseModel):
    keep: dict[int, bool]


@app.put("/api/videos/{vid}/decisions")
def edit_decisions(vid: str, body: EditIn) -> dict:
    v = need_video(vid)
    guard_idle(v["batch_id"])
    try:
        pipeline.apply_edit(vid, body.keep)
    except pipeline.PipelineError as e:
        raise HTTPException(409, str(e))
    return get_video(vid)


@app.post("/api/videos/{vid}/render")
def rerender(vid: str) -> dict:
    v = need_video(vid)
    if not store.source_path(v).exists() and not cos_store.has_file(store.video_dir(v), store.source_path(v).name):
        raise HTTPException(409, "原片已被清理，无法重新导出")
    try:
        pipeline.start_render(vid)
    except pipeline.PipelineError as e:
        raise HTTPException(409, str(e))
    return video_view(store.get_video(vid))


def _file(v: dict, name: str, download_name: str | None = None):
    d = store.video_dir(v)
    p = d / name
    cos_key = cos_store.has_file(d, name)
    if cos_key:
        params = {"response-content-type": "video/mp4"}
        if download_name:
            params["response-content-disposition"] = _content_disposition(download_name)
        return RedirectResponse(
            cos_store.presign_url("GET", cos_key, params, expires=7200, custom_host=cos_store.browser_download_host()),
            status_code=302,
        )
    if not p.exists():
        raise HTTPException(404, "文件还没有生成")
    if config.NGINX_ACCEL_PREFIX:
        prefix = config.NGINX_ACCEL_PREFIX.rstrip("/")
        headers = {
            "X-Accel-Redirect": f"{prefix}/batches/{v['batch_id']}/{v['id']}/{name}",
            "Accept-Ranges": "bytes",
        }
        if download_name:
            headers["Content-Disposition"] = _content_disposition(download_name)
        return Response(status_code=200, media_type="video/mp4", headers=headers)
    return FileResponse(p, media_type="video/mp4", filename=download_name)


@app.get("/api/videos/{vid}/preview")
def video_preview(vid: str):
    return _file(need_video(vid), "preview.mp4")


@app.get("/api/videos/{vid}/output")
def video_output(vid: str, download: int = 0):
    v = need_video(vid)
    return _file(v, "output.mp4", Path(v["filename"]).stem + ".mp4" if download else None)


# ---------- 网页 ----------
if FRONTEND_DIST.exists():
    app.mount("/", StaticFiles(directory=FRONTEND_DIST, html=True), name="web")
