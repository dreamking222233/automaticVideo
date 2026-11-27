"""批次处理流程：先整批分析，再逐条剪辑。

  ① 每条视频：读取信息 → 提取音频 → 语音转文字（同时在后台生成网页预览小样）
  ② 整批：确定稿子（用户提供的，或综合所有学生的转写还原）
  ③ 每条视频：AI 判断每个片段保留还是剪掉
  ④ 整批：统计稿子每个位置的正常停顿（节奏基准）→ 每条视频生成剪辑表
  ⑤ 每条视频：导出成片

每一步的结果都落盘；重新开始时已有结果的步骤会跳过（转写不会重复花钱）。
"""
from __future__ import annotations

import re
import subprocess
import threading
import traceback
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Callable

import soundfile as sf

from . import store
from .core import decide as decide_mod
from .core import render, rhythm, script_align, script_infer
from .core.cutlist import Energy, plan_cuts
from .core.units import Unit, build_units
from .providers import cos_store, volc_asr

io_pool = ThreadPoolExecutor(8, thread_name_prefix="koubo-io")
ffmpeg_sem = threading.Semaphore(2)  # 同时最多 2 个轻量 ffmpeg 任务
render_sem = threading.Semaphore(1)  # 导出成片很吃 CPU，一次一个
_running: set[str] = set()
_rendering: set[str] = set()
_lock = threading.Lock()


class PipelineError(RuntimeError):
    pass


# ---------- 读取落盘的中间结果 ----------
def split_script(text: str) -> list[str]:
    parts = re.split(r"(?<=[。！？!?])|\n+", text)
    return [p.strip() for p in parts if p and p.strip()]


def load_units(v: dict) -> list[Unit]:
    raw = store.read_json(store.video_dir(v) / "asr.json")
    if raw is None:
        raise PipelineError("还没有转写结果")
    return build_units(volc_asr.normalize(raw))


def load_decisions(v: dict) -> list[dict]:
    d = store.read_json(store.video_dir(v) / "decision.json")
    if d is None:
        raise PipelineError("还没有剪辑决策")
    return d["decisions"]


def load_script(bid: str) -> dict:
    return store.read_json(store.batch_dir(bid) / "script.json", {"sentences": [], "source": ""})


def load_norms(bid: str) -> dict[int, float]:
    return {int(k): v for k, v in store.read_json(store.batch_dir(bid) / "norms.json", {}).items()}


def _ffmpeg(args: list) -> None:
    r = subprocess.run(["ffmpeg", "-v", "error", "-y", *map(str, args)], capture_output=True, text=True)
    if r.returncode != 0:
        raise PipelineError(f"ffmpeg 失败：{r.stderr[-300:]}")


# ---------- 各个步骤 ----------
def _prepare(v: dict) -> None:
    d, src = store.video_dir(v), store.source_path(v)
    if not src.exists():
        cos_key = cos_store.has_file(d, src.name)
        if cos_key:
            store.update_video(v["id"], status="working", stage="拉取云端原片", progress=0, message="")
            cos_store.pull_to_local(cos_key, src)
    if not src.exists():
        raise PipelineError("原片文件不存在（可能已被清理）")
    store.update_video(v["id"], status="working", stage="读取视频", progress=0, message="")
    info = store.read_json(d / "info.json")
    if info is None:
        info = render.probe(src)
        store.write_json(d / "info.json", info)
    store.update_video(v["id"], raw_duration=info["duration"])
    if not (d / "audio.wav").exists():
        store.update_video(v["id"], stage="提取音频")
        with ffmpeg_sem:
            tmp = d / "audio.tmp.wav"
            _ffmpeg(["-i", src, "-map", f"0:{info['audio_index']}", "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", tmp])
            tmp.replace(d / "audio.wav")


def _preview(v: dict) -> None:
    """网页预览用的 480p 小样：时间轴和原片完全一致，浏览器都能播"""
    d = store.video_dir(v)
    if (d / "preview.mp4").exists():
        return
    try:
        info = store.read_json(d / "info.json")
        chain = [f"fps={info['fps']}:start_time=0", "scale=-2:480"]
        if info["hdr"]:
            chain.append(render.TONEMAP)
        chain.append("format=yuv420p")
        with ffmpeg_sem:
            tmp = d / "preview.tmp.mp4"
            _ffmpeg(["-i", store.source_path(v), "-map", "0:v:0", "-map", f"0:{info['audio_index']}",
                     "-vf", ",".join(chain), "-c:v", "libx264", "-preset", "veryfast", "-crf", "27",
                     "-g", info["fps"], "-c:a", "aac", "-b:a", "96k", "-ac", "2", "-movflags", "+faststart", tmp])
            tmp.replace(d / "preview.mp4")
        if cos_store.enabled():
            try:
                cos_store.put_file(
                    d / "preview.mp4",
                    f"batches/{v['batch_id']}/{v['id']}/preview.mp4",
                    meta_dir=d,
                    meta_name="preview.mp4",
                )
            except Exception:
                traceback.print_exc()
        store.touch_batch(v["batch_id"])
    except Exception:  # 预览失败不影响剪辑
        traceback.print_exc()


def _transcribe(v: dict) -> None:
    d = store.video_dir(v)
    if (d / "asr.json").exists():
        return
    store.update_video(v["id"], stage="语音转文字")
    store.write_json(d / "asr.json", volc_asr.transcribe_raw(d / "audio.wav"))


def _decide(v: dict, sentences: list[str], force: bool) -> None:
    d = store.video_dir(v)
    if (d / "decision.json").exists() and not force:
        return
    store.update_video(v["id"], stage="AI 判断剪辑点")
    decisions, _usage = decide_mod.decide(load_units(v), sentences)
    store.write_json(d / "decision.json", {"decisions": decisions})


def plan_video(v: dict, norms: dict[int, float], script_clean: str) -> None:
    """根据「保留哪些片段」和整批节奏基准，生成这条视频的剪辑表"""
    d = store.video_dir(v)
    units = load_units(v)
    keep = [x["keep"] for x in load_decisions(v)]
    gaps = rhythm.video_gaps(units, keep, script_clean)
    x, _ = sf.read(str(d / "audio.wav"), dtype="float32")
    info = store.read_json(d / "info.json")
    spans, pauses = plan_cuts(units, keep, Energy.from_audio(x), info["duration"],
                              pause_norms=rhythm.unit_targets(gaps, norms))
    store.write_json(d / "cutlist.json", {"spans": spans, "pauses": pauses})
    # 成片是否过期：拿现在的剪辑表和导出成片时用的那份比（改了又改回来就不算过期）
    stale = int((d / "output.mp4").exists() and store.read_json(d / "rendered.json") != spans)
    store.update_video(v["id"], stale=stale, cuts=max(0, len(spans) - 1),
                       out_duration=round(sum(s["end"] - s["start"] for s in spans), 2))


def render_video(v: dict, force: bool = False) -> None:
    d = store.video_dir(v)
    v = store.get_video(v["id"])
    if (d / "output.mp4").exists() and not v["stale"] and not force:
        store.update_video(v["id"], status="done", stage="完成", progress=1)
        return
    cut = store.read_json(d / "cutlist.json")
    if not cut or not cut["spans"]:
        raise PipelineError("剪辑表是空的：没有保留任何内容")
    store.update_video(v["id"], status="working", stage="排队导出", progress=0)
    last = [0.0]

    def on_progress(p: float) -> None:
        if p - last[0] >= 0.03:
            last[0] = p
            store.update_video(v["id"], progress=round(p, 3))

    src = store.source_path(v)
    if not src.exists():
        cos_key = cos_store.has_file(d, src.name)
        if cos_key:
            store.update_video(v["id"], status="working", stage="拉取云端原片", progress=0)
            cos_store.pull_to_local(cos_key, src)
    with render_sem:
        store.update_video(v["id"], stage="导出成片")
        tmp = d / "output.tmp.mp4"
        res = render.render(src, cut["spans"], tmp, info=store.read_json(d / "info.json"), on_progress=on_progress)
        tmp.replace(d / "output.mp4")
        store.write_json(d / "rendered.json", cut["spans"])
        # 清理旧的批次打包缓存，确保重新导出后下载到最新成片合集
        for old_zip in store.batch_dir(v["batch_id"]).glob("outputs_*.zip"):
            old_zip.unlink(missing_ok=True)
        if cos_store.enabled():
            store.update_video(v["id"], stage="同步云端成片")
            try:
                cos_store.put_file(
                    d / "output.mp4",
                    f"batches/{v['batch_id']}/{v['id']}/output.mp4",
                    meta_dir=d,
                    meta_name="output.mp4",
                )
            except Exception:
                traceback.print_exc()
    store.update_video(v["id"], status="done", stage="完成", progress=1, stale=0, out_duration=round(res["duration"], 2))


# ---------- 编排 ----------
def _each(videos: list[dict], fn: Callable[[dict], None], parallel: bool = True) -> list[dict]:
    """对每条视频执行 fn；某条失败只标记那一条，其余继续。返回成功的那些。"""

    def run(v: dict) -> bool:
        try:
            fn(v)
            return True
        except Exception as e:
            traceback.print_exc()
            store.update_video(v["id"], status="error", stage="失败", message=str(e)[:300])
            return False

    results = list(io_pool.map(run, videos)) if parallel else [run(v) for v in videos]
    return [v for v, ok in zip(videos, results) if ok]


def _run_batch(bid: str, force: bool) -> None:
    try:
        videos = store.list_videos(bid)
        if not videos:
            raise PipelineError("这个批次里还没有视频")
        store.update_batch(bid, status="running", message="准备视频、语音转文字")
        previews: list[Future] = []

        def phase_a(v: dict) -> None:
            _prepare(v)
            previews.append(io_pool.submit(_preview, v))
            _transcribe(v)
            store.update_video(v["id"], stage="等待整批分析")

        ok = _each(videos, phase_a)
        if not ok:
            raise PipelineError("所有视频都处理失败了，请看每条视频的错误信息")

        store.update_batch(bid, message="整批分析：整理稿子")
        batch = store.get_batch(bid)
        script_file = store.batch_dir(bid) / "script.json"
        provided = batch["script_text"].strip()
        prev = store.read_json(script_file)
        if provided:
            script = {"sentences": split_script(provided), "source": "provided"}
        elif prev and prev.get("source") == "inferred" and prev.get("n_videos") == len(ok) and not force:
            script = prev
        else:
            sentences, _ = script_infer.infer_script([load_units(v) for v in ok])
            script = {"sentences": sentences, "source": "inferred", "n_videos": len(ok)}
        if not script["sentences"]:
            raise PipelineError("没有得到稿子内容")
        script_changed = prev is None or prev.get("sentences") != script["sentences"]
        store.write_json(script_file, script)

        store.update_batch(bid, message="AI 逐条判断剪辑点")
        ok = _each(ok, lambda v: _decide(v, script["sentences"], force or script_changed))

        store.update_batch(bid, message="整批分析：统计节奏、生成剪辑表")
        script_clean = script_align.clean("".join(script["sentences"]))
        all_gaps = [rhythm.video_gaps(load_units(v), [x["keep"] for x in load_decisions(v)], script_clean) for v in ok]
        norms = rhythm.batch_norms(all_gaps)
        store.write_json(store.batch_dir(bid) / "norms.json", {str(k): v for k, v in norms.items()})
        ok = _each(ok, lambda v: plan_video(v, norms, script_clean), parallel=False)

        store.update_batch(bid, message="导出成片")
        for v in ok:
            store.update_video(v["id"], stage="排队导出", progress=0)
        ok = _each(ok, render_video, parallel=False)
        for f in previews:
            f.result()
        failed = len(videos) - len(ok)
        store.update_batch(bid, status="done", message=f"完成 {len(ok)} 条" + (f"，{failed} 条失败" if failed else ""))
    except Exception as e:
        traceback.print_exc()
        store.update_batch(bid, status="error", message=str(e)[:300])
    finally:
        with _lock:
            _running.discard(bid)


def start_batch(bid: str, force: bool = False) -> None:
    with _lock:
        if bid in _running:
            raise PipelineError("这个批次正在处理中")
        _running.add(bid)
    store.update_batch(bid, status="running", message="开始处理")
    threading.Thread(target=_run_batch, args=(bid, force), daemon=True, name=f"batch-{bid}").start()


def is_running(bid: str) -> bool:
    return bid in _running


def apply_edit(vid: str, keep: dict[int, bool]) -> None:
    """人工修改某些片段的保留/剪掉，并立刻重算剪辑表（不重新导出）"""
    v = store.get_video(vid)
    decisions = load_decisions(v)
    for d in decisions:
        if d["id"] in keep and d["keep"] != keep[d["id"]]:
            d.setdefault("ai_keep", d["keep"])  # 记住 AI 原本的判断；改回原样就不算「已手动修改」
            d["keep"] = keep[d["id"]]
            d["edited"] = d["keep"] != d["ai_keep"]
    store.write_json(store.video_dir(v) / "decision.json", {"decisions": decisions})
    script = load_script(v["batch_id"])
    plan_video(v, load_norms(v["batch_id"]), script_align.clean("".join(script["sentences"])))


def start_render(vid: str) -> None:
    v = store.get_video(vid)
    with _lock:
        if vid in _rendering or v["batch_id"] in _running:
            raise PipelineError("这条视频正在处理中")
        _rendering.add(vid)

    def run() -> None:
        try:
            render_video(v, force=True)
        except Exception as e:
            traceback.print_exc()
            store.update_video(vid, status="error", stage="失败", message=str(e)[:300])
        finally:
            with _lock:
                _rendering.discard(vid)

    store.update_video(vid, status="working", stage="排队导出", progress=0, message="")
    threading.Thread(target=run, daemon=True, name=f"render-{vid}").start()


def recover() -> None:
    """服务启动时：上次没跑完的批次标记为中断，用户可以点「继续」"""
    for b in store.list_batches():
        if b["status"] == "running":
            store.update_batch(b["id"], status="interrupted", message="服务重启，处理被中断，点「继续处理」即可接着跑")
            for v in store.list_videos(b["id"]):
                if v["status"] == "working":
                    store.update_video(v["id"], status="uploaded", stage="已中断", progress=0)
