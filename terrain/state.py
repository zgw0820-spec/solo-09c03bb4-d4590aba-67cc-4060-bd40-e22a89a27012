"""网页服务内的协调器：行带状态机、派工、中途接手、排空转交与事件流。

所有状态保存在单个 :class:`Coordinator` 实例中（FastAPI 单进程），用一把
可重入锁保护。状态机保证每个行带只会被一个工作器领取并计算一次：

    claimed（已派给某工作器、尚未开算）
        └─ claim-next 原子领取 → running（正在算）
              └─ result 上传校验 → done（行数据入库）

网页“加入第二台”时，把 donor 名下所有 ``claimed`` 行带中靠后的一半
（donor 按顺序从头算，靠后的行带最不可能已经开算）改派给新工作器。
排空（drain）受理时，把排空者名下剩余的 ``claimed`` 行带立即转给
另一个同任务、在线、未在排空的工作器；若不存在这样的接活方，抛出
:class:`DrainRejected`，调用方返回 409，排空者保持原分工继续。
"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from .slope import (
    colorize_elevation,
    encode_png,
    encode_slope_pngs,
)
from .terrain import (
    CELL_SIZE_M,
    DEFAULT_COLS,
    DEFAULT_ROWS,
    DEFAULT_SEED,
    SLOPE_VMAX_DEG,
    build_elevation,
)

HEARTBEAT_TIMEOUT_S = 8.0
REAP_INTERVAL_S = 2.0
MAX_EVENTS_PER_JOB = 500

# 行带状态
CLAIMED = "claimed"
RUNNING = "running"
DONE = "done"

# 工作器状态
W_IDLE = "idle"            # 在线、待命
W_BUSY = "busy"            # 正在计算某个行带
W_DRAINING = "draining"    # 排空已受理，算完手头行带后退出
W_DRAINED = "drained"      # 已完成排空并显式上报
W_OFFLINE = "offline"      # 心跳超时 / 托管进程退出 / 被停止

# 离线外业包状态（断网电脑帮忙算坡度）
PKG_PENDING = "pending"        # 已打包下载，等待离线结果回传（每任务至多一个）
PKG_ACCEPTED = "accepted"      # 包号/行带/格式核对通过，整包一次收下
PKG_WITHDRAWN = "withdrawn"    # 网页撤回；有在线工作器接手时行带已收回
PKG_VOID = "void"              # 任务重置后旧包作废（迟交也不收）

# 包内行带的 owner 前缀（这些行带只等离线结果，不进在线工作器领工队列）
OFFLINE_OWNER_PREFIX = "offline-pkg:"


class DrainRejected(Exception):
    """没有合格的接活工作器，排空请求被拒绝。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class OfflinePackageError(Exception):
    """离线包操作被拒绝（数量非法/包已存在/行带不足/撤回无接活方/旧包作废等）。"""

    def __init__(self, code: str, message: str, http_status: int = 409):
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status


class JobNotFound(KeyError):
    pass


class BandConflict(RuntimeError):
    pass


@dataclass
class JobConfig:
    rows: int = DEFAULT_ROWS
    cols: int = DEFAULT_COLS
    band_rows: int = 8
    seed: int = DEFAULT_SEED
    cell_size_m: float = CELL_SIZE_M
    vmax_deg: float = SLOPE_VMAX_DEG
    default_delay_ms: int = 40

    def to_dict(self) -> dict[str, Any]:
        return {
            "rows": self.rows,
            "cols": self.cols,
            "band_rows": self.band_rows,
            "seed": self.seed,
            "cell_size_m": self.cell_size_m,
            "vmax_deg": self.vmax_deg,
            "default_delay_ms": self.default_delay_ms,
            "band_count": (self.rows + self.band_rows - 1) // self.band_rows,
        }


@dataclass
class Band:
    index: int
    row_start: int
    row_end: int
    owner: str
    state: str = CLAIMED
    progress_rows: int = 0
    started_at: float | None = None
    finished_at: float | None = None
    data: bytes | None = None  # 本行带的 uint8 灰度原始字节（row_count*cols）
    package_id: str | None = None  # 被离线外业包锁定时的包号（None = 在线派工池）


@dataclass
class OfflinePackage:
    """一个待回传/已了结的离线外业包。

    包内行带在打包瞬间从“从未开算”的行带中选出，owner 改为
    ``offline-pkg:<id>`` 并置 ``package_id``，因此在线工作器的
    claim-next / 再平衡 / 排空转交都不会碰到它们；它们只等离线结果。
    """

    id: str
    job_id: str
    epoch: int
    count: int
    band_indices: list[int]
    status: str = PKG_PENDING
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    accepted_at: float | None = None
    withdrawn_at: float | None = None
    voided_at: float | None = None
    reclaim_worker: str | None = None
    result_sha256: str | None = None


@dataclass
class Worker:
    id: str
    registered_at: float = field(default_factory=time.time)
    last_seen: float = field(default_factory=time.time)
    job_id: str | None = None
    pid: int | None = None
    spawned: bool = False
    proc: subprocess.Popen | None = None
    log_path: str | None = None
    status: str = W_IDLE
    delay_ms: int = 40
    drain_requested: bool = False
    current_band: int | None = None
    note: str = ""


@dataclass
class Job:
    id: str
    cfg: JobConfig
    elev: np.ndarray
    bands: list[Band]
    events: list[dict[str, Any]] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)
    epoch: int = 1
    published_at: float | None = None
    gray_png: bytes | None = None
    color_png: bytes | None = None
    elev_png: bytes | None = None
    gray_array: np.ndarray | None = None
    output_files: list[str] = field(default_factory=list)
    seq: int = 0


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def spawn_worker_subprocess(
    worker_id: str,
    job_id: str,
    api_base: str,
    output_dir: Path,
) -> tuple[subprocess.Popen, str]:
    """在网页服务进程内拉起一个真实工作器子进程（“网页加入”的后端实现）。"""
    log_dir = output_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"worker-{worker_id}.log"
    log_f = open(log_path, "ab", buffering=0)  # noqa: SIM115 (子进程继承 fd)
    env = dict(os.environ)
    root = str(_repo_root())
    env["PYTHONPATH"] = root + os.pathsep + env.get("PYTHONPATH", "")
    env.setdefault("PYTHONUNBUFFERED", "1")
    cmd = [
        sys.executable,
        "-m",
        "terrain.worker",
        "--id",
        worker_id,
        "--api",
        api_base.rstrip("/"),
        "--job",
        job_id,
    ]
    proc = subprocess.Popen(
        cmd,
        cwd=root,
        env=env,
        stdout=log_f,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        close_fds=True,
    )
    return proc, str(log_path)


class Coordinator:
    def __init__(self, output_dir: str | Path):
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        (self.output_dir / "logs").mkdir(exist_ok=True)
        self.lock = threading.RLock()
        self.jobs: dict[str, Job] = {}
        self.workers: dict[str, Worker] = {}
        self.packages: dict[str, OfflinePackage] = {}
        self._reaper_thread: threading.Thread | None = None
        self._reaper_stop = threading.Event()

    # ------------------------------------------------------------------ events
    def _event(self, job: Job | None, kind: str, **fields: Any) -> dict[str, Any]:
        ev = {
            "seq": (job.seq + 1) if job is not None else 0,
            "t": round(time.time(), 3),
            "kind": kind,
            **fields,
        }
        if job is not None:
            job.seq += 1
            job.events.append(ev)
            if len(job.events) > MAX_EVENTS_PER_JOB:
                del job.events[: len(job.events) - MAX_EVENTS_PER_JOB]
        return ev

    # -------------------------------------------------------------------- jobs
    def create_job(
        self,
        job_id: str,
        cfg: JobConfig | None = None,
        initial_worker: str = "worker-1",
        *,
        replace: bool = False,
    ) -> Job:
        cfg = cfg or JobConfig()
        with self.lock:
            if job_id in self.jobs:
                if not replace:
                    raise ValueError(f"job {job_id} 已存在")
                old = self.jobs.pop(job_id)
                self._event(old, "job_reset_discard", job_id=job_id)
                # 重置 = 新 epoch：该任务所有未了结（待回传/已收下）的旧包
                # 一律作废，旧包迟交上传会被拒绝；已撤回的包保持 withdrawn。
                for pkg in self.packages.values():
                    if pkg.job_id != job_id:
                        continue
                    if pkg.status in (PKG_PENDING, PKG_ACCEPTED):
                        pkg.status = PKG_VOID
                        pkg.voided_at = time.time()
                        pkg.updated_at = pkg.voided_at
                        self._event(
                            old,
                            "offline_package_voided",
                            package=pkg.id,
                            reason="job_reset",
                            previous_status=pkg.status,
                            bands=list(pkg.band_indices),
                        )
            elev = build_elevation(cfg.rows, cfg.cols, cfg.seed)
            elev_png = encode_png(colorize_elevation(elev))
            bands: list[Band] = []
            for k in range((cfg.rows + cfg.band_rows - 1) // cfg.band_rows):
                r0 = k * cfg.band_rows
                r1 = min(cfg.rows, (k + 1) * cfg.band_rows)
                bands.append(Band(index=k, row_start=r0, row_end=r1, owner=initial_worker))
            job = Job(id=job_id, cfg=cfg, elev=elev, bands=bands, elev_png=elev_png)
            self.jobs[job_id] = job
            self._event(
                job,
                "job_created",
                job_id=job_id,
                config=cfg.to_dict(),
                initial_worker=initial_worker,
            )
            self._event(
                job,
                "dispatch_initial",
                worker=initial_worker,
                band_count=len(bands),
                row_start=bands[0].row_start,
                row_end=bands[-1].row_end,
            )
            return job

    def get_job(self, job_id: str) -> Job:
        job = self.jobs.get(job_id)
        if job is None:
            raise JobNotFound(job_id)
        return job

    # ----------------------------------------------------------------- workers
    def register_worker(
        self,
        worker_id: str,
        job_id: str | None = "main",
        pid: int | None = None,
    ) -> Worker:
        with self.lock:
            created = worker_id not in self.workers
            w = self.workers.get(worker_id)
            now = time.time()
            if w is None:
                w = Worker(id=worker_id, registered_at=now, last_seen=now)
                self.workers[worker_id] = w
            w.last_seen = now
            if job_id:
                w.job_id = job_id
            if pid is not None:
                w.pid = pid
            if created:
                job = self.jobs.get(job_id) if job_id else None
                w.delay_ms = job.cfg.default_delay_ms if job else 40
            if w.status == W_OFFLINE or w.status == W_DRAINED:
                # 同 id 进程重新注册（例如重新拉起）→ 恢复在线
                w.status = W_IDLE
                w.drain_requested = False
                w.current_band = None
            job = self.jobs.get(job_id) if job_id else None
            self._event(job, "worker_registered", worker=worker_id, pid=w.pid, spawned=w.spawned)
            return w

    def set_speed(self, worker_id: str, delay_ms: int) -> Worker:
        with self.lock:
            w = self.workers.get(worker_id)
            if w is None:
                raise KeyError(worker_id)
            w.delay_ms = max(0, min(500, int(delay_ms)))
            w.last_seen = time.time()
            job = self.jobs.get(w.job_id) if w.job_id else None
            self._event(job, "speed_changed", worker=worker_id, delay_per_row_ms=w.delay_ms)
            return w

    def heartbeat(
        self,
        worker_id: str,
        status: str | None = None,
        current_band: int | None = None,
        job_id: str | None = "main",
    ) -> Worker:
        with self.lock:
            w = self.workers.get(worker_id)
            if w is None:
                raise KeyError(worker_id)
            w.last_seen = time.time()
            if job_id:
                w.job_id = job_id
            if current_band is not None:
                w.current_band = current_band
            if status in (W_IDLE, W_BUSY):
                # 排空标志优先，状态由领工/结果流程维护
                if not w.drain_requested:
                    w.status = status
            return w

    def _alive(self, w: Worker, now: float | None = None) -> bool:
        now = now or time.time()
        if w.proc is not None and w.proc.poll() is not None:
            return False
        return now - w.last_seen <= HEARTBEAT_TIMEOUT_S

    def _queued_count(self, w: Worker, job_id: str) -> int:
        job = self.jobs.get(job_id)
        if job is None:
            return 0
        return sum(
            1 for b in job.bands
            if b.owner == w.id and b.state in (CLAIMED, RUNNING)
        )

    def join_via_web(
        self,
        worker_id: str = "worker-2",
        job_id: str = "main",
        api_base: str = "http://127.0.0.1:8000",
    ) -> tuple[Worker, bool]:
        """网页“加入第二台工作器”：拉起真实进程并做一次中途接手再平衡。"""
        with self.lock:
            job = self.get_job(job_id)
            existing = self.workers.get(worker_id)
            if (
                existing is not None
                and existing.proc is not None
                and existing.proc.poll() is None
                and self._alive(existing)
            ):
                return existing, False

            now = time.time()
            w = Worker(
                id=worker_id,
                registered_at=now,
                last_seen=now,
                job_id=job_id,
                spawned=True,
                status=W_IDLE,
                delay_ms=job.cfg.default_delay_ms,
            )
            proc, log_path = spawn_worker_subprocess(worker_id, job_id, api_base, self.output_dir)
            w.proc = proc
            w.pid = proc.pid
            w.log_path = log_path
            self.workers[worker_id] = w
            self._event(job, "worker_joined", worker=worker_id, pid=proc.pid, via="web-button")
            moved = self._rebalance(job, worker_id)
            return w, True

    def _rebalance(self, job: Job, new_worker_id: str) -> list[Band]:
        """把“已领取但未开算”的行带从积压最多的 donor 处改派给新工作器。"""
        claimed_by_owner: dict[str, list[Band]] = {}
        for b in job.bands:  # bands 按 index 有序
            # 离线包锁定的行带只等离线结果，绝不参与在线再平衡
            if b.state == CLAIMED and b.package_id is None:
                claimed_by_owner.setdefault(b.owner, []).append(b)
        claimed_by_owner.pop(new_worker_id, None)
        if not claimed_by_owner:
            return []
        donor = max(claimed_by_owner, key=lambda o: len(claimed_by_owner[o]))
        bands = claimed_by_owner[donor]
        if len(bands) < 2:
            moved = bands[-1:]
        else:
            moved = bands[len(bands) // 2 :]  # 靠后的一半：远离 donor 的顺序执行位置
        for b in moved:
            b.owner = new_worker_id
        self._event(
            job,
            "join_takeover",
            new_worker=new_worker_id,
            donor=donor,
            band_count=len(moved),
            bands=[b.index for b in moved],
            row_ranges=[[b.row_start, b.row_end] for b in moved],
        )
        return moved

    # ------------------------------------------------------------- dispatch
    def claim_next(self, worker_id: str, job_id: str) -> dict[str, Any]:
        with self.lock:
            w = self.workers.get(worker_id)
            if w is None:
                raise KeyError(worker_id)
            w.last_seen = time.time()
            w.job_id = job_id
            job = self.get_job(job_id)

            for b in job.bands:
                if b.owner == worker_id and b.state == CLAIMED:
                    b.state = RUNNING
                    b.started_at = time.time()
                    b.progress_rows = 0
                    w.status = W_BUSY
                    w.current_band = b.index
                    self._event(
                        job,
                        "band_started",
                        band=b.index,
                        worker=worker_id,
                        row_start=b.row_start,
                        row_end=b.row_end,
                    )
                    return {
                        "band": {
                            "index": b.index,
                            "row_start": b.row_start,
                            "row_end": b.row_end,
                            "row_count": b.row_end - b.row_start,
                            "col_count": job.cfg.cols,
                        },
                        "epoch": job.epoch,
                        "delay_per_row_ms": w.delay_ms,
                        "drain": w.drain_requested,
                    }

            w.current_band = None
            w.status = W_DRAINING if w.drain_requested else W_IDLE
            return {
                "band": None,
                "epoch": job.epoch,
                "delay_per_row_ms": w.delay_ms,
                "drain": w.drain_requested,
            }

    def report_progress(
        self,
        job_id: str,
        band_index: int,
        worker_id: str,
        rows_done: int,
    ) -> int:
        with self.lock:
            job = self.get_job(job_id)
            b = job.bands[band_index]
            w = self.workers.get(worker_id)
            if w is None:
                raise KeyError(worker_id)
            if b.owner != worker_id or b.state != RUNNING:
                raise BandConflict(
                    f"行带 #{band_index} 当前 owner={b.owner} state={b.state}，"
                    f"worker {worker_id} 不能上报进度"
                )
            b.progress_rows = max(b.progress_rows, min(rows_done, b.row_end - b.row_start))
            w.last_seen = time.time()
            return w.delay_ms

    def submit_result(
        self,
        job_id: str,
        band_index: int,
        worker_id: str,
        raw: bytes,
    ) -> dict[str, Any]:
        with self.lock:
            job = self.get_job(job_id)
            if not (0 <= band_index < len(job.bands)):
                raise IndexError(band_index)
            b = job.bands[band_index]
            w = self.workers.get(worker_id)
            if w is None:
                raise KeyError(worker_id)
            if b.owner != worker_id:
                raise BandConflict(f"行带 #{band_index} 属于 {b.owner}，{worker_id} 无权提交")
            if b.state != RUNNING:
                raise BandConflict(f"行带 #{band_index} 状态为 {b.state}，不能提交结果")
            expected = (b.row_end - b.row_start) * job.cfg.cols
            if len(raw) != expected:
                raise ValueError(
                    f"行带 #{band_index} 数据长度 {len(raw)} != 期望 {expected}"
                    f"（{b.row_end - b.row_start} 行 × {job.cfg.cols} 列 uint8）"
                )
            b.data = raw
            b.state = DONE
            b.finished_at = time.time()
            b.progress_rows = b.row_end - b.row_start
            w.last_seen = time.time()
            w.current_band = None
            w.status = W_DRAINING if w.drain_requested else W_IDLE
            self._event(
                job,
                "band_done",
                band=b.index,
                worker=worker_id,
                bytes=len(raw),
                elapsed_s=round(b.finished_at - (b.started_at or b.finished_at), 3),
            )

            complete = all(x.state == DONE for x in job.bands)
            if complete:
                self._publish(job)
            return {"accepted": True, "complete": complete, "band": b.index}

    # ----------------------------------------------------------------- drain
    def request_drain(self, worker_id: str) -> dict[str, Any]:
        """请求让工作器排空下线。无合格接活方时抛 :class:`DrainRejected`。"""
        with self.lock:
            w = self.workers.get(worker_id)
            if w is None:
                raise KeyError(worker_id)
            job_id = w.job_id
            job = self.jobs.get(job_id) if job_id else None

            if w.drain_requested:
                transferred = [
                    b.index for b in job.bands
                    if job is not None and b.owner == w.id and b.state == CLAIMED
                ]
                return {
                    "accepted": True,
                    "idempotent": True,
                    "worker": worker_id,
                    "target": self._drain_target(w, job_id),
                    "transferred": transferred,
                    "current_band": w.current_band,
                }

            # 接活方必须与该工作器属于同一个任务、在线存活、未在排空。
            candidates = [
                x for x in self.workers.values()
                if x.id != worker_id
                and x.job_id == job_id
                and self._alive(x)
                and not x.drain_requested
                and x.status not in (W_DRAINING, W_DRAINED, W_OFFLINE)
            ]
            if not candidates:
                msg = (
                    f"工作器 {worker_id} 没有可接活的同任务在线工作器，"
                    "拒绝下线；该工作器按原分工继续计算。"
                )
                self._event(job, "drain_rejected", worker=worker_id,
                            reason="NO_FALLBACK_WORKER", message=msg)
                raise DrainRejected("NO_FALLBACK_WORKER", msg)

            target = min(candidates, key=lambda x: self._queued_count(x, job_id or ""))
            w.drain_requested = True
            w.status = W_DRAINING

            transferred: list[int] = []
            if job is not None:
                for b in job.bands:
                    if b.owner == worker_id and b.state == CLAIMED:
                        b.owner = target.id
                        transferred.append(b.index)
                self._event(
                    job,
                    "drain_accepted",
                    worker=worker_id,
                    target=target.id,
                    transferred=transferred,
                    transfer_count=len(transferred),
                    current_band=w.current_band,
                )
            return {
                "accepted": True,
                "worker": worker_id,
                "target": target.id,
                "transferred": transferred,
                "current_band": w.current_band,
            }

    def _drain_target(self, w: Worker, job_id: str | None) -> str | None:
        candidates = [
            x for x in self.workers.values()
            if x.id != w.id and x.job_id == job_id and self._alive(x)
            and not x.drain_requested and x.status not in (W_DRAINING, W_DRAINED, W_OFFLINE)
        ]
        if not candidates:
            return None
        return min(candidates, key=lambda x: self._queued_count(x, job_id or "")).id

    def report_drained(self, worker_id: str) -> Worker:
        with self.lock:
            w = self.workers.get(worker_id)
            if w is None:
                raise KeyError(worker_id)
            w.status = W_DRAINED
            w.drain_requested = True
            w.current_band = None
            w.last_seen = time.time()
            job = self.jobs.get(w.job_id) if w.job_id else None
            self._event(job, "worker_drained", worker=worker_id)
            return w

    def stop_worker(self, worker_id: str) -> Worker:
        """运维/测试用：终止网页托管的工作器进程并标记离线。"""
        with self.lock:
            w = self.workers.get(worker_id)
            if w is None:
                raise KeyError(worker_id)
            if w.proc is not None and w.proc.poll() is None:
                w.proc.terminate()
                try:
                    w.proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    w.proc.kill()
            w.status = W_OFFLINE
            w.current_band = None
            job = self.jobs.get(w.job_id) if w.job_id else None
            self._event(job, "worker_stopped", worker=worker_id)
            return w

    def worker_log_tail(self, worker_id: str, tail: int = 200) -> str:
        w = self.workers.get(worker_id)
        if w is None or not w.log_path or not Path(w.log_path).exists():
            return ""
        try:
            lines = Path(w.log_path).read_text(errors="replace").splitlines()
            return "\n".join(lines[-tail:])
        except OSError:
            return ""

    # ------------------------------------------------------- offline packages
    def get_offline_package(self, pkg_id: str) -> OfflinePackage:
        pkg = self.packages.get(pkg_id)
        if pkg is None:
            raise KeyError(pkg_id)
        return pkg

    def _unstarted_bands(self, job: Job) -> list[Band]:
        """从未开算（仍 claimed、无 started_at、未被离线包锁定）的行带，按序号。"""
        return [
            b for b in job.bands
            if b.state == CLAIMED and b.started_at is None and b.package_id is None
        ]

    def _online_takers(self, job_id: str) -> list[Worker]:
        """同任务、心跳存活、未排空/离线、可以再接行带的工作器。"""
        return [
            w for w in self.workers.values()
            if w.job_id == job_id
            and self._alive(w)
            and not w.drain_requested
            and w.status not in (W_DRAINING, W_DRAINED, W_OFFLINE)
        ]

    def create_offline_package(self, job_id: str, count: int) -> OfflinePackage:
        """从“从未开算”的行带中选出 ``count`` 个打成一个离线包。

        校验与选择全部在锁内、且在任何状态修改之前完成：数量非法、已有
        待回传包或未开算行带不足时抛 :class:`OfflinePackageError`，分工
        原封不动（“包没打成就继续原分工”）。
        """
        if isinstance(count, bool) or not isinstance(count, int) or not (1 <= count <= 8):
            raise OfflinePackageError(
                "BAD_PACKAGE_COUNT", "要派出的行带数必须是 1～8 的整数。", http_status=422
            )
        with self.lock:
            job = self.get_job(job_id)

            pending = [
                p for p in self.packages.values()
                if p.job_id == job_id and p.status == PKG_PENDING
            ]
            if pending:
                old = min(pending, key=lambda p: p.created_at)
                raise OfflinePackageError(
                    "PACKAGE_ALREADY_PENDING",
                    f"任务 {job_id} 每轮最多有一个包待回传：已有离线包 {old.id}"
                    f"（{old.count} 个行带 #{', #'.join(map(str, old.band_indices))}）"
                    "尚未回传。请先上传结果，或在网页撤回该包后再打包。",
                    http_status=409,
                )

            candidates = self._unstarted_bands(job)
            if len(candidates) < count:
                avail = len(candidates)
                self._event(
                    job,
                    "offline_package_rejected",
                    reason="NOT_ENOUGH_UNSTARTED_BANDS",
                    requested=count,
                    available=avail,
                )
                hint = f"；可派数量上限为 {avail}" if avail > 0 else "；当前所有行带都已开算或完成"
                raise OfflinePackageError(
                    "NOT_ENOUGH_UNSTARTED_BANDS",
                    f"从未开算的行带只有 {avail} 个，不足本次要派出的 {count} 个{hint}。"
                    "请把行带数改小到 1～8 且不超过可派数量，或等在线工作器推进后再试；"
                    "本次未生成离线包，原分工继续执行。",
                    http_status=409,
                )

            chosen = candidates[:count]  # 按行带序号取最靠前的未开算带
            pkg_id = f"op-{time.strftime('%Y%m%d-%H%M%S')}-{os.urandom(3).hex()}"
            pkg = OfflinePackage(
                id=pkg_id,
                job_id=job_id,
                epoch=job.epoch,
                count=count,
                band_indices=[b.index for b in chosen],
            )
            self.packages[pkg_id] = pkg
            for b in chosen:
                b.package_id = pkg_id
                b.owner = OFFLINE_OWNER_PREFIX + pkg_id
            self._event(
                job,
                "offline_package_created",
                package=pkg_id,
                count=count,
                bands=[b.index for b in chosen],
                row_ranges=[[b.row_start, b.row_end] for b in chosen],
                owner=OFFLINE_OWNER_PREFIX + pkg_id,
            )
            return pkg

    def package_summary(self, pkg: OfflinePackage, job: Job | None = None) -> dict[str, Any]:
        job = job or self.jobs.get(pkg.job_id)
        bands = []
        if job is not None:
            for idx in pkg.band_indices:
                b = job.bands[idx]
                bands.append({
                    "index": b.index,
                    "row_start": b.row_start,
                    "row_end": b.row_end,
                    "row_count": b.row_end - b.row_start,
                    "state": b.state,
                })
        return {
            "id": pkg.id,
            "job_id": pkg.job_id,
            "epoch": pkg.epoch,
            "count": pkg.count,
            "band_indices": list(pkg.band_indices),
            "bands": bands,
            "status": pkg.status,
            "created_at": round(pkg.created_at, 3),
            "updated_at": round(pkg.updated_at, 3),
            "accepted_at": pkg.accepted_at,
            "withdrawn_at": pkg.withdrawn_at,
            "voided_at": pkg.voided_at,
            "reclaim_worker": pkg.reclaim_worker,
            "result_sha256": pkg.result_sha256,
            "download_url": f"/api/jobs/{pkg.job_id}/offline-packages/{pkg.id}/download",
            "upload_url": f"/api/jobs/{pkg.job_id}/offline-packages/{pkg.id}/upload",
            "withdraw_url": f"/api/jobs/{pkg.job_id}/offline-packages/{pkg.id}/withdraw",
        }

    def submit_offline_package(self, job_id: str, pkg_id: str, payload: Any) -> dict[str, Any]:
        """核对并一次收下整包离线结果。

        核对顺序：包存在且属于本任务 → 包状态（作废/撤回/已收下幂等）→
        包号/行带齐全/数据格式（:func:`terrain.offline_pkg.parse_result_payload`）
        → 锁内原子写入全部行带并尝试发布。
        """
        # 延迟导入：offline_pkg 仅在类型层引用 state，避免循环导入
        from .offline_pkg import OfflineResultFormatError, package_blob_sha256, parse_result_payload

        with self.lock:
            pkg = self.packages.get(pkg_id)
            if pkg is None or pkg.job_id != job_id:
                raise KeyError(pkg_id)
            job = self.get_job(job_id)

            if pkg.status == PKG_VOID:
                raise OfflinePackageError(
                    "PACKAGE_VOID",
                    f"离线包 {pkg_id} 已因任务重置作废，旧包迟交的结果不予收下。",
                    http_status=409,
                )
            if pkg.status == PKG_WITHDRAWN:
                raise OfflinePackageError(
                    "PACKAGE_WITHDRAWN",
                    f"离线包 {pkg_id} 已在网页撤回，包内行带已收回在线工作器分工；"
                    "撤回后旧包迟交结果作废，请勿再上传。",
                    http_status=409,
                )

            try:
                parsed = parse_result_payload(pkg, job, payload)
            except OfflineResultFormatError as exc:
                self._event(
                    job,
                    "offline_upload_rejected",
                    package=pkg_id,
                    code=exc.code,
                    message=exc.message,
                )
                raise OfflinePackageError(exc.code, exc.message, http_status=400) from exc

            blob_hash = package_blob_sha256(parsed)

            if pkg.status == PKG_ACCEPTED:
                # 同一份结果传两次只计一次：内容哈希一致 → 幂等成功，不重复入账
                if pkg.result_sha256 == blob_hash:
                    complete = all(b.state == DONE for b in job.bands)
                    self._event(
                        job,
                        "offline_upload_duplicate",
                        package=pkg_id,
                        result_sha256=blob_hash[:12],
                    )
                    return {
                        "ok": True,
                        "accepted": True,
                        "idempotent": True,
                        "package_id": pkg_id,
                        "bands": list(pkg.band_indices),
                        "complete": complete,
                        "published": job.published_at is not None,
                    }
                raise OfflinePackageError(
                    "PACKAGE_ALREADY_ACCEPTED",
                    f"离线包 {pkg_id} 已整包收下；本次上传内容与首次结果不一致，"
                    "不能覆盖。同一份结果重复上传只会计一次。",
                    http_status=409,
                )

            # PKG_PENDING：防御性确认行带仍由本包锁定
            for pb in parsed:
                b = job.bands[pb.index]
                if b.package_id != pkg_id or b.state != CLAIMED:
                    raise OfflinePackageError(
                        "PACKAGE_STATE_CHANGED",
                        f"行带 #{pb.index} 已不在离线包 {pkg_id} 的待回传状态"
                        f"（package_id={b.package_id}, state={b.state}），不能收下。",
                        http_status=409,
                    )

            now = time.time()
            total_bytes = 0
            for pb in parsed:
                b = job.bands[pb.index]
                b.data = pb.raw
                b.state = DONE
                b.finished_at = now
                b.progress_rows = b.row_end - b.row_start
                total_bytes += len(pb.raw)

            pkg.status = PKG_ACCEPTED
            pkg.accepted_at = now
            pkg.updated_at = now
            pkg.result_sha256 = blob_hash

            self._event(
                job,
                "offline_package_accepted",
                package=pkg_id,
                count=len(parsed),
                bands=[pb.index for pb in parsed],
                bytes=total_bytes,
                result_sha256=blob_hash[:12],
                worker=OFFLINE_OWNER_PREFIX + pkg_id,
            )

            complete = all(b.state == DONE for b in job.bands)
            if complete:
                self._publish(job)
            return {
                "ok": True,
                "accepted": True,
                "idempotent": False,
                "package_id": pkg_id,
                "bands": list(pkg.band_indices),
                "bytes": total_bytes,
                "complete": complete,
                "published": job.published_at is not None,
                "publish_url": f"/api/jobs/{job_id}/slope.png" if job.published_at else None,
            }

    def withdraw_offline_package(self, job_id: str, pkg_id: str) -> dict[str, Any]:
        """撤回丢失的离线包。

        仅当存在同任务、在线存活、未排空的工作器时，才把包内行带收回
        该工作器名下的正常 claimed 派工池；否则 409 拒绝，包保持待回传。
        撤回成功后旧包的迟交上传一律作废（上传侧按状态拒绝）。
        """
        with self.lock:
            pkg = self.packages.get(pkg_id)
            if pkg is None or pkg.job_id != job_id:
                raise KeyError(pkg_id)
            job = self.get_job(job_id)

            if pkg.status == PKG_WITHDRAWN:
                return {
                    "ok": True, "withdrawn": True, "idempotent": True,
                    "package_id": pkg_id, "target": pkg.reclaim_worker,
                    "reclaimed": list(pkg.band_indices),
                }
            if pkg.status == PKG_ACCEPTED:
                raise OfflinePackageError(
                    "PACKAGE_ALREADY_ACCEPTED",
                    f"离线包 {pkg_id} 已回传并收下，不能撤回。",
                    http_status=409,
                )
            if pkg.status == PKG_VOID:
                raise OfflinePackageError(
                    "PACKAGE_VOID",
                    f"离线包 {pkg_id} 已随任务重置作废，无需撤回。",
                    http_status=409,
                )

            takers = self._online_takers(job_id)
            if not takers:
                msg = (
                    f"撤回离线包 {pkg_id} 需要有同任务的在线工作器接手 {pkg.count} 个行带；"
                    "当前没有在线且可接活的工作器，撤回被拒绝，该包保持待回传。"
                    "请先启动/网页加入一台工作器后再撤回；若离线结果仍可能送达，也可继续等待上传。"
                )
                self._event(
                    job,
                    "offline_withdraw_rejected",
                    package=pkg_id,
                    reason="NO_ONLINE_WORKER",
                    bands=list(pkg.band_indices),
                )
                raise OfflinePackageError("NO_ONLINE_WORKER", msg, http_status=409)

            target = min(takers, key=lambda w: self._queued_count(w, job_id))
            reclaimed: list[int] = []
            for idx in pkg.band_indices:
                b = job.bands[idx]
                if b.package_id == pkg.id and b.state == CLAIMED:
                    b.package_id = None
                    b.owner = target.id
                    reclaimed.append(idx)

            now = time.time()
            pkg.status = PKG_WITHDRAWN
            pkg.withdrawn_at = now
            pkg.updated_at = now
            pkg.reclaim_worker = target.id
            self._event(
                job,
                "offline_package_withdrawn",
                package=pkg_id,
                target=target.id,
                reclaimed=reclaimed,
                bands=reclaimed,
            )
            return {
                "ok": True,
                "withdrawn": True,
                "idempotent": False,
                "package_id": pkg_id,
                "target": target.id,
                "reclaimed": reclaimed,
            }

    # ---------------------------------------------------------------- publish
    def _publish(self, job: Job) -> None:
        arrs: list[np.ndarray] = []
        for b in job.bands:
            assert b.data is not None
            arr = np.frombuffer(b.data, dtype=np.uint8).reshape(
                b.row_end - b.row_start, job.cfg.cols
            )
            arrs.append(arr)
        gray = np.concatenate(arrs, axis=0)
        if gray.shape != (job.cfg.rows, job.cfg.cols):
            raise RuntimeError(f"拼装结果形状异常: {gray.shape}")
        job.gray_array = gray
        gray_png, color_png = encode_slope_pngs(gray)
        job.gray_png = gray_png
        job.color_png = color_png
        job.published_at = time.time()

        # 落盘留档（best-effort），方便 Docker 卷 / 本机直接查看成品
        try:
            job_dir = self.output_dir / "by-job" / job.id
            job_dir.mkdir(parents=True, exist_ok=True)
            paths = [
                job_dir / "slope.png",
                job_dir / "slope-color.png",
                job_dir / "elevation.png",
            ]
            paths[0].write_bytes(gray_png)
            paths[1].write_bytes(color_png)
            if job.elev_png is not None:
                paths[2].write_bytes(job.elev_png)
            job.output_files = [str(p) for p in paths]
            if job.id == "main":
                (self.output_dir / "slope.png").write_bytes(gray_png)
                (self.output_dir / "slope-color.png").write_bytes(color_png)
        except OSError as exc:  # 落盘失败不影响发布
            job.output_files.append(f"write-error: {exc}")

        owners = sorted({b.owner for b in job.bands})
        self._event(
            job,
            "job_published",
            job_id=job.id,
            duration_s=round(job.published_at - job.created_at, 2),
            rows=job.cfg.rows,
            cols=job.cfg.cols,
            band_count=len(job.bands),
            workers=owners,
            png_bytes=len(gray_png),
        )

    # ------------------------------------------------------------------ reaper
    def start_reaper(self) -> None:
        if self._reaper_thread is not None:
            return
        self._reaper_thread = threading.Thread(
            target=self._reap_loop, name="worker-reaper", daemon=True
        )
        self._reaper_thread.start()

    def _reap_loop(self) -> None:
        while not self._reaper_stop.wait(REAP_INTERVAL_S):
            try:
                self.reap_once()
            except Exception:  # 守护线程不能死
                pass

    def reap_once(self) -> None:
        now = time.time()
        with self.lock:
            for w in list(self.workers.values()):
                if w.proc is not None:
                    rc = w.proc.poll()
                    if rc is not None and w.status not in (W_DRAINED, W_OFFLINE):
                        w.status = W_OFFLINE
                        job = self.jobs.get(w.job_id) if w.job_id else None
                        self._event(job, "worker_exited", worker=w.id, returncode=rc)
                elif (
                    w.status in (W_IDLE, W_BUSY, W_DRAINING)
                    and now - w.last_seen > HEARTBEAT_TIMEOUT_S
                ):
                    w.status = W_OFFLINE
                    job = self.jobs.get(w.job_id) if w.job_id else None
                    self._event(job, "worker_offline_timeout", worker=w.id,
                                last_seen_age_s=round(now - w.last_seen, 1))

    def shutdown(self) -> None:
        self._reaper_stop.set()
        with self.lock:
            for w in self.workers.values():
                if w.proc is not None and w.proc.poll() is None:
                    w.proc.terminate()

    # -------------------------------------------------------------- snapshot
    def snapshot(self, job_id: str) -> dict[str, Any]:
        with self.lock:
            job = self.get_job(job_id)
            now = time.time()
            bands = [
                {
                    "index": b.index,
                    "row_start": b.row_start,
                    "row_end": b.row_end,
                    "row_count": b.row_end - b.row_start,
                    "state": b.state,
                    "owner": b.owner,
                    "package_id": b.package_id,
                    "progress_rows": b.progress_rows,
                    "started_at": b.started_at,
                    "finished_at": b.finished_at,
                }
                for b in job.bands
            ]
            workers = [
                {
                    "id": w.id,
                    "status": w.status,
                    "job_id": w.job_id,
                    "pid": w.pid,
                    "spawned": w.spawned,
                    "delay_per_row_ms": w.delay_ms,
                    "drain_requested": w.drain_requested,
                    "current_band": w.current_band,
                    "last_seen_age_s": round(now - w.last_seen, 2),
                    "alive": self._alive(w, now),
                    "has_log": bool(w.log_path),
                    "note": w.note,
                }
                for w in self.workers.values()
                if w.job_id == job_id
            ]
            done = sum(1 for b in job.bands if b.state == DONE)
            rows_done = sum(
                b.progress_rows if b.state == RUNNING else (
                    b.row_end - b.row_start if b.state == DONE else 0
                )
                for b in job.bands
            )
            return {
                "server_time": round(now, 3),
                "job": {
                    "id": job.id,
                    "epoch": job.epoch,
                    "config": job.cfg.to_dict(),
                    "created_at": job.created_at,
                    "published_at": job.published_at,
                    "status": "published" if job.published_at else "running",
                    "band_total": len(job.bands),
                    "band_done": done,
                    "rows_total": job.cfg.rows,
                    "rows_done": rows_done,
                    "duration_s": round(
                        (job.published_at or now) - job.created_at, 2
                    ),
                    "output_files": job.output_files,
                },
                "bands": bands,
                "workers": workers,
                "offline_packages": [
                    self.package_summary(p, job)
                    for p in self.packages.values()
                    if p.job_id == job_id
                ],
                "offline_available": len(self._unstarted_bands(job)),
                "events": list(job.events[-MAX_EVENTS_PER_JOB:]),
                "urls": {
                    "state": f"/api/jobs/{job.id}/state",
                    "elevation": f"/api/jobs/{job.id}/elevation.png?epoch={job.epoch}",
                    "slope_gray": f"/api/jobs/{job.id}/slope.png",
                    "slope_color": f"/api/jobs/{job.id}/slope-color.png",
                },
            }
