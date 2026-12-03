"""内置高程栅格。

栅格不是外部下载的数据，而是由固定参数 + 固定随机种子在代码里确定性生成的
合成地形（缓坡、固定山峰、蜿蜒河谷、种子平滑细节）。任何 Web 实例生成的数组
逐字节相同；工作器也可以直接从协调器拉取同一份 ``float64`` 数组，保证输入一致。
"""
from __future__ import annotations

import numpy as np

DEFAULT_ROWS = 512
DEFAULT_COLS = 512
DEFAULT_SEED = 20261203

# 每个像素对应的地面距离（米）。Sobel 直接得到的是“每像素高程变化”，
# 除以像元尺寸后才是真实坡度（m/m），再换算为角度。
CELL_SIZE_M = 50.0

# 坡度角量化到 0..255 的满量程（度）。固定常量，保证行带之间、
# 分布式与单台整图之间使用同一把尺。
SLOPE_VMAX_DEG = 45.0


def build_elevation(
    rows: int = DEFAULT_ROWS,
    cols: int = DEFAULT_COLS,
    seed: int = DEFAULT_SEED,
) -> np.ndarray:
    """生成确定性的内置高程栅格，返回 ``float64`` 二维数组，单位米。"""
    if rows < 3 or cols < 3:
        raise ValueError("高程栅格至少需要 3×3 才能做 3×3 Sobel")
    rng = np.random.default_rng(seed)

    xs = np.linspace(0.0, 1.0, cols)
    ys = np.linspace(0.0, 1.0, rows)
    X, Y = np.meshgrid(xs, ys)

    # 大陆级倾斜 + 缓起伏山脊
    h = 80.0 + 150.0 * Y
    h += 70.0 * np.sin(1.6 * np.pi * X + 0.7) * np.cos(1.2 * np.pi * Y - 0.3)
    h += 35.0 * np.sin(3.1 * np.pi * X + 1.3) * np.sin(2.4 * np.pi * Y + 0.2)
    h += 16.0 * np.cos(5.1 * np.pi * X - 0.5) * np.sin(4.0 * np.pi * Y + 1.1)

    # 固定位置的宽缓山峰（确定性地标）
    peaks = (
        (0.22, 0.28, 260.0, 0.085),
        (0.72, 0.22, 210.0, 0.070),
        (0.55, 0.62, 330.0, 0.110),
        (0.85, 0.78, 190.0, 0.075),
        (0.15, 0.82, 150.0, 0.090),
    )
    for px, py, amp, sigma in peaks:
        h += amp * np.exp(-(((X - px) ** 2 + (Y - py) ** 2) / (2.0 * sigma ** 2)))

    # 蜿蜒河谷（沿 Y 走向的下切带）
    river_x = 0.5 + 0.14 * np.sin(2.6 * np.pi * Y + 0.4) + 0.04 * np.sin(7.0 * np.pi * Y)
    dist = X - river_x
    h -= 150.0 * np.exp(-(dist ** 2) / (2.0 * (0.035 ** 2))) * (0.6 + 0.4 * Y)

    # 由种子驱动的若干随机相位谐波，提供平滑细节
    for _ in range(8):
        fx = rng.uniform(1.5, 8.0)
        fy = rng.uniform(1.5, 8.0)
        phx = rng.uniform(0.0, 2.0 * np.pi)
        phy = rng.uniform(0.0, 2.0 * np.pi)
        amp = rng.uniform(3.0, 12.0)
        h += amp * np.sin(fx * np.pi * X + phx) * np.cos(fy * np.pi * Y + phy)

    return np.clip(h, 0.0, None).astype(np.float64)
