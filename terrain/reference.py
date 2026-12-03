"""单台整图计算参考实现（基线）。

生成内置高程 → 整张 3×3 Sobel 坡度 → 灰度/彩色 PNG，供与分布式拼装结果
逐像素比对。用法::

    python -m terrain.reference --out output/reference-slope.png \
        --color-out output/reference-slope-color.png
"""
from __future__ import annotations

import argparse
from pathlib import Path

from .slope import colorize_gray, encode_png, slope_gray_full
from .terrain import (
    CELL_SIZE_M,
    DEFAULT_COLS,
    DEFAULT_ROWS,
    DEFAULT_SEED,
    SLOPE_VMAX_DEG,
    build_elevation,
)


def render_reference(
    rows: int = DEFAULT_ROWS,
    cols: int = DEFAULT_COLS,
    seed: int = DEFAULT_SEED,
    cell_size_m: float = CELL_SIZE_M,
    vmax_deg: float = SLOPE_VMAX_DEG,
) -> tuple[bytes, bytes]:
    elev = build_elevation(rows, cols, seed)
    gray = slope_gray_full(elev, cell_size_m=cell_size_m, vmax_deg=vmax_deg)
    return encode_png(gray), encode_png(colorize_gray(gray))


def main() -> int:
    p = argparse.ArgumentParser(description="单台整图 Sobel 坡度参考渲染")
    p.add_argument("--rows", type=int, default=DEFAULT_ROWS)
    p.add_argument("--cols", type=int, default=DEFAULT_COLS)
    p.add_argument("--seed", type=int, default=DEFAULT_SEED)
    p.add_argument("--out", default="output/reference-slope.png")
    p.add_argument("--color-out", default="output/reference-slope-color.png")
    args = p.parse_args()

    gray_png, color_png = render_reference(
        args.rows, args.cols, args.seed,
    )
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(gray_png)
    Path(args.color_out).write_bytes(color_png)
    print(f"reference gray  -> {out} ({len(gray_png)} bytes)")
    print(f"reference color -> {args.color_out} ({len(color_png)} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
