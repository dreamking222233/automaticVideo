"""腾讯云 COS 对象存储客户端：签名 v5、分片直传签名、CORS 自动配置及同地域高速同步。

不引入重型 SDK，基于标准库 + httpx 实现，减少额外依赖。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import threading
import time
import urllib.parse
import uuid
from datetime import datetime
from email.utils import parsedate_to_datetime
import xml.etree.ElementTree as ET
from pathlib import Path

import httpx

from .. import config

logger = logging.getLogger("koubo.cos")

RETENTION = 7 * 86400
PREFIXES = ("tools/", "batches/")
META_FILE = "cos_meta.json"
_meta_lock = threading.RLock()
_pull_locks_guard = threading.Lock()
_pull_locks: dict[str, threading.Lock] = {}
_accel_lock = threading.Lock()
_accel_ready_val: bool | None = None
_accel_checked_at: float = 0.0


class CosError(RuntimeError):
    pass


def enabled() -> bool:
    """是否已完整配置腾讯云 COS 参数。"""
    return bool(config.COS_SECRET_ID and config.COS_SECRET_KEY and config.COS_REGION and config.COS_BUCKET)


def host() -> str:
    return f"{config.COS_BUCKET}.cos.{config.COS_REGION}.myqcloud.com"


def regional_cn_host() -> str:
    return f"{config.COS_BUCKET}.cos.{config.COS_REGION}.tencentcos.cn"


def accelerate_host() -> str:
    return f"{config.COS_BUCKET}.cos.accelerate.myqcloud.com"


def accelerate_cn_host() -> str:
    return f"{config.COS_BUCKET}.cos.accelerate.tencentcos.cn"


def _norm_path(key: str) -> str:
    clean = key.lstrip("/")
    return "/" + clean if clean else "/"


def _quote_key_path(path: str) -> str:
    return urllib.parse.quote(path, safe="/.-_~")


def _sign_parts(
    method: str,
    path: str,
    params: dict[str, str] | None = None,
    expires: int = 3600,
    custom_host: str | None = None,
) -> tuple[str, list[tuple[str, str]], str]:
    """按腾讯云 COS XML API v5 规范计算签名（仅签名 host 头 + 全部查询参数）。"""
    if not enabled():
        raise CosError("未配置腾讯云 COS 参数")
    now = int(time.time())
    key_time = f"{now - 60};{now + expires}"
    sign_key = hmac.new(config.COS_SECRET_KEY.encode("utf-8"), key_time.encode("utf-8"), hashlib.sha1).hexdigest()

    raw_params = params or {}
    norm_params = sorted((k.lower(), urllib.parse.quote(str(v), safe="-_.~")) for k, v in raw_params.items())
    param_str = "&".join(f"{k}={v}" for k, v in norm_params)
    param_list = ";".join(k for k, _ in norm_params)

    h = (custom_host or host()).lower()
    header_str = f"host={urllib.parse.quote(h, safe='')}"
    # HttpString 中路径须使用原始未编码或与请求一致的 Canonical URI（COS 对 key 中常见字符不转义）
    http_string = f"{method.lower()}\n{path}\n{param_str}\n{header_str}\n"
    sha1_http = hashlib.sha1(http_string.encode("utf-8")).hexdigest()
    string_to_sign = f"sha1\n{key_time}\n{sha1_http}\n"
    signature = hmac.new(sign_key.encode("utf-8"), string_to_sign.encode("utf-8"), hashlib.sha1).hexdigest()

    auth = (
        f"q-sign-algorithm=sha1"
        f"&q-ak={config.COS_SECRET_ID}"
        f"&q-sign-time={key_time}"
        f"&q-key-time={key_time}"
        f"&q-header-list=host"
        f"&q-url-param-list={param_list}"
        f"&q-signature={signature}"
    )
    return auth, [(k, urllib.parse.quote(str(v), safe="-_.~")) for k, v in raw_params.items()], key_time


def _auth_headers(
    method: str,
    path: str,
    params: dict[str, str] | None = None,
    extra: dict[str, str] | None = None,
    custom_host: str | None = None,
) -> dict[str, str]:
    target = custom_host or host()
    auth, _, _ = _sign_parts(method, path, params=params, expires=600, custom_host=target)
    headers = {"Host": target, "Authorization": auth}
    if extra:
        headers.update(extra)
    return headers


def _request_url(path: str, params: dict[str, str] | None = None, custom_host: str | None = None) -> str:
    target = custom_host or host()
    base = f"https://{target}{_quote_key_path(path)}"
    if not params:
        return base
    qs = "&".join(
        f"{urllib.parse.quote(k, safe='-_.~')}={urllib.parse.quote(str(v), safe='-_.~')}" if v != "" else urllib.parse.quote(k, safe="-_.~")
        for k, v in params.items()
    )
    return f"{base}?{qs}"


def presign_url(
    method: str,
    key: str,
    params: dict[str, str] | None = None,
    expires: int = 3600,
    custom_host: str | None = None,
) -> str:
    """生成浏览器可直接直传或下载的 COS 预签名 HTTPS URL。"""
    target = custom_host or host()
    path = _norm_path(key)
    auth, _, _ = _sign_parts(method, path, params=params, expires=expires, custom_host=target)
    query_items: list[str] = []
    if params:
        for k, v in params.items():
            ek = urllib.parse.quote(k, safe="-_.~")
            ev = urllib.parse.quote(str(v), safe="-_.~")
            query_items.append(f"{ek}={ev}" if v != "" else ek)
    # 签名字段按标准 Query 参数附加
    for kv in auth.split("&"):
        k, val = kv.split("=", 1)
        query_items.append(f"{k}={urllib.parse.quote(val, safe='-_.~')}")
    return f"https://{target}{_quote_key_path(path)}?{'&'.join(query_items)}"


def _retry_request(
    method: str,
    path: str,
    *,
    params: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
    content: bytes | None = None,
    timeout: float = 60.0,
) -> httpx.Response:
    url = _request_url(path, params)
    last: Exception | None = None
    for attempt in range(3):
        try:
            req_headers = _auth_headers(method, path, params=params, extra=headers)
            r = httpx.request(method, url, headers=req_headers, content=content, timeout=timeout)
            if r.status_code in (429, 500, 502, 503, 504):
                last = CosError(f"COS HTTP {r.status_code}: {r.text[:200]}")
                time.sleep(1.5 * (attempt + 1))
                continue
            return r
        except httpx.TransportError as e:
            last = e
            time.sleep(1.5 * (attempt + 1))
    raise CosError(f"COS 请求失败（{method} {path}）：{last}")


# ---------- 存储桶 CORS 配置 ----------
def ensure_cors() -> None:
    """确保存储桶已开放浏览器直传/分片上传所需的 CORS 规则并暴露 ETag。"""
    if not enabled():
        return
    xml_body = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<CORSConfiguration>"
        "<CORSRule>"
        "<ID>koubo-web-direct</ID>"
        "<AllowedOrigin>*</AllowedOrigin>"
        "<AllowedMethod>GET</AllowedMethod>"
        "<AllowedMethod>PUT</AllowedMethod>"
        "<AllowedMethod>POST</AllowedMethod>"
        "<AllowedMethod>HEAD</AllowedMethod>"
        "<AllowedHeader>*</AllowedHeader>"
        "<ExposeHeader>ETag</ExposeHeader>"
        "<ExposeHeader>Content-Length</ExposeHeader>"
        "<ExposeHeader>Content-Range</ExposeHeader>"
        "<ExposeHeader>Accept-Ranges</ExposeHeader>"
        "<MaxAgeSeconds>86400</MaxAgeSeconds>"
        "</CORSRule>"
        "</CORSConfiguration>"
    ).encode("utf-8")
    md5_b64 = base64.b64encode(hashlib.md5(xml_body).digest()).decode("ascii")
    r = _retry_request(
        "PUT",
        "/",
        params={"cors": ""},
        headers={"Content-Type": "application/xml", "Content-MD5": md5_b64},
        content=xml_body,
        timeout=20.0,
    )
    if r.status_code not in (200, 204):
        raise CosError(f"设置 COS CORS 失败 HTTP {r.status_code}: {r.text[:300]}")
    logger.info("COS CORS 配置已就绪 bucket=%s region=%s", config.COS_BUCKET, config.COS_REGION)


def _accelerate_ready(force: bool = False) -> bool:
    """探测存储桶全球加速域名是否已可用（未生效前缓存 30s 避免重复探测）。"""
    global _accel_ready_val, _accel_checked_at
    if not enabled():
        return False
    now = time.time()
    with _accel_lock:
        if _accel_ready_val is True and not force:
            return True
        if not force and _accel_ready_val is False and (now - _accel_checked_at) < 30.0:
            return False
    ready = False
    try:
        acc_h = accelerate_host()
        headers = _auth_headers("HEAD", "/", custom_host=acc_h)
        r = httpx.head(f"https://{acc_h}/", headers=headers, timeout=4.0)
        ready = r.status_code in (200, 404)
    except Exception as e:
        logger.debug("探测 COS 全球加速失败 err=%s", e)
        ready = False
    with _accel_lock:
        _accel_ready_val = ready
        _accel_checked_at = time.time()
    return ready


def ensure_accelerate() -> bool:
    """尝试开启存储桶全球加速；若账号不支持或未启用成功则告警并自动回退区域域名。"""
    if not enabled():
        return False
    xml_body = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<AccelerateConfiguration>"
        "<Status>Enabled</Status>"
        "</AccelerateConfiguration>"
    ).encode("utf-8")
    md5_b64 = base64.b64encode(hashlib.md5(xml_body).digest()).decode("ascii")
    try:
        r = _retry_request(
            "PUT",
            "/",
            params={"accelerate": ""},
            headers={"Content-Type": "application/xml", "Content-MD5": md5_b64},
            content=xml_body,
            timeout=20.0,
        )
        if r.status_code not in (200, 204):
            logger.warning("开启 COS 全球加速未生效 status=%s body=%s", r.status_code, r.text[:200])
            return False
        ready = _accelerate_ready(force=True)
        logger.info("已提交开启 COS 全球加速 bucket=%s ready=%s", config.COS_BUCKET, ready)
        return ready
    except Exception as e:
        logger.warning("开启 COS 全球加速失败 bucket=%s err=%s", config.COS_BUCKET, e)
        return False


def browser_upload_hosts() -> list[str]:
    """返回浏览器并发上传可用的多域名连接池列表（突破 HTTP/1.1 单域名 6 连接上限）。"""
    if _accelerate_ready():
        return [accelerate_host(), accelerate_cn_host(), host(), regional_cn_host()]
    return [host(), regional_cn_host()]


def browser_download_host() -> str:
    """返回浏览器下载最优域名（若全球加速可用则优先走加速节点）。"""
    return accelerate_host() if _accelerate_ready() else host()


# ---------- 分片上传管理 ----------
def init_multipart(key: str) -> str:
    """初始化分片上传任务，返回 UploadId。"""
    path = _norm_path(key)
    r = _retry_request("POST", path, params={"uploads": ""}, timeout=20.0)
    if r.status_code != 200:
        raise CosError(f"初始化分片上传失败 HTTP {r.status_code}: {r.text[:300]}")
    root = ET.fromstring(r.text)
    uid_el = root.find("UploadId")
    if uid_el is None or not uid_el.text:
        raise CosError(f"初始化分片上传未返回 UploadId: {r.text[:200]}")
    return uid_el.text.strip()


def complete_multipart(key: str, upload_id: str, parts: list[dict]) -> None:
    """提交完成分片合并请求。"""
    path = _norm_path(key)
    sorted_parts = sorted(parts, key=lambda x: int(x["part_number"]))
    root = ET.Element("CompleteMultipartUpload")
    for item in sorted_parts:
        p_el = ET.SubElement(root, "Part")
        ET.SubElement(p_el, "PartNumber").text = str(int(item["part_number"]))
        etag = str(item["etag"]).strip()
        if etag and not (etag.startswith('"') and etag.endswith('"')):
            etag = f'"{etag}"'
        ET.SubElement(p_el, "ETag").text = etag
    xml_bytes = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    r = _retry_request(
        "POST",
        path,
        params={"uploadId": upload_id},
        headers={"Content-Type": "application/xml"},
        content=xml_bytes,
        timeout=60.0,
    )
    if r.status_code != 200 or "<Error>" in r.text:
        raise CosError(f"合并分片失败 HTTP {r.status_code}: {r.text[:300]}")
    logger.info("COS 分片合并完成 key=%s parts=%d", key, len(sorted_parts))


def abort_multipart(key: str, upload_id: str) -> None:
    """取消未完成的分片上传，释放 COS 碎片。"""
    if not enabled() or not upload_id:
        return
    path = _norm_path(key)
    try:
        r = _retry_request("DELETE", path, params={"uploadId": upload_id}, timeout=15.0)
        if r.status_code not in (200, 204, 404):
            logger.warning("取消分片返回非预期状态 key=%s upload_id=%s status=%s", key, upload_id, r.status_code)
    except Exception as e:
        logger.warning("取消分片失败 key=%s upload_id=%s err=%s", key, upload_id, e)


# ---------- 本地 cos_meta.json 轻量索引 ----------
def read_meta(dir_path: Path) -> dict[str, dict]:
    p = dir_path / META_FILE
    with _meta_lock:
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (FileNotFoundError, json.JSONDecodeError):
            return {}


def _write_meta(dir_path: Path, data: dict[str, dict]) -> None:
    p = dir_path / META_FILE
    with _meta_lock:
        dir_path.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(p)


def record_meta(dir_path: Path, name: str, key: str, size: int) -> None:
    with _meta_lock:
        data = read_meta(dir_path)
        data[name] = {"key": key, "size": int(size), "ts": round(time.time(), 3)}
        _write_meta(dir_path, data)


def remove_meta(dir_path: Path, names: list[str]) -> list[tuple[str, int]]:
    removed: list[tuple[str, int]] = []
    with _meta_lock:
        data = read_meta(dir_path)
        changed = False
        for name in names:
            item = data.pop(name, None)
            if item and isinstance(item, dict) and item.get("key"):
                removed.append((str(item["key"]), int(item.get("size") or 0)))
                changed = True
        if changed:
            _write_meta(dir_path, data)
    return removed


def version_key(key: str) -> str:
    parent, name = key.rsplit("/", 1)
    return f"{parent}/{uuid.uuid4().hex}/{name}"


def remaining(directory: Path, name: str, limit: int = 7200) -> int:
    if not enabled():
        return limit
    item = read_meta(directory).get(name)
    if not item:
        return limit
    return max(0, min(limit, int(float(item.get("ts") or 0) + RETENTION - time.time())))


def available(directory: Path, name: str) -> bool:
    return bool(remaining(directory, name) and ((directory / name).is_file() or has_file(directory, name)))


def has_file(dir_path: Path, name: str) -> str | None:
    """若已开启 COS 且本地索引记录了该文件，返回 COS 对象 Key。"""
    if not enabled():
        return None
    item = read_meta(dir_path).get(name)
    if isinstance(item, dict) and item.get("key") and remaining(dir_path, name):
        return str(item["key"])
    return None


# ---------- 服务端同地域流式上传与拉取 ----------
def _iter_file(path: Path, chunk_size: int = 4 * 1024 * 1024):
    with path.open("rb") as f:
        while chunk := f.read(chunk_size):
            yield chunk


def put_file(local_path: Path, key: str, meta_dir: Path | None = None, meta_name: str | None = None) -> None:
    """将本地文件流式上传到 COS，并可选写入本地索引。"""
    if not enabled() or not local_path.exists():
        return
    path = _norm_path(key)
    size = local_path.stat().st_size
    url = _request_url(path)
    last: Exception | None = None
    for attempt in range(3):
        try:
            headers = _auth_headers("PUT", path, extra={"Content-Length": str(size)})
            with httpx.Client(timeout=httpx.Timeout(600.0, connect=30.0)) as client:
                r = client.put(url, headers=headers, content=_iter_file(local_path))
            if r.status_code in (429, 500, 502, 503, 504):
                last = CosError(f"上传 COS HTTP {r.status_code}: {r.text[:200]}")
                time.sleep(2 * (attempt + 1))
                continue
            if r.status_code not in (200, 204):
                raise CosError(f"上传 COS 失败 HTTP {r.status_code}: {r.text[:300]}")
            if meta_dir is not None:
                record_meta(meta_dir, meta_name or local_path.name, key, size)
            logger.info("已同步至 COS key=%s size=%d", key, size)
            return
        except httpx.TransportError as e:
            last = e
            time.sleep(2 * (attempt + 1))
    raise CosError(f"上传 COS 失败 key={key}：{last}")


def _lock_for_path(dst: Path) -> threading.Lock:
    key = str(dst.resolve())
    with _pull_locks_guard:
        lock = _pull_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _pull_locks[key] = lock
        return lock


def pull_to_local(key: str, dst_path: Path) -> None:
    """从 COS 流式拉取到本地路径（加路径级锁避免预拉取与流水线重复下载）。"""
    if not enabled():
        raise CosError("未配置腾讯云 COS 参数")
    with _lock_for_path(dst_path):
        if dst_path.exists() and dst_path.stat().st_size > 0:
            return
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        path = _norm_path(key)
        url = _request_url(path)
        tmp = dst_path.with_suffix(dst_path.suffix + ".cos.tmp")
        last: Exception | None = None
        for attempt in range(3):
            try:
                headers = _auth_headers("GET", path)
                with httpx.Client(timeout=httpx.Timeout(600.0, connect=30.0)) as client:
                    with client.stream("GET", url, headers=headers) as r:
                        if r.status_code in (429, 500, 502, 503, 504):
                            last = CosError(f"拉取 COS HTTP {r.status_code}")
                            time.sleep(2 * (attempt + 1))
                            continue
                        if r.status_code != 200:
                            raise CosError(f"拉取 COS 失败 HTTP {r.status_code}: {r.read().decode(errors='ignore')[:200]}")
                        with tmp.open("wb") as f:
                            for chunk in r.iter_bytes(4 * 1024 * 1024):
                                f.write(chunk)
                tmp.replace(dst_path)
                logger.info("已从 COS 拉取至本地 key=%s dst=%s", key, dst_path.name)
                return
            except httpx.TransportError as e:
                last = e
                tmp.unlink(missing_ok=True)
                time.sleep(2 * (attempt + 1))
            except Exception:
                tmp.unlink(missing_ok=True)
                raise
        raise CosError(f"拉取 COS 失败 key={key}：{last}")


# ---------- 清理删除 ----------
def delete_keys(keys: list[str]) -> None:
    """批量删除指定 COS 对象，异常仅记录告警不阻断业务。"""
    if not enabled() or not keys:
        return
    clean_keys = [k.lstrip("/") for k in keys if k]
    for i in range(0, len(clean_keys), 500):
        batch = clean_keys[i : i + 500]
        root = ET.Element("Delete")
        ET.SubElement(root, "Quiet").text = "true"
        for k in batch:
            obj = ET.SubElement(root, "Object")
            ET.SubElement(obj, "Key").text = k
        xml_bytes = ET.tostring(root, encoding="utf-8", xml_declaration=True)
        md5_b64 = base64.b64encode(hashlib.md5(xml_bytes).digest()).decode("ascii")
        try:
            r = _retry_request(
                "POST",
                "/",
                params={"delete": ""},
                headers={"Content-Type": "application/xml", "Content-MD5": md5_b64},
                content=xml_bytes,
                timeout=30.0,
            )
            if r.status_code not in (200, 204):
                logger.warning("批量删除 COS 对象异常 status=%s body=%s", r.status_code, r.text[:200])
            else:
                logger.info("已清理 COS 对象 count=%d", len(batch))
        except Exception as e:
            logger.warning("批量删除 COS 对象失败 count=%d err=%s", len(batch), e)


def list_prefix(prefix: str) -> list[str]:
    """列举指定前缀下的所有 COS 对象 Key。"""
    if not enabled():
        return []
    keys: list[str] = []
    marker = ""
    clean = prefix.lstrip("/")
    while True:
        params: dict[str, str] = {"max-keys": "1000"}
        if clean:
            params["prefix"] = clean
        if marker:
            params["marker"] = marker
        r = _retry_request("GET", "/", params=params, timeout=30.0)
        if r.status_code != 200:
            logger.warning("列举 COS 前缀失败 prefix=%s status=%s", prefix, r.status_code)
            break
        root = ET.fromstring(r.text)
        # 兼容带或不带默认命名空间
        ns = ""
        if root.tag.startswith("{"):
            ns = root.tag.split("}", 1)[0] + "}"
        for content_el in root.findall(f"{ns}Contents"):
            k_el = content_el.find(f"{ns}Key")
            if k_el is not None and k_el.text:
                keys.append(k_el.text)
        trunc_el = root.find(f"{ns}IsTruncated")
        next_el = root.find(f"{ns}NextMarker")
        if trunc_el is not None and trunc_el.text == "true" and next_el is not None and next_el.text:
            marker = next_el.text
        else:
            break
    return keys


def abort_prefix_uploads(prefix: str) -> int:
    """清理指定前缀下所有未合并的 COS 分片上传碎片，返回中止数量。"""
    if not enabled():
        return 0
    clean = prefix.lstrip("/")
    uploads: list[tuple[str, str]] = []
    key_marker = ""
    uid_marker = ""
    while True:
        params: dict[str, str] = {"uploads": "", "max-uploads": "1000"}
        if clean:
            params["prefix"] = clean
        if key_marker:
            params["key-marker"] = key_marker
        if uid_marker:
            params["upload-id-marker"] = uid_marker
        r = _retry_request("GET", "/", params=params, timeout=30.0)
        if r.status_code != 200:
            logger.warning("列举 COS 未完成分片失败 prefix=%s status=%s", prefix, r.status_code)
            break
        root = ET.fromstring(r.text)
        ns = ""
        if root.tag.startswith("{"):
            ns = root.tag.split("}", 1)[0] + "}"
        for up_el in root.findall(f"{ns}Upload"):
            k_el = up_el.find(f"{ns}Key")
            u_el = up_el.find(f"{ns}UploadId")
            if k_el is not None and k_el.text and u_el is not None and u_el.text:
                uploads.append((k_el.text, u_el.text))
        trunc_el = root.find(f"{ns}IsTruncated")
        nk_el = root.find(f"{ns}NextKeyMarker")
        nu_el = root.find(f"{ns}NextUploadIdMarker")
        if trunc_el is not None and trunc_el.text == "true" and nk_el is not None and nk_el.text:
            key_marker = nk_el.text
            uid_marker = nu_el.text if nu_el is not None and nu_el.text else ""
        else:
            break
    for k, uid in uploads:
        abort_multipart(k, uid)
    if uploads:
        logger.info("已清理 COS 未完成分片碎片 prefix=%s count=%d", prefix, len(uploads))
    return len(uploads)


def delete_prefix(prefix: str) -> None:
    """彻底删除指定前缀下的所有 COS 对象及未完成分片碎片（供删除视频/批次调用）。"""
    if not enabled():
        return
    try:
        keys = list_prefix(prefix)
        if keys:
            delete_keys(keys)
    except Exception as e:
        logger.warning("清理 COS 前缀对象失败 prefix=%s err=%s", prefix, e)
    try:
        abort_prefix_uploads(prefix)
    except Exception as e:
        logger.warning("清理 COS 前缀分片碎片失败 prefix=%s err=%s", prefix, e)


def ensure_lifecycle() -> None:
    """合并项目规则，读取失败时保留桶的原配置。"""
    if not enabled():
        return
    params = {"lifecycle": ""}
    response = _retry_request("GET", "/", params=params)
    root = ET.fromstring(response.content)
    if response.status_code == 404 and root.findtext("{*}Code") == "NoSuchLifecycleConfiguration":
        root = ET.Element("LifecycleConfiguration")
    elif response.status_code != 200 or root.tag.split("}")[-1] != "LifecycleConfiguration":
        raise CosError("读取 COS 生命周期失败")
    for node in root.iter():
        node.tag = node.tag.split("}")[-1]
    before = ET.tostring(root)
    for rule in root.findall("Rule"):
        if rule.findtext("ID") in {"koubo-tools-7d", "koubo-batches-7d", "koubo-abort-incomplete-parts"}:
            root.remove(rule)
    for prefix in ("", *PREFIXES):
        rule = ET.SubElement(root, "Rule")
        identifier = f"koubo-{prefix[:-1]}-7d" if prefix else "koubo-abort-incomplete-parts"
        ET.SubElement(rule, "ID").text = identifier
        ET.SubElement(ET.SubElement(rule, "Filter"), "Prefix").text = prefix
        ET.SubElement(rule, "Status").text = "Enabled"
        if prefix:
            ET.SubElement(ET.SubElement(rule, "Expiration"), "Days").text = str(RETENTION // 86400)
        else:
            ET.SubElement(ET.SubElement(rule, "AbortIncompleteMultipartUpload"), "DaysAfterInitiation").text = "1"
    if before == ET.tostring(root):
        return
    body = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    md5 = base64.b64encode(hashlib.md5(body).digest()).decode("ascii")
    result = _retry_request("PUT", "/", params=params, content=body,
                            headers={"Content-Type": "application/xml", "Content-MD5": md5})
    if result.status_code not in (200, 204):
        raise CosError(f"保存 COS 生命周期失败 HTTP {result.status_code}")


def _objects(prefix: str):
    params = {"prefix": prefix, "max-keys": "1000"}
    while True:
        r = _retry_request("GET", "/", params=params)
        if r.status_code != 200:
            raise CosError(f"列举 COS 文件失败 HTTP {r.status_code}")
        root = ET.fromstring(r.content)
        for obj in root.findall("{*}Contents"):
            key = obj.findtext("{*}Key") or ""
            if not key.startswith(prefix) or any(part in (".", "..") for part in key.split("/")):
                raise CosError("COS 对象路径与清理范围不符")
            modified = datetime.fromisoformat(obj.findtext("{*}LastModified").replace("Z", "+00:00"))
            yield key, modified.timestamp(), obj.findtext("{*}ETag")
        if root.findtext("{*}IsTruncated") != "true":
            return
        marker = root.findtext("{*}NextMarker")
        if not marker or marker == params.get("marker"):
            raise CosError("COS 分页标识缺失")
        params["marker"] = marker


def _delete_object(key: str, etag: str, *, expired=False) -> None:
    if not etag:
        raise CosError("COS 缺少文件标识")
    r = _retry_request("DELETE", _norm_path(key), headers={"If-Match": etag})
    if r.status_code not in (200, 204, 404) and not (expired and r.status_code == 412):
        raise CosError(f"COS 删除失败 HTTP {r.status_code}")


def delete_task(task_id: str) -> None:
    if uuid.UUID(hex=task_id).hex != task_id:
        raise CosError("工具任务编号无效")
    for key, _, etag in list(_objects(f"tools/{task_id}/")):
        _delete_object(key, etag)


def sweep_expired() -> None:
    cutoff = time.time() - RETENTION
    for prefix in PREFIXES:
        try:
            for key, modified, etag in _objects(prefix):
                if modified > cutoff:
                    continue
                try:
                    head = _retry_request("HEAD", _norm_path(key))
                    if head.status_code == 404:
                        continue
                    if head.status_code != 200:
                        raise CosError("无法确认对象时间")
                    stamp = parsedate_to_datetime(head.headers["last-modified"]).timestamp()
                    if stamp <= cutoff and head.headers["etag"] == etag:
                        _delete_object(key, etag, expired=True)
                except Exception as exc:
                    logger.warning("过期对象清理失败，将重试 type=%s", type(exc).__name__)
        except Exception as exc:
            logger.warning("COS 过期扫描失败 prefix=%s type=%s", prefix, type(exc).__name__)
