"""读取 scandata.h5 的 /position_trace，导出 CSV + 三张图 + 摘要。

用法：
    python tools/position_trace_report.py <scandata.h5> [输出目录]

三张图：x(t) 与逐帧插值位置、原始记录位置与轨迹的偏差分布、L 直方图。
"""

from __future__ import annotations

import csv
import os
import sys

import numpy as np

try:
    import h5py
except ImportError:  # pragma: no cover
    print("需要 h5py: pip install h5py")
    raise


def _attr(group, key, default=None):
    value = group.attrs.get(key, default)
    if isinstance(value, bytes):
        return value.decode("utf-8", "ignore")
    return value


def load_trace(h5_path: str) -> dict:
    with h5py.File(h5_path, "r") as f:
        if "position_trace" not in f:
            raise SystemExit("该 H5 没有 /position_trace 组")
        g = f["position_trace"]
        data = {key: g[key][:] for key in g.keys()}
        attrs = {key: _attr(g, key) for key in g.attrs.keys()}
        root = {key: _attr(f, key) for key in f.attrs.keys()}
    return {"data": data, "attrs": attrs, "root": root}


def write_csv(path: str, data: dict) -> None:
    cols = ["t_s", "x_mm", "y_mm", "x_cmd_mm", "y_cmd_mm", "exposure", "frame_idx"]
    optional = ["stage_x_mm", "stage_y_mm", "raw_x_mm", "raw_y_mm", "raw_dev_um"]
    have = [k for k in optional if k in data and len(data[k])]
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(cols + have)
        for i in range(len(data["t_s"])):
            row = [
                f"{data['t_s'][i]:.9f}",
                f"{data['x_mm'][i]:.9f}",
                f"{data['y_mm'][i]:.9f}",
                f"{data['x_cmd_mm'][i]:.9f}",
                f"{data['y_cmd_mm'][i]:.9f}",
                int(data["exposure"][i]),
                int(data["frame_idx"][i]),
            ]
            for k in have:
                arr = data[k]
                row.append(f"{arr[i]:.9f}" if i < len(arr) else "")
            writer.writerow(row)


def plot_all(out_dir: str, data: dict, attrs: dict) -> list[str]:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    plt.rcParams["axes.unicode_minus"] = False
    paths = []
    fly = int(attrs.get("fly_axis", 1))
    axis_name = "Y" if fly else "X"
    t = data["t_s"]
    pos = data["y_mm"] if fly else data["x_mm"]
    cmd = data["y_cmd_mm"] if fly else data["x_cmd_mm"]
    frame_time = data["frame_time_s"]
    stage = data.get("stage_y_mm" if fly else "stage_x_mm")
    raw = data.get("raw_y_mm" if fly else "raw_x_mm")

    fig, ax = plt.subplots(figsize=(11, 4.4))
    ax.plot(t, pos, lw=1.0, label="trace Current")
    ax.plot(t, cmd, lw=1.0, alpha=0.7, label="trace Setpoint")
    if stage is not None and len(stage):
        ax.plot(frame_time, stage, "x", ms=5, color="tab:green",
                label="per-frame (trace interp)")
    if raw is not None and len(raw):
        ax.plot(frame_time, raw, "o", ms=3, color="tab:red",
                label="raw read-after-frame")
    ax.set_xlabel("t (s)")
    ax.set_ylabel(f"{axis_name} (mm)")
    ax.set_title(
        f"Position trace ({axis_name} fly) | frame time: {attrs.get('frame_time_src', '?')}"
    )
    ax.legend(loc="best", fontsize=8)
    ax.grid(True, ls=":", alpha=0.5)
    fig.tight_layout()
    path = os.path.join(out_dir, "trace_x_vs_cmd.png")
    fig.savefig(path, dpi=130)
    plt.close(fig)
    paths.append(path)

    dev = np.asarray(data.get("raw_dev_um", []), dtype=np.float64)
    dev = dev[np.isfinite(dev)]
    fig, ax = plt.subplots(figsize=(7.0, 4.0))
    if dev.size:
        ax.hist(dev, bins=min(40, max(5, dev.size // 2)), color="tab:red", alpha=0.8)
        ax.axvline(float(np.median(dev)), color="black", ls="--",
                   label=f"median {np.median(dev):.2f} µm")
        if dev.size > 5:
            ax.axvline(float(np.percentile(dev, 95)), color="gray", ls=":",
                       label=f"p95 {np.percentile(dev, 95):.2f} µm")
        ax.legend()
    ax.set_xlabel("|raw recorded - trace| (µm)")
    ax.set_ylabel("frames")
    ax.set_title("Raw per-frame read position vs trace (before)")
    ax.grid(True, ls=":", alpha=0.5)
    fig.tight_layout()
    path = os.path.join(out_dir, "trace_raw_dev.png")
    fig.savefig(path, dpi=130)
    plt.close(fig)
    paths.append(path)

    L = np.asarray(data.get("L_um", []), dtype=np.float64)
    end = np.asarray(data.get("end_frame", []), dtype=bool)
    finite = np.isfinite(L)
    cruise = finite & ~end
    fig, ax = plt.subplots(figsize=(7.0, 4.0))
    if np.any(cruise):
        ax.hist(L[cruise], bins=min(40, max(5, int(np.count_nonzero(cruise)) // 3)),
                color="tab:blue", alpha=0.8, label="cruise frames")
    if np.any(finite & end):
        ax.hist(L[finite & end], bins=20, color="tab:orange", alpha=0.8,
                label="end frames")
    if np.any(finite):
        ax.axvline(float(np.median(L[finite])), color="red", ls="--",
                   label=f"all median {np.median(L[finite]):.2f} µm")
        if np.any(cruise):
            ax.axvline(float(np.median(L[cruise])), color="green", ls=":",
                       label=f"cruise median {np.median(L[cruise]):.2f} µm")
    ax.legend(fontsize=8)
    ax.set_xlabel("L per frame (µm)")
    ax.set_ylabel("frames")
    ax.set_title("Exposure-window displacement L_j")
    ax.grid(True, ls=":", alpha=0.5)
    fig.tight_layout()
    path = os.path.join(out_dir, "trace_L_hist.png")
    fig.savefig(path, dpi=130)
    plt.close(fig)
    paths.append(path)
    return paths


def summarize(data: dict, attrs: dict, root: dict) -> str:
    fly = int(attrs.get("fly_axis", 1))
    pos = data["y_mm"] if fly else data["x_mm"]
    cmd = data["y_cmd_mm"] if fly else data["x_cmd_mm"]
    frame_time = np.asarray(data.get("frame_time_s", []), dtype=np.float64)
    L = np.asarray(data.get("L_um", []), dtype=np.float64)
    end = np.asarray(data.get("end_frame", []), dtype=bool)
    finite = np.isfinite(L)
    cruise = finite & ~end
    period = float(np.median(np.diff(frame_time))) if frame_time.size > 2 else float("nan")
    track_max = float(np.nanmax(np.abs(pos - cmd))) * 1000.0 if pos.size else float("nan")
    dev = np.asarray(data.get("raw_dev_um", []), dtype=np.float64)
    dev = dev[np.isfinite(dev)]
    lines = [
        f"H5 trace: n={attrs.get('n_samples')} samples, "
        f"rate={float(attrs.get('rate_hz', 0)):.0f} Hz, source={attrs.get('source')}",
        f"frame_time_src={attrs.get('frame_time_src')}, "
        f"timestamp_ref={attrs.get('timestamp_ref')}, "
        f"frame_pos_source={attrs.get('frame_pos_source')}",
        f"frames={frame_time.size}, frame period median={period:.4f} s "
        f"({period * 1000:.2f} ms)",
        f"L: cruise median={np.median(L[cruise]) if np.any(cruise) else float('nan'):.2f} µm, "
        f"all median={np.median(L[finite]) if np.any(finite) else float('nan'):.2f} µm, "
        f"end frames={int(np.count_nonzero(end))}",
        f"spacing cruise={float(attrs.get('spacing_cruise_measured_mm', float('nan'))):.5f} mm, "
        f"all={float(attrs.get('spacing_all_measured_mm', float('nan'))):.5f} mm",
        f"raw read position vs trace: median={np.median(dev) if dev.size else float('nan'):.2f} µm, "
        f"p95={np.percentile(dev, 95) if dev.size else float('nan'):.2f} µm (before)",
        f"|Current-Setpoint| max={track_max:.2f} µm",
    ]
    if root.get("fly_frame_period_ms_plan") is not None:
        lines.append(
            f"plan: period={float(root.get('fly_frame_period_ms_plan')):.2f} ms, "
            f"spacing={float(root.get('fly_spacing_mm_plan', float('nan'))):.5f} mm"
        )
    if root.get("clock_offset_s") is not None:
        lines.append(f"camera clock offset={float(root.get('clock_offset_s')):.3f} s")
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    if len(argv) < 2:
        print(__doc__)
        return 1
    h5_path = argv[1]
    out_dir = argv[2] if len(argv) > 2 else os.path.dirname(os.path.abspath(h5_path))
    os.makedirs(out_dir, exist_ok=True)

    payload = load_trace(h5_path)
    data, attrs, root = payload["data"], payload["attrs"], payload["root"]
    if not attrs.get("available", False):
        print("trace 不可用：", attrs.get("reason"))
        return 2

    csv_path = os.path.join(out_dir, "position_trace.csv")
    write_csv(csv_path, data)
    plots = plot_all(out_dir, data, attrs)
    summary = summarize(data, attrs, root)
    with open(os.path.join(out_dir, "position_trace_summary.txt"), "w", encoding="utf-8") as fh:
        fh.write(summary + "\n")
    print(summary)
    print("CSV:", csv_path)
    for path in plots:
        print("PNG:", path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
