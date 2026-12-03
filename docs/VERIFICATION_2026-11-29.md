# 验证记录：采集端 H5 语义完善（v1.3.0）

日期：2026-11-29
范围：`app/main.py`、`app/UI.py`、`app/position_trace.py`（未改）与新增 `app/version.py`
方法：Qt 离屏后端 + 离线夹具（假相机/假位移台）驱动**真实采集代码路径**，不接触硬件。

## 1. 验证方式

- 用 `tests/sim/fake_devices.py` 提供 `FakeCamera`（160×120 全幅，逐帧变亮，可调帧间隔）
  和 `FakeMotion`（瞬时定位 + 按速度模拟飞扫轴连续运动）。
- 用 `tests/sim/run_scenarios.py` 创建真实 `LogicWindow`，把假设备挂上去，调用
  `start_scan()` / `start_fly_scan()` / `on_manual_save()`，让 `ScanWorker`、
  `FlyScanWorker` 和手动单帧分支真正跑一遍；暗场/确认弹窗自动应答，matplotlib 预览打桩。
- 飞扫轨迹用两个桩替换 `PositionTraceRecorder`：一个始终不可用（验证 `available=0`
  + `reason`），一个返回合成轨迹（验证 `/position_trace` 数据集与帧对应字段）。
- 产出样例写入 `samples/<场景>/`，随后由 `tests/verify_samples.py` 逐项断言
  **145 项**，全部通过。

复现：

```powershell
cd acquisition_app_v1.3.0
python tests\sim\run_scenarios.py     # 生成 samples/
python tests\verify_samples.py        # 145 项断言
python -m unittest discover -s tests  # 像元表单元测试
python deploy\smoke_test.py           # 依赖 + 离屏 GUI 自检
```

## 2. 场景与结果

| 场景 | 覆盖点 | 结果 |
|---|---|---|
| `point_dark_on_tiff_on` | 逐点、暗场本次采集、逐帧 TIFF 开、非方形 ROI 96×64 | 4 帧，`completed`，4 张 TIFF，TIFF 与 H5 首帧逐像素一致 |
| `point_reuse_dark_tiff_off` | 逐点、复用会话暗场、TIFF 关 | 4 帧，0 张 TIFF，`dark_source=reused_session` |
| `point_aborted` | 采集中途 `stop()` | 2/4 帧，`scan_status=aborted`，`scan_error` 有内容，长度核对 `ok` |
| `fly_trace_missing` | 飞扫、轨迹不可用 | 8 帧，`fly_trace_available=0` + `reason`，空组与空数组仍在 |
| `fly_trace_available` | 飞扫、轨迹可用 | 9 帧，轨迹 50 点，`frame_idx` 覆盖全部帧，`time_base=sdk_metadata` |
| `manual_cmi_dark` | 手动单帧、采集暗场 | 2D，`dark_subtracted_clipped`，`has_dark=true`，扣暗前 TIFF 保留，H5 ≤ TIFF |
| `manual_cmi_no_dark` | 手动单帧、无暗场 | 2D，`raw`，`has_dark=false`，不写暗场路径 |
| `legacy_append` | 向旧版文件（无 `frame_id`）追加 | 自动补 `frame_id=[0,1]`，旧帧 `frame_time_s=NaN`，长度对齐 |

## 3. 关键断言（节选）

- 数据集：`/data` 三维 uint16、`chunks=(1,H,W)`、gzip+shuffle；`/x`、`/y` float64 长度=帧数；
  `/frame_id` int64 且等于 `0…K-1`；`/frame_time_s` float64 有限且单调。
- 位置：首帧 `x=y=0`；`position_unit=mm`、`position_origin=first_frame`、
  `position_coordinate_frame=logical_scan_xy`。
- 处理状态：`processing_state` 与 `has_dark` 一致；`tiff_frames_state` 与 H5 相同；
  手动单帧 `has_dark` 与 `cmi_dark` 一致（修复原缺陷）。
- 单位与来源：`wavelength_unit=nm`、`exposure_time_unit=ms`、`frame_time_unit=s`；
  `camera_pixel_size_um` 带来源；`fly_calc_pixel_size_um` 单独记录；
  物面像元未填时**不写 0**。
- 写盘状态：`frame_count`/`frame_count_expected`/`length_check`；中断文件带 `aborted`+`scan_error`。
- 旧兼容：旧属性齐全；用“只认 `/data`、`/x`、`/y` 和旧属性”的模拟读取端读取，形状与数值不变。
- 非方形 ROI：`data.shape[1] != data.shape[2]`，且与 `detector_size` 一致。

## 4. 未覆盖 / 限制

| 项 | 说明 |
|---|---|
| 真实 XPS Gathering 轨迹 | 只用桩验证“写入与字段”；真实 `xps_gathering` 采样、`truncated`、时钟对齐未在本轮跑（需要 XPS 现场） |
| 真实相机 | 未验证 PCO 硬件时间戳进入 `frame_time_src=sdk_metadata` 的路径、12/16-bit 实际数据；假相机固定 16-bit |
| MATLAB 实机读取 | 未装 MATLAB；用“模拟旧读取端”按 `h5read`/`h5readatt` 语义验证（数值节点不受新增节点影响） |
| UI 手动点击 | 脚本直接调用槽函数、弹窗自动应答；未做真实鼠标点击与对话框截图的回归 |
| 大文件 / 长时间 | 未跑 >10⁴ 帧、>2 GB 或磁盘写满场景；分块追加逻辑与旧版相同 |
| 物面标定 / 传播距离 | 只提供可选 `object_pixel_size_um`；没有物面标定输入接口（按交接要求“缺失可省略”），传播距离不写 |
| 飞扫实际帧数 | 假位移台时序与真机不同，实际帧数会与计划不同；只断言长度一致与计划/实测分别记录 |
| 旧采集文件 | 未改动、未重打包任何历史文件（按要求保持原样） |

## 5. 样例

见 `samples/README.md`；每个目录是一份可直接用 h5py/MATLAB 打开的 `scandata.h5`，
`raw_data/` 保留了对应 TIFF。

## 6. v1.3.1 追加：覆写/追加回归

2026-11-30 修复“选覆写却变成追加”后，新增 4 个场景（详见
[BUGFIX_2026-11-30_overwrite.md](BUGFIX_2026-11-30_overwrite.md)）：

| 场景 | 结果 |
|---|---|
| `overwrite_locked` | 文件被占用：`confirm_directory()` 返回 `False`，旧文件保持 5 帧 |
| `overwrite_ok` | 覆写成功：目录清空，新扫描仅 4 帧 |
| `append_explicit` | 明确追加：5+4=9 帧，`append_sessions=1`、`appended_from_frame=5` |
| `overwrite_guard` | 兜底：目标文件仍在时采集不启动 |

场景总数 12，断言 **145 项**全部通过。
