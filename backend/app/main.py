"""网页后端：批次/视频的增删查、上传、启动处理、进度推送（SSE）、人工调整、下载。"""
from __future__ import annotations

import asyncio
import json
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.background import BackgroundTask

from . import config, pipeline, store
from .core import overview as overview_mod

FRONTEND_DIST = config.ROOT / "frontend" / "dist"
VIDEO_EXTS = {".mov", ".mp4", ".m4v"}


@asynccontextmanager
async def lifespan(_: FastAPI):
    store.db()
    pipeline.recover()
    yield


app = FastAPI(title="智能口播剪辑", lifespan=lifespan)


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


def video_view(v: dict) -> dict:
    d = store.video_dir(v)
    return {
        **{k: v[k] for k in ("id", "batch_id", "filename", "idx", "status", "stage", "progress", "message",
                             "raw_duration", "out_duration", "cuts", "stale")},
        "has_source": store.source_path(v).exists(),
        "has_preview": (d / "preview.mp4").exists(),
        "has_output": (d / "output.mp4").exists(),
        "has_cutlist": (d / "cutlist.json").exists(),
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


@app.get("/api/batches/{bid}/download")
def download_batch(bid: str) -> FileResponse:
    b = need_batch(bid)
    outs = [(v, store.video_dir(v) / "output.mp4") for v in store.list_videos(bid)]
    outs = [(v, p) for v, p in outs if p.exists()]
    if not outs:
        raise HTTPException(404, "还没有导出好的成片")
    zpath = store.batch_dir(bid) / "outputs.zip"
    used: set[str] = set()
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_STORED) as z:
        for v, p in outs:
            name = Path(v["filename"]).stem + ".mp4"
            while name in used:
                name = Path(name).stem + "_" + v["id"][:4] + ".mp4"
            used.add(name)
            z.write(p, name)
    return FileResponse(zpath, filename=f"{b['name']}.zip", media_type="application/zip",
                        background=BackgroundTask(zpath.unlink, missing_ok=True))


# ---------- 视频 ----------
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
    """确认页用：片段列表、每个片段的决定、剪辑表、停顿处理"""
    v = need_video(vid)
    d = store.video_dir(v)
    try:
        units = pipeline.load_units(v)
        decisions = pipeline.load_decisions(v)
    except pipeline.PipelineError as e:
        raise HTTPException(409, str(e))
    cut = store.read_json(d / "cutlist.json", {"spans": [], "pauses": []})
    return {
        "video": video_view(v),
        "info": store.read_json(d / "info.json", {}),
        "units": [{"id": u.id, "start": u.start, "end": u.end, "text": u.text, "is_main": u.is_main} for u in units],
        "decisions": decisions,
        "spans": cut["spans"],
        "pauses": cut["pauses"],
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
    if not store.source_path(v).exists():
        raise HTTPException(409, "原片已被清理，无法重新导出")
    try:
        pipeline.start_render(vid)
    except pipeline.PipelineError as e:
        raise HTTPException(409, str(e))
    return video_view(store.get_video(vid))


def _file(v: dict, name: str, download_name: str | None = None) -> FileResponse:
    p = store.video_dir(v) / name
    if not p.exists():
        raise HTTPException(404, "文件还没有生成")
    return FileResponse(p, media_type="video/mp4", filename=download_name)


@app.get("/api/videos/{vid}/preview")
def video_preview(vid: str) -> FileResponse:
    return _file(need_video(vid), "preview.mp4")


@app.get("/api/videos/{vid}/output")
def video_output(vid: str, download: int = 0) -> FileResponse:
    v = need_video(vid)
    return _file(v, "output.mp4", Path(v["filename"]).stem + ".mp4" if download else None)


# ---------- 网页 ----------
if FRONTEND_DIST.exists():
    app.mount("/", StaticFiles(directory=FRONTEND_DIST, html=True), name="web")
