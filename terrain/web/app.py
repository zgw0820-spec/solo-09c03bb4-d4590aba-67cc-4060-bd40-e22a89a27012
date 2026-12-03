"""FastAPI 地形坡度出图服务。

启动：
    uvicorn terrain.web.app:app --host 0.0.0.0 --port 8000

环境变量：
    OUTPUT_DIR           成品/日志落盘目录（默认仓库根/output）
    TERRAIN_SPAWN_API    网页“加入工作器”时拉起的子进程回调本服务的地址
"""
from __future__ import annotations

import base64
import binascii
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
import numpy as np

from ..state import (
    BandConflict,
    Coordinator,
    DrainRejected,
    JobConfig,
    JobNotFound,
    OfflinePackageError,
)
from ..offline_pkg import build_package_zip
from ..terrain import DEFAULT_SEED

REPO_ROOT = Path(__file__).resolve().parents[2]
STATIC_DIR = Path(__file__).resolve().parent / "static"
OUTPUT_DIR = Path(os.environ.get("OUTPUT_DIR", str(REPO_ROOT / "output")))
SPAWN_API = os.environ.get("TERRAIN_SPAWN_API", "http://127.0.0.1:8000")
MAIN_JOB = "main"

coordinator = Coordinator(OUTPUT_DIR)


@asynccontextmanager
async def lifespan(app: FastAPI):
    coordinator.start_reaper()
    if MAIN_JOB not in coordinator.jobs:
        coordinator.create_job(MAIN_JOB, JobConfig(), initial_worker="worker-1")
    yield
    coordinator.shutdown()


app = FastAPI(
    title="地形坡度出图 · 3×3 Sobel 分布式行带渲染",
    version="1.0.0",
    description="FastAPI 协调器 + 可加入/排空的工作器，输出与单台整图一致的坡度 PNG。",
    lifespan=lifespan,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# ---------------------------------------------------------------------------
# 请求模型
# ---------------------------------------------------------------------------
class JobCreateIn(BaseModel):
    id: str | None = None
    rows: int = Field(default=512, ge=32, le=2048)
    cols: int = Field(default=512, ge=32, le=2048)
    band_rows: int = Field(default=8, ge=1, le=256)
    seed: int = DEFAULT_SEED
    default_delay_ms: int = Field(default=40, ge=0, le=500)
    initial_worker: str = "worker-1"


class ResetIn(JobCreateIn):
    id: str | None = MAIN_JOB


class RegisterIn(BaseModel):
    id: str
    job_id: str | None = MAIN_JOB
    pid: int | None = None


class JoinIn(BaseModel):
    job_id: str = MAIN_JOB
    worker_id: str = "worker-2"


class HeartbeatIn(BaseModel):
    status: str | None = None
    current_band: int | None = None
    job_id: str | None = MAIN_JOB


class SpeedIn(BaseModel):
    delay_per_row_ms: int = Field(ge=0, le=500)


class ClaimIn(BaseModel):
    job_id: str = MAIN_JOB


class ProgressIn(BaseModel):
    worker_id: str
    rows_done: int = Field(ge=0)


class ResultIn(BaseModel):
    worker_id: str
    data_b64: str


class OfflinePackCreateIn(BaseModel):
    # 题目要求：在出图页填写要派出的行带数（1～8）
    count: int = Field(..., ge=1, le=8, description="要打包派出的未开算行带数（1～8）")


class OfflineWithdrawIn(BaseModel):
    note: str | None = None


# ---------------------------------------------------------------------------
# 健康检查 / 页面
# ---------------------------------------------------------------------------
@app.get("/api/health")
def health() -> dict[str, Any]:
    return {"ok": True, "service": "terrain-slope", "jobs": list(coordinator.jobs)}


@app.get("/")
def index() -> FileResponse:
    return FileResponse(str(STATIC_DIR / "index.html"))


# ---------------------------------------------------------------------------
# 任务
# ---------------------------------------------------------------------------
@app.post("/api/jobs")
def create_job(body: JobCreateIn) -> dict[str, Any]:
    job_id = body.id or f"job-{os.urandom(4).hex()}"
    if job_id in coordinator.jobs:
        raise HTTPException(status_code=409, detail=f"任务 {job_id} 已存在")
    cfg = JobConfig(
        rows=body.rows,
        cols=body.cols,
        band_rows=body.band_rows,
        seed=body.seed,
        default_delay_ms=body.default_delay_ms,
    )
    job = coordinator.create_job(job_id, cfg, initial_worker=body.initial_worker)
    return {"ok": True, "job_id": job.id, "config": job.cfg.to_dict()}


@app.post("/api/jobs/{job_id}/reset")
def reset_job(job_id: str, body: ResetIn | None = None) -> dict[str, Any]:
    body = body or ResetIn()
    cfg = JobConfig(
        rows=body.rows,
        cols=body.cols,
        band_rows=body.band_rows,
        seed=body.seed,
        default_delay_ms=body.default_delay_ms,
    )
    job = coordinator.create_job(job_id, cfg, initial_worker=body.initial_worker, replace=True)
    return {"ok": True, "job_id": job.id, "epoch": job.epoch, "config": job.cfg.to_dict()}


@app.get("/api/jobs")
def list_jobs() -> dict[str, Any]:
    return {"jobs": [{"id": j.id, "status": "published" if j.published_at else "running",
                      "bands": len(j.bands)} for j in coordinator.jobs.values()]}


@app.get("/api/jobs/{job_id}/state")
def job_state(job_id: str) -> dict[str, Any]:
    try:
        return coordinator.snapshot(job_id)
    except JobNotFound:
        raise HTTPException(status_code=404, detail=f"任务 {job_id} 不存在")


@app.get("/api/jobs/{job_id}/spec")
def job_spec(job_id: str) -> dict[str, Any]:
    try:
        job = coordinator.get_job(job_id)
    except JobNotFound:
        raise HTTPException(status_code=404, detail=f"任务 {job_id} 不存在")
    return {"job_id": job.id, "epoch": job.epoch, "config": job.cfg.to_dict()}


@app.get("/api/jobs/{job_id}/elevation")
def job_elevation(job_id: str) -> Response:
    """返回内置高程栅格原始 float64（小端）字节，供工作器拉取同一份输入。"""
    try:
        job = coordinator.get_job(job_id)
    except JobNotFound:
        raise HTTPException(status_code=404, detail=f"任务 {job_id} 不存在")
    raw = np.ascontiguousarray(job.elev, dtype=np.float64).tobytes()
    return Response(
        content=raw,
        media_type="application/octet-stream",
        headers={
            "X-Rows": str(job.cfg.rows),
            "X-Cols": str(job.cfg.cols),
            "X-Dtype": "float64",
            "Cache-Control": "no-store",
        },
    )


@app.get("/api/jobs/{job_id}/elevation.png")
def job_elevation_png(job_id: str) -> Response:
    try:
        job = coordinator.get_job(job_id)
    except JobNotFound:
        raise HTTPException(status_code=404, detail=f"任务 {job_id} 不存在")
    return Response(content=job.elev_png, media_type="image/png",
                    headers={"Cache-Control": "no-store"})


@app.get("/api/jobs/{job_id}/slope.png")
def job_slope_gray(job_id: str) -> Response:
    try:
        job = coordinator.get_job(job_id)
    except JobNotFound:
        raise HTTPException(status_code=404, detail=f"任务 {job_id} 不存在")
    if job.gray_png is None:
        raise HTTPException(status_code=404, detail="全图尚未齐套，坡度 PNG 未发布")
    return Response(content=job.gray_png, media_type="image/png",
                    headers={"Cache-Control": "no-store"})


@app.get("/api/jobs/{job_id}/slope-color.png")
def job_slope_color(job_id: str) -> Response:
    try:
        job = coordinator.get_job(job_id)
    except JobNotFound:
        raise HTTPException(status_code=404, detail=f"任务 {job_id} 不存在")
    if job.color_png is None:
        raise HTTPException(status_code=404, detail="全图尚未齐套，彩色坡度 PNG 未发布")
    return Response(content=job.color_png, media_type="image/png",
                    headers={"Cache-Control": "no-store"})


@app.get("/api/jobs/{job_id}/events")
def job_events(job_id: str) -> dict[str, Any]:
    try:
        job = coordinator.get_job(job_id)
    except JobNotFound:
        raise HTTPException(status_code=404, detail=f"任务 {job_id} 不存在")
    return {"job_id": job_id, "events": list(job.events)}


# ---------------------------------------------------------------------------
# 工作器
# ---------------------------------------------------------------------------
@app.post("/api/workers/register")
def worker_register(body: RegisterIn) -> dict[str, Any]:
    w = coordinator.register_worker(body.id, body.job_id, body.pid)
    return {
        "ok": True,
        "worker_id": w.id,
        "delay_per_row_ms": w.delay_ms,
        "drain": w.drain_requested,
    }


@app.post("/api/workers/join")
def worker_join(body: JoinIn, request: Request) -> dict[str, Any]:
    api_base = SPAWN_API or f"{request.url.scheme}://{request.url.netloc}"
    try:
        w, created = coordinator.join_via_web(body.worker_id, body.job_id, api_base)
    except JobNotFound:
        raise HTTPException(status_code=404, detail=f"任务 {body.job_id} 不存在")
    return {
        "ok": True,
        "worker_id": w.id,
        "created": created,
        "pid": w.pid,
        "job_id": w.job_id,
        "delay_per_row_ms": w.delay_ms,
        "log_path": w.log_path,
    }


@app.get("/api/workers")
def list_workers() -> dict[str, Any]:
    return {"workers": [
        {"id": w.id, "status": w.status, "job_id": w.job_id,
         "delay_per_row_ms": w.delay_ms, "alive": coordinator._alive(w),
         "current_band": w.current_band, "drain_requested": w.drain_requested}
        for w in coordinator.workers.values()
    ]}


@app.get("/api/workers/{worker_id}")
def get_worker(worker_id: str) -> dict[str, Any]:
    w = coordinator.workers.get(worker_id)
    if w is None:
        raise HTTPException(status_code=404, detail=f"工作器 {worker_id} 未注册")
    return {
        "id": w.id, "status": w.status, "job_id": w.job_id, "pid": w.pid,
        "spawned": w.spawned, "delay_per_row_ms": w.delay_ms,
        "drain_requested": w.drain_requested, "current_band": w.current_band,
        "last_seen": w.last_seen, "alive": coordinator._alive(w),
        "log_path": w.log_path,
    }


@app.get("/api/workers/{worker_id}/log")
def worker_log(worker_id: str, tail: int = 200) -> dict[str, Any]:
    if worker_id not in coordinator.workers:
        raise HTTPException(status_code=404, detail=f"工作器 {worker_id} 未注册")
    return {"worker_id": worker_id, "log": coordinator.worker_log_tail(worker_id, tail)}


@app.post("/api/workers/{worker_id}/heartbeat")
def worker_heartbeat(worker_id: str, body: HeartbeatIn) -> dict[str, Any]:
    try:
        w = coordinator.heartbeat(worker_id, body.status, body.current_band, body.job_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"工作器 {worker_id} 未注册")
    return {"ok": True, "delay_per_row_ms": w.delay_ms, "drain": w.drain_requested}


@app.post("/api/workers/{worker_id}/speed")
def worker_speed(worker_id: str, body: SpeedIn) -> dict[str, Any]:
    try:
        w = coordinator.set_speed(worker_id, body.delay_per_row_ms)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"工作器 {worker_id} 未注册")
    return {"ok": True, "worker_id": w.id, "delay_per_row_ms": w.delay_ms}


@app.post("/api/workers/{worker_id}/drain")
def worker_drain(worker_id: str) -> JSONResponse:
    try:
        result = coordinator.request_drain(worker_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"工作器 {worker_id} 未注册")
    except DrainRejected as exc:
        return JSONResponse(status_code=409, content={"ok": False, "code": exc.code, "detail": exc.message})
    return JSONResponse(status_code=200, content={"ok": True, **result})


@app.post("/api/workers/{worker_id}/drained")
def worker_drained(worker_id: str) -> dict[str, Any]:
    try:
        w = coordinator.report_drained(worker_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"工作器 {worker_id} 未注册")
    return {"ok": True, "worker_id": w.id, "status": w.status}


@app.post("/api/workers/{worker_id}/stop")
def worker_stop(worker_id: str) -> dict[str, Any]:
    try:
        w = coordinator.stop_worker(worker_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"工作器 {worker_id} 未注册")
    return {"ok": True, "worker_id": w.id, "status": w.status}


@app.post("/api/workers/{worker_id}/claim-next")
def claim_next(worker_id: str, body: ClaimIn) -> dict[str, Any]:
    try:
        return coordinator.claim_next(worker_id, body.job_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"工作器 {worker_id} 未注册")
    except JobNotFound:
        raise HTTPException(status_code=404, detail=f"任务 {body.job_id} 不存在")


# ---------------------------------------------------------------------------
# 行带进度 / 结果
# ---------------------------------------------------------------------------
@app.post("/api/bands/{job_id}/{band_index}/progress")
def band_progress(job_id: str, band_index: int, body: ProgressIn) -> dict[str, Any]:
    try:
        delay = coordinator.report_progress(job_id, band_index, body.worker_id, body.rows_done)
    except JobNotFound:
        raise HTTPException(status_code=404, detail=f"任务 {job_id} 不存在")
    except IndexError:
        raise HTTPException(status_code=404, detail=f"行带 #{band_index} 不存在")
    except BandConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except KeyError:
        raise HTTPException(status_code=404, detail="工作器未注册")
    return {"ok": True, "delay_per_row_ms": delay}


@app.post("/api/bands/{job_id}/{band_index}/result")
def band_result(job_id: str, band_index: int, body: ResultIn) -> dict[str, Any]:
    try:
        raw = base64.b64decode(body.data_b64, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(status_code=400, detail="data_b64 不是合法的 Base64")
    try:
        result = coordinator.submit_result(job_id, band_index, body.worker_id, raw)
    except JobNotFound:
        raise HTTPException(status_code=404, detail=f"任务 {job_id} 不存在")
    except IndexError:
        raise HTTPException(status_code=404, detail=f"行带 #{band_index} 不存在")
    except BandConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except KeyError:
        raise HTTPException(status_code=404, detail="工作器未注册")
    return result


# ---------------------------------------------------------------------------
# 离线外业包（断网电脑帮忙算坡度）
# ---------------------------------------------------------------------------
def _offline_error(exc: OfflinePackageError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.http_status,
        content={"ok": False, "code": exc.code, "detail": exc.message},
    )


@app.post("/api/jobs/{job_id}/offline-packages", status_code=201)
def create_offline_package(job_id: str, body: OfflinePackCreateIn) -> dict[str, Any]:
    """从该任务“从未开算”的行带中打包 ``count``（1～8）个离线包。

    成功返回包摘要（含下载/上传/撤回 URL）；行带不足、已有待回传包等
    情况返回 4xx + 中文说明，且不改动任何现有分工。
    """
    try:
        pkg = coordinator.create_offline_package(job_id, body.count)
    except JobNotFound:
        raise HTTPException(status_code=404, detail=f"任务 {job_id} 不存在")
    except OfflinePackageError as exc:
        return _offline_error(exc)
    job = coordinator.get_job(job_id)
    summary = coordinator.package_summary(pkg, job)
    return {"ok": True, "package": summary}


@app.get("/api/jobs/{job_id}/offline-packages")
def list_offline_packages(job_id: str) -> dict[str, Any]:
    try:
        job = coordinator.get_job(job_id)
    except JobNotFound:
        raise HTTPException(status_code=404, detail=f"任务 {job_id} 不存在")
    return {
        "job_id": job_id,
        "available_unstarted": len(coordinator._unstarted_bands(job)),
        "packages": [
            coordinator.package_summary(p, job)
            for p in coordinator.packages.values()
            if p.job_id == job_id
        ],
    }


@app.get("/api/jobs/{job_id}/offline-packages/{pkg_id}/download")
def download_offline_package(job_id: str, pkg_id: str) -> Response:
    """下载离线包 ZIP（manifest + elevation.bin + compute_offline.py + 说明）。"""
    try:
        pkg = coordinator.get_offline_package(pkg_id)
        job = coordinator.get_job(job_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"离线包 {pkg_id} 不存在")
    except JobNotFound:
        raise HTTPException(status_code=404, detail=f"任务 {job_id} 不存在")
    if pkg.job_id != job_id:
        raise HTTPException(status_code=404, detail=f"离线包 {pkg_id} 不属于任务 {job_id}")
    try:
        zip_bytes = build_package_zip(pkg, job)
    except Exception as exc:  # 打包失败不应影响服务
        raise HTTPException(status_code=500, detail=f"离线包打包失败：{exc}") from exc
    filename = f"offline-package-{pkg.id}.zip"
    return Response(
        content=zip_bytes,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Package-Id": pkg.id,
            "X-Package-Bands": ",".join(map(str, pkg.band_indices)),
            "Cache-Control": "no-store",
        },
    )


@app.post("/api/jobs/{job_id}/offline-packages/{pkg_id}/upload")
def upload_offline_package(job_id: str, pkg_id: str, payload: dict[str, Any]) -> JSONResponse:
    """上传断网电脑用包内命令算出的结果 JSON。

    核对包号、行带是否齐全、Base64/字节长度/SHA-256 格式；通过后在
    协调器锁内一次收下整包。同一份结果重复上传返回幂等成功（只计一次）；
    撤回/重置后的旧包迟交返回 409 作废。
    """
    try:
        result = coordinator.submit_offline_package(job_id, pkg_id, payload)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"离线包 {pkg_id} 不存在或不属于任务 {job_id}")
    except JobNotFound:
        raise HTTPException(status_code=404, detail=f"任务 {job_id} 不存在")
    except OfflinePackageError as exc:
        return _offline_error(exc)
    return JSONResponse(status_code=200, content=result)


@app.post("/api/jobs/{job_id}/offline-packages/{pkg_id}/withdraw")
def withdraw_offline_package(
    job_id: str, pkg_id: str, body: OfflineWithdrawIn | None = None
) -> JSONResponse:
    """撤回丢失的离线包；有同任务在线工作器时才收回行带。"""
    try:
        result = coordinator.withdraw_offline_package(job_id, pkg_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"离线包 {pkg_id} 不存在或不属于任务 {job_id}")
    except JobNotFound:
        raise HTTPException(status_code=404, detail=f"任务 {job_id} 不存在")
    except OfflinePackageError as exc:
        return _offline_error(exc)
    return JSONResponse(status_code=200, content={"ok": True, **result})
