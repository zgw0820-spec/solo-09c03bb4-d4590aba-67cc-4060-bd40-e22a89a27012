"""本地工作器：向 FastAPI 协调器领工并计算行带。

用法（在仓库根目录）::

    python -m terrain.worker --id worker-1 --api http://127.0.0.1:8000 --job main

行为：
- 启动后注册并从协调器拉取任务规格与同一份 float64 高程栅格；
- 循环 ``claim-next`` 领取属于自己的 ``claimed`` 行带（原子状态迁移）；
- 逐行做 3×3 Sobel 坡度量化，每行上报进度并按协调器下发的
  ``delay_per_row_ms`` 睡眠（网页滑块可随时调速，下一行即生效）；
- 行带灰度以 Base64 上传；
- 领到 ``drain=true`` 且无行带可领时，上报 drained 并以 0 退出
  （即“算完手头行带后腾出工作器”）。
"""
from __future__ import annotations

import argparse
import base64
import os
import sys
import time

import httpx
import numpy as np

from .slope import slope_gray_row


def _wait_for_server(client: httpx.Client, attempts: int = 120) -> None:
    for i in range(attempts):
        try:
            r = client.get("/api/health")
            r.raise_for_status()
            return
        except Exception:
            if i == 0:
                print("[worker] 等待网页服务上线…", flush=True)
            time.sleep(0.5)
    raise RuntimeError("无法连接网页服务 /api/health")


def _fetch_elevation(client: httpx.Client, job_id: str, cfg: dict) -> np.ndarray:
    r = client.get(f"/api/jobs/{job_id}/elevation")
    r.raise_for_status()
    rows = int(r.headers["X-Rows"])
    cols = int(r.headers["X-Cols"])
    dtype = r.headers.get("X-Dtype", "float64")
    arr = np.frombuffer(r.content, dtype=np.dtype(dtype))
    return arr.reshape(rows, cols).astype(np.float64, copy=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="地形坡度分布式工作器")
    parser.add_argument("--id", required=True, help="工作器唯一 id，如 worker-1")
    parser.add_argument("--api", default="http://127.0.0.1:8000", help="协调器地址")
    parser.add_argument("--job", default="main", help="任务 id")
    parser.add_argument("--quiet", action="store_true", help="减少日志")
    args = parser.parse_args(argv)

    api = args.api.rstrip("/")
    client = httpx.Client(base_url=api, timeout=30.0)
    _wait_for_server(client)

    reg = client.post(
        "/api/workers/register",
        json={"id": args.id, "job_id": args.job, "pid": os.getpid()},
    )
    reg.raise_for_status()
    init_delay = int(reg.json().get("delay_per_row_ms", 40))
    print(
        f"[worker {args.id}] 已注册 api={api} job={args.job} pid={os.getpid()} "
        f"初始行延迟={init_delay}ms",
        flush=True,
    )

    spec = client.get(f"/api/jobs/{args.job}/spec")
    spec.raise_for_status()
    spec_data = spec.json()
    epoch = spec_data["epoch"]
    cfg = spec_data["config"]
    elev = _fetch_elevation(client, args.job, cfg)
    if elev.shape != (cfg["rows"], cfg["cols"]):
        raise RuntimeError(f"高程形状 {elev.shape} 与规格 {(cfg['rows'], cfg['cols'])} 不一致")
    print(f"[worker {args.id}] 已加载内置高程栅格 {elev.shape}（epoch={epoch}）", flush=True)

    errors = 0
    while True:
        try:
            r = client.post(f"/api/workers/{args.id}/claim-next", json={"job_id": args.job})
            r.raise_for_status()
            assignment = r.json()
            errors = 0

            # 任务被重置（epoch 变化）时重新拉取规格与高程
            if assignment.get("epoch") != epoch:
                epoch = assignment["epoch"]
                spec = client.get(f"/api/jobs/{args.job}/spec")
                spec.raise_for_status()
                spec_data = spec.json()
                cfg = spec_data["config"]
                elev = _fetch_elevation(client, args.job, cfg)
                print(f"[worker {args.id}] 检测到任务 epoch={epoch}，已重新加载栅格", flush=True)

            band = assignment.get("band")
            if band is None:
                if assignment.get("drain"):
                    print(
                        f"[worker {args.id}] 排空完成：手头无剩余行带，上报 drained 并退出",
                        flush=True,
                    )
                    client.post(f"/api/workers/{args.id}/drained", json={})
                    return 0
                time.sleep(0.7)
                continue

            idx = int(band["index"])
            r0 = int(band["row_start"])
            r1 = int(band["row_end"])
            nrows = r1 - r0
            cols = int(cfg["cols"])
            vmax = float(cfg["vmax_deg"])
            delay_ms = int(assignment.get("delay_per_row_ms", init_delay))

            if not args.quiet:
                print(
                    f"[worker {args.id}] ▶ 领取行带 #{idx}：输出行 {r0}..{r1 - 1} "
                    f"共 {nrows} 行，delay={delay_ms}ms/行",
                    flush=True,
                )

            gray = np.empty((nrows, cols), dtype=np.uint8)
            for k, global_row in enumerate(range(r0, r1)):
                gray[k] = slope_gray_row(elev, global_row, vmax_deg=vmax)
                prog = client.post(
                    f"/api/bands/{args.job}/{idx}/progress",
                    json={"worker_id": args.id, "rows_done": k + 1},
                )
                prog.raise_for_status()
                delay_ms = int(prog.json().get("delay_per_row_ms", delay_ms))
                if delay_ms > 0:
                    time.sleep(delay_ms / 1000.0)

            payload = {
                "worker_id": args.id,
                "data_b64": base64.b64encode(gray.tobytes()).decode("ascii"),
            }
            res = client.post(f"/api/bands/{args.job}/{idx}/result", json=payload)
            res.raise_for_status()
            outcome = res.json()
            if not args.quiet:
                print(
                    f"[worker {args.id}] ✓ 行带 #{idx} 已提交（{nrows}×{cols} uint8）"
                    f" job_complete={outcome.get('complete')}",
                    flush=True,
                )
            if outcome.get("complete"):
                print(f"[worker {args.id}] 全图已齐套并发布；转入待命轮询", flush=True)

        except KeyboardInterrupt:
            print(f"[worker {args.id}] 收到中断，退出", flush=True)
            return 130
        except Exception as exc:  # 网络抖动等：退避重试，不丢分工
            errors += 1
            print(f"[worker {args.id}] 循环出错({errors}): {exc!r}", flush=True)
            if errors > 40:
                print(f"[worker {args.id}] 连续错误过多，放弃退出", flush=True)
                return 1
            time.sleep(min(2.0, 0.25 * errors))


if __name__ == "__main__":
    sys.exit(main())
