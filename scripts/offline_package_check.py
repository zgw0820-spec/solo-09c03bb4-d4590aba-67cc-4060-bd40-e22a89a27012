#!/usr/bin/env python3
"""离线外业包端到端核对（断网电脑帮忙算坡度）。

一键自测（默认自己拉起一个隔离的 uvicorn + 真实工作器子进程）::

    python scripts/offline_package_check.py

也可以对着已在运行的服务跑::

    python scripts/offline_package_check.py --api http://127.0.0.1:8000

覆盖需求：

1. 出图页/API 填 1～8 行带数，从“从未开算”的行带打包 ZIP 下载
   （ZIP 内含 manifest / elevation.bin / 纯标准库 compute_offline.py / 说明）；
2. 行带不足 → 409 NOT_ENOUGH_UNSTARTED_BANDS 中文提示，且不生成包、原分工不变；
   count=0/9 → 422；
3. 每任务每轮最多一个待回传包（第二个 → 409 PACKAGE_ALREADY_PENDING）；
4. 用 ZIP 内命令在“断网模拟目录”（``python -I`` 隔离模式、无第三方包）算出
   结果，且其字节与 numpy 整图/行带路径逐像素一致；
5. 上传核对包号/行带齐全/Base64/长度/SHA-256；通过后整包一次收下；
   坏 Base64、长度错、缺带、多带、重复带、包号不符均被 400 拒绝且包仍待回传；
6. 同一份结果传两次只计一次（第二次 idempotent=true，accepted 事件仅一条）；
7. 包丢失可网页撤回：无在线工作器 → 409 NO_ONLINE_WORKER 且包保持 pending；
   有在线工作器 → 200 收回行带给该 worker；撤回后旧包迟交 → 409 PACKAGE_WITHDRAWN；
8. 重置后旧包迟交 → 409 PACKAGE_VOID；
9. 混合离线/在线结果齐套发布的 PNG 与单台整图逐像素一致（灰度 + 彩色，差异 0），
   撤回场景的行带由在线工作器重新计算且台账每行带恰好一次 start/done。

结构化报告：``output/offline-check/result-offline-<ts>.json`` 与
``latest-offline.json``；ZIP/结果/PNG/日志留在 ``output/offline-check/``。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path

import httpx
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from terrain.slope import colorize_gray, compute_band_gray, decode_png, slope_gray_full  # noqa: E402
from terrain.terrain import build_elevation  # noqa: E402

ART = ROOT / "output" / "offline-check"
SIM_ROOT = ART / "sim"
ART.mkdir(parents=True, exist_ok=True)
SIM_ROOT.mkdir(parents=True, exist_ok=True)


class Report:
    def __init__(self, mode: str):
        self.mode = mode
        self.checks: list[dict] = []
        self.started = time.time()

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.checks.append({"name": name, "ok": bool(ok), "detail": str(detail)})
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""), flush=True)
        return bool(ok)

    def summary(self) -> dict:
        passed = sum(1 for c in self.checks if c["ok"])
        return {
            "suite": "offline-package",
            "mode": self.mode,
            "elapsed_s": round(time.time() - self.started, 2),
            "passed": passed,
            "failed": len(self.checks) - passed,
            "checks": self.checks,
        }


def wait_until(pred, timeout: float = 90.0, interval: float = 0.5, label: str = ""):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            last = pred()
            if last is not None and last is not False:
                return last
        except Exception as exc:  # 轮询期间抖动
            last = exc
        time.sleep(interval)
    raise TimeoutError(f"等待超时：{label}（last={last!r}）")


def spawn_server(port: int, out_dir: Path) -> tuple[subprocess.Popen, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    log_path = ART / f"server-{port}.log"
    log_f = open(log_path, "wb")
    env = dict(os.environ)
    env["OUTPUT_DIR"] = str(out_dir)
    env["TERRAIN_SPAWN_API"] = f"http://127.0.0.1:{port}"
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONUNBUFFERED"] = "1"
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "terrain.web.app:app",
         "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(ROOT), env=env, stdout=log_f, stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
    )
    with httpx.Client(timeout=5.0, trust_env=False) as c:
        wait_until(lambda: c.get(f"http://127.0.0.1:{port}/api/health").status_code == 200,
                   timeout=60, label="测试服务启动")
    return proc, log_path


def spawn_worker(wid: str, job_id: str, api: str, tag: str) -> subprocess.Popen:
    log_path = ART / f"{tag}-{wid}.log"
    log_f = open(log_path, "wb")
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONUNBUFFERED"] = "1"
    proc = subprocess.Popen(
        [sys.executable, "-m", "terrain.worker", "--id", wid, "--api", api, "--job", job_id],
        cwd=str(ROOT), env=env, stdout=log_f, stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
    )
    return proc


def state_of(client: httpx.Client, api: str, jid: str) -> dict:
    r = client.get(f"{api}/api/jobs/{jid}/state")
    r.raise_for_status()
    return r.json()


def wait_registered(client: httpx.Client, api: str, jid: str, wid: str, timeout: float = 30):
    def pred():
        s = state_of(client, api, jid)
        w = next((x for x in s["workers"] if x["id"] == wid), None)
        return w and w.get("alive") and w
    return wait_until(pred, timeout=timeout, label=f"worker {wid} 注册")


def wait_published(client: httpx.Client, api: str, jid: str, timeout: float = 240) -> dict:
    return wait_until(
        lambda: state_of(client, api, jid).get("job", {}).get("published_at") and state_of(client, api, jid),
        timeout=timeout, interval=1.0, label=f"{jid} 发布",
    )


def expected_arrays(cfg: dict):
    elev = build_elevation(cfg["rows"], cfg["cols"], cfg["seed"])
    gray = slope_gray_full(elev, cell_size_m=cfg["cell_size_m"], vmax_deg=cfg["vmax_deg"])
    return elev, gray, colorize_gray(gray)


def simulate_offline(client: httpx.Client, api: str, pkg: dict, tag: str, rep: Report | None = None):
    """下载 ZIP → 解压到全新空目录 → 用包内 compute_offline.py（-I 隔离）算结果。"""
    pid = pkg["id"]
    r = client.get(pkg["download_url"])
    assert r.status_code == 200, f"下载包失败 {r.status_code}: {r.text[:200]}"
    zip_bytes = r.content
    work = SIM_ROOT / f"{tag}-{pid}"
    if work.exists():
        shutil.rmtree(work)
    pkg_dir = work / "extracted"
    pkg_dir.mkdir(parents=True)
    zip_path = work / "package.zip"
    zip_path.write_bytes(zip_bytes)
    with zipfile.ZipFile(zip_path) as zf:
        names = zf.namelist()
        zf.extractall(pkg_dir)
    (ART / f"{tag}-{pid}.zip").write_bytes(zip_bytes)

    out_json = work / "offline-result.json"
    proc = subprocess.run(
        [sys.executable, "-I", str(pkg_dir / "compute_offline.py"),
         "--pkg-dir", str(pkg_dir), "--out", str(out_json)],
        cwd=str(work), capture_output=True, text=True, timeout=180,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"包内 compute_offline.py 失败 rc={proc.returncode}\nSTDOUT:{proc.stdout[-800:]}\nSTDERR:{proc.stderr[-1200:]}")
    payload = json.loads(out_json.read_text(encoding="utf-8"))
    (ART / f"{tag}-{pid}.result.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    if rep is not None:
        rep.check(f"{tag} 离线包 ZIP 含 manifest/elevation/compute脚本/说明",
                  set(["manifest.json", "elevation.bin", "compute_offline.py"]) <= set(names)
                  and any(n.endswith(".txt") for n in names),
                  f"entries={names}")
        rep.check(f"{tag} 包内命令在 python -I 隔离模式（无第三方包）下算成功",
                  payload.get("format") == "gsb-terrain-offline-result" and payload.get("package_id") == pid,
                  proc.stdout.strip().splitlines()[-1] if proc.stdout else "")
    return payload, names


def offline_bytes_match_reference(payload: dict, cfg: dict, rep: Report, tag: str) -> int:
    """把离线结果每个行带与 numpy 行带函数逐像素比对，返回总差异像素。"""
    elev = build_elevation(cfg["rows"], cfg["cols"], cfg["seed"])
    total_diff = 0
    for b in payload["bands"]:
        raw = __import__("base64").b64decode(b["gray_b64"], validate=True)
        got = np.frombuffer(raw, dtype=np.uint8).reshape(b["row_count"], cfg["cols"])
        ref = compute_band_gray(elev, b["row_start"], b["row_end"],
                                cell_size_m=cfg["cell_size_m"], vmax_deg=cfg["vmax_deg"])
        total_diff += int(np.count_nonzero(got != ref))
    rep.check(f"{tag} 包内命令产出的行带字节与 numpy 路径逐像素一致", total_diff == 0,
              f"{payload.get('band_count')} 带总差异像素={total_diff}")
    return total_diff


def verify_pixels(client: httpx.Client, api: str, jid: str, rep: Report, tag: str) -> dict:
    s = state_of(client, api, jid)
    cfg = s["job"]["config"]
    gray_bytes = client.get(f"{api}/api/jobs/{jid}/slope.png").raise_for_status().content
    color_bytes = client.get(f"{api}/api/jobs/{jid}/slope-color.png").raise_for_status().content
    (ART / f"{tag}-{jid}-gray.png").write_bytes(gray_bytes)
    (ART / f"{tag}-{jid}-color.png").write_bytes(color_bytes)
    got_gray = decode_png(gray_bytes)
    got_rgb = decode_png(color_bytes)
    _, exp_gray, exp_rgb = expected_arrays(cfg)
    dg = int(np.count_nonzero(got_gray != exp_gray))
    dc = int(np.count_nonzero(got_rgb != exp_rgb))
    rep.check(f"{tag} 发布灰度 PNG 与单台整图逐像素一致",
              got_gray.shape == exp_gray.shape and dg == 0, f"差异像素={dg}")
    rep.check(f"{tag} 发布彩色 PNG 与参考色带逐像素一致",
              got_rgb.shape == exp_rgb.shape and dc == 0, f"差异像素={dc}")
    return s


def ledger_all_once(client: httpx.Client, api: str, jid: str, rep: Report, tag: str,
                     expected_worker: str | None = None, offline_indices: set[int] | None = None):
    events = client.get(f"{api}/api/jobs/{jid}/events").json()["events"]
    started: dict[int, list[str]] = {}
    done: dict[int, list[str]] = {}
    for e in events:
        if e["kind"] == "band_started":
            started.setdefault(int(e["band"]), []).append(e["worker"])
        elif e["kind"] == "band_done":
            done.setdefault(int(e["band"]), []).append(e["worker"])
    n = state_of(client, api, jid)["job"]["band_total"]
    offline_indices = offline_indices or set()
    online_idx = [i for i in range(n) if i not in offline_indices]
    ok = sorted(started) == online_idx and sorted(done) == online_idx and all(
        len(started[i]) == 1 and len(done[i]) == 1 and started[i] == done[i] for i in online_idx
    )
    detail = f"online bands={len(online_idx)} started={len(started)} done={len(done)}"
    if expected_worker:
        ok = ok and all(started[i][0] == expected_worker and done[i][0] == expected_worker
                        for i in online_idx)
        detail += f" worker={expected_worker}"
    rep.check(f"{tag} 在线行带各恰好一次 start/done 且归属同一工作器", ok, detail)
    rep.check(f"{tag} 离线包行带没有在线 band_started/band_done 台账（走整包收下）",
              all(i not in started and i not in done for i in offline_indices),
              f"offline={sorted(offline_indices)}")


def run_scenario_normal_return(client: httpx.Client, api: str, rep: Report, ts: int) -> None:
    print("\n=== 场景 A：正常回包 + 幂等 + 混合齐套像素 ===", flush=True)
    jid = f"off-ok-{ts}"
    wid = f"{jid}-w1"
    r = client.post(f"{api}/api/jobs", json={
        "id": jid, "rows": 512, "cols": 512, "band_rows": 8,
        "seed": 20261203, "default_delay_ms": 0, "initial_worker": wid,
    })
    r.raise_for_status()

    r = client.post(f"{api}/api/jobs/{jid}/offline-packages", json={"count": 4})
    rep.check("A 打包 count=4 返回 201", r.status_code == 201, f"status={r.status_code} body={r.text[:160]}")
    pkg = r.json().get("package", {})
    pid = pkg.get("id", "")
    rep.check("A 包号/状态/行带正确（[0,1,2,3]，pending）",
              pid.startswith("op-") and pkg.get("status") == "pending"
              and pkg.get("band_indices") == [0, 1, 2, 3] and pkg.get("count") == 4,
              f"pid={pid} bands={pkg.get('band_indices')}")
    rep.check("A 摘要含下载/上传/撤回 URL",
              all(k in pkg for k in ("download_url", "upload_url", "withdraw_url")))

    for bad, code_hint in ((0, 422), (9, 422)):
        rb = client.post(f"{api}/api/jobs/{jid}/offline-packages", json={"count": bad})
        rep.check(f"A 非法行带数 count={bad} 被 {code_hint} 拒绝", rb.status_code == code_hint,
                  f"status={rb.status_code}")

    r = client.post(f"{api}/api/jobs/{jid}/offline-packages", json={"count": 2})
    body = r.json() if r.content else {}
    rep.check("A 已有待回传包时再打包 → 409 PACKAGE_ALREADY_PENDING",
              r.status_code == 409 and body.get("code") == "PACKAGE_ALREADY_PENDING"
              and pid in body.get("detail", ""),
              f"status={r.status_code} code={body.get('code')}")

    payload, _names = simulate_offline(client, api, pkg, "A-normal", rep)
    s = state_of(client, api, jid)
    offline_bytes_match_reference(payload, s["job"]["config"], rep, "A-normal")

    # ---- 上传格式核对（全部应被拒，且包仍 pending）----
    def post_upload(obj):
        return client.post(pkg["upload_url"], json=obj)

    bad_pid = json.loads(json.dumps(payload)); bad_pid["package_id"] = "op-wrong-id"
    r = post_upload(bad_pid)
    rep.check("A 包号不符 → 400 PACKAGE_ID_MISMATCH",
              r.status_code == 400 and r.json().get("code") == "PACKAGE_ID_MISMATCH",
              f"{r.status_code} {r.json().get('code')}")

    bad_b64 = json.loads(json.dumps(payload))
    bad_b64["bands"] = [dict(payload["bands"][0], gray_b64="!!!not-base64!!!")]
    r = post_upload(bad_b64)
    rep.check("A 非法 Base64 → 400 RESULT_BAD_BASE64",
              r.status_code == 400 and r.json().get("code") == "RESULT_BAD_BASE64",
              f"{r.status_code} {r.json().get('code')}")

    bad_len = json.loads(json.dumps(payload))
    import base64 as _b64
    bad_len["bands"] = [dict(payload["bands"][0], gray_b64=_b64.b64encode(b"x" * 10).decode())]
    r = post_upload(bad_len)
    rep.check("A 数据长度不符 → 400 RESULT_BAD_LENGTH",
              r.status_code == 400 and r.json().get("code") == "RESULT_BAD_LENGTH",
              f"{r.status_code} {r.json().get('code')}")

    incomplete = json.loads(json.dumps(payload))
    incomplete["bands"] = payload["bands"][:2]
    r = post_upload(incomplete)
    bj = r.json()
    rep.check("A 行带不齐（缺 #2/#3）→ 400 PACKAGE_BANDS_INCOMPLETE",
              r.status_code == 400 and bj.get("code") == "PACKAGE_BANDS_INCOMPLETE"
              and "#2" in bj.get("detail", "") and "#3" in bj.get("detail", ""),
              f"{r.status_code} {bj.get('code')} {bj.get('detail','')[:100]}")

    extra = json.loads(json.dumps(payload))
    extra["bands"] = list(payload["bands"]) + [{
        "index": 4, "gray_b64": _b64.b64encode(b"\0" * (8 * 512)).decode(),
        "sha256": None}]
    r = post_upload(extra)
    rep.check("A 包含包外行带 #4 → 400 RESULT_BAND_NOT_IN_PACKAGE",
              r.status_code == 400 and r.json().get("code") == "RESULT_BAND_NOT_IN_PACKAGE",
              f"{r.status_code} {r.json().get('code')}")

    dup = json.loads(json.dumps(payload))
    dup["bands"] = [payload["bands"][0], payload["bands"][0]]
    r = post_upload(dup)
    rep.check("A 重复行带 → 400 RESULT_BAND_DUPLICATE",
              r.status_code == 400 and r.json().get("code") == "RESULT_BAND_DUPLICATE",
              f"{r.status_code} {r.json().get('code')}")

    s = state_of(client, api, jid)
    ps = next(p for p in s["offline_packages"] if p["id"] == pid)
    rep.check("A 所有非法上传后包仍为 pending、4 带仍锁定未完成",
              ps["status"] == "pending"
              and all(s["bands"][i]["state"] == "claimed" and s["bands"][i]["package_id"] == pid
                      for i in [0, 1, 2, 3])
              and s["job"]["band_done"] == 0,
              f"pkg={ps['status']} done={s['job']['band_done']}")

    # ---- 包仍待回传时，在线工作器先照常派工其余行带（并发不互斥）----
    proc = spawn_worker(wid, jid, api, f"A-{ts}")
    try:
        wait_registered(client, api, jid, wid)

        def outside_progress():
            s2 = state_of(client, api, jid)
            done_outside = [b["index"] for b in s2["bands"]
                            if b["state"] == "done" and b["index"] not in (0, 1, 2, 3)]
            pkg_now = next(p for p in s2["offline_packages"] if p["id"] == pid)
            locked_ok = all(s2["bands"][i]["state"] == "claimed"
                            and s2["bands"][i]["package_id"] == pid for i in (0, 1, 2, 3))
            return len(done_outside) >= 3 and pkg_now["status"] == "pending" and locked_ok and done_outside or False

        progressed = wait_until(outside_progress, timeout=60, interval=0.5,
                                label="包待回传期间在线完成 ≥3 个其余行带")
        rep.check("A 包待回传期间其余行带照常派工：在线已完成 ≥3 带，包内 4 带仍锁定",
                  bool(progressed), f"样例完成带={progressed if isinstance(progressed, list) else progressed}")

        # ---- 合法整包上传（与在线计算并发；上传后整包一次收下）----
        r = post_upload(payload)
        up = r.json()
        rep.check("A 合法结果整包收下 200（非幂等）",
                  r.status_code == 200 and up.get("accepted") is True and up.get("idempotent") is False
                  and up.get("bands") == [0, 1, 2, 3],
                  f"{r.status_code} {up}")

        r = post_upload(payload)
        dup_up = r.json()
        rep.check("A 同一份结果传两次只计一次（idempotent=true）",
                  r.status_code == 200 and dup_up.get("idempotent") is True and dup_up.get("accepted") is True,
                  f"{r.status_code} idempotent={dup_up.get('idempotent')}")

        s = state_of(client, api, jid)
        ps = next(p for p in s["offline_packages"] if p["id"] == pid)
        evs = client.get(f"{api}/api/jobs/{jid}/events").json()["events"]
        n_accept = sum(1 for e in evs if e["kind"] == "offline_package_accepted" and e.get("package") == pid)
        n_dup = sum(1 for e in evs if e["kind"] == "offline_upload_duplicate" and e.get("package") == pid)
        rep.check("A 包状态 accepted 且行带 done/owner 为离线包",
                  ps["status"] == "accepted" and bool(ps.get("result_sha256"))
                  and all(s["bands"][i]["state"] == "done"
                          and s["bands"][i]["owner"] == f"offline-pkg:{pid}" for i in [0, 1, 2, 3]),
                  f"status={ps['status']} hash={str(ps.get('result_sha256'))[:12]} done={s['job']['band_done']}")
        rep.check("A 收下事件仅 1 条、重复事件 1 条（只计一次）", n_accept == 1 and n_dup == 1,
                  f"accepted={n_accept} duplicate={n_dup}")

        # ---- 离线 4 带 + 在线 60 带齐套，发布并核对 ----
        pub = wait_published(client, api, jid, timeout=240)
        rep.check("A 离线 4 带 + 在线 60 带齐套后发布", bool(pub["job"]["published_at"]),
                  f"耗时 {pub['job']['duration_s']}s")
        verify_pixels(client, api, jid, rep, "A-normal")
        ledger_all_once(client, api, jid, rep, "A-normal", expected_worker=wid,
                         offline_indices={0, 1, 2, 3})
        evs = client.get(f"{api}/api/jobs/{jid}/events").json()["events"]
        pub_ev = next(e for e in evs if e["kind"] == "job_published")
        rep.check("A 发布事件参与方同时包含在线工作器与离线包",
                  wid in pub_ev.get("workers", [])
                  and any(str(w).startswith("offline-pkg:") for w in pub_ev.get("workers", [])),
                  f"workers={pub_ev.get('workers')}")
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()


def run_scenario_withdraw_late(client: httpx.Client, api: str, rep: Report, ts: int) -> None:
    print("\n=== 场景 B：有在线工作器时撤回 → 行带收回 → 旧包迟交作废 ===", flush=True)
    jid = f"off-wd-{ts}"
    wid = f"{jid}-w1"
    client.post(f"{api}/api/jobs", json={
        "id": jid, "rows": 512, "cols": 512, "band_rows": 8,
        "seed": 20261203, "default_delay_ms": 0, "initial_worker": wid,
    }).raise_for_status()

    pkg = client.post(f"{api}/api/jobs/{jid}/offline-packages", json={"count": 3}).json()["package"]
    pid = pkg["id"]
    payload, _ = simulate_offline(client, api, pkg, "B-withdraw", rep)

    proc = spawn_worker(wid, jid, api, f"B-{ts}")
    try:
        wait_registered(client, api, jid, wid)
        # 给工作器一个注册后领工的节拍，但撤回只改 claimed 包带，无竞态风险
        time.sleep(0.8)
        r = client.post(pkg["withdraw_url"])
        wd = r.json() if r.content else {}
        rep.check("B 有在线工作器时撤回返回 200 且收回 3 带",
                  r.status_code == 200 and wd.get("withdrawn") is True
                  and wd.get("target") == wid and wd.get("reclaimed") == [0, 1, 2],
                  f"status={r.status_code} body={wd}")

        s = state_of(client, api, jid)
        ps = next(p for p in s["offline_packages"] if p["id"] == pid)
        rep.check("B 包状态 withdrawn 且行带 owner 回到在线工作器、package_id 清空",
                  ps["status"] == "withdrawn" and ps.get("reclaim_worker") == wid
                  and all(s["bands"][i]["owner"] == wid and s["bands"][i]["package_id"] is None
                          for i in [0, 1, 2]),
                  f"pkg={ps['status']} reclaim={ps.get('reclaim_worker')} "
                  f"owners={[s['bands'][i]['owner'] for i in [0, 1, 2]]}")
        evs = client.get(f"{api}/api/jobs/{jid}/events").json()["events"]
        rep.check("B 事件流记录 offline_package_withdrawn",
                  any(e["kind"] == "offline_package_withdrawn" and e.get("package") == pid
                      and e.get("target") == wid for e in evs))

        r = client.post(pkg["upload_url"], json=payload)
        bj = r.json() if r.content else {}
        rep.check("B 撤回后旧包迟交 → 409 PACKAGE_WITHDRAWN（作废）",
                  r.status_code == 409 and bj.get("code") == "PACKAGE_WITHDRAWN"
                  and ("作废" in bj.get("detail", "") or "撤回" in bj.get("detail", "")),
                  f"status={r.status_code} code={bj.get('code')} detail={bj.get('detail','')[:100]}")
        r2 = client.post(pkg["upload_url"], json=payload)
        rep.check("B 迟交结果再次上传仍被拒绝", r2.status_code == 409
                  and r2.json().get("code") == "PACKAGE_WITHDRAWN", f"status={r2.status_code}")

        pub = wait_published(client, api, jid, timeout=240)
        rep.check("B 撤回收回后全图由在线工作器完成并发布", bool(pub["job"]["published_at"]),
                  f"耗时 {pub['job']['duration_s']}s")
        verify_pixels(client, api, jid, rep, "B-withdraw")
        ledger_all_once(client, api, jid, rep, "B-withdraw", expected_worker=wid)
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()


def run_scenario_withdraw_no_worker(client: httpx.Client, api: str, rep: Report, ts: int) -> None:
    print("\n=== 场景 C：无在线工作器撤回被拒 → 工作器上线后撤回成功 ===", flush=True)
    jid = f"off-now-{ts}"
    wid = f"{jid}-w1"
    client.post(f"{api}/api/jobs", json={
        "id": jid, "rows": 512, "cols": 512, "band_rows": 8,
        "seed": 20261203, "default_delay_ms": 0, "initial_worker": wid,
    }).raise_for_status()

    pkg = client.post(f"{api}/api/jobs/{jid}/offline-packages", json={"count": 2}).json()["package"]
    pid = pkg["id"]
    payload, _ = simulate_offline(client, api, pkg, "C-noworker")

    r = client.post(pkg["withdraw_url"])
    bj = r.json() if r.content else {}
    rep.check("C 无在线工作器撤回 → 409 NO_ONLINE_WORKER",
              r.status_code == 409 and bj.get("code") == "NO_ONLINE_WORKER"
              and "在线工作器" in bj.get("detail", ""),
              f"status={r.status_code} code={bj.get('code')}")
    s = state_of(client, api, jid)
    ps = next(p for p in s["offline_packages"] if p["id"] == pid)
    rep.check("C 被拒后包仍 pending、行带仍锁定给离线包",
              ps["status"] == "pending"
              and all(s["bands"][i]["package_id"] == pid and s["bands"][i]["state"] == "claimed"
                      for i in [0, 1]),
              f"status={ps['status']}")
    evs = client.get(f"{api}/api/jobs/{jid}/events").json()["events"]
    rep.check("C 记录 offline_withdraw_rejected 事件",
              any(e["kind"] == "offline_withdraw_rejected" and e.get("package") == pid for e in evs))

    proc = spawn_worker(wid, jid, api, f"C-{ts}")
    try:
        wait_registered(client, api, jid, wid)
        time.sleep(0.5)
        r = client.post(pkg["withdraw_url"])
        wd = r.json()
        rep.check("C 工作器上线后撤回 → 200 收回 [0,1]",
                  r.status_code == 200 and wd.get("target") == wid and wd.get("reclaimed") == [0, 1],
                  f"status={r.status_code} body={wd}")
        r = client.post(pkg["upload_url"], json=payload)
        rep.check("C 撤回后旧包迟交 → 409 PACKAGE_WITHDRAWN",
                  r.status_code == 409 and r.json().get("code") == "PACKAGE_WITHDRAWN",
                  f"status={r.status_code}")
        pub = wait_published(client, api, jid, timeout=240)
        rep.check("C 全图发布", bool(pub["job"]["published_at"]), f"耗时 {pub['job']['duration_s']}s")
        verify_pixels(client, api, jid, rep, "C-noworker")
        ledger_all_once(client, api, jid, rep, "C-noworker", expected_worker=wid)
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()


def run_scenario_reset_void(client: httpx.Client, api: str, rep: Report, ts: int) -> None:
    print("\n=== 场景 D：重置后旧包迟交作废 ===", flush=True)
    jid = f"off-rst-{ts}"
    client.post(f"{api}/api/jobs", json={
        "id": jid, "rows": 512, "cols": 512, "band_rows": 8,
        "seed": 20261203, "default_delay_ms": 0, "initial_worker": "worker-1",
    }).raise_for_status()
    pkg = client.post(f"{api}/api/jobs/{jid}/offline-packages", json={"count": 2}).json()["package"]
    pid = pkg["id"]
    payload, _ = simulate_offline(client, api, pkg, "D-reset")

    r = client.post(f"{api}/api/jobs/{jid}/reset", json={})
    rep.check("D 重置任务返回 200", r.status_code == 200, f"status={r.status_code}")

    r = client.post(pkg["upload_url"], json=payload)
    bj = r.json() if r.content else {}
    rep.check("D 重置后旧包迟交 → 409 PACKAGE_VOID",
              r.status_code == 409 and bj.get("code") == "PACKAGE_VOID"
              and "重置" in bj.get("detail", ""),
              f"status={r.status_code} code={bj.get('code')} detail={bj.get('detail','')[:90]}")

    s = state_of(client, api, jid)
    ps = next(p for p in s["offline_packages"] if p["id"] == pid)
    rep.check("D 新任务为全新 64 带 0 完成，旧包状态 void",
              s["job"]["band_total"] == 64 and s["job"]["band_done"] == 0
              and ps["status"] == "void" and ps.get("voided_at") is not None,
              f"total={s['job']['band_total']} done={s['job']['band_done']} pkg={ps['status']}")

    proc = spawn_worker("worker-1", jid, api, f"D-{ts}")
    try:
        wait_registered(client, api, jid, "worker-1")
        pub = wait_published(client, api, jid, timeout=240)
        rep.check("D 重置后新分工由 worker-1 完成发布", bool(pub["job"]["published_at"]),
                  f"耗时 {pub['job']['duration_s']}s")
        verify_pixels(client, api, jid, rep, "D-reset")
        ledger_all_once(client, api, jid, rep, "D-reset", expected_worker="worker-1")
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()


def run_scenario_insufficient(client: httpx.Client, api: str, rep: Report, ts: int) -> None:
    print("\n=== 场景 E：行带不够提示且不生成包、原分工不变 ===", flush=True)
    jid = f"off-small-{ts}"
    client.post(f"{api}/api/jobs", json={
        "id": jid, "rows": 32, "cols": 512, "band_rows": 8,  # 仅 4 个行带
        "seed": 20261203, "initial_worker": "small-w1",
    }).raise_for_status()

    r = client.post(f"{api}/api/jobs/{jid}/offline-packages", json={"count": 8})
    bj = r.json() if r.content else {}
    rep.check("E 只有 4 带却要 8 → 409 NOT_ENOUGH_UNSTARTED_BANDS 中文提示",
              r.status_code == 409 and bj.get("code") == "NOT_ENOUGH_UNSTARTED_BANDS"
              and "只有 4 个" in bj.get("detail", "") and "8" in bj.get("detail", ""),
              f"status={r.status_code} detail={bj.get('detail','')[:120]}")

    r = client.post(f"{api}/api/jobs/{jid}/offline-packages", json={"count": 5})
    rep.check("E 要 5 带（>4）同样被拒", r.status_code == 409
              and r.json().get("code") == "NOT_ENOUGH_UNSTARTED_BANDS", f"status={r.status_code}")

    lst = client.get(f"{api}/api/jobs/{jid}/offline-packages").json()
    s = state_of(client, api, jid)
    rep.check("E 未生成任何包，4 带仍全部归原工作器且未锁定",
              lst["packages"] == [] and lst["available_unstarted"] == 4
              and all(b["owner"] == "small-w1" and b["package_id"] is None
                      and b["state"] == "claimed" for b in s["bands"]),
              f"packages={len(lst['packages'])} avail={lst['available_unstarted']}")

    r = client.post(f"{api}/api/jobs/{jid}/offline-packages", json={"count": 4})
    rep.check("E 数量恰好等于可派数（4）→ 201 打包成功", r.status_code == 201
              and r.json()["package"]["band_indices"] == [0, 1, 2, 3],
              f"status={r.status_code}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--api", default=None, help="已有服务地址；不填则脚本自行拉起 uvicorn")
    ap.add_argument("--port", type=int, default=8012, help="自行拉起服务时的端口")
    ap.add_argument("--keep-server", action="store_true", help="结束后保留自行拉起的服务")
    args = ap.parse_args()

    ts = int(time.time())
    rep = Report(args.api or f"spawn:{args.port}")
    server_proc = None
    server_log = None
    if args.api:
        api = args.api.rstrip("/")
    else:
        out_dir = ART / "server-output"
        server_proc, server_log = spawn_server(args.port, out_dir)
        api = f"http://127.0.0.1:{args.port}"
        print(f"已拉起测试服务 {api}（日志 {server_log}，产物目录 {out_dir}）", flush=True)

    try:
        with httpx.Client(base_url=api, timeout=60.0, trust_env=False) as client:
            h = client.get("/api/health")
            h.raise_for_status()
            print("health:", h.json(), flush=True)
            for fn in (run_scenario_normal_return,
                       run_scenario_withdraw_late,
                       run_scenario_withdraw_no_worker,
                       run_scenario_reset_void,
                       run_scenario_insufficient):
                try:
                    fn(client, api, rep, ts)
                except Exception:
                    import traceback
                    rep.check(f"{fn.__name__} 场景完整执行", False, traceback.format_exc()[-1500:])
                    traceback.print_exc()
    finally:
        if server_proc is not None and not args.keep_server:
            server_proc.terminate()
            try:
                server_proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                server_proc.kill()

    summary = rep.summary()
    stamp = time.strftime("%Y%m%d-%H%M%S")
    out_json = ART / f"result-offline-{stamp}.json"
    out_json.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    (ART / "latest-offline.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n===== 离线包核对结果：{summary['passed']} passed / {summary['failed']} failed "
          f"（{summary['elapsed_s']}s）=====", flush=True)
    print(f"报告：{out_json}", flush=True)
    return 0 if summary["failed"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
