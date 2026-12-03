# 验证记录：目标归属、半帧回滚、追加参数校验（v1.4.1）

日期：2026-12-01
范围：`app/main.py`（写盘/收尾/轨迹/会话）、`app/tools/split_appended_scan.py`、`tests/sim/`
方法：Qt 离屏后端 + 离线夹具（假相机/假位移台）驱动真实采集代码路径；**未接触硬件**。

## 1. 三条阻塞项的复现与修复

| 复审问题 | 复现方式 | 修复后结果 |
|---|---|---|
| 目标被抢占后收尾改写别人的 H5 | 新建会话前放入一个 `completed` 文件，独占创建失败后调用收尾 | 收尾不打开该文件：SHA-256 前后一致，`scan_status` 仍为 `completed`；轨迹/TIFF 也跳过 |
| 一帧写到一半破坏数组一致性 | 让 `/y` 不可扩展，写第二帧时失败 | `_append_frame` 回滚后五个数组都是 1 帧；收尾遇到既有不一致会截断到共同前缀并置 `repaired_prefix=true` |
| 追加只比 ROI 宽高，换位置也接受 | 同尺寸文件但 `offset_x/offset_y`、坐标映射或扣暗状态不同 | 三种情况都在启动前拒绝，旧文件保持 5 帧 |

## 2. 场景与结果（28 个场景，180 项断言）

新增/变化的场景：

| 场景 | 覆盖点 | 结果 |
|---|---|---|
| `target_appears` | 启动检查后目标 H5 出现 | 独占创建失败；文件 SHA-256 不变，原 `scan_status=completed` 保留 |
| `partial_rollback` | 写 `/y` 失败 | `/data`、`/x`、`/y`、`frame_id`、`frame_time_s` 全部回到 1 帧 |
| `finalize_repair` | 收尾时数组长度不一致 | 截断到 1 帧，`repaired_prefix=true`，`write_failed` |
| `append_roi_offset` | 同尺寸、偏移不同 | 启动前拒绝，文件 5 帧不变 |
| `append_mapping` | 坐标映射不同 | 启动前拒绝，文件 5 帧不变 |
| `append_processing_state` | 扣暗状态不同 | 启动前拒绝，文件 5 帧不变 |
| `split_fly` | 拆分飞扫样例 | 轨迹复制 11 个采样；第二次拆分默认独占创建失败（`exists`） |

原有场景全部保持通过，包括：

- `append_explicit` 5+4=9 帧、`append_twice` 5+4+4=13 帧、`append_fly` 飞扫轨迹
  `frame_index_base=5`；
- `overwrite_ok` 旧数据备份 5 帧 + 新文件 4 帧；
- `backup_locked`、`overwrite_cancel`、`append_roi_mismatch`、`append_manual_2d`、
  `append_fly_conflict` 均在启动前拒绝且旧文件不变；
- `write_failure` 保留前 2 帧并标 `write_failed`；`missing_node` 标
  `aborted`、`missing_nodes=frame_id`；
- `frame_time_delay` 写盘延迟 0.25 s 时帧间隔仍约 0.035 s；
- `tiff_locked` TIFF 失败不影响 H5 完整性。

## 3. 关键断言（节选）

- **归属**：目标被抢占时收尾不改字节；`scan_status` 保持原值；不产生 TIFF。
- **提交点**：半帧失败后五个数组长度一致；收尾修复后 `repaired_prefix=true`。
- **追加校验**：ROI 尺寸/偏移、坐标映射、原点/坐标系、相机像元、飞扫计算像元、
  扣暗状态任一不同即拒绝；旧文件缺属性时按 `legacy_unknown` 放行。
- **会话参数**：`session_000` 含 `roi_w=96`、`roi_h=64`、`position_axis_mapping`、
  `processing_state`、`camera_pixel_size_um`。
- **轨迹**：追加飞扫的帧级数组按文件全长对齐（前 5 帧 NaN），`frame_idx` 全局；
  拆分副本复制轨迹并按 `[a,b)` 过滤，`frame_index_base` 更新。
- **时间**：所有新写 `*_utc` 为 `+00:00`；`frame_time_source=host_read`。
- **拆分**：9 帧拆成 5+4，像素/位置/帧号与源逐帧一致；第二次默认独占创建失败。

## 4. 离线夹具 vs 实机

| 项 | 验证方式 |
|---|---|
| 写盘失败、半帧回滚、收尾修复 | 离线注入（不可扩展 `/y`、构造不一致文件） |
| 目标抢占、字节不变 | 离线：SHA-256 对比 |
| ROI 偏移/映射/扣暗状态拒绝 | 离线构造旧属性文件 |
| 拆分与轨迹复制 | 离线飞扫样例 |
| 真实相机/XPS/MATLAB 占用/满盘 | **未验证** |

## 5. 未覆盖 / 限制

- 真实 MATLAB/HDFView 占用、磁盘写满、进程崩溃导致的 HDF5 截断未验证；
- 真实 XPS Gathering 轨迹与 SDK 时间戳分支未跑；
- 备份为同卷改名，网络盘/跨卷未验证；
- 拆分工具依赖用户确认的边界；轨迹按 `frame_idx` 过滤，若源轨迹本身缺 `frame_idx`
  则只能整段复制（会保留 `truncated` 标记）。
