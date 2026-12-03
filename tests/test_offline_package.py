"""离线外业包核心测试：打包选择、校验、整包收下/幂等、撤回条件、重置作废、
ZIP 内纯标准库脚本与 numpy 路径逐像素一致，以及 HTTP 路由冒烟。
"""
from __future__ import annotations

import base64
import hashlib
import json
import subprocess
import sys
import zipfile
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from terrain.offline_pkg import build_package_zip  # noqa: E402
from terrain.slope import compute_band_gray, slope_gray_full  # noqa: E402
from terrain.state import (  # noqa: E402
    OfflinePackageError,
    Coordinator,
    JobConfig,
    PKG_ACCEPTED,
    PKG_PENDING,
    PKG_VOID,
    PKG_WITHDRAWN,
)


def _small_cfg(**over) -> JobConfig:
    base = dict(rows=64, cols=64, band_rows=8, seed=20261203, default_delay_ms=0)
    base.update(over)
    return JobConfig(**base)


def _offline_payload(coordinator: Coordinator, job_id: str, pkg) -> dict:
    job = coordinator.get_job(job_id)
    bands = []
    for idx in pkg.band_indices:
        b = job.bands[idx]
        arr = compute_band_gray(job.elev, b.row_start, b.row_end,
                                cell_size_m=job.cfg.cell_size_m, vmax_deg=job.cfg.vmax_deg)
        raw = arr.tobytes()
        bands.append({
            "index": idx,
            "gray_b64": base64.b64encode(raw).decode("ascii"),
            "sha256": hashlib.sha256(raw).hexdigest(),
        })
    return {
        "format": "gsb-terrain-offline-result",
        "version": 1,
        "package_id": pkg.id,
        "job_id": job_id,
        "epoch": pkg.epoch,
        "bands": bands,
    }


def test_bundled_script_is_stdlib_only_and_matches_numpy(tmp_path):
    coord = Coordinator(tmp_path / "out")
    job = coord.create_job("t", _small_cfg(), initial_worker="w1")
    pkg = coord.create_offline_package("t", 8)  # 64 行 / 每带 8 行 = 8 带，全包
    assert pkg.band_indices == list(range(8))

    zip_bytes = build_package_zip(pkg, job)
    zpath = tmp_path / "pkg.zip"
    zpath.write_bytes(zip_bytes)
    extract = tmp_path / "pkg"
    extract.mkdir()
    with zipfile.ZipFile(zpath) as zf:
        names = zf.namelist()
        zf.extractall(extract)
    assert {"manifest.json", "elevation.bin", "compute_offline.py",
            "README-离线计算说明.txt"} <= set(names)

    script_text = (extract / "compute_offline.py").read_text(encoding="utf-8")
    assert "import numpy" not in script_text and "import PIL" not in script_text
    # 包内脚本必须与仓库里的独立脚本同源
    assert script_text == (ROOT / "terrain" / "offline_compute.py").read_text(encoding="utf-8")

    out = tmp_path / "result.json"
    proc = subprocess.run(
        [sys.executable, "-I", str(extract / "compute_offline.py"),
         "--pkg-dir", str(extract), "--out", str(out)],
        capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["package_id"] == pkg.id and payload["band_count"] == 8

    total_diff = 0
    for b in payload["bands"]:
        raw = base64.b64decode(b["gray_b64"], validate=True)
        got = np.frombuffer(raw, dtype=np.uint8).reshape(b["row_count"], 64)
        ref = compute_band_gray(job.elev, b["row_start"], b["row_end"])
        total_diff += int(np.count_nonzero(got != ref))
    assert total_diff == 0


def test_pack_rules_limit_count_and_insufficient(tmp_path):
    coord = Coordinator(tmp_path / "out")
    coord.create_job("big", _small_cfg(), initial_worker="w1")

    pkg = coord.create_offline_package("big", 3)
    assert pkg.status == PKG_PENDING and pkg.band_indices == [0, 1, 2]
    assert coord.get_job("big").bands[0].package_id == pkg.id
    assert coord.get_job("big").bands[0].owner.startswith("offline-pkg:")

    with pytest.raises(OfflinePackageError) as ei:
        coord.create_offline_package("big", 2)
    assert ei.value.code == "PACKAGE_ALREADY_PENDING"

    for bad in (0, 9, -1):
        with pytest.raises(OfflinePackageError) as ei2:
            coord.create_offline_package("big", bad)
        assert ei2.value.http_status == 422

    # 4 个行带的小任务要 8 个 → 不够；不生成包、分工不变
    coord.create_job("small", JobConfig(rows=32, cols=64, band_rows=8), initial_worker="solo")
    with pytest.raises(OfflinePackageError) as ei3:
        coord.create_offline_package("small", 8)
    assert ei3.value.code == "NOT_ENOUGH_UNSTARTED_BANDS"
    assert "只有 4 个" in ei3.value.message
    assert not [p for p in coord.packages.values() if p.job_id == "small"]
    small = coord.get_job("small")
    assert all(b.owner == "solo" and b.package_id is None and b.state == "claimed"
               for b in small.bands)

    # 恰好等于可派数可以打包
    pkg4 = coord.create_offline_package("small", 4)
    assert pkg4.band_indices == [0, 1, 2, 3]


def test_submit_accept_idempotent_then_publish(tmp_path):
    coord = Coordinator(tmp_path / "out")
    job = coord.create_job("t", _small_cfg(), initial_worker="w1")
    pkg = coord.create_offline_package("t", 3)
    payload = _offline_payload(coord, "t", pkg)

    res = coord.submit_offline_package("t", pkg.id, payload)
    assert res["accepted"] is True and res["idempotent"] is False and res["complete"] is False
    assert pkg.status == PKG_ACCEPTED and pkg.result_sha256

    # 同一份结果再传 → 幂等
    again = coord.submit_offline_package("t", pkg.id, payload)
    assert again["idempotent"] is True

    # 在线工作器完成剩余 5 带
    coord.register_worker("w1", "t", pid=1234)
    for _ in range(5):
        a = coord.claim_next("w1", "t")
        band = a["band"]
        assert band is not None
        b = job.bands[band["index"]]
        raw = compute_band_gray(job.elev, b.row_start, b.row_end).tobytes()
        out = coord.submit_result("t", b.index, "w1", raw)
        if out["complete"]:
            break
    assert job.published_at is not None
    assert np.array_equal(job.gray_array, slope_gray_full(job.elev))


def test_upload_format_errors_keep_package_pending(tmp_path):
    coord = Coordinator(tmp_path / "out")
    coord.create_job("t", _small_cfg(), initial_worker="w1")
    pkg = coord.create_offline_package("t", 2)
    payload = _offline_payload(coord, "t", pkg)

    bad_b64 = json.loads(json.dumps(payload))
    bad_b64["bands"][0]["gray_b64"] = "@@not-base64@@"
    with pytest.raises(OfflinePackageError) as ei:
        coord.submit_offline_package("t", pkg.id, bad_b64)
    assert ei.value.code == "RESULT_BAD_BASE64" and ei.value.http_status == 400

    incomplete = json.loads(json.dumps(payload))
    incomplete["bands"] = payload["bands"][:1]
    with pytest.raises(OfflinePackageError) as ei2:
        coord.submit_offline_package("t", pkg.id, incomplete)
    assert ei2.value.code == "PACKAGE_BANDS_INCOMPLETE"
    assert "缺少：#1" in ei2.value.message

    wrong_pid = json.loads(json.dumps(payload))
    wrong_pid["package_id"] = "op-other"
    with pytest.raises(OfflinePackageError) as ei3:
        coord.submit_offline_package("t", pkg.id, wrong_pid)
    assert ei3.value.code == "PACKAGE_ID_MISMATCH"

    assert coord.get_offline_package(pkg.id).status == PKG_PENDING


def test_withdraw_gating_and_late_submission_void(tmp_path):
    coord = Coordinator(tmp_path / "out")
    coord.create_job("t", _small_cfg(), initial_worker="w1")
    pkg = coord.create_offline_package("t", 2)
    payload = _offline_payload(coord, "t", pkg)

    with pytest.raises(OfflinePackageError) as ei:
        coord.withdraw_offline_package("t", pkg.id)
    assert ei.value.code == "NO_ONLINE_WORKER" and ei.value.http_status == 409
    assert pkg.status == PKG_PENDING

    coord.register_worker("w1", "t", pid=4321)
    wd = coord.withdraw_offline_package("t", pkg.id)
    assert wd["target"] == "w1" and wd["reclaimed"] == [0, 1]
    assert pkg.status == PKG_WITHDRAWN and pkg.reclaim_worker == "w1"
    job = coord.get_job("t")
    assert all(b.owner == "w1" and b.package_id is None for b in job.bands[:2])

    with pytest.raises(OfflinePackageError) as ei2:
        coord.submit_offline_package("t", pkg.id, payload)
    assert ei2.value.code == "PACKAGE_WITHDRAWN"

    # 重复撤回幂等
    again = coord.withdraw_offline_package("t", pkg.id)
    assert again["idempotent"] is True


def test_reset_voids_old_package(tmp_path):
    coord = Coordinator(tmp_path / "out")
    cfg = _small_cfg()
    coord.create_job("t", cfg, initial_worker="w1")
    pkg = coord.create_offline_package("t", 2)
    payload = _offline_payload(coord, "t", pkg)

    coord.create_job("t", cfg, initial_worker="w1", replace=True)
    assert pkg.status == PKG_VOID and pkg.voided_at is not None
    with pytest.raises(OfflinePackageError) as ei:
        coord.submit_offline_package("t", pkg.id, payload)
    assert ei.value.code == "PACKAGE_VOID"


def test_http_routes_pack_and_download(tmp_path, monkeypatch):
    # 让 Web 全局协调器使用临时输出目录
    monkeypatch.setenv("OUTPUT_DIR", str(tmp_path / "webout"))
    from fastapi.testclient import TestClient
    from terrain.web.app import app

    with TestClient(app) as client:
        html = client.get("/")
        assert html.status_code == 200 and "离线外业包" in html.text
        js = client.get("/static/app.js")
        assert js.status_code == 200 and "offline-packages" in js.text

        jid = f"pytest-http-{np.random.randint(1 << 30)}"
        assert client.post("/api/jobs", json={"id": jid, "rows": 64, "cols": 64,
                                              "band_rows": 8}).status_code == 200
        r = client.post(f"/api/jobs/{jid}/offline-packages", json={"count": 2})
        assert r.status_code == 201, r.text
        pkg = r.json()["package"]
        assert pkg["band_indices"] == [0, 1]

        assert client.post(f"/api/jobs/{jid}/offline-packages", json={"count": 0}).status_code == 422
        assert client.post(f"/api/jobs/{jid}/offline-packages", json={"count": 9}).status_code == 422
        r2 = client.post(f"/api/jobs/{jid}/offline-packages", json={"count": 1})
        assert r2.status_code == 409 and r2.json()["code"] == "PACKAGE_ALREADY_PENDING"

        zr = client.get(pkg["download_url"])
        assert zr.status_code == 200 and zr.headers["content-type"] == "application/zip"
        with zipfile.ZipFile(__import__("io").BytesIO(zr.content)) as zf:
            assert "compute_offline.py" in zf.namelist()

        wd = client.post(pkg["withdraw_url"])
        assert wd.status_code == 409 and wd.json()["code"] == "NO_ONLINE_WORKER"
