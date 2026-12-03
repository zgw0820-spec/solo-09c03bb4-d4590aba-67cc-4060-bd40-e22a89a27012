"""离线外业包：打包下载、结果校验。

一个离线包（ZIP）内含：

* ``manifest.json`` —— 包号、任务/epoch、参数、包内行带与行范围；
* ``elevation.bin`` —— 协调器持有的同一份 float64 高程（小端原始字节，
  与 ``GET /api/jobs/{id}/elevation`` 同比特）；
* ``compute_offline.py`` —— 纯标准库计算命令（``terrain/offline_compute.py``
  原样打入，断网电脑无需安装任何依赖）；
* ``README-离线计算说明.txt`` —— 操作步骤。

回传结果 JSON 由 :func:`parse_result_payload` 做包号/行带齐全/数据格式
（Base64、uint8 长度、可选 SHA-256）核对；全部通过后协调器才一次收下整包。
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import io
import json
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TYPE_CHECKING

from .offline_compute import (
    PACKAGE_FORMAT,
    PACKAGE_FORMAT_VERSION,
    RESULT_FORMAT,
    RESULT_FORMAT_VERSION,
    SCRIPT_TOOL,
)

if TYPE_CHECKING:  # 避免与 state 形成运行时循环导入
    from .state import Job, OfflinePackage, OfflinePackageError

SCRIPT_ENTRY = "compute_offline.py"
MANIFEST_ENTRY = "manifest.json"
ELEV_ENTRY = "elevation.bin"
README_ENTRY = "README-离线计算说明.txt"

MIN_PACKAGE_COUNT = 1
MAX_PACKAGE_COUNT = 8

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class OfflineResultFormatError(ValueError):
    """回传结果未通过包号/齐全性/格式核对（HTTP 400）。"""

    def __init__(self, code: str, message: str, *, missing: list[int] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.missing = missing or []


@dataclass(frozen=True)
class ParsedBand:
    index: int
    raw: bytes


def read_compute_script() -> str:
    """读取仓库内的独立计算脚本源码（原样打入 ZIP）。"""
    return (Path(__file__).resolve().parent / "offline_compute.py").read_text(encoding="utf-8")


def build_manifest(pkg: "OfflinePackage", job: "Job") -> dict[str, Any]:
    cfg = job.cfg
    band_by_index = {b.index: b for b in job.bands}
    return {
        "format": PACKAGE_FORMAT,
        "version": PACKAGE_FORMAT_VERSION,
        "package_id": pkg.id,
        "job_id": pkg.job_id,
        "epoch": pkg.epoch,
        "created_at": round(pkg.created_at, 3),
        "generator": "terrain-slope web coordinator",
        "grid": {
            "rows": cfg.rows,
            "cols": cfg.cols,
            "dtype": "float64",
            "byte_order": "little-endian",
            "elevation_file": ELEV_ENTRY,
        },
        "slope": {
            "cell_size_m": cfg.cell_size_m,
            "vmax_deg": cfg.vmax_deg,
            "quantization": "uint8(round(clip(deg / vmax_deg * 255, 0, 255)))",
        },
        "bands": [
            {
                "index": idx,
                "row_start": band_by_index[idx].row_start,
                "row_end": band_by_index[idx].row_end,
                "row_count": band_by_index[idx].row_end - band_by_index[idx].row_start,
                "col_count": cfg.cols,
                "expected_bytes": (
                    (band_by_index[idx].row_end - band_by_index[idx].row_start) * cfg.cols
                ),
            }
            for idx in pkg.band_indices
        ],
        "result": {
            "format": RESULT_FORMAT,
            "version": RESULT_FORMAT_VERSION,
            "filename": f"offline-result-{pkg.id}.json",
            "bands_field": "bands[].gray_b64",
            "upload": "出图网页 →「离线外业包（断网电脑）」面板 → 选择结果 JSON 上传",
        },
        "command": f"python {SCRIPT_ENTRY}",
    }


def build_readme(pkg: "OfflinePackage") -> str:
    result_name = f"offline-result-{pkg.id}.json"
    return f"""地形坡度 · 离线外业计算包 {pkg.id}
{'=' * 48}

这个 ZIP 是给没有网络的外业电脑用的：包里带了计算所需的高程和一个
只使用 Python 标准库的计算脚本，不需要联网、不需要 pip 安装任何东西。

操作步骤：

1. 把本 ZIP 完整复制到断网电脑，解压到一个**新的空文件夹**
   （解压后应能看到 manifest.json、elevation.bin、{SCRIPT_ENTRY} 等文件）。

2. 确认断网电脑已安装 Python 3.8+（命令行执行 `python --version` 能看到版本）。

3. 在解压目录打开终端，执行：

       python {SCRIPT_ENTRY}

   脚本会读取包里的高程，用与网页服务完全相同的 3×3 Sobel 公式计算
   包内 {len(pkg.band_indices)} 个行带（#{', #'.join(map(str, pkg.band_indices))}），
   并在同目录生成结果文件：

       {result_name}

   （如脚本提示找不到 manifest.json，可用
   `python {SCRIPT_ENTRY} --pkg-dir <解压目录>` 指定。）

4. 回到有网络的出图网页，在「离线外业包（断网电脑帮忙算坡度）」面板
   点击「上传离线结果」，选择 {result_name}。

5. 网页会核对包号 {pkg.id}、行带是否齐全、Base64/字节长度/SHA-256
   数据格式；全部通过后整包一次收下，包内行带与在线工作器的结果一起
   拼装发布，成品 PNG 与单机整图计算逐像素一致。

注意：
- 每个任务每轮最多有一个待回传的包；请不要修改结果 JSON 的字段。
- 若包丢失，可在网页撤回：只有存在同任务在线工作器时，行带才会被
  收回在线分工；撤回或任务重置后，本包的迟交结果会被作废。
- 同一份结果重复上传只计一次。
"""


def build_package_zip(pkg: "OfflinePackage", job: "Job") -> bytes:
    """生成离线包 ZIP 字节（内存中打包，不落临时文件）。"""
    manifest = build_manifest(pkg, job)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        zf.writestr(
            MANIFEST_ENTRY,
            json.dumps(manifest, ensure_ascii=False, indent=2),
        )
        # 显式小端 float64，与 /elevation 端点一致
        elev_raw = np_as_little_endian_bytes(job.elev)
        zf.writestr(ELEV_ENTRY, elev_raw)
        zf.writestr(SCRIPT_ENTRY, read_compute_script())
        zf.writestr(README_ENTRY, build_readme(pkg))
    return buf.getvalue()


def np_as_little_endian_bytes(elev: Any) -> bytes:
    import numpy as np

    return np.ascontiguousarray(elev, dtype="<f8").tobytes()


def parse_result_payload(
    pkg: "OfflinePackage",
    job: "Job",
    payload: Any,
) -> list[ParsedBand]:
    """核对上传结果并返回按包内行带顺序排列的原始 uint8 字节。

    任何不符都抛 :class:`OfflineResultFormatError`（HTTP 400，带 code）。
    """
    if not isinstance(payload, dict):
        raise OfflineResultFormatError(
            "RESULT_NOT_OBJECT", "上传内容必须是计算脚本生成的 JSON 对象"
        )

    fmt = payload.get("format")
    if fmt is not None and fmt != RESULT_FORMAT:
        raise OfflineResultFormatError(
            "RESULT_FORMAT_MISMATCH",
            f"结果格式标识为 {fmt!r}，应为 {RESULT_FORMAT}（请使用包内 compute_offline.py 生成的结果）",
        )

    body_pkg_id = payload.get("package_id")
    if body_pkg_id is not None and str(body_pkg_id) != pkg.id:
        raise OfflineResultFormatError(
            "PACKAGE_ID_MISMATCH",
            f"结果里的包号 {body_pkg_id!r} 与待回传包号 {pkg.id} 不一致；"
            "请上传本包对应的结果文件。",
        )

    raw_bands = payload.get("bands")
    if not isinstance(raw_bands, list) or not raw_bands:
        raise OfflineResultFormatError(
            "RESULT_BANDS_EMPTY", "结果 JSON 缺少非空 bands 数组"
        )

    cfg = job.cfg
    band_by_index = {b.index: b for b in job.bands}
    by_index: dict[int, bytes] = {}

    for item in raw_bands:
        if not isinstance(item, dict):
            raise OfflineResultFormatError("RESULT_BAND_BAD_ITEM", "bands 中每一项都必须是对象")
        idx = item.get("index")
        # bool 是 int 子类，显式排除
        if not isinstance(idx, int) or isinstance(idx, bool):
            raise OfflineResultFormatError("RESULT_BAND_BAD_INDEX", f"行带序号非法：{idx!r}")
        if idx not in pkg.band_indices:
            raise OfflineResultFormatError(
                "RESULT_BAND_NOT_IN_PACKAGE",
                f"行带 #{idx} 不在待回传包 {pkg.id} 内（包内行带：{sorted(pkg.band_indices)}）",
            )
        if idx in by_index:
            raise OfflineResultFormatError(
                "RESULT_BAND_DUPLICATE", f"行带 #{idx} 在结果中出现了多次"
            )

        b64 = item.get("gray_b64")
        if not isinstance(b64, str) or not b64:
            raise OfflineResultFormatError(
                "RESULT_BAND_NO_DATA", f"行带 #{idx} 缺少 gray_b64 数据"
            )
        try:
            raw = base64.b64decode(b64, validate=True)
        except (binascii.Error, ValueError):
            raise OfflineResultFormatError(
                "RESULT_BAD_BASE64", f"行带 #{idx} 的 gray_b64 不是合法 Base64"
            ) from None

        band = band_by_index[idx]
        expected = (band.row_end - band.row_start) * cfg.cols
        if len(raw) != expected:
            raise OfflineResultFormatError(
                "RESULT_BAD_LENGTH",
                f"行带 #{idx} 数据长度 {len(raw)} 字节 != 期望 {expected}"
                f"（{band.row_end - band.row_start} 行 × {cfg.cols} 列 uint8）；"
                "请确认使用本包内的 compute_offline.py 且未改动参数。",
            )

        sha = item.get("sha256")
        if sha is not None and str(sha) != "":
            if not isinstance(sha, str) or not _SHA256_RE.match(sha.lower()):
                raise OfflineResultFormatError(
                    "RESULT_BAD_SHA256", f"行带 #{idx} 的 sha256 字段格式非法"
                )
            actual_sha = hashlib.sha256(raw).hexdigest()
            if sha.lower() != actual_sha:
                raise OfflineResultFormatError(
                    "RESULT_SHA_MISMATCH",
                    f"行带 #{idx} 的 SHA-256 与数据不符（文件可能被改动或传输损坏）",
                )

        by_index[idx] = raw

    missing = [i for i in pkg.band_indices if i not in by_index]
    if missing:
        raise OfflineResultFormatError(
            "PACKAGE_BANDS_INCOMPLETE",
            f"包 {pkg.id} 要求 {len(pkg.band_indices)} 个行带，结果缺少：#{', #'.join(map(str, missing))}；"
            "请在断网电脑上完整运行 compute_offline.py 后重新上传整包结果。",
            missing=missing,
        )

    return [ParsedBand(index=i, raw=by_index[i]) for i in pkg.band_indices]


def package_blob_sha256(parsed: list[ParsedBand]) -> str:
    """整包灰度字节按包内行带顺序拼接后的 SHA-256（幂等去重依据）。"""
    h = hashlib.sha256()
    for pb in parsed:
        h.update(pb.raw)
    return h.hexdigest()
