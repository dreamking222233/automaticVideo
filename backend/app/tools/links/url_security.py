"""从旧工具服务迁移的 URL 校验和逐跳、限量下载。"""
from __future__ import annotations

import ipaddress
import socket
import shutil
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx

from ..errors import ServiceException

MAX_BYTES = 512 * 1024 * 1024
DEFAULT_REFERER = "https://www.xiaohongshu.com/"
USER_AGENT = "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) AppleWebKit/605.1.15 Version/16.6 Mobile/15E148 Safari/604.1"


class PlatformResponseError(ServiceException):
    """平台响应不可用，允许尝试其他播放源。"""


def validate_url(url: str, allowed_hosts: set[str] | None = None) -> str:
    if len(url) > 2048:
        raise ServiceException("分享链接过长")
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower().rstrip(".")
        if parts.scheme not in {"http", "https"} or not host or parts.username or parts.password:
            raise ValueError()
        if parts.port not in {None, 80, 443}:
            raise ValueError()
        if allowed_hosts and not any(host == h or host.endswith("." + h) for h in allowed_hosts):
            raise ValueError()
        addresses = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
        ips = [ipaddress.ip_address(a[4][0]) for a in addresses]
        if not ips or any(not ip.is_global or ip.is_reserved or ip.is_multicast for ip in ips):
            raise ValueError()
    except (ValueError, OSError) as exc:
        raise ServiceException("分享地址无效或目标地址不受支持") from exc
    return url


@contextmanager
def safe_response(url: str, allowed_hosts: set[str] | None = None, *, referer: str = DEFAULT_REFERER):
    headers = {"User-Agent": USER_AGENT, "Referer": referer, "Accept-Encoding": "identity"}
    with httpx.Client(timeout=30, trust_env=False, headers=headers) as client:
        current = url
        for _ in range(5):
            validate_url(current, allowed_hosts)
            with client.stream("GET", current) as response:
                if response.status_code in {301, 302, 303, 307, 308}:
                    location = response.headers.get("location")
                    if not location:
                        raise ServiceException("分享地址跳转失败")
                    current = urljoin(current, location)
                    continue
                if response.status_code != 200:
                    raise PlatformResponseError(f"平台请求失败（HTTP {response.status_code}），请检查链接是否公开有效")
                yield response
                return
    raise ServiceException("分享链接跳转次数过多")


def read_page(url: str, hosts: set[str], *, referer: str = DEFAULT_REFERER) -> str:
    data = bytearray()
    with safe_response(url, hosts, referer=referer) as response:
        for chunk in response.iter_bytes(64 * 1024):
            data.extend(chunk)
            if len(data) > 5 * 1024 * 1024:
                raise ServiceException("平台页面过大")
    return data.decode("utf-8", errors="replace")


def download(url: str, destination: Path, hosts: set[str], *, referer: str = DEFAULT_REFERER) -> None:
    partial = destination.with_suffix(destination.suffix + ".part")
    started = time.monotonic()
    try:
        with safe_response(url, hosts, referer=referer) as response, partial.open("wb") as output:
            size = 0
            for chunk in response.iter_bytes(1024 * 1024):
                size += len(chunk)
                if shutil.disk_usage(destination.parent).free < 2 * 1024 * 1024 * 1024:
                    raise ServiceException("服务器可用空间不足，请清理历史文件后重试", 507)
                if size > MAX_BYTES:
                    raise ServiceException("平台视频超过 512 MB 上限")
                if time.monotonic() - started > 180:
                    raise ServiceException("平台下载超时，请稍后重试")
                output.write(chunk)
        if not size:
            raise PlatformResponseError("平台返回了空视频")
        partial.replace(destination)
    finally:
        partial.unlink(missing_ok=True)
