"""批次处理流程：先整批分析，再逐条剪辑。

  ① 每条视频：读取信息 → 提取音频 → 语音转文字（同时在后台生成网页预览小样）
  ② 整批：确定稿子（用户提供的，或综合所有学生的转写还原）
  ③ 每条视频：AI 判断每个片段保留还是剪掉
  ④ 整批：统计稿子每个位置的正常停顿（节奏基准）→ 每条视频生成剪辑表
  ⑤ 每条视频：导出成片

每一步的结果都落盘；重新开始时已有结果的步骤会跳过（转写不会重复花钱）。
"""
from __future__ import annotations

import logging
import re
import subprocess
import threading
import traceback
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Callable

import soundfile as sf

from . import store
from .core import decide as decide_mod
from .core import reference as ref_mod
from .core import render, rhythm, script_align, script_infer
from .core.cutlist import Energy, default_edge_trims, plan_cuts
from .core.units import Unit, build_units
from .providers import cos_store, volc_asr

logger = logging.getLogger("koubo.pipeline")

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


def load_decision_doc(v: dict) -> dict:
    """读取完整决策文档（含片段去留、已撤销停顿、首尾保留标记），兼容旧版格式。"""
    d = store.read_json(store.video_dir(v) / "decision.json")
    if d is None:
        raise PipelineError("还没有剪辑决策")
    return {
        "decisions": d.get("decisions", []),
        "keep_pauses": [[int(p[0]), int(p[1])] for p in d.get("keep_pauses", []) if isinstance(p, (list, tuple)) and len(p) == 2],
        "keep_head": bool(d.get("keep_head", False)),
        "keep_tail": bool(d.get("keep_tail", False)),
    }


def load_decisions(v: dict) -> list[dict]:
    return load_decision_doc(v)["decisions"]


def load_script(bid: str) -> dict:
    return store.read_json(store.batch_dir(bid) / "script.json", {"sentences": [], "source": ""})


def load_norms(bid: str) -> dict[int, float]:
    return {int(k): v for k, v in store.read_json(store.batch_dir(bid) / "norms.json", {}).items()}


def load_pos_margins(bid: str) -> dict[int, float]:
    return {int(k): float(v) for k, v in store.read_json(store.batch_dir(bid) / "margins.json", {}).items()}


def load_reference_meta(bid: str) -> dict | None:
    return store.read_json(store.ref_dir(bid) / "meta.json")


def load_reference_profile(bid: str) -> dict | None:
    return store.read_json(store.ref_dir(bid) / "profile.json")


def reference_source_path(bid: str, meta: dict | None = None) -> Path | None:
    meta = meta or load_reference_meta(bid)
    if not meta or not meta.get("ext"):
        return None
    return store.ref_dir(bid) / f"source{meta['ext']}"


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
            _ffmpeg(["-threads", "2", "-i", store.source_path(v), "-map", "0:v:0", "-map", f"0:{info['audio_index']}",
                     "-vf", ",".join(chain), "-c:v", "libx264", "-preset", "superfast", "-crf", "28",
                     "-threads", "2", "-g", info["fps"], "-c:a", "aac", "-b:a", "96k", "-ac", "2", "-movflags", "+faststart", tmp])
            tmp.replace(d / "preview.mp4")
        if cos_store.enabled():
            try:
                cos_store.put_file(
                    d / "preview.mp4",
                    cos_store.version_key(f"batches/{v['batch_id']}/{v['id']}/preview.mp4"),
                    meta_dir=d,
                    meta_name="preview.mp4",
                )
            except Exception:
                traceback.print_exc()
        store.touch_batch(v["batch_id"])
    except Exception:  # 预览失败不影响剪辑
        traceback.print_exc()


def _prepare_reference(bid: str) -> tuple[list[Unit], dict] | None:
    """准备标准示范音视频：从 COS 拉取（若仅在云端）、提取 16kHz 音频并调用豆包转写。"""
    rdir = store.ref_dir(bid)
    meta = load_reference_meta(bid)
    if not meta:
        return None
    src = reference_source_path(bid, meta)
    if src is None:
        return None
    try:
        if not src.exists():
            cos_key = cos_store.has_file(rdir, src.name)
            if cos_key:
                meta["status"] = "working"
                meta["stage"] = "拉取示范文件"
                store.write_json(rdir / "meta.json", meta)
                cos_store.pull_to_local(cos_key, src)
        if not src.exists():
            raise PipelineError("标准示范文件不存在（可能已被清理）")

        if not meta.get("duration") or meta.get("audio_index") is None:
            pinfo = ref_mod.probe_audio(src)
            meta.update(pinfo)
            store.write_json(rdir / "meta.json", meta)

        wav_path = rdir / "audio.wav"
        if not wav_path.exists():
            meta["status"] = "working"
            meta["stage"] = "提取示范音频"
            store.write_json(rdir / "meta.json", meta)
            with ffmpeg_sem:
                tmp = rdir / "audio.tmp.wav"
                _ffmpeg(["-i", src, "-map", f"0:{meta['audio_index']}", "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", tmp])
                tmp.replace(wav_path)

        asr_path = rdir / "asr.json"
        raw_asr = store.read_json(asr_path)
        if raw_asr is None:
            meta["status"] = "working"
            meta["stage"] = "转写标准示范"
            store.write_json(rdir / "meta.json", meta)
            raw_asr = volc_asr.transcribe_raw(wav_path)
            store.write_json(asr_path, raw_asr)

        ref_units = ref_mod.extract_ref_units(raw_asr)
        meta["status"] = "done"
        meta["stage"] = "已分析"
        meta["error"] = ""
        store.write_json(rdir / "meta.json", meta)
        return ref_units, meta
    except Exception as e:
        meta["status"] = "error"
        meta["stage"] = "分析失败"
        meta["error"] = str(e)[:300]
        store.write_json(rdir / "meta.json", meta)
        raise PipelineError(f"标准示范分析失败：{e}") from e


def _transcribe(v: dict) -> None:
    d = store.video_dir(v)
    if (d / "asr.json").exists():
        return
    store.update_video(v["id"], stage="语音转文字")
    store.write_json(d / "asr.json", volc_asr.transcribe_raw(d / "audio.wav"))


def _decide(
    v: dict,
    sentences: list[str],
    force: bool,
    sentence_notes: dict[int, str] | None = None,
) -> None:
    d = store.video_dir(v)
    if (d / "decision.json").exists() and not force:
        store.update_video(v["id"], stage="等待算刀")
        return
    store.update_video(v["id"], stage="AI 判断剪辑点")
    decisions, _usage = decide_mod.decide(load_units(v), sentences, sentence_notes=sentence_notes)
    store.write_json(
        d / "decision.json",
        {"decisions": decisions, "keep_pauses": [], "keep_head": False, "keep_tail": False},
    )
    # 每条并发 AI 决策完成时立即更新阶段，实时推进总进度百分比
    store.update_video(v["id"], stage="等待算刀")


def plan_video(
    v: dict,
    norms: dict[int, float],
    script_clean: str,
    pos_margins: dict[int, float] | None = None,
) -> None:
    """根据「保留哪些片段、已撤销刀口及整批/示范节奏基准」，生成这条视频的剪辑表"""
    d = store.video_dir(v)
    if not (d / "audio.wav").exists():
        raise PipelineError("音频缓存已被清理，无法重新算刀")
    units = load_units(v)
    doc = load_decision_doc(v)
    keep = [x["keep"] for x in doc["decisions"]]
    keep_pauses = {(int(a), int(b)) for a, b in doc["keep_pauses"]}
    keep_head = doc["keep_head"]
    keep_tail = doc["keep_tail"]

    gaps = rhythm.video_gaps(units, keep, script_clean)
    x, _ = sf.read(str(d / "audio.wav"), dtype="float32")
    info = store.read_json(d / "info.json")
    if pos_margins is None:
        pos_margins = load_pos_margins(v["batch_id"])
    targets, margins = rhythm.unit_targets(gaps, norms, pos_margins)
    energy = Energy.from_audio(x)
    ref_profile = load_reference_profile(v["batch_id"])
    head_lead = (
        float(ref_profile["head_lead"])
        if ref_profile and ref_profile.get("head_lead") is not None
        else None
    )
    tail_lead = (
        float(ref_profile["tail_lead"])
        if ref_profile and ref_profile.get("tail_lead") is not None
        else None
    )
    spans, pauses = plan_cuts(
        units,
        keep,
        energy,
        info["duration"],
        pause_norms=targets,
        pause_margins=margins,
        keep_pauses=keep_pauses,
        keep_head=keep_head,
        keep_tail=keep_tail,
        head_lead=head_lead,
        tail_lead=tail_lead,
    )
    head_def, tail_def = default_edge_trims(
        units, keep, energy, info["duration"], head_lead=head_lead, tail_lead=tail_lead,
    )
    store.write_json(
        d / "cutlist.json",
        {"spans": spans, "pauses": pauses, "head_default": head_def, "tail_default": tail_def},
    )
    # 成片是否过期：拿现在的剪辑表和导出成片时用的那份比（改了又改回来就不算过期）
    has_out = (d / "output.mp4").exists() or bool(cos_store.has_file(d, "output.mp4"))
    stale = int(has_out and store.read_json(d / "rendered.json") != spans)
    store.update_video(
        v["id"],
        stale=stale,
        cuts=max(0, len(spans) - 1),
        out_duration=round(sum(s["end"] - s["start"] for s in spans), 2),
    )


def _sync_output(v: dict, d: Path) -> None:
    if not cos_store.enabled():
        return
    store.update_video(v["id"], stage="同步云端成片")
    key = cos_store.version_key(f"batches/{v['batch_id']}/{v['id']}/output.mp4")
    try:
        cos_store.put_file(d / "output.mp4", key, meta_dir=d)
        if cos_store.has_file(d, "output.mp4") != key:
            raise cos_store.CosError("未写入成片索引")
    except Exception as exc:
        cos_store.remove_meta(d, ["output.mp4"])
        raise PipelineError("成片同步至 COS 失败，请重试导出") from exc


def render_video(v: dict, force: bool = False) -> None:
    d = store.video_dir(v)
    v = store.get_video(v["id"])
    if (d / "output.mp4").exists() and not v["stale"] and not force:
        if not cos_store.remaining(d, "output.mp4"):
            raise PipelineError("成片已过期，请重新导出")
        if not cos_store.has_file(d, "output.mp4"):
            _sync_output(v, d)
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
        _sync_output(v, d)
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
        if force:
            # 强制重判时将视频状态归位到准备中，确保总剪辑进度从头平滑递增
            for v in videos:
                store.update_video(v["id"], status="working", stage="准备处理", progress=0, message="")
        previews: list[Future] = []
        has_ref = load_reference_meta(bid) is not None
        ref_future: Future | None = io_pool.submit(_prepare_reference, bid) if has_ref else None

        def phase_a(v: dict) -> None:
            _prepare(v)
            previews.append(io_pool.submit(_preview, v))
            _transcribe(v)
            store.update_video(v["id"], stage="等待整批分析")

        ok = _each(videos, phase_a)
        if not ok:
            raise PipelineError("所有视频都处理失败了，请看每条视频的错误信息")

        ref_res: tuple[list[Unit], dict] | None = ref_future.result() if ref_future is not None else None

        store.update_batch(bid, message="整批分析：整理稿子" + ("（结合示范）" if ref_res else ""))
        batch = store.get_batch(bid)
        script_file = store.batch_dir(bid) / "script.json"
        provided = batch["script_text"].strip()
        prev = store.read_json(script_file)
        if provided:
            script = {"sentences": split_script(provided), "source": "provided"}
        elif ref_res is not None:
            ref_units, ref_meta = ref_res
            ref_ts = ref_meta.get("uploaded_at")
            if prev and prev.get("source") == "reference" and prev.get("ref_ts") == ref_ts and not force:
                script = prev
            else:
                sentences, _ = ref_mod.infer_script_from_reference(ref_units, [load_units(v) for v in ok])
                script = {"sentences": sentences, "source": "reference", "ref_ts": ref_ts, "n_videos": len(ok)}
        elif prev and prev.get("source") == "inferred" and prev.get("n_videos") == len(ok) and not force:
            script = prev
        else:
            sentences, _ = script_infer.infer_script([load_units(v) for v in ok])
            script = {"sentences": sentences, "source": "inferred", "n_videos": len(ok)}
        if not script["sentences"]:
            raise PipelineError("没有得到稿子内容")
        script_changed = prev is None or prev.get("sentences") != script["sentences"]
        store.write_json(script_file, script)

        ref_profile: dict | None = None
        sentence_notes: dict[int, str] | None = None
        if ref_res is not None:
            ref_units, ref_meta = ref_res
            rdir = store.ref_dir(bid)
            prof_path = rdir / "profile.json"
            prev_prof = store.read_json(prof_path)
            if (
                prev_prof
                and "head_lead" in prev_prof
                and not script_changed
                and not force
                and prev_prof.get("ref_ts") == ref_meta.get("uploaded_at")
            ):
                ref_profile = prev_prof
            else:
                ref_audio, _ = sf.read(str(rdir / "audio.wav"), dtype="float32")
                ref_profile = ref_mod.analyze_reference_profile(ref_units, ref_audio, script["sentences"])
                ref_profile["ref_ts"] = ref_meta.get("uploaded_at")
                store.write_json(prof_path, ref_profile)
            ref_meta["anchors_count"] = len(ref_profile.get("sound_anchors") or [])
            store.write_json(rdir / "meta.json", ref_meta)
            sentence_notes = {int(k): v for k, v in (ref_profile.get("sentence_notes") or {}).items()}
            store.touch_batch(bid)

        store.update_batch(bid, message="AI 逐条判断剪辑点")
        ok = _each(ok, lambda v: _decide(v, script["sentences"], force or script_changed, sentence_notes))

        store.update_batch(bid, message="整批分析：统计节奏、生成剪辑表")
        script_clean = script_align.clean("".join(script["sentences"]))
        all_gaps = [rhythm.video_gaps(load_units(v), [x["keep"] for x in load_decisions(v)], script_clean) for v in ok]
        student_norms = rhythm.batch_norms(all_gaps)
        norms, pos_margins = ref_mod.merge_norms_with_reference(student_norms, ref_profile)
        store.write_json(store.batch_dir(bid) / "norms.json", {str(k): v for k, v in norms.items()})
        store.write_json(store.batch_dir(bid) / "margins.json", {str(k): v for k, v in pos_margins.items()})
        ok = _each(ok, lambda v: plan_video(v, norms, script_clean, pos_margins=pos_margins), parallel=False)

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


def compute_batch_progress(batch: dict, videos: list[dict], *, running: bool, has_script: bool) -> int:
    """按五阶段加权估算整批总剪辑进度（0~100 整数），用于前端实时百分比展示。"""
    if not videos:
        return 0
    if not running and batch.get("status") == "done":
        return 100

    total = 0.0
    for v in videos:
        status = v.get("status", "")
        stage = v.get("stage", "")
        if status == "error":
            total += 1.0
            continue
        if status == "done" and (not running or stage == "完成"):
            total += 1.0
            continue
        if stage == "完成":
            total += 1.0
        elif stage == "同步云端成片":
            total += 0.97
        elif stage == "导出成片":
            vp = max(0.0, min(1.0, float(v.get("progress") or 0.0)))
            total += 0.70 + 0.26 * vp
        elif stage == "排队导出":
            total += 0.70
        elif stage == "等待算刀":
            total += 0.65
        elif stage == "AI 判断剪辑点":
            total += 0.36
        elif stage == "等待整批分析":
            total += 0.30 if has_script else 0.22
        elif stage == "语音转文字":
            total += 0.15
        elif stage == "提取音频":
            total += 0.10
        elif stage == "读取视频":
            total += 0.06
        elif stage == "拉取云端原片":
            total += 0.04
        elif stage == "准备处理":
            total += 0.02

    pct = int(round((total / len(videos)) * 100))
    if running:
        return max(1, min(99, pct))
    return max(0, min(100, pct))


def can_edit_video(v: dict) -> tuple[bool, str]:
    """判断单条视频当前是否可进行交互微调/撤销操作（同批其他条导出时不阻塞已分析完的视频）。"""
    vid = v["id"]
    with _lock:
        if vid in _rendering:
            return False, "这条视频正在导出中，请稍候"
        batch_busy = v["batch_id"] in _running
    if v["status"] == "working":
        return False, "这条视频正在处理或排队导出中，请稍候"
    d = store.video_dir(v)
    if batch_busy and not (d / "cutlist.json").exists():
        return False, "整批分析尚未完成，请等待分析结束"
    if not (d / "decision.json").exists():
        return False, "还没有生成剪辑决策"
    return True, ""


def apply_edit(
    vid: str,
    keep: dict[int, bool] | None = None,
    *,
    patch_pauses: dict[str, bool] | None = None,
    keep_head: bool | None = None,
    keep_tail: bool | None = None,
    reset_all: bool = False,
) -> None:
    """人工修改片段保留状态，或按刀撤销/恢复停顿收紧及片头片尾修剪，并立刻重算剪辑表（不重新导出）"""
    v = store.get_video(vid)
    if v is None:
        raise PipelineError("视频不存在")
    doc = load_decision_doc(v)
    decisions = doc["decisions"]

    if reset_all:
        for d in decisions:
            if "ai_keep" in d:
                d["keep"] = d["ai_keep"]
            d["edited"] = False
        doc["keep_pauses"] = []
        doc["keep_head"] = False
        doc["keep_tail"] = False
    else:
        if keep:
            for d in decisions:
                if d["id"] in keep and d["keep"] != keep[d["id"]]:
                    d.setdefault("ai_keep", d["keep"])  # 记住 AI 原本的判断；改回原样就不算「已手动修改」
                    d["keep"] = keep[d["id"]]
                    d["edited"] = d["keep"] != d["ai_keep"]
        if patch_pauses:
            pause_set = {f"{int(a)}:{int(b)}" for a, b in doc["keep_pauses"]}
            for raw_k, revert in patch_pauses.items():
                parts = str(raw_k).split(":")
                if len(parts) != 2:
                    continue
                try:
                    pair_key = f"{int(parts[0])}:{int(parts[1])}"
                except ValueError:
                    continue
                if revert:
                    pause_set.add(pair_key)
                else:
                    pause_set.discard(pair_key)
            doc["keep_pauses"] = sorted(
                ([int(x) for x in k.split(":")] for k in pause_set),
                key=lambda x: (x[0], x[1]),
            )
        if keep_head is not None:
            doc["keep_head"] = bool(keep_head)
        if keep_tail is not None:
            doc["keep_tail"] = bool(keep_tail)

    store.write_json(store.video_dir(v) / "decision.json", doc)
    script = load_script(v["batch_id"])
    plan_video(
        v,
        load_norms(v["batch_id"]),
        script_align.clean("".join(script["sentences"])),
    )


def start_render(vid: str) -> None:
    v = store.get_video(vid)
    if v is None:
        raise PipelineError("视频不存在")
    with _lock:
        if vid in _rendering:
            raise PipelineError("这条视频正在导出中")
        if v["batch_id"] in _running and (v["status"] == "working" or not (store.video_dir(v) / "cutlist.json").exists()):
            raise PipelineError("这条视频或整批分析正在处理中")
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
