import json
from io import BytesIO
from pathlib import Path
import shutil
from unittest.mock import Mock

import pytest
import yaml

from desktop import controller, launcher, updates
from desktop.bundle_config import ai_video_data
from desktop.build_ota_feed import build_ota_feed
from desktop.update_helper import read_request, verify_installer


def test_ai_video_bundle_resources_preserve_upgrade_configuration(tmp_path, monkeypatch):
    from app.services import ai_video

    resources = tmp_path / "installed"
    resources.mkdir()
    shutil.copy2(launcher.ROOT / "config.example.yaml", resources)
    for source, directory in ai_video_data(launcher.ROOT):
        target = resources / directory
        target.mkdir(exist_ok=True)
        shutil.copy2(source, target)
    assert (resources / "guide/ai-video-phase1.md").is_file()
    example = resources / "video-prompt-templates.example.yaml"
    monkeypatch.setattr(launcher, "resources", lambda: resources)
    home = tmp_path / "user-data"
    launcher.prepare_home(home)
    config = home / "config.yaml"
    monkeypatch.setenv("CREATORHUB_CONFIG_PATH", str(config))
    assert ai_video.settings().mode == "commercial"
    assert ai_video.settings().video_model == "off"
    assert (home / "video-prompt-templates.yaml").read_bytes() == example.read_bytes()
    config.write_text("ai_video:\n  mode: commercial\n  template_path: custom.yaml\n", encoding="utf-8")
    custom = home / "custom.yaml"
    shutil.copy2(example, custom)
    before = config.read_bytes(), custom.read_bytes()
    launcher.prepare_home(home)
    assert (config.read_bytes(), custom.read_bytes()) == before
    assert ai_video.settings().mode == "commercial"
    for mode in ("text_to_video", "image_to_video"):
        version, template = ai_video.read_template(ai_video.settings(), mode)
        assert version and template


@pytest.mark.parametrize("ai_video_config,expected_mode", [
    ("", "commercial"),
    ("ai_video:\n  mode: off  # 授权服务上线并配置正式报价后设 commercial。\n"
     "  optimizer: assistant\n  assistant_vision: false\n  template_path: video-prompt-templates.yaml\n", "commercial"),
    ("ai_video:\n  mode: off  # 用户关闭\n", "off"),
    ("ai_video:\n  mode: test\n  optimizer: mock\n", "test"),
])
def test_ai_video_startup_migrates_old_defaults_without_overwriting_preferences(tmp_path, ai_video_config, expected_mode):
    config = tmp_path / "config.yaml"
    other_settings = "# 用户自定义配置\nserver:\n  port: 8109\n"
    before = (other_settings + ai_video_config).encode("utf-8")
    config.write_bytes(before)

    launcher.prepare_home(tmp_path)
    migrated = config.read_bytes()
    parsed = yaml.safe_load(migrated)
    assert parsed["server"] == {"port": 8109}
    assert migrated.startswith(other_settings.encode("utf-8"))
    expected_value = False if expected_mode == "off" else expected_mode
    assert parsed["ai_video"]["mode"] == expected_value
    template = tmp_path / "video-prompt-templates.yaml"
    if expected_mode == "commercial":
        assert template.is_file()
        user_template = b'version: my-edit\ntext_to_video: my prompt\nimage_to_video: my image prompt\n'
        template.write_bytes(user_template)
        launcher.prepare_home(tmp_path)
        assert config.read_bytes() == migrated and template.read_bytes() == user_template
    else:
        assert migrated == before and not template.exists()


def test_ota_full_flow(tmp_path, monkeypatch):
    resources = tmp_path / "resources"
    resources.mkdir()
    (resources / "build-runtime.json").write_text('{"update_channel":"test"}', encoding="utf-8")
    monkeypatch.setattr(controller, "resources", lambda: resources)
    monkeypatch.setattr(controller, "version", lambda: "0.6.1.11")
    home = tmp_path / "user-data"
    app = controller.Controller(home)
    assert app.updates.channel == "test"

    content = b"windows installer fixture"
    asset_name = "aispace-Setup-0.6.1.12-windows-x64.exe"
    url = "https://updates.aispacekit.com/ota/test/packages/0.6.1.12/" + asset_name
    source = tmp_path / asset_name
    source.write_bytes(content)
    feed = build_ota_feed("test", "windows-x64", "0.6.1.12", source, tmp_path / "feed")
    tag = "v0.6.1.12"
    fetched, downloaded = [], []

    def fetch(version, channel="stable"):
        fetched.append((version, channel))
        return updates.release_info(json.loads(feed.read_text(encoding="utf-8")),
                                    version, channel=channel, target="windows-x64")

    def download(address, offset=0):
        downloaded.append((address, offset))
        response = BytesIO(content)
        response.status = 200
        response.headers = {"Content-Length": str(len(content))}
        return response

    monkeypatch.setattr(updates, "fetch_release", fetch)
    monkeypatch.setattr(updates, "open_asset", download)

    app.action("check_updates", {})
    app.updates.worker.join(timeout=5)
    assert fetched == [("0.6.1.11", "test")]
    assert app.state()["updates"]["status"] == "available"
    assert downloaded == []
    with pytest.raises(ValueError, match="确认下载"):
        app.action("prepare_update", {"tag": tag})
    assert downloaded == []

    app.action("prepare_update", {"tag": tag, "confirmed": True})
    app.updates.worker.join(timeout=5)
    assert downloaded == [(url, 0)]
    assert app.state()["updates"]["status"] == "downloaded"
    with pytest.raises(ValueError, match="确认停止任务"):
        app.action("install_update", {"tag": tag})
    assert app.state()["updates"]["status"] == "downloaded"

    launch_folder = Mock()
    monkeypatch.setattr(controller, "open_folder", launch_folder)
    with pytest.raises(ValueError, match="已校验"):
        app.action("open_update_folder", {"tag": "v0.6.1.99"})
    app.action("open_update_folder", {"tag": tag, "path": str(tmp_path)})
    assert launch_folder.call_args.args[0] == Path(app.updates.artifact["installer"]).parent
    artifact = app.updates.begin_install(tag)
    installed_dir = tmp_path / "current-app"
    runtime = installed_dir / "_internal"
    runtime.mkdir(parents=True)
    (runtime / "desktop-version.txt").write_text("0.6.1.11", encoding="utf-8")
    (installed_dir / "aispace.exe").write_bytes(b"existing app fixture")
    request = Path(artifact["installer"]).parent / "request.json"
    request.write_text(json.dumps({**artifact, "schema": 1, "home": str(home),
                                   "install_dir": str(installed_dir), "parent_pid": 123}),
                       encoding="utf-8")
    info = read_request(request)
    verify_installer(info)
    assert info["kind"] == "full"
    assert info["installer"].read_bytes() == content
