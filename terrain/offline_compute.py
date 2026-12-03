#!/usr/bin/env python3
"""离线外业包计算脚本（随离线包 ZIP 一起分发，**仅依赖 Python 3 标准库**）。

场景：外业电脑没有网络、也没有安装 numpy/PIL，但解压网页下载的
``offline-package-<package_id>.zip`` 后，在解压目录执行::

    python compute_offline.py

脚本读取同目录 ``manifest.json`` 与 ``elevation.bin``（服务端同一份
float64 高程的小端原始字节），用与服务端 ``terrain/slope.py`` 完全相同的
3×3 Sobel 表达式、运算分组与量化顺序，逐行算出包内各人行带的坡度灰度，
写出 ``offline-result-<package_id>.json``（含每个行带的 Base64 uint8 与
SHA-256）。回到出图页「离线外业包」面板选择该 JSON 上传即可。

也可以在仓库中直接对一个已解压的包目录运行（自检/集成脚本使用）::

    python terrain/offline_compute.py --pkg-dir /path/to/extracted/pkg \
        --out /path/to/offline-result.json

注意：本文件被 ``terrain/offline_pkg.py`` 原样打入 ZIP（包内文件名
``compute_offline.py``），因此这里只能使用标准库，且不要 import 仓库内
其他模块——断网电脑上没有这份代码。
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import math
import sys
import time
from array import array
from pathlib import Path
from typing import Any

PACKAGE_FORMAT = "gsb-terrain-offline-package"
PACKAGE_FORMAT_VERSION = 1
RESULT_FORMAT = "gsb-terrain-offline-result"
RESULT_FORMAT_VERSION = 1
SCRIPT_TOOL = "compute_offline.py"


def load_elevation(path: Path, rows: int, cols: int) -> array.array:
    """读取 ``elevation.bin``：row-major 的 float64 小端原始字节。"""
    raw = path.read_bytes()
    need = int(rows) * int(cols) * 8
    if len(raw) != need:
        raise SystemExit(
            f"[离线计算] 高程文件 {path.name} 为 {len(raw)} 字节，"
            f"与 {rows}×{cols}×8={need} 字节不符；请重新下载完整离线包。"
        )
    elev = array("d")
    elev.frombytes(raw)
    if sys.byteorder != "little":
        elev.byteswap()  # 大端机器（罕见）上转为本地双精度后按下标取值
    if len(elev) != int(rows) * int(cols):
        raise SystemExit(f"[离线计算] 高程元素数 {len(elev)} 与 {rows}×{cols} 不一致")
    return elev


def gray_row_scalar(
    z: array.array | list[float],
    rows: int,
    cols: int,
    i: int,
    cell_size_m: float,
    vmax_deg: float,
) -> bytes:
    """计算单个输出行的坡度灰度（纯标量 double）。

    运算顺序与 ``terrain/slope.py::slope_gray_row`` 中每个输出像素的
    表达式逐字对应（边界 edge 复制 = 下标钳制），量化同样是
    ``round(deg / vmax * 255)`` 后裁剪到 0..255（Python 内置 round 与
    numpy ``np.round`` 同为二进制浮点的四舍六入五成双），因此结果字节
    与在线 numpy 路径逐像素相同。
    """
    out = bytearray(cols)
    # 3×3 邻域的行下标（边界 edge 复制）
    it = i - 1 if i > 0 else 0
    ib = i + 1 if i + 1 < rows else rows - 1
    i0 = i
    for j in range(cols):
        jl = j - 1 if j > 0 else 0
        jr = j + 1 if j + 1 < cols else cols - 1

        def zval(r: int, c: int) -> float:
            return z[r * cols + c]

        # Gx（Sobel 左列 vs 右列，中间行权重 2）——与 slope_gray_row 同分组
        gx = (
            zval(it, jr) + 2.0 * zval(i0, jr) + zval(ib, jr)
        ) - (
            zval(it, jl) + 2.0 * zval(i0, jl) + zval(ib, jl)
        )
        # Gy（上行 vs 下行，中间列权重 2）
        gy = (
            zval(ib, jl) + 2.0 * zval(ib, j) + zval(ib, jr)
        ) - (
            zval(it, jl) + 2.0 * zval(it, j) + zval(it, jr)
        )
        mag = math.hypot(gx, gy)
        # 与 slope_gray_full/row 同一顺序：atan(mag / 像元地面尺寸) 再转角度
        deg = math.degrees(math.atan(mag / float(cell_size_m)))
        q = round(deg / float(vmax_deg) * 255.0)
        if q < 0:
            q = 0
        elif q > 255:
            q = 255
        out[j] = q & 0xFF
    return bytes(out)


def build_result_payload(manifest: dict[str, Any], pkg_dir: Path) -> dict[str, Any]:
    """按 manifest 计算包内全部行带，构造上传结果 JSON 对象。"""
    if manifest.get("format") != PACKAGE_FORMAT:
        raise SystemExit(
            f"[离线计算] manifest.format={manifest.get('format')!r}，"
            f"不是 {PACKAGE_FORMAT} 包；请确认解压的是网页下载的离线包。"
        )
    version = manifest.get("version")
    if version not in (PACKAGE_FORMAT_VERSION,):
        raise SystemExit(f"[离线计算] 不支持的包版本 version={version!r}（本脚本支持 v{PACKAGE_FORMAT_VERSION}）")

    pkg_id = str(manifest["package_id"])
    job_id = str(manifest["job_id"])
    epoch = int(manifest.get("epoch", 1))
    grid = manifest["grid"]
    rows = int(grid["rows"])
    cols = int(grid["cols"])
    slope = manifest.get("slope", {})
    cell_size_m = float(slope.get("cell_size_m", 50.0))
    vmax_deg = float(slope.get("vmax_deg", 45.0))

    elev_name = str(grid.get("elevation_file", "elevation.bin"))
    z = load_elevation(pkg_dir / elev_name, rows, cols)

    band_entries: list[dict[str, Any]] = []
    total_bytes = 0
    for b in manifest.get("bands", []):
        idx = int(b["index"])
        r0 = int(b["row_start"])
        r1 = int(b["row_end"])
        if not (0 <= r0 < r1 <= rows):
            raise SystemExit(f"[离线计算] 行带 #{idx} 行范围 [{r0},{r1}) 非法")
        parts = []
        for row in range(r0, r1):
            parts.append(
                gray_row_scalar(z, rows, cols, row, cell_size_m, vmax_deg)
            )
        raw = b"".join(parts)
        expected = (r1 - r0) * cols
        if len(raw) != expected:
            raise SystemExit(f"[离线计算] 行带 #{idx} 输出 {len(raw)} 字节 != 期望 {expected}")
        digest = hashlib.sha256(raw).hexdigest()
        band_entries.append(
            {
                "index": idx,
                "row_start": r0,
                "row_end": r1,
                "row_count": r1 - r0,
                "col_count": cols,
                "bytes": len(raw),
                "sha256": digest,
                "gray_b64": base64.b64encode(raw).decode("ascii"),
            }
        )
        total_bytes += len(raw)
        print(
            f"[离线计算] ✓ 行带 #{idx}：输出行 {r0}–{r1 - 1}，"
            f"{r1 - r0}×{cols} = {len(raw)} 字节，sha256={digest[:12]}…",
            flush=True,
        )

    return {
        "format": RESULT_FORMAT,
        "version": RESULT_FORMAT_VERSION,
        "package_id": pkg_id,
        "job_id": job_id,
        "epoch": epoch,
        "tool": SCRIPT_TOOL,
        "tool_version": RESULT_FORMAT_VERSION,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "band_count": len(band_entries),
        "total_bytes": total_bytes,
        "bands": band_entries,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="离线外业包计算：用包内高程在断网电脑上算出行带坡度结果 JSON"
    )
    parser.add_argument(
        "--pkg-dir",
        default=str(Path(__file__).resolve().parent),
        help="解压后的离线包目录（默认脚本所在目录，即 ZIP 解压目录）",
    )
    parser.add_argument(
        "--out",
        default=None,
        help="结果 JSON 输出路径（默认写入包目录下 offline-result-<包号>.json）",
    )
    args = parser.parse_args(argv)

    pkg_dir = Path(args.pkg_dir).resolve()
    manifest_path = pkg_dir / "manifest.json"
    if not manifest_path.is_file():
        print(
            f"[离线计算] 找不到 {manifest_path}。\n"
            "请先把网页下载的 offline-package-*.zip 解压到一个空目录，"
            "再在该目录运行 python compute_offline.py（或用 --pkg-dir 指定）。",
            file=sys.stderr,
        )
        return 2

    print(f"[离线计算] 包目录：{pkg_dir}", flush=True)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    payload = build_result_payload(manifest, pkg_dir)

    pkg_id = payload["package_id"]
    out_path = Path(args.out).resolve() if args.out else (
        pkg_dir / f"offline-result-{pkg_id}.json"
    )
    out_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(flush=True)
    print(f"[离线计算] 全部 {payload['band_count']} 个行带计算完成，共 {payload['total_bytes']} 字节。", flush=True)
    print(f"[离线计算] 结果已写出：{out_path}", flush=True)
    print("[离线计算] 下一步：回到出图网页 →「离线外业包」面板 → 选择该 JSON 上传，"
          "核对包号/行带/格式通过后整包一次收下。", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
