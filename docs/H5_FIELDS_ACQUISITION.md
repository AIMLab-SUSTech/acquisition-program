# 采集端 H5 字段清单（v1.3.0）

本版**不改变原有布局**：仍然是 `/data`、`/x`、`/y` 三个数据集加根属性，TIFF 仍放
`raw_data/`。新增内容全部是**增量字段**（新数据集、新属性），旧脚本只读原来的节点和
属性即可，含义不变。

参考依据：`docs/reference/TASK.md`、`docs/reference/hdf5_files.md`、
`docs/reference/data_storage_field_spec_draft_2026-11-07.md`。

## 1. 数据集

### 扫描（逐点 / 飞扫）

| 节点 | 形状 | 类型 | 说明 |
|---|---|---|---|
| `/data` | (K, H, W) | uint16 | 相机 ROI 强度。按 `frame,y,x` 追加；8/12 位原计数升容器位宽，不移位、不缩放 |
| `/x`、`/y` | (K,) | float64 | 逐帧逻辑坐标，单位 mm，相对首帧（首帧为 0） |
| `/frame_id` | (K,) | int64 | **新增**：稳定帧号 `0…K-1`，与 `/data` 逐帧对应 |
| `/frame_time_s` | (K,) | float64 | **新增**：帧时刻（worker 读帧时的主机单调时钟，相对扫描起点，s） |
| `/position_trace` | 组 | — | 仅飞扫；轨迹不可用时也建组，写空数组和 `available=false` |
| `/sessions` | 组 | — | **v1.4.0 新增**：每次写入一段会话，记录 `[start,end)`、状态、暗场/TIFF/轨迹（见 §6.3） |

`/data` 保持：uint16、按帧分块 `(1,H,W)`、gzip + shuffle 无损压缩、可追加。

### 手动单帧 CMI

| 节点 | 形状 | 类型 | 说明 |
|---|---|---|---|
| `/data` | (H, W) | uint16 | 单帧保持二维（旧布局）；gzip + shuffle；值为 `max(ROI图 − 暗场, 0)` 或未扣暗原图 |

手动单帧**没有** `/x`、`/y`、`/frame_id`；帧号用根属性 `frame_id=0` 表示。

## 2. 根属性

### 2.1 旧字段（保留，语义不变）

| 属性 | 类型 | 含义 |
|---|---|---|
| `software`、`timestamp` | str | 软件标识、采集开始时间（本地时间） |
| `wavelength` | float64[1] | 波长，单位 nm（见 `wavelength_unit`） |
| `pixel_size`、`pixel_size_um` | float64[1] | 飞扫计算用的像元（mm / µm）。**不是**物面标定，见 §2.2 |
| `exposure_time` | float64[1] | 曝光，单位 ms（见 `exposure_time_unit`） |
| `scan_method`、`scan_method_id` | str / float64[1] | 矩形/圆形/螺旋 = 1/2/3 |
| `acquisition`、`acquisition_id` | str / float64[1] | 逐点/飞行 = 0/1 |
| `scan_range`、`scan_step` | float64[2] / [1] | 点扫范围（mm）、步长（mm） |
| `fly_range`、`fly_step` | float64[2] / [1] | 飞扫范围、步长（mm） |
| `detector_size`、`offset_x/y` | int | ROI 宽高、偏移（px） |
| `sampling`、`bit_depth` | str / int | 采样标记、相机有效位深 |
| `has_dark` | bool | **本次写出的数组是否扣过暗场**；v1.3.0 修正手动单帧取错变量的缺陷 |
| `camera`、`camera_serial` | str | 相机类名、序列号（连接了才有） |
| `camera_readout_mode` | str | **v1.4.7**：Andor `PixelReadoutRateMapper` 模式，如 `560 MHz - fastest readout` / `200 MHz - lowest noise` |
| `camera_readout_rate` | str | **v1.4.7**：实际 `PixelReadoutRate`（如 `280 MHz`）；560 模式回读仍是 280，速度以 mode 为准 |
| `stage_accel_mm_s2` | float64[1] | 飞扫轴加速度（连了位移台才有） |
| `hw_roi_size`、`hw_roi_offset`、`sw_crop_offset`、`roi_steps` | int[2] | 软硬结合 ROI 几何（勾选时才有） |
| `fly_axis`、`fly_mode`、`fly_known`、`fly_speed_mm_s`、`fly_exposure_ms`、`fly_blur_px`、`fly_spacing_mm`、`fly_frame_period_ms`、`fly_pixel_size_um` | 混合 | 飞扫页计划参数（每次扫描都写） |
| `fly_frame_period_ms_plan`、`fly_spacing_mm_plan`、`frame_period_median_measured_ms`、`spacing_cruise_measured_mm`、`median_window_L_um`、`frame_time_src`、`frame_pos_source`、`raw_pos_median_um`、`raw_pos_p95_um`、`clock_offset_s`、`x0_stage_mm`、`y0_stage_mm` | 混合 | 飞扫计划/实测与起点绝对坐标（轨迹写出时才有） |

### 2.2 新增语义字段

“适用”列：P=逐点扫描，F=飞扫，M=手动单帧。

| 属性 | 类型 | 适用 | 含义与来源 |
|---|---|---|---|
| `software_version` | str | P F M | 采集程序版本，如 `1.3.0` |
| `acquisition_mode` | str | P F M | `point_scan` / `fly_scan` / `manual_single_frame` |
| `intensity_axes` | str | P F M | `frame,y,x`（扫描）或 `y,x`（单帧） |
| `intensity_leading_dim` | int | P F M | 1=保留帧轴，0=单帧无前导维 |
| `intensity_unit` | str | P F M | `adu`（相机计数，未换算） |
| `intensity_dtype` | str | P F M | `uint16` |
| `wavelength_unit` | str | P F M | `nm`，对应旧字段 `wavelength` |
| `exposure_time_unit` | str | P F M | `ms`，对应旧字段 `exposure_time` |
| `frame_time_unit` / `frame_time_origin` | str | P F | `s` / `scan_start` |
| `time_base` | str | P F | `host_monotonic`（主机单调时钟） |
| `exposure_time_definition` | str | P F | `frame_time_s` = 该帧读出完成时刻（曝光窗结束） |
| `frame_id_source` | str | P F | `generated_sequential`（按写盘顺序生成） |
| `camera_pixel_size_um` | float | P F M | 相机物理像元（µm），来自型号表/用户确认 |
| `camera_pixel_size_source` | str | P F M | 取值来源，如 `camera:型号表(ZYLA-5.5-USB3)`、`camera:手动` |
| `fly_calc_pixel_size_um` | float | P F M | 飞扫计算用像元（界面“像素大小”） |
| `fly_calc_pixel_size_source` | str | P F M | 固定 `gui_fly_pixel_setting` |
| `object_pixel_size_um` / `_source` | float / str | P F M | **可选**：物面标定像元（µm），填了才写，来源 `user_input`；未填不写 0 |
| `legacy_pixel_size_note` | str | P F M | 说明 `pixel_size` 沿用飞扫计算像元 |
| `processing_state` | str | P F M | `raw` 或 `dark_subtracted_clipped`，按实际分支 |
| `processing_state_source` | str | P F M | `capture_branch`（由采集分支决定，非默认标签） |
| `dark_subtracted` | int | P F M | **v1.4.13 起**：`/data` 是否已扣暗（1/0）；外部读取端据此避免二次扣暗 |
| `data_semantics` | str | P F M | **v1.4.13 起**：`dark-subtracted_clipped` 或 `raw` |
| `dark_source` | str | P F M | `captured_this_scan` / `captured_this_call` / `reused_session` / `none` |
| `dark_captured_utc` | str | 条件 | 暗场采集时间（本地时间）；复用时沿用该值 |
| `dark_shape` | int[2] | 条件 | 实际参与扣减的暗场尺寸 |
| `dark_tiff_path` | str | 条件 | 暗场 TIFF 相对路径，如 `raw_data/dark.tif` |
| `tiff_frames_enabled` | bool | P F | 是否逐帧存 TIFF |
| `tiff_frames_state` | str | P F | 逐帧 TIFF 的处理阶段；v1.4.12 起固定为 `raw`（扣暗前） |
| `tiff_frame_count` | int | P F | 实际写出的 TIFF 张数（收尾时写） |
| `tiff_image_path` / `tiff_image_state` | str | M | 手动单帧的扣暗前 TIFF 路径 / `raw` |
| `position_unit` / `position_columns` | str | P F M | `mm` / `x,y`；单帧为 `not_applicable_single_frame`（坐标系） |
| `position_origin` | str | P F | `first_frame`：`/x`、`/y` 以首帧为 0 |
| `position_coordinate_frame` | str | P F | `logical_scan_xy`：已含轴交换/反转的逻辑坐标 |
| `position_axis_mapping` | str | P F | `swap_xy=0,invert_x=0,invert_y=0` |
| `stage_origin_x_mm` / `stage_origin_y_mm` | float | P F | 扫描开始时台面绝对坐标（mm） |
| `scan_status` | str | P F M | `in_progress` / `completed` / `aborted` / `write_failed` |
| `scan_error` | str | 条件 | 中止原因（`aborted` 时） |
| `frame_count` / `frame_count_expected` | int | P F M | 实际写盘帧数 / 计划帧数 |
| `length_check` | str | P F M | `ok` / `mismatch`；比较 data/x/y/frame_id/frame_time_s 长度 |
| `length_detail` | str | 条件 | 各数组长度明细 |
| `scan_finished_utc` / `scan_started_utc` | str | P F M | UTC ISO-8601（`+00:00`） |
| `fly_planned_frames` / `fly_actual_frames` | int | F | 飞扫计划与实际帧数 |
| `fly_position_source` | str | F | `/x`、`/y` 取自 `measured_stage_readout`（台面回读） |
| `fly_trace_available` | int | F | 1/0；**不能用节点是否存在判断** |
| `fly_trace_reason` | str | F | 不可用原因（可用时为空串） |
| `fly_trace_source` / `fly_trace_rate_hz` / `fly_trace_samples` | str / float / int | F | 轨迹来源（`xps_gathering`/`polling`/`none`）、采样率、采样点数 |
| `fly_trace_time_base` | str | F | `sdk_metadata` / `host_detect` / `unavailable` |
| `fly_trace_exposure_window` | str | F | 曝光窗定义说明（来自轨迹记录器） |
| `fly_frame_position_source` | str | F | 帧位置的来源：`trace_interp` / `unavailable` |
| `fly_trace_covers_frames` / `fly_trace_frame_max_idx` | int | F | 轨迹帧号是否覆盖全部写盘帧 |

## 3. 飞扫 `/position_trace`

数据集（采样级 `N`，帧级 `K`）：

`t_s`、`x_mm`、`y_mm`、`x_cmd_mm`、`y_cmd_mm`、`exposure`(uint8)、`frame_idx`(int32)、
`frame_time_s`(K)、`frame_exposure_s`(K)、`t_detect_s`(K)、`stage_x_mm`(K)、
`stage_y_mm`(K)、`raw_x_mm`、`raw_y_mm`、`raw_dev_um`、`L_um`、`end_frame`(uint8)。

组属性：`available`、`source`、`controller`、`firmware`、`t0_epoch`、`n_samples`、
`window_source`、`camera_ttl`、`frame_time_src`、`timestamp_ref`、`frame_pos_source`、
`clock_offset_s`、`divisor`、`truncated`、`fly_axis`、`pixel_size_mm`、
`median_window_L_um`、`spacing_cruise_measured_mm`、`frame_period_median_s`、
`raw_pos_median_um`、`raw_pos_p95_um`、`window_stats_valid_frames`、
`window_stats_note`，不可用时另有 `reason`。

窗口统计（`median_window_*`、`spacing_*`）来自逐帧曝光窗内的轨迹拟合；曝光窗内
有效样本少于 2 点/帧时无法计算，这些字段为 NaN，`window_stats_note` 给出原因，
`window_stats_valid_frames` 为有效帧数。它是诊断量，不影响 `/data`、`/x`、`/y`。

单位：位置 mm、时间 s；`x/y` 与命令行位置均为**物理台坐标**，与根属性中相对首帧的
`/x`、`/y` 不是同一个坐标系。

## 4. TIFF 与处理阶段

| 文件 | 处理阶段 | 说明 |
|---|---|---|
| `raw_data/scan_###.tif` | **扣暗前、裁剪后的原始帧**（v1.4.12 起） | 逐帧副本，编号是**文件内全局帧号**，追加后不会覆盖上一段；H5 `/data` 仍是扣暗后 |
| `raw_data/dark_session###.tif` | 暗场（扣暗前） | 每段会话一份，追加时保留历史暗场 |
| `raw_data/dark.tif` | 暗场 | 仅第一段会话另写一份，兼容旧脚本；后续会话不再覆盖 |
| `raw_data/scandata.tif` | **扣暗前** | 手动单帧固定保留，便于重新扣暗 |
| `raw_data/scandata_dark.tif` | 暗场 | 手动单帧采集暗场时写 |

关掉“同时保存逐帧 TIFF”只影响 `scan_###.tif`；暗场与手动单帧 TIFF 仍保存。

## 5. 兼容性说明

- **旧读取端**：只读 `/data`、`/x`、`/y` 与旧属性，文件仍可正常读取；新增节点不会
  改变原有形状、类型或数值。
- **`has_dark` 修正**：手动单帧过去错误地读取扫描暗场变量，扣过暗场也可能写成
  `false`。v1.3.0 改为按本分支实际使用的暗场写；扫描分支含义不变。
- **旧文件追加**：向没有 `/frame_id`、`/frame_time_s` 的旧文件追加时会自动补齐：
  `frame_id` 用已有顺序编号，旧帧 `frame_time_s` 填 NaN（未知），不伪造时刻。
  旧帧会记为一段 `legacy_unknown` 会话。
- **手动单帧不覆盖扫描**：目录里已有三维 `/data`（扫描文件）时，手动保存改写
  `scandata_manual.h5`，避免删掉扫描数据。
- 字符串仍为变长 UTF-8，MATLAB `h5readatt` 直接可读。

## 6. v1.4.0：写入保护、会话记录与帧时刻

### 6.1 写入方式

| 选择 | 行为 |
|---|---|
| 覆写 | 先把整个目录改名为 `<目录名>__backup_<YYYYmmdd_HHMMSS>`（同卷、保留原文件）；改名失败时退到目录内 `_backup_<时间>/`；仍失败则中止，旧数据不动 |
| 追加 | 先校验既有文件（见 6.2），通过后接在已有帧后面 |
| 取消 | 不写任何文件 |

覆写选择发生在**最终确认之后**（暗场、参数检查都完成），不再提前删目录。
新建会话的第一次写盘用独占创建（`h5py` 模式 `x`），目标文件若已存在则本次写入失败，
不会退化成追加。只有本会话真正创建/打开成功的文件才允许写收尾元数据、轨迹和 TIFF；
目标文件被抢占时，收尾不会改写它（字节保持不变），也不再产生新的 TIFF。

追加时还要核对**文件身份**（卷号 + 文件索引）：预检在**打开并读取的同一个 H5 句柄**
上取身份，随校验结果返回并登记；不会在关闭句柄后按路径重新取，因此“校验的是一份、
登记的是另一份”的替换会被追加首帧的句柄核验拦住。校验通过后如果目标被替换/重建，
首次追加会拒绝写入，且不登记归属，收尾同样不会碰替换后的文件。
首帧之后**每一帧都是先打开、再核验该句柄的身份**（`os.fstat` 文件描述符），
并用同一个句柄写入；追加首帧和后续帧统一用 `r+` 打开既有文件：
目标被替换时句柄身份不符，后续帧直接失败，不会写进替换文件；目标被移走时
`r+` 打开失败，也不会新建只有部分数据集的残缺 H5。轨迹写入和收尾同样先打开
`r+`、核验句柄身份后再写。写盘失败一次后即停止采集（不再提交后续帧），
保证 H5 前缀与采集帧号、TIFF、轨迹一一对应，不会出现中间缺帧却仍继续编号的情况。

写盘中途失败时，先尝试把本帧的五个数组一起回滚；若仍出现长度不一致，收尾会把
`/data`、`/x`、`/y`、`/frame_id`、`/frame_time_s` 一起截断到共同完整前缀，并置
`repaired_prefix=true`、按实际前缀帧数报告。

### 6.2 追加前校验（不通过则不启动采集）

- `/data` 必须是三维、`uint16`、首轴可扩展、`chunks[0] == 1`；
- ROI **尺寸和偏移**都需与当前配置一致（同尺寸不同位置也拒绝，需新建目录）；
- `/x`、`/y` 长度与 `/data` 一致；`/frame_id`、`/frame_time_s` 若存在也必须一致；
- 坐标映射（`position_axis_mapping`）、原点（`first_frame`）、坐标系
  （`logical_scan_xy`）需一致；
- 像元标定（`camera_pixel_size_um`、`fly_calc_pixel_size_um`）需一致；
- 实际硬件 ROI（`hw_roi_size`、`hw_roi_offset`、`sw_crop_offset`、`roi_steps`）需一致；
  当前未启用硬件 ROI、而文件记录了硬件 ROI 时也拒绝；
- 物面标定（`object_pixel_size_um`）一致：文件有值而当前未填、或数值不同都拒绝；
- 扣暗状态（`processing_state`、`has_dark`）需一致，扣暗/未扣暗不能混写；
- 手动单帧（二维 `/data`）文件不能追加；
- 文件已有非空 `/position_trace` 时，**拒绝追加飞扫**（避免覆盖历史轨迹），需新目录。

旧文件缺少上述属性时按“未知”处理并放行，但会在会话记录里注明
`legacy_unknown`；一旦属性存在且不一致，一律拒绝。曝光与波长允许变化，
但会分别写入各自会话的 `exposure_ms`、`wavelength_nm`。

### 6.3 `/sessions` 会话记录

每次写入（新建或追加）在 `/sessions/session_NNN` 建一个组，属性：

| 属性 | 含义 |
|---|---|
| `index` | 会话序号，从 0 开始 |
| `start_frame` / `end_frame` | 文件内帧号的半开区间 `[start, end)`；未结束时 `end=-1` |
| `frames` | 本段实际帧数 |
| `status` | `in_progress` / `completed` / `aborted` / `write_failed` / `legacy_unknown` |
| `acquisition_mode` | `point_scan` / `fly_scan` / `unknown`（旧帧） |
| `frame_index_scope` | 固定 `file`：所有帧号都是文件内全局帧号 |
| `frame_time_origin` / `frame_time_source` | 时刻相对本段扫描起点；来源 `host_read` / `write_side` / `unknown` |
| `coordinate_origin` | `first_frame`：本段 `/x`、`/y` 以本段首帧为 0 |
| `created_utc` / `finished_utc` | UTC ISO-8601（`+00:00`） |
| `exposure_ms` / `wavelength_nm` | 本段曝光与波长（允许逐段变化） |
| `roi_w` / `roi_h` / `offset_x` / `offset_y` | 本段实际 ROI（追加要求与文件一致） |
| `hw_roi_size` / `hw_roi_offset` / `sw_crop_offset` / `roi_steps` | 本段实际硬件 ROI（启用时才有；追加要求一致） |
| `object_pixel_size_um` | 本段物面标定（填写时才有） |
| `stage_origin_x_mm` / `stage_origin_y_mm` | 本段扫描开始时的台面绝对坐标 |
| `position_axis_mapping` / `position_origin` / `position_coordinate_frame` | 本段坐标映射与原点 |
| `camera_pixel_size_um` / `fly_calc_pixel_size_um` | 本段使用的像元标定 |
| `processing_state` | 本段数组的处理状态（扣暗/未扣暗） |
| `dark_source` / `dark_tiff_path` | 本段实际使用的暗场来源与文件 |
| `tiff_first_frame` / `tiff_count` | 本段 TIFF 的起始全局帧号与张数 |
| `trace_available` / `trace_frame_base` / `trace_frame_scope` | 飞扫轨迹是否可用、帧号基准（`file`） |
| `scan_error` | 失败原因（仅失败会话） |

组属性：`layout_version=1`、`frame_index_scope=file`、`count`（会话数）。
旧文件第一次被追加时会先补一段 `legacy_unknown`，边界可知、时刻为 NaN。

### 6.4 `/frame_time_s` 的来源

- 正常情况：worker 从相机读到该帧时取 `time.perf_counter()`，主线程只做
  “减去扫描起点”，因此**不受显示、TIFF 保存或 H5 写盘延迟影响**；
  根属性 `frame_time_source=host_read`，会话里同样记录。
- 回退情况（旧调用/没有传时刻）：写盘时采样，根属性会标 `write_side`；
  两者混合时标 `host_read,write_side`。
- 飞扫的 SDK 时间戳、主机检测时刻、曝光窗仍分别记录在 `/position_trace`
  的 `frame_time_src`、`t_detect_s`、`frame_exposure_s` 中，与根 `/frame_time_s`
  不是同一个量。

### 6.5 新增/变化的根属性

| 属性 | 类型 | 含义 |
|---|---|---|
| `scan_started_utc` | str | 本次会话开始时间（带时区） |
| `session_index` / `session_frame_start` / `session_mode` | int / int / str | 本段会话序号、起始全局帧号、`new`/`append` |
| `scan_backup_path` | str | 覆写时旧数据的备份路径（仅新文件首次写盘时记录） |
| `missing_nodes` | str | 收尾时缺失的关键节点，`none` 表示齐全 |
| `write_failures` / `write_error` | int / str | 写盘失败帧数与最后一次错误 |
| `frame_time_source` | str | `host_read` / `write_side` / 组合 |
| `scan_status` | str | 增加 `write_failed`（有帧写失败）；`completed` 只给“写完且节点/长度一致” |
| `scan_error` | str | 失败时记录真实原因（写盘错误、缺失节点、长度不一致或中止信息） |
| `repaired_prefix` | bool | 收尾发现数组长度不一致时，是否已把五个数组一起截断到共同完整前缀 |
| `append_sessions` / `appended_from_frame` | int | 旧代码用的追加计数与最后一段起点，保留 |

`scan_status=not_started` 只出现在运行结果里（目标文件不属于本会话，未写入任何
数据）；此时不会生成文件，也不会改写别人的文件。

### 6.6 `/position_trace` 的帧号

`frame_idx` 是**文件内全局帧号**：组属性 `frame_index_scope=file`、
`frame_index_base` 给出本段起点，`frame_idx = 会话内索引 + base`。
第一段会话 base=0，与旧文件一致；追加飞扫时 base 为已有帧数。
帧级数组（`frame_time_s`、`frame_exposure_s`、`t_detect_s`、`stage_x_mm`、
`stage_y_mm`）按**文件全长**保存，本段之前的帧补 NaN，便于按帧号直接索引；
超出已写帧的采样标 `frame_idx=-1`，并记 `truncated=true`、`frame_count_written`。

### 6.7 拆分工具（`app/tools/split_appended_scan.py`）

- 默认只打印预览：总帧数、原点命中候选、已有会话、`appended_from_frame`、
  是否带轨迹，不写任何文件；
- 用 `--boundaries 0,5,9`（含首尾、左闭右开）或 `--frames-per-scan N` 确认后才生成；
- 副本默认**独占创建**，已存在则报错；需覆盖时显式加 `--overwrite`；
- 轨迹按副本实际保留的 **`frame_id` 集合**筛选 `frame_idx`（不是文件位置区间）：
  副本保留的是源全局帧号，对副本再次拆分时不会把另一段的轨迹串进来；
- 没有轨迹、没有采样匹配本段帧号、或源轨迹**缺少 `frame_idx`** 时都不生成轨迹组，
  并把根属性 `fly_trace_available=0`、`fly_trace_samples=0` 写明原因；
- `fly_trace_covers_frames` 按“获得轨迹映射的帧集合是否覆盖副本全部帧”重算，
  并写 `fly_trace_frames_with_trace`；组内同步 `frames_with_trace`/`covers_all_frames`，
  采样数与 `frame_index_base` 也按副本内容重算；
- 会话记录按副本重算 `start_frame`/`end_frame`/`frames`，跨边界的段标
  `split_partial=true`；`frame_id` 保留源全局编号并记 `frame_id_offset`，其值取副本
实际保留的第一个 `frame_id`（不是分段下标），保证副本再次拆分后仍能按偏移换算。

