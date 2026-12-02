"""Generate a local full-package feed for one OTA channel and platform."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import stat
import sys
from tempfile import NamedTemporaryFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.brand import PRODUCT_NAME
from desktop.release import version_key
from desktop.update_manifest import hash_file


OTA_URL = "https://updates.aispacekit.com/ota"
CHANNELS = ("stable", "test")
PACKAGE_NAMES = {
    "windows-x64": "aispace-Setup-{version}-windows-x64.exe",
    "macos-arm64": f"{PRODUCT_NAME}-Setup-{{version}}-macos-arm64.dmg",
    "macos-x86_64": f"{PRODUCT_NAME}-Setup-{{version}}-macos-x86_64.dmg",
}
MAX_PACKAGE_SIZE = 2 * 1024 ** 3
MAX_NOTES_LENGTH = 45000


def build_ota_feed(channel: str, platform: str, version: str, package: Path,
                   output_dir: Path, notes: str = "") -> Path:
    """Write <output_dir>/<channel>/<platform>.json after validating the package."""
    if channel not in CHANNELS:
        raise ValueError("更新渠道仅支持 stable 或 test。")
    if platform not in PACKAGE_NAMES:
        raise ValueError("发布平台仅支持 windows-x64、macos-arm64 或 macos-x86_64。")
    version_key(version)
    package = Path(package)
    expected_name = PACKAGE_NAMES[platform].format(version=version)
    if package.name != expected_name:
        raise ValueError(f"安装包名称与平台或版本不匹配，应为 {expected_name}。")
    if len(notes) > MAX_NOTES_LENGTH:
        raise ValueError(f"更新说明不能超过 {MAX_NOTES_LENGTH} 个字符。")

    before = package.stat()
    if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= MAX_PACKAGE_SIZE:
        raise ValueError("安装包必须是大小在 0 至 2 GiB 之间的非空文件。")
    sha256 = hash_file(package)
    after = package.stat()
    if ((before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
            != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)):
        raise ValueError("安装包在校验期间发生变化，请完成构建后重试。")

    feed = {
        "platform": platform,
        "version": version,
        "download_url": f"{OTA_URL}/{channel}/packages/{version}/{package.name}",
        "size_bytes": before.st_size,
        "sha256": sha256,
        "notes": notes,
    }
    target = Path(output_dir) / channel / f"{platform}.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=target.parent,
                                prefix=f".{target.name}.", suffix=".tmp", delete=False) as stream:
            temp = Path(stream.name)
            json.dump(feed, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        temp.replace(target)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)
    return target


def main() -> None:
    parser = argparse.ArgumentParser(description="按平台生成本地 OTA 完整安装包发布清单")
    parser.add_argument("--channel", choices=CHANNELS, required=True)
    parser.add_argument("--platform", choices=tuple(PACKAGE_NAMES), required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--package", required=True, type=Path)
    parser.add_argument("--output-dir", type=Path, default=ROOT / "dist" / "ota")
    parser.add_argument("--notes-file", type=Path, help="UTF-8 更新说明文件")
    args = parser.parse_args()
    try:
        notes = args.notes_file.read_text(encoding="utf-8-sig") if args.notes_file else ""
        target = build_ota_feed(args.channel, args.platform, args.version, args.package,
                                args.output_dir, notes)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(target)


if __name__ == "__main__":
    main()
