"""从公开分享页或播放器加载的当前作品详情提取抖音视频。"""
import base64
import json
import re
import shutil
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from ..errors import ServiceException
from .url_security import PlatformResponseError, download, read_page, validate_url

PAGE_HOSTS = {"douyin.com", "iesdouyin.com"}
MEDIA_HOSTS = PAGE_HOSTS | {
    "douyinvod.com", "douyincdn.com", "bytevod.com", "bytecdn.cn", "snssdk.com", "amemv.com",
    "ibytedtos.com", "v3-dy-o.zjcdn.com", "v5-dy-ov-experiment.zjcdn.com",
}
REFERER = "https://www.douyin.com/"


def _video_id(url: str) -> str:
    match = re.fullmatch(r"/(?:share/)?video/([0-9]+)/?", urlsplit(url).path)
    return match[1] if match else ""


def _play_urls(item: dict, video_id: str) -> list[str]:
    if not video_id or not isinstance(item, dict) or str(item.get("aweme_id")) != video_id:
        return []
    try:
        urls = item["video"]["play_addr"]["url_list"]
    except (KeyError, TypeError):
        return []
    if not isinstance(urls, list):
        return []
    return [u for u in urls if isinstance(u, str) and u.startswith(("https://", "http://"))]


def _share_video(html: str, video_id: str) -> tuple[str, list[str]]:
    match = re.search(r"window\._ROUTER_DATA\s*=\s*", html)
    if not match:
        return video_id, []
    try:
        state, _ = json.JSONDecoder().raw_decode(html, match.end())
        page = state["loaderData"]["video_(id)/page"]
        target = video_id or str(page.get("itemId") or "")
        items = (page.get("videoInfoRes") or {}).get("item_list")
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return video_id, []
    if not re.fullmatch(r"[0-9]{1,24}", target):
        return video_id, []
    if isinstance(items, list):
        for item in items:
            if urls := _play_urls(item, target):
                return target, urls
    return target, []


def _player_urls(driver, video_id: str, pending: set[str]) -> list[str]:
    from selenium.common.exceptions import WebDriverException

    # 仅在目标详情响应加载完毕后读取 JSON。播放器使用 blob 时，DOM 中没有下载地址。
    for entry in driver.get_log("performance"):
        event = json.loads(entry["message"])["message"]
        params = event["params"]
        request_id = params.get("requestId")
        if event["method"] == "Network.responseReceived":
            response = params["response"]
            address = urlsplit(response["url"])
            if (address.hostname == "www.douyin.com" and address.path == "/aweme/v1/web/aweme/detail/"
                    and response["status"] == 200):
                pending.add(request_id)
        elif event["method"] == "Network.loadingFinished" and request_id in pending:
            pending.remove(request_id)
            if params.get("encodedDataLength", 0) > 5 * 1024 * 1024:
                continue
            try:
                result = driver.execute_cdp_cmd("Network.getResponseBody", {"requestId": request_id})
                raw = result["body"]
                if result.get("base64Encoded"):
                    raw = base64.b64decode(raw)
                detail = json.loads(raw)["aweme_detail"]
            except (WebDriverException, ValueError, TypeError, KeyError, RecursionError):
                continue
            if urls := _play_urls(detail, video_id):
                return urls

    # 页面启动时可能先播放占位素材。已有作品编号时，等待对应的详情。
    if video_id:
        return []
    direct = driver.execute_script(r"""
        const videos = document.querySelectorAll('video');
        if (videos.length !== 1) return null;
        for (const el of [videos[0], ...videos[0].querySelectorAll('source')]) {
            for (const value of [el.currentSrc, el.src]) {
                if (value && /^https?:\/\//i.test(value)) return value;
            }
        }
        return null;
    """)
    return [direct] if direct else []


def browser_paths() -> tuple[str | None, str | None]:
    chrome = next((p for name in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable") if (p := shutil.which(name))), None)
    mac_chrome = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    if not chrome and mac_chrome.exists():
        chrome = str(mac_chrome)
    return chrome, shutil.which("chromedriver")


def _browser_urls(url: str, video_id: str) -> list[str]:
    from selenium import webdriver
    from selenium.common.exceptions import TimeoutException
    from selenium.webdriver.chrome.options import Options
    from selenium.webdriver.chrome.service import Service
    from selenium.webdriver.support.ui import WebDriverWait

    chrome, driver_path = browser_paths()
    if not chrome or not driver_path:
        raise ServiceException("抖音提取需要服务器安装 Chromium 和 chromedriver")
    options = Options()
    options.binary_location = chrome
    options.page_load_strategy = "eager"
    options.set_capability("goog:loggingPrefs", {"performance": "ALL"})
    for arg in ("--headless=new", "--disable-dev-shm-usage", "--disable-gpu", "--window-size=1280,720"):
        options.add_argument(arg)
    driver = webdriver.Chrome(service=Service(driver_path), options=options)
    try:
        driver.set_page_load_timeout(25)
        driver.set_script_timeout(20)
        try:
            driver.get(url)
        except TimeoutException:
            driver.execute_script("window.stop()")
        current = validate_url(driver.current_url, PAGE_HOSTS)
        current_id = _video_id(current)
        if video_id and current_id and video_id != current_id:
            raise ServiceException("抖音跳转后的作品与分享链接不一致")
        pending = set()
        return WebDriverWait(driver, 40).until(lambda d: _player_urls(d, video_id or current_id, pending))
    except TimeoutException as exc:
        raise ServiceException("未能获取抖音视频，请确认作品公开可播放，或直接上传视频转文字") from exc
    finally:
        driver.quit()


def download_video(url: str, output: Path) -> None:
    validate_url(url, PAGE_HOSTS)
    video_id = _video_id(url)
    share_url = f"https://www.iesdouyin.com/share/video/{video_id}/" if video_id else url
    try:
        html = read_page(share_url, PAGE_HOSTS, referer=REFERER)
    except (httpx.HTTPError, PlatformResponseError):
        html = ""
    video_id, urls = _share_video(html, video_id)
    if not urls:
        page_url = f"https://www.douyin.com/video/{video_id}" if video_id else url
        urls = _browser_urls(validate_url(page_url, PAGE_HOSTS), video_id)
    failure = None
    for candidate in urls[:3]:
        try:
            validate_url(candidate, MEDIA_HOSTS)
        except ServiceException:
            continue
        try:
            download(candidate, output, MEDIA_HOSTS, referer=REFERER)
            return
        except (httpx.HTTPError, PlatformResponseError) as exc:
            failure = exc
    if failure:
        raise failure
    raise ServiceException("抖音未提供可用的公开视频地址，请更换链接或上传视频")
