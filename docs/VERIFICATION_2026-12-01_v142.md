# 验证记录：追加身份、单帧失败帧号与拆分轨迹（v1.4.2）

日期：2026-12-01
范围：`app/main.py`（追加/写盘/收尾/轨迹）、`app/tools/split_appended_scan.py`、`tests/sim/`
方法：Qt 离屏 + 离线夹具驱动真实采集代码路径；**未接触硬件**。

## 1. 复审问题与修复结果

| 复审问题 | 复现方式 | 修复后结果 |
|---|---|---|
| 追加目标校验后被换掉，收尾仍改写它 | 5 帧目标校验通过后替换为 6 帧 H5 | 首帧追加拒绝（身份不符）；替换文件 SHA-256 不变、`marker` 与 `scan_status=completed` 保留 |
| 单帧失败后继续采集，H5/TIFF/轨迹帧号错位 | 第 3 次写盘失败 | 首帧失败即停止采集；H5 帧号 `[0,1]`，TIFF 仅 `scan_000.tif`/`scan_001.tif`，`write_failed` |
| 追加漏检硬件 ROI 与物面标定 | 软件偏移相同，`hw_roi_offset` 96→192、物面 2.76→3.12 µm | 两种都在启动前拒绝，旧文件 5 帧不变 |
| 拆分副本轨迹元数据矛盾 | 源轨迹缺 `frame_idx` | 副本不生成轨迹组，`fly_trace_available=0`、`fly_trace_samples=0`，原因写明缺 `frame_idx` |

## 2. 场景与断言

新增场景 5 个，总计 **33 个场景、187 项断言**，全部通过：

| 场景 | 结果 |
|---|---|
| `append_swapped` | 追加拒绝，替换文件字节不变、原状态保留 |
| `write_failure_middle` | 停止采集，H5 `[0,1]`，TIFF `scan_000/001`，`write_failed` |
| `append_hw_roi` | 硬件 ROI 偏移不同，追加前拒绝 |
| `append_object_cal` | 物面采样不同，追加前拒绝 |
| `split_trace_no_frame_idx` | 副本无轨迹组、不可用、采样数 0 |

原有场景保持通过：追加 5+4=9、两次追加 5+4+4=13、飞扫追加轨迹
`frame_index_base=5`、覆写备份 5+4、目标抢占字节不变、半帧回滚五数组一致、
收尾修复 `repaired_prefix=true`、写盘延迟与读帧时刻解耦等。

## 3. 关键断言

- 追加身份：`prepared=true` 但 `write_ok=false`；替换文件 `bytes_unchanged=true`、
  `old_status=completed`、`marker=replacement`、帧数 6。
- 帧号一致：`frames=2`、`ids=[0,1]`、`tiffs=["scan_000.tif","scan_001.tif"]`、
  `tiff_frame_count=2`。
- 几何/标定：`worker_started=false`、旧文件 5 帧。
- 拆分：`trace.copied=false`、`samples=0`、无 `position_trace` 组；
  报告与根属性一致。
- 会话记录新增 `hw_roi_*`、`object_pixel_size_um`、`stage_origin_*` 字段。

## 4. 未覆盖

- 真实相机/XPS、真实 MATLAB/HDFView 占用、满盘、网络盘；进程崩溃导致的 HDF5 截断。
- 硬件 ROI 校验用构造属性验证，未接真实相机下发硬件 ROI 后追加。
- 物面标定只验证了“数值不同/缺失”两条路径，未验证真实标定流程。
- 拆分工具对“源轨迹部分缺 `frame_idx`”按整段不可用处理，未做逐采样映射修复。
