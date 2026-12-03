"""核心正确性测试：行/行带计算必须与单台整图逐像素一致。

可直接 ``.venv/bin/pytest tests/ -q``，也可 ``python tests/test_core.py``。
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from terrain.slope import (  # noqa: E402
    colorize_gray,
    compute_band_gray,
    decode_png,
    encode_slope_pngs,
    slope_gray_full,
    slope_gray_row,
)
from terrain.terrain import build_elevation  # noqa: E402


def test_elevation_deterministic_and_shape():
    a = build_elevation(128, 160, seed=1)
    b = build_elevation(128, 160, seed=1)
    c = build_elevation(128, 160, seed=2)
    assert a.shape == (128, 160)
    assert a.dtype == np.float64
    assert np.array_equal(a, b)
    assert not np.array_equal(a, c)
    assert np.isfinite(a).all()


def test_every_row_matches_full_image():
    elev = build_elevation(96, 128)
    full = slope_gray_full(elev)
    for i in range(elev.shape[0]):
        row = slope_gray_row(elev, i)
        assert row.shape == (elev.shape[1],)
        if not np.array_equal(row, full[i]):
            diff = np.count_nonzero(row != full[i])
            raise AssertionError(f"第 {i} 行与整图结果不一致，差异像素 {diff}")


def test_every_band_matches_full_slice():
    elev = build_elevation(100, 128)
    full = slope_gray_full(elev)
    band_rows = 8
    for k in range((elev.shape[0] + band_rows - 1) // band_rows):
        r0 = k * band_rows
        r1 = min(elev.shape[0], (k + 1) * band_rows)
        band = compute_band_gray(elev, r0, r1)
        assert band.shape == (r1 - r0, elev.shape[1])
        assert np.array_equal(band, full[r0:r1])


def test_band_partition_reassembles_full():
    elev = build_elevation(512, 512)
    full = slope_gray_full(elev)
    parts = [compute_band_gray(elev, k * 8, min(512, (k + 1) * 8)) for k in range(64)]
    assembled = np.concatenate(parts, axis=0)
    assert assembled.shape == full.shape
    assert np.array_equal(assembled, full)


def test_png_roundtrip_and_color_lut():
    elev = build_elevation(64, 64)
    gray = slope_gray_full(elev)
    gray_png, color_png = encode_slope_pngs(gray)
    assert decode_png(gray_png).dtype == np.uint8
    assert np.array_equal(decode_png(gray_png), gray)
    rgb = decode_png(color_png)
    assert rgb.shape == (64, 64, 3)
    assert np.array_equal(rgb, colorize_gray(gray))
    # PNG 编码确定性
    assert encode_slope_pngs(gray)[0] == gray_png


def test_boundary_rows_use_edge_replication():
    # 极小栅格也必须可算且不越界
    elev = build_elevation(3, 3, seed=7)
    gray = slope_gray_full(elev)
    assert gray.shape == (3, 3)
    for i in range(3):
        assert np.array_equal(slope_gray_row(elev, i), gray[i])


if __name__ == "__main__":
    import traceback

    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"PASS {name}")
            except Exception:
                failures += 1
                print(f"FAIL {name}")
                traceback.print_exc()
    print(f"\n{6 - failures}/6 passed")
    sys.exit(1 if failures else 0)
