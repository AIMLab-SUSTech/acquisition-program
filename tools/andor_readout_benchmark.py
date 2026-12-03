"""实测 Andor Zyla 在不同 ROI/位深/读出模式下的最低曝光与帧周期。

用法（先关掉 SOLIS 等占用相机的程序）::

    python tools/andor_readout_benchmark.py --sizes 1024,2048
    python tools/andor_readout_benchmark.py --sizes 2560 --frames 12 --json out.json

脚本只读相机能力并短暂采集，不写盘；结束时恢复打开时的 ROI、mapper、增益档和曝光。
"""

from __future__ import annotations

import argparse
import ctypes
import json
import sys
import time
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "app"
sys.path.insert(0, str(APP))

from hardware.Andor.andor_camera import AndorCamera  # noqa: E402


def _stop(cam: AndorCamera) -> None:
    try:
        cam.stop_acquisition()
    except Exception:
        pass
    try:
        cam._at.AT_Command(cam._handle, "AcquisitionStop")
    except Exception:
        pass


def _set_roi(cam: AndorCamera, size: int) -> tuple[int, int]:
    _stop(cam)
    width, height = (size, size) if size else (2560, 2160)
    for name, value in (
        ("AOIWidth", width),
        ("AOIHeight", height),
        ("AOILeft", 1),
        ("AOITop", 1),
    ):
        cam._at.AT_SetInt(cam._handle, name, value)
    cam._refresh_geometry()
    return cam._get_int("AOIWidth"), cam._get_int("AOIHeight")


def _pick_preamp(cam: AndorCamera, bit: int) -> str:
    options = cam._enum_options("SimplePreAmpGainControl")
    target = next(o for o in options if o.startswith(str(bit)))
    cam._set_enum("SimplePreAmpGainControl", target)
    return target


def _float_limit(cam: AndorCamera, feature: str, which: str) -> float | None:
    value = ctypes.c_double()
    fn = getattr(cam._at, "AT_GetFloatMin" if which == "min" else "AT_GetFloatMax")
    code = fn(cam._handle, feature, ctypes.byref(value))
    return value.value if code == 0 else None


def _measure(cam: AndorCamera, frames: int) -> dict:
    cam._continuous_fps = 0.0
    cam._user_frame_period = None
    _stop(cam)

    exposure_min = _float_limit(cam, "ExposureTime", "min")
    if exposure_min:
        cam._set_float("ExposureTime", exposure_min * 1.01)
    fps_max = _float_limit(cam, "FrameRate", "max")
    if fps_max:
        try:
            cam._set_float("FrameRate", fps_max)
        except Exception:
            pass

    readout_time = cam._get_float("ReadoutTime")
    cam.start_acquisition()
    try:
        cam.read_newest_image()
        cam.read_newest_image()
        stamps = []
        for _ in range(frames):
            cam.read_newest_image()
            stamps.append(time.perf_counter())
    finally:
        _stop(cam)

    diffs = [b - a for a, b in zip(stamps, stamps[1:])]
    period = sum(diffs) / len(diffs) if diffs else float("nan")
    return {
        "exposure_min_s": exposure_min,
        "exposure_set_s": cam._get_float("ExposureTime"),
        "frame_rate_max": fps_max,
        "readout_time_s": readout_time,
        "frame_period_s": period,
        "fps_measured": 1.0 / period if period else float("nan"),
    }


def run(args: argparse.Namespace) -> list[dict]:
    cam = AndorCamera(
        serial_number=args.serial or None,
        sdk_dir=args.sdk_dir or None,
        cooling=False,
    )
    results: list[dict] = []
    try:
        _stop(cam)
        original = {
            "mapper": cam.get_readout_mode(),
            "preamp": cam._enum_current("SimplePreAmpGainControl"),
            "exposure": cam._get_float("ExposureTime"),
            "roi": (cam._get_int("AOIWidth"), cam._get_int("AOIHeight")),
        }
        print(
            "相机:", cam.info(), "\n原始设置:", json.dumps(original, ensure_ascii=False),
            flush=True,
        )
        mappers = cam.readout_modes()
        if not mappers:
            raise RuntimeError("相机没有 PixelReadoutRateMapper，无法切换 560/200 模式")

        for size in args.sizes:
            width, height = _set_roi(cam, size)
            for mapper in mappers:
                _stop(cam)
                cam.set_readout_mode(mapper)
                for bit in args.bits:
                    _stop(cam)
                    try:
                        preamp = _pick_preamp(cam, bit)
                        # mapper 可能把增益档重置，固定到请求的位深
                        cam._set_enum("SimplePreAmpGainControl", preamp)
                        stats = _measure(cam, args.frames)
                        error = ""
                    except Exception as exc:
                        preamp = ""
                        stats = {}
                        error = repr(exc)
                    row = {
                        "roi": [width, height],
                        "bit_request": bit,
                        "bit_actual": cam.get_bit_depth(),
                        "preamp": preamp,
                        "mapper": mapper,
                        "pixel_rate": cam.get_readout_rate(),
                        "error": error,
                        **stats,
                    }
                    results.append(row)
                    print(json.dumps(row, ensure_ascii=False, default=str), flush=True)
    finally:
        try:
            _stop(cam)
            if cam.readout_modes() and original["mapper"] in cam.readout_modes():
                cam.set_readout_mode(original["mapper"])
            if original["preamp"] in cam._enum_options("SimplePreAmpGainControl"):
                cam._set_enum("SimplePreAmpGainControl", original["preamp"])
            roi_w, roi_h = original["roi"]
            for name, value in (
                ("AOIWidth", roi_w), ("AOIHeight", roi_h),
                ("AOILeft", 1), ("AOITop", 1),
            ):
                cam._at.AT_SetInt(cam._handle, name, value)
            cam._refresh_geometry()
            cam._set_float("ExposureTime", original["exposure"])
        except Exception as exc:
            print("恢复设置失败（请手动检查）:", repr(exc), file=sys.stderr)
        finally:
            cam.close()
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes", default="1024,2048",
                        help="ROI 边长，逗号分隔；0 表示全幅（默认 1024,2048）")
    parser.add_argument("--bits", default="16,12", help="位深，逗号分隔（默认 16,12）")
    parser.add_argument("--frames", type=int, default=8, help="测帧周期的帧数（默认 8）")
    parser.add_argument("--serial", default="", help="相机序列号，默认第一台")
    parser.add_argument("--sdk-dir", default="", help="Andor SDK3 目录")
    parser.add_argument("--json", default="", help="把结果另存为 JSON 文件")
    args = parser.parse_args()
    args.sizes = [int(x) for x in args.sizes.split(",") if x.strip()]
    args.bits = [int(x) for x in args.bits.split(",") if x.strip()]

    results = run(args)
    if args.json:
        Path(args.json).write_text(
            json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print("已写入", args.json)


if __name__ == "__main__":
    main()
