import sys
import os
import time
import io
import math
import importlib
import threading
import queue
import json
from pathlib import Path
import numpy as np
from PIL import Image
import traceback
import h5py
import shutil

# PyQt6 导入
from PyQt6.QtWidgets import QApplication, QGraphicsView, QGraphicsScene, QVBoxLayout, QFileDialog, QMessageBox, QInputDialog, QAbstractSpinBox, QDialog, QLabel
from PyQt6.QtGui import QImage, QPixmap, QPen, QColor
from PyQt6.QtCore import QTimer, Qt, pyqtSignal, QThread, QElapsedTimer

# 导入 UI 定义
from UI import ModernUI
from position_trace import PositionTraceRecorder
from sync.pipeline import write_sync_outputs as write_sync_outputs_fn
from pvt_trajectory import generate_flyscan
from r2_paths import get_r2_info, load_r2, r2_cases
from fly_geometry import (
    uniform_fast_geometry,
    slow_axis_grid,
    check_axis_travel,
)
from laser_controller import LaserController, LaserError
from shutter_controller import ShutterController, ShutterError
from version import APP_VERSION, SOFTWARE_NAME

# 不依赖启动程序时的当前工作目录。
PROJECT_ROOT = Path(__file__).resolve().parent
DRIVER_ROOT = PROJECT_ROOT / "hardware"
PE_LIBRARY_DIR = DRIVER_ROOT / "PE" / "extern" / "lib"
_DLL_DIRECTORY_HANDLES = []
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def _save_raw_tif(path, image_data, bit_depth):
    """按采集位深选择最小存储类型，保留像素原值，不移位、不缩放。"""
    dtype = np.uint8 if bit_depth <= 8 else np.uint16
    Image.fromarray(np.asarray(image_data, dtype=dtype)).save(path)


class _ScanFrameWriter(QThread):
    """飞扫写盘线程：从内存队列取帧，串行写 H5 和逐帧 TIFF。

    采集线程/主线程只负责入队和 10–15 fps 预览，不在采集路径里做磁盘 IO。
    """

    def __init__(self, owner, max_queue=128):
        super().__init__()
        self.owner = owner
        checker = getattr(owner, "_save_raw_frames_enabled", None)
        self.save_tiff = bool(checker()) if callable(checker) else False
        self._queue: queue.Queue = queue.Queue(maxsize=max(1, int(max_queue)))
        self._closed = False
        self.error = ""
        self.tiff_written = 0

    def submit(self, img, raw, x, y, idx, frame_host):
        if self._closed:
            return False
        try:
            self._queue.put_nowait((img, raw, x, y, idx, frame_host))
            return True
        except queue.Full:
            self.error = "写盘队列已满"
            return False

    def run(self):
        # 采集过程中只把帧收进内存，不写 H5/TIFF；扫描结束后统一落盘。
        frames: list = []
        while True:
            item = self._queue.get()
            if item is None:
                break
            frames.append(item)

        for img, raw, x, y, idx, frame_host in frames:
            try:
                processed = self.owner._process_fly_frame(raw)
            except Exception as exc:  # noqa: BLE001
                self.error = f"暗场处理失败: {exc}"
                continue
            ok = self.owner._write_scan_to_h5(
                processed, x, y, frame_host=frame_host, record_failure=False
            )
            if not ok:
                self.error = self.owner._h5_write_error or "H5 写入失败"
                continue
            if self.save_tiff:
                try:
                    self.owner._enqueue_scan_tiff(raw, img, idx)
                except Exception as exc:  # noqa: BLE001
                    if not self.error:
                        self.error = f"TIFF 入队失败: {exc}"
        self.buffered = len(frames)

    def close(self, timeout=120000):
        if self._closed:
            return
        self._closed = True
        self._queue.put(None)
        self.wait(int(timeout))


class _AsyncTiffWriter:
    """逐帧 TIFF 的后台写线程。

    高帧率下 PIL 写 2 MB TIFF 可能超过一帧周期；放到后台，主线程只入队，
    避免 GUI/主线程阻塞导致相机缓冲溢出。队列满时丢 TIFF 而不是丢采集帧。
    """

    def __init__(self, max_queue=32):
        self._queue: queue.Queue = queue.Queue(maxsize=max(1, int(max_queue)))
        self._thread = threading.Thread(
            target=self._run, name="scan-tiff-writer", daemon=True
        )
        self.written = 0
        self.dropped = 0
        self.errors: list[str] = []
        self._closed = False
        self._thread.start()

    def submit(self, path, image_data, bit_depth):
        if self._closed:
            return False
        try:
            self._queue.put_nowait((path, image_data, int(bit_depth)))
            return True
        except queue.Full:
            self.dropped += 1
            return False

    def _run(self):
        while True:
            item = self._queue.get()
            if item is None:
                return
            path, image_data, bit_depth = item
            try:
                _save_raw_tif(path, image_data, bit_depth)
                self.written += 1
            except Exception as exc:  # noqa: BLE001
                if len(self.errors) < 20:
                    self.errors.append(f"{path}: {exc}")

    def close(self, timeout=60.0):
        if self._closed:
            return
        self._closed = True
        self._queue.put(None)
        self._thread.join(timeout)


def _register_dll_directory(directory):
    """把原生 DLL 及其依赖所在目录加入 Windows 搜索路径。"""
    directory = Path(directory).resolve()
    if not directory.is_dir():
        return

    directory_text = str(directory)
    path_items = os.environ.get("PATH", "").split(os.pathsep)
    if directory_text not in path_items:
        os.environ["PATH"] = directory_text + os.pathsep + os.environ.get("PATH", "")

    if os.name == "nt" and hasattr(os, "add_dll_directory"):
        try:
            # handle 必须保持存活，否则搜索路径会被立即移除。
            _DLL_DIRECTORY_HANDLES.append(os.add_dll_directory(directory_text))
        except OSError:
            pass


def _load_driver_module(vendor, module_name, extra_dll_dirs=()):
    """从 dll/<vendor> 加载驱动，并兼容驱动内部的同目录 import。"""
    driver_dir = (DRIVER_ROOT / vendor).resolve()
    module_file = driver_dir / f"{module_name}.py"
    if not module_file.is_file():
        raise ImportError(f"驱动文件不存在: {module_file}")

    driver_path = str(driver_dir)
    if driver_path not in sys.path:
        sys.path.insert(0, driver_path)

    _register_dll_directory(driver_dir)
    for dll_dir in extra_dll_dirs:
        _register_dll_directory(dll_dir)
    return importlib.import_module(module_name)

# =========================================================
#  硬件加载线程
# =========================================================
class DeviceLoader(QThread):
    finished_signal = pyqtSignal(bool, object)

    def __init__(self, device_type, device_name, stage_groups=None):
        super().__init__()
        self.device_type = device_type 
        self.device_name = device_name
        # XPS 一次扫描只用两个轴组（X/Y），由界面选择；其他位移台不用。
        self.stage_groups = list(stage_groups) if stage_groups else None

    def run(self):
        try:  
            device_instance = None
            if self.device_type == 'camera':
                match(self.device_name):
                    case "IDS":
                        from camera import IDS
                        device_instance = IDS()
                        device_instance.set_pixel_rate(7e7)
                    case "PCO":
                        from hardware.PCO.pco_camera import PCOCamera
                        device_instance = PCOCamera()   
                    case "Andor":
                        from hardware.Andor.andor_camera import AndorCamera
                        device_instance = AndorCamera(buffer_count=16)
                    case "Thorlabs":
                        module = _load_driver_module(
                            "Thorlabs", "thorlabs_camera"
                        )
                        device_instance = module.ThorlabsCamera()
                    case "QHY":
                        module = _load_driver_module("QHY", "QHY")
                        device_instance = module.QHYCamera()
                        device_instance.set_bit_depth(16) 
                    case "Hik":
                        module = _load_driver_module("Hik", "hik")
                        device_instance = module.HikrobotCamera()
                    case "SSZN":
                        module = _load_driver_module(
                            "SSZN", "SSZNCamera", extra_dll_dirs=(PE_LIBRARY_DIR,)
                        )
                        device_instance = module.SSZNCamera() 
                        if not device_instance.connect():
                            raise RuntimeError("SSZN 相机连接失败")
                    case "SC":
                        sc_sdk_home = os.getenv("Revealer_Scientific_Camera_SDK_HOME")
                        extra_dirs = ((Path(sc_sdk_home) / "bin",) if sc_sdk_home else ())
                        module = _load_driver_module(
                            "SC", "SCSDKCamera", extra_dll_dirs=extra_dirs
                        )
                        sc_index = module.find_camera_index()
                        if sc_index < 0:
                            raise RuntimeError("SC 相机连接失败：未发现可用相机")
                        device_instance = module.SCSDKCamera(sc_index)
                    case "Galaxy":
                        module = _load_driver_module("Galaxy", "GalaxyCamera")
                        device_instance = module.GalaxyCamera()
                        
            elif self.device_type == 'stage':
                match(self.device_name):
                    case "NewPort":
                        from motion_controller import xps
                        device_instance = xps(IP=os.environ.get("XPS_IP", "192.168.0.254"))
                        # 界面选择的两个轴组按顺序映射为逻辑 X/Y
                        groups = self.stage_groups or ['Group1', 'Group2']
                        device_instance.init_groups(groups)
                    case "newports":
                        module = _load_driver_module("NewPort", "conexcc_controller")
                        # 串口配置在此修改，与 NewPort 的 IP 配置方式一致。
                        device_instance = module.ConexCCController(
                            port_x="COM3", port_y="COM4"
                        )
                    case "Ami":
                        module = _load_driver_module("Ami", "Ami")
                        device_instance = module.PvcsvrController(
                            exe_path=str(DRIVER_ROOT / "Ami" / "pvcsvr.exe")
                        )
                        try:
                            device_instance.connect_and_enable()
                            device_instance.enable_channel(1, True)
                            device_instance.enable_channel(2, True)
                        except Exception as e:
                            raise RuntimeError(f"AMI 初始化失败: {e}") from e
                    case "Ami(双控制器)":
                        module = _load_driver_module("Ami", "dual_ami")
                        device_instance = module.DualAmiController(
                            exe_path=str(DRIVER_ROOT / "Ami" / "pvcsvr.exe"), x_axis=1
                        )
                        try:
                            device_instance.connect()
                            device_instance.enable_channels()
                        except Exception as e:
                            raise RuntimeError(f"双 AMI 初始化失败: {e}") from e

            if device_instance:
                self.finished_signal.emit(True, device_instance)
            else:
                self.finished_signal.emit(False, f"未找到驱动: {self.device_name}")

        except Exception as e:
            self.finished_signal.emit(False, str(e))


class StageInitializer(QThread):
    """Run HOME/enable and status polling without blocking the window."""

    progress_signal = pyqtSignal(str)
    result_signal = pyqtSignal(bool, str)

    def __init__(self, motion):
        super().__init__()
        self.motion = motion

    def run(self):
        try:
            self.motion.initialize(progress=self.progress_signal.emit)
            self.result_signal.emit(True, "双轴初始化完成")
        except Exception as exc:
            self.result_signal.emit(False, str(exc))


class LivePreviewWorker(QThread):
    """在后台读取相机，只保留最新帧，避免预览任务阻塞 GUI 事件循环。"""

    error_signal = pyqtSignal(str)
    exposure_applied = pyqtSignal(float)

    def __init__(self, camera, camera_lock, fps=30):
        super().__init__()
        self.camera = camera
        self.camera_lock = camera_lock
        self.frame_interval = 1.0 / max(1, fps)
        self._running = True
        self._latest_frame = None
        self._pending_exposure = None
        self._state_lock = threading.Lock()

    def run(self):
        failures = 0
        while self._running:
            started = time.perf_counter()
            try:
                with self._state_lock:
                    exposure = self._pending_exposure
                    self._pending_exposure = None

                with self.camera_lock:
                    if exposure is not None:
                        self.camera.set_ex_time(exposure)
                        self.exposure_applied.emit(exposure * 1000.0)
                    if type(self.camera).__name__ == "NewVSYCamera":
                        self.camera.start_acquisition()
                    frame = self.camera.read_newest_image()

                if frame is not None:
                    failures = 0
                    with self._state_lock:
                        self._latest_frame = frame
            except Exception as exc:
                failures += 1
                if failures >= 3:
                    self.error_signal.emit(str(exc))
                    break
                # 偶发取流中断：尝试把相机拉回连续采集后重试，
                # 避免扫描结束后预览直接静默停止。
                try:
                    with self.camera_lock:
                        if hasattr(self.camera, "ensure_continuous"):
                            self.camera.ensure_continuous()
                        elif hasattr(self.camera, "start_acquisition"):
                            self.camera.start_acquisition()
                except Exception:
                    pass
                if not self._running:
                    break
                time.sleep(0.4)
                continue

            remaining = self.frame_interval - (time.perf_counter() - started)
            if remaining > 0:
                self.msleep(max(1, int(remaining * 1000)))

    def take_latest_frame(self):
        with self._state_lock:
            frame = self._latest_frame
            self._latest_frame = None
        return frame

    def request_exposure(self, exposure_seconds):
        with self._state_lock:
            self._pending_exposure = float(exposure_seconds)

    def stop(self):
        self._running = False

# =========================================================
#  新增：后台扫描线程 (解决 UI 卡顿和采集同步问题)
# =========================================================
class ScanWorker(QThread):
    # 定义信号：用来告诉主界面更新
    # update_signal 传递: (H5扣暗图, 当前X, 当前Y, 当前索引, 帧时刻, 扣暗前原始图)
    update_signal = pyqtSignal(object, float, float, int, float, object) 
    log_signal = pyqtSignal(str, str) # (消息内容, 颜色类型)
    finished_signal = pyqtSignal(bool, str)

    def __init__(
        self,
        camera,
        motion,
        scanner,
        exposure_time_ms,
        crop_params,
        dark_frame=None,
        axis_mapping=(False, False, False),
    ):
        super().__init__()
        self.camera = camera
        self.motion = motion
        self.scanner = scanner
        self.exposure_s = exposure_time_ms / 1000.0
        self.dark_frame = dark_frame
        self.bit_depth = 16
        self.is_swap, self.inv_x, self.inv_y = axis_mapping
        
        # 解包裁剪参数 (width, height, off_x, off_y)
        self.target_w, self.target_h, self.off_x, self.off_y = crop_params
        
        self.is_running = True

    # 2. 新增一个不依赖 UI 的纯计算裁剪函数
    def worker_crop(self, full_image):
        if full_image is None: return None
        h_full, w_full = full_image.shape
        
        # 使用初始化时传进来的 int 变量，而不是读取 UI
        target_w = self.target_w
        target_h = self.target_h
        off_x = self.off_x
        off_y = self.off_y

        if target_w >= w_full and target_h >= h_full:
            return full_image

        center_x = w_full // 2 + off_x
        center_y = h_full // 2 + off_y
        
        x1 = int(center_x - target_w // 2)
        y1 = int(center_y - target_h // 2)
        x2 = x1 + target_w
        y2 = y1 + target_h
        
        # 边界检查
        if x1 < 0: 
            x1 = 0; x2 = target_w
        if y1 < 0:
            y1 = 0; y2 = target_h
        if x2 > w_full:
            x2 = w_full; x1 = w_full - target_w
        if y2 > h_full:
            y2 = h_full; y1 = h_full - target_h
            
        x1 = max(0, x1); y1 = max(0, y1)
        x2 = min(w_full, x2); y2 = min(h_full, y2)
        
        return full_image[y1:y2, x1:x2]

    def _logical_to_physical_deltas(self, dx, dy):
        """把界面中的逻辑 XY 位移转换为物理轴 0/1 的位移。"""
        physical = [0.0, 0.0]
        x_axis = 1 if self.is_swap else 0
        y_axis = 0 if self.is_swap else 1
        physical[x_axis] = -dx if self.inv_x else dx
        physical[y_axis] = -dy if self.inv_y else dy
        return physical[0], physical[1]

    def _physical_to_logical_position(self, physical_x, physical_y):
        """把物理轴位置转换为与扫描路径一致的逻辑 XY 坐标。"""
        physical = (physical_x, physical_y)
        x_axis = 1 if self.is_swap else 0
        y_axis = 0 if self.is_swap else 1
        logical_x = physical[x_axis] * (-1 if self.inv_x else 1)
        logical_y = physical[y_axis] * (-1 if self.inv_y else 1)
        return logical_x, logical_y

    def wait_for_stage_target(
        self,
        target_x,
        target_y,
        dx,
        dy,
        timeout=15.0,
        allow_stopped=False,
    ):
        """轮询位置反馈，连续两次到位后立即返回实际坐标。"""
        if not hasattr(self.motion, 'get_position'):
            raise RuntimeError("位移台不支持位置反馈，无法确认移动完成")

        # GroupTraj 的 GroupMoveAbsolute 本身会阻塞到控制器运动完成；
        # 多轴组停位会有约 10–20 µm 的静态偏差，不能用单轴 5–10 µm 判据。
        # 注意：某一轴增量为 0 时不能把容差压到 1 µm（点扫常是单轴步进），
        # 用本次移动的最大跨度统一算容差。
        multi_group = bool(getattr(self.motion, "_multi_group_axes", None))
        cap = 0.05 if multi_group else 0.010
        floor = 0.020 if multi_group else 0.005
        move_span = max(abs(dx), abs(dy))
        tolerance = min(cap, max(floor, move_span * 0.02))
        tolerance_x = tolerance_y = tolerance
        deadline = time.monotonic() + timeout
        consecutive_reached = 0
        cur_x = cur_y = 0.0
        last_pos = None
        stable_count = 0

        while self.is_running or allow_stopped:
            cur_x = float(self.motion.get_position(0))
            cur_y = float(self.motion.get_position(1))
            if last_pos is not None:
                if (abs(cur_x - last_pos[0]) <= 0.0005
                        and abs(cur_y - last_pos[1]) <= 0.0005):
                    stable_count += 1
                else:
                    stable_count = 0
            last_pos = (cur_x, cur_y)

            reached = (
                abs(cur_x - target_x) <= tolerance_x
                and abs(cur_y - target_y) <= tolerance_y
            )

            # 多轴组：GroupMoveAbsolute 已阻塞到运动完成，再读控制器 setpoint。
            # 编码器静态偏差（约 10–20 µm）不应被误判为“未到位”。
            if multi_group and stable_count >= 2:
                try:
                    group = self.motion.axis_group(0)
                    ret = self.motion.xps._xps.GroupPositionSetpointGet(
                        self.motion.xps._sid, group, 2
                    )
                    if ret[0] == 0:
                        sp_x, sp_y = float(ret[1]), float(ret[2])
                        if (abs(sp_x - target_x) <= 1e-3
                                and abs(sp_y - target_y) <= 1e-3):
                            return cur_x, cur_y
                except Exception:
                    pass

            if reached:
                consecutive_reached += 1
                if consecutive_reached >= 2:
                    return cur_x, cur_y
            else:
                consecutive_reached = 0

            if time.monotonic() >= deadline:
                raise TimeoutError(
                    "位移台到位超时: "
                    f"目标=({target_x:.6f}, {target_y:.6f}) mm, "
                    f"当前=({cur_x:.6f}, {cur_y:.6f}) mm"
                )

            time.sleep(0.01)

        raise RuntimeError("扫描已停止")

    def _return_stage_to_start(self, origin_x, origin_y):
        """根据实时位置回到扫描起点，而不是依赖计划路径的最终位移。"""
        cur_x = float(self.motion.get_position(0))
        cur_y = float(self.motion.get_position(1))
        dx = origin_x - cur_x
        dy = origin_y - cur_y

        for axis, target, delta in (
            (0, origin_x, dx),
            (1, origin_y, dy),
        ):
            if abs(delta) <= 0.0005:
                continue
            if hasattr(self.motion, 'move_to'):
                self.motion.move_to(target, axis=axis)
            else:
                self.motion.move_by(delta, axis=axis)

        return self.wait_for_stage_target(
            origin_x,
            origin_y,
            dx,
            dy,
            allow_stopped=True,
        )

    def run(self):
        total = len(self.scanner.x)
        use_software_trigger = getattr(
            self.camera, 'supports_software_trigger', False
        )
        origin = None
        success = False
        result_message = "扫描未完成"

        try:
            origin = (
                float(self.motion.get_position(0)),
                float(self.motion.get_position(1)),
            )

            if use_software_trigger:
                self.camera.set_trigger_mode('software')
                settle_time = getattr(self.camera, 'trigger_mode_settle_s', 0.0)
                if settle_time > 0:
                    time.sleep(settle_time)

            for i in range(total):
                if not self.is_running:
                    raise RuntimeError("扫描已停止")

                # 1. 按当前 XY 交换和方向配置移动位移台。
                logical_dx = self.scanner.x[i]
                logical_dy = self.scanner.y[i]
                dx, dy = self._logical_to_physical_deltas(
                    logical_dx, logical_dy
                )
                start_x = float(self.motion.get_position(0))
                start_y = float(self.motion.get_position(1))
                target_x = start_x + dx
                target_y = start_y + dy

                if dx != 0:
                    self.motion.move_by(dx, axis=0)
                if dy != 0:
                    self.motion.move_by(dy, axis=1)

                # 不再固定等待 0.2 s；到位后立即进入采集。
                cur_x, cur_y = self.wait_for_stage_target(
                    target_x, target_y, dx, dy
                )

                # Galaxy 等连续采集相机可能在位移期间积压旧帧。
                # 位移稳定后清空队列，下一次读取将阻塞等待新帧。
                if hasattr(self.camera, 'flush_image_queue'):
                    try:
                        if not self.camera.flush_image_queue():
                            self.log_signal.emit(
                                f"第 {i} 点清空相机缓冲队列失败",
                                "warning",
                            )
                    except Exception as e:
                        self.log_signal.emit(
                            f"第 {i} 点清空相机缓冲队列异常: {e}",
                            "warning",
                        )

                # 2. 每个点只采集一次；任一点读取失败即终止整次扫描。
                if use_software_trigger:
                    self.camera.trigger()

                # Galaxy 的 get_image 会阻塞等待新帧，无需再额外 sleep。
                # 其他非阻塞驱动仍按曝光时间等待。
                if not getattr(self.camera, 'read_waits_for_new_frame', False):
                    time.sleep(max(0.001, self.exposure_s * 1.1))
                raw_img = self.camera.read_newest_image()
                frame_host = time.perf_counter()
                if raw_img is None:
                    raise RuntimeError(f"第 {i} 点未读取到图像，采集失败")
                if np.max(raw_img) <= 0:
                    raise RuntimeError(f"第 {i} 点读取到全黑图像，采集失败")

                raw_img = self.worker_crop(raw_img)
                if raw_img is None:
                    raise RuntimeError(f"第 {i} 点图像裁剪失败，采集失败")
                # 逐帧 TIFF 保存扣暗前、裁剪后的原始帧；H5 仍保存扣暗后数组。
                raw_for_tiff = raw_img.copy()

                # 处理暗场 
                if self.dark_frame is not None:
                    if raw_img.shape != self.dark_frame.shape:
                        raise RuntimeError(
                            "暗场尺寸与当前图像不一致: "
                            f"图像={raw_img.shape}, 暗场={self.dark_frame.shape}"
                        )
                    # 先转换为uint16，然后再转换为int32进行减法，避免溢出
                    img_uint16 = raw_img.astype(np.uint16)
                    dark_uint16 = self.dark_frame.astype(np.uint16)
                    # 转换为int32进行减法，避免uint16溢出
                    img_int32 = img_uint16.astype(np.int32)
                    dark_int32 = dark_uint16.astype(np.int32)
                    subtracted = img_int32 - dark_int32
                    # 将负值设为0
                    subtracted[subtracted < 0] = 0
                    # 转换回uint16
                    final_data = subtracted.astype(np.uint16)
                else:
                    # 确保数据类型为uint16
                    if raw_img.dtype != np.uint16:
                        final_data = raw_img.astype(np.uint16)
                    else:
                        final_data = raw_img
                
                # 扫描线程是采集期间唯一的相机读取者。
                # 界面预览仅接收独立副本，不再从相机取帧。
                logical_x, logical_y = self._physical_to_logical_position(
                    cur_x, cur_y
                )
                self.update_signal.emit(
                    final_data.copy(), logical_x, logical_y, i, frame_host,
                    raw_for_tiff,
                )

            success = True
            result_message = f"采集完成，共 {total} 点"
        except Exception as e:
            result_message = str(e)
        finally:
            if origin is not None:
                try:
                    self._return_stage_to_start(*origin)
                except Exception as e:
                    success = False
                    result_message = (
                        f"{result_message}；回到扫描起点失败: {e}"
                    )
            self.finished_signal.emit(success, result_message)

    def stop(self):
        self.is_running = False


# =========================================================
#  飞行扫描线程：飞扫轴连续匀速运动，相机软触发逐帧采集
# =========================================================
class FlyScanWorker(QThread):
    """飞行扫描，保留与 ScanWorker 相同的信号，界面与 H5 保存逻辑不变。

    逐帧位置直接读取位移台当前坐标（网络回读，精度有限），符合“逐帧位置
    不需要很准”的要求；飞扫轴按设定速度匀速运动，另一轴逐行步进。
    """

    update_signal = pyqtSignal(object, float, float, int, float, object)
    preview_signal = pyqtSignal(object, float, float, int, float)
    log_signal = pyqtSignal(str, str)
    finished_signal = pyqtSignal(bool, str)
    trace_signal = pyqtSignal(object)

    def __init__(
        self,
        camera,
        motion,
        scanner,
        exposure_time_ms,
        crop_params,
        dark_frame=None,
        axis_mapping=(False, False, False),
        fly_axis=1,
        speed_mm_s=2.5,
        pixel_size_mm=0.0025,
        frame_sink=None,
        preview_every=5,
        frame_period_ms=None,
        r2_case=None,
        uniform_mode=False,
        fast_range_mm=0.0,
        slow_step_mm=0.0,
        slow_steps=0,
        accel_mm_s2=0.0,
        guard_mm=0.0,
    ):
        super().__init__()
        self.r2_case = r2_case
        self.uniform_mode = bool(uniform_mode)
        self.fast_range_mm = float(fast_range_mm or 0.0)
        self.slow_step_mm = float(slow_step_mm or 0.0)
        self.slow_steps = int(slow_steps or 0)
        self.accel_mm_s2 = float(accel_mm_s2 or 0.0)
        self.guard_mm = float(guard_mm or 0.0)
        self._prev_accel = None
        self._uniform_params_touched = False
        self._uniform_restore_error = ""
        self._restore_failed = False
        self._restore_error = ""
        self._applied_speed_mm_s = None
        self._applied_accel_mm_s2 = None
        self.frame_meta: list[dict] = []
        self.turn_events: list[dict] = []
        self.camera = camera
        self.motion = motion
        self.scanner = scanner
        self.exposure_s = float(exposure_time_ms) / 1000.0
        self.dark_frame = dark_frame
        self.target_w, self.target_h, self.off_x, self.off_y = crop_params
        self.is_swap, self.inv_x, self.inv_y = axis_mapping
        self.fly_axis = 0 if int(fly_axis) == 0 else 1
        self.speed_mm_s = max(1e-4, float(speed_mm_s))
        self.pixel_size_mm = max(1e-6, float(pixel_size_mm))
        self.is_running = True
        self._origin_phys = {}
        self._prev_velocity = None
        self._trace = None
        self.trace_data = None
        # 高帧率：帧直接进写盘队列；GUI 只每 preview_every 帧拿一帧预览。
        self.frame_sink = frame_sink
        self.preview_every = max(1, int(preview_every))
        self._line_t0 = 0.0
        self._line_start = 0.0
        self._line_end = 0.0
        self._line_cross = 0.0
        self._line_direction = 1
        self._accel = 600.0
        self.line_events: list[dict] = []
        self.phase_events: list[dict] = []

    # --- 逻辑/物理坐标 ---
    def _phase(self, name):
        try:
            self.phase_events.append({
                "phase": str(name),
                "t": float(time.perf_counter()),
            })
        except Exception:
            pass

    @property
    def _x_axis(self):
        return 1 if self.is_swap else 0

    @property
    def _y_axis(self):
        return 0 if self.is_swap else 1

    @property
    def _fly_phys_axis(self):
        """Logical fly axis (X=0/Y=1) -> physical controller axis."""
        return self._x_axis if self.fly_axis == 0 else self._y_axis

    @property
    def _slow_phys_axis(self):
        return self._y_axis if self.fly_axis == 0 else self._x_axis

    def _move_logical(self, x, y):
        """逻辑坐标（以扫描起点为 0）转成位移台绝对坐标后移动。"""
        if x is not None:
            sign = -1.0 if self.inv_x else 1.0
            self.motion.move_to(
                self._origin_phys[self._x_axis] + sign * x, axis=self._x_axis
            )
        if y is not None:
            sign = -1.0 if self.inv_y else 1.0
            self.motion.move_to(
                self._origin_phys[self._y_axis] + sign * y, axis=self._y_axis
            )

    def _logical_position(self):
        lx = (float(self.motion.get_position(self._x_axis))
              - self._origin_phys[self._x_axis])
        ly = (float(self.motion.get_position(self._y_axis))
              - self._origin_phys[self._y_axis])
        return (
            lx * (-1.0 if self.inv_x else 1.0),
            ly * (-1.0 if self.inv_y else 1.0),
        )

    def _approx_logical_position(self):
        """飞扫时按梯形速度曲线估算当前位置，避免每帧两次 XPS 回读。"""
        elapsed = max(0.0, time.monotonic() - self._line_t0)
        speed = self.speed_mm_s
        accel = max(1.0, float(self._accel))
        t_acc = speed / accel
        if elapsed < t_acc:
            distance = 0.5 * accel * elapsed * elapsed
        else:
            distance = 0.5 * accel * t_acc * t_acc + speed * (elapsed - t_acc)
        pos = self._line_start + self._line_direction * distance
        lo, hi = sorted((self._line_start, self._line_end))
        pos = max(lo, min(hi, pos))
        if self.fly_axis == 0:
            return pos, self._line_cross
        return self._line_cross, pos

    def _wait_target(self, lx, ly, tol=0.003, timeout=60.0):
        deadline = time.monotonic() + timeout
        while True:
            if not self.is_running:
                raise RuntimeError("扫描已停止")
            cx, cy = self._logical_position()
            if abs(cx - lx) <= tol and abs(cy - ly) <= tol:
                return
            if time.monotonic() > deadline:
                raise RuntimeError(
                    f"位移台未到位：目标 ({lx:.3f}, {ly:.3f}) mm，"
                    f"当前 ({cx:.3f}, {cy:.3f}) mm"
                )
            time.sleep(0.01)

    # --- 图像裁剪 / 暗场 ---
    def _crop(self, full_image):
        if full_image is None:
            return None
        h_full, w_full = full_image.shape
        target_w, target_h = self.target_w, self.target_h
        off_x, off_y = self.off_x, self.off_y
        if target_w >= w_full and target_h >= h_full:
            return full_image
        center_x = w_full // 2 + off_x
        center_y = h_full // 2 + off_y
        x1 = int(center_x - target_w // 2)
        y1 = int(center_y - target_h // 2)
        x2 = x1 + target_w
        y2 = y1 + target_h
        if x1 < 0:
            x1, x2 = 0, target_w
        if y1 < 0:
            y1, y2 = 0, target_h
        if x2 > w_full:
            x2, x1 = w_full, w_full - target_w
        if y2 > h_full:
            y2, y1 = h_full, h_full - target_h
        x1 = max(0, x1); y1 = max(0, y1)
        x2 = min(w_full, x2); y2 = min(h_full, y2)
        return full_image[y1:y2, x1:x2]

    def _prepare_frame(self, raw_img):
        img = self._crop(raw_img)
        if img is None:
            raise RuntimeError("图像裁剪失败")
        # 逐帧 TIFF 保存扣暗前、裁剪后的原始帧。
        raw_for_tiff = img.copy()
        if self.dark_frame is not None:
            if img.shape != self.dark_frame.shape:
                raise RuntimeError(
                    "暗场尺寸与当前图像不一致: "
                    f"图像={img.shape}, 暗场={self.dark_frame.shape}"
                )
            sub = img.astype(np.int32) - self.dark_frame.astype(np.int32)
            sub[sub < 0] = 0
            return sub.astype(np.uint16), raw_for_tiff
        return img if img.dtype == np.uint16 else img.astype(np.uint16), raw_for_tiff

    # --- 运动 ---
    def _camera_timing_snapshot(self):
        timing = getattr(self.camera, "last_timing", None)
        return dict(timing) if isinstance(timing, dict) else None

    @staticmethod
    def _motion_param_close(actual, target):
        try:
            a, t = float(actual), float(target)
        except (TypeError, ValueError):
            return False
        if not (math.isfinite(a) and math.isfinite(t)):
            return False
        return abs(a - t) <= max(1e-6, abs(t) * 1e-3)

    def _mark_motion_untrusted(self, reason):
        try:
            marker = getattr(self.motion, "mark_motion_params_untrusted", None)
            if callable(marker):
                marker(reason)
            else:
                setattr(self.motion, "_acq_motion_params_untrusted", True)
                setattr(self.motion, "_acq_motion_params_error", str(reason))
        except Exception:
            pass

    def _read_exact_velocity(self):
        getter = getattr(self.motion, "axis_velocity", None)
        if not callable(getter):
            raise RuntimeError("位移台缺少 axis_velocity 读取接口")
        axis = (self._x_axis if self.fly_axis == 0 else self._y_axis)
        try:
            value = getter(axis)
        except Exception as exc:
            raise RuntimeError(f"读取当前飞扫速度失败: {exc}") from exc
        if value is None:
            raise RuntimeError("读取当前飞扫速度失败: 空值")
        value = float(value)
        if not math.isfinite(value):
            raise RuntimeError("读取当前飞扫速度失败: 非有限值")
        return value

    def _read_exact_accel(self):
        getter = getattr(self.motion, "axis_accel_exact", None)
        if not callable(getter):
            raise RuntimeError("位移台缺少 axis_accel_exact 严格回读接口")
        axis = (self._x_axis if self.fly_axis == 0 else self._y_axis)
        try:
            value = getter(axis)
        except Exception as exc:
            raise RuntimeError(f"读取当前飞扫加速度失败: {exc}") from exc
        if value is None:
            raise RuntimeError("读取当前飞扫加速度失败: 空值")
        value = float(value)
        if not math.isfinite(value):
            raise RuntimeError("读取当前飞扫加速度失败: 非有限值")
        return value

    def _apply_uniform_motion_params(self):
        """Strict set+readback for uniform mode; rollback on any failure."""
        self._uniform_restore_error = ""
        set_v = getattr(self.motion, "set_axis_velocity", None)
        set_a = getattr(self.motion, "set_axis_acceleration", None)
        if not callable(set_v) or not callable(set_a):
            raise RuntimeError("位移台缺少速度/加速度写入接口，匀速保护模式禁止启动")
        if self._prev_velocity is None or self._prev_accel is None:
            raise RuntimeError("未取得飞扫前速度/加速度，禁止启动匀速保护模式")
        if not (math.isfinite(self.speed_mm_s) and math.isfinite(self.accel_mm_s2)):
            raise RuntimeError("飞扫速度/加速度不是有限值")
        if self.speed_mm_s <= 0 or self.accel_mm_s2 <= 0:
            raise RuntimeError("飞扫速度/加速度必须 > 0")
        self._uniform_params_touched = True
        phys_axis = (self._x_axis if self.fly_axis == 0 else self._y_axis)
        try:
            ret = set_v(phys_axis, self.speed_mm_s)
            if ret is False:
                raise RuntimeError("设置速度返回 False")
            actual_v = self._read_exact_velocity()
            if not self._motion_param_close(actual_v, self.speed_mm_s):
                raise RuntimeError(
                    f"速度回读不一致: 目标 {self.speed_mm_s:g}, 实际 {actual_v:g}"
                )
            ret = set_a(phys_axis, self.accel_mm_s2)
            if ret is False:
                raise RuntimeError("设置加速度返回 False")
            actual_a = self._read_exact_accel()
            if not self._motion_param_close(actual_a, self.accel_mm_s2):
                raise RuntimeError(
                    f"加速度回读不一致: 目标 {self.accel_mm_s2:g}, 实际 {actual_a:g}"
                )
            self._applied_speed_mm_s = actual_v
            self._applied_accel_mm_s2 = actual_a
            return True
        except Exception as exc:
            rollback_errors = self._rollback_uniform_params()
            message = f"设置飞扫运动参数失败，禁止开始扫描: {exc}"
            if rollback_errors:
                message += f"；回滚失败: {'; '.join(rollback_errors)}"
                self._uniform_restore_error = message
                self._mark_motion_untrusted(message)
                self.log_signal.emit(message, "error")
            else:
                message += "；已恢复扫描前参数"
                self._uniform_params_touched = False
                self.log_signal.emit(message, "warning")
            raise RuntimeError(message) from exc

    def _rollback_uniform_params(self):
        errors = []
        for label, setter_name, target, reader in (
            ("速度", "set_axis_velocity", self._prev_velocity, self._read_exact_velocity),
            ("加速度", "set_axis_acceleration", self._prev_accel, self._read_exact_accel),
        ):
            if target is None:
                errors.append(f"{label}原值缺失")
                continue
            setter = getattr(self.motion, setter_name, None)
            if not callable(setter):
                errors.append(f"{label}写入接口缺失")
                continue
            try:
                ret = setter((self._x_axis if self.fly_axis == 0 else self._y_axis), float(target))
                if ret is False:
                    raise RuntimeError("返回 False")
                actual = reader()
                if not self._motion_param_close(actual, target):
                    raise RuntimeError(
                        f"回滚回读不一致: 目标 {float(target):g}, 实际 {actual:g}"
                    )
            except Exception as exc:
                errors.append(f"{label}: {exc}")
        return errors

    def _check_uniform_soft_limits(self, fast_axis, slow_axis, origin_fast, origin_slow,
                                   half_fast, half_slow):
        limits_getter = getattr(self.motion, "axis_limits", None)
        if not callable(limits_getter):
            raise RuntimeError(
                "匀速保护模式无法读取快/慢轴软限位；已禁止自动运动，"
                "请核对控制器轴映射和限位配置"
            )
        for ax_i, ctr, half_span, label in (
            (fast_axis, origin_fast, half_fast, "快轴"),
            (slow_axis, origin_slow, half_slow, "慢轴"),
        ):
            try:
                lo, hi = limits_getter(ax_i)
            except Exception as exc:
                raise RuntimeError(
                    f"匀速保护模式读取{label}软限位失败（物理轴 {ax_i}）: {exc}；"
                    "已禁止自动运动"
                ) from exc
            if lo is None or hi is None:
                raise RuntimeError(
                    f"匀速保护模式{label}软限位不完整（物理轴 {ax_i}: "
                    f"{lo}..{hi}）；已禁止自动运动"
                )
            try:
                lo_f, hi_f = float(lo), float(hi)
            except (TypeError, ValueError) as exc:
                raise RuntimeError(
                    f"匀速保护模式{label}软限位不是数值（物理轴 {ax_i}: "
                    f"{lo}..{hi}）；已禁止自动运动"
                ) from exc
            if not (math.isfinite(lo_f) and math.isfinite(hi_f)):
                raise RuntimeError(
                    f"匀速保护模式{label}软限位非有限值（物理轴 {ax_i}）；"
                    "已禁止自动运动"
                )
            ok_limit, limit_msg = check_axis_travel(ctr, half_span, lo_f, hi_f)
            if not ok_limit:
                raise RuntimeError(
                    f"{label}行程越界：当前 {ctr:.4f} ± {half_span:.4f} mm，"
                    f"物理轴 {ax_i} 软限位 {lo_f:.4f}..{hi_f:.4f} mm；{limit_msg}"
                )

    def _apply_fly_speed(self):
        if self.uniform_mode:
            return self._apply_uniform_motion_params()
        if hasattr(self.motion, "set_axis_velocity"):
            try:
                self.motion.set_axis_velocity((self._x_axis if self.fly_axis == 0 else self._y_axis), self.speed_mm_s)
            except Exception as e:
                self.log_signal.emit(f"设置飞扫速度失败: {e}", "warning")

    def _restore_fly_speed(self):
        """恢复扫描前参数；匀速模式必须严格回读，失败时显式阻断后续自动运动。"""
        self._restore_failed = False
        self._restore_error = ""
        if self.uniform_mode:
            if not getattr(self, "_uniform_params_touched", False):
                return True
            errors = []
            if self._prev_velocity is None or self._prev_accel is None:
                errors.append("扫描前速度/加速度原值缺失")
            else:
                errors.extend(self._rollback_uniform_params())
            if errors:
                message = "飞扫结束后恢复速度/加速度失败: " + "; ".join(errors)
                self._restore_failed = True
                self._restore_error = message
                self._mark_motion_untrusted(message)
                self.log_signal.emit(
                    message + "；已阻止下一次自动运动，请核对控制器参数后重新连接/重启",
                    "error",
                )
                return False
            self._uniform_params_touched = False
            return True
        if self._prev_velocity is not None and hasattr(self.motion, "set_axis_velocity"):
            try:
                self.motion.set_axis_velocity((self._x_axis if self.fly_axis == 0 else self._y_axis), self._prev_velocity)
            except Exception as exc:
                self.log_signal.emit(f"恢复飞扫速度失败: {exc}", "warning")
        if self._prev_accel is not None:
            setter = getattr(self.motion, "set_axis_acceleration", None)
            if callable(setter):
                try:
                    setter((self._x_axis if self.fly_axis == 0 else self._y_axis), self._prev_accel)
                except Exception as exc:
                    self.log_signal.emit(f"恢复飞扫加速度失败: {exc}", "warning")
        return True

    def _abort_fly_axis(self):
        if hasattr(self.motion, "abort_axis"):
            try:
                self.motion.abort_axis((self._x_axis if self.fly_axis == 0 else self._y_axis))
            except Exception:
                pass

    def _start_fly_move(self, target):
        """在后台线程发起飞扫轴移动（底层命令阻塞到运动完成）。"""
        self._mover_error = None

        def _run():
            try:
                rc = self.motion.move_axis_async((self._x_axis if self.fly_axis == 0 else self._y_axis), target)
                if rc != 0:
                    self._mover_error = f"XPS 移动错误码 {rc}"
            except Exception as exc:
                self._mover_error = str(exc)

        thread = threading.Thread(target=_run, daemon=True)
        thread.start()
        return thread

    def stop(self):
        self.is_running = False

    def run(self):
        self._phase("worker_start")
        success = False
        message = "飞行扫描未完成"
        origin = None
        frames = 0
        try:
            # 逻辑坐标以扫描起点为 0，位移台绝对坐标由该起点加偏移得到。
            self._origin_phys = {
                self._x_axis: float(self.motion.get_position(self._x_axis)),
                self._y_axis: float(self.motion.get_position(self._y_axis)),
            }
            origin = (0.0, 0.0)
            # 记录扫描前速度/加速度；匀速模式必须严格读回，否则禁止启动。
            if self.uniform_mode:
                self._prev_velocity = self._read_exact_velocity()
                self._prev_accel = self._read_exact_accel()
                if not (math.isfinite(self.speed_mm_s) and self.speed_mm_s > 0):
                    raise RuntimeError("匀速模式速度必须为有限正数")
                if not (math.isfinite(self.accel_mm_s2) and self.accel_mm_s2 > 0):
                    raise RuntimeError("匀速模式加速度必须为有限正数")
            else:
                getter = getattr(self.motion, "axis_velocity", None)
                if getter is not None:
                    try:
                        self._prev_velocity = getter((self._x_axis if self.fly_axis == 0 else self._y_axis))
                    except Exception:
                        self._prev_velocity = None
            axis_name = "X" if self.fly_axis == 0 else "Y"
            self.log_signal.emit(
                f"飞行扫描开始：{axis_name} 轴 {self.speed_mm_s:g} mm/s，"
                f"曝光 {self.exposure_s * 1000:g} ms",
                "info",
            )
            self.camera.set_trigger_mode("continuous")
            self.camera.set_ex_time(self.exposure_s)
            try:
                actual_period = float(self.camera.get_frame_period()) * 1e3
            except Exception:
                actual_period = float("nan")
            self.log_signal.emit(
                f"飞扫相机帧周期: {actual_period:.2f} ms", "info"
            )
            self.camera.flush_image_queue()
            # 连续模式刚启动时第一帧会慢一拍，先预热掉，避免吃掉首行的帧。
            try:
                for _ in range(2):
                    self.camera.read_newest_image()
            except Exception as warm_exc:
                self.log_signal.emit(f"相机预热失败: {warm_exc}", "warning")
            self._phase("camera_ready")

            step = max(1e-6, float(self.scanner.step))
            if self.uniform_mode:
                # 快轴：用户范围是匀速段；两端各加加速段和保护段。
                fast_range = max(1e-6, self.fast_range_mm)
                speed = max(1e-4, self.speed_mm_s)
                accel = max(0.01, self.accel_mm_s2)
                guard = max(0.0, self.guard_mm)
                fast_geo = uniform_fast_geometry(fast_range, speed, accel, guard)
                d_acc = fast_geo["accel_distance_mm"]
                line_length = fast_geo["travel_mm"]
                slow_grid = slow_axis_grid(self.slow_step_mm, self.slow_steps)
                cross_length = slow_grid["span_mm"]
                n_lines = slow_grid["lines"]
                cross_positions = list(slow_grid["positions_mm"])
                step = max(1e-6, self.slow_step_mm)
                self.log_signal.emit(
                    f"匀速模式：匀速段 {fast_range:g} mm，加速段 {d_acc:.3f} mm/侧，"
                    f"保护段 {guard:g} mm/侧，实际行程 {line_length:.3f} mm",
                    "info",
                )
            else:
                if self.fly_axis == 0:
                    line_length = float(self.scanner.scan_range_x)
                    cross_length = float(self.scanner.scan_range_y)
                else:
                    line_length = float(self.scanner.scan_range_y)
                    cross_length = float(self.scanner.scan_range_x)
                if line_length <= 0:
                    raise RuntimeError("扫描范围必须大于 0")
                n_lines = max(1, int(round(cross_length / step)) + 1)
                if n_lines == 1:
                    cross_positions = [0.0]
                else:
                    cross_positions = [
                        -cross_length / 2.0 + k * cross_length / (n_lines - 1)
                        for k in range(n_lines)
                    ]
            direction = 1
            idx = 0

            # 新匀速模式：先按软限位校验快轴（含加速/保护段）与慢轴行程。
            # 软限位接口缺失或任一端未知时禁止自动运动，不能跳过预检。
            if self.uniform_mode:
                fast_axis = (self._x_axis if self.fly_axis == 0 else self._y_axis)
                slow_axis = (self._y_axis if self.fly_axis == 0 else self._x_axis)
                origin_fast = float(self.motion.get_position(fast_axis))
                origin_slow = float(self.motion.get_position(slow_axis))
                self._check_uniform_soft_limits(
                    fast_axis, slow_axis, origin_fast, origin_slow,
                    line_length / 2.0, cross_length / 2.0,
                )

            # 被动记录：与扫描时序无关的高频位置轨迹（失败不影响扫描）
            # 位置轨迹时长估算：加速度取该轴真实值（Group6 为 450 mm/s²，
            # 不再是 MFA 的 7.5），避免高速轴把 expected_duration 估得过长。
            accel = max(0.01, float(self.accel_mm_s2)) if self.uniform_mode else 7.5
            accel_getter = getattr(self.motion, "axis_accel", None)
            if accel_getter is not None:
                try:
                    if not self.uniform_mode:
                        accel = float(accel_getter((self._x_axis if self.fly_axis == 0 else self._y_axis)) or accel)
                except Exception:
                    pass
            expected_s = max(
                1.0,
                n_lines
                * (
                    line_length / max(1e-4, self.speed_mm_s)
                    + self.speed_mm_s / max(0.1, accel)
                    + 0.3
                ),
            )
            self._trace = PositionTraceRecorder(
                self.motion,
                axes=(self._x_axis, self._y_axis),
                fly_axis=self.fly_axis,
                expected_duration_s=expected_s,
                pixel_size_mm=getattr(self, "pixel_size_mm", 0.0025),
            )
            if not self._trace.start():
                self.log_signal.emit(
                    f"位置轨迹不可用（不影响扫描）: {self._trace.reason}",
                    "warning",
                )

            # 匀速保护模式在进入任何行运动前设置并回读速度/加速度；
            # 失败则不启动运动（定位/扫描均未开始）。
            if self.uniform_mode:
                self._apply_fly_speed()

            line_events = []
            self._phase("line_loop_start")
            for line in range(n_lines):
                if not self.is_running:
                    raise RuntimeError("扫描已停止")
                line_frame_start = idx
                line_last_frame_host = None
                cross = cross_positions[line]
                line_dir = direction
                start = -line_length / 2.0 if direction > 0 else line_length / 2.0
                end = -start

                if self.fly_axis == 0:
                    self._move_logical(start, cross)
                    self._wait_target(start, cross)
                else:
                    self._move_logical(cross, start)
                    self._wait_target(cross, start)

                if not self.uniform_mode:
                    self._apply_fly_speed()
                # 连续采集模式下相机一直在出图，行开始时先清掉定位期间积压的帧，
                # 再启动飞扫轴运动；逐帧位置直接读取位移台坐标。
                self.camera.flush_image_queue()
                phys_axis = self._x_axis if self.fly_axis == 0 else self._y_axis
                inv = self.inv_x if self.fly_axis == 0 else self.inv_y
                fly_target = self._origin_phys[phys_axis] + (-1.0 if inv else 1.0) * end
                self._line_start = start
                self._line_end = end
                self._line_cross = cross
                self._line_direction = direction
                self._accel = max(1.0, float(accel))
                self._line_t0 = time.monotonic()
                t_move_start = time.perf_counter()
                mover = self._start_fly_move(fly_target)

                line_deadline = (
                    time.monotonic() + line_length / self.speed_mm_s + 5.0
                )
                while self.is_running:
                    raw = self.camera.read_newest_image()
                    frame_host = time.perf_counter()
                    cam_timing = self._camera_timing_snapshot()
                    line_last_frame_host = frame_host
                    if self._trace is not None:
                        # 相机硬件时间戳（PCO timestamp bcd）优先，主机时刻作对照。
                        # 不再每帧做两次 XPS 位置回读；实际位置由 Gathering 轨迹
                        # 在收尾时回填，避免位置查询拖慢 10 ms 级采集。
                        cam_ts = getattr(self.camera, "last_timestamp_s", None)
                        cam_no = getattr(self.camera, "last_image_counter", None)
                        self._trace.mark_frame(
                            time.monotonic(),
                            self.exposure_s,
                            rec_x=float("nan"),
                            rec_y=float("nan"),
                            cam_epoch=cam_ts,
                            counter=cam_no,
                        )
                    saved_ok = False
                    if self.frame_sink is not None:
                        lx, ly = self._approx_logical_position()
                        # 采集线程只裁剪，不做暗场减法；减法留给写盘线程，
                        # 避免 1024² int32 运算拖慢 10 ms 级采集。
                        raw_crop = self._crop(raw)
                        if raw_crop is None:
                            raise RuntimeError("图像裁剪失败")
                        saved_ok = bool(self.frame_sink.submit(
                            raw_crop, raw_crop, lx, ly, idx, frame_host
                        ))
                        if not saved_ok:
                            self.log_signal.emit(
                                "飞扫写盘队列已满，本帧未提交", "warning"
                            )
                        preview_img = raw_crop
                    else:
                        lx, ly = self._approx_logical_position()
                        img, raw_for_tiff = self._prepare_frame(raw)
                        self.update_signal.emit(
                            img, lx, ly, idx, frame_host, raw_for_tiff
                        )
                        preview_img = img
                        saved_ok = True
                    if saved_ok:
                        self.frame_meta.append({
                            "idx": int(idx), "line": int(line),
                            "direction": int(line_dir), "segment": "raster",
                            "t": float(frame_host), "timing": cam_timing,
                        })
                    if idx % self.preview_every == 0:
                        self.preview_signal.emit(
                            preview_img, lx, ly, idx, frame_host
                        )
                    idx += 1
                    frames = idx

                    # 行结束只认实际运动线程完成，不能用速度估算位置提前 break；
                    # 指令 50 mm/s、实际约 39 mm/s 时估算会早停 1–2 mm。
                    if not mover.is_alive():
                        break
                    if time.monotonic() > line_deadline:
                        raise RuntimeError("飞行扫描超时，位移台可能未按预期运动")

                mover.join(timeout=3.0)
                t_motion_done = time.perf_counter()
                if self._mover_error:
                    raise RuntimeError(f"飞扫轴运动失败: {self._mover_error}")

                # 运动线程结束后再补读一帧，覆盖减速末段已曝光但还在相机队列里的帧。
                try:
                    tail_raw = self.camera.read_newest_image()
                    tail_host = time.perf_counter()
                    line_last_frame_host = tail_host
                    if self._trace is not None:
                        self._trace.mark_frame(
                            time.monotonic(),
                            self.exposure_s,
                            rec_x=float("nan"),
                            rec_y=float("nan"),
                            cam_epoch=getattr(self.camera, "last_timestamp_s", None),
                            counter=getattr(self.camera, "last_image_counter", None),
                        )
                    tail_lx, tail_ly = self._approx_logical_position()
                    tail_timing = self._camera_timing_snapshot()
                    tail_saved = False
                    if self.frame_sink is not None:
                        tail_crop = self._crop(tail_raw)
                        if tail_crop is not None:
                            tail_saved = bool(self.frame_sink.submit(
                                tail_crop, tail_crop, tail_lx, tail_ly, idx,
                                tail_host,
                            ))
                            idx += 1
                    else:
                        tail_img, tail_raw_tiff = self._prepare_frame(tail_raw)
                        self.update_signal.emit(
                            tail_img, tail_lx, tail_ly, idx,
                            tail_host, tail_raw_tiff,
                        )
                        idx += 1
                        tail_saved = True
                    if tail_saved:
                        self.frame_meta.append({
                            "idx": int(idx - 1), "line": int(line),
                            "direction": int(line_dir), "segment": "raster_tail",
                            "t": float(tail_host), "timing": tail_timing,
                        })
                except Exception as exc:  # noqa: BLE001
                    self.log_signal.emit(f"行尾补读帧失败: {exc}", "warning")
                frames = idx

                # 等该行减速停止，再进入下一行
                deadline = time.monotonic() + 5.0
                while self.is_running and time.monotonic() < deadline:
                    cx, cy = self._logical_position()
                    pos = cx if self.fly_axis == 0 else cy
                    if abs(pos - end) < 0.01:
                        break
                    time.sleep(0.01)
                direction = -direction
                event = {
                    "line": line + 1,
                    "direction": int(line_dir),
                    "start": float(start),
                    "end": float(end),
                    "frame_start": int(line_frame_start),
                    "frame_end": int(idx - 1),
                    "frame_count": int(idx - line_frame_start),
                    "t_move_start": float(t_move_start),
                    "t_motion_done": float(t_motion_done),
                    "t_last_frame": float(line_last_frame_host or 0.0),
                }
                line_events.append(event)
                self.log_signal.emit(
                    f"行 {line + 1}: {event['frame_count']} 帧，"
                    f"末帧比运动完成早 "
                    f"{(t_motion_done - (line_last_frame_host or t_motion_done)) * 1e3:.1f} ms",
                    "info",
                )

            self.line_events = line_events
            self._phase("line_loop_done")
            success = True
            message = f"飞行扫描完成，共 {frames} 帧"
        except Exception as exc:
            message = str(exc)
        finally:
            self._abort_fly_axis()
            restored = self._restore_fly_speed()
            if self.uniform_mode and not restored:
                success = False
                restore_msg = self._restore_error or "速度/加速度恢复失败"
                message = (
                    f"{message}；{restore_msg}" if message else restore_msg
                )
                self._mark_motion_untrusted(restore_msg)
            if self._trace is not None:
                try:
                    self.trace_data = self._trace.stop()
                    self._phase("trace_stopped")
                    self.trace_signal.emit(self.trace_data)
                except Exception as exc:
                    self.trace_data = None
                    self.log_signal.emit(f"位置轨迹读取失败: {exc}", "warning")
            if origin is not None:
                try:
                    self._move_logical(origin[0], origin[1])
                except Exception:
                    pass
            self._phase("worker_done")
            self.finished_signal.emit(success, message)

# =========================================================
#  连续蛇形飞扫：直线段连续，行尾同时换 X 行距
# =========================================================
class PVTFlyScanWorker(FlyScanWorker):
    """控制器 PVT 整条轨迹：上传一次，XPS 连续执行，相机连续取帧。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.frame_meta = []
        self.line_events = []
        self._pv_t = None
        self._pv_x = None
        self._pv_y = None

    def _build_trajectory(self):
        if getattr(self, "r2_case", None):
            tr = load_r2(self.r2_case)
            # R2 file is physical (X slow, Y fast). The existing run() maps
            # fast=d["x"], slow=d["y"], vx=d["vy"], vy=d["vx"], so adapt here.
            self._pv_t = np.asarray(tr["t"], float)
            self._pv_x = np.asarray(tr["x"], float)
            self._pv_y = np.asarray(tr["y"], float)
            d = {
                "t": self._pv_t,
                "x": np.asarray(tr["y"], float),
                "y": np.asarray(tr["x"], float),
                "vx": np.asarray(tr["vy"], float),
                "vy": np.asarray(tr["vx"], float),
                "total_time": float(tr["duration_s"]),
            }
            return d, self._pv_x, self._pv_y
        step = max(1e-6, float(self.scanner.step))
        if self.fly_axis == 0:
            line_length = float(self.scanner.scan_range_x)
            cross_length = float(self.scanner.scan_range_y)
        else:
            line_length = float(self.scanner.scan_range_y)
            cross_length = float(self.scanner.scan_range_x)
        rows = max(2, int(round(cross_length / step)) + 1)
        d = generate_flyscan(
            vx=self.speed_mm_s, vy=2.5,
            ax=450.0, ay=7.5,
            dx=line_length, dy=step, rows=rows, dt=0.001,
        )
        self._pv_t = np.asarray(d["t"], float)
        # 快轴 = 飞扫轴；慢轴 = 交叉轴
        fast = np.asarray(d["x"], float)
        slow = np.asarray(d["y"], float)
        if self.fly_axis == 0:
            lx = -line_length / 2.0 + fast
            ly = -cross_length / 2.0 + slow
        else:
            lx = -cross_length / 2.0 + slow
            ly = -line_length / 2.0 + fast
        self._pv_x = lx
        self._pv_y = ly
        return d, lx, ly

    def _emit_at(self, raw, elapsed):
        i = int(np.searchsorted(self._pv_t, max(0.0, elapsed), side="right") - 1)
        i = max(0, min(i, len(self._pv_t) - 1))
        lx = float(self._pv_x[i])
        ly = float(self._pv_y[i])
        raw_crop = self._crop(raw)
        if raw_crop is None:
            return
        host = time.perf_counter()
        idx = len(self.frame_meta)
        if self.frame_sink is not None:
            self.frame_sink.submit(raw_crop, raw_crop, lx, ly, idx, host)
        else:
            img, raw_tiff = self._prepare_frame(raw)
            self.update_signal.emit(img, lx, ly, idx, host, raw_tiff)
        if self._trace is not None:
            self._trace.mark_frame(
                time.monotonic(), self.exposure_s,
                rec_x=float("nan"), rec_y=float("nan"),
                cam_epoch=getattr(self.camera, "last_timestamp_s", None),
                counter=getattr(self.camera, "last_image_counter", None),
            )
        self.frame_meta.append({
            "idx": idx, "line": 0, "direction": 0,
            "segment": "pvt", "t": float(host),
            "timing": self._camera_timing_snapshot(),
        })
        if idx % self.preview_every == 0:
            self.preview_signal.emit(raw_crop, lx, ly, idx, host)

    def run(self):
        self._phase("pvt_worker_start")
        success = False
        message = "PVT 飞扫未完成"
        origin = None
        prev_cmd_timeout = None
        try:
            if getattr(self, "is_swap", False):
                raise RuntimeError(
                    "PVT/R2 轨迹按物理 X/Y 固定轴上传；当前启用了 XY 轴交换组合，"
                    "不支持自动 PVT/R2 运动（尚未启动运动）。请取消轴交换或换用非 PVT 模式"
                )
            motion = self.motion
            if not hasattr(motion, "_multi_group_axes") or "GroupTraj" not in motion._multi_group_axes:
                raise RuntimeError("XPS 未配置 GroupTraj（MultipleAxes）")
            group = "GroupTraj"
            xps = motion.xps
            sid = xps._sid
            origin = (
                float(motion.get_position(0)),
                float(motion.get_position(1)),
            )
            self._origin_phys = {0: origin[0], 1: origin[1]}
            if getattr(self, "r2_case", None):
                if self.fly_axis != 1:
                    raise RuntimeError("R2 轨迹固定为物理 Y 快轴 / X 慢轴；请选择 Y 飞扫轴")
                if (origin[0] < -0.01 or origin[0] + 24.0 > 25.01
                        or origin[1] < -0.01 or origin[1] + 38.0 > 300.01):
                    raise RuntimeError(
                        f"R2 轨迹起点越界: 当前 ({origin[0]:.3f}, {origin[1]:.3f}) mm；"
                        "需 0≤X≤1.0 mm、0≤Y≤262 mm，请先 home/移到安全起点"
                    )
            d, lx, ly = self._build_trajectory()
            # 绝对坐标：origin + 逻辑坐标
            ax = origin[0] + lx
            ay = origin[1] + ly
            t = d["t"]
            vx = d["vy"]
            vy = d["vx"]
            lines = []
            for i in range(len(t) - 1):
                lines.append(
                    f"{float(t[i+1]-t[i]):.8f}, "
                    f"{float(ax[i+1]-ax[i]):.8f}, {float(vx[i+1]):.8f}, "
                    f"{float(ay[i+1]-ay[i]):.8f}, {float(vy[i+1]):.8f}"
                )
            name = f"app_pvt_{int(time.time())}.trj"
            xps.upload_trajectory(name, "\n".join(lines) + "\n")
            ver = xps._xps.MultipleAxesPVTVerification(sid, group, name)
            if ver[0] != 0:
                raise RuntimeError(
                    f"PVT 轨迹未通过控制器验证: {ver[0]} {ver[1]}"
                )
            self._phase("pvt_uploaded")

            self.camera.set_trigger_mode("continuous")
            self.camera.set_ex_time(self.exposure_s)
            # 使用界面当前帧周期；旧代码写死 10.43 ms，在 1024 ROI /
            # 当前读出模式下低于相机最短帧周期，会报 FrameRate 错误 6。
            period_s = (
                self.frame_period_ms / 1000.0
                if self.frame_period_ms > 0
                else float(self.camera.get_frame_period())
            )
            try:
                min_period = float(self.camera.get_min_frame_period())
            except Exception:
                min_period = 0.0
            if min_period > 0:
                period_s = max(period_s, min_period)
            self.camera.set_frame_period(period_s)
            self.log_signal.emit(
                f"PVT 相机帧周期: {period_s * 1e3:.2f} ms "
                f"（最短 {min_period * 1e3:.2f} ms）",
                "info",
            )
            self.camera.flush_image_queue()
            self.camera.read_newest_image()
            self.camera.read_newest_image()

            self._trace = PositionTraceRecorder(
                motion, axes=(0, 1), fly_axis=self.fly_axis,
                expected_duration_s=max(5.0, float(d["total_time"]) + 3.0),
                pixel_size_mm=self.pixel_size_mm,
            )
            self._trace.start()
            if not getattr(self, "r2_case", None):
                # R2 是相对当前起点的预验证轨迹；不再用 GroupMoveAbsolute
                # 做起点定位（大范围 GroupMoveAbsolute 曾触发 X 慢轴跟随错误）。
                xps.move_group(group, x=float(ax[0]), y=float(ay[0]))
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline:
                    if "Ready" in xps.get_group_status().get(group, ""):
                        break
                    time.sleep(0.02)
            self._phase("pvt_start_ready")
            # 丢掉预定位期间积压的旧帧，PVT 从干净队列开始
            self.camera.flush_image_queue()
            self.camera.read_newest_image()

            prev_cmd_timeout = getattr(xps._xps, "_acq_command_timeout", None)
            xps._xps._acq_command_timeout = max(
                120.0, float(d["total_time"]) + 30.0
            )
            pvt_ret = []

            def _execute_pvt():
                try:
                    pvt_ret.append(
                        xps._xps.MultipleAxesPVTExecution(sid, group, name, 1)
                    )
                except Exception as exc:
                    pvt_ret.append((-1, repr(exc)))

            run_thread = threading.Thread(target=_execute_pvt, daemon=True)
            t0 = time.perf_counter()
            run_thread.start()
            while run_thread.is_alive() and self.is_running:
                self._emit_at(self.camera.read_newest_image(), time.perf_counter() - t0)
            run_thread.join(timeout=5.0)
            if pvt_ret and isinstance(pvt_ret[0], tuple) and pvt_ret[0][0] != 0:
                raise RuntimeError(
                    f"PVT 执行返回错误: {pvt_ret[0][0]} {pvt_ret[0][1]}"
                )
            # 行尾补一帧
            try:
                self._emit_at(self.camera.read_newest_image(), time.perf_counter() - t0)
            except Exception:
                pass
            self._phase("pvt_motion_done")
            success = True
            message = f"PVT 飞扫完成，共 {len(self.frame_meta)} 帧"
        except Exception as exc:
            message = str(exc)
        finally:
            try:
                xps._xps._acq_command_timeout = (
                    prev_cmd_timeout if prev_cmd_timeout is not None else 10.0
                )
            except Exception:
                pass
            try:
                if self._trace is not None:
                    self.trace_data = self._trace.stop()
                    self.trace_signal.emit(self.trace_data)
            except Exception:
                pass
            if not getattr(self, "r2_case", None):
                # R2 结束后留在终点；不能用 GroupMoveAbsolute 大范围返回，
                # 之前实测会触发 MFA-CC X 慢轴跟随错误。
                try:
                    self._move_logical(0.0, 0.0)
                except Exception:
                    pass
            else:
                try:
                    self.log_signal.emit(
                        "R2 轨迹结束：位移台停在终点，不自动回零", "info"
                    )
                except Exception:
                    pass
            self._phase("pvt_worker_done")
            self.finished_signal.emit(success, message)



    """首版连续蛇形：Y 轴直线往返，行尾 X 走一个行距，相机全程连续。

    两轴仍分属 Group2/Group6，没有 XY 组，因此第一版用两个单轴异步运动
    同步启动完成换行；轨迹为直角换向，不是 XPS XYLineArc 的圆弧。
    """

    def __init__(self, *args, **kwargs):
        self.frame_period_ms = float(kwargs.pop("frame_period_ms", 0.0) or 0.0)
        r2_case = kwargs.pop("r2_case", None)
        super().__init__(*args, **kwargs)
        self.r2_case = r2_case
        self.frame_meta: list[dict] = []
        self.turn_events: list[dict] = []

    def _emit_raw(self, raw, line, direction, segment, t_line0=None):
        raw_crop = self._crop(raw)
        if raw_crop is None:
            return False
        lx, ly = self._approx_logical_position()
        host = time.perf_counter()
        if self.frame_sink is not None:
            if not self.frame_sink.submit(
                raw_crop, raw_crop, lx, ly, len(self.frame_meta), host
            ):
                return False
        else:
            img, raw_tiff = self._prepare_frame(raw)
            self.update_signal.emit(
                img, lx, ly, len(self.frame_meta), host, raw_tiff
            )
        if self._trace is not None:
            self._trace.mark_frame(
                time.monotonic(), self.exposure_s,
                rec_x=float("nan"), rec_y=float("nan"),
                cam_epoch=getattr(self.camera, "last_timestamp_s", None),
                counter=getattr(self.camera, "last_image_counter", None),
            )
        idx = len(self.frame_meta)
        self.frame_meta.append({
            "idx": idx, "line": int(line), "direction": int(direction),
            "segment": str(segment), "t": float(host),
            "timing": self._camera_timing_snapshot(),
        })
        if idx % self.preview_every == 0:
            self.preview_signal.emit(raw_crop, lx, ly, idx, host)
        return True

class SnakeFlyScanWorker(FlyScanWorker):
    """实验性软件同步蛇形（保留代码，默认不启用）。"""

    def _start_cross_move(self, target):
        axis = self._x_axis
        thread = threading.Thread(
            target=self.motion.move_to,
            args=(float(target),),
            kwargs={"axis": axis},
            daemon=True,
        )
        thread.start()
        return thread

    def run(self):
        self._phase("snake_worker_start")
        success = False
        message = "连续蛇形扫描未完成"
        origin = None
        try:
            self._origin_phys = {
                self._x_axis: float(self.motion.get_position(self._x_axis)),
                self._y_axis: float(self.motion.get_position(self._y_axis)),
            }
            origin = (0.0, 0.0)
            self.camera.set_trigger_mode("continuous")
            self.camera.set_ex_time(self.exposure_s)
            if self.frame_period_ms > 0:
                try:
                    self.camera.set_frame_period(self.frame_period_ms / 1000.0)
                except Exception as exc:
                    self.log_signal.emit(
                        f"蛇形帧周期设置失败: {exc}", "warning"
                    )
            self.camera.flush_image_queue()
            for _ in range(2):
                self.camera.read_newest_image()
            self._phase("snake_camera_ready")

            step = max(1e-6, float(self.scanner.step))
            if self.fly_axis == 0:
                line_length = float(self.scanner.scan_range_x)
                cross_length = float(self.scanner.scan_range_y)
            else:
                line_length = float(self.scanner.scan_range_y)
                cross_length = float(self.scanner.scan_range_x)
            n_lines = max(1, int(round(cross_length / step)) + 1)
            if n_lines == 1:
                cross_positions = [0.0]
            else:
                cross_positions = [
                    -cross_length / 2.0 + k * cross_length / (n_lines - 1)
                    for k in range(n_lines)
                ]

            self._apply_fly_speed()
            try:
                accel_getter = getattr(self.motion, "axis_accel", None)
                accel = float(accel_getter(self.fly_axis) or 7.5)
            except Exception:
                accel = 7.5
            self._trace = PositionTraceRecorder(
                self.motion,
                axes=(self._x_axis, self._y_axis),
                fly_axis=self.fly_axis,
                expected_duration_s=max(
                    5.0,
                    n_lines * (line_length / max(1e-4, self.speed_mm_s) + 1.0),
                ),
                pixel_size_mm=self.pixel_size_mm,
            )
            self._trace.start()
            cross_axis = self._x_axis
            fly_phys = self._y_axis if self.fly_axis else self._x_axis
            fly_inv = self.inv_y if self.fly_axis else self.inv_x
            cross_inv = self.inv_x if self.fly_axis else self.inv_y
            prev_cross_v = None
            try:
                prev_cross_v = float(self.motion.axis_velocity(cross_axis))
            except Exception:
                pass
            try:
                cross_v = min(
                    20.0,
                    float(self.motion.axis_max_velocity(cross_axis)),
                )
                self.motion.set_axis_velocity(cross_axis, cross_v)
            except Exception:
                pass

            # 预定位到第一行起点
            first_start = -line_length / 2.0
            first_x = cross_positions[0] if self.fly_axis else first_start
            first_y = first_start if self.fly_axis else cross_positions[0]
            self._move_logical(first_x, first_y)
            self._wait_target(first_x, first_y)
            self._phase("snake_preposition_done")

            line_events = []
            direction = 1
            for line in range(n_lines):
                start = -line_length / 2.0 if direction > 0 else line_length / 2.0
                end = -start
                cross = cross_positions[line]
                self._line_start = start
                self._line_end = end
                self._line_cross = cross
                self._line_direction = direction
                self._line_t0 = time.monotonic()
                target = self._origin_phys[fly_phys] + (-1.0 if fly_inv else 1.0) * end
                t0 = time.perf_counter()
                mover = self._start_fly_move(target)
                frame_start = len(self.frame_meta)
                while self.is_running:
                    self._emit_raw(
                        self.camera.read_newest_image(), line + 1,
                        direction, "straight",
                    )
                    if not mover.is_alive():
                        break
                    if time.monotonic() - self._line_t0 > (
                        line_length / max(1e-4, self.speed_mm_s) + 5.0
                    ):
                        raise RuntimeError("蛇形直线段超时")
                mover.join(timeout=3.0)
                # 行尾补一帧
                try:
                    self._emit_raw(
                        self.camera.read_newest_image(), line + 1,
                        direction, "straight",
                    )
                except Exception:
                    pass
                t_done = time.perf_counter()
                line_events.append({
                    "line": line + 1, "direction": int(direction),
                    "cross": float(cross), "frame_start": int(frame_start),
                    "frame_end": int(len(self.frame_meta) - 1),
                    "frame_count": int(len(self.frame_meta) - frame_start),
                    "t_move_start": float(t0), "t_motion_done": float(t_done),
                })
                self.log_signal.emit(
                    f"蛇形行 {line + 1}: {line_events[-1]['frame_count']} 帧，"
                    f"运动 {((t_done - t0) * 1e3):.1f} ms",
                    "info",
                )

                if line == n_lines - 1:
                    break
                # 行尾换行：X 单轴走行距，相机继续取帧
                next_cross = cross_positions[line + 1]
                t_turn0 = time.perf_counter()
                cross_target = (
                    self._origin_phys[cross_axis]
                    + (-1.0 if cross_inv else 1.0) * next_cross
                )
                cross_mover = self._start_cross_move(cross_target)
                turn_frames = 0
                while self.is_running and cross_mover.is_alive():
                    self._emit_raw(
                        self.camera.read_newest_image(), line + 1,
                        direction, "turn",
                    )
                    turn_frames += 1
                cross_mover.join(timeout=3.0)
                for _ in range(2):
                    try:
                        self._emit_raw(
                            self.camera.read_newest_image(), line + 1,
                            direction, "turn",
                        )
                        turn_frames += 1
                    except Exception:
                        break
                self.turn_events.append({
                    "after_line": line + 1,
                    "frame_count": int(turn_frames),
                    "t_start": float(t_turn0),
                    "t_done": float(time.perf_counter()),
                })
                self.line_events = line_events
                direction = -direction

            self.line_events = line_events
            self._phase("snake_lines_done")
            if prev_cross_v is not None:
                try:
                    self.motion.set_axis_velocity(cross_axis, prev_cross_v)
                except Exception:
                    pass
            success = True
            message = f"连续蛇形完成，共 {len(self.frame_meta)} 帧"
        except Exception as exc:
            message = str(exc)
        finally:
            self._abort_fly_axis()
            self._restore_fly_speed()
            if origin is not None:
                try:
                    self._move_logical(0.0, 0.0)
                except Exception:
                    pass
            if self._trace is not None:
                try:
                    self.trace_data = self._trace.stop()
                    self._phase("snake_trace_stopped")
                    self.trace_signal.emit(self.trace_data)
                except Exception:
                    self.trace_data = None
            self._phase("snake_worker_done")
            self.finished_signal.emit(success, message)



class InteractiveImageView(QGraphicsView):
    mouse_hover_signal = pyqtSignal(int, int, int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.scene = QGraphicsScene(self)
        self.setScene(self.scene)
        self.pixmap_item = None
        self.np_img = None 
        self.setMouseTracking(True) 
        self.setStyleSheet("background: #000; border: 0px;")
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        # 关掉滚动条：图像始终按窗口等比缩放，避免切换尺寸后出现滑条
        self.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        
        self.curr_img_x = -1
        self.curr_img_y = -1
        self._image_size = None
        self._mouse_timer = QElapsedTimer()
        self._mouse_timer.start()

        self.v_line = None
        self.h_line = None
        self.circle = None

    def update_image(self, image_data, show_mask=False, bit_depth=16, diameter_px=None, raw_image=None):
        # ===========================
        # 显示图像
        # ===========================
        # np_img 保存原始像素（鼠标读数、重绘都用它）；image_data 可能已做 Log 显示变换
        self.np_img = raw_image if raw_image is not None else image_data
        if image_data.dtype == np.uint16:
            display_data = image_data
        else:
            display_data = np.asarray(image_data, dtype=np.uint16)
        # 仅转换为 16 位容器，不移位、不缩放，保留原始像素数值。
        # 但 12 位等低位深数据若直接按 16 位满量程显示会几乎全黑，
        # 这里只对“显示副本”左移到 16 位满量程；H5/TIF 仍保存原始值。
        depth = int(bit_depth) if bit_depth else 16
        if 0 < depth < 16:
            max_value = np.uint16((1 << depth) - 1)
            display_data = np.left_shift(
                np.minimum(display_data, max_value), 16 - depth
            )
        display_data = np.ascontiguousarray(display_data)

        h, w = display_data.shape
        qimg = QImage(display_data.data, w, h ,QImage.Format.Format_Grayscale16)
        pix = QPixmap.fromImage(qimg)
        size_changed = self._image_size != (w, h)
        self._image_size = (w, h)
        
        # 更新图片对象
        if self.pixmap_item is None:
            self.pixmap_item = self.scene.addPixmap(pix)
            self.pixmap_item.setZValue(0) # 图片永远在最底层
        else:
            self.pixmap_item.setPixmap(pix)

        # ===========================
        # 中心十字线 + 可调直径圆（辅助对准相机）
        # ===========================
        if show_mask:
            cx, cy = w / 2 + 0.5, h / 2 + 0.5
            max_radius = max(1.0, min(w, h) / 2 - 1)
            try:
                diameter = float(diameter_px) if diameter_px else 0.0
            except (TypeError, ValueError):
                diameter = 0.0
            radius = diameter / 2.0
            if radius <= 0:
                radius = min(w, h) / 2 - 10
            radius = max(1.0, min(radius, max_radius))
            if self.v_line is None:
                self.v_line = self.scene.addLine(
                    0, 0, 0, 0, QPen(QColor("red"), 0, Qt.PenStyle.DashLine)
                )
                self.h_line = self.scene.addLine(
                    0, 0, 0, 0, QPen(QColor("blue"), 0, Qt.PenStyle.DashLine)
                )
                self.circle = self.scene.addEllipse(
                    0, 0, 0, 0, QPen(QColor("green"), 2, Qt.PenStyle.SolidLine)
                )
                for item in (self.v_line, self.h_line, self.circle):
                    item.setZValue(10)
            self.v_line.setLine(cx, 0, cx, h)
            self.h_line.setLine(0, cy, w, cy)
            self.circle.setRect(
                cx - radius, cy - radius, radius * 2, radius * 2
            )

        for item in (self.v_line, self.h_line, self.circle):
            if item is not None:
                item.setVisible(show_mask)

        if size_changed:
            # 场景矩形跟随图像尺寸，避免沿用上一幅图的尺寸导致缩放/留白
            self.setSceneRect(self.pixmap_item.sceneBoundingRect())
            self._fit_image()

    def _fit_image(self):
        if self.pixmap_item is not None and not self.pixmap_item.pixmap().isNull():
            # 完整显示整幅图像（保持比例），窗口比例不一致时上下/左右会留黑边，
            # 这样能看到全部视野，不会被裁掉边缘。
            self.fitInView(
                self.pixmap_item.sceneBoundingRect(),
                Qt.AspectRatioMode.KeepAspectRatio,
            )

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_image()

    def mouseMoveEvent(self, event):
        if (self.np_img is not None and self.pixmap_item is not None
                and self._mouse_timer.elapsed() >= 33):
            self._mouse_timer.restart()
            scene_pos = self.mapToScene(event.pos())
            item_pos = self.pixmap_item.mapFromScene(scene_pos)
            x, y = int(item_pos.x()), int(item_pos.y())

            h, w = self.np_img.shape
            if 0 <= x < w and 0 <= y < h:
                val = self.np_img[y, x]
                self.mouse_hover_signal.emit(x, y, val)
            else:
                self.mouse_hover_signal.emit(-1, -1, 0)
        super().mouseMoveEvent(event)

# =========================================================
#  主逻辑窗口
# =========================================================
class LogicWindow(ModernUI):
    def __init__(self):
        super().__init__()
        sys.excepthook = self.handle_exception
        
        # --- 1. 替换图像控件 ---
        old_layout = self.image_area.layout()
        if old_layout:
            while old_layout.count():
                item = old_layout.takeAt(0)
                if item.widget(): item.widget().deleteLater()
        else:
            old_layout = QVBoxLayout(self.image_area)
            
        self.image_view = InteractiveImageView()
        old_layout.addWidget(self.image_view)

        # --- 2. 内部变量 ---
        self.camera = None
        self.motion = None
        self.laser = None
        self.shutter = None
        self.motion_initializing = False
        self.stage_init_thread = None
        self.zero_stage_x = None
        self.zero_stage_y = None
        self.is_init = False
        self.pos_ref = True
        
        # 实时流定时器
        self.timer = QTimer()
        self.timer.setInterval(33)
        self.timer.timeout.connect(self.update_frame) 
        self.camera_lock = threading.RLock()
        # Windows 默认定时器粒度 15.625 ms，会让 time.sleep(0.001) 变成 15.6 ms，
        # 帧检测时刻被量化；这里申请 1 ms 定时器分辨率（退出时释放）。
        try:
            import ctypes

            ctypes.windll.winmm.timeBeginPeriod(1)
            self._timer_resolution_set = True
        except Exception:
            self._timer_resolution_set = False
        self.live_worker = None
        self.is_live = False
        self.scan_in_progress = False
        self._resume_live_after_scan = False
        self._is_saturated = None
        self._mouse_is_saturated = None
        self._log_lut = None
        self._log_lut_bit_depth = None
        self._stats_timer = QElapsedTimer()
        self._stats_timer.start()
        self._exposure_timer = QTimer(self)
        self._exposure_timer.setSingleShot(True)
        self._exposure_timer.setInterval(250)
        self._exposure_timer.timeout.connect(self._apply_exposure_time)
        # 相机连接期间在按钮上显示已等待秒数（Andor USB3 打开需要数秒）。
        self._cam_connect_timer = QTimer(self)
        self._cam_connect_timer.setInterval(1000)
        self._cam_connect_timer.timeout.connect(self._update_camera_connect_status)
        self._cam_connect_started = 0.0
        # 串口设备热插拔：适配器被拔掉时自动断开，避免界面仍显示“已连接”
        self._io_watchdog = QTimer(self)
        self._io_watchdog.setInterval(2000)
        self._io_watchdog.timeout.connect(self._check_io_presence)
        self._io_watchdog.start()
        self.last_mouse_x = 0
        self.last_mouse_y = 0
        self.image_view.mouse_hover_signal.connect(self.on_mouse_moved)
        self.default_save_dir = "please change this to your own path"
        self.dark_frame = None
        self.cmi_dark = None
        self.save_dir = self.default_save_dir
        self.pixel_size = 6.5e-3  # mm，默认 6.5 µm（Andor Zyla 系列），连接相机后按型号表更新
        self._last_trace = None
        self.bit_depth = 16
        # 软硬结合 ROI：硬件画布由相机输出，残余偏移/尺寸由软件裁剪
        self._effective_crop = None
        self._hw_roi_info = None

        # 写盘会话状态（v1.4.0）：新建/追加、会话区间、写盘失败计数
        self._scan_new_file = True
        self._session_mode = "new"
        self._session_index = 0
        self._session_frame_start = 0
        self._session_id = ""
        self._scan_frames_written = 0
        self._h5_write_failures = 0
        self._h5_write_error = ""
        self._frame_time_sources: set[str] = set()
        self._scan_started_utc = ""
        self._scan_backup_path = ""
        self._dark_captured_this_scan = False
        # 只有本会话真正创建/打开成功的目标文件才允许收尾改写、写轨迹与 TIFF
        self._session_owns_file = False
        self._owned_file_key = None
        self._append_target_key = None
        # 高帧率写盘：H5 句柄跨帧复用，逐帧 TIFF 由后台线程写
        self._scan_h5_handle = None
        self._scan_h5_handle_path = ""
        self._tiff_writer: _AsyncTiffWriter | None = None
        self._scan_writer: _ScanFrameWriter | None = None

        # --- 3. 信号绑定 ---
        self.btn_open_cam.clicked.connect(self.start_init_camera)
        self.btn_disconnect_cam.clicked.connect(self.disconnect_camera)
        self._shutter_updating = False
        self.combo_shutter.currentIndexChanged.connect(self._on_shutter_mode_changed)
        self.combo_readout_rate.currentIndexChanged.connect(
            self._on_readout_rate_changed
        )
        self.chk_hw_roi.toggled.connect(lambda _checked: self._apply_hardware_roi())
        for roi_edit in (self.roi_w, self.roi_h, self.off_x, self.off_y):
            roi_edit.editingFinished.connect(self._apply_hardware_roi)
        self.btn_connect_stage.clicked.connect(self.start_init_motion)
        self.btn_disconnect_stage.clicked.connect(self.disconnect_motion)
        self.btn_initialize_stage.clicked.connect(self.start_stage_initialization)
        self.stage_widget.setEnabled(False)

        # 激光器（YSL SC-5-FC）
        self.btn_laser_refresh.clicked.connect(self.refresh_laser_ports)
        self.btn_laser_connect.clicked.connect(self.connect_laser)
        self.btn_laser_disconnect.clicked.connect(self.disconnect_laser)
        self.btn_laser_set_power.clicked.connect(self.set_laser_power)
        self.btn_laser_on.clicked.connect(self.laser_on)
        self.btn_laser_off.clicked.connect(self.laser_off)
        self.btn_laser_error.clicked.connect(self.query_laser_error)
        self.refresh_laser_ports()

        # 大恒 GCI-73M 快门（RS232）
        self.btn_shutter_refresh.clicked.connect(self.refresh_shutter_ports)
        self.btn_shutter_connect.clicked.connect(self.connect_shutter)
        self.btn_shutter_disconnect.clicked.connect(self.disconnect_shutter)
        self.btn_shutter_close.clicked.connect(self.shutter_close_all)
        self.btn_shutter_open_all.clicked.connect(lambda: self.shutter_open(0))
        self.btn_shutter_open1.clicked.connect(lambda: self.shutter_open(1))
        self.btn_shutter_open2.clicked.connect(lambda: self.shutter_open(2))
        self.btn_shutter_open3.clicked.connect(lambda: self.shutter_open(3))
        self.refresh_shutter_ports()
        
        self.btn_live.clicked.connect(self.toggle_live)
        self.btn_cap.clicked.connect(self.start_scan)
        self.btn_fly_scan.clicked.connect(self.start_fly_scan)
        self.btn_save.clicked.connect(self.on_manual_save)
        self.btn_browse.clicked.connect(self.select_folder)
        self.btn_clean_backups.clicked.connect(self.clean_scan_backups)
        self.btn_show_path.clicked.connect(self.preview_scan_path)
        self.btn_load_params.clicked.connect(self.load_params_from_h5)

        # 中心十字线 / 圆：改直径或开关后立即重绘（预览暂停时也能看到）
        self.chk_mask.toggled.connect(self._refresh_center_overlay)
        self.chk_log.toggled.connect(self._refresh_center_overlay)
        self.spin_circle_diameter.valueChanged.connect(self._refresh_center_overlay)

        # 位移台控制
        self.stage_widget.btn_up.clicked.connect(lambda: self.move_stage_manual('Y', 1))
        self.stage_widget.btn_down.clicked.connect(lambda: self.move_stage_manual('Y', -1))
        self.stage_widget.btn_left.clicked.connect(lambda: self.move_stage_manual('X', -1))
        self.stage_widget.btn_right.clicked.connect(lambda: self.move_stage_manual('X', 1))
        self.stage_widget.btn_go.clicked.connect(self.move_stage_absolute)
        self.stage_widget.btn_zero.clicked.connect(self.zero_stage)

        # 辅助功能
        self.btn_center.clicked.connect(self.calculate_center)
        self.exposure_spin.valueChanged.connect(self.set_exposure_time)

        # 飞行扫描参数联动（速度 / 曝光 / 模糊像素 三种量互相推算）
        self._fly_updating = False
        self._fly_planned_total = 0
        self._fly_actual = {"frames": 0, "xmin": None, "xmax": None,
                            "ymin": None, "ymax": None}
        self.combo_fly_mode.currentTextChanged.connect(self._update_fly_calc)
        self.combo_fly_known.currentTextChanged.connect(self._update_fly_calc)
        self.combo_fly_axis.currentTextChanged.connect(self._update_fly_calc)
        self.combo_fly_axis.currentTextChanged.connect(self._update_fly_speed_limit)
        for fly_spin in (
            self.spin_fly_speed,
            self.spin_fly_exposure,
            self.spin_fly_blur,
            self.spin_fly_spacing,
            self.spin_fly_pixel,
        ):
            fly_spin.valueChanged.connect(self._update_fly_calc)
        self.spin_fly_period.valueChanged.connect(self._apply_fly_period)
        self.btn_fly_period_min.clicked.connect(self._use_min_fly_period)
        self.combo_fly_path.currentIndexChanged.connect(self._on_fly_path_changed)
        self._sync_status_timer = QTimer(self)
        self._sync_status_timer.setInterval(500)
        self._sync_status_timer.timeout.connect(self._refresh_sync_status)
        self._update_fly_calc()

        # 飞扫曝光直接下发相机（防抖 250 ms），方便在预览里实时看光子数
        self._fly_exposure_timer = QTimer(self)
        self._fly_exposure_timer.setSingleShot(True)
        self._fly_exposure_timer.setInterval(250)
        self._fly_exposure_timer.timeout.connect(self._apply_fly_exposure)
        self.spin_fly_exposure.valueChanged.connect(self._on_fly_exposure_changed)

        # 飞扫范围/步长变化时刷新“预计张数与位置”
        for fly_edit in (self.fly_fast_range, self.fly_slow_step):
            fly_edit.editingFinished.connect(self._update_fly_plan)
        self.fly_slow_steps.valueChanged.connect(self._update_fly_plan)
        self.spin_fly_accel.valueChanged.connect(self._update_fly_plan)
        self.spin_fly_guard.valueChanged.connect(self._update_fly_plan)
        self.combo_fly_axis.currentTextChanged.connect(self._update_fly_plan)
        self.spin_fly_speed.valueChanged.connect(self._update_fly_plan)
        self.spin_fly_exposure.valueChanged.connect(self._update_fly_plan)
        self._update_fly_plan()

        # 飞扫路径预览：预计点随参数变化，实际点在采集中叠加显示
        self._fly_actual_points = []
        self._fly_preview_last = 0.0
        self._fly_per_line = 0
        self._fly_axis_user_set = False
        self.combo_fly_axis.activated.connect(self._mark_fly_axis_user_set)
        # 参数改动用防抖重绘，避免拖速度条时每个值都重画一次 matplotlib
        self._fly_preview_timer = QTimer(self)
        self._fly_preview_timer.setSingleShot(True)
        self._fly_preview_timer.setInterval(150)
        self._fly_preview_timer.timeout.connect(self._draw_fly_preview)
        for fly_edit in (self.fly_fast_range, self.fly_slow_step):
            fly_edit.editingFinished.connect(self._draw_fly_preview)
        self.fly_slow_steps.valueChanged.connect(self._draw_fly_preview)
        self.spin_fly_accel.valueChanged.connect(self._draw_fly_preview)
        self.spin_fly_guard.valueChanged.connect(self._draw_fly_preview)
        self.combo_fly_axis.currentTextChanged.connect(self._draw_fly_preview)
        self.lbl_fly_preview.on_click = self._show_fly_preview_large
        QTimer.singleShot(0, self._draw_fly_preview)

    def handle_exception(self, exc_type, exc_value, exc_traceback):
        """全局异常捕获"""
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc_value, exc_traceback)
            return

        error_msg = "".join(traceback.format_exception(exc_type, exc_value, exc_traceback))
        print(error_msg, file=sys.stderr)
        
        header = f"⛔ 【系统崩溃/错误】 {exc_type.__name__}: {exc_value}"
        self.log_error(header + "\n" + error_msg)

    # =====================================================
    # 改进的日志函数
    # =====================================================
    def log_info(self, msg):
        """信息日志 - 蓝色"""
        timestamp = time.strftime("%H:%M:%S")
        html = f"<span style='color:#2196F3;'><b>[{timestamp}]</b> ℹ️ {msg}</span>"
        self.txt_log.appendHtml(html)
        self._scroll_to_bottom()
    
    def log_success(self, msg):
        """成功日志 - 绿色"""
        timestamp = time.strftime("%H:%M:%S")
        html = f"<span style='color:#4CAF50;'><b>[{timestamp}]</b> ✅ {msg}</span>"
        self.txt_log.appendHtml(html)   
        self._scroll_to_bottom()
    
    def log_warning(self, msg):
        """警告日志 - 橙色"""
        timestamp = time.strftime("%H:%M:%S")
        html = f"<span style='color:#FF9800;'><b>[{timestamp}]</b> ⚠️ {msg}</span>"
        self.txt_log.appendHtml(html)
        self._scroll_to_bottom()
    
    def log_error(self, msg):
        """错误日志 - 红色"""
        timestamp = time.strftime("%H:%M:%S")
        html = f"<span style='color:#F44336;'><b>[{timestamp}]</b> ❌ {msg}</span>"
        self.txt_log.appendHtml(html)
        self._scroll_to_bottom()

    def _scroll_to_bottom(self):
        """自动滚动到底部"""
        scrollbar = self.txt_log.verticalScrollBar()
        scrollbar.setValue(scrollbar.maximum())

    def on_mouse_moved(self, x, y, val):
        if x >= 0 and y >= 0:
            self.last_mouse_x = x
            self.last_mouse_y = y
            self.update_pixel_display(val)

    def update_pixel_display(self, val):
        if val is None: return 
        
        self.line_mouse_val.setText(f"{val}")
        is_saturated = val >= self.saturation_value
        if is_saturated != self._mouse_is_saturated:
            self._mouse_is_saturated = is_saturated
            if is_saturated:
                self.line_mouse_val.setStyleSheet("color: red; font-weight: bold; background: #ffeeee;")
            else:
                self.line_mouse_val.setStyleSheet("color: blue; font-weight: bold; background: #f0f0f0;")

    # --- 异步加载设备 ---
    def start_init_camera(self):
        """步骤1: 仅仅负责启动线程"""
        if self.camera is not None:
            self.log_warning("相机已连接；如需换相机或重连，请先点“断开”")
            return
        if (getattr(self, "loader_thread_cam", None) is not None
                and self.loader_thread_cam.isRunning()):
            self.log_warning("相机正在连接中，请稍候")
            return
        cam_name = self.combo_camera.currentText()
        self.log_info(
            f"正在连接相机: {cam_name}（USB3 相机打开需要数秒，请稍候）..."
        )
        self.btn_open_cam.setEnabled(False) # 禁用按钮防止重复点击
        self.btn_open_cam.setText("连接中… 0s")
        self.btn_disconnect_cam.setEnabled(False)
        self.combo_camera.setEnabled(False)
        self._cam_connect_started = time.monotonic()
        self._cam_connect_warned = False
        self._cam_connect_timer.start()
        
        # 创建并启动线程
        self.loader_thread_cam = DeviceLoader('camera', cam_name)
        # 【关键】将线程结束的信号，连接到下面的回调函数
        self.loader_thread_cam.finished_signal.connect(self.on_camera_loaded)
        self.loader_thread_cam.start()

    def _update_camera_connect_status(self):
        """连接过程中每秒刷新按钮，避免看起来像没有响应。"""
        elapsed = max(1, int(time.monotonic() - self._cam_connect_started))
        self.btn_open_cam.setText(f"连接中… {elapsed}s")
        if elapsed >= 60 and not getattr(self, "_cam_connect_warned", False):
            self._cam_connect_warned = True
            self.log_warning(
                "相机打开超过 60 秒仍无响应：相机可能已死机，"
                "请给相机断电重启后再点“打开”"
            )

    def _discard_camera(self):
        """启动失败时释放相机并复位按钮，用户可直接再次点“打开”。"""
        camera, self.camera = self.camera, None
        if camera is not None:
            try:
                camera.close()
            except Exception:
                pass
        self.btn_open_cam.setEnabled(True)
        self.btn_open_cam.setText("打开")
        self.btn_open_cam.setStyleSheet("")
        self.btn_disconnect_cam.setEnabled(False)
        self.combo_camera.setEnabled(True)

    @staticmethod
    def _close_device(obj):
        """尽力关闭设备：兼容 close()/disconnect()/close_system()。"""
        for name in ("close", "disconnect", "close_system"):
            fn = getattr(obj, name, None)
            if not callable(fn):
                continue
            try:
                fn()
                return True
            except Exception as exc:
                print(f"关闭设备 {type(obj).__name__}.{name} 出错: {exc}")
        return False

    def disconnect_camera(self):
        """断开相机，之后可重新选择相机型号或断电重连（无需重启程序）。"""
        worker = getattr(self, "worker", None)
        if self.scan_in_progress or (worker is not None and worker.isRunning()):
            self.log_warning("扫描进行中，不能断开相机")
            return
        if (getattr(self, "loader_thread_cam", None) is not None
                and self.loader_thread_cam.isRunning()):
            self.log_warning("相机正在连接中，请稍候再断开")
            return
        if self.camera is None:
            self.log_info("相机未连接")
            return

        self.log_info("正在断开相机...")
        self._cam_connect_timer.stop()
        stopped = True
        try:
            stopped = self._stop_live_preview(wait_ms=5000)
        except Exception as exc:
            self.log_warning(f"停止实时取帧异常: {exc}")

        camera, self.camera = self.camera, None
        if stopped:
            try:
                camera.close()
            except Exception as exc:
                # 相机断电时 SDK 关闭可能报错；程序侧状态已释放，允许重新打开
                self.log_warning(f"关闭相机返回异常（已释放程序侧连接）: {exc}")
        else:
            # 取帧线程还卡在死掉的相机调用里：不要并发 close，直接丢弃句柄
            self.log_warning(
                "实时取帧线程未能在 5 s 内退出；已释放程序侧连接，"
                "相机句柄留给系统回收，可直接重新点“打开”"
            )

        self.is_live = False
        self.btn_live.setText("👁 启动")
        self.btn_live.setStyleSheet(
            "background:#27ae60;color:white;font-weight:bold;min-height:40px;"
        )
        self.btn_open_cam.setEnabled(True)
        self.btn_open_cam.setText("打开")
        self.btn_open_cam.setStyleSheet("")
        self.btn_disconnect_cam.setEnabled(False)
        self.combo_camera.setEnabled(True)
        self._effective_crop = None
        self._hw_roi_info = None
        self._update_roi_status_label()
        self._refresh_shutter_combo()
        self._refresh_readout_rate_combo()
        # 断电/换相机后旧暗场不再有效，尺寸也可能不同
        self.dark_frame = None
        self.cmi_dark = None
        self.bit_depth = 16
        self.line_cam_max.setText("-")
        self.line_global_max.setText("0")
        self.line_mouse_val.setText("0")
        self.log_success("相机已断开；可重新选择相机型号并点“打开”")

    def on_camera_loaded(self, success, result):
        """步骤2: 线程跑完后自动运行这里，处理结果"""
        self._cam_connect_timer.stop()
        self.btn_open_cam.setEnabled(True) # 恢复按钮
        self.combo_camera.setEnabled(True)
        
        if success:
            self.camera = result
            self.btn_disconnect_cam.setEnabled(True)
            # 已连接时锁定型号选择，换相机先点“断开”
            self.combo_camera.setEnabled(False)
            # 1. 应用曝光并启动采集；刚上电的相机可能还没就绪
            try:
                self._apply_exposure_time()
                self.camera.start_acquisition()
            except Exception as exc:
                self.log_error(f"相机启动采集失败: {exc}")
                self._discard_camera()
                QMessageBox.warning(
                    self,
                    "相机尚未就绪",
                    f"{exc}\n\n请等待几秒后重新点“打开”。",
                )
                return
            self.btn_open_cam.setText("已就绪")
            self.btn_open_cam.setStyleSheet("background-color: #4CAF50; color: white;")
            self.log_info(
                "提示：实时预览/采集期间不要直接给相机断电；"
                "需要断电请先点“断开相机”，再关闭电源。"
            )
            
            # --- 相机参数初始化逻辑 ---
            # 2. 获取位深
            try:
                if hasattr(self.camera, 'get_bit_depth'):
                    self.bit_depth = int(self.camera.get_bit_depth())
                elif hasattr(self.camera, 'bit_depth'):
                    self.bit_depth = int(self.camera.bit_depth)
                elif hasattr(self.camera, 'BitDepth'):
                    self.bit_depth = int(self.camera.BitDepth)
            except Exception as e:
                self.log_warning(f"获取位深失败，使用默认值 16: {e}")

            # 3. 计算饱和值
            self.saturation_value = (1 << self.bit_depth) - 1
            self.line_cam_max.setText(f"{self.saturation_value} ({self.bit_depth}-bit)")
            model = getattr(self.camera, "camera_model", "") or ""
            model_text = f"型号: {model} | " if model else ""
            self.log_success(
                f"相机就绪 | {model_text}位深: {self.bit_depth} | 饱和阈值: {self.saturation_value}"
            )
            # 应用硬件 ROI（PCO 支持；其他相机忽略）
            self._apply_hardware_roi(quiet=True)
            # 相机的像元尺寸：按型号查 pixel_sizes.json；未知型号弹窗问一次并记住
            pixel_um = getattr(self.camera, "pixel_size_um", None)
            if not pixel_um:
                pixel_um = self._prompt_pixel_size()
            if pixel_um:
                self.spin_fly_pixel.setValue(float(pixel_um))
                self.log_info(
                    f"像元大小: {float(pixel_um):g} µm（"
                    f"{getattr(self.camera, 'pixel_size_source', '') or '相机'}）"
                )
            # 不能直接设定帧周期的机型（如 pco.panda）把该框锁定为只读
            can_set_period = bool(
                getattr(self.camera, "can_set_frame_period", True)
                and hasattr(self.camera, "set_frame_period")
            )
            self.spin_fly_period.setReadOnly(not can_set_period)
            self.spin_fly_period.setButtonSymbols(
                QAbstractSpinBox.ButtonSymbols.UpDownArrows
                if can_set_period
                else QAbstractSpinBox.ButtonSymbols.NoButtons
            )
            if can_set_period:
                if getattr(self.camera, "software_frame_period", False):
                    self.spin_fly_period.setToolTip(
                        "PCO 软件限帧：可设任意周期，到节拍才返回一帧，"
                        "多余帧丢弃；不能快于相机自然周期（曝光+读出），"
                        "单帧时刻会受相机帧率影响有 ±1 帧抖动"
                    )
                else:
                    self.spin_fly_period.setToolTip(
                        "相机帧周期（= 1/帧率）。修改后会下发相机，帧距 = 速度 × 帧周期"
                    )
            else:
                self.spin_fly_period.setToolTip(
                    "该相机不支持直接设置帧周期：帧周期 = 曝光 + 读出时间，"
                    "请通过曝光时间/硬件 ROI 调整"
                )
            # 帧周期已知，刷新飞扫预计张数；同时把相机的实际帧周期同步到飞扫页
            try:
                period = float(self.camera.get_frame_period())
                self._set_fly_spin(self.spin_fly_period, period * 1000.0)
            except Exception as exc:
                self.log_warning(f"读取帧周期失败: {exc}")
            self._update_fly_calc()
            self._update_fly_plan()
            self._refresh_fly_period_min()
            # Andor：刷新快门/读出速率选项，并把当前读出设置写进日志
            self._refresh_shutter_combo()
            self._refresh_readout_rate_combo()
            self._log_readout_info()
            # 相机自述信息：PCO 型号/接口/曝光范围，Andor 型号/固件/读出档
            if hasattr(self.camera, "info"):
                try:
                    info = self.camera.info()
                    label = f"{self.combo_camera.currentText()} 相机"
                    self.log_info(
                        f"{label}: " + "，".join(f"{k}={v}" for k, v in info.items())
                    )
                except Exception:
                    pass

        else:
            self._refresh_shutter_combo()
            self._refresh_readout_rate_combo()
            self.spin_fly_period.setReadOnly(False)
            self.spin_fly_period.setButtonSymbols(
                QAbstractSpinBox.ButtonSymbols.UpDownArrows
            )
            self.btn_open_cam.setText("打开")
            self.btn_open_cam.setStyleSheet("")
            self.log_error(f"相机初始化失败: {result}")
            # 弹窗提示，避免只写日志时用户以为程序没有响应。
            QMessageBox.warning(
                self, "相机连接失败", f"{result}\n\n详细原因见下方系统日志。"
            )

    def _prompt_pixel_size(self) -> float | None:
        """型号不在像元表里时，让用户手填一次并写回 pixel_sizes.json。

        返回生效的像元（µm）；用户取消返回 None（飞扫仍按界面当前值计算）。
        """
        camera = self.camera
        if camera is None:
            return None
        key = (
            getattr(camera, "pixel_size_key", "")
            or getattr(camera, "camera_model", "")
            or "未知型号"
        )
        default = float(self.spin_fly_pixel.value() or 6.5)
        value, ok = QInputDialog.getDouble(
            self,
            "相机像元大小",
            f"像元表里没有型号“{key}”的像元大小。\n\n"
            "请填写该相机的像元边长（µm），填一次后会写入\n"
            f"pixel_sizes.json，下次自动匹配：",
            default,
            0.01,
            1000.0,
            3,
        )
        if not ok:
            self.log_warning(
                f"未填写型号“{key}”的像元大小；飞扫的模糊/帧距按 "
                f"{self.spin_fly_pixel.value():g} µm 计算，请自行确认"
            )
            return None
        try:
            camera.set_pixel_size_um(float(value))
        except Exception as exc:  # noqa: BLE001
            self.log_warning(f"像元大小已用 {value:g} µm，但写回像元表失败：{exc}")
        else:
            self.log_success(
                f"相机像元已设为 {value:g} µm（型号“{key}”），已写入像元表，下次自动匹配"
            )
        return float(value)

    @staticmethod
    def _ceil_to_step(value, step):
        """向上取整到 step 的整数倍。"""
        step = max(1, int(step))
        return -(-int(value) // step) * step

    def _crop_params(self):
        """当前生效的裁剪参数 (W, H, off_x, off_y)，相对当前相机帧中心。

        硬件 ROI 开启时是“硬件画布内的软件残余偏移”；关闭时就是全幅软件裁剪。
        """
        effective = getattr(self, "_effective_crop", None)
        if effective is not None:
            return effective
        try:
            return (
                int(float(self.roi_w.text())),
                int(float(self.roi_h.text())),
                int(float(self.off_x.text())),
                int(float(self.off_y.text())),
            )
        except (TypeError, ValueError):
            return 1024, 1024, 0, 0

    def _refresh_roi_timing(self):
        """ROI 改变后同步帧周期/飞扫计算。"""
        period = None
        try:
            period = float(self.camera.get_frame_period())
            self._set_fly_spin(self.spin_fly_period, period * 1000.0)
        except Exception:
            period = None
        self._update_fly_calc()
        self._update_fly_plan()
        self._refresh_fly_period_min()
        return period

    def _update_roi_status_label(self):
        """在 ROI 区显示“硬件画布 + 软件残余”的实际生效方式。"""
        label = getattr(self, "lbl_roi_actual", None)
        if label is None:
            return
        if self.camera is None:
            label.setText("当前：-")
            return
        info = getattr(self, "_hw_roi_info", None)
        if not info:
            req_w, req_h, off_x, off_y = self._crop_params()
            label.setText(
                f"当前：全幅读出 + 软件裁剪 {req_w}×{req_h} @ ({off_x:+d},{off_y:+d})"
            )
            return
        text = (
            f"当前：硬件 {info['width']}×{info['height']} @ ({info['x0']},{info['y0']})"
            f" + 软件残余 ({info['sw_off_x']:+d},{info['sw_off_y']:+d})"
            f" → 输出 {info['req_w']}×{info['req_h']}"
        )
        if info.get("pos_clamped"):
            text += "（窗口超出传感器，已夹紧）"
        elif info.get("clamped"):
            text += "（贴边已夹紧）"
        label.setText(text)

    def _apply_hardware_roi(self, quiet=False):
        """软硬结合 ROI：硬件按步长裁剪，零头/残余由软件补齐（1 px 精度）。

        - 目标窗口由界面 Size/Offset 决定（相对全幅中心，1 px 精度）；
        - 硬件下发一个“略大于目标窗口、按相机步长对齐”的画布；
        - 偏移中不足一个步长的部分、以及宽高不是步长整数倍的零头，
          由 crop_image()/扫描线程在画布内做软件裁剪。

        PCO panda 4.2 的步长为 X=32 px、Y=8 px，直接下发会让零点只能按
        32/8 px 跳动；软硬结合后界面里的 Offset 可以精确到 1 px。
        """
        camera = self.camera
        if camera is None or not hasattr(camera, "set_roi"):
            return
        if self.scan_in_progress:
            return
        enabled = bool(
            getattr(self, "chk_hw_roi", None) and self.chk_hw_roi.isChecked()
        )
        try:
            req_w = int(float(self.roi_w.text()))
            req_h = int(float(self.roi_h.text()))
            off_x = int(float(self.off_x.text()))
            off_y = int(float(self.off_y.text()))
        except (TypeError, ValueError):
            if not quiet:
                self.log_warning("ROI 的宽/高/偏移必须是整数")
            return

        info = camera.info() if hasattr(camera, "info") else {}
        full_w = int(info.get("width") or 0)
        full_h = int(info.get("height") or 0)

        if not enabled:
            if full_w > 0 and full_h > 0:
                try:
                    with self.camera_lock:
                        camera.set_roi(full_w, full_h, 0, 0)
                except Exception as exc:
                    if not quiet:
                        self.log_error(f"恢复全幅读出失败: {exc}")
                    return
            self._effective_crop = None
            self._hw_roi_info = None
            self._update_roi_status_label()
            period = self._refresh_roi_timing()
            if not quiet:
                text = "已切到全幅读出，ROI 仅软件裁剪"
                if period:
                    text += f"，帧周期 {period * 1000:.1f} ms"
                self.log_info(text)
            return

        if req_w <= 0 or req_h <= 0 or full_w <= 0 or full_h <= 0:
            return
        req_w = min(req_w, full_w)
        req_h = min(req_h, full_h)

        step_x = step_y = 1
        if hasattr(camera, "get_roi_steps"):
            try:
                step_x, step_y = camera.get_roi_steps()
            except Exception:
                pass
        step_x = max(1, int(step_x))
        step_y = max(1, int(step_y))

        # 目标窗口在全幅中的绝对左上角（与 crop_image 的中心算法一致）
        want_left = full_w // 2 + off_x - req_w // 2
        want_top = full_h // 2 + off_y - req_h // 2
        left = max(0, min(want_left, full_w - req_w))
        top = max(0, min(want_top, full_h - req_h))
        pos_clamped = (left != want_left) or (top != want_top)

        # 硬件画布：只需覆盖“目标窗口 + 左侧凑整残余”，尽量少读出像素。
        # PCO 会把硬件起点向下取整到步长，残余正好由软件裁剪补回。
        residual_x = left % step_x
        residual_y = top % step_y
        hw_w = self._ceil_to_step(min(full_w, req_w + residual_x), step_x)
        hw_h = self._ceil_to_step(min(full_h, req_h + residual_y), step_y)
        hw_w = max(req_w, min(hw_w, full_w))
        hw_h = max(req_h, min(hw_h, full_h))

        # 下发的偏移换算成相对中心；PCO 会再按步长向下对齐，剩余量由软件补
        hw_off_x = left - (full_w - hw_w) // 2
        hw_off_y = top - (full_h - hw_h) // 2
        try:
            with self.camera_lock:
                roi = camera.set_roi(hw_w, hw_h, hw_off_x, hw_off_y)
        except Exception as exc:
            if not quiet:
                self.log_error(f"设置硬件 ROI 失败: {exc}")
            return

        actual_w = int(roi["width"])
        actual_h = int(roi["height"])
        x0 = int(roi["x0"])
        y0 = int(roi["y0"])
        # 软件残余偏移（相对硬件画布中心），并夹紧保证裁剪窗在画布内
        sw_off_x = (left + req_w // 2) - (x0 + actual_w // 2)
        sw_off_y = (top + req_h // 2) - (y0 + actual_h // 2)
        min_off_x = req_w // 2 - actual_w // 2
        max_off_x = actual_w - req_w + req_w // 2 - actual_w // 2
        min_off_y = req_h // 2 - actual_h // 2
        max_off_y = actual_h - req_h + req_h // 2 - actual_h // 2
        clamped = False
        if sw_off_x < min_off_x:
            sw_off_x, clamped = min_off_x, True
        elif sw_off_x > max_off_x:
            sw_off_x, clamped = max_off_x, True
        if sw_off_y < min_off_y:
            sw_off_y, clamped = min_off_y, True
        elif sw_off_y > max_off_y:
            sw_off_y, clamped = max_off_y, True

        self._effective_crop = (req_w, req_h, sw_off_x, sw_off_y)
        self._hw_roi_info = {
            "width": actual_w,
            "height": actual_h,
            "x0": x0,
            "y0": y0,
            "req_w": req_w,
            "req_h": req_h,
            "off_x": off_x,
            "off_y": off_y,
            "sw_off_x": sw_off_x,
            "sw_off_y": sw_off_y,
            "clamped": clamped,
            "pos_clamped": pos_clamped,
            "step_x": step_x,
            "step_y": step_y,
        }
        self._update_roi_status_label()
        period = self._refresh_roi_timing()
        if not quiet:
            text = (
                f"软硬结合 ROI：硬件 {actual_w}×{actual_h} @ ({x0},{y0})"
                f"（步长 {step_x}/{step_y}）"
                f" + 软件残余 ({sw_off_x:+d},{sw_off_y:+d})"
                f" → 输出 {req_w}×{req_h}"
            )
            if clamped:
                text += "；目标窗口贴边，软件偏移已夹紧"
            if pos_clamped:
                text += "；窗口超出传感器，已夹紧到边缘"
            if period:
                text += f"，帧周期 {period * 1000:.1f} ms"
            self.log_success(text)

    def _refresh_shutter_combo(self):
        """按当前相机的快门模式能力刷新下拉框。"""
        combo = getattr(self, "combo_shutter", None)
        if combo is None:
            return
        self._shutter_updating = True
        try:
            modes = []
            current = ""
            if self.camera is not None and hasattr(self.camera, "shutter_modes"):
                try:
                    modes = [
                        m for m in self.camera.shutter_modes()
                        if m in ("Global", "Rolling")
                    ]
                except Exception:
                    modes = []
                try:
                    current = self.camera.shutter_mode()
                except Exception:
                    current = ""
            combo.clear()
            label = getattr(self, "lbl_readout", None)
            if not modes:
                combo.addItem("全局 (Global)")
                combo.setEnabled(False)
                if label is not None:
                    label.setText("快门模式: 相机未连接或该相机不支持切换")
                return
            labels = {"Global": "全局 (Global)", "Rolling": "卷帘 (Rolling)"}
            for mode in ("Global", "Rolling"):
                if mode in modes:
                    combo.addItem(labels[mode], mode)
            combo.setEnabled(self.camera is not None)
            index = combo.findData(current)
            if index >= 0:
                combo.setCurrentIndex(index)
        finally:
            self._shutter_updating = False

    def _log_readout_info(self):
        """把 Andor 当前的快门/位深/读出速率写进日志和界面。"""
        if self.camera is None or not hasattr(self.camera, "readout_info"):
            return
        try:
            info = self.camera.readout_info()
        except Exception:
            return
        if not info:
            return
        text = "，".join(f"{key}={value}" for key, value in info.items())
        self.log_info(f"Andor 读出设置: {text}")
        label = getattr(self, "lbl_readout", None)
        if label is not None:
            label.setText(text)

    def _refresh_readout_rate_combo(self):
        """按 Andor 当前能力刷新读出模式下拉框（560 最快 / 200 低噪声）。"""
        combo = getattr(self, "combo_readout_rate", None)
        if combo is None:
            return
        self._readout_updating = True
        try:
            rates: list[str] = []
            current = ""
            if self.camera is not None:
                # 560 MHz 由 PixelReadoutRateMapper 暴露，不在 PixelReadoutRate 枚举里
                if hasattr(self.camera, "readout_modes"):
                    try:
                        rates = list(self.camera.readout_modes())
                    except Exception:
                        rates = []
                    try:
                        current = self.camera.get_readout_mode()
                    except Exception:
                        current = ""
                if not rates and hasattr(self.camera, "readout_rates"):
                    try:
                        rates = list(self.camera.readout_rates())
                    except Exception:
                        rates = []
                    try:
                        current = self.camera.get_readout_rate()
                    except Exception:
                        current = ""
            combo.clear()
            if not rates:
                combo.addItem("默认")
                combo.setEnabled(False)
                return

            def _mhz(text: str) -> int:
                digits = "".join(ch for ch in text if ch.isdigit())
                return int(digits) if digits else 0

            for rate in sorted(rates, key=_mhz, reverse=True):
                combo.addItem(rate, rate)
            combo.setEnabled(self.camera is not None and not self.scan_in_progress)
            index = combo.findData(current)
            if index >= 0:
                combo.setCurrentIndex(index)
        finally:
            self._readout_updating = False

    def _apply_camera_bit_depth(self):
        """把相机当前位深同步到界面与饱和度显示。"""
        try:
            self.bit_depth = int(self.camera.get_bit_depth())
        except Exception:
            return
        self.saturation_value = (1 << self.bit_depth) - 1
        self.line_cam_max.setText(
            f"{self.saturation_value} ({self.bit_depth}-bit)"
        )

    def _on_readout_rate_changed(self, index):
        if getattr(self, "_readout_updating", False):
            return
        if self.camera is None or not (
            hasattr(self.camera, "set_readout_mode")
            or hasattr(self.camera, "set_readout_rate")
        ):
            return
        if self.scan_in_progress:
            self.log_warning("采集/扫描进行中不能切换读出模式")
            self._refresh_readout_rate_combo()
            return
        combo = self.combo_readout_rate
        rate = combo.itemData(index) or combo.currentText()
        if not rate or rate == "默认":
            return
        try:
            with self.camera_lock:
                if hasattr(self.camera, "set_readout_mode"):
                    actual = self.camera.set_readout_mode(rate)
                    actual_rate = self.camera.get_readout_rate()
                else:
                    actual = self.camera.set_readout_rate(rate)
                    actual_rate = actual
            self._apply_camera_bit_depth()
            self.log_success(
                f"Andor 读出模式已切换为 {actual}（PixelReadoutRate={actual_rate}）"
                f" | 位深 {self.bit_depth}"
            )
            self._log_readout_info()
            self._refresh_readout_rate_combo()
            self._refresh_center_overlay()
        except Exception as exc:
            self.log_error(f"切换读出模式失败: {exc}")
            self._refresh_readout_rate_combo()

    def _on_shutter_mode_changed(self, index):
        if getattr(self, "_shutter_updating", False):
            return
        if self.camera is None or not hasattr(self.camera, "set_shutter_mode"):
            return
        if self.scan_in_progress:
            self.log_warning("采集/扫描进行中不能切换快门模式")
            self._refresh_shutter_combo()
            return
        combo = self.combo_shutter
        mode = combo.itemData(index) or ("Rolling" if index == 1 else "Global")
        try:
            with self.camera_lock:
                actual = self.camera.set_shutter_mode(mode)
            try:
                self.bit_depth = int(self.camera.get_bit_depth())
            except Exception:
                pass
            self.saturation_value = (1 << self.bit_depth) - 1
            self.line_cam_max.setText(
                f"{self.saturation_value} ({self.bit_depth}-bit)"
            )
            self.log_success(
                f"Andor 快门模式已切换为 {actual} | 位深 {self.bit_depth}"
            )
            self._refresh_shutter_combo()
            self._refresh_readout_rate_combo()
            self._log_readout_info()
            self._refresh_center_overlay()
        except Exception as exc:
            self.log_error(f"切换快门模式失败: {exc}")
            self._refresh_shutter_combo()

    def _stage_axis_groups(self):
        """读取界面选择的两个 XPS 轴组；不合法时提示并返回 None。"""
        x_name = self.combo_axis_x.currentText().strip()
        y_name = self.combo_axis_y.currentText().strip()
        if not x_name or not y_name:
            QMessageBox.warning(self, "轴组选择", "请先选择 X/Y 两个轴组。")
            return None
        if x_name == y_name:
            if x_name == "GroupTraj":
                # 同一个 MultipleAxes 组内包含 X/Y 两个 positioner
                return ["GroupTraj"]
            QMessageBox.warning(
                self,
                "轴组选择",
                f"X 轴和 Y 轴不能是同一个轴组（当前都是 {x_name}），请重新选择。",
            )
            return None
        return [x_name, y_name]

    # ---------------- 激光器 YSL SC-5-FC ----------------
    def refresh_laser_ports(self):
        try:
            ports = LaserController.ports()
        except Exception as exc:
            ports = []
            self.log_warning(f"枚举串口失败: {exc}")
        self.combo_laser_port.clear()
        self.combo_laser_port.addItems(ports)
        if not ports:
            self.lbl_laser_status.setText("未发现串口（请先安装 USB-Serial 驱动）")

    def _laser_status_text(self):
        if self.laser is None:
            return "未连接"
        power = getattr(self.laser, "power", None)
        valid = bool(getattr(self.laser, "power_query_valid", False))
        requested = getattr(self.laser, "power_requested", None)
        if valid and power is not None:
            if requested is not None and power != requested:
                power_text = f"{power}%（请求 {requested}%，回读不一致）"
            else:
                power_text = f"{power}%"
        elif requested is None:
            power_text = "未确认"
        else:
            power_text = f"未确认（请求 {requested}%"
            if power is not None:
                power_text += f"，上次有效回读 {power}%"
            power_text += "）"
        return (
            f"{self.laser.info or 'SC-5'} | 状态: {self.laser.state} | "
            f"功率: {power_text} | 故障码: {self.laser.error}"
        )

    def connect_laser(self):
        if self.laser is not None:
            return
        port = self.combo_laser_port.currentText().strip()
        if not port:
            QMessageBox.warning(self, "激光器", "没有可用串口；请安装驱动并插好 USB。")
            return
        try:
            self.laser = LaserController()
            self.laser.connect(port)
            self.lbl_laser_status.setText(self._laser_status_text())
            self.btn_laser_connect.setEnabled(False)
            self.btn_laser_disconnect.setEnabled(True)
            self.log_success(f"激光器已连接: {port}")
        except Exception as exc:
            self.laser = None
            self.log_error(f"激光器连接失败: {exc}")
            QMessageBox.critical(self, "激光器连接失败", str(exc))

    def disconnect_laser(self):
        if self.laser is not None:
            try:
                self.laser.close()
            except Exception:
                pass
        self.laser = None
        self.btn_laser_connect.setEnabled(True)
        self.btn_laser_disconnect.setEnabled(False)
        self.lbl_laser_status.setText("未连接")

    def set_laser_power(self):
        if self.laser is None:
            self.log_warning("激光器未连接")
            return
        try:
            pct = self.laser.set_power(self.spin_laser_power.value())
            self.lbl_laser_status.setText(self._laser_status_text())
            if getattr(self.laser, "power_query_valid", False):
                readback = self.laser.power
                if readback == pct:
                    self.log_info(f"激光器功率回读 {readback}%（请求 {pct}%）")
                else:
                    self.log_warning(
                        f"激光器功率请求 {pct}%，回读为 {readback}%，不一致"
                    )
            else:
                self.log_warning(
                    f"激光器功率请求 {pct}% 已下发，但未取得有效设备回读"
                )
        except Exception as exc:
            self.log_error(f"设置激光功率失败: {exc}")

    def laser_on(self):
        if self.laser is None:
            self.log_warning("激光器未连接")
            return
        ans = QMessageBox.question(
            self, "开光确认",
            "确认 Interlock 已拧紧、输出端固定、光路无镜面反射？\n是否开光？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ans != QMessageBox.StandardButton.Yes:
            return
        try:
            ok = self.laser.laser_on()
            self.lbl_laser_status.setText(self._laser_status_text())
            self.log_success("激光器已开光" if ok else "开光命令已发，状态未确认")
        except Exception as exc:
            self.log_error(f"开光失败: {exc}")

    def laser_off(self):
        """Attempt off and record off-confirmed and zero-confirmed separately.

        set_power(0) and laser_off() are independent safety steps: a failure
        or timeout in power zeroing must not skip the off command.  The
        returned dict (and ``last_laser_off_result``) has separate
        ``off_confirmed`` and ``zero_confirmed`` fields; callers must not treat
        a single boolean as satisfying both.  ``zero_confirmed`` requires a
        current valid device readback of 0%.
        """
        result = {
            "off_confirmed": False,
            "zero_confirmed": False,
            "power_error": None,
            "off_error": None,
            "timestamp": time.time(),
        }
        if self.laser is None:
            self.last_laser_off_result = result
            return result
        power_error = None
        off_error = None
        zero_confirmed = False
        off_confirmed = False
        try:
            # 先降到 0%，但失败不能阻止后面的关光命令。
            self.laser.set_power(0)
        except Exception as exc:  # noqa: BLE001
            power_error = str(exc)
            self.log_error(f"激光功率归零失败: {exc}；继续尝试关光")
        else:
            # Only a valid readback from THIS zeroing command counts.
            zero_confirmed = bool(
                getattr(self.laser, "power_query_valid", False)
                and getattr(self.laser, "power", None) == 0
                and getattr(self.laser, "power_requested", 0) == 0
            )
        try:
            off_confirmed = bool(self.laser.laser_off())
        except Exception as exc:  # noqa: BLE001
            off_error = str(exc)
            self.log_error(f"关光命令失败: {exc}")
        result.update({
            "off_confirmed": off_confirmed,
            "zero_confirmed": zero_confirmed,
            "power_error": power_error,
            "off_error": off_error,
        })
        self.last_laser_off_result = result
        try:
            self.lbl_laser_status.setText(self._laser_status_text())
        except Exception:
            pass
        if off_confirmed and zero_confirmed:
            self.log_success("激光器已关光，功率回读 0%")
        elif off_confirmed:
            self.log_warning("已确认关光，功率归零未确认")
        elif zero_confirmed:
            detail = off_error or "无确认反馈"
            self.log_error(f"功率回读 0%，但关光状态未确认（{detail}）")
        else:
            detail = off_error or power_error or "无确认反馈"
            self.log_error(f"关光状态未确认（{detail}），功率归零也未确认")
        return result

    def query_laser_error(self):
        if self.laser is None:
            return
        try:
            err = self.laser.get_error()
            self.lbl_laser_status.setText(self._laser_status_text())
            self.log_info(f"激光器故障码: {err}")
        except Exception as exc:
            self.log_error(f"查询激光器故障失败: {exc}")

    # ---------------- 大恒 GCI-73M 快门 ----------------
    def refresh_shutter_ports(self):
        try:
            ports = ShutterController.ports()
        except Exception as exc:
            ports = []
            self.log_warning(f"枚举快门串口失败: {exc}")
        current = self.combo_shutter_port.currentText()
        self.combo_shutter_port.clear()
        self.combo_shutter_port.addItems(ports)
        if current in ports:
            self.combo_shutter_port.setCurrentText(current)
        if not ports:
            self.lbl_shutter_status.setText("未发现串口")

    def _check_io_presence(self):
        """USB-RS232 适配器被拔出时自动断开，避免假“已连接”。"""
        try:
            ports = set(LaserController.ports())
        except Exception:
            return
        if self.laser is not None and self.laser.port:
            if self.laser.port not in ports:
                self.disconnect_laser()
                self.lbl_laser_status.setText("激光器串口已拔出")
                self.log_warning("激光器串口已拔出，已自动断开")
        if self.shutter is not None and self.shutter.port:
            if self.shutter.port not in ports:
                self.disconnect_shutter()
                self.lbl_shutter_status.setText("快门串口已拔出")
                self.log_warning("快门串口已拔出，已自动断开")

    def _shutter_status_text(self):
        if self.shutter is None:
            return "未连接"
        return (
            f"{self.shutter.port} 串口已打开（单向发送，无设备回读） | "
            f"最近命令: {self.shutter.state_text()}"
        )

    def connect_shutter(self):
        if self.shutter is not None:
            return
        port = self.combo_shutter_port.currentText().strip()
        if not port:
            QMessageBox.warning(self, "快门", "没有可用串口。")
            return
        try:
            self.shutter = ShutterController()
            self.shutter.connect(port)
            self.lbl_shutter_status.setText(self._shutter_status_text())
            self.btn_shutter_connect.setEnabled(False)
            self.btn_shutter_disconnect.setEnabled(True)
            self.log_success(f"快门已连接: {port}（已执行全关）")
        except Exception as exc:
            self.shutter = None
            self.log_error(f"快门连接失败: {exc}")
            QMessageBox.critical(self, "快门连接失败", str(exc))

    def disconnect_shutter(self):
        if self.shutter is not None:
            try:
                self.shutter.close()
            except Exception:
                pass
        self.shutter = None
        self.btn_shutter_connect.setEnabled(True)
        self.btn_shutter_disconnect.setEnabled(False)
        self.lbl_shutter_status.setText("未连接")

    def shutter_close_all(self):
        if self.shutter is None:
            self.log_warning("快门未连接")
            return
        try:
            self.shutter.close_all()
            self.lbl_shutter_status.setText(self._shutter_status_text())
            self.log_success("快门已全关")
        except Exception as exc:
            self.log_error(f"快门全关失败: {exc}")

    def shutter_open(self, channel: int):
        if self.shutter is None:
            self.log_warning("快门未连接")
            return
        name = "全开" if channel == 0 else f"快门 {channel}"
        ans = QMessageBox.question(
            self, "开快门确认",
            f"确认激光已关闭或光路已做好防护？\n是否执行“{name}”？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ans != QMessageBox.StandardButton.Yes:
            return
        try:
            if channel == 0:
                self.shutter.open_all()
            else:
                self.shutter.open_channel(channel)
            self.lbl_shutter_status.setText(self._shutter_status_text())
            self.log_success(f"快门执行: {name}")
        except Exception as exc:
            self.log_error(f"快门操作失败: {exc}")

    def start_init_motion(self):
        if self.motion is not None:
            self.log_warning("位移台已连接；如需换轴组或换台子，请先点“断开”")
            return
        if (getattr(self, "loader_thread_stage", None) is not None
                and self.loader_thread_stage.isRunning()):
            self.log_warning("位移台正在连接中，请稍候")
            return
        stage_name = self.combo_stage.currentText()
        groups = None
        if stage_name == "NewPort":
            groups = self._stage_axis_groups()
            if groups is None:
                return
            if len(groups) == 1:
                self.log_info(f"轴组映射: {groups[0]}（组内 X/Y 双轴）")
            else:
                self.log_info(f"轴组映射: X={groups[0]}, Y={groups[1]}")
            self.combo_axis_x.setEnabled(False)
            self.combo_axis_y.setEnabled(False)
        self.log_info(f"正在连接位移台: {stage_name}...")
        self.btn_connect_stage.setEnabled(False)
        self.btn_disconnect_stage.setEnabled(False)
        self.combo_stage.setEnabled(False)
        self.lbl_stage_status.setText("连接中...")
        self.loader_thread_stage = DeviceLoader(
            'stage', stage_name, stage_groups=groups
        )
        self.loader_thread_stage.finished_signal.connect(self.on_motion_loaded)
        self.loader_thread_stage.start()

    def on_motion_loaded(self, success, result):
        self.btn_connect_stage.setEnabled(not success)
        if success:
            self.motion = result
            self.btn_connect_stage.setText("已连接")
            self.btn_disconnect_stage.setEnabled(True)
            self.log_success("位移台连接成功")
            self._apply_default_fly_axis()
            self._update_fly_speed_limit()
            if not getattr(self.motion, 'is_initialized', True):
                self.lbl_stage_status.setText("已连接，待初始化")
                self.btn_initialize_stage.setEnabled(True)
                self.log_info("请点击初始化；未寻零的轴将执行参考点搜索")
                return
            self.stage_widget.setEnabled(True)
            if self.sync_hardware_position():
                self.zero_stage_x = float(self.stage_widget.target_x.text())
                self.zero_stage_y = float(self.stage_widget.target_y.text())
        else:
            self.combo_stage.setEnabled(True)
            self.btn_disconnect_stage.setEnabled(False)
            if self.combo_stage.currentText() == "NewPort":
                self.combo_axis_x.setEnabled(True)
                self.combo_axis_y.setEnabled(True)
            self.lbl_stage_status.setText("连接失败")
            self.log_error(f"位移台错误: {result}")

    def disconnect_motion(self):
        """断开位移台，之后可换轴组/换型号重新连接（无需重启程序）。"""
        worker = getattr(self, "worker", None)
        if self.scan_in_progress or (worker is not None and worker.isRunning()):
            self.log_warning("扫描进行中，不能断开位移台")
            return
        if (getattr(self, "loader_thread_stage", None) is not None
                and self.loader_thread_stage.isRunning()):
            self.log_warning("位移台正在连接中，请稍候再断开")
            return
        if getattr(self, "motion_initializing", False) or (
            getattr(self, "stage_init_thread", None) is not None
            and self.stage_init_thread.isRunning()
        ):
            self.log_warning("位移台正在初始化，请等初始化结束再断开")
            return
        if self.motion is None:
            self.log_info("位移台未连接")
            return

        self.log_info("正在断开位移台...")
        motion, self.motion = self.motion, None
        try:
            self._close_device(motion)
        except Exception as exc:
            self.log_warning(f"关闭位移台连接异常（已释放程序侧连接）: {exc}")

        self.motion_initializing = False
        self.zero_stage_x = None
        self.zero_stage_y = None
        self.stage_widget.setEnabled(False)
        self.stage_widget.lbl_x.setText("X: 0.000 mm")
        self.stage_widget.lbl_y.setText("Y: 0.000 mm")
        self.stage_widget.target_x.clear()
        self.stage_widget.target_y.clear()
        self.btn_connect_stage.setEnabled(True)
        self.btn_connect_stage.setText("连接")
        self.btn_disconnect_stage.setEnabled(False)
        self.btn_initialize_stage.setEnabled(False)
        self.lbl_stage_status.setText("未连接")
        self.combo_stage.setEnabled(True)
        if self.combo_stage.currentText() == "NewPort":
            self.combo_axis_x.setEnabled(True)
            self.combo_axis_y.setEnabled(True)
        self.log_success("位移台已断开；可重新选择轴组/型号并点“连接”")

    def _mark_fly_axis_user_set(self, *_):
        """用户手动选择过飞扫轴后，不再被默认选择逻辑覆盖。"""
        self._fly_axis_user_set = True

    def _physical_axis_for_logical(self, logical_axis):
        """GUI 逻辑 X/Y 轴 -> 当前交换设置下的物理控制器轴。"""
        try:
            is_swap = bool(self.stage_widget.check_swap.isChecked())
        except Exception:
            is_swap = False
        if logical_axis == 0:
            return 1 if is_swap else 0
        return 0 if is_swap else 1

    def _apply_default_fly_axis(self):
        """按行程余量自动选择飞扫轴，余量大的轴更适合承载连续匀速运动。

        用户手动选过飞扫轴后不再自动改回，避免切界面/重连位移台时被重置。
        """
        if self.motion is None or not hasattr(self.motion, "axis_margin"):
            return
        margins = {}
        for axis, name in ((0, "X"), (1, "Y")):
            physical_axis = self._physical_axis_for_logical(axis)
            try:
                margins[axis] = self.motion.axis_margin(physical_axis)
            except Exception:
                margins[axis] = None
        if margins.get(0) is None or margins.get(1) is None:
            return
        self.lbl_fly_margin.setText(
            f"X 余量 {margins[0]:.2f} mm ｜ Y 余量 {margins[1]:.2f} mm"
        )
        if getattr(self, "_fly_axis_user_set", False):
            return
        best = 0 if margins[0] >= margins[1] else 1
        self.combo_fly_axis.setCurrentText("X 轴" if best == 0 else "Y 轴")
        self.log_info(
            f"飞扫轴默认选 {'X' if best == 0 else 'Y'} 轴"
            f"（当前余量 {margins[best]:.2f} mm）"
        )

    def start_stage_initialization(self):
        if (self.motion is None or self.motion_initializing or self.scan_in_progress
                or (self.stage_init_thread and self.stage_init_thread.isRunning())):
            return
        if not hasattr(self.motion, 'initialize'):
            return
        self.motion_initializing = True
        self.zero_stage_x = None
        self.zero_stage_y = None
        self.stage_widget.setEnabled(False)
        self.btn_initialize_stage.setEnabled(False)
        self.lbl_stage_status.setText("初始化中...")
        self.log_info("开始初始化位移台，未寻零的轴将运动到参考点...")
        self.stage_init_thread = StageInitializer(self.motion)
        self.stage_init_thread.progress_signal.connect(self.log_info)
        self.stage_init_thread.result_signal.connect(self.on_stage_initialized)
        self.stage_init_thread.start()

    def on_stage_initialized(self, success, message):
        self.motion_initializing = False
        self.btn_initialize_stage.setEnabled(True)
        self.stage_widget.setEnabled(success)
        if success:
            self.lbl_stage_status.setText("已就绪")
            # “归零”返回初始化后的坐标，与控制器的参考点搜索区分。
            if self.sync_hardware_position():
                self.zero_stage_x = float(self.stage_widget.target_x.text())
                self.zero_stage_y = float(self.stage_widget.target_y.text())
            self.log_success(message)
        else:
            self.lbl_stage_status.setText("初始化失败，可重试")
            self.log_error(f"位移台初始化失败: {message}")

    def _stage_can_move(self):
        if self.motion is None:
            self.log_warning("位移台未连接")
            return False
        if self.motion_initializing or not getattr(self.motion, 'is_initialized', True):
            self.log_warning("请先完成位移台初始化")
            return False
        if self.scan_in_progress:
            self.log_warning("扫描期间无法手动移动位移台")
            return False
        return True

    def sync_hardware_position(self):
        """标准逻辑：读取硬件当前的绝对位置更新到软件"""
        if not self.motion: return
        
        hw_x, hw_y = 0.0, 0.0
        success = False

        try:     
            # 1. 尝试通用接口 get_position(axis)
            if hasattr(self.motion, 'get_position'):
                hw_x = float(self.motion.get_position(0))
                hw_y = float(self.motion.get_position(1))
                success = True
            
            # 2. 针对特定控制器的特殊处理 (XPS, SmartAct)
            elif hasattr(self.motion, 'xps') and hasattr(self.motion, 'groups'):
                if len(self.motion.groups) >= 2:
                    g0 = self.motion.groups[0]
                    g1 = self.motion.groups[1]
                    hw_x = self.motion.xps.get_stage_position(f'{g0}.Pos')
                    hw_y = self.motion.xps.get_stage_position(f'{g1}.Pos')
                    success = True
                
            if success:
                # 这里更新显示的 Label，而不是 Target 输入框
                # 显示给用户看的是 lbl_x / lbl_y
                self.stage_widget.lbl_x.setText(f"X: {hw_x:.3f} mm")
                self.stage_widget.lbl_y.setText(f"Y: {hw_y:.3f} mm")
                
                self.stage_widget.target_x.blockSignals(True)
                self.stage_widget.target_y.blockSignals(True)
                
                # 安全地修改文本，此时绝对不会触发 move_stage_absolute
                self.stage_widget.target_x.setText(f"{hw_x:.3f}")
                self.stage_widget.target_y.setText(f"{hw_y:.3f}")
                
                # 修改完后，必须恢复信号，否则用户手动输入回车也没反应了
                self.stage_widget.target_x.blockSignals(False)
                self.stage_widget.target_y.blockSignals(False)
            else:
                self.log_warning("无法同步硬件位置")
            return success

        except Exception as e:
            self.stage_widget.target_x.blockSignals(False)
            self.stage_widget.target_y.blockSignals(False)
            self.log_error(f"同步位置异常: {e}")
            return False

    # --- 图像处理核心逻辑 ---
    def crop_image(self, full_image):
        if full_image is None: return None
        h_full, w_full = full_image.shape
        target_w, target_h, off_x, off_y = self._crop_params()
        if target_w <= 0 or target_h <= 0:
            return full_image

        if target_w >= w_full and target_h >= h_full:
            return full_image

        center_x = w_full // 2 + off_x
        center_y = h_full // 2 + off_y
        
        x1 = int(center_x - target_w // 2)
        y1 = int(center_y - target_h // 2)
        x2 = x1 + target_w
        y2 = y1 + target_h
        
        if x1 < 0: 
            x1 = 0
            x2 = target_w
        if y1 < 0:
            y1 = 0
            y2 = target_h
        if x2 > w_full:
            x2 = w_full
            x1 = w_full - target_w
        if y2 > h_full:
            y2 = h_full
            y1 = h_full - target_h
            
        # 最后的安全检查
        x1 = max(0, x1); y1 = max(0, y1)
        x2 = min(w_full, x2); y2 = min(h_full, y2)
        
        return full_image[y1:y2, x1:x2]

    def update_frame(self):
        # 扫描期间由 ScanWorker 独占相机，即使有未处理的定时器事件也不取帧。
        if self.scan_in_progress:
            return

        if self.camera and self.live_worker:
            try:
                # 取帧由后台线程完成，GUI 只消费最新帧。
                img = self.live_worker.take_latest_frame()
                if img is None: return
                cropped_img = self.crop_image(img)
                if cropped_img is None: return

                # 与扫描时的显示保持一致：有暗场时实时预览也做暗场扣除
                # （只影响显示/悬停读数，光子数监测仍用原始值）。
                display_img = cropped_img
                dark = getattr(self, "dark_frame", None)
                if dark is not None and getattr(dark, "shape", None) == cropped_img.shape:
                    display_img = np.clip(
                        cropped_img.astype(np.int32) - dark.astype(np.int32),
                        0,
                        None,
                    ).astype(np.uint16)
                
                # ==========================================
                # 全局最大值监测与饱和报警
                # ==========================================
                # 数值和样式统计最高 10 Hz，预览仍保持 30 FPS。
                update_stats = self._stats_timer.elapsed() >= 100
                if update_stats:
                    self._stats_timer.restart()
                    max_val = np.max(cropped_img)
                    self.line_global_max.setText(f"{max_val}")
                    limit = getattr(self, 'saturation_value', 2**self.bit_depth - 1)
                    is_saturated = max_val >= limit
                    if is_saturated != self._is_saturated:
                        self._is_saturated = is_saturated
                        if is_saturated:
                            self.line_global_max.setStyleSheet("color: red; font-weight: bold; background: #ffeeee;")
                        else:
                            self.line_global_max.setStyleSheet("color: green; font-weight: bold; background: #f0f0f0;")

                # count = np.sum(np.array(cropped_img) >= limit)
                # self.line_saturation.setText(f"{count}")
                # self.line_saturation.setStyleSheet("color: red; font-weight: bold; background: #ffeeee;")

                # ==========================================
                # 处理 Log 显示和 Mask
                # ==========================================
                # 获取 Mask 勾选状态
                show_mask = self.chk_mask.isChecked()

                # 处理 Log 变换（只影响显示，保存仍是原始值）
                self.image_view.update_image(
                    self._apply_log_display(display_img),
                    show_mask,
                    bit_depth=self.bit_depth,
                    diameter_px=self.spin_circle_diameter.value(),
                    raw_image=display_img,
                )

                # ==========================================
                # 鼠标悬停数值更新 (防止 ROI 变化导致越界)
                # ==========================================
                if update_stats:
                    h, w = display_img.shape
                    if 0 <= self.last_mouse_x < w and 0 <= self.last_mouse_y < h:
                        current_val = display_img[self.last_mouse_y, self.last_mouse_x]
                        self.update_pixel_display(current_val)
                    else:
                        self.last_mouse_x = w // 2
                        self.last_mouse_y = h // 2
            
            except Exception as e:
                self.log_error(f"更新图像时出错: {e}")

    def toggle_live(self):
        if self.scan_in_progress:
            self.log_warning("扫描采集期间不能单独启动实时预览")
            return

        if not self.camera:
            self.log_warning("请先连接并初始化相机！")
            return

        if self.is_live:
            if self._stop_live_preview():
                self.log_info("实时显示已停止")
        else:
            if self._start_live_preview():
                self.log_success("实时显示已启动（30 FPS）")

    def _start_live_preview(self):
        if not self.camera:
            return False
        self._apply_preview_frame_period()
        try:
            with self.camera_lock:
                if hasattr(self.camera, "flush_image_queue"):
                    self.camera.flush_image_queue()
        except Exception:
            pass
        if self.live_worker is not None:
            if self.live_worker.isRunning():
                self.log_warning("上一个取帧线程仍在停止中")
                return False
            self.live_worker.deleteLater()
            self.live_worker = None
        self.live_worker = LivePreviewWorker(self.camera, self.camera_lock, fps=30)
        self.live_worker.error_signal.connect(self._on_live_error)
        self.live_worker.exposure_applied.connect(self._on_exposure_applied)
        self.live_worker.start()
        self.timer.start()
        self.is_live = True
        self.btn_live.setText("⬛ 停止")
        self.btn_live.setStyleSheet(
            "background:#7f8c8d;color:white;font-weight:bold;min-height:40px;"
        )
        return True

    def _stop_live_preview(self, wait_ms=2000):
        self.timer.stop()
        self.is_live = False
        if self.live_worker is not None:
            self.live_worker.stop()
            self.live_worker.wait(wait_ms)
            if self.live_worker.isRunning():
                self.log_warning("相机取帧线程仍在停止中")
                return False
            self.live_worker.deleteLater()
            self.live_worker = None
        self.btn_live.setText("👁 启动")
        self.btn_live.setStyleSheet(
            "background:#27ae60;color:white;font-weight:bold;min-height:40px;"
        )
        return True

    def _on_live_error(self, message):
        self.log_error(f"实时取帧失败: {message}")
        self._stop_live_preview()

    def _on_exposure_applied(self, exposure_ms):
        self.log_info(f"曝光: {exposure_ms:g} ms")

    def _read_fresh_camera_frame(self):
        """丢掉队列里关灯前的旧帧，再读一帧（暗场必须用这一帧）。"""
        with self.camera_lock:
            flush = getattr(self.camera, "flush_image_queue", None)
            if callable(flush):
                flush()
            return self.camera.read_newest_image()

    def _pause_live_preview_for_scan(self):
        """让扫描线程独占相机，记住扫描后是否需要恢复实时预览。"""
        self._resume_live_after_scan = self.is_live
        if self.live_worker is not None and not self._stop_live_preview(wait_ms=3000):
            return False
        self.scan_in_progress = True
        self.btn_initialize_stage.setEnabled(False)
        self.btn_live.setEnabled(False)
        self.btn_live.setText("扫描预览中...")
        self.btn_live.setStyleSheet(
            "background:#7f8c8d;color:white;font-weight:bold;min-height:40px;"
        )
        return True

    def _restore_live_preview_after_scan(self):
        """扫描结束后恢复按钮，并按扫描前的状态恢复实时预览。"""
        should_resume = self._resume_live_after_scan
        self._resume_live_after_scan = False
        self.scan_in_progress = False
        self._refresh_readout_rate_combo()
        self.btn_initialize_stage.setEnabled(hasattr(self.motion, 'initialize'))
        self.btn_live.setEnabled(True)

        if (
            self.camera
            and getattr(self.camera, 'supports_software_trigger', False)
        ):
            restored = False
            with self.camera_lock:
                try:
                    self.camera.set_trigger_mode('continuous')
                    restored = (
                        getattr(self.camera, 'trigger_mode', 'continuous')
                        == 'continuous'
                    )
                except Exception as e:
                    self.log_warning(f"恢复相机连续采集模式失败: {e}")
                if not restored and hasattr(self.camera, 'ensure_continuous'):
                    try:
                        restored = bool(self.camera.ensure_continuous())
                    except Exception as e:
                        self.log_warning(f"强制恢复连续采集失败: {e}")
            if not restored:
                self.log_error(
                    "相机未能恢复连续采集，实时预览已停止；"
                    "请点“打开”重新连接相机，若仍失败请给相机断电重启"
                )
                should_resume = False

        # 扫描期间修改的曝光值在此时统一下发。
        self._exposure_timer.stop()
        self._apply_exposure_time()

        if should_resume and self.camera:
            if self._start_live_preview():
                self.log_info("扫描结束，已恢复实时预览")
        else:
            self.is_live = False
            self.btn_live.setText("👁 启动")
            self.btn_live.setStyleSheet(
                "background:#27ae60;color:white;font-weight:bold;min-height:40px;"
            )

    def calculate_center(self): #todo
        if not self.camera:
            self.log_warning("相机未连接")
            return
                
        self.off_x.setText("0")
        self.off_y.setText("0")
        self._apply_hardware_roi()

        
    # --- 位移台逻辑 ---
    def update_stage_display(self):
        self.stage_widget.lbl_x.setText(f"X: {self.stage_widget.target_x.text()} mm")
        self.stage_widget.lbl_y.setText(f"Y: {self.stage_widget.target_y.text()} mm")

    def move_stage_manual(self, axis_name, direction):
        if not self._stage_can_move():
            return
        stage_step = self.stage_widget.step_spin.value()
        is_swap = self.stage_widget.check_swap.isChecked()
        inv_x = self.stage_widget.check_inv_x.isChecked()
        inv_y = self.stage_widget.check_inv_y.isChecked()
        
        target_axis = 0 
        if axis_name == 'X':
            target_axis = 1 if is_swap else 0
            if inv_x: direction *= -1
        else: 
            target_axis = 0 if is_swap else 1
            if inv_y: direction *= -1
            
        dist = stage_step * direction
        try:
            self.motion.move_by(dist, axis=target_axis)
            self.sync_hardware_position()
            
        except Exception as e:
            self.log_error(f"移动失败: {e}")

    def move_stage_absolute(self):
        if not self._stage_can_move(): return
        try:
            target_x = float(self.stage_widget.target_x.text())
            target_y = float(self.stage_widget.target_y.text())
        except ValueError:
            self.log_error("坐标输入格式错误，请输入数字")
            return
        
        self.log_success(f"移动至绝对位置: ({target_x}, {target_y})...")
        
        try:
            if hasattr(self.motion, 'move_to'):
                # 处理轴交换
                is_swap = self.stage_widget.check_swap.isChecked()
                
                # 简单逻辑：如果不交换，0是X；如果交换，1是X
                ax_x = 1 if is_swap else 0
                ax_y = 0 if is_swap else 1
                
                self.motion.move_to(target_x, axis=ax_x)
                self.motion.move_to(target_y, axis=ax_y)
            
            else:
                # 方案 B: 如果只有 move_by，则需要先读取当前位置算差值
                current_x_str = self.stage_widget.lbl_x.text().split(':')[-1].replace('mm','').strip()
                current_y_str = self.stage_widget.lbl_y.text().split(':')[-1].replace('mm','').strip()
                
                cur_x = float(current_x_str) if current_x_str else 0.0
                cur_y = float(current_y_str) if current_y_str else 0.0
                
                dx = target_x - cur_x
                dy = target_y - cur_y
                
                if abs(dx) > 1e-6: self._move_logical_delta(dx, 0)
                if abs(dy) > 1e-6: self._move_logical_delta(dy, 1)

            # 无论哪种方式，移动完最后都要同步显示
            self.sync_hardware_position()
            self.log_success(f"移动完成")
                
        except Exception as e:
            self.log_error(f"绝对移动失败: {e}")

    def _move_logical_delta(self, delta, logical_axis_idx): 
        """
        执行相对移动，并在移动后直接读取硬件位置更新界面。
        """
        # 1. 获取轴映射设置
        is_swap = self.stage_widget.check_swap.isChecked()
        inv_x = self.stage_widget.check_inv_x.isChecked()
        inv_y = self.stage_widget.check_inv_y.isChecked()
        
        phys_axis = 0
        phys_dist = delta
        
        # 2. 计算物理轴和方向
        if logical_axis_idx == 0: # 逻辑 X 轴
            phys_axis = 1 if is_swap else 0
            if inv_x: phys_dist *= -1
        else: # 逻辑 Y 轴
            phys_axis = 0 if is_swap else 1
            if inv_y: phys_dist *= -1
            
        # 3. 执行物理移动
        if self.motion:
            try:
                # 发送移动指令
                self.motion.move_by(phys_dist, axis=phys_axis)
                
                # 可选：如果电机响应慢，可以加一点微小的延时，确保读回来的是移动后的值
                # time.sleep(0.05) 
                
                self.sync_hardware_position()
                
            except Exception as e:
                self.log_error(f"相对移动失败: {e}")

    def zero_stage(self):
        if not self._stage_can_move():
            return
        if self.zero_stage_x is None or self.zero_stage_y is None:
            self.log_warning("尚未读取到回零位置，请重新初始化位移台")
            return

        try:
            self.motion.move_to(self.zero_stage_x, axis=0)
            self.motion.move_to(self.zero_stage_y, axis=1)
            
            # 移动完成后，同步硬件位置显示
            self.sync_hardware_position()
            self.log_success("回零完成")
            
        except AttributeError:
            # 如果驱动没有 move_to，尝试其他常见命名
            self.log_warning("驱动未提供标准 move_to 接口，尝试 set_position 0...")
            try:
                # 某些驱动可能是 set_position
                if hasattr(self.motion, 'move_absolute'):
                    self.motion.move_absolute(0, axis=0)
                    self.motion.move_absolute(0, axis=1)
                    self.sync_hardware_position()
            except Exception as e:
                self.log_error(f"回零失败: {e}")

    def preview_scan_path(self):
        try:
            from Scanner import Scanner
            import matplotlib.pyplot as plt
            mode_map = {
                "矩形": "rectangle", 
                "圆形": "round", 
                "螺旋": "fermat"
            }
            # 获取当前选中的模式文本，并映射到英文key
            ui_mode_text = self.combo_scan_mode.currentText()
            mode = mode_map.get(ui_mode_text, "round") # 默认 fallback 到 round
            
            # 2. 获取圈数
            try:
                scan_range_x = float(self.scan_range_x.text())
                scan_range_y = float(self.scan_range_y.text())
            except ValueError: scan_range_x = scan_range_y = 1

            try:
                scan_step = float(self.scan_step.text())
            except ValueError: scan_step = 0.1
            
            # 4. 生成 Scanner 对象
            self.scanner = Scanner(step=scan_step, scan_range_x=scan_range_x, scan_range_y=scan_range_y, mode=mode)
            
            # 5. 更新 UI 上的采集点数显示
            total_points = len(self.scanner.x)
            self.scan_points.setText(str(total_points))
            self.log_success(f"生成扫描路径: {ui_mode_text}, 总点数: {total_points}")

            # 6. 绘制预览
            plt.style.use('default')
            fig, ax = plt.subplots(figsize=(4, 3), dpi=100)
            x_pts = np.array(self.scanner.abs_x)
            y_pts = np.array(self.scanner.abs_y)
            
            # 绘制路径连线
            ax.plot(x_pts, y_pts, 'b.-', markersize=2, linewidth=0.5, alpha=0.6)
            
            ax.set_aspect('equal')
            ax.grid(True, linestyle=':', alpha=0.5)
            plt.tight_layout()

            buf = io.BytesIO()
            fig.savefig(buf, format='png')
            plt.close(fig)
            buf.seek(0)
            
            qimg = QImage.fromData(buf.getvalue())
            pixmap = QPixmap.fromImage(qimg)
            preview_size = self.lbl_scan_preview.contentsRect().size()
            if preview_size.width() > 0 and preview_size.height() > 0:
                pixmap = pixmap.scaled(
                    preview_size,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
            self.lbl_scan_preview.setScaledContents(False)
            self.lbl_scan_preview.setPixmap(pixmap)

        except Exception as e:
            self.log_error(f"生成路径失败: {e}")
            traceback.print_exc()

    def confirm_directory(self):
        """只确认保存目录本身，不做任何不可逆操作。

        覆写/追加的询问与执行移到最终确认之后的 ``_prepare_scan_target()``，
        避免“用户还在选参数、旧目录已经被删”的情况。
        """
        current_dir = self.save_dir_edit.text().strip()

        # 1. 检查是否为空
        if not current_dir:
            QMessageBox.warning(self, "路径错误", "保存目录不能为空!")
            return False

        # 2. 检查是否还是默认值（避免同一目录反复追加）
        if current_dir == self.default_save_dir:
            reply = QMessageBox.warning(
                self,
                "⚠️ 目录未更改",
                "请修改保存目录!",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply == QMessageBox.StandardButton.Yes:
                return False

        # 3. 切到本次目录并确保存在（不删除、不覆盖任何文件）
        self.save_dir = current_dir
        self.default_save_dir = self.save_dir
        try:
            os.makedirs(self.save_dir, exist_ok=True)
        except Exception as e:
            QMessageBox.critical(self, "错误", f"无法创建目录:\n{e}")
            return False
        return True

    @staticmethod
    def _utc_now():
        """UTC ISO-8601（带 +00:00 偏移）；新写的 *_utc 字段统一用它。"""
        from datetime import datetime, timezone

        return datetime.now(timezone.utc).isoformat(timespec="seconds")

    def _prepare_scan_target(self, fly_mode=False):
        """最终确认后决定写入方式：新建、备份后新建、或校验后追加。

        覆写不再删除旧数据，而是把目录改名为 ``<name>__backup_<时间>``；
        改名失败（文件被占用）时回退到目录内 ``_backup_<时间>`` 子目录，
        再失败则中止采集并保留原文件。
        """
        path = os.path.join(self.save_dir, "scandata.h5")
        self._session_mode = "new"
        self._scan_new_file = True
        self._session_index = 0
        self._session_frame_start = 0
        self._scan_backup_path = ""
        self._scan_started_utc = self._utc_now()
        if not os.path.exists(path):
            return True

        box = QMessageBox(self)
        box.setWindowTitle("确认写入方式")
        box.setText(
            f"目录中已有采集数据：\n{path}\n\n"
            "覆写（不备份）：直接删除旧 H5/raw_data 后新建\n"
            "备份后覆写：旧目录改名为 __backup_<时间>\n"
            "追加：保留原帧，新数据接在后面"
        )
        btn_overwrite = box.addButton(
            "覆写（不备份）", QMessageBox.ButtonRole.DestructiveRole
        )
        btn_backup = box.addButton(
            "备份后覆写", QMessageBox.ButtonRole.ActionRole
        )
        btn_append = box.addButton("追加", QMessageBox.ButtonRole.ActionRole)
        btn_cancel = box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(btn_cancel)
        box.exec()
        clicked = box.clickedButton()

        if clicked is btn_cancel or clicked is None:
            self.log_info("采集已取消：未写入任何数据，旧文件保持不变")
            return False

        if clicked is btn_overwrite:
            ok, detail = self._clear_existing_scan(path)
            if not ok:
                QMessageBox.critical(
                    self,
                    "无法覆写（未改动旧数据）",
                    f"无法删除旧数据，采集未启动：\n{detail}\n\n"
                    "通常是 scandata.h5 或 raw_data 里的文件仍被 MATLAB、"
                    "HDFView、Python 打开；请关闭后重试。",
                )
                self.log_error(f"覆写失败（旧数据保留）：{detail}")
                return False
            self.log_info("旧数据已直接覆写（未创建备份）")
            return True

        if clicked is btn_backup:
            ok, detail = self._backup_existing_scan(self.save_dir)
            if not ok:
                QMessageBox.critical(
                    self,
                    "无法覆写（未改动旧数据）",
                    "无法为旧数据创建备份，采集未启动：\n"
                    f"{detail}\n\n"
                    "通常是文件仍被其他程序打开（MATLAB、HDFView、Python 脚本）。\n"
                    "请关闭后重试；旧数据仍完整保留在原处。",
                )
                self.log_error(f"覆写失败（旧数据保留）：{detail}")
                return False
            self.log_info(f"旧数据已备份到：{self._scan_backup_path}")
            return True

        if clicked is not btn_append:
            return False

        ok, detail, meta = self._validate_append_target(path, fly_mode)
        if not ok:
            QMessageBox.critical(
                self,
                "无法追加",
                f"{detail}\n\n本次采集未启动，旧文件保持不变。\n"
                "请改用新目录，或先备份后选择“覆写”。",
            )
            self.log_error(f"追加被拒绝：{detail}")
            return False
        self._session_mode = "append"
        self._scan_new_file = False
        self._session_frame_start = int(meta["frames"])
        self._session_index = int(meta["sessions"])
        # 身份来自“校验时打开的那个句柄”，不是校验后按路径重新取；
        # 追加首帧再用句柄核验与它比较，避免两步之间被换掉。
        self._append_target_key = meta.get("file_key")
        if self._append_target_key is None:
            QMessageBox.critical(
                self,
                "无法追加",
                "无法获取校验文件的身份，本次采集未启动。",
            )
            self.log_error("追加被拒绝：校验句柄缺少文件身份")
            return False
        self.log_warning(
            f"将追加到已有数据：原有 {meta['frames']} 帧，"
            f"本次从第 {meta['frames']} 帧开始（会话 {self._session_index + 1}）"
        )
        return True

    @staticmethod
    def _file_key(path):
        """文件身份（卷 + 文件索引）；被替换/重建后会不同。"""
        try:
            st = os.stat(path)
            return (int(st.st_dev), int(st.st_ino))
        except OSError:
            return None

    @staticmethod
    def _handle_key(f):
        """已打开 HDF5 文件句柄的身份（优先按 fd 取），用于消除 check-open 竞态。"""
        try:
            fd = f.id.get_vfd_handle()
            st = os.fstat(fd)
            return (int(st.st_dev), int(st.st_ino))
        except Exception:  # noqa: BLE001
            return None

    def _clear_existing_scan(self, path):
        """覆写（不备份）：删除旧 H5 与 raw_data，失败时不继续。"""
        try:
            self._close_scan_h5_handle()
            self._close_tiff_writer()
            self._close_scan_writer()
        except Exception:
            pass
        try:
            if os.path.exists(path):
                os.remove(path)
        except OSError as exc:
            return False, f"删除 {path} 失败: {exc}"
        raw_dir = os.path.join(self.save_dir, "raw_data")
        try:
            if os.path.isdir(raw_dir):
                shutil.rmtree(raw_dir)
        except OSError as exc:
            return False, f"删除 {raw_dir} 失败: {exc}"
        return True, ""

    def _backup_existing_scan(self, root):
        """把旧数据改名备份，返回 ``(成功, 失败说明)``；失败时不改动任何文件。"""
        root = os.path.normpath(root)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        base = os.path.basename(root)
        backup = os.path.join(os.path.dirname(root), f"{base}__backup_{stamp}")
        try:
            os.rename(root, backup)
            os.makedirs(root, exist_ok=True)
            self._scan_backup_path = backup
            return True, ""
        except OSError:
            pass  # 目录改名失败：可能有文件被占用，改用目录内备份

        inner = os.path.join(root, f"_backup_{stamp}")
        moved: list[str] = []
        try:
            os.makedirs(inner, exist_ok=True)
            for name in os.listdir(root):
                if name == os.path.basename(inner):
                    continue
                os.replace(os.path.join(root, name), os.path.join(inner, name))
                moved.append(name)
        except OSError as exc:
            for name in moved:
                try:
                    os.replace(os.path.join(inner, name), os.path.join(root, name))
                except OSError:
                    pass
            target = getattr(exc, "filename", None) or str(exc)
            return False, f"{target}：{exc}"
        self._scan_backup_path = inner
        return True, ""

    def _save_dark_tiff(self):
        """暗场 TIFF 按会话编号命名，追加时不覆盖历史暗场。"""
        self._scan_dark_tiff = ""
        if self.dark_frame is None:
            return
        raw_dir = os.path.join(self.save_dir, "raw_data")
        try:
            os.makedirs(raw_dir, exist_ok=True)
            name = f"dark_session{self._session_index + 1:03d}.tif"
            _save_raw_tif(os.path.join(raw_dir, name), self.dark_frame, self.bit_depth)
            self._scan_dark_tiff = os.path.join("raw_data", name)
        except Exception as exc:  # noqa: BLE001
            self.log_error(f"暗场保存失败: {exc}")
            return
        if self._session_index == 0:
            # 兼容旧脚本：第一段会话仍写 raw_data/dark.tif
            try:
                _save_raw_tif(
                    os.path.join(raw_dir, "dark.tif"), self.dark_frame, self.bit_depth
                )
            except Exception:  # noqa: BLE001
                pass

    def _validate_append_target(self, path, fly_mode=False):
        """追加前核对已有文件；不兼容时返回原因，不修改文件。

        除形状/类型外，还核对 ROI 偏移、坐标映射与原点、像元标定、扣暗状态：
        这些量无法由读取端逐会话解释，一旦不同就拒绝追加，要求新建目录。
        曝光/波长允许变化，但会写进各自的会话记录。
        """
        try:
            target_w, target_h, target_ox, target_oy = self._crop_params()
        except Exception:  # noqa: BLE001
            target_w = target_h = 0
            target_ox = target_oy = 0
        swap = int(self.stage_widget.check_swap.isChecked())
        inv_x = int(self.stage_widget.check_inv_x.isChecked())
        inv_y = int(self.stage_widget.check_inv_y.isChecked())
        current_mapping = f"swap_xy={swap},invert_x={inv_x},invert_y={inv_y}"
        current_camera_pixel = getattr(getattr(self, "camera", None), "pixel_size_um", None)
        current_fly_pixel = float(self.spin_fly_pixel.value())
        expected_state = "dark_subtracted_clipped"
        legacy_missing: list[str] = []
        checked: list[str] = []

        def _num(obj, key):
            try:
                return float(np.ravel(obj.attrs[key])[0])
            except Exception:  # noqa: BLE001
                return None

        def _text(obj, key):
            if key not in obj.attrs:
                return None
            value = obj.attrs[key]
            if isinstance(value, bytes):
                return value.decode("utf-8", "replace")
            if isinstance(value, np.ndarray) and value.size == 1:
                return str(value.item())
            return str(value)

        try:
            with h5py.File(path, "r") as f:
                # 身份必须取自“正在校验的这个句柄”，而不是校验结束后再按路径取，
                # 否则两步之间换进来、帧数相同的文件会被误登记为本会话目标。
                handle_key = self._handle_key(f)
                if handle_key is None:
                    return False, "无法获取文件身份，不能安全追加", {}
                if "data" not in f:
                    return False, "文件没有 /data，不能追加", {}
                data = f["data"]
                if data.ndim != 3:
                    return False, (
                        f"/data 是 {data.ndim} 维（手动单帧文件），不能作为扫描追加"
                    ), {}
                if data.dtype != np.uint16:
                    return False, f"/data 类型是 {data.dtype}，不是 uint16", {}
                if data.chunks is None or data.chunks[0] != 1:
                    return False, f"/data 分块是 {data.chunks}，无法按帧安全追加", {}
                if data.maxshape[0] is not None:
                    return False, "/data 不可扩展，无法追加", {}
                if target_w > 0 and target_h > 0:
                    if (int(data.shape[2]), int(data.shape[1])) != (
                        int(target_w), int(target_h)
                    ):
                        return False, (
                            f"ROI 尺寸不一致：文件 {data.shape[2]}×{data.shape[1]}，"
                            f"当前 {target_w}×{target_h}"
                        ), {}
                frames = int(data.shape[0])
                for key in ("x", "y"):
                    if key not in f or f[key].shape != (frames,):
                        return False, f"/{key} 长度与 /data 不一致", {}
                for key in ("frame_id", "frame_time_s"):
                    if key in f and f[key].shape != (frames,):
                        return False, f"/{key} 长度与 /data 不一致", {}

                # ---- 几何 / 坐标 / 标定 / 处理状态 ----
                for key, current, label in (
                    ("offset_x", float(target_ox), "ROI 偏移 X"),
                    ("offset_y", float(target_oy), "ROI 偏移 Y"),
                ):
                    stored = _num(f, key)
                    if stored is None:
                        legacy_missing.append(key)
                        continue
                    checked.append(key)
                    if abs(stored - current) > 1e-6:
                        return False, (
                            f"{label}不一致：文件 {stored:g} px，当前 {current:g} px；"
                            "同一文件不能混用不同 ROI 位置"
                        ), {}

                stored_mapping = _text(f, "position_axis_mapping")
                if stored_mapping is None:
                    legacy_missing.append("position_axis_mapping")
                else:
                    checked.append("position_axis_mapping")
                    if stored_mapping != current_mapping:
                        return False, (
                            f"坐标映射不一致：文件 {stored_mapping}，"
                            f"当前 {current_mapping}"
                        ), {}

                stored_origin = _text(f, "position_origin")
                if stored_origin is None:
                    legacy_missing.append("position_origin")
                elif stored_origin != "first_frame":
                    return False, f"坐标原点为 {stored_origin}，不能直接追加", {}

                stored_frame = _text(f, "position_coordinate_frame")
                if stored_frame is None:
                    legacy_missing.append("position_coordinate_frame")
                elif stored_frame != "logical_scan_xy":
                    return False, f"坐标系为 {stored_frame}，不能直接追加", {}

                if current_camera_pixel:
                    stored_pixel = _num(f, "camera_pixel_size_um")
                    if stored_pixel is None:
                        legacy_missing.append("camera_pixel_size_um")
                    else:
                        checked.append("camera_pixel_size_um")
                        if abs(stored_pixel - float(current_camera_pixel)) > 1e-6:
                            return False, (
                                f"相机像元标定不一致：文件 {stored_pixel:g} µm，"
                                f"当前 {float(current_camera_pixel):g} µm"
                            ), {}

                stored_fly_pixel = _num(f, "fly_calc_pixel_size_um")
                if stored_fly_pixel is None:
                    legacy_missing.append("fly_calc_pixel_size_um")
                else:
                    checked.append("fly_calc_pixel_size_um")
                    if abs(stored_fly_pixel - current_fly_pixel) > 1e-6:
                        return False, (
                            f"飞扫计算像元不一致：文件 {stored_fly_pixel:g} µm，"
                            f"当前 {current_fly_pixel:g} µm"
                        ), {}

                # ---- 实际硬件 ROI（软件裁剪相同也可能几何不同） ----
                hw = getattr(self, "_hw_roi_info", None)
                if hw:
                    hw_current = {
                        "hw_roi_size": [hw["width"], hw["height"]],
                        "hw_roi_offset": [hw["x0"], hw["y0"]],
                        "sw_crop_offset": [hw["sw_off_x"], hw["sw_off_y"]],
                        "roi_steps": [hw["step_x"], hw["step_y"]],
                    }
                    for key, current in hw_current.items():
                        if key not in f.attrs:
                            legacy_missing.append(key)
                            continue
                        stored = [
                            float(v) for v in np.ravel(f.attrs[key])
                        ]
                        checked.append(key)
                        if len(stored) != len(current) or any(
                            abs(a - b) > 1e-6 for a, b in zip(stored, current)
                        ):
                            return False, (
                                f"硬件 ROI 不一致：{key} 文件 {stored}，"
                                f"当前 {current}；请新建目录"
                            ), {}
                elif "hw_roi_offset" in f.attrs:
                    return False, (
                        "文件记录了硬件 ROI，当前未启用硬件 ROI；"
                        "几何无法逐会话解释，请新建目录"
                    ), {}

                # ---- 物面标定 ----
                current_object_um = self._object_pixel_size_um()
                stored_object_um = _num(f, "object_pixel_size_um")
                if stored_object_um is not None:
                    if current_object_um is None:
                        return False, (
                            f"文件记录物面采样 {stored_object_um:g} µm，"
                            "当前未填写物面像元，无法保证一致；请新建目录或补填"
                        ), {}
                    checked.append("object_pixel_size_um")
                    if abs(stored_object_um - current_object_um) > 1e-6:
                        return False, (
                            f"物面采样不一致：文件 {stored_object_um:g} µm，"
                            f"当前 {current_object_um:g} µm"
                        ), {}
                elif current_object_um is not None:
                    legacy_missing.append("object_pixel_size_um")

                stored_state = _text(f, "processing_state")
                if stored_state is None:
                    legacy_missing.append("processing_state")
                else:
                    checked.append("processing_state")
                    if stored_state != expected_state:
                        return False, (
                            f"处理状态不一致：文件 {stored_state}，"
                            f"本次 {expected_state}；扣暗/未扣暗不能混写"
                        ), {}

                stored_dark = f.attrs.get("has_dark")
                if stored_dark is not None:
                    try:
                        dark_flag = bool(np.ravel(stored_dark)[0])
                    except Exception:  # noqa: BLE001
                        dark_flag = True
                    if not dark_flag:
                        return False, "文件是未扣暗数据，本次会扣暗，不能混写", {}

                has_trace = False
                if "position_trace" in f and "t_s" in f["position_trace"]:
                    has_trace = f["position_trace"]["t_s"].shape[0] > 0
                if fly_mode and has_trace:
                    return False, (
                        "该文件已有飞扫轨迹；追加飞扫会覆盖历史轨迹，请改用新目录"
                    ), {}
                sessions = len(f["sessions"]) if "sessions" in f else (1 if frames else 0)
        except OSError as exc:
            return False, f"{path}：{exc}", {}
        return True, "", {
            "frames": frames,
            "sessions": sessions,
            "has_trace": has_trace,
            "checked": checked,
            "legacy_missing": legacy_missing,
            "file_key": handle_key,
        }
    def _apply_log_display(self, img):
        """按“Log”勾选状态返回显示用图像；H5/TIF 等保存仍用原始数据。"""
        if not self.chk_log.isChecked():
            return img
        depth = int(self.bit_depth) if self.bit_depth else 16
        max_input = (1 << min(depth, 16)) - 1
        if (
            self._log_lut is None
            or self._log_lut_bit_depth != depth
            or len(self._log_lut) != max_input + 1
        ):
            values = np.arange(max_input + 1, dtype=np.float32)
            self._log_lut = (
                np.sqrt(max_input) * np.sqrt(values)
            ).clip(0, 65535).astype(np.uint16)
            self._log_lut_bit_depth = depth
        lut_index = np.clip(img, 0, len(self._log_lut) - 1)
        return self._log_lut[lut_index]

    def _refresh_center_overlay(self, *_):
        """勾选/直径/Log 变化时，用当前帧重绘显示。"""
        img = getattr(self.image_view, "np_img", None)
        if img is None:
            return
        self.image_view.update_image(
            self._apply_log_display(img),
            self.chk_mask.isChecked(),
            bit_depth=self.bit_depth,
            diameter_px=self.spin_circle_diameter.value(),
            raw_image=img,
        )

    def start_fly_scan(self):
        """从“飞行扫描”页直接启动飞扫。"""
        if self.scan_in_progress:
            self.log_warning("扫描进行中，请等待完成")
            return
        self.start_scan(force_fly=True)

    def _phase_mark(self, name):
        try:
            marks = getattr(self, "_phase_marks", None)
            if marks is None:
                marks = []
                self._phase_marks = marks
            marks.append({
                "phase": str(name),
                "t": float(time.perf_counter()),
                "thread": threading.current_thread().name,
            })
        except Exception:
            pass

    def start_scan(self, force_fly=False, *args):
        self._phase_marks = []
        self._phase_mark("request_start")
        # “自动扫描”页的采集始终按逐点扫描执行；飞扫由飞扫页按钮触发
        if not self._stage_can_move():
            return
        # 1. 检查目录
        if not self.confirm_directory():
            return

        if not self.camera:
            self.log_error("相机未初始化")
            return
        
        if not self.motion:
            self.log_error("电机未初始化")
            return
        if getattr(self.motion, "_acq_motion_params_untrusted", False):
            reason = getattr(self.motion, "_acq_motion_params_error", "") or "参数恢复失败"
            self.log_error(
                f"上次飞扫速度/加速度恢复未通过，禁止开始新的自动运动：{reason}；"
                "请核对控制器参数并重新连接/重启采集程序"
            )
            return

        self.btn_cap.setEnabled(False)  # 锁定按钮
        self.btn_cap.setText("采集中...")

        # 3. 停止旧线程（双重保险）
        if hasattr(self, 'worker') and self.worker is not None:
            if self.worker.isRunning():
                self.worker.stop()
                # 旧 worker 可能正卡在 XPS 命令上；不要立刻启动新扫描去抢
                # 同一个 XPS socket，否则响应会串线。最多等 3 s，仍不退出
                # 就拒绝本次启动并提示。
                if not self.worker.wait(3000):
                    self.log_error(
                        "上一次扫描线程仍未退出（可能卡在位移台命令），"
                        "已拒绝启动新扫描；请稍后重试或重启程序"
                    )
                    self.btn_cap.setEnabled(True)
                    self.btn_cap.setText("🔴 采集")
                    return

        # 2. 路径检查：飞扫使用“飞行扫描”页自己的范围/步长，不共用自动扫描
        #    飞扫页的“采集”按钮也按飞扫执行；自动扫描页始终是逐点扫描
        fly_mode = bool(force_fly) or (self.tabs.currentWidget() is self.tab_fly)
        self._scan_is_fly = fly_mode
        if fly_mode:
            _fly_pre = self.get_fly_scan_settings()
            if _fly_pre.get("r2_case") and _fly_pre.get("axis") != "Y":
                self.log_error("R2 轨迹固定为物理 Y 快轴 / X 慢轴，请选择 Y 飞扫轴")
                self.btn_cap.setEnabled(True)
                self.btn_cap.setText("🔴 采集")
                return
            # 不能只依赖 spin_fly_period.valueChanged：参数载入/相机重连后
            # UI 可能显示 22 ms，但相机仍是默认 30 fps。扫描启动前先切到
            # 连续触发（软件触发下 FrameRate 上限和实际流式帧率不是一回事），
            # 再下发曝光/强制设置并核对实际帧周期。
            try:
                with self.camera_lock:
                    self.camera.set_trigger_mode("continuous")
            except Exception as exc:
                self.log_warning(f"飞扫切换连续模式失败: {exc}")
            try:
                fly_exposure_s = (
                    float(self.get_fly_scan_settings()["exposure_ms"]) / 1000.0
                )
                with self.camera_lock:
                    self.camera.set_ex_time(fly_exposure_s)
            except Exception as exc:
                self.log_warning(f"飞扫曝光下发失败: {exc}")
            try:
                min_period = float(self.camera.get_min_frame_period())
                requested = self._fly_frame_period()
                if min_period > 0 and requested < min_period * 0.98:
                    value_ms = math.ceil(min_period * 1000.0 * 100.0) / 100.0
                    self._set_fly_spin(self.spin_fly_period, value_ms)
                    self.log_warning(
                        f"帧周期 {requested * 1000:.2f} ms 短于相机连续模式"
                        f"最短值 {min_period * 1000:.2f} ms，已改为 {value_ms:.2f} ms"
                    )
            except Exception as exc:
                self.log_warning(f"读取相机最短帧周期失败: {exc}")
            self._apply_fly_period(apply_to_camera=True)
            self._verify_fly_period()
            try:
                self.scanner = self._build_fly_scanner()
            except Exception as exc:
                self.log_error(f"飞行扫描参数无效: {exc}")
                QMessageBox.warning(self, "飞行扫描", f"飞行扫描参数无效：{exc}")
                self.btn_cap.setEnabled(True)
                self.btn_cap.setText("🔴 采集")
                return
        else:
            self.preview_scan_path()
            if not getattr(self, 'scanner', None):
                self.log_error("扫描器未初始化")
                self.btn_cap.setEnabled(True)
                self.btn_cap.setText("🔴 采集")
                return

        # 每次扫描前都让用户决定是否重新采集暗场。
        # 尚无暗场时必须采集；已有暗场时选“否”即复用当前暗场。
        self._scan_dark_source = "none"
        self._scan_dark_tiff = ""
        dark_msg = QMessageBox(self)
        self._phase_mark("dark_dialog_open")
        dark_msg.setWindowTitle("暗场检查")
        if self.dark_frame is None:
            dark_msg.setText("尚未采集暗场，是否现在采集？")
        else:
            dark_msg.setText("是否重新采集当前环境的暗场？\n选择“否”将使用已有暗场。")
        dark_msg.setStandardButtons(
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        )

        btn_no = dark_msg.button(QMessageBox.StandardButton.No)
        if self.dark_frame is None:
            btn_no.setEnabled(False)
            btn_no.setText("No (已禁用)")

        dark_result = dark_msg.exec()
        self._phase_mark("dark_dialog_closed")
        if dark_result == QMessageBox.StandardButton.Yes:
            self._phase_mark("dark_capture_start")
            img_dark = self._read_fresh_camera_frame()
            self._phase_mark("dark_capture_end")
            if img_dark is None:
                self.log_error("暗场采集失败：无法获取图像")
                self.btn_cap.setEnabled(True)
                self.btn_cap.setText("采集")
                return
            img_dark = self.crop_image(img_dark)
            if img_dark is None:
                self.log_error("暗场采集失败：图像裁剪失败")
                self.btn_cap.setEnabled(True)
                self.btn_cap.setText("采集")
                return
            self.dark_frame = img_dark.astype(np.uint16)
            self.log_success("暗场采集完成")
            self._scan_dark_source = "captured_this_scan"
            self._dark_captured_utc = self._utc_now()
            self._dark_captured_this_scan = True
        elif dark_result != QMessageBox.StandardButton.No or self.dark_frame is None:
            self.log_info("采集已取消")
            self.btn_cap.setEnabled(True)  # 释放按钮
            self.btn_cap.setText("采集")
            return
        else:
            # 复用当前会话已有的暗场：记录来源，便于事后判断扣的是哪一份。
            self._scan_dark_source = "reused_session"
        
        if self.dark_frame is not None:
            confirm = QMessageBox.question(
                self, 
                "采集检查",        # <--- 这里是标题 (Title)
                "是否开始采集？",   # <--- 这里是内容 (Text)
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes
            )
            if confirm == QMessageBox.StandardButton.Yes:
                pass
            else:
                self.log_info("采集已取消")
                self.btn_cap.setEnabled(True)  # 释放按钮
                self.btn_cap.setText("采集")
                return

        # 4. 最终确认之后才决定写入方式：
        #    覆写 = 旧目录改名备份后新建；追加 = 先校验再续写；取消 = 不写任何数据。
        if not self._prepare_scan_target(fly_mode):
            self.btn_cap.setEnabled(True)
            self.btn_cap.setText("🔴 采集")
            return
        self._phase_mark("scan_target_ready")
        self._save_dark_tiff()

        self.current_scan_h5_name = "scandata.h5"
        target_h5 = os.path.join(self.save_dir, self.current_scan_h5_name)
        if self._session_mode == "new" and os.path.exists(target_h5):
            self.log_error(
                f"目标文件在启动前出现：{target_h5}；为避免追加到旧数据，已取消采集"
            )
            QMessageBox.critical(
                self,
                "无法新建",
                f"目标文件仍然存在，采集未启动：\n{target_h5}\n\n"
                "请关闭占用该文件的程序后重试。",
            )
            self.btn_cap.setEnabled(True)
            self.btn_cap.setText("🔴 采集")
            return

        # 本次扫描的写盘上下文：时间基准、台面绝对原点、逐帧 TIFF 计数
        self._scan_t0_mono = time.perf_counter()
        self._scan_frames_written = 0
        self._h5_write_failures = 0
        self._h5_write_error = ""
        self._frame_time_sources = set()
        self._session_owns_file = False
        self._close_scan_h5_handle()
        self._close_tiff_writer()
        self._close_scan_writer()
        self._tiff_frame_count = 0
        if fly_mode:
            # 飞扫：采集线程只入队，H5/TIFF 全部由写盘线程完成
            self._scan_writer = _ScanFrameWriter(self)
            self._scan_writer.start()
            self._tiff_writer = _AsyncTiffWriter()
            self._phase_mark("writer_threads_started")
        else:
            self._scan_writer = None
            self._tiff_writer = _AsyncTiffWriter()
        try:
            self._scan_origin_mm = (
                float(self.motion.get_position(0)),
                float(self.motion.get_position(1)),
            )
        except Exception:
            self._scan_origin_mm = None
        self.pos_ref = True

        exposure_val = self.exposure_spin.value()
        fly_settings = self.get_fly_scan_settings() if fly_mode else None
        if fly_mode:
            exposure_val = fly_settings["exposure_ms"]
            self._reset_fly_actual()
            self.log_info(
                f"开始飞行扫描：{fly_settings['axis']} 轴 "
                f"{fly_settings['speed_mm_s']:g} mm/s，曝光 {exposure_val:g} ms，"
                f"模糊 {fly_settings['blur_px']:.2f} px；"
                f"预计约 {self._fly_planned_total} 帧"
            )
        else:
            self.log_info(f"开始采集 {len(self.scanner.x)} 点... 数据将暂存内存")

        w, h, ox, oy = self._crop_params()
        crop_params_tuple = (w, h, ox, oy) # 打包成元组
        axis_mapping = (
            self.stage_widget.check_swap.isChecked(),
            self.stage_widget.check_inv_x.isChecked(),
            self.stage_widget.check_inv_y.isChecked(),
        )

        # === 【修改】 实例化 Worker 时传入参数 ===
        if fly_mode:
            worker_cls = PVTFlyScanWorker if fly_settings.get("pvt") else FlyScanWorker
            self._fly_path_mode = (
                "r2" if fly_settings.get("r2_case")
                else ("uniform_raster" if fly_settings.get("uniform_mode")
                      else ("pvt" if fly_settings.get("pvt") else "raster"))
            )
            self.worker = worker_cls(
                camera=self.camera,
                motion=self.motion,
                scanner=self.scanner,
                exposure_time_ms=exposure_val,
                crop_params=crop_params_tuple,
                dark_frame=self.dark_frame,
                axis_mapping=axis_mapping,
                fly_axis=0 if fly_settings["axis"] == "X" else 1,
                speed_mm_s=fly_settings["speed_mm_s"],
                pixel_size_mm=max(1e-6, float(self.spin_fly_pixel.value()) / 1000.0),
                frame_sink=getattr(self, "_scan_writer", None),
                preview_every=20,
                frame_period_ms=fly_settings["frame_period_ms"],
                r2_case=fly_settings.get("r2_case"),
                uniform_mode=fly_settings.get("uniform_mode", False),
                fast_range_mm=fly_settings.get("fast_range_mm", 0.0),
                slow_step_mm=fly_settings.get("slow_step_mm", 0.0),
                slow_steps=fly_settings.get("slow_steps", 0),
                accel_mm_s2=fly_settings.get("accel_mm_s2", 0.0),
                guard_mm=fly_settings.get("guard_mm", 0.0),
            )
        else:
            self.worker = ScanWorker(
                camera=self.camera,
                motion=self.motion,
                scanner=self.scanner,
                exposure_time_ms=exposure_val,
                crop_params=crop_params_tuple,  # <--- 传入这里
                dark_frame=self.dark_frame,
                axis_mapping=axis_mapping,
            )
        self.worker.update_signal.connect(self._update_scan_preview)
        self.worker.log_signal.connect(self._worker_log)
        self.worker.finished_signal.connect(self._scan_finished)
        if fly_mode:
            self._last_trace = None
            self.worker.trace_signal.connect(self._on_trace_ready)
            self.worker.preview_signal.connect(self._update_fly_preview_only)

        if not self._pause_live_preview_for_scan():
            self.btn_cap.setEnabled(True)
            self.btn_cap.setText("🔴 采集")
            self.log_error("无法停止实时取帧，扫描未启动")
            return
        try:
            self._sync_prepare_for_scan(fly_settings)
        except Exception as sync_exc:
            self._sync_state = None
            self._restore_live_preview_after_scan()
            self.btn_cap.setEnabled(True)
            self.btn_cap.setText("🔴 采集")
            self.log_error(f"同步采集准备失败，未启动扫描: {sync_exc}")
            return
        try:
            self.worker.start()
            self._phase_mark("worker_started")
        except Exception as e:
            state = getattr(self, "_sync_state", None) or {}
            latch = state.get("latch")
            if latch is not None:
                try:
                    latch.cleanup()
                except Exception:
                    pass
            self._sync_state = None
            timer = getattr(self, "_sync_status_timer", None)
            if timer is not None:
                timer.stop()
            self._restore_live_preview_after_scan()
            self.btn_cap.setEnabled(True)
            self.btn_cap.setText("🔴 采集")
            self.log_error(f"启动扫描线程失败: {e}")

    def _on_trace_ready(self, trace):
        """接收飞扫线程读回的位置轨迹，等扫描结束后写入 H5。"""
        self._last_trace = trace
        attrs = (trace or {}).get("attrs", {})
        if attrs.get("available"):
            self.log_info(
                f"位置轨迹: {attrs.get('n_samples')} 点 @ "
                f"{attrs.get('rate_hz', 0):.0f} Hz（{attrs.get('source')}）"
            )
        else:
            self.log_warning(f"位置轨迹不可用: {attrs.get('reason', 'unknown')}")

    def _write_position_trace(self, trace, origin_phys=None, max_frames=None):
        """把 /position_trace 写入本会话拥有的 scandata.h5。

        只写本会话创建/追加成功的文件；帧级数组按文件全长度对齐（前面的会话
        补 NaN），``frame_idx`` 用文件内全局帧号；若写盘只到 ``max_frames``，
        超出范围的采样标成 -1 并记 ``truncated``。
        """
        path = os.path.join(self.save_dir, self.current_scan_h5_name)
        if not getattr(self, "_session_owns_file", False):
            self.log_warning("目标文件不属于本会话，跳过位置轨迹写入")
            return
        if getattr(self, "_owned_file_key", None) != self._file_key(path):
            self.log_warning("目标文件身份已变化，跳过位置轨迹写入")
            return
        if not os.path.exists(path):
            return
        data = trace or {}
        attrs = data.get("attrs") or {
            "available": False,
            "reason": "trace not received",
        }
        float_keys = (
            "t_s", "x_mm", "y_mm", "x_cmd_mm", "y_cmd_mm",
            "raw_x_mm", "raw_y_mm", "raw_dev_um", "L_um",
        )
        frame_keys = (
            "frame_time_s", "frame_exposure_s", "t_detect_s",
            "stage_x_mm", "stage_y_mm",
        )
        sample_level = np.asarray(data.get("t_s", []), dtype=np.float64)
        n_samples = int(sample_level.size)
        try:
            with h5py.File(path, "r+") as f:
                if self._handle_key(f) != getattr(self, "_owned_file_key", None):
                    self.log_warning("目标文件在打开时已被替换，跳过位置轨迹写入")
                    return
                if "position_trace" in f:
                    existing = f["position_trace"]
                    if "t_s" in existing and existing["t_s"].shape[0] > 0:
                        self.log_warning(
                            "文件已有位置轨迹，本次不覆盖（如为追加飞扫请改用新目录）"
                        )
                        return
                    del f["position_trace"]
                total_frames = int(f["data"].shape[0]) if "data" in f else 0
                if max_frames is not None:
                    total_frames = min(total_frames, int(max_frames))
                base = int(getattr(self, "_session_frame_start", 0))

                group = f.create_group("position_trace")
                for key in float_keys:
                    values = np.asarray(data.get(key, []), dtype=np.float64)
                    if values.size and n_samples and values.size != n_samples:
                        values = values[:n_samples]
                    group.create_dataset(key, data=values)
                group.create_dataset(
                    "exposure",
                    data=np.asarray(data.get("exposure", []), dtype=np.uint8),
                )

                # 采样级 frame_idx → 文件内全局帧号；超出已写帧的采样标 -1
                raw_idx = np.asarray(data.get("frame_idx", []), dtype=np.int32)
                global_idx = np.where(raw_idx >= 0, raw_idx + base, -1).astype(np.int32)
                dropped = 0
                if max_frames is not None:
                    over = global_idx >= int(max_frames)
                    dropped = int(np.count_nonzero(over))
                    global_idx[over] = -1
                group.create_dataset("frame_idx", data=global_idx)
                self._set_attr(group, "frame_index_scope", "file")
                self._set_attr(group, "frame_index_base", base)

                # 帧级数组按文件全长度对齐：本段之前的帧补 NaN
                for key in frame_keys:
                    values = np.asarray(data.get(key, []), dtype=np.float64)
                    aligned = np.full(total_frames, np.nan, dtype=np.float64)
                    end = min(total_frames, base + int(values.size))
                    if end > base:
                        aligned[base:end] = values[: end - base]
                    group.create_dataset(key, data=aligned)

                # 用 Gathering 的实际位置回填 /x、/y：飞扫 worker 不再每帧
                # 做 XPS 回读，H5 里的近似位置在这里被真实轨迹替换。
                try:
                    worker = getattr(self, "worker", None)
                    stage_x = np.asarray(data.get("stage_x_mm", []), dtype=np.float64)
                    stage_y = np.asarray(data.get("stage_y_mm", []), dtype=np.float64)
                    if (
                        worker is not None
                        and stage_x.size
                        and stage_y.size == stage_x.size
                        and "x" in f and "y" in f
                    ):
                        wx = int(worker._x_axis)
                        wy = int(worker._y_axis)
                        ox, oy = worker._origin_phys[wx], worker._origin_phys[wy]
                        inv_x = -1.0 if getattr(worker, "inv_x", False) else 1.0
                        inv_y = -1.0 if getattr(worker, "inv_y", False) else 1.0
                        lx = (stage_x - ox) * inv_x
                        ly = (stage_y - oy) * inv_y
                        lx = lx - (lx[np.isfinite(lx)][0] if np.isfinite(lx).any() else 0.0)
                        ly = ly - (ly[np.isfinite(ly)][0] if np.isfinite(ly).any() else 0.0)
                        for arr in (lx, ly):
                            good = np.isfinite(arr)
                            if not good.all() and good.any():
                                idx = np.arange(arr.size)
                                arr[~good] = np.interp(idx[~good], idx[good], arr[good])
                        end = min(total_frames, base + lx.size)
                        if end > base:
                            f["x"][base:end] = lx[: end - base]
                            f["y"][base:end] = ly[: end - base]
                except Exception as exc:  # noqa: BLE001
                    self.log_warning(f"轨迹回填 /x、/y 失败: {exc}")

                group.create_dataset(
                    "end_frame",
                    data=self._derive_end_flags(data),
                )
                for key, value in attrs.items():
                    if isinstance(value, str):
                        group.attrs.create(
                            key, value, dtype=h5py.string_dtype(encoding="utf-8")
                        )
                    else:
                        group.attrs[key] = value
                self._set_attr(group, "frame_count_written", int(total_frames))
                self._set_attr(
                    group, "truncated",
                    bool(attrs.get("truncated")) or dropped > 0,
                )

                # 根属性：计划值 vs 实测值，以及扫描起点绝对坐标
                f.attrs["fly_frame_period_ms_plan"] = float(
                    self.spin_fly_period.value()
                )
                f.attrs["fly_spacing_mm_plan"] = float(
                    self.spin_fly_spacing.value()
                )
                period = attrs.get("frame_period_median_s")
                if period is not None and np.isfinite(period):
                    f.attrs["frame_period_median_measured_ms"] = float(period) * 1000.0
                spacing = attrs.get("spacing_cruise_measured_mm")
                if spacing is not None and np.isfinite(spacing):
                    f.attrs["spacing_cruise_measured_mm"] = float(spacing)
                if attrs.get("median_window_L_um") is not None:
                    f.attrs["median_window_L_um"] = float(
                        attrs["median_window_L_um"]
                    )
                # 窗口统计不可用时把原因带出来，避免只看到一个 NaN
                note = str(attrs.get("window_stats_note", "") or "")
                f.attrs["fly_trace_window_stats_note"] = note
                if attrs.get("window_stats_valid_frames") is not None:
                    f.attrs["fly_trace_window_stats_frames"] = int(
                        attrs["window_stats_valid_frames"]
                    )
                f.attrs["frame_time_src"] = str(
                    attrs.get("frame_time_src", "") or "unavailable"
                )
                f.attrs["frame_pos_source"] = str(attrs.get("frame_pos_source", ""))
                f.attrs["raw_pos_median_um"] = float(
                    attrs.get("raw_pos_median_um", float("nan"))
                )
                f.attrs["raw_pos_p95_um"] = float(
                    attrs.get("raw_pos_p95_um", float("nan"))
                )
                f.attrs["clock_offset_s"] = float(
                    attrs.get("clock_offset_s", float("nan"))
                )
                # 轨迹可用性、时间基准与帧对应关系（不可用时写明原因）
                available = bool(attrs.get("available"))
                f.attrs["fly_trace_available"] = 1 if available else 0
                f.attrs["fly_trace_source"] = str(attrs.get("source", "none"))
                f.attrs["fly_trace_reason"] = (
                    "" if available else str(attrs.get("reason", "trace not available"))
                )
                f.attrs["fly_trace_rate_hz"] = float(attrs.get("rate_hz", 0.0) or 0.0)
                f.attrs["fly_trace_samples"] = int(attrs.get("n_samples", 0) or 0)
                f.attrs["fly_trace_time_base"] = str(
                    attrs.get("frame_time_src", "") or "unavailable"
                )
                f.attrs["fly_trace_exposure_window"] = str(
                    attrs.get("window_note", "") or ""
                )
                f.attrs["fly_frame_position_source"] = str(
                    attrs.get("frame_pos_source", "") or "unavailable"
                )
                # 帧对应：frame_idx 指向已写出的帧号，最大索引应小于帧数
                valid_idx = global_idx[global_idx >= 0]
                if valid_idx.size:
                    f.attrs["fly_trace_frame_max_idx"] = int(valid_idx.max())
                    f.attrs["fly_trace_covers_frames"] = (
                        1 if int(valid_idx.max()) < total_frames else 0
                    )
                else:
                    f.attrs["fly_trace_covers_frames"] = 0
                f.attrs["fly_trace_frame_base"] = base
                if origin_phys:
                    xs = [v for k, v in origin_phys.items() if k == 0]
                    ys = [v for k, v in origin_phys.items() if k == 1]
                    if xs:
                        f.attrs["x0_stage_mm"] = float(xs[0])
                    if ys:
                        f.attrs["y0_stage_mm"] = float(ys[0])
            self.log_info(
                f"位置轨迹已写入 /position_trace（{attrs.get('n_samples', 0)} 点，"
                f"帧时刻={attrs.get('frame_time_src')}，"
                f"巡航 L={attrs.get('median_window_L_cruise_um', float('nan')):.2f} µm，"
                f"原始记录位置偏差中位 {attrs.get('raw_pos_median_um', float('nan')):.2f} µm）"
            )
        except Exception as exc:
            self.log_warning(f"位置轨迹写入失败（不影响数据）: {exc}")

    @staticmethod
    def _derive_end_flags(data):
        """端点帧标记：始终由 L_um 推导，保证与 L 数据集一致。"""
        L = np.asarray(data.get("L_um", []), dtype=np.float64)
        if L.size == 0:
            return np.empty(0, dtype=np.uint8)
        finite = L[np.isfinite(L) & (L > 0)]
        ref = float(np.nanpercentile(finite, 75)) if finite.size else 0.0
        threshold = max(8.0, 0.85 * ref)
        return ((L < threshold) | ~np.isfinite(L)).astype(np.uint8)

    def _worker_log(self, msg, level):
        """
        处理子线程发来的日志信号
        ScanWorker.log_signal -> (msg, level)
        """
        if level == "error":
            self.log_error(msg)
        elif level == "warning":
            self.log_warning(msg)
        elif level == "success":
            self.log_success(msg)
        else:
            self.log_info(msg)

    # ---------------- 采集参数：写入 H5 / 从 H5 载入 ----------------
    def _collect_acquisition_params(self, kind="scan"):
        """收集当前采集参数，写入 H5 属性并用于“载入参数”。

        kind: ``scan``（逐点/飞扫）或 ``manual``（手动单帧 CMI）。
        旧字段名与含义保持不变，新增语义字段见 ``_semantic_attrs``。
        """
        try:
            range_x = float(self.scan_range_x.text())
            range_y = float(self.scan_range_y.text())
            step = float(self.scan_step.text())
        except (TypeError, ValueError):
            range_x = range_y = step = 0.0
        try:
            fly_range_x = float(self.fly_fast_range.text() or 0.0)
            fly_step = float(self.fly_slow_step.text() or 0.0)
            fly_slow_steps = int(self.fly_slow_steps.value())
            if self.combo_fly_axis.currentText().startswith("X"):
                fly_range_x, fly_range_y = fly_range_x, fly_step * fly_slow_steps
            else:
                fly_range_y, fly_range_x = fly_range_x, fly_step * fly_slow_steps
        except (TypeError, ValueError):
            fly_range_x = fly_range_y = fly_step = 0.0
            fly_slow_steps = 0
        try:
            roi_w = int(self.roi_w.text())
            roi_h = int(self.roi_h.text())
            off_x = int(self.off_x.text())
            off_y = int(self.off_y.text())
        except (TypeError, ValueError):
            roi_w = roi_h = off_x = off_y = 0

        fly_mode = bool(getattr(self, "_scan_is_fly", False)) and kind == "scan"
        scan_mode_id = {"矩形": 1, "圆形": 2, "螺旋": 3}.get(
            self.combo_scan_mode.currentText(), 0
        )
        exposure_ms = (
            float(self.get_fly_scan_settings()["exposure_ms"])
            if fly_mode
            else float(self.exposure_spin.value())
        )
        pixel_mm = max(1e-6, float(self.spin_fly_pixel.value()) / 1000.0)
        params = {
            "software": SOFTWARE_NAME,
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "wavelength": [float(self.wavelength_spin.text())],
            "pixel_size": [pixel_mm],
            "pixel_size_um": [pixel_mm * 1000.0],
            "exposure_time": [exposure_ms],
            "scan_method": self.combo_scan_mode.currentText(),
            "scan_method_id": [scan_mode_id],
            "acquisition": "飞行扫描" if fly_mode else "逐点扫描",
            "acquisition_id": [1 if fly_mode else 0],
            "scan_range": [range_x, range_y],
            "scan_step": [step],
            "fly_range": [fly_range_x, fly_range_y],
            "fly_step": [fly_step],
            "detector_size": [roi_w, roi_h],
            "offset_x": [off_x],
            "offset_y": [off_y],
            "sampling": self.combo_sampling.currentText(),
            "bit_depth": [int(getattr(self, "bit_depth", 16))],
            # 旧字段：采集端是否执行过暗场扣除。手动单帧用 cmi_dark，不能用扫描暗场。
            "has_dark": bool(
                (self.cmi_dark if kind == "manual" else self.dark_frame) is not None
            ),
        }
        # 软硬结合 ROI 的实际几何，便于事后确认图像对应传感器的哪一块
        hw_info = getattr(self, "_hw_roi_info", None)
        if hw_info:
            params.update({
                "hw_roi_size": [hw_info["width"], hw_info["height"]],
                "hw_roi_offset": [hw_info["x0"], hw_info["y0"]],
                "sw_crop_offset": [hw_info["sw_off_x"], hw_info["sw_off_y"]],
                "roi_steps": [hw_info["step_x"], hw_info["step_y"]],
            })
        if self.camera is not None:
            params["camera"] = type(self.camera).__name__
            serial = getattr(self.camera, "serial_number", None)
            if serial:
                params["camera_serial"] = str(serial)
            get_rate = getattr(self.camera, "get_readout_rate", None)
            if callable(get_rate):
                try:
                    rate = str(get_rate() or "")
                    if rate:
                        params["camera_readout_rate"] = rate
                except Exception:
                    pass
            get_mode = getattr(self.camera, "get_readout_mode", None)
            if callable(get_mode):
                try:
                    mode = str(get_mode() or "")
                    if mode:
                        params["camera_readout_mode"] = mode
                except Exception:
                    pass
        if self.motion is not None and hasattr(self.motion, "axis_accel"):
            logical_axis = 0 if self.combo_fly_axis.currentText().startswith("X") else 1
            axis = self._physical_axis_for_logical(logical_axis)
            try:
                accel = self.motion.axis_accel(axis)
            except Exception:
                accel = None
            if accel:
                params["stage_accel_mm_s2"] = [float(accel)]
        # 飞扫页参数始终记录，方便换机器/复现时一并载入
        fly = self.get_fly_scan_settings()
        params.update({
            "fly_axis": fly["axis"],
            "fly_mode": fly["mode"],
            "fly_known": self.combo_fly_known.currentText(),
            "fly_speed_mm_s": [float(fly["speed_mm_s"])],
            "fly_exposure_ms": [float(fly["exposure_ms"])],
            "fly_blur_px": [float(fly["blur_px"])],
            "fly_spacing_mm": [float(fly["spacing_mm"])],
            "fly_frame_period_ms": [float(fly["frame_period_ms"])],
            "fly_pixel_size_um": [float(fly["pixel_size_mm"]) * 1000.0],
            "fly_path_mode": (
                "r2" if fly.get("r2_case")
                else ("uniform_raster" if fly.get("uniform_mode")
                      else ("controller_pvt" if fly.get("pvt") else "raster"))
            ),
        })
        if fly.get("r2_case"):
            params["fly_r2_case"] = str(fly["r2_case"])
            params["fly_r2_source"] = "preverified_controller_trajectory"
        params.update({
            "fly_fast_range_mm": [float(fly.get("fast_range_mm", 0.0))],
            "fly_slow_step_mm": [float(fly.get("slow_step_mm", 0.0))],
            "fly_slow_steps": [int(fly.get("slow_steps", 0))],
            "fly_uniform_mode": bool(fly.get("uniform_mode", False)),
            "fly_accel_mm_s2": [float(fly.get("accel_mm_s2", 0.0))],
            "fly_guard_mm": [float(fly.get("guard_mm", 0.0))],
        })
        # 语义补充：单位、来源、处理状态、坐标/时间约定（旧字段保持不变）
        params.update(self._semantic_attrs(kind))
        if kind == "scan":
            params["fly_planned_frames"] = [int(self._expected_scan_frames())]
            params["fly_position_source"] = "measured_stage_readout"
        return params

    # ---------------- 语义元数据（v1.3.0 新增，均为增量字段） ----------------
    def _semantic_attrs(self, kind="scan"):
        """把“这些数值是什么、从哪来、什么单位”写清楚。"""
        if kind == "manual":
            mode, axes, leading = "manual_single_frame", "y,x", 0
        elif getattr(self, "_scan_is_fly", False):
            mode, axes, leading = "fly_scan", "frame,y,x", 1
        else:
            mode, axes, leading = "point_scan", "frame,y,x", 1
        attrs = {
            "software_version": APP_VERSION,
            "acquisition_mode": mode,
            "intensity_axes": axes,
            "intensity_leading_dim": leading,
            "intensity_unit": "adu",
            "intensity_dtype": "uint16",
            "wavelength_unit": "nm",
            "exposure_time_unit": "ms",
            "frame_id_source": "generated_sequential",
            "time_base": "host_monotonic",
            "frame_time_unit": "s",
            "frame_time_origin": "scan_start",
            "exposure_time_definition": (
                "frame_time_s = host time when the frame was read out "
                "(end of that frame's exposure window)"
            ),
        }
        attrs.update(self._pixel_provenance())
        attrs.update(self._processing_attrs(kind))
        attrs.update(self._position_attrs(kind))
        return attrs

    def _pixel_provenance(self):
        """相机物理像元、飞扫计算用像元、物面标定分开记录，并带来源。"""
        out = {}
        camera = getattr(self, "camera", None)
        cam_um = getattr(camera, "pixel_size_um", None)
        cam_src = getattr(camera, "pixel_size_source", "") or "unknown"
        if cam_um:
            out["camera_pixel_size_um"] = float(cam_um)
            out["camera_pixel_size_source"] = f"camera:{cam_src}"
        else:
            out["camera_pixel_size_source"] = "unknown"
        try:
            fly_um = float(self.spin_fly_pixel.value())
        except Exception:  # noqa: BLE001
            fly_um = float("nan")
        out["fly_calc_pixel_size_um"] = fly_um
        out["fly_calc_pixel_size_source"] = "gui_fly_pixel_setting"
        out["legacy_pixel_size_note"] = (
            "pixel_size/pixel_size_um keep the fly-scan calculation value"
        )
        obj_um = self._object_pixel_size_um()
        if obj_um is not None:
            out["object_pixel_size_um"] = obj_um
            out["object_pixel_size_source"] = "user_input"
        return out

    def _object_pixel_size_um(self):
        """可选的物面像元（µm）；未填则省略，不用 0 冒充未知。"""
        widget = getattr(self, "edit_object_pixel", None)
        if widget is None:
            return None
        text = widget.text().strip()
        if not text:
            return None
        try:
            value = float(text)
        except ValueError:
            self.log_warning(f"物面像元不是数字，已忽略: {text!r}")
            return None
        if not (0.001 <= value <= 1000.0):
            self.log_warning(f"物面像元超出范围，已忽略: {value}")
            return None
        return value

    def _processing_attrs(self, kind="scan"):
        """按实际写出的数组标记处理状态，并记录用的是哪个暗场。"""
        if kind == "manual":
            dark = getattr(self, "cmi_dark", None)
            dark_src = getattr(self, "_manual_dark_source", "none")
            dark_tiff = getattr(self, "_manual_dark_tiff", "")
        else:
            dark = getattr(self, "dark_frame", None)
            dark_src = getattr(self, "_scan_dark_source", "none")
            dark_tiff = getattr(self, "_scan_dark_tiff", "")
        state = "dark_subtracted_clipped" if dark is not None else "raw"
        out = {
            "processing_state": state,
            "processing_state_source": "capture_branch",
            "has_dark": bool(dark is not None),
            # 给外部读取端（MATLAB ptycho_load_scan_h5）一个明确标记：
            # /data 是否已经扣过暗，避免再次扣暗。
            "dark_subtracted": int(dark is not None),
            "data_semantics": (
                "dark-subtracted_clipped" if dark is not None else "raw"
            ),
            "dark_source": dark_src if dark is not None else "none",
        }
        if kind != "manual":
            # 逐帧 TIFF 现在保存扣暗前、裁剪后的原始帧，和 H5 的
            # processing_state 无关；显式标记 raw 便于读取端判断。
            out["tiff_frames_state"] = "raw"
        if dark is not None:
            out["dark_shape"] = [int(dark.shape[0]), int(dark.shape[1])]
            if dark_tiff:
                out["dark_tiff_path"] = str(dark_tiff)
            stamp = getattr(self, "_dark_captured_utc", None)
            if stamp:
                out["dark_captured_utc"] = str(stamp)
        return out

    def _position_attrs(self, kind="scan"):
        """/x、/y 的单位、原点与逻辑坐标系（单帧没有位置）。"""
        if kind == "manual":
            return {
                "position_unit": "mm",
                "position_columns": "x,y",
                "position_coordinate_frame": "not_applicable_single_frame",
            }
        swap = int(self.stage_widget.check_swap.isChecked())
        inv_x = int(self.stage_widget.check_inv_x.isChecked())
        inv_y = int(self.stage_widget.check_inv_y.isChecked())
        out = {
            "position_unit": "mm",
            "position_columns": "x,y",
            "position_coordinate_frame": "logical_scan_xy",
            "position_origin": "first_frame",
            "position_axis_mapping": (
                f"swap_xy={swap},invert_x={inv_x},invert_y={inv_y}"
            ),
        }
        origin = getattr(self, "_scan_origin_mm", None)
        if origin is not None:
            out["stage_origin_x_mm"] = float(origin[0])
            out["stage_origin_y_mm"] = float(origin[1])
        return out

    def _expected_scan_frames(self):
        """本次扫描计划帧数（逐点用扫描点；飞扫用计划帧数）。"""
        if getattr(self, "_scan_is_fly", False):
            return int(getattr(self, "_fly_planned_total", 0) or 0)
        scanner = getattr(self, "scanner", None)
        return len(getattr(scanner, "x", []) or [])

    def _save_raw_frames_enabled(self):
        """是否逐帧保存 raw_data/scan_###.tif（界面可关，默认开以兼容旧行为）。"""
        widget = getattr(self, "chk_save_raw_frames", None)
        if widget is None:
            return True
        return bool(widget.isChecked())

    def _write_scan_attrs(self, f, kind="scan"):
        """把采集参数写进 HDF5 属性（字符串按 UTF-8 字节数组保存）。"""
        try:
            params = self._collect_acquisition_params(kind)
        except Exception as exc:
            self.log_warning(f"采集参数写入失败: {exc}")
            return
        # 写盘状态：扫描先标 in_progress，结束时由 _finalize_scan_h5 改写；
        # 手动单帧一次写完整份数据，直接标 completed。
        if kind == "manual":
            params.update({
                "scan_status": "completed",
                "frame_count": 1,
                "frame_count_expected": 1,
                "scan_finished_utc": params.get("timestamp", ""),
                "length_check": "ok",
            })
        else:
            params.update({
                "scan_status": "in_progress",
                "frame_count_expected": self._expected_scan_frames(),
                "tiff_frames_enabled": bool(self._save_raw_frames_enabled()),
                "scan_started_utc": self._scan_started_utc or self._utc_now(),
                "session_index": int(getattr(self, "_session_index", 0)),
                "session_frame_start": int(getattr(self, "_session_frame_start", 0)),
                "session_mode": str(getattr(self, "_session_mode", "new")),
            })
            if getattr(self, "_scan_backup_path", ""):
                params["scan_backup_path"] = str(self._scan_backup_path)
        for key, value in params.items():
            try:
                if isinstance(value, bool):
                    f.attrs[key] = np.bool_(value)
                elif isinstance(value, str):
                    # 变长 UTF-8 字符串：MATLAB h5read 能正确解码，不会出现乱码
                    f.attrs.create(
                        key, value, dtype=h5py.string_dtype(encoding="utf-8")
                    )
                elif isinstance(value, (list, tuple)):
                    f.attrs[key] = np.array(value, dtype=np.float64)
                else:
                    f.attrs[key] = value
            except Exception as exc:
                self.log_warning(f"写入属性 {key} 失败: {exc}")

    @staticmethod
    def _h5_attr_value(f, key):
        """读取 H5 属性的第一个值（兼容字符串/数组/标量）。"""
        if key not in f.attrs:
            return None
        value = np.ravel(f.attrs.get(key))
        if value.size == 0:
            return None
        item = value[0]
        if isinstance(item, (bytes, np.bytes_)):
            return bytes(item).decode("utf-8", "ignore")
        if isinstance(item, np.generic):
            return item.item()
        return item

    def load_params_from_h5(self):
        """选择一份 scandata.h5，把采集参数回填到界面。"""
        path, _ = QFileDialog.getOpenFileName(
            self,
            "选择包含采集参数的 H5",
            self.save_dir or "",
            "HDF5 (*.h5 *.hdf5);;所有文件 (*)",
        )
        if not path:
            return
        try:
            with h5py.File(path, "r") as f:
                params = {
                    key: self._h5_attr_value(f, key)
                    for key in (
                        "wavelength", "exposure_time", "scan_method",
                        "acquisition", "scan_step",
                        "offset_x", "offset_y", "sampling", "fly_axis",
                        "fly_speed_mm_s", "fly_blur_px", "fly_exposure_ms",
                        "fly_spacing_mm", "fly_frame_period_ms",
                        "fly_pixel_size_um", "pixel_size_um",
                        "fly_mode", "fly_known",
                        "fly_fast_range_mm", "fly_slow_step_mm", "fly_slow_steps",
                        "fly_uniform_mode", "fly_accel_mm_s2", "fly_guard_mm",
                    )
                }
                ranges = np.ravel(f.attrs.get("scan_range"))
                if ranges.size >= 2:
                    params["scan_range_x"] = float(ranges[0])
                    params["scan_range_y"] = float(ranges[1])
                detector = np.ravel(f.attrs.get("detector_size"))
                if detector.size >= 2:
                    params["roi_w"] = int(detector[0])
                    params["roi_h"] = int(detector[1])
                fly_range = np.ravel(f.attrs.get("fly_range"))
                if fly_range.size >= 2:
                    params["fly_range_x"] = float(fly_range[0])
                    params["fly_range_y"] = float(fly_range[1])
                fly_step_vals = np.ravel(f.attrs.get("fly_step"))
                if fly_step_vals.size >= 1:
                    params["fly_step"] = float(fly_step_vals[0])
                # 新字段缺失时由旧 range/step 迁移：快轴取原飞扫轴范围，
                # 慢轴用原 cross 范围 / 步长推出步数。
                if params.get("fly_fast_range_mm") is None:
                    fly_axis_txt = str(params.get("fly_axis") or "Y")
                    if fly_axis_txt.startswith("X"):
                        params["fly_fast_range_mm"] = params.get("fly_range_x")
                        slow_span = params.get("fly_range_y")
                    else:
                        params["fly_fast_range_mm"] = params.get("fly_range_y")
                        slow_span = params.get("fly_range_x")
                    if params.get("fly_slow_step_mm") is None:
                        params["fly_slow_step_mm"] = params.get("fly_step")
                    if params.get("fly_slow_steps") is None and slow_span and params.get("fly_step"):
                        params["fly_slow_steps"] = max(
                            1, int(round(float(slow_span) / float(params["fly_step"])))
                        )
        except Exception as exc:
            QMessageBox.warning(self, "载入失败", f"无法读取 {os.path.basename(path)}：\n{exc}")
            return

        applied = []

        def set_text(widget, value, label=None):
            if value is not None:
                widget.setText(f"{float(value):g}")
                if label:
                    applied.append(label)

        if params["wavelength"] is not None:
            self.wavelength_spin.setText(f"{float(params['wavelength']):g}")
            applied.append("波长")
        if params["exposure_time"] is not None:
            self.exposure_spin.setValue(float(params["exposure_time"]))
            applied.append("曝光")
        if params.get("roi_w") is not None and params.get("roi_h") is not None:
            self.roi_w.setText(str(params["roi_w"]))
            self.roi_h.setText(str(params["roi_h"]))
            applied.append("ROI")
        if params["offset_x"] is not None:
            self.off_x.setText(str(int(params["offset_x"])))
            applied.append("偏移")
        if params["offset_y"] is not None:
            self.off_y.setText(str(int(params["offset_y"])))
        set_text(self.scan_range_x, params.get("scan_range_x"), "范围")
        set_text(self.scan_range_y, params.get("scan_range_y"))
        set_text(self.scan_step, params.get("scan_step"), "步长")
        set_text(self.fly_fast_range, params.get("fly_fast_range_mm"), "快轴范围")
        set_text(self.fly_slow_step, params.get("fly_slow_step_mm"), "慢轴步长")
        if params.get("fly_slow_steps") is not None:
            try:
                self.fly_slow_steps.setValue(int(params["fly_slow_steps"]))
                applied.append("慢轴步数")
            except Exception:
                pass
        if params.get("fly_accel_mm_s2") is not None:
            try:
                self.spin_fly_accel.setValue(float(params["fly_accel_mm_s2"]))
                applied.append("飞扫加速度")
            except Exception:
                pass
        if params.get("fly_guard_mm") is not None:
            try:
                self.spin_fly_guard.setValue(float(params["fly_guard_mm"]))
                applied.append("保护段")
            except Exception:
                pass
        if params["scan_method"]:
            text = str(params["scan_method"])
            if self.combo_scan_mode.findText(text) >= 0:
                self.combo_scan_mode.setCurrentText(text)
                applied.append("扫描模式")
        if params["acquisition"]:
            text = str(params["acquisition"])
            if self.combo_acq_mode.findText(text) >= 0:
                self.combo_acq_mode.setCurrentText(text)
                applied.append("采集方式")
        if params["sampling"]:
            text = str(params["sampling"])
            if self.combo_sampling.findText(text) >= 0:
                self.combo_sampling.setCurrentText(text)
        if params["fly_axis"]:
            axis = str(params["fly_axis"]).upper()
            for i in range(self.combo_fly_axis.count()):
                if self.combo_fly_axis.itemText(i).startswith(axis):
                    self.combo_fly_axis.setCurrentIndex(i)
                    self._fly_axis_user_set = True
                    applied.append("飞扫轴")
                    break
        fly_mode_text = str(params.get("fly_mode") or "")
        fly_known_text = str(params.get("fly_known") or fly_mode_text)
        if fly_mode_text.startswith("反算"):
            self.combo_fly_mode.setCurrentText("反算：模糊+其一 → 另一项")
            if "已知帧距" in fly_known_text:
                self.combo_fly_known.setCurrentText("已知帧距 → 算速度")
            elif "已知曝光" in fly_known_text:
                self.combo_fly_known.setCurrentText("已知曝光 → 算速度")
            else:
                self.combo_fly_known.setCurrentText("已知速度 → 算曝光")
        elif fly_mode_text.startswith("常规"):
            self.combo_fly_mode.setCurrentText("常规：速度+曝光 → 模糊")
        if params["fly_speed_mm_s"] is not None:
            self.spin_fly_speed.setValue(float(params["fly_speed_mm_s"]))
            applied.append("飞扫速度")
        if params["fly_blur_px"] is not None:
            self.spin_fly_blur.setValue(float(params["fly_blur_px"]))
        if params["fly_exposure_ms"] is not None:
            self.spin_fly_exposure.setValue(float(params["fly_exposure_ms"]))
        if params.get("fly_spacing_mm") is not None:
            self.spin_fly_spacing.setValue(float(params["fly_spacing_mm"]))
        if params.get("fly_frame_period_ms") is not None:
            self.spin_fly_period.setValue(float(params["fly_frame_period_ms"]))
        pixel_um = params.get("fly_pixel_size_um")
        if pixel_um is None and params.get("pixel_size_um") is not None:
            pixel_um = float(params["pixel_size_um"])
        if pixel_um is not None:
            self.spin_fly_pixel.setValue(float(pixel_um))

        self._update_fly_calc()
        self._update_fly_plan()
        self._draw_fly_preview()
        # 载入的 ROI/偏移要真正下发（setText 不会触发 editingFinished）
        self._apply_hardware_roi(quiet=True)
        self.lbl_params_file.setText(os.path.basename(path))
        self.log_success(
            f"已从 {os.path.basename(path)} 载入采集参数"
            + (f"（{', '.join(str(a) for a in applied)}）" if applied else "")
        )

    def _update_fly_preview_only(self, img_data, cur_x, cur_y, idx, frame_host=None):
        """飞扫轻量预览：每 5 帧一次，不写盘。"""
        now = time.monotonic()
        last = getattr(self, "_last_fly_preview_mono", 0.0)
        if now - last >= 0.08:
            self._last_fly_preview_mono = now
            self.image_view.update_image(
                self._apply_log_display(img_data),
                show_mask=self.chk_mask.isChecked(),
                bit_depth=self.bit_depth,
                diameter_px=self.spin_circle_diameter.value(),
                raw_image=img_data,
            )
        self._update_fly_actual(cur_x, cur_y, frame_index=int(idx) + 1)

    def _update_scan_preview(
        self, img_data, cur_x, cur_y, idx, frame_host=None, raw_img=None
    ):
        """处理子线程发来的图像更新信号。

        ``img_data`` 是 H5 保存的扣暗后数组；``raw_img`` 是扣暗前、裁剪后的
        原始帧，仅用于逐帧 TIFF。旧调用/旧 worker 没有 raw_img 时回退为
        img_data，保持兼容。

        ``frame_host`` 是 worker 实际读到该帧时的 perf_counter 时刻；缺失时
        回退为写盘时刻（并在 H5 里标成 ``write_side``）。
        """
        if getattr(self, "_scan_is_fly", False):
            writer = getattr(self, "_scan_writer", None)
            if writer is not None:
                if not writer.submit(
                    img_data, raw_img, cur_x, cur_y, idx, frame_host
                ):
                    self.log_warning("飞扫写盘队列已满，本帧未提交")
                now = time.monotonic()
                last = getattr(self, "_last_fly_preview_mono", 0.0)
                if now - last >= 0.08:  # 飞扫预览限到约 12 fps
                    self._last_fly_preview_mono = now
                    self.image_view.update_image(
                        self._apply_log_display(img_data),
                        show_mask=self.chk_mask.isChecked(),
                        bit_depth=self.bit_depth,
                        diameter_px=self.spin_circle_diameter.value(),
                        raw_image=img_data,
                    )
                self._update_fly_actual(cur_x, cur_y)
                return

        show_mask = self.chk_mask.isChecked()
        self.image_view.update_image(
            self._apply_log_display(img_data),
            show_mask=show_mask,
            bit_depth=self.bit_depth,
            diameter_px=self.spin_circle_diameter.value(),
            raw_image=img_data,
        )

        # 先写 H5：只有这一帧真正提交成功，才写对应的 TIFF。
        # 目标文件被抢占（独占创建失败）时既不改 H5，也不产生 TIFF。
        ok = self._write_scan_to_h5(img_data, cur_x, cur_y, frame_host=frame_host)

        global_index = int(getattr(self, "_session_frame_start", 0)) + int(idx)
        if ok and self._save_raw_frames_enabled():
            raw_data_dir = os.path.join(self.save_dir, "raw_data")
            if not os.path.exists(raw_data_dir):
                os.makedirs(raw_data_dir)
            path = os.path.join(raw_data_dir, f"scan_{global_index:03d}.tif")
            if os.path.exists(path) and not getattr(self, "_session_owns_file", False):
                self.log_warning(f"TIFF 已存在且不属于本会话，跳过: {path}")
            else:
                try:
                    tiff_data = raw_img if raw_img is not None else img_data
                    if getattr(tiff_data, "shape", None) != getattr(
                        img_data, "shape", None
                    ):
                        tiff_data = img_data
                    writer = getattr(self, "_tiff_writer", None)
                    if writer is None:
                        writer = _AsyncTiffWriter()
                        self._tiff_writer = writer
                    if writer.submit(path, tiff_data, self.bit_depth):
                        self._tiff_frame_count = int(
                            getattr(self, "_tiff_frame_count", 0)
                        ) + 1
                except Exception as e:
                    self.log_warning(f"单帧 TIFF 入队失败（不影响 H5）: {e}")

        if getattr(self, "_scan_is_fly", False):
            self._update_fly_actual(cur_x, cur_y)

    def _write_phase_timeline(self):
        try:
            path = os.path.join(self.save_dir, self.current_scan_h5_name)
            if not os.path.exists(path):
                return
            marks = list(getattr(self, "_phase_marks", []))
            if not marks:
                return
            t0 = marks[0]["t"]
            payload = {
                "t0_perf_counter": t0,
                "marks": [
                    {
                        "phase": m["phase"],
                        "ms": (m["t"] - t0) * 1e3,
                        "thread": m.get("thread", ""),
                    }
                    for m in marks
                ],
                "line_events": list(
                    getattr(getattr(self, "worker", None), "line_events", []) or []
                ),
                "worker_phase_events": list(
                    getattr(getattr(self, "worker", None), "phase_events", []) or []
                ),
            }
            with h5py.File(path, "r+") as f:
                f.attrs["phase_timeline_json"] = json.dumps(
                    payload, ensure_ascii=False
                )
        except Exception as exc:
            self.log_warning(f"写阶段时间线失败: {exc}")

    def _write_frame_labels(self):
        """蛇形/直线帧标签：/line_id、/segment_type、/scan_direction。"""
        try:
            worker = getattr(self, "worker", None)
            meta = getattr(worker, "frame_meta", None)
            if not meta:
                return
            path = os.path.join(self.save_dir, self.current_scan_h5_name)
            if not os.path.exists(path):
                return
            with h5py.File(path, "r+") as f:
                n = int(f["data"].shape[0])
                m = min(n, len(meta))
                line_id = np.zeros(n, dtype=np.int16)
                seg_type = np.zeros(n, dtype=np.int8)  # 0=直线 1=掉头
                direction = np.zeros(n, dtype=np.int8)
                for k in range(m):
                    item = meta[k]
                    line_id[k] = int(item.get("line", 0))
                    seg_type[k] = 1 if item.get("segment") == "turn" else 0
                    direction[k] = int(item.get("direction", 0))
                for name, values in (
                    ("line_id", line_id),
                    ("segment_type", seg_type),
                    ("scan_direction", direction),
                ):
                    if name in f:
                        del f[name]
                    f.create_dataset(name, data=values)
                f.attrs["segment_type_legend"] = "0=straight,1=turn"
                f.attrs["fly_path_mode"] = str(
                    getattr(self, "_fly_path_mode", "raster")
                )
        except Exception as exc:
            self.log_warning(f"写帧标签失败: {exc}")

    def _scan_finished(self, success, message):
        self._phase_mark("worker_finished")
        # 先排空写盘队列，后续轨迹/收尾按完整帧数处理
        self._close_scan_writer()
        self._phase_mark("writer_closed")
        self._write_frame_labels()
        try:
            worker = getattr(self, "worker", None)
            events = getattr(worker, "line_events", None)
            if events:
                path = os.path.join(self.save_dir, self.current_scan_h5_name)
                with h5py.File(path, "r+") as f:
                    f.attrs["line_events_json"] = json.dumps(
                        events, ensure_ascii=False
                    )
        except Exception as exc:
            self.log_warning(f"写行事件时间线失败: {exc}")
        if getattr(self, "_scan_is_fly", False):
            self._fly_actual["frames"] = max(
                int(self._fly_actual["frames"]), int(self._committed_frames())
            )
            actual = self._fly_actual
            if actual["frames"]:
                suffix = (
                    f"（预计约 {self._fly_planned_total} 帧）"
                    if self._fly_planned_total else ""
                )
                self.lbl_fly_actual.setText(
                    f"实际 {actual['frames']} 帧{suffix}；"
                    f"X {actual['xmin']:.3f}..{actual['xmax']:.3f} mm，"
                    f"Y {actual['ymin']:.3f}..{actual['ymax']:.3f} mm"
                )
            self._draw_fly_preview()
            self._save_fly_preview_image("actual")
            self._write_position_trace(
                getattr(self, "_last_trace", None),
                getattr(getattr(self, "worker", None), "_origin_phys", None),
                max_frames=self._committed_frames(),
            )
            self._phase_mark("trace_written")

        # 收尾：先等写盘线程把队列排空，再核对节点与长度
        self._close_scan_writer()
        result = self._finalize_scan_h5(success, message)
        self._phase_mark("h5_finalized")
        try:
            self._sync_finalize_after_scan()
        except Exception as sync_exc:
            self.log_error(f"同步数据收尾失败: {sync_exc}")
        self._phase_mark("sync_finalized")
        self._write_phase_timeline()
        self._phase_mark("data_available")
        written = int(result.get("frames", 0))
        status = result.get("status")
        if status == "completed":
            self.log_success(f"{message}；H5 写入完成（{written} 帧）")
        elif status == "write_failed":
            self.log_error(
                f"{message}；H5 写入失败（{self._h5_write_failures} 帧失败）："
                f"{result.get('error') or self._h5_write_error}；"
                f"已保留前 {written} 帧完整数据"
            )
        elif status == "not_started":
            self.log_error(
                f"{message}；未写入任何数据（目标文件不属于本会话，已保持原样）"
            )
        else:
            self.log_error(f"{message}；采集中止，已写入 {written} 帧")

        self.sync_hardware_position()
        self.pos_ref = True
        self.btn_cap.setEnabled(True)
        self.btn_cap.setText("🔴 采集")
        self.btn_cap.setStyleSheet("background:#e74c3c;color:white;font-weight:bold;height: 45px;")
        self._restore_live_preview_after_scan()

    # ---------------- H5 写盘（新建独占 / 追加校验 / 会话记录） ----------------
    def _write_scan_to_h5(
        self, img_data, cur_x, cur_y, h5_path=None, frame_host=None,
        record_failure=True,
    ):
        """写入一帧；返回是否成功。失败会计数并由收尾标记 write_failed。"""
        path = h5_path or os.path.join(self.save_dir, self.current_scan_h5_name)
        if int(getattr(self, "_h5_write_failures", 0)) > 0:
            # 已经失败过：不再提交后续帧，保证 H5 前缀与采集/TIFF/轨迹帧号一致
            return False

        def fail(message):
            if record_failure:
                self._record_write_failure(message)
            else:
                self._h5_write_failures = int(
                    getattr(self, "_h5_write_failures", 0)
                ) + 1
                self._h5_write_error = str(message)

        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
        except OSError as exc:
            fail(f"创建目录失败 {path}: {exc}")
            return False

        frame = np.array(img_data, dtype=np.uint16)
        if self.pos_ref == True:
            x_val = np.array([cur_x], dtype=np.float64)
            self.x_ref = x_val
            y_val = np.array([cur_y], dtype=np.float64)
            self.y_ref = y_val
            self.pos_ref = False
        x_val = np.array([cur_x], dtype=np.float64) - self.x_ref
        y_val = np.array([cur_y], dtype=np.float64) - self.y_ref

        frame_time, time_source = self._frame_time_value(frame_host)
        first = int(getattr(self, "_scan_frames_written", 0)) == 0
        try:
            # 先打开，再核对“这个句柄”的身份，并用同一句柄写入：
            # 关闭了“stat 检查之后、open 之前被替换”的竞态窗口。
            if first and self._session_mode == "new":
                # 新建会话：独占创建，绝不追加到已经存在的文件
                f = h5py.File(path, "x")
                # 我们创建了它：收尾/轨迹/TIFF 可以操作
                self._session_owns_file = True
                self._owned_file_key = self._handle_key(f) or self._file_key(path)
            elif first and self._session_mode == "append":
                f = h5py.File(path, "r+")
                key = self._handle_key(f)
                if key is None or key != getattr(self, "_append_target_key", None):
                    f.close()
                    raise RuntimeError(
                        "追加目标在校验后被替换或重建，拒绝写入"
                    )
            else:
                f = h5py.File(path, "r+")
                key = self._handle_key(f)
                if key is None or key != getattr(self, "_owned_file_key", None):
                    f.close()
                    raise RuntimeError(
                        "目标文件在写入过程中被替换或移走，拒绝继续写入"
                    )
            with f:
                if first and self._session_mode == "new":
                    self._create_scan_datasets(f, frame, x_val, y_val, frame_time)
                    self._write_scan_attrs(f, kind="scan")
                    self._ensure_sessions_group(f, legacy_frames=0)
                    self._create_session_record(f, start=0)
                else:
                    n = int(f["data"].shape[0]) if "data" in f else 0
                    if first and self._session_mode == "append":
                        if n != int(self._session_frame_start):
                            raise RuntimeError(
                                f"追加文件帧数变化：期望 {self._session_frame_start}，实际 {n}"
                            )
                        # 身份与帧数都通过后，才登记为本会话拥有
                        self._session_owns_file = True
                        self._owned_file_key = self._handle_key(f) or self._file_key(path)
                    self._ensure_frame_datasets(f, n)
                    self._ensure_sessions_group(f, legacy_frames=n)
                    if first:
                        self._mark_append(f, n)
                        self._create_session_record(f, start=n)
                    self._append_frame(f, frame, x_val, y_val, frame_time)

            self._scan_frames_written = int(getattr(self, "_scan_frames_written", 0)) + 1
            self._frame_time_sources.add(time_source)
            return True
        except FileExistsError:
            # 目标属于别人：不置 owns，收尾/轨迹/TIFF 都不会碰它
            fail(f"目标文件已存在，新建模式拒绝追加：{path}")
            return False
        except Exception as exc:  # noqa: BLE001
            fail(str(exc))
            return False

    def _close_scan_h5_handle(self):
        # H5 每帧写完即关闭；保留此方法兼容收尾/起扫调用。
        return

    def _process_fly_frame(self, raw_img):
        """写盘线程调用：对已裁剪的原始帧做暗场减法。"""
        img = np.asarray(raw_img)
        if self.dark_frame is not None:
            if img.shape != self.dark_frame.shape:
                raise RuntimeError(
                    f"暗场尺寸不一致: 图像={img.shape}, 暗场={self.dark_frame.shape}"
                )
            sub = img.astype(np.int32) - self.dark_frame.astype(np.int32)
            sub[sub < 0] = 0
            return sub.astype(np.uint16)
        return img if img.dtype == np.uint16 else img.astype(np.uint16)

    def _write_scan_tiff_for_frame(self, raw_img, img_data, idx):
        """写盘线程调用：保存当前帧的扣暗前 TIFF。"""
        raw_data_dir = os.path.join(self.save_dir, "raw_data")
        os.makedirs(raw_data_dir, exist_ok=True)
        global_index = int(getattr(self, "_session_frame_start", 0)) + int(idx)
        path = os.path.join(raw_data_dir, f"scan_{global_index:03d}.tif")
        if os.path.exists(path) and not getattr(self, "_session_owns_file", False):
            return
        tiff_data = raw_img if raw_img is not None else img_data
        if getattr(tiff_data, "shape", None) != getattr(img_data, "shape", None):
            tiff_data = img_data
        _save_raw_tif(path, tiff_data, self.bit_depth)

    def _enqueue_scan_tiff(self, raw_img, img_data, idx):
        """飞扫写盘线程只把 TIFF 入队，由 _AsyncTiffWriter 后台写。"""
        writer = getattr(self, "_tiff_writer", None)
        if writer is None:
            return
        raw_data_dir = os.path.join(self.save_dir, "raw_data")
        global_index = int(getattr(self, "_session_frame_start", 0)) + int(idx)
        path = os.path.join(raw_data_dir, f"scan_{global_index:03d}.tif")
        tiff_data = raw_img if raw_img is not None else img_data
        if getattr(tiff_data, "shape", None) != getattr(img_data, "shape", None):
            tiff_data = img_data
        writer.submit(path, tiff_data, self.bit_depth)

    def _close_scan_writer(self):
        writer = getattr(self, "_scan_writer", None)
        self._scan_writer = None
        if writer is None:
            return
        writer.close()
        self._tiff_frame_count = int(writer.tiff_written)
        if writer.error:
            self.log_warning(f"飞扫写盘线程: {writer.error}")

    def _close_tiff_writer(self):
        writer = getattr(self, "_tiff_writer", None)
        self._tiff_writer = None
        if writer is None:
            return
        writer.close()
        self._tiff_frame_count = int(writer.written)
        if writer.dropped:
            self.log_warning(
                f"逐帧 TIFF 写入队列满，丢弃 {writer.dropped} 帧"
                "（H5 数据不受影响）"
            )
        for err in writer.errors[:5]:
            self.log_warning(f"单帧 TIFF 保存失败（不影响 H5）: {err}")

    def _record_write_failure(self, message):
        self._h5_write_failures = int(getattr(self, "_h5_write_failures", 0)) + 1
        self._h5_write_error = str(message)
        self.log_error(
            f"H5 保存失败（第 {int(getattr(self, '_scan_frames_written', 0)) + 1} 帧）: {message}"
        )
        if self._h5_write_failures == 1:
            # 首帧写失败即停止采集：后续帧不再提交，H5 前缀、TIFF、轨迹帧号
            # 才能保持一一对应，不会出现“采了 0/2、H5 只有 0/1”的错位。
            worker = getattr(self, "worker", None)
            if worker is not None:
                try:
                    worker.stop()
                    self.log_error(
                        "首帧写盘失败，已停止采集；只保留失败前的完整前缀"
                    )
                except Exception:  # noqa: BLE001
                    pass

    def _frame_time_value(self, frame_host=None):
        """返回 ``(相对扫描起点的秒数, 来源)``；来源用于写盘侧/worker 侧区分。"""
        t0 = getattr(self, "_scan_t0_mono", None)
        if t0 is None:
            return float("nan"), "unknown"
        if frame_host is not None:
            return float(frame_host - t0), "host_read"
        return float(time.perf_counter() - t0), "write_side"

    def _create_scan_datasets(self, f, frame, x_val, y_val, frame_time):
        H, W = frame.shape
        created: list[str] = []
        # 飞扫 10 ms 级帧周期下，gzip 的 CPU 开销会拖住写盘线程；飞扫改用
        # lzf（快很多，体积略大），逐点扫描仍用 gzip。
        compression = "lzf" if getattr(self, "_scan_is_fly", False) else "gzip"
        try:
            f.create_dataset(
                "data", data=frame[np.newaxis], maxshape=(None, H, W),
                compression=compression, shuffle=True, chunks=(1, H, W),
            )
            created.append("data")
            f.create_dataset(
                "x", data=x_val, maxshape=(None,), compression=compression, chunks=(1,)
            )
            created.append("x")
            f.create_dataset(
                "y", data=y_val, maxshape=(None,), compression=compression, chunks=(1,)
            )
            created.append("y")
            f.create_dataset(
                "frame_id", data=np.zeros(1, dtype=np.int64), maxshape=(None,),
                dtype=np.int64, chunks=(1,),
            )
            created.append("frame_id")
            f.create_dataset(
                "frame_time_s", data=np.array([frame_time], dtype=np.float64),
                maxshape=(None,), dtype=np.float64, chunks=(1,),
            )
            created.append("frame_time_s")
        except Exception:
            # 首帧没建完就失败：删掉半成品，避免留下“像扫描文件”的残片
            for name in reversed(created):
                try:
                    del f[name]
                except Exception:  # noqa: BLE001
                    pass
            raise

    @staticmethod
    def _append_frame(f, frame, x_val, y_val, frame_time):
        """写一帧；任一数组失败就把整帧回滚到写入前的长度。"""
        n = int(f["data"].shape[0])
        try:
            f["data"].resize(n + 1, axis=0)
            f["data"][n] = frame
            for key, value in (("x", x_val), ("y", y_val)):
                f[key].resize(n + 1, axis=0)
                f[key][n] = value
            f["frame_id"].resize(n + 1, axis=0)
            f["frame_id"][n] = n
            f["frame_time_s"].resize(n + 1, axis=0)
            f["frame_time_s"][n] = frame_time
        except Exception:
            for key in ("data", "x", "y", "frame_id", "frame_time_s"):
                try:
                    f[key].resize(n, axis=0)
                except Exception:  # noqa: BLE001
                    pass
            raise

    @staticmethod
    def _set_attr(obj, key, value):
        try:
            if isinstance(value, str):
                obj.attrs.create(key, value, dtype=h5py.string_dtype(encoding="utf-8"))
            elif isinstance(value, bool):
                obj.attrs[key] = np.bool_(value)
            else:
                obj.attrs[key] = value
        except Exception:  # noqa: BLE001
            pass

    def _ensure_sessions_group(self, f, legacy_frames=0):
        """建立 /sessions；旧文件里已有的帧记为一段来源未知的会话。"""
        if "sessions" in f:
            return
        group = f.create_group("sessions")
        self._set_attr(group, "layout_version", 1)
        self._set_attr(group, "frame_index_scope", "file")
        self._set_attr(group, "count", 0)
        if legacy_frames:
            self._write_session_group(
                group, index=0, start=0, end=int(legacy_frames),
                status="legacy_unknown", acquisition_mode="unknown",
                frame_time_source="unknown", note="追加前已存在的帧，边界与时间未知",
            )
            self._set_attr(group, "count", 1)

    def _mark_append(self, f, n):
        """保留旧代码可读的追加标记（最后一段的起点）。"""
        sessions = int(f.attrs.get("append_sessions", 0)) + 1
        self._set_attr(f, "append_sessions", sessions)
        self._set_attr(f, "last_append_utc", self._utc_now())
        self._set_attr(f, "appended_from_frame", int(n))

    def _create_session_record(self, f, start):
        group = f["sessions"]
        index = int(getattr(self, "_session_index", 0))
        if f"session_{index:03d}" in group:
            index = int(group.attrs.get("count", 0))
            self._session_index = index
        exposure_ms = (
            float(self.get_fly_scan_settings()["exposure_ms"])
            if getattr(self, "_scan_is_fly", False)
            else float(self.exposure_spin.value())
        )
        self._write_session_group(
            group, index=index, start=int(start), end=None,
            status="in_progress",
            acquisition_mode="fly_scan" if getattr(self, "_scan_is_fly", False) else "point_scan",
            exposure_ms=exposure_ms,
            dark_source=getattr(self, "_scan_dark_source", "none"),
            dark_tiff_path=getattr(self, "_scan_dark_tiff", ""),
        )
        self._set_attr(group, "count", max(index + 1, int(group.attrs.get("count", 0))))

        # 无法由读取端逐会话解释的参数，随会话一起保存，便于事后核对
        sub = group[f"session_{index:03d}"]
        try:
            w, h, ox, oy = self._crop_params()
            swap = int(self.stage_widget.check_swap.isChecked())
            inv_x = int(self.stage_widget.check_inv_x.isChecked())
            inv_y = int(self.stage_widget.check_inv_y.isChecked())
            self._set_attr(sub, "roi_w", int(w))
            self._set_attr(sub, "roi_h", int(h))
            self._set_attr(sub, "offset_x", int(ox))
            self._set_attr(sub, "offset_y", int(oy))
            self._set_attr(
                sub, "position_axis_mapping",
                f"swap_xy={swap},invert_x={inv_x},invert_y={inv_y}",
            )
            self._set_attr(sub, "position_origin", "first_frame")
            self._set_attr(sub, "position_coordinate_frame", "logical_scan_xy")
            provenance = self._pixel_provenance()
            self._set_attr(
                sub, "camera_pixel_size_um",
                float(provenance.get("camera_pixel_size_um", float("nan"))),
            )
            self._set_attr(
                sub, "fly_calc_pixel_size_um",
                float(provenance.get("fly_calc_pixel_size_um", float("nan"))),
            )
            object_um = self._object_pixel_size_um()
            if object_um is not None:
                self._set_attr(sub, "object_pixel_size_um", float(object_um))
            hw = getattr(self, "_hw_roi_info", None)
            if hw:
                self._set_attr(sub, "hw_roi_size",
                               np.array([hw["width"], hw["height"]], dtype=np.int32))
                self._set_attr(sub, "hw_roi_offset",
                               np.array([hw["x0"], hw["y0"]], dtype=np.int32))
                self._set_attr(sub, "sw_crop_offset",
                               np.array([hw["sw_off_x"], hw["sw_off_y"]], dtype=np.int32))
                self._set_attr(sub, "roi_steps",
                               np.array([hw["step_x"], hw["step_y"]], dtype=np.int32))
            origin = getattr(self, "_scan_origin_mm", None)
            if origin:
                self._set_attr(sub, "stage_origin_x_mm", float(origin[0]))
                self._set_attr(sub, "stage_origin_y_mm", float(origin[1]))
            self._set_attr(
                sub, "processing_state",
                "dark_subtracted_clipped" if self.dark_frame is not None else "raw",
            )
            self._set_attr(sub, "wavelength_nm",
                           float(self.wavelength_spin.text() or 0.0))
        except Exception as exc:  # noqa: BLE001
            self.log_warning(f"会话参数记录不完整: {exc}")

    def _write_session_group(self, group, index, start, end, status,
                             acquisition_mode="unknown", frame_time_source="host_read",
                             exposure_ms=None, dark_source="none",
                             dark_tiff_path="", note=""):
        name = f"session_{int(index):03d}"
        sub = group.create_group(name) if name not in group else group[name]
        self._set_attr(sub, "index", int(index))
        self._set_attr(sub, "start_frame", int(start))
        self._set_attr(sub, "end_frame", int(end) if end is not None else -1)
        self._set_attr(sub, "frames", int(end - start) if end is not None else 0)
        self._set_attr(sub, "status", status)
        self._set_attr(sub, "acquisition_mode", acquisition_mode)
        self._set_attr(sub, "frame_index_scope", "file")
        self._set_attr(sub, "frame_time_origin", "scan_start")
        self._set_attr(sub, "frame_time_source", frame_time_source)
        self._set_attr(sub, "coordinate_origin", "first_frame")
        self._set_attr(sub, "created_utc", self._scan_started_utc or self._utc_now())
        self._set_attr(sub, "dark_source", dark_source)
        if dark_tiff_path:
            self._set_attr(sub, "dark_tiff_path", str(dark_tiff_path))
        if exposure_ms is not None:
            self._set_attr(sub, "exposure_ms", float(exposure_ms))
        if note:
            self._set_attr(sub, "note", note)
        return sub

    def _close_session_record(self, f, end_frame, status, message=""):
        if "sessions" not in f:
            return
        group = f["sessions"]
        index = int(getattr(self, "_session_index", 0))
        name = f"session_{index:03d}"
        if name not in group:
            return
        sub = group[name]
        start = int(sub.attrs.get("start_frame", 0))
        self._set_attr(sub, "end_frame", int(end_frame))
        self._set_attr(sub, "frames", int(end_frame - start))
        self._set_attr(sub, "status", status)
        self._set_attr(sub, "finished_utc", self._utc_now())
        self._set_attr(sub, "tiff_first_frame", int(start))
        self._set_attr(sub, "tiff_count", int(getattr(self, "_tiff_frame_count", 0)))
        self._set_attr(
            sub, "frame_time_source",
            ",".join(sorted(self._frame_time_sources)) or "unknown",
        )
        if message and status != "completed":
            self._set_attr(sub, "scan_error", str(message))
        if getattr(self, "_scan_is_fly", False):
            trace = getattr(self, "_last_trace", None) or {}
            attrs = (trace.get("attrs") or {})
            self._set_attr(sub, "trace_available", bool(attrs.get("available")))
            self._set_attr(sub, "trace_frame_base", int(start))
            self._set_attr(sub, "trace_frame_scope", "file")

    @staticmethod
    def _ensure_frame_datasets(f, n_existing):
        """给旧文件补 /frame_id、/frame_time_s（追加时长度与 /data 对齐）。"""
        if "frame_id" not in f:
            f.create_dataset(
                "frame_id", data=np.arange(n_existing, dtype=np.int64),
                maxshape=(None,), dtype=np.int64, chunks=(1,),
            )
        if "frame_time_s" not in f:
            f.create_dataset(
                "frame_time_s", data=np.full(n_existing, np.nan, dtype=np.float64),
                maxshape=(None,), dtype=np.float64, chunks=(1,),
            )

    def _committed_frames(self):
        """当前文件里各必需数组共同覆盖的完整帧数（不修改文件）。"""
        path = os.path.join(self.save_dir, self.current_scan_h5_name)
        if not os.path.exists(path) or not getattr(self, "_session_owns_file", False):
            return 0
        try:
            with h5py.File(path, "r") as f:
                if self._handle_key(f) != getattr(self, "_owned_file_key", None):
                    return 0
                lengths = [
                    int(f[key].shape[0])
                    for key in ("data", "x", "y", "frame_id", "frame_time_s")
                    if key in f
                ]
        except Exception:  # noqa: BLE001
            return 0
        return min(lengths) if lengths else 0

    def _finalize_scan_h5(self, success, message):
        """核对节点/长度并标记状态；只改写本会话创建/打开的文件。

        写盘中途失败时，把五个帧级数组一起截断到共同完整前缀，避免
        ``/data`` 比 ``/y``、``/frame_id`` 长，导致读取端错位。
        """
        result = {"status": "aborted", "frames": 0, "error": str(message or "")}
        # 先把后台 TIFF 队列排空、H5 句柄落盘，再重新打开做收尾。
        self._close_tiff_writer()
        self._close_scan_h5_handle()
        path = os.path.join(self.save_dir, self.current_scan_h5_name)
        if not getattr(self, "_session_owns_file", False):
            # 目标文件被抢占或从未成功创建：不属于本会话，绝不改写
            status = "not_started"
            if self._h5_write_failures:
                status = "write_failed"
            result.update(status=status, error=self._h5_write_error or "目标文件不属于本会话")
            self.log_error(f"未改写目标文件（不属于本会话）：{path}")
            return result
        if getattr(self, "_owned_file_key", None) != self._file_key(path):
            # 打开之后文件被替换/重建：收尾不能改别人的文件
            result.update(
                status="write_failed",
                error="目标文件在写入过程中被替换，已放弃收尾写入",
            )
            self.log_error(f"目标文件身份已变化，跳过收尾：{path}")
            return result
        if not os.path.exists(path):
            if self._h5_write_failures:
                result.update(status="write_failed", error=self._h5_write_error)
            return result
        try:
            with h5py.File(path, "r+") as f:
                if self._handle_key(f) != getattr(self, "_owned_file_key", None):
                    result.update(
                        status="write_failed",
                        error="目标文件在打开时已被替换，已放弃收尾写入",
                    )
                    self.log_error(f"目标文件句柄身份不符，跳过收尾：{path}")
                    return result
                required = ("data", "x", "y", "frame_id", "frame_time_s")
                lengths = {
                    key: (int(f[key].shape[0]) if key in f else None)
                    for key in required
                }
                missing = [key for key, value in lengths.items() if value is None]
                values = [value for value in lengths.values() if value is not None]
                consistent = not missing and len(set(values)) == 1
                repaired = False
                if values:
                    committed = min(values)
                    if not consistent:
                        # 统一截断到共同完整前缀，保证 /data、/x、/y、frame_id、
                        # frame_time_s 长度一致；缺节点无法补齐，只记录。
                        for key in required:
                            if lengths[key] is not None and lengths[key] != committed:
                                try:
                                    f[key].resize(committed, axis=0)
                                    lengths[key] = committed
                                except Exception:  # noqa: BLE001
                                    pass
                        values = [v for v in lengths.values() if v is not None]
                        consistent = not missing and len(set(values)) == 1
                        repaired = True
                    frames = committed
                else:
                    frames = 0
                if self._h5_write_failures:
                    status = "write_failed"
                elif success and consistent:
                    status = "completed"
                else:
                    status = "aborted"

                self._set_attr(f, "frame_count", int(frames))
                self._set_attr(f, "length_check", "ok" if consistent else "mismatch")
                self._set_attr(
                    f, "length_detail",
                    "data=%s,x=%s,y=%s,frame_id=%s,frame_time_s=%s"
                    % (lengths["data"], lengths["x"], lengths["y"],
                       lengths["frame_id"], lengths["frame_time_s"]),
                )
                self._set_attr(f, "missing_nodes", ",".join(missing) or "none")
                self._set_attr(f, "repaired_prefix", bool(repaired))
                self._set_attr(f, "scan_status", status)
                self._set_attr(f, "scan_finished_utc", self._utc_now())
                t0 = getattr(self, "_scan_t0_mono", None)
                if t0 is not None:
                    self._set_attr(f, "scan_duration_s", float(time.perf_counter() - t0))
                self._set_attr(f, "write_failures", int(self._h5_write_failures))
                if self._h5_write_error:
                    self._set_attr(f, "write_error", str(self._h5_write_error))
                self._set_attr(
                    f, "frame_time_source",
                    ",".join(sorted(self._frame_time_sources)) or "unknown",
                )
                error_text = ""
                if status != "completed":
                    if status == "write_failed":
                        error_text = self._h5_write_error or "写入失败"
                    elif missing:
                        error_text = "关键节点缺失：" + ",".join(missing)
                    elif repaired:
                        error_text = f"写盘中断，已截断到 {frames} 帧完整前缀"
                    elif not consistent:
                        error_text = "帧级数组长度不一致"
                    else:
                        error_text = str(message or "")
                    self._set_attr(f, "scan_error", error_text)
                if getattr(self, "_scan_is_fly", False):
                    self._set_attr(f, "fly_actual_frames", int(frames))
                self._set_attr(f, "tiff_frame_count", int(getattr(self, "_tiff_frame_count", 0)))
                self._close_session_record(f, frames, status, error_text)

            result.update(
                status=status, frames=int(frames), error=error_text,
            )
            if not consistent:
                self.log_warning(
                    "H5 长度核对不一致（已标 %s）：%s"
                    % (status, f"missing={missing}, lengths={lengths}")
                )
        except Exception as exc:  # noqa: BLE001
            self.log_warning(f"扫描收尾元数据写入失败: {exc}")
            result["error"] = f"收尾写入失败: {exc}"
        return result

    def set_exposure_time(self):
        """参数输入防抖：用户停止修改 250 ms 后再下发最终值。"""
        self._exposure_timer.start()
        # 主界面曝光与飞扫曝光保持同步
        fly_spin = getattr(self, "spin_fly_exposure", None)
        if fly_spin is not None:
            value = self.exposure_spin.value()
            if abs(fly_spin.value() - value) > 1e-9:
                self._set_fly_spin(fly_spin, value)

    def _apply_exposure_time(self):
        if not self.camera or self.scan_in_progress:
            return
        exposure_ms = self.exposure_spin.value()
        exposure_seconds = exposure_ms / 1000.0
        if self.live_worker is not None and self.live_worker.isRunning():
            self.live_worker.request_exposure(exposure_seconds)
            return
        try:
            with self.camera_lock:
                self.camera.set_ex_time(exposure_seconds)
            self._on_exposure_applied(exposure_ms)
        except Exception as exc:
            self.log_error(f"设置曝光失败: {exc}")

    # ---------------- 飞行扫描参数 ----------------
    def _set_fly_spin(self, spin, value):
        spin.blockSignals(True)
        try:
            spin.setValue(value)
        finally:
            spin.blockSignals(False)

    def _set_fly_field_state(self, spin, computed):
        """计算值用只读+去箭头+灰底显示，避免误以为是输入项。"""
        spin.setReadOnly(computed)
        spin.setButtonSymbols(
            QAbstractSpinBox.ButtonSymbols.NoButtons
            if computed
            else QAbstractSpinBox.ButtonSymbols.UpDownArrows
        )
        spin.setStyleSheet("background: #f2f2f2;" if computed else "")

    def _fly_frame_period(self):
        """帧周期（s）：优先用飞扫页“帧周期”设置值，其次读相机。"""
        spin = getattr(self, "spin_fly_period", None)
        if spin is not None and spin.value() > 0:
            return max(1e-3, float(spin.value()) / 1000.0)
        if self.camera is not None:
            try:
                return max(1e-3, float(self.camera.get_frame_period()))
            except Exception:
                pass
        return 0.04

    def _apply_fly_period(self, *args, apply_to_camera=False):
        """刷新飞扫帧周期计算；只有扫描启动时才真正下发相机。

        UI 上改帧周期/点“最短”只更新计划，不改变实时预览帧率；否则相机被
        设到 60–90 fps，而预览线程只按 30 fps 取帧，队列会积压、调光延迟。
        """
        period = max(1e-3, float(self.spin_fly_period.value()) / 1000.0)
        if apply_to_camera and self.camera is not None:
            setter = getattr(self.camera, "set_frame_period", None)
            if setter is None:
                self.log_info("当前相机帧周期由硬件决定（不支持直接设置）")
                self._restore_fly_period_from_camera()
            else:
                try:
                    with self.camera_lock:
                        actual = setter(period)
                    if actual and abs(actual * 1000.0 - self.spin_fly_period.value()) > 0.01:
                        self._set_fly_spin(self.spin_fly_period, actual * 1000.0)
                    note = (
                        "（软件限帧，按节拍丢帧）"
                        if getattr(self.camera, "software_frame_period", False)
                        else ""
                    )
                    self.log_info(
                        f"帧周期: {self.spin_fly_period.value():g} ms{note}"
                    )
                except Exception as exc:
                    self.log_error(f"设置帧周期失败: {exc}")
                    self._restore_fly_period_from_camera()
        self._update_fly_calc()
        self._update_fly_plan()
        self._refresh_fly_period_min()

    def _apply_preview_frame_period(self):
        """预览/调光时把相机留在 30 fps，避免高帧率把缓冲队列堆满。"""
        if self.camera is None or self.scan_in_progress:
            return
        setter = getattr(self.camera, "set_frame_period", None)
        if setter is None:
            return
        try:
            with self.camera_lock:
                setter(1.0 / 25.0)
        except Exception:
            pass

    def _restore_fly_period_from_camera(self):
        """设置失败/不支持时，把帧周期框恢复成相机实际值，避免计划按假周期计算。"""
        if self.camera is None:
            return
        try:
            actual = float(self.camera.get_frame_period())
            self._set_fly_spin(self.spin_fly_period, actual * 1000.0)
        except Exception:
            pass

    def _verify_fly_period(self):
        """核对飞扫页帧周期和相机实际值；不一致时按实际值重算计划。"""
        if self.camera is None:
            return
        requested = self._fly_frame_period()
        try:
            actual = float(self.camera.get_frame_period())
        except Exception as exc:
            self.log_warning(f"读取相机实际帧周期失败: {exc}")
            return
        if not (0.001 <= actual <= 10.0):
            return
        if abs(actual - requested) > max(0.001, requested * 0.05):
            self._set_fly_spin(self.spin_fly_period, actual * 1000.0)
            self.log_warning(
                f"飞扫帧周期未生效：请求 {requested * 1000:.1f} ms，"
                f"相机实际 {actual * 1000:.1f} ms；已按实际值重算预计帧数"
            )
            self._update_fly_calc()
            self._update_fly_plan()
        else:
            self.log_info(f"飞扫帧周期已确认: {actual * 1000:.1f} ms")

    def _refresh_fly_period_min(self):
        """刷新“相机最短帧周期/最高帧率”提示和按钮状态。"""
        label = getattr(self, "lbl_fly_period_min", None)
        button = getattr(self, "btn_fly_period_min", None)
        if label is None:
            return
        min_period = 0.0
        if self.camera is not None and hasattr(self.camera, "get_min_frame_period"):
            try:
                min_period = float(self.camera.get_min_frame_period())
            except Exception:
                min_period = 0.0
        if min_period > 0:
            fps = 1.0 / min_period
            label.setText(
                f"相机最短帧周期: {min_period * 1000:.2f} ms（最高 {fps:.1f} fps）"
            )
            if button is not None:
                button.setEnabled(not self.scan_in_progress)
                button.setToolTip(
                    f"设置为 {min_period * 1000:.2f} ms（{fps:.1f} fps）；"
                    "会先下发当前飞扫曝光再设置帧周期"
                )
        else:
            label.setText("相机最短帧周期: -（未连接或相机不支持）")
            if button is not None:
                button.setEnabled(False)

    def _use_min_fly_period(self):
        """一键把飞扫帧周期设为相机当前允许的最短值。"""
        if self.camera is None or not hasattr(self.camera, "get_min_frame_period"):
            self.log_warning("相机未连接或不支持查询最短帧周期")
            return
        if self.scan_in_progress:
            self.log_warning("采集/扫描进行中不能修改帧周期")
            return
        try:
            with self.camera_lock:
                self.camera.set_trigger_mode("continuous")
            exposure_s = (
                float(self.get_fly_scan_settings()["exposure_ms"]) / 1000.0
            )
            with self.camera_lock:
                self.camera.set_ex_time(exposure_s)
            min_period = float(self.camera.get_min_frame_period())
        except Exception as exc:
            self.log_error(f"读取相机最短帧周期失败: {exc}")
            return
        if min_period <= 0:
            self.log_warning("相机没有返回有效的最短帧周期")
            return
        value_ms = math.ceil(min_period * 1000.0 * 100.0) / 100.0
        value_ms = min(value_ms, float(self.spin_fly_period.maximum()))
        self._set_fly_spin(self.spin_fly_period, value_ms)
        self._apply_fly_period()
        self.log_success(
            f"飞扫帧周期已设为最短 {value_ms:.2f} ms"
            f"（相机最高 {1.0 / min_period:.1f} fps）"
        )

    def _update_fly_speed_limit(self):
        """按当前飞扫轴的硬件最大速度更新速度上限。"""
        if self.motion is None or not hasattr(self.motion, "axis_max_velocity"):
            return
        logical_axis = 0 if self.combo_fly_axis.currentText().startswith("X") else 1
        axis = self._physical_axis_for_logical(logical_axis)
        try:
            vmax = self.motion.axis_max_velocity(axis)
        except Exception:
            vmax = None
        if not vmax:
            return
        try:
            vmax = float(vmax)
        except (TypeError, ValueError):
            return
        if vmax <= 0:
            return
        self.spin_fly_speed.setMaximum(vmax)
        if self.spin_fly_speed.value() > vmax:
            self._set_fly_spin(self.spin_fly_speed, vmax)
        self.spin_fly_speed.setToolTip(f"硬件最大速度 {vmax:g} mm/s")
        try:
            amax = None
            if self.motion is not None and hasattr(self.motion, "axis_max_acceleration"):
                amax = self.motion.axis_max_acceleration(axis)
            if not amax:
                amax = 10.0 if axis == 0 else 600.0
            amax = float(amax)
            self.spin_fly_accel.setMaximum(amax)
            if self.spin_fly_accel.value() > amax:
                self._set_fly_spin(self.spin_fly_accel, amax)
            self.spin_fly_accel.setToolTip(f"硬件最大加速度 {amax:g} mm/s²")
        except Exception:
            pass
        self._update_fly_calc()

    def _sync_mode(self) -> str:
        combo = getattr(self, "combo_sync_mode", None)
        if combo is None:
            return "legacy"
        return {0: "legacy", 1: "camera_timestamp", 2: "camera_timestamp_xps_latch"}.get(
            combo.currentIndex(), "legacy"
        )

    def _refresh_sync_status(self, final_text=None):
        label = getattr(self, "lbl_sync_status", None)
        if label is None:
            return
        if final_text is not None:
            label.setText(final_text)
            return
        state = getattr(self, "_sync_state", None)
        if not state:
            return
        try:
            cam = self.camera
            log = list(getattr(cam, "timing_log", []) or [])
            n_recv = len(log)
            n_ts = sum(1 for t in log if t.get("camera_timestamp_ticks") is not None)
            n_bad = sum(
                1 for t in log
                if (not t.get("frame_valid", True)) or t.get("dropped_frame_flag")
            )
            worker = getattr(self, "worker", None)
            n_saved = len(getattr(worker, "frame_meta", []) or [])
            fps = 0.0
            exp_ms = 0.0
            for t in reversed(log):
                dt = t.get("frame_interval_s")
                if dt and dt > 0:
                    fps = 1.0 / float(dt)
                    break
            for t in reversed(log):
                if t.get("exposure_time_actual_s"):
                    exp_ms = float(t["exposure_time_actual_s"]) * 1000.0
                    break
            latch_txt = (
                "锁存：运行中"
                if state.get("latch") is not None
                else "锁存：未启用"
            )
            label.setText(
                f"同步 {state.get('mode')}：接收 {n_recv}，保存 {n_saved}，"
                f"时间戳 {n_ts}，异常 {n_bad}；实际曝光 {exp_ms:.3f} ms，"
                f"帧率 {fps:.2f} fps；{latch_txt}"
            )
        except Exception as exc:
            label.setText(f"同步状态刷新失败: {exc}")

    def _sync_prepare_for_scan(self, fly_settings):
        """Prepare camera metadata (and optionally XPS latch) before worker start."""
        mode = self._sync_mode()
        self._sync_state = None
        if mode == "legacy":
            timer = getattr(self, "_sync_status_timer", None)
            if timer is not None:
                timer.stop()
            label = getattr(self, "lbl_sync_status", None)
            if label is not None:
                label.setText("同步：旧模式（不写 sync/）")
            cam = self.camera
            if getattr(cam, "_metadata_enabled", False) and hasattr(cam, "set_metadata_enabled"):
                try:
                    with self.camera_lock:
                        cam.set_metadata_enabled(False)
                except Exception as exc:
                    self.log_warning(f"关闭相机时间戳元数据失败: {exc}")
            return
        if not getattr(self, "_scan_is_fly", False):
            raise RuntimeError("同步模式当前仅支持飞扫/飞行扫描")
        cam = self.camera
        if not hasattr(cam, "set_metadata_enabled") or not hasattr(cam, "reset_timing_session"):
            raise RuntimeError("当前相机驱动不支持 SDK3 时间戳元数据，禁止静默降级")
        with self.camera_lock:
            info = cam.set_metadata_enabled(True)
            cam.reset_timing_session()
        read_back = info or {}
        if not read_back.get("metadata_enabled_readback"):
            raise RuntimeError("MetadataEnable 回读失败，拒绝进入时间戳模式")
        if not read_back.get("metadata_timestamp_readback"):
            raise RuntimeError("MetadataTimestamp 回读失败，拒绝进入时间戳模式")
        if not read_back.get("timestamp_clock_frequency_hz"):
            raise RuntimeError("TimestampClockFrequency 回读无效，拒绝进入时间戳模式")
        state = {
            "mode": mode,
            "camera_info": read_back,
            "planned_frames": int(getattr(self, "_fly_planned_total", 0) or 0),
            "latch": None,
            "latch_event_id": None,
            "latch_nb_points": None,
            "errors": [],
            "warnings": [],
        }
        if mode == "camera_timestamp_xps_latch":
            try:
                # 锁存就绪前先让相机停止并稳定输出，再配置/启动外部采集。
                with self.camera_lock:
                    stop_cam = getattr(cam, "stop_acquisition", None)
                    if callable(stop_cam):
                        stop_cam()
                from sync.xps_latch import XpsDriverTransport, XpsExternalLatch

                motion = self.motion
                xps = getattr(motion, "xps", None)
                if xps is None:
                    raise RuntimeError("XPS 未连接，无法启用外部锁存")
                pos_x = motion.axis_stage(0)
                pos_y = motion.axis_stage(1)
                if not pos_x or not pos_y:
                    raise RuntimeError("无法确定物理 X/Y 轴名，不能启用外部锁存")
                planned = max(1, int(state["planned_frames"] or 1))
                transport = XpsDriverTransport(xps._xps, xps._sid)
                latch = XpsExternalLatch(transport, (pos_x, pos_y))
                nb_points = min(
                    int(getattr(latch, "max_points", 499999)),
                    max(planned + 256, int(planned * 1.2) + 64),
                )
                if planned >= int(getattr(latch, "max_points", 499999)):
                    raise RuntimeError(
                        f"预计 {planned} 帧超出外部锁存容量上限 {getattr(latch, 'max_points', None)}"
                    )
                latch.configure(nb_points)
                state["latch"] = latch
                state["latch_nb_points"] = int(nb_points)
                state["latch_positioners"] = [pos_x, pos_y]
                event_id = latch.start()
                state["latch_event_id"] = int(event_id)
                self.log_info(
                    f"XPS 外部锁存已启动: event={event_id}, axes={pos_x}/{pos_y}, "
                    f"points={nb_points}, divisor=1"
                )
            except Exception:
                latch = state.get("latch")
                if latch is not None:
                    try:
                        latch.cleanup()
                    except Exception:
                        pass
                raise
        state["camera_info"] = cam.metadata_info() if hasattr(cam, "metadata_info") else read_back
        self._sync_state = state
        timer = getattr(self, "_sync_status_timer", None)
        if timer is not None:
            timer.start()
        self._refresh_sync_status()
        self.log_info(
            f"同步模式: {mode}; 相机元数据回读={read_back.get('metadata_enabled_readback')}, "
            f"timestamp={read_back.get('metadata_timestamp_readback')}, "
            f"clock={read_back.get('timestamp_clock_frequency_hz')} Hz"
        )

    def _sync_finalize_after_scan(self):
        state = getattr(self, "_sync_state", None)
        if not state:
            return
        self._sync_state = None
        timer = getattr(self, "_sync_status_timer", None)
        if timer is not None:
            timer.stop()
        mode = state.get("mode")
        errors = list(state.get("errors") or [])
        warnings = list(state.get("warnings") or [])
        latches = []
        latch = state.get("latch")
        latch_stop = None
        latch_read = None
        latch_cleanup = None
        if latch is not None:
            try:
                latch_stop = latch.stop_and_save()
            except Exception as exc:
                errors.append(f"latch_stop_and_save: {exc}")
            try:
                latch_read = latch.read_all(allow_partial=True)
                for row in latch_read.rows:
                    latches.append({
                        "latch_index": int(row.index),
                        "raw_x": row.raw_x,
                        "raw_y": row.raw_y,
                        "x_unit": "controller_raw_uncalibrated",
                        "y_unit": "controller_raw_uncalibrated",
                        "edge_state": "unknown",
                        "edge": "unknown",
                        "valid": True,
                        "status": "read_ok; edge_not_calibrated; has_timestamp=false",
                        "source": "xps_external_latch",
                    })
                if getattr(latch_read, "issues", None):
                    errors.extend(
                        f"latch_issue[{issue.index}]: {issue.kind}: {issue.message}"
                        for issue in latch_read.issues
                    )
                if getattr(latch_read, "truncated", False):
                    errors.append("latch_read_truncated")
            except Exception as exc:
                errors.append(f"latch_read: {exc}")
            try:
                latch_cleanup = latch.cleanup()
                ok_value = getattr(latch_cleanup, "ok", True)
                if callable(ok_value):
                    ok_value = ok_value()
                if not ok_value:
                    warnings.append(f"latch_cleanup_not_ok: {latch_cleanup.to_dict()}")
            except Exception as exc:
                errors.append(f"latch_cleanup: {exc}")
            self.log_info(
                f"XPS 外部锁存收尾: rows={len(latches)}, stop={getattr(latch_stop, 'to_dict', lambda: latch_stop)()}, "
                f"cleanup={getattr(latch_cleanup, 'to_dict', lambda: latch_cleanup)()}"
            )
        cam = self.camera
        timing_log = list(getattr(cam, "timing_log", []) or [])
        if not timing_log:
            errors.append("camera_timing_log_empty")
        worker = getattr(self, "worker", None)
        meta_by_frame = {}
        for meta in getattr(worker, "frame_meta", []) or []:
            t = meta.get("timing")
            if isinstance(t, dict) and t.get("frame_index") is not None:
                meta_by_frame[int(t["frame_index"])] = meta
        base = int(getattr(self, "_session_frame_start", 0) or 0)
        tiff_enabled = False
        try:
            tiff_enabled = bool(self._save_raw_frames_enabled())
        except Exception:
            pass
        frames = []
        matched_saved = 0
        for t in timing_log:
            rec = dict(t)
            fi = rec.get("frame_index")
            meta = meta_by_frame.get(int(fi)) if fi is not None else None
            rec["valid"] = bool(rec.get("frame_valid", True))
            rec["status"] = str(rec.get("status") or "")
            if meta is not None:
                idx = int(meta.get("idx", 0))
                gidx = base + idx
                rec["saved_index"] = gidx
                rec["filename"] = (
                    f"raw_data/scan_{gidx:03d}.tif" if tiff_enabled
                    else f"scandata.h5#row={gidx}"
                )
                rec["line"] = meta.get("line")
                rec["direction"] = meta.get("direction")
                rec["segment"] = meta.get("segment") or rec.get("segment") or "scan"
                matched_saved += 1
            else:
                rec["saved_index"] = None
                rec["filename"] = ""
                rec["status"] = (rec["status"] + ";not_saved_or_warmup").strip(";")
            frames.append(rec)
        if matched_saved == 0 and timing_log:
            errors.append("no_saved_frames_matched_to_camera_timing")
        if mode == "camera_timestamp_xps_latch" and not latches:
            errors.append("no_latch_rows")
        timestamp = time.strftime("%Y%m%d_%H%M%S")
        try:
            camera_config_after = cam.metadata_info() if hasattr(cam, "metadata_info") else None
        except Exception as exc:
            camera_config_after = {"readback_error": str(exc)}
        sync_dir = os.path.join(self.save_dir, "sync")
        if os.path.exists(sync_dir):
            sync_dir = os.path.join(self.save_dir, f"sync_{timestamp}")
        config = {
            "software_version": APP_VERSION,
            "sync_mode": mode,
            "scan_is_fly": True,
            "fly_path_mode": getattr(self, "_fly_path_mode", None),
            "r2_case": (self._fly_r2_case() if hasattr(self, "_fly_r2_case") else None),
            "planned_frames": state.get("planned_frames"),
            "camera_config": state.get("camera_info"),
            "camera_config_after": camera_config_after,
            "acquisition_identity": {
                # Unified fields checked against edge calibration evidence.
                # Polarity/wiring/channel are field-wiring facts and must be
                # entered only from an approved calibration record; leaving
                # them null forces manual review rather than automatic pass.
                "camera_serial": getattr(cam, "serial_number", None),
                "camera_model": getattr(cam, "model_label", None),
                "controller_id": getattr(getattr(self, "motion", None), "controller_id", None),
                "input_channel": None,
                "fireall_polarity": None,
                "wiring_version": None,
                "wiring": None,
                "applicable_scope": None,
            },
            "latch": {
                "nb_points": state.get("latch_nb_points"),
                "event_id": state.get("latch_event_id"),
                "positioners": state.get("latch_positioners"),
                "divisor": 1,
                "rows_returned": len(latches),
                "stop_result": getattr(latch_stop, "to_dict", lambda: latch_stop)(),
                "cleanup_result": getattr(latch_cleanup, "to_dict", lambda: latch_cleanup)(),
            },
            "calibration": {
                "version": "uncalibrated-field-default",
                "edge": "unknown", "latency_s": None, "calibrated": False,
                "edge_known": False, "units_confirmed": False,
            },
            "limitations": [
                "camera timestamp physical edge/latency not field-calibrated",
                "external latch has no controller timestamp; pairing requires evidence",
                "equal frame/latch counts are not pairing evidence",
            ],
        }
        try:
            report = write_sync_outputs_fn(
                sync_dir,
                mode=mode,
                config=config,
                frames=frames,
                latches=latches,
                anchors=None,
                calibration=config["calibration"],
                errors=errors,
                conclusion=(
                    "diagnostic_capture_only_unpaired_until_calibrated"
                    if mode == "camera_timestamp_xps_latch"
                    else "camera_timestamp_only"
                ),
            )
            self.log_info(
                f"同步数据已写入 {sync_dir}: frames={report.get('camera_frames_total')}, "
                f"latches={report.get('latch_records')}, paired={report.get('paired_frames')}, "
                f"errors={len(report.get('errors', []))}"
            )
        except Exception as exc:
            self.log_error(f"同步数据写盘失败 ({sync_dir}): {exc}")
            errors.append(f"sync_write_failed: {exc}")
            self._refresh_sync_status(
                final_text=f"同步 {mode} 写盘失败: {exc}；接收 {len(frames)}，保存匹配 {matched_saved}，锁存 {len(latches)}"
            )
            raise
        try:
            h5_path = os.path.join(self.save_dir, self.current_scan_h5_name)
            if os.path.exists(h5_path):
                with h5py.File(h5_path, "r+") as f:
                    f.attrs["sync_mode"] = str(mode)
                    f.attrs["sync_dir"] = os.path.relpath(sync_dir, self.save_dir)
        except Exception as exc:
            self.log_warning(f"写入 H5 同步元数据失败: {exc}")
        self._refresh_sync_status(
            final_text=(
                f"同步 {mode} 完成：接收 {report.get('camera_frames_total')}，"
                f"保存匹配 {report.get('camera_frames_saved')}，"
                f"时间戳有效 {report.get('camera_frames_valid')}，"
                f"锁存 {report.get('latch_records')}，配对 {report.get('paired_frames')}，"
                f"异常 {len(report.get('errors', []))}；{sync_dir}"
            )
        )

    def _on_fly_path_changed(self, *args):
        """选择 R2 预验证轨迹时固定其物理轴序和名义参数。"""
        r2_case = self._fly_r2_case()
        if not r2_case:
            self.combo_fly_axis.setEnabled(True)
            for w in (self.fly_fast_range, self.fly_slow_step, self.fly_slow_steps):
                w.setEnabled(True)
            self._update_fly_calc()
            self._update_fly_plan()
            return
        info = get_r2_info(r2_case) or {}
        # R2 固定 Y 快轴；先把速度上限切到 Y 轴（控制器上报 200 mm/s）。
        self.combo_fly_axis.blockSignals(True)
        try:
            self.combo_fly_axis.setCurrentIndex(1)
        finally:
            self.combo_fly_axis.blockSignals(False)
        self.combo_fly_axis.setEnabled(False)
        self._update_fly_speed_limit()
        # 未连接控制器时 spin 的默认上限仍是 X 轴的 2.5；R2 的 Y 轴名义速度需保留。
        self.spin_fly_speed.setMaximum(max(200.0, self.spin_fly_speed.maximum()))
        self.fly_fast_range.setText("38")
        self.fly_slow_step.setText("0.8")
        self.fly_slow_steps.blockSignals(True)
        self.fly_slow_steps.setValue(30)
        self.fly_slow_steps.blockSignals(False)
        updates = (
            (self.spin_fly_speed, "setValue", float(info.get("speed_mm_s", 50))),
            (self.spin_fly_exposure, "setValue", 0.4),
            (self.spin_fly_pixel, "setValue", 6.5),
            (self.spin_fly_period, "setValue", 11.73),
            (self.spin_fly_accel, "setValue", 450.0),
        )
        for widget, method, value in updates:
            widget.blockSignals(True)
            try:
                getattr(widget, method)(value)
            finally:
                widget.blockSignals(False)
        for w in (self.fly_fast_range, self.fly_slow_step, self.fly_slow_steps):
            w.setEnabled(False)
        self._update_fly_calc()
        self._update_fly_plan()
        self._refresh_fly_period_min()
        self.log_success(
            f"已选择 R2 {r2_case}：物理 X 慢轴 MFA-CC，物理 Y 快轴 IMS300CCHA；"
            "名义曝光 0.4 ms，帧周期 11.73 ms；开始前需 X≤1 mm 且已完成 home"
        )

    def _update_fly_calc(self):
        """按所选模式推算模糊像素 / 速度 / 曝光 / 帧距，并刷新结果标签。"""
        if getattr(self, "_fly_updating", False):
            return
        self._fly_updating = True
        try:
            pixel_mm = max(1e-6, float(self.spin_fly_pixel.value()) / 1000.0)
            # 与 H5 记录/其他模块共用同一像素尺寸
            self.pixel_size = pixel_mm
            period = self._fly_frame_period()
            reverse = self.combo_fly_mode.currentText().startswith("反算")
            known = self.combo_fly_known.currentText()
            self.combo_fly_known.setEnabled(reverse)

            if not reverse:
                # 常规：速度 + 曝光 -> 模糊像素、帧距
                self._set_fly_field_state(self.spin_fly_speed, False)
                self._set_fly_field_state(self.spin_fly_exposure, False)
                self._set_fly_field_state(self.spin_fly_blur, True)
                self._set_fly_field_state(self.spin_fly_spacing, True)
                speed = self.spin_fly_speed.value()
                exposure_ms = self.spin_fly_exposure.value()
                blur = speed * (exposure_ms / 1000.0) / pixel_mm
                self._set_fly_spin(self.spin_fly_blur, blur)
                self._set_fly_spin(self.spin_fly_spacing, speed * period)
            elif known.startswith("已知速度"):
                # 反算：模糊 + 速度 -> 曝光
                self._set_fly_field_state(self.spin_fly_speed, False)
                self._set_fly_field_state(self.spin_fly_exposure, True)
                self._set_fly_field_state(self.spin_fly_blur, False)
                self._set_fly_field_state(self.spin_fly_spacing, True)
                blur = self.spin_fly_blur.value()
                speed = self.spin_fly_speed.value()
                exposure_ms = blur * pixel_mm / speed * 1000.0 if speed > 0 else 0.0
                self._set_fly_spin(self.spin_fly_exposure, exposure_ms)
                self._set_fly_spin(self.spin_fly_spacing, speed * period)
                # 反算出的曝光同样要下发相机，否则预览里看不到该曝光下的光子数
                if exposure_ms > 0:
                    timer = getattr(self, '_fly_exposure_timer', None)
                    if timer is not None:
                        timer.start()
            elif known.startswith("已知帧距"):
                # 反算：帧距 + 曝光 -> 速度（模糊随之确定）
                self._set_fly_field_state(self.spin_fly_speed, True)
                self._set_fly_field_state(self.spin_fly_exposure, False)
                self._set_fly_field_state(self.spin_fly_blur, True)
                self._set_fly_field_state(self.spin_fly_spacing, False)
                spacing = self.spin_fly_spacing.value()
                exposure_ms = self.spin_fly_exposure.value()
                speed = spacing / period if period > 0 else 0.0
                speed = min(speed, self.spin_fly_speed.maximum())
                self._set_fly_spin(self.spin_fly_speed, speed)
                blur = speed * (exposure_ms / 1000.0) / pixel_mm
                self._set_fly_spin(self.spin_fly_blur, blur)
            else:
                # 反算：模糊 + 曝光 -> 速度
                self._set_fly_field_state(self.spin_fly_speed, True)
                self._set_fly_field_state(self.spin_fly_exposure, False)
                self._set_fly_field_state(self.spin_fly_blur, False)
                self._set_fly_field_state(self.spin_fly_spacing, True)
                blur = self.spin_fly_blur.value()
                exposure_ms = self.spin_fly_exposure.value()
                speed = blur * pixel_mm / (exposure_ms / 1000.0) if exposure_ms > 0 else 0.0
                self._set_fly_spin(self.spin_fly_speed, speed)
                self._set_fly_spin(self.spin_fly_spacing, speed * period)

            blur = self.spin_fly_blur.value()
            speed = self.spin_fly_speed.value()
            exposure_ms = self.spin_fly_exposure.value()
            spacing = self.spin_fly_spacing.value()
            stage_um = speed * (exposure_ms / 1000.0) * 1000.0
            self.lbl_fly_result.setText(
                f"模糊 {blur:.2f} px ｜ 速度 {speed:g} mm/s ｜ 曝光 {exposure_ms:g} ms ｜ "
                f"帧距 {spacing:.4f} mm（帧周期 {period * 1000:g} ms，"
                f"曝光内位移 {stage_um:.2f} µm）"
            )

            # 线长不足时位移台到不了设定速度，实际模糊会明显小于公式值，
            # 这里按“线长 + 加速度”估算实际峰值速度并给出提示。
            plan = self._fly_plan()
            line_length = float(plan["line_length"]) if plan else 0.0
            accel = 7.5
            if plan and self.motion is not None and hasattr(self.motion, "axis_accel"):
                try:
                    accel = float(self.motion.axis_accel(plan["axis"]) or accel)
                except Exception:
                    pass
            v_peak = speed
            if line_length > 0 and accel > 0 and speed > 0:
                v_peak = min(speed, (accel * line_length) ** 0.5)
            blur_actual = v_peak * (exposure_ms / 1000.0) / pixel_mm
            speed_limited = speed > 0 and v_peak < speed * 0.98

            if speed_limited:
                self.lbl_fly_result.setStyleSheet("font-weight: bold; color: #c0392b;")
                self.lbl_fly_hint.setText(
                    f"线长 {line_length:g} mm、加速度 {accel:g} mm/s²：实际峰值约 "
                    f"{v_peak:.2f} mm/s（设定 {speed:g}），实际模糊约 "
                    f"{blur_actual:.2f} px"
                )
            elif blur > 1.0:
                self.lbl_fly_result.setStyleSheet("font-weight: bold; color: #c0392b;")
                self.lbl_fly_hint.setText(
                    f"模糊(px) = 速度(mm/s) × 曝光(s) ÷ {pixel_mm:.4f} mm；"
                    "当前 >1 px，运动模糊会明显"
                )
            else:
                self.lbl_fly_result.setStyleSheet("font-weight: bold; color: #007BFF;")
                self.lbl_fly_hint.setText(
                    f"模糊(px) = 速度(mm/s) × 曝光(s) ÷ {pixel_mm:.4f} mm"
                )
        finally:
            self._fly_updating = False

    def _fly_r2_case(self):
        """当前是否选择了预验证 R2 轨迹；返回 case 名或 None。"""
        combo = getattr(self, "combo_fly_path", None)
        if combo is None:
            return None
        idx = combo.currentIndex()
        if idx < 2:
            return None
        cases = r2_cases()
        if idx - 2 >= len(cases):
            return None
        return cases[idx - 2]["case"]

    def _fly_uniform_mode(self) -> bool:
        """新“逐行往返（匀速范围+加速保护）”模式。"""
        combo = getattr(self, "combo_fly_path", None)
        return bool(combo is not None and combo.currentText().startswith("逐行往返（匀速"))

    def get_fly_scan_settings(self):
        """返回当前飞扫参数，供运动/采集时序与记录使用。"""
        idx = (
            self.combo_fly_path.currentIndex()
            if getattr(self, "combo_fly_path", None) is not None
            else 0
        )
        r2_case = self._fly_r2_case()
        return {
            "axis": "X" if self.combo_fly_axis.currentText().startswith("X") else "Y",
            "mode": self.combo_fly_mode.currentText(),
            "speed_mm_s": float(self.spin_fly_speed.value()),
            "accel_mm_s2": float(self.spin_fly_accel.value()),
            "guard_mm": float(self.spin_fly_guard.value()),
            "exposure_ms": float(self.spin_fly_exposure.value()),
            "blur_px": float(self.spin_fly_blur.value()),
            "spacing_mm": float(self.spin_fly_spacing.value()),
            "pvt": bool(idx == 1 or r2_case is not None),
            "uniform_mode": self._fly_uniform_mode(),
            "r2_case": r2_case,
            "fast_range_mm": float(self.fly_fast_range.text() or 0.0),
            "slow_step_mm": float(self.fly_slow_step.text() or 0.0),
            "slow_steps": int(self.fly_slow_steps.value()),
            "frame_period_ms": float(self._fly_frame_period() * 1000.0),
            "pixel_size_mm": max(1e-6, float(self.spin_fly_pixel.value()) / 1000.0),
        }

    # ---------------- 飞行扫描：范围、预计与实际 ----------------
    def _fly_plan(self):
        """按“飞行扫描”页的范围/步长计算行数、行位置和线长。"""
        r2_case = self._fly_r2_case()
        if r2_case:
            return {
                "axis": 1,
                "range_x": 24.0,
                "range_y": 38.0,
                "step": 0.8,
                "line_length": 38.0,
                "cross_length": 24.0,
                "lines": 31,
                "positions": list(np.linspace(-19.0, 19.0, 31)),
                "row_spacing": 24.0 / 30.0,
                "r2_case": r2_case,
            }
        try:
            fast_range = float(self.fly_fast_range.text())
            step = float(self.fly_slow_step.text())
            steps = int(self.fly_slow_steps.value())
        except (TypeError, ValueError):
            return None
        if fast_range <= 0 or step <= 0 or steps < 1:
            return None
        axis = 0 if self.combo_fly_axis.currentText().startswith("X") else 1
        cross_length = step * steps
        lines = steps + 1
        positions = [
            -cross_length / 2.0 + k * step for k in range(lines)
        ]
        range_x = fast_range if axis == 0 else cross_length
        range_y = cross_length if axis == 0 else fast_range
        uniform_mode = self._fly_uniform_mode()
        travel_length = fast_range
        if uniform_mode:
            try:
                v = max(1e-4, float(self.spin_fly_speed.value()))
                a = max(0.01, float(self.spin_fly_accel.value()))
                g = max(0.0, float(self.spin_fly_guard.value()))
                travel_length = fast_range + 2.0 * (v * v / (2.0 * a) + g)
            except Exception:
                travel_length = fast_range
        return {
            "axis": axis,
            "range_x": range_x,
            "range_y": range_y,
            "fast_range": fast_range,
            "travel_length": travel_length,
            "uniform_mode": uniform_mode,
            "cross_length": cross_length,
            "step": step,
            "steps": steps,
            "slow_step": step,
            "slow_steps": steps,
            "line_length": fast_range,
            "lines": lines,
            "positions": positions,
            "row_spacing": step,
        }

    def _update_fly_plan(self):
        """刷新“预计”文本：行数、每行帧数、总帧数与行位置。"""
        plan = self._fly_plan()
        if plan is None:
            self._fly_planned_total = 0
            self.lbl_fly_plan.setText("范围/步长无效（需 > 0）")
            return

        r2_case = plan.get("r2_case")
        if r2_case:
            info = get_r2_info(r2_case) or {}
            period = self._fly_frame_period()
            total = int(info.get("frames", 0) or round(info.get("duration_s", 0.0) / period))
            self._fly_planned_total = total
            self._fly_per_line = 0
            self.lbl_fly_plan.setText(
                f"R2 {r2_case}：{info.get('duration_s', 0.0):.3f} s，"
                f"{total} 帧；31 行，慢轴 X 行程 24 mm，快轴 Y 行程 38 mm；"
                f"帧周期 {period * 1000:g} ms，曝光 {self.spin_fly_exposure.value():g} ms"
            )
            self.lbl_fly_plan.setStyleSheet("color: #007BFF;")
            self.lbl_fly_plan.setToolTip(
                "R2 轨迹已通过 MultipleAxesPVTVerification；"
                "物理 X=慢轴 MFA-CC，物理 Y=飞扫轴 IMS300CCHA。"
            )
            timer = getattr(self, "_fly_preview_timer", None)
            if timer is not None:
                timer.start()
            return

        period = self._fly_frame_period()
        speed = max(1e-4, float(self.spin_fly_speed.value()))
        if plan.get("uniform_mode"):
            accel = max(0.01, float(self.spin_fly_accel.value()))
            guard = max(0.0, float(self.spin_fly_guard.value()))
            d_acc = speed * speed / (2.0 * accel)
            travel = float(plan["fast_range"]) + 2.0 * (d_acc + guard)
            line_seconds = (
                2.0 * speed / accel
                + float(plan["fast_range"]) / speed
                + 2.0 * guard / speed
            )
            per_line = max(1, int(round(line_seconds / period)))
            total = per_line * plan["lines"]
            self._fly_planned_total = total
            self._fly_per_line = per_line
            self.lbl_fly_plan.setText(
                f"新匀速模式：{plan['lines']} 行 × 约 {per_line} 帧 ≈ {total} 帧；"
                f"快轴匀速段 {plan['fast_range']:g} mm，"
                f"加速段 {d_acc:.3f} mm/侧，保护段 {guard:g} mm/侧，"
                f"实际行程 {travel:.3f} mm；慢轴步长 {plan['step']:g} mm × "
                f"{plan['steps']} 步；帧周期 {period * 1000:g} ms"
            )
            self.lbl_fly_plan.setStyleSheet("color: #007BFF;")
            self.lbl_fly_plan.setToolTip(
                "快轴在匀速段内按设定速度运动；加速段和保护段在匀速段两侧伸出。"
            )
            timer = getattr(self, "_fly_preview_timer", None)
            if timer is not None:
                timer.start()
            return

        accel = 7.5  # XPS 默认最大加速度 mm/s²
        if self.motion is not None and hasattr(self.motion, "axis_accel"):
            try:
                accel = self.motion.axis_accel(plan["axis"]) or accel
            except Exception:
                pass
        accel = max(0.1, float(accel))
        # 按梯形/三角形速度曲线估算每行耗时：短线到不了设定速度，
        # 实际是“加速-（匀速）-减速”，比单纯 线长/速度 更准。
        _, _, line_seconds = self._fly_motion_phase(
            plan["line_length"], speed, accel
        )
        per_line = max(1, int(round(line_seconds / period)))
        total = per_line * plan["lines"]
        self._fly_planned_total = total
        self._fly_per_line = per_line

        axis_name = "X" if plan["axis"] == 0 else "Y"
        cross_name = "Y" if plan["axis"] == 0 else "X"
        shown = ", ".join(f"{p:.3f}" for p in plan["positions"][:6])
        if plan["lines"] > 6:
            shown += ", …"
        row_spacing = plan.get("row_spacing", 0.0)
        frame_spacing = speed * period  # 沿飞扫方向每帧走过的距离
        sparse = row_spacing > 0 and frame_spacing > row_spacing * 1.5
        text = (
            f"{plan['lines']} 行 × 约 {per_line} 帧 ≈ {total} 帧；"
            f"飞扫轴 {axis_name} 线长 {plan['line_length']:g} mm，"
            f"{cross_name} 行位置 {shown} mm；"
            f"行距 {row_spacing:.3f} mm，沿行帧距 ≈ {frame_spacing:.3f} mm"
        )
        if sparse:
            text += "（沿行采样比行距稀）"
        self.lbl_fly_plan.setText(text)
        self.lbl_fly_plan.setStyleSheet(
            "color: #c0392b;" if sparse else "color: #333;"
        )
        self.lbl_fly_plan.setToolTip(
            f"按当前帧周期 {period * 1000:.1f} ms 估算；"
            "步长只决定行间距，沿飞扫方向的帧距 = 速度 × 帧周期"
        )
        # 预计点数/位置变了，路径预览跟着重绘（防抖）
        timer = getattr(self, "_fly_preview_timer", None)
        if timer is not None:
            timer.start()

    def _build_fly_scanner(self):
        """用飞行扫描页自己的范围/步长生成矩形扫描器。"""
        plan = self._fly_plan()
        if plan is None:
            raise ValueError("请检查范围 X/Y 与步长，必须为大于 0 的数字")
        from Scanner import Scanner

        fast_total = float(
            plan.get("travel_length")
            or plan.get("fast_range")
            or plan.get("line_length")
            or 0.0
        )
        axis = plan["axis"]
        scan_x = fast_total if axis == 0 else plan["cross_length"]
        scan_y = plan["cross_length"] if axis == 0 else fast_total
        scanner = Scanner(
            step=plan["step"],
            scan_range_x=scan_x,
            scan_range_y=scan_y,
            mode="rectangle",
        )
        self.log_success(
            f"生成飞行扫描路径: 矩形, {plan['lines']} 行, "
            f"快轴 {'总行程' if plan.get('uniform_mode') else '范围'} {fast_total:g} mm, "
            f"慢轴 步长 {plan['step']:g} mm × {plan['steps']} 步"
        )
        return scanner

    @staticmethod
    def _fly_motion_phase(length, speed, accel):
        """返回 (加速时间, 匀速时间, 总时间)：梯形/三角形速度曲线。"""
        length = max(0.0, float(length))
        speed = max(1e-6, float(speed))
        accel = max(1e-6, float(accel))
        if length * accel >= speed * speed:
            t_a = speed / accel
            s_a = 0.5 * accel * t_a * t_a
            t_c = max(0.0, (length - 2 * s_a) / speed)
        else:  # 线太短，未到设定速度就开始减速（三角形）
            t_a = math.sqrt(length / accel)
            t_c = 0.0
        return t_a, t_c, 2 * t_a + t_c

    @classmethod
    def _fly_profile_positions(cls, n, length, speed, accel):
        """按匀加速/匀速/匀减速曲线给出 n 帧对应的沿行位移（0..length）。"""
        n = max(1, int(n))
        length = max(0.0, float(length))
        if length <= 0 or n == 1:
            return np.zeros(n, dtype=float)
        t_a, t_c, total = cls._fly_motion_phase(length, speed, accel)
        speed = max(1e-6, float(speed))
        accel = max(1e-6, float(accel))
        s_a = 0.5 * accel * t_a * t_a
        times = np.linspace(0.0, total, n)
        pos = np.empty(n, dtype=float)
        for i, t in enumerate(times):
            if t <= t_a:
                pos[i] = 0.5 * accel * t * t
            elif t <= t_a + t_c:
                pos[i] = s_a + speed * (t - t_a)
            else:
                t_dec = min(total, t) - (t_a + t_c)
                pos[i] = length - 0.5 * accel * max(0.0, t_a - t_dec) ** 2
        return np.clip(pos, 0.0, length)

    def _fly_planned_points(self, samples_per_line=None):
        """飞扫预计采样点（蛇形走线），用于路径预览。

        每行的点数默认取“预计每行帧数”，这样图上的蓝点数量与实际会采到的
        帧数一致，而不是固定的装饰性采样点。
        """
        plan = self._fly_plan()
        if plan is None:
            return None
        line_length = float(plan.get("travel_length", plan["line_length"]))
        r2_case = plan.get("r2_case")
        if r2_case:
            try:
                traj = load_r2(r2_case)
                px = np.asarray(traj["x"], float) - 12.0
                py = np.asarray(traj["y"], float) - 19.0
                points = np.column_stack([px, py])
                if len(points) > 1500:
                    idx = np.linspace(0, len(points) - 1, 1500).astype(int)
                    points = points[idx]
                return points
            except Exception:
                return None
        # 控制器 PVT：预计轨迹必须画整条连续轨迹（含掉头段），
        # 不能再用逐行折线点，否则蓝线和实际红点对不上。
        if (
            getattr(self, "combo_fly_path", None) is not None
            and self.combo_fly_path.currentIndex() == 1
            and len(plan["positions"]) >= 2
        ):
            try:
                cross_length = float(plan["cross_length"])
                step = max(
                    1e-6,
                    cross_length / max(1, len(plan["positions"]) - 1),
                )
                traj = generate_flyscan(
                    vx=max(1e-4, float(self.spin_fly_speed.value())),
                    vy=2.5, ax=450.0, ay=7.5,
                    dx=line_length, dy=step,
                    rows=len(plan["positions"]), dt=0.002,
                )
                fast = np.asarray(traj["x"], float)
                slow = np.asarray(traj["y"], float)
                if plan["axis"] == 0:
                    px = fast - line_length / 2.0
                    py = slow - cross_length / 2.0
                else:
                    px = slow - cross_length / 2.0
                    py = fast - line_length / 2.0
                points = np.column_stack([px, py])
                if len(points) > 1500:
                    idx = np.linspace(0, len(points) - 1, 1500).astype(int)
                    points = points[idx]
                return points
            except Exception:
                pass
        if samples_per_line is None:
            samples_per_line = int(getattr(self, "_fly_per_line", 0) or 24)
        samples_per_line = max(2, min(int(samples_per_line), 500))
        speed = max(1e-4, float(self.spin_fly_speed.value()))
        if plan.get("uniform_mode"):
            accel = max(0.01, float(self.spin_fly_accel.value()))
        else:
            accel = 7.5
            if self.motion is not None and hasattr(self.motion, "axis_accel"):
                try:
                    accel = float(self.motion.axis_accel(plan["axis"]) or accel)
                except Exception:
                    pass
        accel = max(0.1, accel)
        # 加速段/减速段走得慢、帧更密，按速度曲线算每帧的实际位置
        offsets = self._fly_profile_positions(
            samples_per_line, line_length, speed, accel
        )
        points = []
        for k, cross in enumerate(plan["positions"]):
            if k % 2 == 0:
                along = -line_length / 2.0 + offsets
            else:
                along = line_length / 2.0 - offsets
            if plan["axis"] == 0:
                points.extend((x, cross) for x in along)
            else:
                points.extend((cross, y) for y in along)
        return np.asarray(points, dtype=float)

    def _render_fly_preview_pixmap(self, figsize=(4.2, 3.4), dpi=150):
        """渲染飞扫路径图（预计点 + 实际点），返回 QPixmap。"""
        import matplotlib.pyplot as plt

        # 中文字体，避免图例出现方框
        plt.rcParams['font.sans-serif'] = [
            'Microsoft YaHei', 'SimHei', 'DejaVu Sans'
        ]
        plt.rcParams['axes.unicode_minus'] = False

        planned = self._fly_planned_points()
        actual = np.asarray(getattr(self, "_fly_actual_points", []), dtype=float)
        if actual.size == 0:
            actual = None

        fig, ax = plt.subplots(figsize=figsize, dpi=dpi)
        if planned is not None and len(planned):
            ax.plot(
                planned[:, 0], planned[:, 1], 'b.-', markersize=3,
                linewidth=0.7, alpha=0.55, label='预计'
            )
        if actual is not None:
            ax.plot(
                actual[:, 0], actual[:, 1], 'r.', markersize=3,
                alpha=0.85, label='实际'
            )
        ax.set_aspect('equal')
        ax.grid(True, linestyle=':', alpha=0.5)
        ax.set_xlabel('X (mm)', fontsize=8)
        ax.set_ylabel('Y (mm)', fontsize=8)
        ax.tick_params(labelsize=7)
        if (planned is not None and len(planned)) or actual is not None:
            # 图例放到坐标区上方，避免遮挡数据点
            ax.legend(
                loc='lower center', bbox_to_anchor=(0.5, 1.0),
                ncol=2, fontsize=7, frameon=False,
            )
        plt.tight_layout()

        buf = io.BytesIO()
        fig.savefig(buf, format='png', bbox_inches='tight', pad_inches=0.08)
        plt.close(fig)
        buf.seek(0)
        return QPixmap.fromImage(QImage.fromData(buf.getvalue()))

    def _draw_fly_preview(self, *_):
        """在飞扫页画出预计路径与实际采集点。"""
        label = getattr(self, "lbl_fly_preview", None)
        if label is None:
            return
        try:
            pixmap = self._render_fly_preview_pixmap()
            size = label.contentsRect().size()
            if size.width() > 0 and size.height() > 0:
                # 直接铺满预览区，不保持比例
                pixmap = pixmap.scaled(
                    size,
                    Qt.AspectRatioMode.IgnoreAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
            label.setPixmap(pixmap)
        except Exception as exc:
            self.log_warning(f"飞扫路径预览绘制失败: {exc}")

    def _save_fly_preview_image(self, suffix):
        """把预计/实际采集点图保存到保存目录。"""
        try:
            pixmap = self._render_fly_preview_pixmap(figsize=(8.0, 6.0), dpi=120)
            path = os.path.join(self.save_dir, f"fly_path_{suffix}.png")
            pixmap.save(path, "PNG")
            self.log_info(f"飞扫路径图已保存: {path}")
        except Exception as exc:
            self.log_warning(f"保存飞扫路径图失败: {exc}")

    def _show_fly_preview_large(self):
        """点击预览图时，用大尺寸重新渲染并显示。"""
        try:
            pixmap = self._render_fly_preview_pixmap(figsize=(10.0, 7.5), dpi=110)
        except Exception as exc:
            self.log_warning(f"飞扫路径预览绘制失败: {exc}")
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("飞扫路径预览（放大）")
        layout = QVBoxLayout(dialog)
        label = QLabel()
        label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        label.setPixmap(
            pixmap.scaled(
                1000,
                780,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        )
        layout.addWidget(label)
        dialog.resize(1040, 820)
        dialog.exec()

    def _reset_fly_actual(self):
        self._fly_actual = {"frames": 0, "xmin": None, "xmax": None,
                            "ymin": None, "ymax": None}
        self._fly_actual_points = []
        self.lbl_fly_actual.setText("实际：0 帧")
        self.lbl_fly_actual.setStyleSheet("color: #333;")
        self._draw_fly_preview()
        self._save_fly_preview_image("plan")

    def _update_fly_actual(self, cur_x, cur_y, frame_index=None):
        """飞扫更新“实际”文本（帧数 + 位置范围）。"""
        actual = self._fly_actual
        if frame_index is None:
            actual["frames"] += 1
        else:
            actual["frames"] = max(int(actual["frames"]), int(frame_index))
        self._fly_actual_points.append((float(cur_x), float(cur_y)))
        for key, value in (("xmin", cur_x), ("xmax", cur_x),
                           ("ymin", cur_y), ("ymax", cur_y)):
            old = actual[key]
            if old is None:
                actual[key] = value
            elif key.endswith("min"):
                actual[key] = min(old, value)
            else:
                actual[key] = max(old, value)
        self.lbl_fly_actual.setText(
            f"{actual['frames']} 帧；"
            f"X {actual['xmin']:.3f}..{actual['xmax']:.3f} mm，"
            f"Y {actual['ymin']:.3f}..{actual['ymax']:.3f} mm"
        )
        # 绘图较重，实际点最多每 0.5 s 刷新一次
        now = time.monotonic()
        if now - getattr(self, "_fly_preview_last", 0.0) >= 0.5:
            self._fly_preview_last = now
            self._draw_fly_preview()

    # ---------------- 飞行扫描曝光 ----------------
    def _on_fly_exposure_changed(self):
        # 与主界面曝光同步，两边数值一起变
        if abs(self.exposure_spin.value() - self.spin_fly_exposure.value()) > 1e-9:
            self.exposure_spin.blockSignals(True)
            try:
                self.exposure_spin.setValue(self.spin_fly_exposure.value())
            finally:
                self.exposure_spin.blockSignals(False)
        # 防抖后直接下发相机，预览立刻反映光子数变化
        self._fly_exposure_timer.start()

    def _apply_fly_exposure(self):
        if self.camera is None or self.scan_in_progress:
            return
        exposure_ms = float(self.spin_fly_exposure.value())
        # 同步主曝光框，扫描结束恢复预览时不会切回旧值
        self.exposure_spin.blockSignals(True)
        self.exposure_spin.setValue(exposure_ms)
        self.exposure_spin.blockSignals(False)
        try:
            with self.camera_lock:
                if self.live_worker is not None and self.live_worker.isRunning():
                    self.live_worker.request_exposure(exposure_ms / 1000.0)
                else:
                    self.camera.set_ex_time(exposure_ms / 1000.0)
            self.log_info(f"飞扫曝光: {exposure_ms:g} ms")
            # 注意：不要在这里用 camera.get_frame_period() 回写“帧周期”框。
            # 预览线程会把相机压到 25 fps（40 ms），曝光一变就把用户设的
            # 13 ms 等飞扫帧周期覆盖成 40 ms，扫描计划随之出错。
            self._update_fly_calc()
            self._update_fly_plan()
            self._refresh_fly_period_min()
        except Exception as exc:
            self.log_error(f"设置飞扫曝光失败: {exc}")

    def clean_scan_backups(self):
        """删除当前扫描目录的历史备份（__backup_* 和 _backup_*）。"""
        root = Path(self.save_dir).resolve()
        base = root.name
        candidates = list(root.parent.glob(f"{base}__backup_*"))
        candidates += list(root.glob("_backup_*"))
        candidates = [p for p in candidates if p.is_dir()]
        if not candidates:
            self.log_info("当前目录没有历史备份")
            return
        text = "\n".join(str(p) for p in candidates[:10])
        if len(candidates) > 10:
            text += f"\n... 共 {len(candidates)} 个"
        ans = QMessageBox.question(
            self, "清理备份",
            f"确定删除以下备份目录？\n{text}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ans != QMessageBox.StandardButton.Yes:
            return
        ok = 0
        for p in candidates:
            try:
                shutil.rmtree(p)
                ok += 1
            except Exception as exc:
                self.log_warning(f"删除备份失败 {p}: {exc}")
        self.log_success(f"已删除 {ok}/{len(candidates)} 个备份目录")

    def select_folder(self):
        path = QFileDialog.getExistingDirectory(self, "选择保存目录")
        if path:
            self.save_dir_edit.setText(path)
            self.save_dir = path

    def on_manual_save(self):
        """响应'保存'按钮：保存当前视图为 tif 并写入 h5"""
        if not self.confirm_directory():
            return
        
        if not self.camera:
            self.log_error("相机未连接")
            return
        
        final_name = "scandata"
        if final_name.strip(): 
            self._manual_dark_source = "none"
            self._manual_dark_tiff = ""
            msg = QMessageBox(None)
            msg.setWindowTitle("采集检查")
            msg.setText("是否需要采集暗场图")
            msg.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
            btn_no = msg.button(QMessageBox.StandardButton.No)

            if self.cmi_dark is None:
                btn_no.setEnabled(False)
                btn_no.setText("No (已禁用)")
            result = msg.exec()

            if result == QMessageBox.StandardButton.Yes:
                self.cmi_dark = self._read_fresh_camera_frame()
                if self.cmi_dark is None:
                    self.log_error("暗场采集失败：无法获取图像")
                    return
                self.cmi_dark = self.crop_image(self.cmi_dark)
                if self.cmi_dark is None:
                    self.log_error("暗场采集失败：图像裁剪失败") 
                    return

                if not os.path.exists(self.save_dir):
                    os.makedirs(self.save_dir)
                try:
                    raw_data_dir = os.path.join(self.save_dir, "raw_data")
                    os.makedirs(raw_data_dir, exist_ok=True)
                    save_path = os.path.join(raw_data_dir, f"scandata_dark.tif")
                    _save_raw_tif(save_path, self.cmi_dark, self.bit_depth)
                    self._manual_dark_source = "captured_this_call"
                    self._manual_dark_tiff = os.path.join("raw_data", "scandata_dark.tif")
                    self._dark_captured_utc = time.strftime("%Y-%m-%dT%H:%M:%S")
                except Exception as e:
                    self.log_error(f"暗场保存失败: {e}")

                reply = QMessageBox.question(
                self, 
                "暗场采集完成", 
                "是否继续采集衍射图？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes
                )
                
                if reply == QMessageBox.StandardButton.No:
                    self.log_info("采集已取消")
                    return
            elif self.cmi_dark is not None:
                # 复用当前会话已有暗场
                self._manual_dark_source = "reused_session"

            roi_img, cur_x, cur_y = self.save_current_frame(base_name=final_name)
            if roi_img is None:
                self.log_error("无法获取图像数据，保存中止")
                return

            # 按实际写出的数组标记处理状态：有暗场才扣暗并截断
            if self.cmi_dark is not None:
                diff = roi_img.astype(np.float32) - self.cmi_dark.astype(np.float32)
                save_img = np.clip(diff, 0, 65535).astype(np.uint16)
            else:
                save_img = roi_img.astype(np.uint16)

            target = self._manual_h5_target(final_name)
            with h5py.File(target, "a") as f:
                if "data" in f:
                    del f["data"]
                f.create_dataset(
                    "data", data=save_img,
                    compression="gzip", shuffle=True,
                )   # 单帧保持二维，兼容旧读取端；无损压缩不改变像素值
                f.attrs["frame_id"] = 0
                f.attrs["tiff_image_state"] = "raw"
                if os.path.exists(os.path.join(self.save_dir, "raw_data", f"{final_name}.tif")):
                    f.attrs["tiff_image_path"] = os.path.join("raw_data", f"{final_name}.tif")
                self._write_scan_attrs(f, kind="manual")
            self.log_success(
                f"手动单帧已保存: {os.path.basename(target)}（"
                f"{'已扣暗场' if self.cmi_dark is not None else '未扣暗场'}）"
            )

    def _manual_h5_target(self, base_name):
        """手动单帧的 H5 路径。

        目录里已有扫描文件（/data 为三维帧栈）时不覆盖它，另存为
        ``<base>_manual.h5``，避免手动保存把扫描数据删掉。
        """
        path = os.path.join(self.save_dir, f"{base_name}.h5")
        if not os.path.exists(path):
            return path
        is_stack = False
        try:
            with h5py.File(path, "r") as f:
                is_stack = "data" in f and f["data"].ndim == 3
        except Exception:
            is_stack = False
        if is_stack:
            alt = os.path.join(self.save_dir, f"{base_name}_manual.h5")
            self.log_warning(
                f"目录中已有扫描数据，手动单帧另存为 {os.path.basename(alt)}（不覆盖扫描文件）"
            )
            return alt
        return path

    def save_current_frame(self, base_name=None):
        """
        功能：
        1. 获取并裁剪图像
        2. 保存为 TIF (可视化用)
        3. 返回 (image_data, cur_x, cur_y) 供 Dataclass 或 H5 写入使用
        """
        if not self.camera: 
            return None

        try:
            # 1. 获取并裁剪图像
            with self.camera_lock:
                full_img = self.camera.read_newest_image()
            if full_img is None: 
                return None
            
            roi_img = self.crop_image(full_img)
            if roi_img is None: 
                return None
            
            # 获取当前坐标
            try:
                cur_x = float(self.stage_widget.target_x.text())
                cur_y = float(self.stage_widget.target_y.text())
            except:
                cur_x, cur_y = 0.0, 0.0

            # 2. 准备路径并保存 TIF
            if not base_name:
                base_name = f"capture_{int(time.time())}"
            # 确保没有后缀
            base_name = os.path.splitext(base_name)[0]

            if not os.path.exists(self.save_dir): 
                os.makedirs(self.save_dir)
            
            raw_data_dir = os.path.join(self.save_dir, "raw_data")
            os.makedirs(raw_data_dir, exist_ok=True)
            path_tif = os.path.join(raw_data_dir, f"{base_name}.tif")

            try:
                _save_raw_tif(path_tif, roi_img, self.bit_depth)
                self.log_info(f"图片已保存: {base_name}.tif")
            except Exception as e:
                self.log_warning(f"TIF保存失败: {e}")   

            # 3. 返回原始数据
            return roi_img, cur_x, cur_y

        except Exception as e:
            self.log_error(f"保存帧异常: {e}")
            traceback.print_exc()
            return None, 0, 0

    def closeEvent(self, event):
        """退出前安全停止取帧/扫描线程，避免 QThread 运行中被销毁。"""
        for thread in (getattr(self, 'loader_thread_stage', None), self.stage_init_thread):
            if thread is not None and thread.isRunning():
                event.ignore()
                QTimer.singleShot(300, self.close)
                return
        self.timer.stop()
        self._exposure_timer.stop()

        if self.live_worker is not None and not self._stop_live_preview(wait_ms=1000):
            event.ignore()
            QTimer.singleShot(300, self.close)
            return

        worker = getattr(self, 'worker', None)
        if worker is not None and worker.isRunning():
            worker.stop()
            if not worker.wait(1000):
                event.ignore()
                QTimer.singleShot(300, self.close)
                return

        if self.camera is not None:
            try:
                with self.camera_lock:
                    if hasattr(self.camera, 'close'):
                        self.camera.close()
                    elif hasattr(self.camera, 'stop_acquisition'):
                        self.camera.stop_acquisition()
            except Exception as e:
                self.log_warning(f"关闭相机时出现异常: {e}")
            finally:
                self.camera = None

        if self.motion is not None and hasattr(self.motion, 'close'):
            try:
                self.motion.close()
            except Exception as e:
                self.log_warning(f"关闭位移台时出现异常: {e}")
            finally:
                self.motion = None

        if getattr(self, "_timer_resolution_set", False):
            try:
                import ctypes

                ctypes.windll.winmm.timeEndPeriod(1)
            except Exception:
                pass
            self._timer_resolution_set = False

        super().closeEvent(event)

if __name__ == '__main__':
    app = QApplication(sys.argv)
    window = LogicWindow()
    window.show()
    sys.exit(app.exec())

