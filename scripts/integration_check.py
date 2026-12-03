#!/usr/bin/env python3
"""端到端集成核对：真实 FastAPI 服务 + 真实工作器子进程。

两种 profile：

* ``isolated``（默认）：自建两个唯一任务。
  - 场景 A：脚本拉起第一台工作器；调用网页后端 ``POST /api/workers/join``
    拉起第二台（与网页按钮同一接口）；验证“已领未开算”行带被接手、
    滑块调速生效、排空第一台被受理且其进程退出、再排空第二台因无接活方
    被 409 拒绝且继续、全图发布后像素与单台参考逐像素一致、每个行带
    恰好一次 start/done。
  - 场景 B：只有一台工作器时请求排空 → 必须 409 拒绝，按原分工完成并比对像素。

* ``main``：对默认 ``main`` 任务执行同一套主线编排，并校验首页/静态资源、
  规范文件名 ``/api/jobs/main/slope.png`` 与落盘 output/slope.png。

用法：
    .venv/bin/python scripts/integration_check.py --api http://127.0.0.1:8000 \
        --profile isolated
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import traceback
from pathlib import Path

import httpx
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from terrain.slope import colorize_gray, decode_png, slope_gray_full  # noqa: E402
from terrain.terrain import build_elevation  # noqa: E402

ART = ROOT / "output" / "integration"
ART.mkdir(parents=True, exist_ok=True)


class Report:
    def __init__(self, profile: str):
        self.profile = profile
        self.checks: list[dict] = []
        self.started = time.time()

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.checks.append({"name": name, "ok": bool(ok), "detail": str(detail)})
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""), flush=True)
        return bool(ok)

    def summary(self) -> dict:
        passed = sum(1 for c in self.checks if c["ok"])
        return {
            "profile": self.profile,
            "elapsed_s": round(time.time() - self.started, 2),
            "passed": passed,
            "failed": len(self.checks) - passed,
            "checks": self.checks,
        }


def wait_until(pred, timeout: float = 60.0, interval: float = 0.5, label: str = ""):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            last = pred()
            if last is not None and last is not False:
                return last
        except Exception as exc:  # 轮询期间服务可能短暂抖动
            last = exc
        time.sleep(interval)
    raise TimeoutError(f"等待超时：{label}（last={last!r}）")


def wait_proc_exit(proc: subprocess.Popen, timeout: float = 45.0, label: str = "进程退出") -> int:
    deadline = time.time() + timeout
    while time.time() < deadline:
        rc = proc.poll()
        if rc is not None:
            return rc
        time.sleep(0.3)
    raise TimeoutError(f"等待超时：{label} 未退出")


def spawn_worker(wid: str, job_id: str, api: str, log_name: str):
    log_path = ART / log_name
    log_f = open(log_path, "wb")
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONUNBUFFERED"] = "1"
    proc = subprocess.Popen(
        [sys.executable, "-m", "terrain.worker", "--id", wid, "--api", api, "--job", job_id],
        cwd=str(ROOT),
        env=env,
        stdout=log_f,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
    )
    return proc, log_path


def state_of(client: httpx.Client, api: str, jid: str) -> dict:
    r = client.get(f"{api}/api/jobs/{jid}/state")
    r.raise_for_status()
    return r.json()


def worker_state(snap: dict, wid: str) -> dict | None:
    return next((w for w in snap["workers"] if w["id"] == wid), None)


def wait_worker_registered(client, api, jid, wid, timeout=30):
    def pred():
        s = state_of(client, api, jid)
        w = worker_state(s, wid)
        return w and w.get("alive") and w
    return wait_until(pred, timeout=timeout, label=f"worker {wid} 注册上线")


def expected_arrays(cfg: dict):
    elev = build_elevation(cfg["rows"], cfg["cols"], cfg["seed"])
    gray = slope_gray_full(
        elev,
        cell_size_m=cfg["cell_size_m"],
        vmax_deg=cfg["vmax_deg"],
    )
    return gray, colorize_gray(gray)


def verify_pixels_and_ledger(client, api, jid, rep: Report, tag: str):
    s = state_of(client, api, jid)
    cfg = s["job"]["config"]
    nbands = s["job"]["band_total"]

    # ---- 像素比对 ----
    gray_bytes = client.get(f"{api}/api/jobs/{jid}/slope.png").raise_for_status().content
    color_bytes = client.get(f"{api}/api/jobs/{jid}/slope-color.png").raise_for_status().content
    (ART / f"{tag}-distributed-slope.png").write_bytes(gray_bytes)
    (ART / f"{tag}-distributed-color.png").write_bytes(color_bytes)
    got_gray = decode_png(gray_bytes)
    got_rgb = decode_png(color_bytes)
    exp_gray, exp_rgb = expected_arrays(cfg)
    rep.check(
        f"{tag} 灰度 PNG 与单台整图逐像素一致",
        got_gray.shape == exp_gray.shape and np.array_equal(got_gray, exp_gray),
        f"shape={got_gray.shape} 差异像素={int(np.count_nonzero(got_gray != exp_gray))}",
    )
    rep.check(
        f"{tag} 彩色 PNG 与参考色带逐像素一致",
        got_rgb.shape == exp_rgb.shape and np.array_equal(got_rgb, exp_rgb),
        f"shape={got_rgb.shape} 差异像素={int(np.count_nonzero(got_rgb != exp_rgb))}",
    )

    # ---- 派工台账：每个行带恰好一次 started / done，且同一工作器 ----
    events = client.get(f"{api}/api/jobs/{jid}/events").json()["events"]
    started: dict[int, list[str]] = {}
    done: dict[int, list[str]] = {}
    for e in events:
        if e["kind"] == "band_started":
            started.setdefault(int(e["band"]), []).append(e["worker"])
        elif e["kind"] == "band_done":
            done.setdefault(int(e["band"]), []).append(e["worker"])
    all_idx = list(range(nbands))
    rep.check(f"{tag} 全部 {nbands} 个行带都有且仅有一次 band_started",
              sorted(started) == all_idx and all(len(v) == 1 for v in started.values()),
              f"started={len(started)}")
    rep.check(f"{tag} 全部 {nbands} 个行带都有且仅有一次 band_done",
              sorted(done) == all_idx and all(len(v) == 1 for v in done.values()),
              f"done={len(done)}")
    same_owner = all(started[i] == done[i] for i in all_idx if i in started and i in done)
    rep.check(f"{tag} 每个行带 start/done 归属同一工作器（无重复计算/错拼）", same_owner)

    # ---- 行范围严格分区覆盖 ----
    bands = s["bands"]
    ranges_ok = [b["row_start"] for b in bands] == [i * cfg["band_rows"] for i in range(nbands)] \
        and bands[-1]["row_end"] == cfg["rows"] \
        and all(b["state"] == "done" for b in bands)
    rep.check(f"{tag} 行带范围无缝覆盖 [0,{cfg['rows']}) 且全部 done", ranges_ok)
    return events


def wait_published(client, api, jid, timeout=180):
    def pred():
        s = state_of(client, api, jid)
        return s["job"]["published_at"] and s
    return wait_until(pred, timeout=timeout, interval=1.0, label=f"job {jid} 发布")


def run_scenario_join_drain(client: httpx.Client, api: str, jid: str, w1: str, w2: str,
                            rep: Report, spawn_w1: bool, p1_handle=None, log1: Path | None = None):
    """通用编排：加入 w2（网页接口）→ 接手 → 调速 → 排空 w1 → 拒绝排空 w2 → 完成比对。"""
    print(f"\n=== 场景 {jid}: join={w2}  drain {w1} -> refuse drain {w2} ===", flush=True)

    if spawn_w1:
        assert p1_handle is not None
        wait_worker_registered(client, api, jid, w1)
    else:
        wait_worker_registered(client, api, jid, w1, timeout=60)

    # 等 w1 至少完成 1 个行带，确保 join 时它名下有大量“已领未开算”行带
    def w1_has_done():
        s = state_of(client, api, jid)
        w = worker_state(s, w1)
        return w and s["job"]["band_done"] >= 1 and s
    snap = wait_until(w1_has_done, timeout=60, label="w1 完成至少 1 个行带")
    print(f"  w1 已完成 {snap['job']['band_done']} 带，准备网页加入 {w2}", flush=True)

    # 网页“加入第二台”按钮的后端接口
    r = client.post(f"{api}/api/workers/join", json={"job_id": jid, "worker_id": w2})
    r.raise_for_status()
    join_info = r.json()
    rep.check("网页加入接口返回 created/worker", join_info["ok"] and join_info["worker_id"] == w2,
              f"created={join_info.get('created')} pid={join_info.get('pid')}")

    # 等待 join_takeover 事件
    def takeover_event():
        evs = client.get(f"{api}/api/jobs/{jid}/events").json()["events"]
        ev = next((e for e in evs if e["kind"] == "join_takeover" and e.get("new_worker") == w2), None)
        return ev
    ev = wait_until(takeover_event, timeout=15, label="join_takeover 事件")
    moved = ev.get("bands", [])
    rep.check("第二台接手了 ≥16 个 w1 已领但未开算的行带",
              ev.get("donor") == w1 and len(moved) >= 16,
              f"donor={ev.get('donor')} 接管 {len(moved)} 带: #{moved[:5]}...")

    snap = state_of(client, api, jid)
    owner_now = {b["index"]: b["owner"] for b in snap["bands"]}
    rep.check("被接管行带当前 owner 全部变为第二台",
              all(owner_now[i] == w2 for i in moved),
              f"样例 owner={[owner_now[i] for i in moved[:5]]}")
    rep.check("接管发生时这些行带均未完成（join 只改派 claimed）",
              all(snap["bands"][i]["state"] in ("claimed", "running") for i in moved),
              "状态均为 claimed/running")

    # 调速：把 w2 调到 150ms/行，观察进度确实变慢推进
    r = client.post(f"{api}/api/workers/{w2}/speed", json={"delay_per_row_ms": 150})
    r.raise_for_status()
    w = client.get(f"{api}/api/workers/{w2}").json()
    rep.check("调速 API 生效并持久化", w["delay_per_row_ms"] == 150, f"delay={w['delay_per_row_ms']}")

    def w2_rows_done(s):
        total = 0
        for b in s["bands"]:
            if b["owner"] == w2:
                total += b["row_end"] - b["row_start"] if b["state"] == "done" else b["progress_rows"]
        return total
    before = w2_rows_done(state_of(client, api, jid))
    time.sleep(1.6)
    after = w2_rows_done(state_of(client, api, jid))
    rep.check("调速后第二台仍在逐行推进（1.6s 内推进 ≥3 输出行）", after - before >= 3,
              f"rows {before} -> {after} (delta={after - before})")

    # 排空第一台：必须受理，并把剩余 claimed 行带转给 w2
    r = client.post(f"{api}/api/workers/{w1}/drain")
    rep.check("排空第一台返回 200 受理", r.status_code == 200, f"status={r.status_code} body={r.text[:200]}")
    drain = r.json() if r.status_code == 200 else {}
    transferred = drain.get("transferred", [])
    rep.check("排空时剩余未开算行带立即转给第二台",
              drain.get("target") == w2 and len(transferred) >= 1,
              f"target={drain.get('target')} 转移 {len(transferred)} 带")
    evs = client.get(f"{api}/api/jobs/{jid}/events").json()["events"]
    rep.check("事件流记录 drain_accepted",
              any(e["kind"] == "drain_accepted" and e.get("worker") == w1 for e in evs))

    # 等待 w1 进程退出（脚本拉起的子进程）或显式 drained
    if spawn_w1 and p1_handle is not None:
        rc = wait_proc_exit(p1_handle, timeout=45, label="w1 进程退出")
        rep.check("第一台算完手头行带后进程以 0 退出", rc == 0, f"returncode={rc}")
    def w1_drained():
        s = state_of(client, api, jid)
        ww = worker_state(s, w1)
        return ww and ww["status"] in ("drained", "offline") and ww
    w1rec = wait_until(w1_drained, timeout=15, label="w1 drained/offline 状态")
    rep.check("协调器中第一台状态为 drained/offline", w1rec["status"] in ("drained", "offline"),
              f"status={w1rec['status']}")
    if log1 is not None and log1.exists():
        txt = log1.read_text(errors="replace")
        rep.check("w1 日志包含排空退出记录", "排空完成" in txt, f"log={log1.name}")

    # 再排空第二台：此时同任务无其他接活方 → 409 拒绝，按原分工继续
    r = client.post(f"{api}/api/workers/{w2}/drain")
    rep.check("无接活方时排空第二台返回 409", r.status_code == 409, f"status={r.status_code}")
    body = r.json() if r.content else {}
    rep.check("拒绝码为 NO_FALLBACK_WORKER 且带中文说明",
              body.get("code") == "NO_FALLBACK_WORKER" and "拒绝" in body.get("detail", ""),
              f"code={body.get('code')} detail={body.get('detail')}")
    w2rec = client.get(f"{api}/api/workers/{w2}").json()
    rep.check("被拒绝后排空标志未置位、状态仍为在线/忙碌",
              w2rec["drain_requested"] is False and w2rec["status"] in ("idle", "busy"),
              f"drain_requested={w2rec['drain_requested']} status={w2rec['status']}")

    done_before = state_of(client, api, jid)["job"]["band_done"]
    time.sleep(3.0)
    done_after_snap = state_of(client, api, jid)
    rep.check("拒绝下线后第二台按原分工继续出活",
              done_after_snap["job"]["band_done"] > done_before
              or w2_rows_done(done_after_snap) > w2_rows_done(state_of(client, api, jid)),
              f"bands_done {done_before} -> {done_after_snap['job']['band_done']}")

    # 解除慢化，全速完成
    client.post(f"{api}/api/workers/{w2}/speed", json={"delay_per_row_ms": 0})
    pub = wait_published(client, api, jid, timeout=240)
    rep.check("全图齐套后任务发布", pub["job"]["published_at"] is not None,
              f"耗时 {pub['job']['duration_s']}s")

    events = verify_pixels_and_ledger(client, api, jid, rep, tag=jid)
    return events


def run_isolated(client: httpx.Client, api: str, rep: Report) -> None:
    ts = int(time.time())
    # ---- 场景 A：加入 + 排空受理 + 拒绝 + 像素一致 ----
    jid_a = f"it-a-{ts}"
    cfg = {"rows": 512, "cols": 512, "band_rows": 8, "seed": 20261203,
           "default_delay_ms": 70, "initial_worker": "it-a-w1"}
    r = client.post(f"{api}/api/jobs", json={"id": jid_a, **cfg})
    r.raise_for_status()
    p1, log1 = spawn_worker("it-a-w1", jid_a, api, f"{jid_a}-w1.log")
    try:
        run_scenario_join_drain(client, api, jid_a, "it-a-w1", "it-a-w2", rep,
                               spawn_w1=True, p1_handle=p1, log1=log1)
    except Exception:
        rep.check("场景 A 完整执行", False, traceback.format_exc()[-1200:])
        traceback.print_exc()
    finally:
        if p1.poll() is None:
            p1.terminate()
        # 停掉网页托管的 w2（join 端点在 web 进程内拉起）
        try:
            client.post(f"{api}/api/workers/it-a-w2/stop")
        except Exception:
            pass
        time.sleep(1.0)

    # ---- 场景 B：单工作器，排空必须被拒绝，然后正常完成 ----
    jid_b = f"it-b-{ts}"
    r = client.post(f"{api}/api/jobs", json={
        "id": jid_b, "rows": 512, "cols": 512, "band_rows": 8,
        "seed": 20261203, "default_delay_ms": 0, "initial_worker": "it-b-solo",
    })
    r.raise_for_status()
    pb, logb = spawn_worker("it-b-solo", jid_b, api, f"{jid_b}-solo.log")
    try:
        wait_worker_registered(client, api, jid_b, "it-b-solo")
        r = client.post(f"{api}/api/workers/it-b-solo/drain")
        rep.check("场景B：唯一工作器请求排空被 409 拒绝", r.status_code == 409,
                  f"status={r.status_code} body={r.text[:160]}")
        body = r.json()
        rep.check("场景B：拒绝码 NO_FALLBACK_WORKER", body.get("code") == "NO_FALLBACK_WORKER",
                  body.get("code", ""))
        rec = client.get(f"{api}/api/workers/it-b-solo").json()
        rep.check("场景B：被拒后仍按原分工（drain_requested=false）",
                  rec["drain_requested"] is False, f"status={rec['status']}")
        pub = wait_published(client, api, jid_b, timeout=180)
        rep.check("场景B：单台分工最终发布", bool(pub["job"]["published_at"]),
                  f"耗时 {pub['job']['duration_s']}s")
        verify_pixels_and_ledger(client, api, jid_b, rep, tag=jid_b)
    except Exception:
        rep.check("场景 B 完整执行", False, traceback.format_exc()[-1200:])
        traceback.print_exc()
    finally:
        if pb.poll() is None:
            pb.terminate()


def run_main(client: httpx.Client, api: str, rep: Report, spawn_w1: bool) -> None:
    # 首页与静态资源
    html = client.get(f"{api}/").text
    rep.check("首页 index.html 可访问且含标题", "地形坡度出图页" in html)
    js = client.get(f"{api}/static/app.js")
    rep.check("静态 app.js 可访问", js.status_code == 200 and "joinBtn" in js.text)

    # 清理可能残留的网页托管 worker-2
    try:
        client.post(f"{api}/api/workers/worker-2/stop")
    except Exception:
        pass
    # 重置 main 为全新任务（默认 512² / 64 带 / 40ms）
    r = client.post(f"{api}/api/jobs/main/reset", json={})
    r.raise_for_status()
    print("\n=== main profile：重置 main 任务 ===", flush=True)

    p1 = None
    log1 = None
    if spawn_w1:
        p1, log1 = spawn_worker("worker-1", "main", api, "main-worker-1.log")
    try:
        run_scenario_join_drain(client, api, "main", "worker-1", "worker-2", rep,
                                spawn_w1=spawn_w1, p1_handle=p1, log1=log1)
        # 规范落盘文件（web 进程 OUTPUT_DIR/output/slope.png）
        canonical = ROOT / "output" / "slope.png"
        rep.check("Web 进程落盘 output/slope.png（main 规范名）", canonical.exists(),
                  f"{canonical} exists={canonical.exists()}")
        if canonical.exists():
            disk_gray = decode_png(canonical.read_bytes())
            s = state_of(client, api, "main")
            exp_gray, _ = expected_arrays(s["job"]["config"])
            rep.check("落盘 output/slope.png 与单台参考逐像素一致",
                      np.array_equal(disk_gray, exp_gray),
                      f"差异={int(np.count_nonzero(disk_gray != exp_gray))}")
    finally:
        if p1 is not None and p1.poll() is None:
            p1.terminate()
        try:
            client.post(f"{api}/api/workers/worker-2/stop")
        except Exception:
            pass


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--api", default="http://127.0.0.1:8000")
    ap.add_argument("--profile", choices=["isolated", "main", "all"], default="isolated")
    ap.add_argument("--spawn-w1", action="store_true",
                    help="main profile 下由脚本自行拉起 worker-1（本地拓扑）")
    args = ap.parse_args()

    api = args.api.rstrip("/")
    rep = Report(args.profile)
    print(f"集成核对开始 api={api} profile={args.profile}", flush=True)

    with httpx.Client(base_url=api, timeout=60.0, trust_env=False) as client:
        try:
            h = client.get("/api/health")
            h.raise_for_status()
            print("health:", h.json(), flush=True)
        except Exception as exc:
            print(f"无法连接服务 {api}: {exc}", flush=True)
            return 2

        try:
            if args.profile in ("isolated", "all"):
                run_isolated(client, api, rep)
            if args.profile in ("main", "all"):
                run_main(client, api, rep, spawn_w1=args.spawn_w1 or args.profile == "main")
        except Exception:
            rep.check("场景执行未抛出异常", False, traceback.format_exc()[-800:])
            traceback.print_exc()

    summary = rep.summary()
    stamp = time.strftime("%Y%m%d-%H%M%S")
    out_json = ART / f"result-{args.profile}-{stamp}.json"
    out_json.write_text(json.dumps(summary, ensure_ascii=False, indent=2))
    (ART / f"latest-{args.profile}.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2)
    )
    print(f"\n===== 结果：{summary['passed']} passed / {summary['failed']} failed "
          f"（{summary['elapsed_s']}s）=====", flush=True)
    print(f"报告写入 {out_json}", flush=True)
    return 0 if summary["failed"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
