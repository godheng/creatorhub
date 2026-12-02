"""Exercise the self-hosted OTA contract without contacting production."""
import hashlib
import io
import json
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request

import pytest

from desktop import updates


PAYLOAD = b"simulated installer"


def manifest(*, target="windows-x64", version="0.6.1.13", channel="stable"):
    filename = (f"aispace-Setup-{version}-{target}.exe" if target == "windows-x64"
                else f"AiSpaceKit-Setup-{version}-{target}.dmg")
    return {
        "platform": target,
        "version": version,
        "download_url": f"{updates.RELEASES_URL}{channel}/packages/{version}/{filename}",
        "size_bytes": len(PAYLOAD),
        "sha256": hashlib.sha256(PAYLOAD).hexdigest(),
        "notes": "测试版本",
    }


def test_release_info_accepts_full_packages_only():
    source = manifest()
    source.update(delta_asset={"download_url": "https://untrusted.invalid/patch.zip"},
                  download_kind="delta", manifest_asset={"path": "/patch/"})
    result = updates.release_info(source, "0.6.1.12", target="windows-x64")
    assert (result["status"], result["tag"], result["download_kind"]) == ("available", "v0.6.1.13", "full")
    assert "delta_asset" not in result and "manifest_asset" not in result
    assert result["download_url"] == source["download_url"]
    assert result["asset_sha256"] == source["sha256"]
    already = updates.release_info(source, "0.6.1.13", target="windows-x64")
    assert already["status"] == "current"
    assert not already["download_url"]
    assert updates.release_info(source, "0.6.1.14", target="windows-x64")["status"] == "current"


@pytest.mark.parametrize("target", ["macos-arm64", "macos-x86_64"])
def test_release_info_accepts_matching_macos_artifact(target):
    result = updates.release_info(manifest(target=target, channel="test"), "0.6.1.12",
                                  channel="test", target=target)
    assert result["status"] == "available"
    assert result["asset_name"].endswith(f"-{target}.dmg")


@pytest.mark.parametrize("changes", [
    {"platform": "macos-arm64"}, {"version": "latest"}, {"sha256": "bad"}, {"size_bytes": True},
    {"size_bytes": 0}, {"size_bytes": updates.MAX_INSTALLER_SIZE + 1}, {"notes": []},
    {"download_url": "https://github.com/releases/setup.exe"},
    {"download_url": "https://updates.aispacekit.com/ota/health.txt"},
    {"download_url": "https://updates.aispacekit.com/ota/test/packages/0.6.1.13/aispace-Setup-0.6.1.13-windows-x64.exe"},
])
def test_release_info_rejects_mismatched_package(changes):
    with pytest.raises(ValueError):
        updates.release_info({**manifest(), **changes}, "0.6.1.12", target="windows-x64")


@pytest.mark.parametrize("transform", [
    lambda url: url.replace("https:", "http:"),
    lambda url: url.replace("updates.aispacekit.com", "updates.aispacekit.com.evil.invalid"),
    lambda url: url.replace("updates.aispacekit.com", "name@updates.aispacekit.com"),
    lambda url: url.replace("updates.aispacekit.com", "updates.aispacekit.com:8080"),
    lambda url: url.replace("/packages/", "/packages/../packages/"),
    lambda url: url.replace("/packages/", "/%70ackages/"),
    lambda url: url + "?unexpected",
    lambda url: url + "#",
])
def test_download_url_rejects_outside_canonical_namespace(transform):
    assert not updates.allowed_download_url(transform(manifest()["download_url"]))


def test_redirects_stay_at_the_selected_resource():
    handler = updates.ReleaseRedirectHandler()
    original = manifest()["download_url"]
    for bad in (original.replace("/stable/", "/test/"),
                original.replace("updates.aispacekit.com", "other.invalid"),
                original.replace("/packages/", "/unknown/")):
        with pytest.raises(ValueError, match="跳转"):
            handler.redirect_request(Request(original), None, 302, "", {}, bad)


def test_fetch_release_reads_only_selected_manifest(monkeypatch):
    source = manifest(channel="test")
    monkeypatch.setattr(updates, "platform_tag", lambda: "windows-x64")
    calls = []

    def open_source(url, headers, *, timeout):
        calls.append(url)
        assert headers["Accept"] == "application/json" and timeout == 12
        return io.BytesIO(json.dumps(source).encode())

    monkeypatch.setattr(updates, "_open_source", open_source)
    assert updates.fetch_release("0.6.1.12", channel="test")["download_kind"] == "full"
    assert calls == [updates.RELEASES_URL + "test/windows-x64.json"]


def test_404_and_invalid_manifest_remain_nonfatal(monkeypatch):
    updater = updates.UpdateChecker("0.6.1.12")

    def missing(*args, **kwargs):
        raise HTTPError(updates.RELEASES_URL, 404, "Not Found", None, None)

    monkeypatch.setattr(updates, "fetch_release", missing)
    updater.run()
    assert updater.state()["status"] == "empty" and not updater.state()["notification"]

    def invalid(*args, **kwargs):
        raise ValueError("invalid manifest")

    monkeypatch.setattr(updates, "fetch_release", invalid)
    updater.run()
    assert updater.state()["status"] == "error" and not updater.state()["notification"]


@pytest.mark.parametrize("correct_digest", [True, False])
def test_background_check_separates_download_and_install(tmp_path, monkeypatch, correct_digest):
    source = manifest(channel="test")
    if not correct_digest:
        source["sha256"] = "0" * 64
    monkeypatch.setattr(updates, "platform_tag", lambda: "windows-x64")
    manifest_requests, asset_requests = [], []

    def fetch(current, *, channel):
        manifest_requests.append(channel)
        return updates.release_info(source, current, channel=channel, target="windows-x64")

    def asset(url, offset=0):
        asset_requests.append(url)
        response = io.BytesIO(PAYLOAD)
        response.status = 200
        response.headers = {"Content-Length": str(len(PAYLOAD))}
        return response

    monkeypatch.setattr(updates, "fetch_release", fetch)
    monkeypatch.setattr(updates, "open_asset", asset)
    updater = updates.UpdateChecker("0.6.1.12", tmp_path / "updates", tmp_path / "installed",
                                    channel="test")
    assert updater.check(automatic=True)
    updater.worker.join(3)
    assert manifest_requests == ["test"]
    assert not asset_requests and updater.state()["notification"]
    assert not updater.check(automatic=True)
    with pytest.raises(ValueError, match="先下载"):
        updater.begin_install("v0.6.1.13")

    updater.download("v0.6.1.13")
    updater.worker.join(3)
    assert asset_requests == [source["download_url"]]
    state = updater.state()
    if not correct_digest:
        assert state["status"] == "download_error"
        assert "完整性校验失败" in state["message"]
        assert updater.artifact is None
        with pytest.raises(ValueError, match="先下载"):
            updater.begin_install("v0.6.1.13")
        return
    assert state["status"] == "downloaded"
    result = updater.begin_install("v0.6.1.13")
    assert result["kind"] == "full"
    assert Path(result["installer"]).read_bytes() == PAYLOAD
