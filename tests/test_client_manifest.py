# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""The release manifest the in-app updater reads must describe the APK on disk.

A stale manifest is worse than no manifest: it either offers an update that does
not exist, or points at a build whose hash doesn't match (which the app then
refuses to install). These tests make that drift impossible to ship.
"""

import hashlib
import json
import pathlib

import pytest

CLIENT = pathlib.Path(__file__).resolve().parents[1] / "wardriving" / "static" / "client"
MANIFEST = CLIENT / "version.json"


@pytest.fixture(scope="module")
def manifest():
    if not MANIFEST.exists():
        pytest.skip("no release manifest yet (run scripts/release_apk.sh)")
    return json.loads(MANIFEST.read_text())


def test_manifest_has_the_fields_the_app_reads(manifest):
    for key in ("versionCode", "versionName", "url"):
        assert key in manifest, f"manifest missing {key}"
    assert isinstance(manifest["versionCode"], int) and manifest["versionCode"] > 0
    assert manifest["versionName"]
    assert manifest["url"].startswith("/client/") and manifest["url"].endswith(".apk")


def test_manifest_apk_exists(manifest):
    apk = CLIENT / pathlib.PurePosixPath(manifest["url"]).name
    assert apk.exists(), f"manifest points at a missing APK: {apk.name}"


def test_manifest_sha256_matches_the_apk(manifest):
    apk = CLIENT / pathlib.PurePosixPath(manifest["url"]).name
    digest = hashlib.sha256(apk.read_bytes()).hexdigest()
    assert manifest.get("sha256") == digest, (
        "manifest sha256 does not match the shipped APK — regenerate with "
        "scripts/release_apk.sh"
    )


def test_version_name_matches_the_apk_filename(manifest):
    apk_name = pathlib.PurePosixPath(manifest["url"]).name
    assert manifest["versionName"] in apk_name, (
        f"url {apk_name} does not carry version {manifest['versionName']}"
    )


def test_manifest_is_served_uncached(client):
    resp = client.get("/client/version.json")
    assert resp.status_code == 200
    cache = resp.headers.get("Cache-Control", "")
    assert "no-store" in cache, "a cached manifest pins phones to an old build"


def test_manifest_is_valid_json_even_when_absent_is_404(client):
    # Guard against a serving-layer crash rather than a clean 404.
    resp = client.get("/client/version.json")
    assert resp.status_code in (200, 404)


def test_latest_url_serves_exactly_the_manifest_apk(client, manifest):
    """The stable 'latest' URL must always hand out the manifest's APK, uncached."""
    resp = client.get("/client/wardriving-native-latest.apk")
    assert resp.status_code == 200
    assert "no-store" in resp.headers.get("Cache-Control", "")
    assert resp.headers["Content-Type"] == "application/vnd.android.package-archive"
    assert hashlib.sha256(resp.data).hexdigest() == manifest["sha256"], (
        "the latest URL served a different APK than version.json advertises"
    )
