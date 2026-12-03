"""Desktop-only retrieval and verification of managed AI video files."""
import hashlib
import os
from pathlib import Path
import re
import subprocess
from urllib.parse import urlsplit

import httpx

from app.runtime_tools import find_ffmpeg


class DeliveryPending(RuntimeError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def verify_https(url):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise DeliveryPending("download", "成片地址不可用，等待重新查询原任务")


def download(url, target):
    """Download from the upstream address without sending service credentials."""
    partial = target.with_suffix(".part")
    with httpx.Client(timeout=30, follow_redirects=False, trust_env=False) as client:
        for _ in range(5):
            verify_https(url)
            with client.stream("GET", url, headers={"Accept-Encoding": "identity"}) as response:
                if response.is_redirect and response.next_request:
                    url = str(response.next_request.url)
                    continue
                response.raise_for_status()
                total = 0
                with partial.open("wb") as stream:
                    for block in response.iter_bytes(1024 * 1024):
                        total += len(block)
                        if total > 512 * 1024 * 1024:
                            raise DeliveryPending("download", "成片超出本机下载大小限制，等待核对")
                        stream.write(block)
                partial.replace(target)
                return
    raise DeliveryPending("download", "成片地址跳转异常，等待重新查询原任务")


def ffmpeg_run(executable, args, timeout):
    try:
        return subprocess.run([executable, "-hide_banner", "-nostdin", *args],
                              capture_output=True, timeout=timeout,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise DeliveryPending("validation_pending", "本机校验程序暂时不可用，恢复后继续") from exc


def media_info(executable, path, duration, *, native=False):
    with path.open("rb") as stream:
        if stream.read(12)[4:8] != b"ftyp":
            return None
    result = ffmpeg_run(executable, ["-xerror", "-i", str(path), "-map", "0:v:0",
                                     "-an", "-vf", "showinfo", "-f", "null", "-"], 120)
    report = result.stderr.decode("utf-8", errors="replace")
    if result.returncode:
        temporary = ("permission denied", "resource temporarily unavailable", "input/output error",
                     "cannot allocate memory", "too many open files", "sharing violation")
        corrupt = ("invalid data", "moov atom not found", "error while decoding", "corrupt decoded frame",
                   "matches no streams", "invalid nal", "error submitting packet", "partial file")
        if any(item in report.lower() for item in temporary) or not any(item in report.lower() for item in corrupt):
            raise DeliveryPending("validation_pending", "本机暂时无法校验成片，恢复后继续")
        return None

    frames = re.findall(r" n:\s*\d+.*?pts_time:([-\d.]+).*?fmt:(\w+).*?sar:(\d+)/(\d+).*?s:(\d+)x(\d+)", report)
    container = re.search(r"Duration: (\d+):(\d+):([\d.]+), start: ([-\d.]+)", report)
    if not frames or not container:
        return None
    seconds = int(container[1]) * 3600 + int(container[2]) * 60 + float(container[3])
    if abs(seconds - duration) > .12 or float(frames[-1][0]) - float(frames[0][0]) < duration - .16:
        return None
    sizes = {(int(w), int(h), int(n), int(d)) for _, _, n, d, w, h in frames}
    if len(sizes) != 1:
        return None
    w, h, n, d = sizes.pop()
    if h != 1920 or (w not in (1080, 1088) if native else w != 1080):
        return None
    declared_sar = n != 0
    if native and n == 0 and d == 1:
        n = 1  # Unspecified SAR defaults to square pixels for native input.
    if not n or not d or (w * n * 16 != h * d * 9 and not (native and w == 1088 and n == d)):
        return None
    compatible = (declared_sar and "Video: h264" in report and
                  all(fmt in ("yuv420p", "yuvj420p") for _, fmt, *_ in frames))
    return w, h, compatible


def verify_and_save(source: Path, target: Path, duration: int):
    executable = find_ffmpeg()
    if not executable:
        raise DeliveryPending("validation_pending", "本机 FFmpeg 暂时不可用，恢复后继续")
    before = media_info(executable, source, duration, native=True)
    if not before:
        raise DeliveryPending("invalid_media", "原任务成片损坏或规格不符，等待核对")
    target.parent.mkdir(parents=True, exist_ok=True)
    staged = target.with_suffix(".saving.mp4")
    try:
        if before == (1080, 1920, True):
            # Copy in the destination directory before the atomic rename.
            with source.open("rb") as original, staged.open("wb") as output:
                while chunk := original.read(1024 * 1024):
                    output.write(chunk)
        else:
            result = ffmpeg_run(executable, ["-loglevel", "error", "-y", "-i", str(source),
                "-map", "0:v:0", "-map", "0:a:0?", "-map_metadata", "0", "-map_metadata:s:v:0", "0:s:v:0",
                "-vf", "scale=1080:1920,setsar=1", "-c:v", "libx264", "-preset", "veryfast",
                "-threads", "2", "-pix_fmt", "yuv420p", "-c:a", "aac", "-movflags", "+faststart+use_metadata_tags",
                str(staged)], 180)
            if result.returncode:
                raise DeliveryPending("validation_pending", "本机成片规范化暂未完成，恢复后继续")
        if media_info(executable, staged, duration) != (1080, 1920, True):
            raise DeliveryPending("invalid_media", "规范化成片校验未通过，等待核对")
        with staged.open("r+b") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
            os.fsync(stream.fileno())
        staged.replace(target)
        return digest
    finally:
        staged.unlink(missing_ok=True)
