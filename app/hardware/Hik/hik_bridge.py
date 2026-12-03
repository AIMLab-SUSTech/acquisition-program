"""海康 MVS 相机的 Python 驱动（供 MATLAB 通过 py.* 调用）。

用法（Python）::

    from hardware.Hik.hik_bridge import HikCameraBridge
    cam = HikCameraBridge(0)
    cam.Camera_Open()
    cam.Camera_Set_exposure_time(0.02)
    img = cam.Camera_GetImage()      # numpy (H, W) uint16/uint8

用法（MATLAB）::

    pyenv('Version', 'C:\\Users\\admin\\miniconda3\\envs\\acq\\python.exe', ...
          'ExecutionMode', 'OutOfProcess');
    cam = HIK_Camera_Python('D:\\Images');

接口名与 CCD_HIK_V1 / HIK_Camera 保持一致，方便两者互换。
"""

from __future__ import annotations

import os
import sys
import time

import numpy as np


def _mvs_roots():
    roots = []
    env = os.environ.get("MVS_ROOT") or os.environ.get("MVS_PATH")
    if env:
        roots.append(env)
    for base in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles")):
        if base:
            roots.append(os.path.join(base, "MVS"))
    roots.append(r"E:\hikvision\MVS")
    seen = []
    for root in roots:
        if root and os.path.isdir(root) and root not in seen:
            seen.append(root)
    return seen


def _prepare_sdk():
    """把 MVS 的 Python 样例目录和原生运行库目录加入搜索路径。"""
    roots = _mvs_roots()
    for root in roots:
        samples = os.path.join(root, "Development", "Samples", "Python")
        if os.path.isdir(samples) and samples not in sys.path:
            sys.path.append(samples)
    runtime_dirs = []
    common = os.environ.get("CommonProgramFiles(x86)")
    if common:
        runtime_dirs.append(os.path.join(common, "MVS", "Runtime", "Win64_x64"))
    for root in roots:
        runtime_dirs.append(os.path.join(root, "Runtime", "Win64_x64"))
        runtime_dirs.append(os.path.join(root, "Development", "Bin", "win64"))
    for path in runtime_dirs:
        if os.path.isdir(path):
            try:
                os.add_dll_directory(path)
            except (AttributeError, OSError):
                pass
            os.environ["PATH"] = path + os.pathsep + os.environ.get("PATH", "")


_prepare_sdk()

try:
    from MvImport.MvCameraControl_class import MvCamera
    from MvImport.CameraParams_const import MV_USB_DEVICE, MV_GIGE_DEVICE
    from MvImport.PixelType_header import (
        PixelType_Gvsp_Mono8,
        PixelType_Gvsp_Mono10,
        PixelType_Gvsp_Mono12,
        PixelType_Gvsp_Mono16,
        PixelType_Gvsp_RGB8_Packed,
    )
    from MvImport.CameraParams_header import (
        MV_CC_DEVICE_INFO_LIST,
        MVCC_ENUMVALUE,
        MVCC_FLOATVALUE,
        MVCC_INTVALUE_EX,
        MV_FRAME_OUT_INFO_EX,
    )
    from MvImport.MvErrorDefine_const import MV_OK
except Exception as exc:  # pragma: no cover - 只在缺 SDK 时触发
    raise ImportError(
        "无法导入海康 MVS Python SDK；请安装 MVS 并把 MVS_ROOT 指向安装目录。"
    ) from exc


class HikCameraBridge:
    """与 MATLAB 驱动同名的一套 Python 接口。"""

    def __init__(self, camera_index: int = 0):
        self.Camera_index = int(camera_index)  # Python 从 0 开始
        self.cam = None
        self.is_opened = False
        self.is_streaming = False
        self.ImgFileSave_path = os.path.join(os.getcwd(), "ImgFileSave_folder")
        self.Timeout_ms = 1000
        self.exposure_time = 0.003
        self.Frame_period = 0.0
        self.BitDepth = 0
        self.Image_Width = 0
        self.Image_Height = 0
        self.last_image = None

    # ------------------------------------------------------------------
    def Camera_Connect(self) -> bool:
        if self.is_opened:
            return True
        ret = MvCamera.MV_CC_Initialize()
        if ret != MV_OK:
            raise RuntimeError(f"MV_CC_Initialize 失败: 0x{ret & 0xFFFFFFFF:08X}")
        devices = MV_CC_DEVICE_INFO_LIST()
        ret = MvCamera.MV_CC_EnumDevices(MV_USB_DEVICE | MV_GIGE_DEVICE, devices)
        if ret != MV_OK:
            raise RuntimeError(f"枚举相机失败: 0x{ret & 0xFFFFFFFF:08X}")
        if devices.nDeviceNum == 0:
            raise RuntimeError("未发现海康相机，请检查连接和驱动")
        if self.Camera_index >= devices.nDeviceNum:
            raise RuntimeError(
                f"只有 {devices.nDeviceNum} 台相机，索引 {self.Camera_index} 越界"
            )
        info = devices.pDeviceInfo[self.Camera_index]
        self.cam = MvCamera()
        ret = self.cam.MV_CC_CreateHandle(info.contents)
        if ret != MV_OK:
            raise RuntimeError(f"创建设备句柄失败: 0x{ret & 0xFFFFFFFF:08X}")
        ret = self.cam.MV_CC_OpenDevice()
        if ret != MV_OK:
            raise RuntimeError(f"打开设备失败: 0x{ret & 0xFFFFFFFF:08X}")
        self.is_opened = True
        if info.contents.nTLayerType == MV_GIGE_DEVICE:
            size = self.cam.MV_CC_GetOptimalPacketSize()
            if size > 0:
                self.cam.MV_CC_SetIntValueEx("GevSCPSPacketSize", size)
        return True

    def Camera_Open(self) -> bool:
        self.Camera_Connect()
        self.cam.MV_CC_SetEnumValue("AcquisitionMode", 2)  # 连续采集
        self.cam.MV_CC_SetEnumValue("TriggerMode", 0)
        for pixel_type in (PixelType_Gvsp_Mono12, PixelType_Gvsp_Mono10):
            if self.cam.MV_CC_SetEnumValue("PixelFormat", pixel_type) == MV_OK:
                break
        self._update_info()
        self.Camera_Set_exposure_time(self.exposure_time)
        self.Camera_Get_frame_period()
        return True

    def Camera_Start_Acquisition(self) -> bool:
        if self.is_streaming:
            return True
        self._update_info()
        ret = self.cam.MV_CC_StartGrabbing()
        if ret != MV_OK:
            raise RuntimeError(f"开始采集失败: 0x{ret & 0xFFFFFFFF:08X}")
        self.is_streaming = True
        self.Camera_Get_frame_period()
        return True

    def Camera_Stop_Acquisition(self) -> bool:
        if self.is_streaming:
            self.cam.MV_CC_StopGrabbing()
            self.is_streaming = False
        return True

    def Camera_Flush_ImageQueue(self) -> bool:
        if not self.is_streaming:
            return False
        return self.cam.MV_CC_ClearImageBuffer() == MV_OK

    # ------------------------------------------------------------------
    def _update_info(self) -> None:
        enum_val = MVCC_ENUMVALUE()
        if self.cam.MV_CC_GetEnumValue("PixelFormat", enum_val) == MV_OK:
            pixel = enum_val.nCurValue
            self.BitDepth = {
                PixelType_Gvsp_Mono8: 8,
                PixelType_Gvsp_Mono10: 10,
                PixelType_Gvsp_Mono12: 12,
                PixelType_Gvsp_Mono16: 16,
                PixelType_Gvsp_RGB8_Packed: 8,
            }.get(pixel, self.BitDepth or 12)
            self._pixel_format = pixel
        int_val = MVCC_INTVALUE_EX()
        if self.cam.MV_CC_GetIntValueEx("Width", int_val) == MV_OK:
            self.Image_Width = int(int_val.nCurValue)
        if self.cam.MV_CC_GetIntValueEx("Height", int_val) == MV_OK:
            self.Image_Height = int(int_val.nCurValue)

    def Camera_GetImage(self):
        self.Camera_Start_Acquisition()
        self._update_info()
        pixel = getattr(self, "_pixel_format", PixelType_Gvsp_Mono12)
        if pixel == PixelType_Gvsp_RGB8_Packed:
            channels, dtype = 3, np.uint8
        elif pixel == PixelType_Gvsp_Mono8:
            channels, dtype = 1, np.uint8
        else:
            channels, dtype = 2, np.uint16
        size = self.Image_Width * self.Image_Height * channels
        # ctypes 数组按 Payload 大小分配
        from ctypes import c_ubyte

        buffer = (c_ubyte * size)()
        frame = MV_FRAME_OUT_INFO_EX()
        wait_ms = max(self.Timeout_ms, int(self.exposure_time * 1000) + 1000)
        ret = self.cam.MV_CC_GetOneFrameTimeout(buffer, size, frame, wait_ms)
        if ret != MV_OK:
            raise RuntimeError(f"读取图像失败: 0x{ret & 0xFFFFFFFF:08X}")
        raw = bytes(bytearray(buffer))[: frame.nFrameLen]
        if channels == 3:
            img = np.frombuffer(raw, dtype=np.uint8).reshape(
                self.Image_Height, self.Image_Width, 3
            )
        else:
            img = np.frombuffer(raw, dtype=dtype).reshape(
                self.Image_Height, self.Image_Width
            )
        self.last_image = img
        return img

    def Camera_GetImageBytes(self):
        """给 MATLAB 用：返回 (bytes, height, width, dtype_str, channels)。"""
        img = self.Camera_GetImage()
        dtype = "uint8" if img.dtype == np.uint8 else "uint16"
        channels = 3 if img.ndim == 3 else 1
        return img.tobytes(), int(img.shape[0]), int(img.shape[1]), dtype, channels

    def Camera_Set_exposure_time(self, seconds: float) -> bool:
        self.Camera_Connect()
        value = MVCC_FLOATVALUE()
        if self.cam.MV_CC_GetFloatValue("ExposureTime", value) == MV_OK:
            us = min(max(float(seconds) * 1e6, value.fMin), value.fMax)
        else:
            us = float(seconds) * 1e6
        ret = self.cam.MV_CC_SetFloatValue("ExposureTime", us)
        if ret != MV_OK:
            raise RuntimeError(f"设置曝光失败: 0x{ret & 0xFFFFFFFF:08X}")
        self.exposure_time = us / 1e6
        self.Camera_Get_frame_period()
        if self.is_streaming:
            self.Camera_Flush_ImageQueue()
        return True

    def Camera_Get_exposure_time(self) -> float:
        value = MVCC_FLOATVALUE()
        if self.cam and self.cam.MV_CC_GetFloatValue("ExposureTime", value) == MV_OK:
            self.exposure_time = value.fCurValue / 1e6
        return self.exposure_time

    def Camera_Get_frame_period(self) -> float:
        value = MVCC_FLOATVALUE()
        for name in ("ResultingFrameRate", "AcquisitionFrameRate"):
            if self.cam and self.cam.MV_CC_GetFloatValue(name, value) == MV_OK:
                if value.fCurValue > 0:
                    self.Frame_period = 1.0 / value.fCurValue
                    return self.Frame_period
        return self.Frame_period

    def Camera_Get_bit_depth(self) -> int:
        self._update_info()
        return self.BitDepth

    def Camera_Save_Img(self, name: str, file_type: str = "tif", folder: str = "") -> str:
        if self.last_image is None:
            raise RuntimeError("请先调用 Camera_GetImage")
        folder = folder or self.ImgFileSave_path
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, f"{name}.{file_type.lstrip('.')}")
        try:
            import tifffile

            if path.lower().endswith((".tif", ".tiff")):
                tifffile.imwrite(path, self.last_image)
                return path
        except ImportError:
            pass
        from PIL import Image

        Image.fromarray(self.last_image).save(path)
        return path

    def Camera_Close(self) -> bool:
        return self.Camera_DisConnect()

    def Camera_DisConnect(self) -> bool:
        if self.cam is not None:
            if self.is_streaming:
                self.cam.MV_CC_StopGrabbing()
                self.is_streaming = False
            if self.is_opened:
                self.cam.MV_CC_CloseDevice()
                self.cam.MV_CC_DestroyHandle()
                self.is_opened = False
            self.cam = None
        return True

    def __del__(self):  # pragma: no cover
        try:
            self.Camera_DisConnect()
        except Exception:
            pass


if __name__ == "__main__":
    cam = HikCameraBridge(0)
    cam.Camera_Open()
    cam.Camera_Set_exposure_time(0.02)
    img = cam.Camera_GetImage()
    print("shape:", img.shape, "dtype:", img.dtype, "min/max:", int(img.min()), int(img.max()))
    print("period:", cam.Camera_Get_frame_period(), "bits:", cam.Camera_Get_bit_depth())
    cam.Camera_DisConnect()
