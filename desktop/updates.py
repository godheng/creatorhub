"""First-party release discovery and explicitly confirmed full-package updates."""
import json
from pathlib import Path
import re
import shutil
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit
import uuid

from app.brand import PRODUCT_NAME
from desktop.platform_support import platform_tag
from desktop.update_download import DownloadCancelled, download_file
from desktop.update_policy import UpdatePolicy

UPDATE_HOST = "updates.aispacekit.com"
RELEASES_URL = f"https://{UPDATE_HOST}/ota/"
CHANNELS = {"stable", "test"}
PLATFORMS = {"windows-x64", "macos-arm64", "macos-x86_64"}
MAX_INSTALLER_SIZE = 2 * 1024 ** 3
MAX_RELEASE_SIZE = 1024 * 1024
BUSY_STATES = {"checking", "downloading", "verifying", "preparing", "installing"}
_VERSION_PATTERN = r"[0-9]{1,8}\.[0-9]{1,8}\.[0-9]{1,8}(?:\.[0-9]{1,8})?"


def _validate_channel(channel):
    if not isinstance(channel, str) or channel not in CHANNELS:
        raise ValueError("更新通道不受支持。")


def numeric_version(value):
    if not isinstance(value, str) or not re.fullmatch("v?" + _VERSION_PATTERN, value):
        return None
    parts = tuple(map(int, value.removeprefix("v").split(".")))
    return parts + (0,) * (4 - len(parts))


def _source_url(url):
    """Only direct, canonical URLs on the first-party HTTPS source are trusted."""
    if not isinstance(url, str) or not url.isascii() or any(c.isspace() for c in url):
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if (parts.scheme != "https" or parts.netloc.lower() not in {UPDATE_HOST, UPDATE_HOST + ":443"}
            or parts.query or parts.fragment):
        return None
    # Reject spellings urlsplit normalizes, including empty queries/fragments.
    if url != f"https://{parts.netloc}{parts.path}":
        return None
    return parts


def _asset_names(version, target):
    if target == "windows-x64":
        return {f"aispace-Setup-{version}-windows-x64.exe"}
    if target in PLATFORMS:
        return {f"{prefix}-Setup-{version}-{target}.dmg" for prefix in (PRODUCT_NAME, "CreatorHub", "aispace")}
    return set()


def allowed_download_url(url, *, channel=None, version=None, target=None):
    parts = _source_url(url)
    if not parts:
        return False
    segments = parts.path.split("/")
    if len(segments) != 6 or segments[:2] != ["", "ota"] or segments[3] != "packages":
        return False
    source_channel, asset_version, filename = segments[2], segments[4], segments[5]
    if (source_channel not in CHANNELS or (channel is not None and channel != source_channel)
            or not re.fullmatch(_VERSION_PATTERN, asset_version)
            or (version is not None and version != asset_version)):
        return False
    targets = PLATFORMS if target is None else (target,)
    return any(filename in _asset_names(asset_version, item) for item in targets)


class ReleaseRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        previous, destination = _source_url(req.full_url), _source_url(newurl)
        if not previous or not destination or destination.path != previous.path:
            raise ValueError("更新地址发生未授权跳转。")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open_source(url, headers, *, timeout):
    request = urllib.request.Request(url, headers=headers)
    return urllib.request.build_opener(ReleaseRedirectHandler()).open(request, timeout=timeout)


def open_asset(url, offset=0):
    if not allowed_download_url(url):
        raise ValueError("更新下载地址校验失败。")
    headers = {"User-Agent": "Aispace-Desktop-Updater", "Accept": "application/octet-stream",
               "Accept-Encoding": "identity"}
    if offset:
        headers["Range"] = f"bytes={offset}-"
    return _open_source(url, headers, timeout=15)


def release_info(data, current, *, channel="stable", target=None):
    _validate_channel(channel)
    target = platform_tag() if target is None else target
    if not isinstance(data, dict) or target not in PLATFORMS or data.get("platform") != target:
        raise ValueError("更新清单的平台信息不匹配。")
    version = data.get("version")
    latest = numeric_version(version)
    if latest is None:
        raise ValueError("更新清单中的版本号无效。")
    version = version.removeprefix("v")
    url, size, digest = data.get("download_url"), data.get("size_bytes"), data.get("sha256")
    if not allowed_download_url(url, channel=channel, version=version, target=target):
        raise ValueError("更新清单中的安装包地址无效。")
    if (type(size) is not int or not 0 < size <= MAX_INSTALLER_SIZE
            or not isinstance(digest, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", digest)):
        raise ValueError("更新清单缺少有效的安装包大小或 SHA-256。")
    notes, published_at = data.get("notes", ""), data.get("published_at", "")
    if not isinstance(notes, str) or not isinstance(published_at, str):
        raise ValueError("更新清单中的版本说明无效。")
    installed = numeric_version(current)
    status = "development" if installed is None else "available" if latest > installed else "current"
    messages = {"development": "当前为源码开发版，请按需下载安装包。",
                "available": "发现新版本，先看看这次更新了什么。",
                "current": "当前版本已是最新，或比最新正式版更新。"}
    downloadable = status in {"available", "development"}
    return {"status": status, "message": messages[status], "version": version,
            "tag": f"v{version}", "platform": target,
            "notes": notes[:50000] or "维护者暂未填写更新说明。", "published_at": published_at[:30],
            "asset_name": urlsplit(url).path.rsplit("/", 1)[1] if downloadable else None,
            "download_url": url if downloadable else None, "size": size if downloadable else None,
            "asset_sha256": digest.lower() if downloadable else None,
            "verified_download": downloadable, "download_kind": "full",
            "download_size": size if downloadable else None}


def fetch_release(current, *, channel="stable"):
    _validate_channel(channel)
    target = platform_tag()
    if target not in PLATFORMS:
        raise ValueError("当前平台不支持在线更新。")
    url = f"{RELEASES_URL}{channel}/{target}.json"
    headers = {"Accept": "application/json", "User-Agent": "Aispace-Desktop-Updater"}
    with _open_source(url, headers, timeout=12) as response:
        body = response.read(MAX_RELEASE_SIZE + 1)
    if len(body) > MAX_RELEASE_SIZE:
        raise ValueError("更新清单过大。")
    return release_info(json.loads(body), current, channel=channel, target=target)


class UpdateChecker:
    def __init__(self, current, cache_dir=None, install_dir=None, *, channel="stable"):
        _validate_channel(channel)
        self.channel = channel
        self.current = current
        self.lock = threading.RLock()
        self.worker = None
        self.cache_dir = Path(cache_dir).resolve() if cache_dir else None
        self.cancel = threading.Event()
        self.artifact = None
        self.install_dir = Path(install_dir).resolve() if install_dir else None
        self.last_attempt = -float("inf")
        preference = "preferences.json" if channel == "stable" else "preferences-test.json"
        self.policy = UpdatePolicy(self.cache_dir / preference if self.cache_dir else None)
        self.monitor_stop = threading.Event()
        self.monitor = None
        self.manual_notice = False
        self.result = {"status": "idle", "message": "检查新版后，可选择下载完整安装包。"}

    def state(self):
        with self.lock:
            status = self.result.get("status")
            notice = status in {"available", "downloaded", "download_error", "cancelled", "install_error"}
            if notice and not self.manual_notice:
                notice = not self.policy.suppressed(self.result.get("tag"), time.time())
            return {**self.result, "auto_check": self.policy.data["auto_check"],
                    "notification": bool(self.result.get("tag")) and (
                        notice or status in {"downloading", "verifying", "preparing", "installing"})}

    def configure(self, auto_check):
        if type(auto_check) is not bool:
            raise ValueError("自动检查更新设置应为开或关。")
        with self.lock:
            self.policy.save(auto_check=auto_check)

    def dismiss(self, tag, *, skip=False):
        with self.lock:
            allowed = {"available"} if skip else {"available", "downloaded", "download_error", "cancelled", "install_error"}
            if not tag or tag != self.result.get("tag") or self.result.get("status") not in allowed:
                raise ValueError("版本状态已变化，请刷新后再试。")
            self.policy.dismiss(tag, time.time(), skip=skip)
            self.manual_notice = False

    def start_monitor(self):
        """Native packaged app only. Loading/reloading the UI never duplicates timers."""
        with self.lock:
            if (not self.install_dir or numeric_version(self.current) is None
                    or self.monitor_stop.is_set() or (self.monitor and self.monitor.is_alive())):
                return
            self.monitor = threading.Thread(target=self._monitor, daemon=True)
            self.monitor.start()

    def _monitor(self):
        if self.monitor_stop.wait(15):
            return
        while not self.monitor_stop.is_set():
            self.check(automatic=True)
            if self.monitor_stop.wait(60):
                return

    def stop_monitor(self):
        self.monitor_stop.set()
        if self.monitor and self.monitor is not threading.current_thread():
            self.monitor.join(timeout=2)

    def check(self, *, automatic=False):
        with self.lock:
            if automatic and (self.monitor_stop.is_set() or not self.install_dir
                    or numeric_version(self.current) is None or not self.policy.due(time.time())
                    or self.artifact
                    or self.result.get("status") not in {"idle", "current", "empty", "error", "available", "unavailable"}
                    or (self.worker and self.worker.is_alive()) or time.monotonic() - self.last_attempt < 5):
                return False
            if self.result.get("status") in BUSY_STATES - {"checking"}:
                raise ValueError("更新正在处理中，请等待完成或取消下载。")
            if self.artifact:
                raise ValueError("新版已经下载，请安装或稍后继续。")
            if self.worker and self.worker.is_alive():
                return False
            if time.monotonic() - self.last_attempt < 5:
                raise ValueError("刚刚检查过，请稍等几秒再试。")
            self.last_attempt = time.monotonic()
            self.policy.save(last_check=time.time(), best_effort=True)
            self.manual_notice = not automatic
            self.result = {"status": "checking", "message": "正在检查新版…"}
            self.worker = threading.Thread(target=self.run, daemon=True)
            self.worker.start()
            return True

    def run(self):
        try:
            result = fetch_release(self.current, channel=self.channel)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                result = {"status": "empty", "message": "当前更新通道暂未提供此平台的安装包。"}
            else:
                result = {"status": "error", "message": "更新服务暂时不可用，请稍后重试。"}
        except (OSError, ValueError, TypeError, KeyError):
            result = {"status": "error", "message": "暂时无法检查更新，请稍后重试。"}
        with self.lock:
            self.result = {**result, "checked_at": time.time()}

    def download_url(self, tag):
        with self.lock:
            url = self.result.get("download_url")
            status = self.result.get("status")
            if (not tag or self.result.get("tag") != tag
                    or status not in {"available", "development", "download_error", "cancelled", "downloaded", "install_error"}
                    or not allowed_download_url(url, channel=self.channel,
                                                version=self.result.get("version"), target=platform_tag())):
                raise ValueError("版本信息已变化或安装包尚未就绪，请重新检查更新。")
            return url

    def download(self, tag):
        with self.lock:
            self.download_url(tag)
            if not self.cache_dir or not self.result.get("verified_download"):
                raise ValueError("更新下载目录或安装包校验信息不可用。")
            if self.worker and self.worker.is_alive():
                raise ValueError("更新正在处理中，请稍候。")
            if self.artifact:
                raise ValueError("新版已经下载，请打开下载目录或安装。")
            info = dict(self.result)
            self.manual_notice = True
            self.cancel.clear()
            self.result.update(status="downloading", message="正在下载新版，当前任务继续运行。",
                               downloaded_bytes=0, progress=0)
            self.worker = threading.Thread(target=self._download, args=(info,), daemon=True)
            self.worker.start()

    def cancel_download(self):
        with self.lock:
            if self.result.get("status") in {"downloading", "verifying"}:
                self.cancel.set()
                self.result["message"] = "正在取消下载，当前任务不受影响。"

    def _download(self, info):
        stage = None
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            selected = {**info, "sha256": info["asset_sha256"]}
            package = download_file(selected, self.cache_dir / "downloads", self.cancel, self._progress, open_asset)
            self._cancelled()
            if shutil.disk_usage(self.cache_dir).free < selected["size"] + 64 * 1024 ** 2:
                raise ValueError("安装暂存目录空间不足；下载缓存已保留。")
            stage = self.cache_dir / ("update-" + uuid.uuid4().hex)
            stage.mkdir()
            with self.lock:
                self.result.update(status="verifying", message="正在准备已校验的安装包…")
            installer = stage / selected["asset_name"]
            shutil.copyfile(package, installer)
            artifact = {"installer": str(installer), "sha256": selected["sha256"],
                        "size": selected["size"], "version": info["version"], "tag": info["tag"], "kind": "full"}
            with self.lock:
                self._cancelled()
                self.artifact = artifact
                self.result.update(status="downloaded", progress=100,
                                   message="新版安装包已下载并通过 SHA-256 校验。")
        except Exception as exc:
            if stage is not None:
                try:
                    (stage / info["asset_name"]).unlink(missing_ok=True)
                    stage.rmdir()
                except OSError:
                    pass
            cancelled = isinstance(exc, DownloadCancelled)
            with self.lock:
                self.artifact = None
                self.result.update(status="cancelled" if cancelled else "download_error",
                    message="下载已取消，可继续下载。" if cancelled else
                            str(exc) if isinstance(exc, ValueError) else
                            "下载未完成，已保留下载进度。请检查网络和磁盘空间后重试。")

    def _cancelled(self):
        if self.cancel.is_set():
            raise DownloadCancelled()

    def _progress(self, downloaded, size, resumed):
        with self.lock:
            self.result.update(downloaded_bytes=downloaded, download_size=size, resumed_bytes=resumed,
                               progress=min(99, int(downloaded * 100 / size)))

    def begin_install(self, tag):
        with self.lock:
            if platform_tag() != "windows-x64":
                raise ValueError("请打开下载目录，手动安装新版。")
            if (not tag or self.result.get("status") not in {"downloaded", "install_error"}
                    or not self.artifact or self.artifact["tag"] != tag or self.artifact["kind"] != "full"):
                raise ValueError("请先下载并校验当前版本，再确认安装。")
            installed, requested = numeric_version(self.current), numeric_version(self.artifact["version"])
            if installed is None or requested is None or requested <= installed:
                raise ValueError("只能安装高于当前版本的安装包。")
            self.result.update(status="preparing", message="正在准备安装并检查下载文件…")
            return dict(self.artifact)

    def install_status(self, status, message):
        with self.lock:
            self.result.update(status=status, message=message)
