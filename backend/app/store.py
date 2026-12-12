"""存储层：SQLite 记录批次/视频的状态，文件都放在 storage/batches/<批次>/<视频>/ 下。

删除一个批次 = 删掉它的目录和数据库记录。
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import threading
import time
import uuid
from pathlib import Path

from . import config
from .providers import cos_store

STORAGE = config.ROOT / "storage"
BATCHES = STORAGE / "batches"
DB_PATH = STORAGE / "koubo.db"

_lock = threading.RLock()
_db: sqlite3.Connection | None = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS tool_tasks (
    id TEXT PRIMARY KEY, kind TEXT NOT NULL, action TEXT NOT NULL,
    filename TEXT NOT NULL, source_name TEXT DEFAULT '', link TEXT DEFAULT '',
    status TEXT NOT NULL, stage TEXT DEFAULT '', message TEXT DEFAULT '',
    text TEXT DEFAULT '', duration REAL, created_at REAL, updated_at REAL
);
CREATE TABLE IF NOT EXISTS batches (
    id TEXT PRIMARY KEY, name TEXT, script_text TEXT DEFAULT '',
    status TEXT DEFAULT 'draft',      -- draft 待开始 | running 处理中 | done 完成 | error 失败 | interrupted 中断
    message TEXT DEFAULT '', created_at REAL, updated_at REAL
);
CREATE TABLE IF NOT EXISTS videos (
    id TEXT PRIMARY KEY, batch_id TEXT, filename TEXT, ext TEXT, idx INTEGER,
    status TEXT DEFAULT 'uploaded',   -- uploaded | working | done | error
    stage TEXT DEFAULT '已上传', progress REAL DEFAULT 0, message TEXT DEFAULT '',
    raw_duration REAL, out_duration REAL, cuts INTEGER,
    stale INTEGER DEFAULT 0,          -- 1 = 剪辑表改过，成片还没重新导出
    created_at REAL
);
"""


def db() -> sqlite3.Connection:
    global _db
    with _lock:
        if _db is None:
            BATCHES.mkdir(parents=True, exist_ok=True)
            _db = sqlite3.connect(DB_PATH, check_same_thread=False, isolation_level=None)
            _db.row_factory = sqlite3.Row
            _db.executescript(SCHEMA)
        return _db


def _rows(sql: str, args: tuple = ()) -> list[dict]:
    with _lock:
        return [dict(r) for r in db().execute(sql, args).fetchall()]


def _exec(sql: str, args: tuple = ()) -> None:
    with _lock:
        db().execute(sql, args)


def _update(table: str, row_id: str, fields: dict) -> None:
    if not fields:
        return
    cols = ", ".join(f"{k} = ?" for k in fields)
    _exec(f"UPDATE {table} SET {cols} WHERE id = ?", (*fields.values(), row_id))


# ---------- 批次 ----------
def create_batch(name: str, script_text: str = "") -> dict:
    bid, now = uuid.uuid4().hex[:8], time.time()
    _exec("INSERT INTO batches (id, name, script_text, created_at, updated_at) VALUES (?,?,?,?,?)",
          (bid, name, script_text, now, now))
    batch_dir(bid).mkdir(parents=True, exist_ok=True)
    return get_batch(bid)


def get_batch(bid: str) -> dict | None:
    r = _rows("SELECT * FROM batches WHERE id = ?", (bid,))
    return r[0] if r else None


def list_batches() -> list[dict]:
    return _rows("SELECT * FROM batches ORDER BY created_at DESC")


def update_batch(bid: str, **fields) -> None:
    _update("batches", bid, {**fields, "updated_at": time.time()})


def touch_batch(bid: str) -> None:
    update_batch(bid)


def delete_batch(bid: str) -> None:
    _exec("DELETE FROM videos WHERE batch_id = ?", (bid,))
    _exec("DELETE FROM batches WHERE id = ?", (bid,))
    shutil.rmtree(batch_dir(bid), ignore_errors=True)
    if cos_store.enabled():
        cos_store.delete_prefix(f"batches/{bid}/")


def batch_dir(bid: str) -> Path:
    return BATCHES / bid


def ref_dir(bid: str) -> Path:
    """标准示范音视频及其分析结果目录。"""
    return BATCHES / bid / "ref"


# ---------- 视频 ----------
def add_video(bid: str, filename: str, vid: str | None = None) -> dict:
    vid, now = vid or uuid.uuid4().hex[:10], time.time()
    ext = Path(filename).suffix.lower() or ".mov"
    n = _rows("SELECT COALESCE(MAX(idx), -1) + 1 AS n FROM videos WHERE batch_id = ?", (bid,))[0]["n"]
    _exec("INSERT INTO videos (id, batch_id, filename, ext, idx, created_at) VALUES (?,?,?,?,?,?)",
          (vid, bid, filename, ext, n, now))
    video_dir_of(bid, vid).mkdir(parents=True, exist_ok=True)
    touch_batch(bid)
    return get_video(vid)


def get_video(vid: str) -> dict | None:
    r = _rows("SELECT * FROM videos WHERE id = ?", (vid,))
    return r[0] if r else None


def list_videos(bid: str) -> list[dict]:
    return _rows("SELECT * FROM videos WHERE batch_id = ? ORDER BY idx", (bid,))


def update_video(vid: str, **fields) -> None:
    _update("videos", vid, fields)
    v = get_video(vid)
    if v:
        touch_batch(v["batch_id"])


def delete_video(vid: str) -> None:
    v = get_video(vid)
    if v:
        bid = v["batch_id"]
        _exec("DELETE FROM videos WHERE id = ?", (vid,))
        shutil.rmtree(video_dir(v), ignore_errors=True)
        bdir = batch_dir(bid)
        for old_zip in bdir.glob("outputs_*.zip"):
            old_zip.unlink(missing_ok=True)
        touch_batch(bid)
        if cos_store.enabled():
            zip_names = [k for k in cos_store.read_meta(bdir) if k.startswith("outputs_") and k.endswith(".zip")]
            if zip_names:
                removed = cos_store.remove_meta(bdir, zip_names)
                cos_store.delete_keys([k for k, _ in removed])
            cos_store.delete_prefix(f"batches/{bid}/{vid}/")


def video_dir_of(bid: str, vid: str) -> Path:
    return BATCHES / bid / vid


def video_dir(v: dict) -> Path:
    return video_dir_of(v["batch_id"], v["id"])


def source_path(v: dict) -> Path:
    return video_dir(v) / f"source{v['ext']}"


# ---------- 文件 ----------
def read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return default


def write_json(path: Path, data) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False))
    tmp.replace(path)


def dir_size(path: Path) -> int:
    return sum(f.stat().st_size for f in path.rglob("*") if f.is_file()) if path.exists() else 0


def disk_free() -> int:
    STORAGE.mkdir(parents=True, exist_ok=True)
    return shutil.disk_usage(STORAGE).free


# 清理中间文件时保留的东西：成片和各种记录（体积很小）
INTERMEDIATE = ("source", "audio.wav", "preview.mp4")


def clean_intermediate(bid: str) -> int:
    """删掉原片副本、音频、预览小样及示范媒体原件（含云端 COS 对应中间文件），只留成片与分析数据。返回释放的字节数。"""
    freed = 0
    cos_keys: list[str] = []
    for v in list_videos(bid):
        vdir = video_dir(v)
        removed_local: set[str] = set()
        for f in vdir.iterdir():
            if f.is_file() and (f.name in INTERMEDIATE or f.stem == "source"):
                freed += f.stat().st_size
                removed_local.add(f.name)
                f.unlink()
        if cos_store.enabled():
            src_name = f"source{v['ext']}"
            for key, size in cos_store.remove_meta(vdir, [src_name, "preview.mp4"]):
                cos_keys.append(key)
                if Path(key).name not in removed_local:
                    freed += size
    rdir = ref_dir(bid)
    if rdir.exists():
        removed_ref: set[str] = set()
        for f in rdir.iterdir():
            if f.is_file() and (f.name == "audio.wav" or f.stem == "source"):
                freed += f.stat().st_size
                removed_ref.add(f.name)
                f.unlink()
        if cos_store.enabled():
            ref_src_names = [k for k in cos_store.read_meta(rdir) if Path(k).stem == "source"]
            for key, size in cos_store.remove_meta(rdir, ref_src_names):
                cos_keys.append(key)
                if Path(key).name not in removed_ref:
                    freed += size
    if cos_keys:
        threading.Thread(target=cos_store.delete_keys, args=(cos_keys,), daemon=True).start()
    touch_batch(bid)
    return freed
