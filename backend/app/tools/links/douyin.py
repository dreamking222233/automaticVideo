"""沿用旧小程序的浏览器 video/source 播放地址提取方式。"""
import shutil
from pathlib import Path

from ..errors import ServiceException
from .url_security import download, validate_url

PAGE_HOSTS = {"douyin.com", "iesdouyin.com"}
MEDIA_HOSTS = PAGE_HOSTS | {"douyinvod.com", "douyincdn.com", "bytevod.com", "bytecdn.cn", "snssdk.com", "amemv.com", "ibytedtos.com"}


def browser_paths() -> tuple[str | None, str | None]:
    chrome = next((p for name in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable") if (p := shutil.which(name))), None)
    mac_chrome = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    if not chrome and mac_chrome.exists():
        chrome = str(mac_chrome)
    return chrome, shutil.which("chromedriver")


def download_video(url: str, output: Path) -> None:
    from selenium import webdriver
    from selenium.common.exceptions import TimeoutException
    from selenium.webdriver.chrome.options import Options
    from selenium.webdriver.chrome.service import Service
    from selenium.webdriver.support.ui import WebDriverWait

    validate_url(url, PAGE_HOSTS)
    chrome, driver_path = browser_paths()
    if not chrome or not driver_path:
        raise ServiceException("抖音提取需要服务器安装 Chromium 和 chromedriver")
    options = Options()
    options.binary_location = chrome
    options.page_load_strategy = "eager"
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
        validate_url(driver.current_url, PAGE_HOSTS)
        play_url = WebDriverWait(driver, 20).until(lambda d: d.execute_script(r"""
            for (const element of document.querySelectorAll('video, source')) {
                for (const value of [element.currentSrc, element.src]) {
                    if (value && /^https?:\/\//i.test(value)) return value;
                }
            }
            return null;
        """))
        download(play_url, output, MEDIA_HOSTS)
    finally:
        driver.quit()
