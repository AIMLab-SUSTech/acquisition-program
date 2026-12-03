"""部署自检：环境、依赖、程序模块、离屏 GUI（不需要真实硬件）。

用法：
    python smoke_test.py            # 纯软件自检
    python smoke_test.py --hardware # 额外尝试连接 XPS 与 PCO

退出码 0 = PASS，1 = FAIL。
"""

from __future__ import annotations

import argparse
import importlib
import os
import platform
import sys
import traceback

APP = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "app"))
sys.path.insert(0, APP)
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", r"C:\Windows\Fonts")

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, fn) -> None:
    try:
        detail = fn() or ""
        RESULTS.append((name, True, str(detail)))
        print(f"[PASS] {name}" + (f" -> {detail}" if detail else ""))
    except Exception as exc:  # noqa: BLE001
        RESULTS.append((name, False, str(exc)))
        print(f"[FAIL] {name}: {exc}")
        if os.environ.get("SMOKE_DEBUG"):
            traceback.print_exc()


def check_versions():
    import numpy
    import h5py
    import matplotlib

    detail = (
        f"python {platform.python_version()} ({platform.machine()}), "
        f"numpy {numpy.__version__}, h5py {h5py.__version__}, "
        f"matplotlib {matplotlib.__version__}"
    )
    if sys.version_info < (3, 9):
        raise RuntimeError("需要 Python 3.9+")
    return detail


def check_pyqt():
    from PyQt6.QtCore import QT_VERSION_STR
    from PyQt6 import QtCore

    return f"PyQt6 {QtCore.PYQT_VERSION_STR}, Qt {QT_VERSION_STR}"


def check_imports():
    modules = [
        "camera",
        "motion_controller",
        "Scanner",
        "position_trace",
        "UI",
        "main",
        "hardware.PCO.pco_camera",
        "hardware.Andor.andor_camera",
    ]
    for name in modules:
        importlib.import_module(name)
    return f"{len(modules)} modules"


def check_pco_package():
    import pco

    return f"pco {getattr(pco, '__version__', 'unknown')}"


def check_newportxps():
    import newportxps

    return f"newportxps {getattr(newportxps, '__version__', 'ok')}"


def check_gui():
    from PyQt6.QtWidgets import QApplication

    import main

    app = QApplication.instance() or QApplication(sys.argv)
    win = main.LogicWindow()
    missing = [
        name
        for name in (
            "combo_axis_x", "combo_axis_y", "btn_disconnect_cam",
            "btn_disconnect_stage", "lbl_roi_actual",
        )
        if not hasattr(win, name)
    ]
    win.close()
    app.processEvents()
    if missing:
        raise RuntimeError("界面缺少 v1.1 控件: " + ", ".join(missing))
    return "LogicWindow created/closed（轴组/ROI/断开控件齐全）"


def check_new_features():
    """v1.1 新增：轴组选择、软硬结合 ROI、断开/重连。"""
    import requests

    from hardware.PCO.pco_camera import PCOCamera
    from motion_controller import xps

    assert hasattr(PCOCamera, "_detect_pixel_size"), "缺少像元自动识别"
    assert hasattr(PCOCamera, "get_roi_steps"), "缺少 ROI 步长查询"
    assert hasattr(xps, "close"), "位移台缺少 close()"
    return f"像元识别/ROI 步长/位移台 close 齐全；requests {requests.__version__}"


def check_hardware():
    """只读检查：读取 XPS 轴组状态 + 抓一帧相机图像，不移动位移台。"""
    from newportxps import NewportXPS

    from hardware.Andor.andor_camera import AndorCamera

    ip = os.environ.get("XPS_IP", "192.168.0.254")
    ax = os.environ.get("ACQ_AXIS_X", "Group1")
    ay = os.environ.get("ACQ_AXIS_Y", "Group2")
    ctl = NewportXPS(ip)
    status = ctl.get_group_status()
    parts = [
        f"XPS {ip}: " + ", ".join(f"{g}={status.get(g, '?')}" for g in sorted(status)),
        f"配置的 X/Y 轴组: {ax}={status.get(ax, '控制器上没有这个轴组')}, "
        f"{ay}={status.get(ay, '控制器上没有这个轴组')}",
    ]

    cam = AndorCamera()
    try:
        cam.set_ex_time(0.01)
        cam.start_acquisition()
        img = cam.read_newest_image()
        parts.append(
            f"Andor {cam.camera_model or 'model?'} SN={cam.serial_number} "
            f"sensor={cam.get_sensor_size()} "
            f"pixel={cam.pixel_size_um}um({cam.pixel_size_source}) "
            f"bit_depth={cam.get_bit_depth()} frame={img.shape}"
        )
    finally:
        cam.close()
    return " | ".join(parts)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--hardware", action="store_true", help="尝试连接 XPS 与 PCO")
    args = parser.parse_args()

    print("=== 采集程序部署自检 ===")
    print(f"app: {APP}")
    print("")

    check("Python/依赖版本", check_versions)
    check("PyQt6", check_pyqt)
    check("PCO Python SDK", check_pco_package)
    check("newportxps", check_newportxps)
    check("程序模块导入", check_imports)
    check("离屏 GUI", check_gui)
    check("v1.1 新功能", check_new_features)
    if args.hardware:
        check("硬件连接（XPS + Andor）", check_hardware)

    failed = [r for r in RESULTS if not r[1]]
    print("")
    if failed:
        print(f"SMOKE TEST FAIL（{len(failed)} 项）")
        return 1
    print("SMOKE TEST PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
