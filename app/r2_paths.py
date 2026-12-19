"""R2 预验证 PVT 轨迹（只读加载，不修改文件）。"""
from __future__ import annotations

import csv
from pathlib import Path

R2_CASES = [
    {
        "case": "var50",
        "label": "R2 var50（50 mm/s 非等距）",
        "speed_mm_s": 50,
        "duration_s": 41.880876,
        "frames": 3571,
    },
    {
        "case": "equal50",
        "label": "R2 equal50（50 mm/s 等距）",
        "speed_mm_s": 50,
        "duration_s": 41.880876,
        "frames": 3571,
    },
    {
        "case": "var55",
        "label": "R2 var55（55 mm/s 非等距）",
        "speed_mm_s": 55,
        "duration_s": 39.44569642,
        "frames": 3363,
    },
    {
        "case": "equal55",
        "label": "R2 equal55（55 mm/s 等距）",
        "speed_mm_s": 55,
        "duration_s": 39.44569642,
        "frames": 3363,
    },
    {
        "case": "var60",
        "label": "R2 var60（60 mm/s 非等距）",
        "speed_mm_s": 60,
        "duration_s": 37.60532499999994,
        "frames": 3206,
    },
    {
        "case": "equal60",
        "label": "R2 equal60（60 mm/s 等距）",
        "speed_mm_s": 60,
        "duration_s": 37.60532499999994,
        "frames": 3206,
    },
]

_BY_CASE = {item["case"]: item for item in R2_CASES}
_DIR = Path(__file__).resolve().parent / "pvt_paths" / "R2"


def r2_cases() -> list[dict]:
    return [dict(item) for item in R2_CASES]


def get_r2_info(case: str) -> dict | None:
    item = _BY_CASE.get(case)
    return dict(item) if item else None


def r2_path(case: str) -> Path:
    return _DIR / f"r2_{case}.trj"


def load_r2(case: str) -> dict:
    """返回相对物理坐标轨迹。X=慢轴 MFA-CC，Y=飞扫快轴 IMS300CCHA。"""
    info = _BY_CASE.get(case)
    if info is None:
        raise ValueError(f"未知 R2 轨迹: {case}")
    path = r2_path(case)
    if not path.is_file():
        raise FileNotFoundError(f"缺少 R2 轨迹文件: {path}")
    t = [0.0]
    x = [0.0]
    y = [0.0]
    vx = [0.0]
    vy = [0.0]
    with path.open("r", encoding="ascii") as f:
        for lineno, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            parts = [p.strip() for p in line.split(",")]
            if len(parts) != 5:
                raise ValueError(f"{path.name} 第 {lineno} 行不是 5 列")
            dt, dx, xv, dy, yv = (float(v) for v in parts)
            if dt <= 0:
                raise ValueError(f"{path.name} 第 {lineno} 行 dt<=0")
            t.append(t[-1] + dt)
            x.append(x[-1] + dx)
            y.append(y[-1] + dy)
            vx.append(xv)
            vy.append(yv)
    return {
        "case": case,
        "info": info,
        "t": t,
        "x": x,
        "y": y,
        "vx": vx,
        "vy": vy,
        "duration_s": t[-1],
        "x_span_mm": x[-1],
        "y_span_mm": y[-1],
    }
