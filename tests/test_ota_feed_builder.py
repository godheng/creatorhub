import hashlib
import json
from pathlib import Path

import pytest

from desktop.build_ota_feed import build_ota_feed


@pytest.fixture
def ota_dir(tmp_path_factory):
    return tmp_path_factory.mktemp("ota")


@pytest.mark.parametrize(("channel", "platform", "filename"), [
    ("test", "windows-x64", "aispace-Setup-1.2.3.4-windows-x64.exe"),
    ("stable", "macos-arm64", "AiSpaceKit-Setup-1.2.3.4-macos-arm64.dmg"),
    ("stable", "macos-x86_64", "AiSpaceKit-Setup-1.2.3.4-macos-x86_64.dmg"),
])
def test_ota_feed_matches_installer(ota_dir, channel, platform, filename):
    package = ota_dir / filename
    contents = b"installer fixture" * 70000
    package.write_bytes(contents)
    output = ota_dir / "feed"

    result = build_ota_feed(channel, platform, "1.2.3.4", package, output, "中文更新说明")

    assert result == output / channel / f"{platform}.json"
    assert json.loads(result.read_text(encoding="utf-8")) == {
        "platform": platform,
        "version": "1.2.3.4",
        "download_url": f"https://updates.aispacekit.com/ota/{channel}/packages/1.2.3.4/{filename}",
        "size_bytes": len(contents),
        "sha256": hashlib.sha256(contents).hexdigest(),
        "notes": "中文更新说明",
    }


@pytest.mark.parametrize(("channel", "platform", "version", "filename", "error"), [
    ("../stable", "windows-x64", "1.2.3", "aispace-Setup-1.2.3-windows-x64.exe", "更新渠道"),
    ("test", "../windows-x64", "1.2.3", "aispace-Setup-1.2.3-windows-x64.exe", "发布平台"),
    ("test", "windows-x64", "v1.2.3", "aispace-Setup-v1.2.3-windows-x64.exe", "版本号"),
    ("test", "windows-x64", "1.2.3", "aispace-Setup-1.2.4-windows-x64.exe", "安装包名称"),
    ("test", "macos-x86_64", "1.2.3", "AiSpaceKit-Setup-1.2.3-macos-arm64.dmg", "安装包名称"),
    ("stable", "macos-arm64", "1.2.3", "CreatorHub-UNTESTED-1.2.3-macos-arm64.dmg", "安装包名称"),
])
def test_invalid_package_does_not_create_feed(ota_dir, channel, platform, version, filename, error):
    package = ota_dir / filename
    package.write_bytes(b"installer fixture")
    output = ota_dir / "feed"

    with pytest.raises(ValueError, match=error):
        build_ota_feed(channel, platform, version, package, output)

    assert not output.exists()


def test_failed_replace_preserves_previous_feed(ota_dir, monkeypatch):
    package = ota_dir / "aispace-Setup-1.2.3-windows-x64.exe"
    package.write_bytes(b"installer fixture")
    output = ota_dir / "feed"
    target = build_ota_feed("stable", "windows-x64", "1.2.3", package, output)
    prior = target.read_bytes()

    def fail_replace(self, destination):
        raise OSError("replacement failed")

    monkeypatch.setattr(Path, "replace", fail_replace)
    with pytest.raises(OSError, match="replacement failed"):
        build_ota_feed("stable", "windows-x64", "1.2.3", package, output, "new notes")

    assert target.read_bytes() == prior
    assert list(target.parent.iterdir()) == [target]
