"""3×3 Sobel 坡度渲染（纯函数、确定性）。

流水线（分布式行带与单台整图共用同一套函数，保证像素一致）：

1. 对高程做 3×3 Sobel 卷积（边界用 ``edge`` 复制，与整图计算一致）：

   .. code-block::

       Gx = (z[i-1,j+1] + 2 z[i,j+1] + z[i+1,j+1])
          - (z[i-1,j-1] + 2 z[i,j-1] + z[i+1,j-1])
       Gy = (z[i+1,j-1] + 2 z[i+1,j] + z[i+1,j+1])
          - (z[i-1,j-1] + 2 z[i-1,j] + z[i-1,j+1])

2. 梯度幅值 ``mag = sqrt(Gx² + Gy²)``（高程米/像素）；
3. 换算坡度角 ``deg = atan(mag / CELL_SIZE_M) * 180/pi``；
4. 用固定满量程 ``VMAX_DEG`` 量化为 0..255 灰度 ``uint8``；
5. 灰度图可直接编码为 PNG（权威成品），或经固定 256 级色带渲染成彩色 PNG。

行带计算只取本带输出行所需的 halo（上下各一行），每个输出像素的运算表达式
与整图计算完全相同，因此拼装结果与单台整图逐像素相等（见 tests/test_core.py）。
"""
from __future__ import annotations

import io

import numpy as np
from PIL import Image

from .terrain import CELL_SIZE_M, SLOPE_VMAX_DEG

# ---------------------------------------------------------------------------
# 颜色表
# ---------------------------------------------------------------------------

# 坡度色带：平缓（绿）→ 中等（黄）→ 较陡（橙）→ 陡坡（红）→ 崖壁（白）
_SLOPE_STOPS: tuple[tuple[float, tuple[int, int, int]], ...] = (
    (0.00, (31, 122, 75)),    # #1f7a4b 深绿（平地）
    (0.20, (127, 201, 127)),  # #7fc97f 浅绿
    (0.40, (240, 227, 74)),   # #f0e34a 黄
    (0.60, (243, 156, 18)),   # #f39c12 橙
    (0.80, (214, 39, 40)),    # #d62728 红
    (1.00, (255, 255, 255)),  # 白（最陡）
)

# 高程预览色带（仅用于网页底图展示）
_ELEV_STOPS: tuple[tuple[float, tuple[int, int, int]], ...] = (
    (0.00, (26, 58, 107)),    # 深蓝（河谷/低地）
    (0.25, (42, 157, 143)),   # 青
    (0.50, (138, 177, 125)),  # 绿
    (0.75, (212, 163, 115)),  # 棕黄
    (1.00, (245, 245, 245)),  # 雪顶
)


def _build_lut(stops: tuple[tuple[float, tuple[int, int, int]], ...]) -> np.ndarray:
    """在 stops 之间做线性插值，返回 shape (256, 3) uint8 LUT。"""
    xs = np.array([s[0] for s in stops], dtype=np.float64)
    colors = np.array([s[1] for s in stops], dtype=np.float64)
    t = np.arange(256, dtype=np.float64) / 255.0
    lut = np.empty((256, 3), dtype=np.uint8)
    for ch in range(3):
        lut[:, ch] = np.clip(np.interp(t, xs, colors[:, ch]), 0, 255).astype(np.uint8)
    return lut


SLOPE_LUT: np.ndarray = _build_lut(_SLOPE_STOPS)
ELEV_LUT: np.ndarray = _build_lut(_ELEV_STOPS)


def colorize_gray(gray: np.ndarray, lut: np.ndarray = SLOPE_LUT) -> np.ndarray:
    """把 uint8 灰度坡度假定索引映射为 RGB 图像（不修改输入）。"""
    if gray.dtype != np.uint8:
        raise ValueError("colorize_gray 只接受 uint8 灰度数组")
    return lut[gray]


def colorize_elevation(elev: np.ndarray) -> np.ndarray:
    """按本图 min/max 归一化后套用高程色带，返回 RGB uint8。"""
    lo = float(np.min(elev))
    hi = float(np.max(elev))
    if hi <= lo:
        level = np.zeros(elev.shape, dtype=np.uint8)
    else:
        level = np.clip(np.round((elev - lo) / (hi - lo) * 255.0), 0, 255).astype(np.uint8)
    return ELEV_LUT[level]


# ---------------------------------------------------------------------------
# Sobel / 坡度量化
# ---------------------------------------------------------------------------

def _quantize_deg(deg: np.ndarray, vmax_deg: float) -> np.ndarray:
    return np.clip(np.round(deg / float(vmax_deg) * 255.0), 0.0, 255.0).astype(np.uint8)


def slope_gray_full(
    elev: np.ndarray,
    cell_size_m: float = CELL_SIZE_M,
    vmax_deg: float = SLOPE_VMAX_DEG,
) -> np.ndarray:
    """单台整图计算：返回整张坡度灰度图 ``uint8``，shape 与 elev 相同。"""
    h = np.asarray(elev, dtype=np.float64)
    padded = np.pad(h, 1, mode="edge")
    gx = (
        (padded[0:-2, 2:] + 2.0 * padded[1:-1, 2:] + padded[2:, 2:])
        - (padded[0:-2, 0:-2] + 2.0 * padded[1:-1, 0:-2] + padded[2:, 0:-2])
    )
    gy = (
        (padded[2:, 0:-2] + 2.0 * padded[2:, 1:-1] + padded[2:, 2:])
        - (padded[0:-2, 0:-2] + 2.0 * padded[0:-2, 1:-1] + padded[0:-2, 2:])
    )
    mag = np.hypot(gx, gy)
    deg = np.degrees(np.arctan(mag / float(cell_size_m)))
    return _quantize_deg(deg, vmax_deg)


def slope_gray_row(
    elev: np.ndarray,
    row: int,
    cell_size_m: float = CELL_SIZE_M,
    vmax_deg: float = SLOPE_VMAX_DEG,
) -> np.ndarray:
    """计算单个输出行的坡度灰度（工作器逐行节奏化计算时使用）。

    只取 ``row-1, row, row+1`` 三行（边界处 edge 复制），列方向同样 edge
    复制；运算表达式与 :func:`slope_gray_full` 中该行逐元素相同。
    """
    h = np.asarray(elev, dtype=np.float64)
    rows, cols = h.shape
    if not (0 <= row < rows):
        raise IndexError(f"row {row} 超出高程栅格范围 [0, {rows})")

    top = max(row - 1, 0)
    bottom = min(row + 2, rows)  #  exclusive
    win = h[top:bottom, :]        # 通常 3 行；图像边界处 2 行
    pad_top = 1 if row == 0 else 0
    pad_bottom = 1 if row == rows - 1 else 0
    win = np.pad(win, ((pad_top, pad_bottom), (1, 1)), mode="edge")
    # win 现在恰好 3 行 × (cols+2) 列，中心行即输出行 row
    center = win[1, :]
    gx = (
        (win[0, 2:] + 2.0 * center[2:] + win[2, 2:])
        - (win[0, :-2] + 2.0 * center[:-2] + win[2, :-2])
    )
    gy = (
        (win[2, :-2] + 2.0 * win[2, 1:-1] + win[2, 2:])
        - (win[0, :-2] + 2.0 * win[0, 1:-1] + win[0, 2:])
    )
    mag = np.hypot(gx, gy)
    deg = np.degrees(np.arctan(mag / float(cell_size_m)))
    return _quantize_deg(deg, vmax_deg)


def compute_band_gray(
    elev: np.ndarray,
    row_start: int,
    row_end: int,
    cell_size_m: float = CELL_SIZE_M,
    vmax_deg: float = SLOPE_VMAX_DEG,
) -> np.ndarray:
    """计算一个行带 ``[row_start, row_end)`` 的坡度灰度。

    带外多取一行 halo（``row_start-1`` / ``row_end``），在带窗口上做
    Sobel 后只切回本带输出行。返回 shape ``(row_end-row_start, cols)``。
    """
    h = np.asarray(elev, dtype=np.float64)
    rows, cols = h.shape
    if not (0 <= row_start < row_end <= rows):
        raise IndexError(f"非法行带 [{row_start}, {row_end})，栅格共 {rows} 行")

    win_top = max(row_start - 1, 0)
    win_bottom = min(row_end + 1, rows)
    win = h[win_top:win_bottom, :]
    pad_top = 1 if row_start == 0 else 0
    pad_bottom = 1 if row_end == rows else 0
    padded = np.pad(win, ((pad_top, pad_bottom), (1, 1)), mode="edge")

    gx = (
        (padded[0:-2, 2:] + 2.0 * padded[1:-1, 2:] + padded[2:, 2:])
        - (padded[0:-2, 0:-2] + 2.0 * padded[1:-1, 0:-2] + padded[2:, 0:-2])
    )
    gy = (
        (padded[2:, 0:-2] + 2.0 * padded[2:, 1:-1] + padded[2:, 2:])
        - (padded[0:-2, 0:-2] + 2.0 * padded[0:-2, 1:-1] + padded[0:-2, 2:])
    )
    mag = np.hypot(gx, gy)
    deg = np.degrees(np.arctan(mag / float(cell_size_m)))
    gray = _quantize_deg(deg, vmax_deg)

    # 切回带内输出行在 Sobel 结果中的位置：
    # win 第 j 行对应全局行 win_top+j，在 padded 中位于 j+pad_top，
    # 而 Sobel 结果第 k 行对应 padded 中心行 k+1，故全局行 g 的
    # 梯度下标为 g - win_top + pad_top - 1。
    out_top = row_start - win_top + pad_top - 1
    out_bottom = out_top + (row_end - row_start)
    band = gray[out_top:out_bottom, :]
    if band.shape != (row_end - row_start, cols):
        raise RuntimeError(f"行带切分形状异常: {band.shape} != {(row_end - row_start, cols)}")
    return band


# ---------------------------------------------------------------------------
# PNG 编码
# ---------------------------------------------------------------------------

def encode_png(image: np.ndarray) -> bytes:
    """把 uint8 灰度（mode=L）或 RGB 数组编码为 PNG 字节（无损、确定性）。"""
    if image.ndim == 2:
        mode = "L"
    elif image.ndim == 3 and image.shape[2] == 3:
        mode = "RGB"
    else:
        raise ValueError(f"不支持的图像形状: {image.shape}")
    buf = io.BytesIO()
    Image.fromarray(image, mode=mode).save(buf, format="PNG", compress_level=6)
    return buf.getvalue()


def encode_slope_pngs(gray: np.ndarray) -> tuple[bytes, bytes]:
    """返回 ``(灰度坡度 PNG, 彩色坡度 PNG)``。"""
    return encode_png(gray), encode_png(colorize_gray(gray))


def decode_png(data: bytes) -> np.ndarray:
    """解码 PNG 为 numpy 数组（测试/校验用）。"""
    return np.array(Image.open(io.BytesIO(data)))
