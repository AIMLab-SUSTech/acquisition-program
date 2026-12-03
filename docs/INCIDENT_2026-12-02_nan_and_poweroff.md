# 现场问题记录：飞扫 NaN 与相机断电退出（2026-12-02）

## 1. 飞扫 `median_window_*` 为 NaN

现场数据：`V:\ptycho\data\261202_usaf_18u_phs_andor_flyscan_near_2_25us\scandata.h5`
（113 帧、1024×1024、`/position_trace` 33777 点）。

该文件里为 NaN 的字段：

- `/position_trace` 属性：`median_window_speed_mm_s`、`median_window_L_um`、
  `median_window_L_cruise_um`、`median_window_L_all_um`、
  `median_window_spacing_mm`、`spacing_cruise_measured_mm`、
  `spacing_all_measured_mm`、`clock_offset_s`
- 根属性：`median_window_L_um`、`clock_offset_s`

原因：该次飞扫曝光 **25 µs**，位置轨迹约 2 kHz（采样间隔约 0.5 ms）。
每帧的曝光窗 `[frame_time, frame_time+25µs]` 内平均不到 1 个轨迹点，达不到
`_window_stats` 要求的“≥2 个有限点”，于是每帧 L/速度均为 NaN，中位数也为 NaN。
同一批 `..._near_2`（曝光较长）文件里这些字段是正常值，可对照。

这不是采集数据损坏：`/data`、`/x`、`/y`、`/frame_id`、`/frame_time_s` 不受影响；
NaN 只出现在“逐帧窗口统计”的诊断字段。短曝光时它们本身就不可测。

修复（v1.4.6）：

- 先过滤非有限值再取中位数，不再触发 `RuntimeWarning`；
- `/position_trace` 增加 `window_stats_valid_frames`（有效帧数）和
  `window_stats_note`（原因说明）；根属性增加
  `fly_trace_window_stats_frames`、`fly_trace_window_stats_note`；
- 建议：若需要这些统计量，曝光至少覆盖 2 个轨迹采样间隔（2 kHz 时约 ≥1 ms），
  或提高 XPS Gathering 采样率。

## 2. Andor 相机断电后程序退出

Windows 事件日志（2026-12-02 17:09:51，Application Error 1000）：

```
错误应用程序名称: python.exe
错误模块名称: atdevregcam.dll（C:\Program Files\Andor SDK3）
异常代码: 0xc0000005
```

这是 Andor SDK3 的 `atdevregcam.dll` 在相机断电/USB 断开时发生的**访问冲突**，
属于进程级原生崩溃，Python 的 `try/except`、`sys.excepthook` 都无法捕获，因此程序
会直接退出。**不是有意设计**；程序侧的取帧线程、相机断开路径都有异常处理，但只能
处理 Python 层错误。

建议：

1. 需要给相机断电时，先在界面点 **“断开相机”**，等日志确认断开后再关电源；
   不要在实时预览或采集中直接断电。
2. 若必须频繁热插拔，考虑把采集放到独立进程（GUI 作为监视/控制端），
   这样 SDK 崩溃只影响子进程；当前版本未实现。
3. 断电重启后重新点“打开”即可，程序不要求重启（前提是进程未崩）。

现场提示（v1.4.6）：相机打开成功后在日志提示“不要直接断电，先点断开”。
