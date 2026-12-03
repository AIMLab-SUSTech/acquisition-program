import numpy as np
from abc import ABC, abstractmethod
import time


class Camera(ABC):
    def __init__(self):
        super().__init__()

    @abstractmethod
    def set_ex_time(self, ex_time):
        """设置曝光时间, ex_time : S"""
        pass

    @abstractmethod
    def start_acquisition(self):
        """开始图像采集"""
        pass

    @abstractmethod
    def read_newest_image(self):
        """读取最新的图像"""
        pass

    @abstractmethod
    def get_frame_period(self):
        """获取帧率，返回：S"""
        pass

def _open_uc480_camera(uc480_module, cam_id):
    """打开 uEye 相机，并兼容不同 uEye 驱动/pylablib 版本的颜色模式探测。

    部分 uEye 驱动对不支持的颜色模式返回 IS_NO_SUCCESS（1），而原版
    pylablib 只把 IS_INVALID_COLOR_FORMAT 当作“该模式不支持”，于是
    _check_all_color_modes / _set_auto_mono_color_mode 会直接抛错，
    表现为“相机无法连接”。

    这里只在打开相机期间把这两个返回码都当作“该模式不支持”，
    不改 site-packages，也不影响打开之后正常的曝光/取图错误。
    """
    try:
        from pylablib.devices.uc480 import uc480_defs
        from pylablib.devices.uc480.uc480_lib import get_lib, uc480LibError
    except Exception:
        return uc480_module.UC480Camera(cam_id, backend='ueye')

    try:
        library = get_lib('ueye')
        tolerated = {
            int(uc480_defs.ERROR.IS_INVALID_COLOR_FORMAT),
            int(uc480_defs.ERROR.IS_NO_SUCCESS),
        }
    except Exception:
        return uc480_module.UC480Camera(cam_id, backend='ueye')

    original = library.is_SetColorMode

    def tolerant_set_color_mode(hcam, mode, *args, **kwargs):
        try:
            return original(hcam, mode, *args, **kwargs)
        except uc480LibError as err:
            if getattr(err, 'code', None) in tolerated:
                return 0
            raise

    library.is_SetColorMode = tolerant_set_color_mode
    try:
        return uc480_module.UC480Camera(cam_id, backend='ueye')
    finally:
        library.is_SetColorMode = original


class IDS(Camera):
    # 扫描时使用软件触发：位移台到位后才曝光，避免读到运动中采集的旧帧
    # （旧实现读“最新帧”，相邻扫描点常常拿到上一位置甚至更早的图像）。
    supports_software_trigger = True
    read_waits_for_new_frame = True
    trigger_mode_settle_s = 0.0

    def __init__(self):
        from pylablib.devices import uc480

        # self.cam = uc480.UC480Camera(backend='ueye')
        super().__init__()
        print((uc480.list_cameras(backend='ueye')))
        # print(uc480.UC480Camera.get_all_color_modes())
        cam_id = uc480.list_cameras(backend='ueye')[0][0]
        self.cam = _open_uc480_camera(uc480, cam_id)
        self._trigger_mode = 'continuous'
        self._frame_timeout_s = 5.0
        try:
            # 尝试设置为 16-bit
            self.cam.set_color_mode('mono16') 
            self._current_bit_depth = 16
        except:
            # 如果不支持，回退到 12-bit
            self.cam.set_color_mode('mono12')
            self._current_bit_depth = 12
        try:
            # 12-bit 全幅需要限速，否则相机可能一帧都出不来
            self.cam.set_pixel_rate(7e7)
        except Exception as e:
            print(f'IDS 设置像素时钟失败（可忽略）：{e}')

    def set_pixel_rate(self, pixel_rate):
        try:
            self.cam.set_pixel_rate(pixel_rate)
        except Exception as e:
            print(f'设置pixel rate失败：{e}')

    def set_color_mode(self, color_mode):
        try:
            self.cam.set_color_mode(color_mode)
        except Exception as e:
            print(f'IDS设置颜色模式错误：{e}')

    def set_ex_time(self, ex_time):
        try:
            self.cam.set_exposure(ex_time)
        except Exception as e:
            print(f'IDS曝光时间设置失败：{e}')

    def snap(self):
        image = self.cam.snap()
        return image

    def start_acquisition(self):
        try:
            self.cam.start_acquisition()
        except Exception as e:
            print(f'IDS开始获取图像失败：{e}')

    def wait_for_frame(self, nframes=10):
        self.cam.wait_for_frame(nframes=nframes)

    def set_trigger_mode(self, mode):
        """切换连续采集 / 软件触发（每次触发一帧）。"""
        normalized = str(mode).strip().lower()
        if normalized not in {"continuous", "software"}:
            raise ValueError("触发模式仅支持 'continuous' 或 'software'")
        target = "software" if normalized == "software" else "int"
        try:
            self.cam.set_trigger_mode(target)
        except Exception as e:
            print(f'IDS 设置触发模式失败：{e}')
            return
        self._trigger_mode = normalized

    def trigger(self):
        """uEye 软触发：is_ForceTrigger 让相机立即曝光一帧。"""
        if self._trigger_mode != "software":
            raise RuntimeError("发送软触发前请先调用 set_trigger_mode('software')")
        try:
            self.cam.lib.is_ForceTrigger(self.cam.hcam)
        except Exception as e:
            print(f'IDS 软触发失败：{e}')

    def flush_image_queue(self):
        """丢弃已缓冲的未读帧，避免读到上一个扫描位置的图像。"""
        try:
            rng = self.cam.get_new_images_range()
            while rng:
                self.cam.read_multiple_images(rng=rng)
                rng = self.cam.get_new_images_range()
        except Exception as e:
            print(f'IDS 清空图像缓冲失败：{e}')
        return True

    def read_newest_image(self):
        try:
            image = self.cam.read_newest_image()
            if image is None:
                image = self._wait_or_recover()
            if image is None:
                return None
            # 复制一份，避免相机内部缓冲被后续帧覆盖
            return np.array(image, copy=True)
        except Exception as e:
            print(f'IDS获取图像失败：{e}')
            return None

    def _wait_or_recover(self):
        """等待一帧；软触发模式下若超时，补发触发并重启采集各一次。"""
        try:
            self.cam.wait_for_frame(nframes=1, timeout=self._frame_timeout_s)
            return self.cam.read_newest_image()
        except Exception:
            pass
        if self._trigger_mode != "software":
            return None
        # 偶发丢触发或 USB 传输中断：重启采集后再补一次
        try:
            self.cam.stop_acquisition()
            self.cam.start_acquisition()
            self.trigger()
            self.cam.wait_for_frame(nframes=1, timeout=self._frame_timeout_s)
            return self.cam.read_newest_image()
        except Exception as exc:
            print(f'IDS 重启采集后仍未取到图像：{exc}')
            return None


    def get_frame_period(self):
        return self.cam.get_frame_period()

    def set_frame_period(self, seconds):
        """设置帧周期（秒），返回实际生效值；低于相机下限时自动取上限帧率。"""
        period = max(1e-3, float(seconds))
        self.cam.set_frame_period(period)
        return float(self.cam.get_frame_period())

    def get_bit_depth(self):
        return getattr(self, '_current_bit_depth', 12)
    

class Ham(Camera):
    def __init__(self):
        from pylablib.devices import DCAM

        super().__init__()
        print(DCAM.get_cameras_number())
        try:
            self.cam = DCAM.DCAMCamera(idx=0)
        except Exception as e:
            print(e)

    def set_ex_time(self, ex_time):
        try:
            self.cam.set_exposure(ex_time)
        except Exception as e:
            print(f'IDS曝光时间设置失败：{e}')

    def snap(self):
        image = self.cam.snap()
        return image

    def start_acquisition(self):
        try:
            self.cam.start_acquisition()
        except Exception as e:
            print(f'IDS开始获取图像失败：{e}')

    def wait_for_frame(self, nframes=10):
        self.cam.wait_for_frame(nframes=nframes)

    def read_newest_image(self):
        try:
            image = self.cam.read_newest_image()
            if image is None:
                self.wait_for_frame(1)
                image = self.cam.read_newest_image()
                return image
            return image
        except Exception as e:
            print(f'Ham获取图像失败：{e}')

    def get_frame_period(self):
        return self.cam.get_frame_period()

    def get_bit_depth(self):
        try:
            # 尝试通过 DCAM 属性获取位深
            # 属性ID: DCAM_IDPROP_BITSPERCHANNEL = 0x00420010 (这取决于 pylablib/dcam 的封装)
            # 在 pylablib 中，通常可以直接访问 .get_attribute_value("bit_depth") 或类似
            
            # 如果是 pylablib.devices.DCAM
            # 常见属性名: 'bit_depth', 'bits_per_channel'
            val = self.cam.get_attribute_value("bit_depth")
            return int(val)
        except:
            # 大多数滨松科学相机 (Flash 4.0等) 默认为 16-bit
            return 16

def __getattr__(name):
    # Keep existing imports working without a circular dependency on Camera.
    if name == "PCOCamera":
        from hardware.PCO.pco_camera import PCOCamera
        return PCOCamera
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class Basler(Camera):
    def __init__(self):
        super().__init__()
        global pylon
        from pypylon import pylon
        # 创建相机对象并连接到第一个可用的相机
        self.camera = pylon.InstantCamera(pylon.TlFactory.GetInstance().CreateFirstDevice())
        self.camera.Open()
        print(self.camera)

    def set_ex_time(self, exposure_time):
        """设置曝光时间，单位为微秒"""
        try:
            # 设置曝光时间
            self.camera.ExposureTime.Value = exposure_time * 1e6
            print(f"曝光时间设置为 {exposure_time * 1e3} 毫秒")
        except Exception as e:
            print(f"设置曝光时间失败: {e}")

    def start_acquisition(self):
        try:
            self.camera.StartGrabbing(pylon.GrabStrategy_LatestImages)
        except Exception as e:
            print(f"启动获取图像时发生错误: {e}")

    def read_newest_image(self):
        """获取一幅图像"""
        try:

            if self.camera.IsGrabbing():
                # 获取图像
                grab_result = self.camera.RetrieveResult(5000, pylon.TimeoutHandling_ThrowException)
                # 获取图像数据（图像转换为NumPy数组）
                image = grab_result.Array
                # print(image.shape, np.unravel_index(np.argmax(image,keepdims=True),image.shape), np.mean(image),np.sort(np.unique(image))[-2],np.sort(np.unique(image))[-3])
                return image
            else:
                print("相机未准备好获取图像")
                return None

        except Exception as e:
            print(f"获取图像时发生错误: {e}")
            return None

    def set_frame_rate(self, frame_rate: float):
        """设置相机的帧率"""
        if self.camera:
            try:
                self.camera.AcquisitionFrameRate.Value = frame_rate
                print(f"帧率已设置为 {frame_rate} FPS")
            except Exception as e:
                print(f"设置帧率失败: {e}")
        else:
            print("相机未正确初始化，无法设置帧率")

    def get_frame_period(self) -> float:
        """获取当前相机的帧率"""
        if self.camera:
            try:
                frame_rate = 1 / self.camera.AcquisitionFrameRate.Value
                print(f"当前帧率为 {1 / frame_rate} FPS")
                return frame_rate
            except Exception as e:
                print(f"获取帧率失败: {e}")
                return -1
        else:
            print("相机未正确初始化，无法获取帧率")
            return -1

    def set_image_format(self, pixel_format: str):
        """设置相机的图像格式（如 Mono8、RGB8 等）"""
        if self.camera:
            try:
                self.camera.PixelFormat.Value = pixel_format
                print(f"图像格式已设置为 {pixel_format}")
            except Exception as e:
                print(f"设置图像格式失败: {e}")
        else:
            print("相机未正确初始化，无法设置图像格式")

    def get_image_format(self) -> str:
        """获取当前相机的图像格式"""
        if self.camera:
            try:
                pixel_format = self.camera.PixelFormat.Value
                print(f"当前图像格式为 {pixel_format}")
                return pixel_format
            except Exception as e:
                print(f"获取图像格式失败: {e}")
                return ""
        else:
            print("相机未正确初始化，无法获取图像格式")
            return ""

    def close(self):
        """关闭相机连接"""
        self.camera.StopGrabbing()
        self.camera.Close()
        print("相机已关闭")

    def get_bit_depth(self):
        try:
            # 获取 PixelFormat 字符串，例如 "Mono8", "Mono12", "Mono12Packed"
            pixel_format = self.camera.PixelFormat.Value
            
            if "8" in pixel_format:
                return 8
            elif "10" in pixel_format:
                return 10
            elif "12" in pixel_format:
                return 12
            elif "16" in pixel_format: # 虽然少见，有些相机支持 Mono16
                return 16
            
            return 8 # 默认值
            
        except Exception as e:
            print(f"Basler get_bit_depth error: {e}")
            return 8

if __name__ == '__main__':
    # camera = Camera()
    # camera.set_paramerters()

    cam = GalaxyCamera()

    cam.start_acquisition()
    cam.set_ex_time(5/1000)
    time.sleep(1)
    print(cam.read_newest_image())
    print(cam.get_frame_period())
    # cam.close()
    # cam.cam.set_exposure(0.022)
    # cam.set_pixel_rate(160000000)
    # print(cam.cam.get_pixel_rate())
    # # cam.cam.set_trigger_mode('int')
    # # cam.cam.set_frame_period(0.1)
    # print(cam.cam.get_detector_size())
    # cam.start_acquisition()

    # print(cam.cam.acquisition_in_progress())
    # cam.wait_for_frame(nframes=10)
    # print(cam.cam.get_frame_timings())
    # image = cam.read_newest_image()
    # print(image.dtype)
    # image = Image.fromarray(image)
    # image.show()
    # image.save('./test.png')

    # # print(len(image))
    # cam.cam.close()
