# 海康（Hikrobot）相机 MATLAB 驱动

本目录提供两套同接口驱动，二选一：

| 文件 | 方式 | 适用 |
|---|---|---|
| `HIK_Camera.m` | **纯 MATLAB**，通过 .NET 调 MVS `MvCameraControl.Net.dll` | 首选，无 Python 依赖 |
| `HIK_Camera_Python.m` + `hik_bridge.py` | MATLAB `py.*` 调 Python 驱动 | 兜底：.NET 路径被策略/版本挡住时 |

两者接口名都沿用 `CCD_HIK_V1.m`（该文件保留作参考实现）：

```
Camera_Connect / Camera_Open / Camera_Start_Acquisition / Camera_Stop_Acquisition
Camera_Flush_ImageQueue / Camera_GetImage
Camera_Set_exposure_time / Camera_Get_exposure_time
Camera_Get_frame_period / Camera_Get_bit_depth
Camera_Set_PixelClock / Camera_Save_Img
Camera_Close / Camera_DisConnect / Creat_folder
```

## 环境

- Windows 64 位 MATLAB（已在 R2024b 实测；R2022b 理论可用）
- 海康 MVS（实测 `MVS 5.1.1`）：
  - .NET：`<MVS>\Development\DotNet\win64\net40\MvCameraControl.Net.dll`
  - 原生运行库：`C:\Program Files (x86)\Common Files\MVS\Runtime\Win64_x64\MvCameraControl.dll`
- 相机：示例 `MV-CT120G-30UM01-PRO`，4096 × 3000，12 bit，GigE

`HIK_Camera` 会自动找 SDK：先看构造参数，再查 `MVS_ROOT`/`MVS_PATH`、注册表
`...\Uninstall\HIK_MVS` 的 `UninstallString`，最后回退到 `E:\hikvision\MVS` 和
`%ProgramFiles(x86)%\MVS`。SDK 不在默认位置时，设置环境变量即可：

```matlab
setenv('MVS_ROOT', 'E:\hikvision\MVS');
```

## 快速开始

```matlab
addpath('E:\yunshu\飞扫\acquisition-program-new_GUI\hardware\Hik');
cam = HIK_Camera('D:\Images');        % 自动连接并打开第 1 台
cam.Camera_Set_exposure_time(0.02);   % 单位：秒
img = cam.Camera_GetImage();          % 第一次读图自动开始连续采集
imagesc(img); axis image; colormap gray;
cam.Camera_Save_Img('test', 'tif');   % 或 png / mat
delete(cam);
```

或直接跑示例：

```matlab
demo_hik_camera('D:\Images');
```

## 行为说明

- `Camera_GetImage` 返回 `[高度, 宽度]`（单色）或 `[高度, 宽度, 3]`（RGB），
  与 `CCD_HIK_V1` 一致；Mono10/12/16 保留原始 `uint16` 数值，不做拉伸。
- 曝光单位：对外**秒**，SDK 内部微秒；设置时按设备 `fMin/fMax` 限幅并回读。
- 帧周期优先读 `ResultingFrameRate`，其次 `AcquisitionFrameRate`；
  4096×3000 / 20 ms 曝光下实测约 **63.4 ms**（读出受限，不是曝光受限）。
- `Camera_GetImage` 等待时间 = `max(Timeout_ms, 曝光+1 s)`，超时直接报错，
  不返回全零假图。
- 采集为连续主动取帧（`AcquisitionMode=2`、`TriggerMode=0`），
  `Camera_Flush_ImageQueue` 清空缓存，适合“移动后取最新帧”。
- `Camera_Set_PixelClock` 仅为接口兼容：海康无通用 `PixelClock` 节点，调用会警告并返回 false。

## 与参考实现的差异（已修）

`CCD_HIK_V1.m` 作为接口参考保留；`HIK_Camera.m` 在其基础上修了：

1. `frame.enPixelType`、`info.nTLayerType` 是 .NET 枚举，MATLAB 不能直接
   `uint32(...)`，改为 `uint32(double(...))`（原实现读图时会报
   “无法从 MvGvspPixelType 转换为 uint32”）；
2. SDK 自动发现支持非默认安装路径（注册表 / `MVS_ROOT` / `E:\hikvision\MVS`）；
3. 运行库路径补充 `<MVS>\Runtime\Win64_x64`、`<MVS>\Applications\Win64`；
4. 类名与错误 ID 统一为 `HIK_Camera`。

## Python 兜底

适用场景：MATLAB 的 .NET 调用被安全策略拦截、或 MVS .NET 版本与 MATLAB 不兼容。

```matlab
pyenv('Version', 'C:\Users\admin\miniconda3\envs\acq\python.exe', ...
      'ExecutionMode', 'OutOfProcess');   % 需 Python 3.9–3.12 + numpy
addpath('E:\yunshu\飞扫\acquisition-program-new_GUI\hardware\Hik');
cam = HIK_Camera_Python('D:\Images');
cam.Camera_Set_exposure_time(0.02);
img = cam.Camera_GetImage();
cam.Camera_Save_Img('test', 'tif');
delete(cam);
```

`hik_bridge.py` 会自动把 MVS 的 Python 样例目录（`Development\Samples\Python`）
和原生运行库目录加入搜索路径；也可用环境变量 `MVS_ROOT` 指定安装位置。
已验证：`pyenv` 用 `acq` 环境（Python 3.11，OutOfProcess）取图 3000×4096 uint16 正常。

## 已知限制

- 只实现连续采集，不含软触发/硬触发接口（参考实现也没有）。
- 没有 ROI/偏移方法；需要时可在 `Camera_Open` 后用
  `MV_CC_SetIntValueEx_NET('Width'/'Height'/'OffsetX'/'OffsetY', ...)` 扩展。
- 没有导出相机硬件时间戳（MVS 元数据里可另行读取）。
