图像采集程序

H5 图像数据统一使用无符号 16 位（`uint16`）保存。8 位和 12 位数据仅转换
存储类型，不移位、不缩放：原值 255、4095 保存后仍为 255、4095。
采集帧和暗场图的 TIF 按采集位深选择最小存储类型：8 位使用 `uint8`，
12 位使用 `uint16`（当前 TIF 写入方式不支持打包 12 位），16 位使用 `uint16`。
TIF 同样保留像素原值。扣暗场流程仍按原有逻辑执行；**实时预览也会做暗场扣除**
（只影响显示和悬停读数，光子数监测与保存仍是原始值），这样采集过程中和采集结束后
看到的亮度一致。左侧图像保持**完整显示**（按比例缩放到能看全整幅图，窗口比例
不一致时两侧或上下留黑边），不裁掉视野边缘，也不拉伸变形。
预览显示是唯一例外：8/12 位数据会左移到 16 位满量程再显示（否则 12 位数据
在 16 位灰度里只有约 6% 亮度，几乎全黑），只影响屏幕，不影响 H5/TIF 保存值。

## H5 中的采集参数

`scandata.h5` 创建时把本次采集参数写进根属性（attrs）。字符串是**变长 UTF-8**，
数值一律存成 1 元素数组（`h5readatt` 直接可读）。共 29 项固定 + 若干条件项：

| 分组 | 属性 | 说明 |
|---|---|---|
| 基本信息 | `software`、`timestamp` | 程序标识、采集开始时间（`2026-11-28T11:02:21`） |
| | `wavelength` | 波长 nm |
| | `exposure_time` | 曝光 ms（飞扫时取飞扫页的曝光） |
| | `pixel_size`、`pixel_size_um` | 像元 mm / µm（现在按相机型号查表得到） |
| | `bit_depth` | 相机位深（16 / 12 …，用于换算饱和值） |
| | `sampling` | 采样方式（`1x1` 等） |
| ROI | `detector_size` | ROI 宽高 `[W, H]` |
| | `offset_x`、`offset_y` | ROI 偏移 |
| | `has_dark` | 是否扣了暗场 |
| 扫描几何 | `scan_method`、`scan_method_id` | 矩形/圆形/螺旋 = 1/2/3 |
| | `acquisition`、`acquisition_id` | 逐点扫描/飞行扫描 = 0/1 |
| | `scan_range`、`scan_step` | 点扫范围 `[X, Y]` mm、步长 mm |
| 飞扫参数（**每次都会写**，方便复现） | `fly_range`、`fly_step` | 飞扫范围/步长 |
| | `fly_axis` | 飞扫轴 `X`/`Y` |
| | `fly_mode`、`fly_known` | “常规/反算”模式、反算项 |
| | `fly_speed_mm_s`、`fly_exposure_ms`、`fly_blur_px` | 速度、曝光、模糊像素 |
| | `fly_spacing_mm`、`fly_frame_period_ms` | 帧距、帧周期 |
| | `fly_pixel_size_um` | 飞扫计算用的像元 |
| 设备 | `camera`、`camera_serial` | 相机类名、序列号（连接了才写） |
| | `stage_accel_mm_s2` | 飞扫轴加速度（连了位移台才写） |
| 软硬结合 ROI（勾选时才有） | `hw_roi_size`、`hw_roi_offset` | 下发给相机的硬件画布宽高/起点 |
| | `sw_crop_offset`、`roi_steps` | 软件残余偏移、相机的 ROI 步长 |

飞扫结束时还会补写实测/计划值：`fly_frame_period_ms_plan`、`fly_spacing_mm_plan`、
`frame_period_median_measured_ms`、`spacing_cruise_measured_mm`、
`median_window_L_um`、`frame_time_src`、`frame_pos_source`、`raw_pos_median_um`、
`raw_pos_p95_um`、`clock_offset_s`、`x0_stage_mm`、`y0_stage_mm`。

数据集：

| 名称 | 形状 | 类型 | 说明 |
|---|---|---|---|
| `/data` | (N, H, W) | uint16 | 每帧图像；gzip + shuffle，按帧分块，可追加 |
| `/x`、`/y` | (N,) | float64 | 每帧对应的扫描坐标（mm，相对扫描起点，已含轴交换/反转） |
| `/frame_id` | (N,) | int64 | **v1.3.0 新增**：与写盘帧一一对应的稳定帧号（0…N-1） |
| `/frame_time_s` | (N,) | float64 | **v1.3.0 新增**：帧时刻，相对扫描起点的主机单调时钟（s） |
| `/position_trace` | 组 | — | 仅飞扫，见下一节 |
| `/sessions` | 组 | — | **v1.4.0 新增**：每段会话的 `[start,end)`、状态、暗场/TIFF/轨迹（见下） |

“保存单帧”路径只写 `/data`（二维）+ 同一套根属性，并额外写 `frame_id=0`（属性）；
扫描再加两个数据集。旧读取端只读 `/data`、`/x`、`/y` 和旧属性，不受影响。

逐帧 TIFF（`raw_data\scan_###.tif`）在“保存设置”里可关闭（默认开）：它保存
**扣暗前、裁剪后的原始帧**，H5 `/data` 仍是扣暗后数组；两者不再相同，TIFF
可用于重新扣暗。逐帧 TIFF 由后台线程写，高帧率下队列满会丢弃 TIFF 并写日志，
不会阻塞采集帧；暗场 TIFF 与手动单帧的扣暗前 TIFF 不受该开关影响。
编号是**文件内全局帧号**：追加时第二段从 `scan_005.tif` 开始，不会覆盖历史；
暗场按会话写 `dark_session###.tif`，第一段另写 `dark.tif` 兼容旧脚本。

### 写入方式与 `/sessions`（v1.4.5）

- 目录里已有 `scandata.h5` 时，最终确认之后才询问：**覆写**（旧目录改名为
  `<目录>__backup_<时间>` 后新建）、**追加**（先校验再续写）、**取消**（不写任何文件）。
  覆写不再删除旧数据。
- 新建会话第一次写盘用独占创建；目标文件若已存在则本次写入失败（`write_failed`），
  不会退化成追加。只有本会话创建/追加成功的文件才允许写收尾元数据、轨迹和 TIFF；
  目标被抢占时收尾不改写、也不产生新 TIFF。
- 追加预检在**打开并读取的同一个 H5 句柄**上取文件身份，随校验结果返回并登记；
  不在关闭句柄后按路径重新取。追加首帧再用句柄核验与它比较，目标被替换/重建则
  拒绝写入且不登记归属，收尾/轨迹也不会碰替换后的文件。
- 首帧之后每一帧都是**先打开、再核验该句柄的身份**（`os.fstat` fd），并用同一句柄
  写入；追加首帧/后续帧统一 `r+`。目标被替换时句柄不符、拒绝写入；被移走时 `r+`
  打开失败，不会新建残缺 H5。轨迹写入与收尾同样按句柄核验。
- 写一帧是“五个数组一起提交”：任一数组失败就整帧回滚；首帧写盘失败立即停止采集，
  后续帧不再提交，保证 H5 前缀、采集帧号、TIFF 与轨迹一一对应；收尾若仍发现长度
  不一致，会截断到共同完整前缀（`repaired_prefix=true`）并按前缀帧数报告。
- 追加前检查：`/data` 三维/uint16/可扩展/按帧分块、ROI 尺寸**和偏移**一致、
  `/x`、`/y` 长度一致、坐标映射/原点/坐标系一致、相机与飞扫像元标定一致、
  **实际硬件 ROI**（`hw_roi_size`/`hw_roi_offset`/`sw_crop_offset`/`roi_steps`）一致、
  **物面标定**（`object_pixel_size_um`）一致、扣暗状态一致；二维手动单帧文件、
  已有非空飞扫轨迹的文件会被拒绝。曝光与波长允许变化，写入各自会话。
- 每段会话写 `/sessions/session_NNN`：`start_frame`、`end_frame`、`frames`、`status`、
  `acquisition_mode`、`frame_time_source`、`exposure_ms`、`wavelength_nm`、
  `roi_w`/`roi_h`/`offset_x`/`offset_y`、`hw_roi_size`/`hw_roi_offset`/
  `sw_crop_offset`/`roi_steps`、`object_pixel_size_um`、
  `position_axis_mapping`、`camera_pixel_size_um`/`fly_calc_pixel_size_um`、
  `processing_state`、`stage_origin_x_mm`/`stage_origin_y_mm`、`dark_source`、
  `dark_tiff_path`、`tiff_first_frame`/`tiff_count`、`trace_available`/`trace_frame_base`。
  旧文件首次追加会补一段 `legacy_unknown`（边界可知、时刻 NaN）。
- 写盘失败或关键节点缺失时，`scan_status` 标 `write_failed`/`aborted`，
  `scan_error` 记真实原因，`frame_count` 只算实际写成功的前缀。
- `/frame_time_s` 取 worker 读帧时刻（`frame_time_source=host_read`），不受显示、
  TIFF 保存和 H5 写盘延迟影响。
- 拆分工具 `app/tools/split_appended_scan.py` 默认只预览；生成副本用
  `--boundaries 0,5,9` 或 `--frames-per-scan N`，默认独占创建（`--overwrite` 才覆盖）。
  轨迹按副本实际保留的 `frame_id` 筛选，再用获得轨迹映射的帧集合重算覆盖状态：
  只有部分帧有轨迹时 `fly_trace_covers_frames=0`，并写 `fly_trace_frames_with_trace`；
  缺 `frame_idx`/无采样/无轨迹时不生成组并写明原因；`frame_id_offset` 取副本首个
  真实 `frame_id`，二次拆分后仍与 `/frame_id`、轨迹 `frame_idx` 对齐。

### v1.3.0 采集语义属性

新增属性只补充“这些数值是什么、从哪来”，不改旧字段含义：

| 分组 | 属性 |
|---|---|
| 版本与模式 | `software_version`、`acquisition_mode`（`point_scan`/`fly_scan`/`manual_single_frame`） |
| 数组语义 | `intensity_axes`（`frame,y,x` 或 `y,x`）、`intensity_leading_dim`、`intensity_unit`、`intensity_dtype` |
| 单位 | `wavelength_unit`、`exposure_time_unit`、`frame_time_unit`、`position_unit` |
| 像元来源 | `camera_pixel_size_um` / `camera_pixel_size_source`、`fly_calc_pixel_size_um` / `fly_calc_pixel_size_source`、可选 `object_pixel_size_um` / `object_pixel_size_source`、`legacy_pixel_size_note` |
| 处理状态 | `processing_state`（`raw`/`dark_subtracted_clipped`）、`processing_state_source`、`dark_source`、`dark_shape`、`dark_tiff_path` |
| 坐标 | `position_origin`（`first_frame`）、`position_coordinate_frame`（`logical_scan_xy`）、`position_columns`、`position_axis_mapping`、`stage_origin_x_mm`/`stage_origin_y_mm` |
| 时间 | `time_base`、`frame_time_origin`、`exposure_time_definition`、`frame_id_source` |
| 写盘状态 | `scan_status`（`in_progress`/`completed`/`aborted`）、`scan_error`、`frame_count`、`frame_count_expected`、`length_check`、`scan_finished_utc`、`scan_duration_s` |
| TIFF | `tiff_frames_enabled`、`tiff_frames_state`、`tiff_frame_count`；手动单帧为 `tiff_image_path`、`tiff_image_state` |
| 扣暗标记 | `dark_subtracted`（1/0）、`data_semantics`（`dark-subtracted_clipped`/`raw`）；外部读取端据此判断是否还要扣暗 |
| 飞扫轨迹 | `fly_trace_available`、`fly_trace_reason`、`fly_trace_source`、`fly_trace_rate_hz`、`fly_trace_time_base`、`fly_frame_position_source`、`fly_trace_covers_frames`、`fly_planned_frames`、`fly_actual_frames` |


字符串属性统一以**变长 UTF-8** 存储（不再是字节数组），MATLAB 的 `h5readatt` /
`h5read` 可直接得到正常中文。以前采集的旧文件仍是字节数组，在 MATLAB 里会显示乱码，
需要的话可以用 Python 转存一次。

“自动扫描”页“保存设置”里的 **📂 载入参数** 按钮可以选择一个已有的 `scandata.h5`，
把上述参数回填到界面（曝光、ROI/偏移、扫描模式、自动扫描范围/步长、飞扫范围/步长、
采样、飞扫轴/模式/速度/曝光/模糊/像素大小），不会移动位移台，也不会改保存目录；
载入后会刷新预计张数、飞扫计算结果和路径预览，并**重新把 ROI/偏移下发给相机**
（PCO 会按步长对齐并回填实际值），避免“界面上有数值但相机没生效”。

## 高频位置轨迹 `/position_trace`

飞扫时额外记录一条**被动**的高频位置轨迹（只记录，不参与扫描时序、不改曝光/速度/
帧周期）。原有 `data/x`、`data/y` 和 `fly_*` attrs 完全不变，旧读取端不受影响。

实现要点：

- **XPS 硬件 Gathering**（首选）：`GatheringReset → GatheringConfigurationSet
  (['GroupN.Pos.CurrentPosition','GroupN.Pos.SetpointPosition', ...]) →
  GatheringRun(N, Divisor) → GatheringStop → GatheringDataMultipleLinesGet`。
  XPS-D 固件（实测 `XPS-D-USB_N13105`）支持定时事件触发，`Divisor=1` 约 10 kHz；
  程序用 `Divisor=5`（0.5 ms，约 2 kHz，2 ms 曝光窗内约 4 点），
  超长扫描会自动放大周期避免 250k 点缓冲截断（`truncated=true`）。
- **降级**：Gathering 失败时退化为约 100 Hz 主机轮询（`source="polling"`）；
  再失败则 `available=false` + `reason`，**扫描照常进行**。
- **曝光窗对齐**：pco.panda 没有曝光/帧起始 TTL 输出，因此 `window_source="host_clock"`、
  `camera_ttl=false`，窗口按 `[t_frame − exposure, t_frame]` 反推（`t_frame` 是主机
  收到该帧的时刻，实际曝光结束还早一个读出时间，属已知偏差）。
- **时间基准**：`t_s = 序号 / 实测采样率`，`t0` 由主机在 Gathering 启动瞬间取
  monotonic 时间戳，`t0_epoch` 另存墙钟；帧时间戳与轨迹同一时钟。

`/position_trace` 内容（`N` = 轨迹采样点，`M` = 图像帧数）：

| 名称 | 形状 | 类型 | 说明 |
|---|---|---|---|
| `t_s` | (N,) | float64 | 秒（相对 t0） |
| `x_mm` / `y_mm` | (N,) | float64 | 实测位置（CurrentPosition） |
| `x_cmd_mm` / `y_cmd_mm` | (N,) | float64 | 指令位置（SetpointPosition） |
| `exposure` | (N,) | uint8 | 1 = 该采样点在曝光窗内 |
| `frame_idx` | (N,) | int32 | 所属帧号，-1 = 非帧期 |
| `frame_time_s` | (M,) | float64 | 每帧时刻（相对 t0） |
| `frame_exposure_s` | (M,) | float64 | 每帧曝光时间 |
| `t_detect_s` | (M,) | float64 | 主机检测到该帧的时刻 |
| `stage_x_mm` / `stage_y_mm` | (M,) | float64 | 按帧时刻插值得到的绝对台位坐标 |
| `raw_x_mm` / `raw_y_mm` | (N,) | float64 | 控制器原始记录位置 |
| `raw_dev_um` | (N,) | float64 | 原始记录与轨迹的偏差 µm |
| `L_um` | (N,) | float64 | 曝光窗内位移（运动模糊量）µm |
| `end_frame` | (N,) | uint8 | 1 = 端点/换行帧（由 `L_um` 推导） |

attrs（`available=false` 时只有 `reason` 等少量字段）：

- 采样：`rate_hz`、`source`（`xps_gathering`/`polling`）、`controller`、`firmware`、
  `t0_epoch`、`n_samples`、`available`、`divisor`、`truncated`、`fly_axis`
- 时序：`window_source`、`camera_ttl`、`frame_time_src`（`sdk_metadata`/`host_detect`）、
  `timestamp_ref`、`frame_pos_source`（`trace_interp`）、`clock_offset_s`
- 汇总：`median_window_L_um`、`median_window_L_cruise_um`、`median_window_L_all_um`、
  `L_definition`、`median_window_spacing_mm`、`spacing_cruise_measured_mm`、
  `spacing_all_measured_mm`、`median_window_speed_mm_s`、`frame_period_median_s`
- 诊断：`raw_pos_median_um`、`raw_pos_p95_um`、`raw_dev_if_start_um`、
  `raw_dev_if_end_um`、`step2_residual_um`、`step2_residual_px`、
  `end_frame_threshold_um`、`pixel_size_mm`、`window_note`、`frame_time_note`、
  `stage_pos_note`

分析工具：

```bash
python tools/position_trace_report.py <scandata.h5> [输出目录]
```

输出 `position_trace.csv`、`trace_x_vs_cmd.png`（实测/指令）、
`trace_exposure.png`（曝光窗标记）、`trace_L_hist.png`（每帧 L 直方图）和
`position_trace_summary.txt`（采样率、L 中位数、帧距、跟踪误差等）。

### 三个前置问题的实测答案

1. **XPS 固件 / 定时 Gathering**：`XPS-D-USB_N13105`，支持
   `GatheringRun(N, Divisor)` 定时触发（不依赖轨迹脉冲），`Divisor=1` 实测约
   10 kHz（0.1 ms），可用 0.2–1 ms；单次缓冲上限 250000 点。
2. **PCO TTL**：pco.panda 26 只有 USB3 接口，没有曝光有效/帧起始 TTL 输出
   （description 中 `has trigger extexpctrl=False`），只能主机时钟反推窗口。
3. **飞扫触发方式**：当前用 `GroupMoveAbsolute`（S-gamma 速度曲线），
   不是 waveform→analog，也不是 PVT 轨迹模式，所以用定时 Gathering。

### 开销与扰动

- Gathering 启动约 2.8 ms（在运动开始前）、结束读取约 38 ms（扫描结束后）；
- 每帧 `mark_frame` 约 1.5 µs，相对 65 ms 帧周期 < 0.01%；
- 不改变相机触发/曝光/帧周期，也不参与运动控制。

### 曝光时刻：相机硬件时间戳（软件版 TTL）

- **P0（已实现）**：PCO 元数据里有逐帧硬件时间戳 `timestamp bcd`
  （`image counter` + 年月日时分秒，秒带 µs，1 µs 分辨率），从
  `camera.image()` 的 metadata 里读，不需要 listener。
  **注意：不能开 `configuration={"timestamp": "ascii"}`** —— panda 只支持
  ascii 时间戳，而该模式会把时间戳“烧录”成文字到图像左上角（前几行饱和），
  污染图像与 Max 统计。驱动在打开相机时统一设 `timestamp="off"`，
  **关闭叠加后元数据里的 `timestamp bcd` 仍然存在**，逐帧计时不受影响。
  每帧同时记录 `t_detect_s`（主机 `perf_counter`，对照用）和相机时间戳；
  `frame_time_s` 优先用相机时间戳映射到轨迹时钟，`frame_time_src="sdk_metadata"`，
  没有时退回 `host_detect`。
- **时间戳语义自动判别**：PCO 文档没写死时间戳是曝光开始还是结束，程序会分别按
  “开始”和“结束”拟合一次，取与轨迹记录位置残差更小的定义，写入
  `timestamp_ref`（实测 panda 为 `exposure_start`）。
- **P1（已改为轨迹插值）**：帧位置不再单独采一次。每帧位置直接由 2 kHz 轨迹按
  `stage_x/y_mm = interp(trace, frame_time)` 得到，根本上消除了“读完图再读位置”
  带来的 1–3 µm 读出抖动。原始记录位置（读完图后采）只保留作对照，写
  `raw_x/y_mm` 与 `raw_dev_um`；其与轨迹的偏差中位约 **4–6 µm（1.6–2.5 px）**，
  p95 在换向/加减速帧可达 **30–40 µm**（直线巡航段通常 <8 µm），写进 attrs
  `raw_pos_median_um`/`raw_pos_p95_um`。相机时钟与主机时钟的常数偏移记在
  `clock_offset_s`，只影响整体平移。
- **P1 说明**：不再做“自由 τ 拟合”，也不再存 `x_corr/tau_ms`；之前的 0.12 px
  是允许每帧自由滑动 τ 造成的退化指标，已删除。
- **P2（已实现）**：15.625 ms 量化来自 Windows 默认定时器粒度（`time.sleep(0.001)`
  实际按 15.6 ms 取整），不是 GUI 定时器；`LogicWindow` 启动时调用
  `timeBeginPeriod(1)`、退出时释放，取帧检测抖动降到 ~1 ms。帧时刻本身已由 SDK
  时间戳给出，不再受量化影响；实测帧间隔 76.37 ms，不是 15.625 ms 的整数倍。
- **P3（已实现）**：根属性区分计划值与实测值
  （`fly_frame_period_ms_plan`/`fly_spacing_mm_plan` 与
  `frame_period_median_measured_ms`/`spacing_cruise_measured_mm`），
  写 `x0_stage_mm`/`y0_stage_mm`；每窗 L 存成 `L_um` 数据集并注明定义
  （窗口内拟合斜率 × 曝光），端点帧由 `end_frame` 标记（阈值
  `max(8 µm, 0.85 × L 的 75 分位)`），巡航/端点间距分开统计。

实测（pco.panda 26，2048²，11 ms，1.136 mm/s）：`frame_time_src=sdk_metadata`，
`frame_pos_source=trace_interp`；巡航 L = **12.47 µm**，帧距 **0.0869 mm**（≈ v×T），
端点帧 7 个被标记；原始“读完图再读位置”与轨迹的偏差中位 **6.4 µm（2.6 px）**、
p95 **30.6 µm**（含换向帧；这是诚实的 before 数字，不是补偿后的拟合残差）。
时间戳语义固定按“曝光开始”处理，`raw_dev_if_start_um`/`raw_dev_if_end_um`
分别记录两种假设的偏差（本次 2.4 vs 12.0 µm，支持“开始”）。

## 环境配置

在项目根目录打开 PowerShell，使用 `project_environment.yaml` 创建环境：

```powershell
conda env create -f project_environment.yaml
conda activate acquisition_env
python main.py
```

已有 `acquisition_env` 时更新依赖：

```powershell
conda env update -n acquisition_env -f project_environment.yaml
```

环境使用 Python 3.11，包含界面、H5/TIF 保存、PCO、IDS、Thorlabs 和 Newport
所需的 Python 依赖，其中 PCO 保持 `pco==2.6.0`，Newport CONEX-CC 使用
`pythonnet`。厂商原生 SDK、相机驱动及 CONEX-CC 软件仍需单独安装。
Photometrics、Basler 和 QHY 独立示例的可选依赖见环境文件中的注释。
Andor 通过 `ctypes` 调用厂商 SDK3，不需要额外的 pip 包。

IDS 相机不再需要替换 pylablib 的 `uc480.py`：程序打开相机时会在运行时
兼容 `IS_NO_SUCCESS` 返回码（见 `camera.py` 的 `_open_uc480_camera`）。
`hardware/IDS/uc480.py` 是早期版本的旧文件（缺少 `get_color_mode`），直接覆盖
site-packages 里的同名文件会导致 `AttributeError`，不要再这样替换。

## PCO 相机（panda 系列）

在“相机”里选 `PCO` 即可连接。程序支持 pco.panda 4.2（2048×2048、16 bit、
像元 6.5 µm、ROI 步长 32/8）和 panda 26（5120×5120、像元 2.5 µm、步长 8/2）等；
像元按传感器尺寸自动识别，连接后飞扫页“像素大小”会自动填 6.5 或 2.5 µm。
驱动走 PCO 官方 Python 包 `pco` 2.6.0 + `hardware/PCO/pco_camera.py`。

安装（换机器时照做）：

1. 安装相机 USB3 驱动（`pco.usb3`，设备管理器里能看到 `pco.panda`）；
2. 安装 PCO Python 包：从 `vendor\PCO_SW_PCOPYTHON.zip` 里解出
   `pco-2.6.0-py3-none-win_amd64.whl`，执行
   `python -m pip install <该 whl>`（wheel 自带 `sc2_cam.dll` 等 SDK 运行库，
   不需要另外装 PCO SDK），并 `pip install requests`；
3. 打开相机前关闭 PCO Camware 等会占用相机的程序。

说明：

- **硬件 ROI + 软件补齐（1 px 精度）**：“4. 采集区域与偏移”里的 Size/Offset
  默认 2048×2048，勾选 **“硬件 ROI + 软件补齐（1 px 精度）”**（默认勾选）后：
  - 硬件按相机步长裁剪传感器（PCO panda 4.2 为 X=32 px、Y=8 px；panda 26 为
    X=8 px、Y=2 px），只读出硬件画布，帧率明显提高；
  - 硬件画布按步长向上取整（对齐时正好等于请求，最多大一个步长），偏移中不足
    一个步长的部分、以及宽高不是步长整数倍的零头，由软件在画布内精确裁剪
    （`crop_image` / 扫描线程同一套参数）；
  - 因此界面的 `Size W/H`、`Offset X/Y` **始终按 1 px 生效**，不再被步长吸附；
    ROI 区下方会显示实际几何，例如
    `硬件 544×520 @ (768,768) + 软件残余 (-6,+1) → 输出 512×512`；
  - 取消勾选则恢复传感器全幅，ROI 全部用软件裁剪（帧率不变）。
  连接相机、改 Size/Offset、切换勾选框时立即生效并刷新帧周期/飞扫预计；
- `Size` 可以不是步长整数倍，硬件会自动向上取整、软件裁回请求尺寸；窗口贴边时
  软件偏移会夹紧并在日志提示。H5 额外记录 `hw_roi_size`、`hw_roi_offset`、
  `sw_crop_offset`、`roi_steps`，便于还原图像对应传感器的位置；
- 12-bit 数据在界面上仍按 16 位满量程左移显示，H5/TIF 保存原始值；
- **帧周期用软件限帧实现（可设任意值）**：pco.panda 固件没有硬件帧率/帧间延迟命令
  （`PCO_SetFrameRate` 返回“Command/data not supported”），程序用软件节拍控制：
  到设定时刻才返回一帧，期间多读的帧丢弃。可以设任意周期（如 100、333 ms），
  平均间隔等于设定值；但不能快于相机自然周期（曝光 + 读出，2048×2048 约 65.5 ms），
  单帧时刻会受相机帧率影响有 ±1 帧抖动。设置后自动回填实际值并刷新帧距/预计张数；
  改曝光或硬件 ROI 后会按原目标重新套用；
- 默认 ROI 2048×2048（panda 4.2 即全幅；panda 26 从 5120×5120 中心裁剪），可改 `Size W/H`；
- 扫描时自动切到软件触发，逐点触发/读图；曝光超范围会提示
  “PCO 曝光范围 0.005–350.0 ms”。


在初始化Newportxps()对象时，如出现SFTP报错的情况，按照提示使用ssh-keyscan (IP of motion controller) >> ~/.ssh/known_hosts 更新公钥。
注意在Windows系统上使用此命令获取的konwn_hosts文件的编码方式可能为UTF-16，需要转换为UTF-8，否则仍会报错。

## PM 相机
启动前必须把曝光调整到大于10ms，不然无法读图

## Newport 串口位移台（CONEX-CC）

在“位移台”中选择 `newports`（`NewPort` 为网口 XPS 控制器）。串口号与
`NewPort` 的 IP 一样在程序中配置：修改 `main.py` 的 `DeviceLoader.run()`
中 `case "newports"` 下的 `port_x="COM3"`、`port_y="COM4"`，以设备管理器
为准。窗口不提供串口编辑框。
需要安装 Newport CONEX-CC 软件；环境文件已包含
[`pythonnet`](https://pypi.org/project/pythonnet/) 依赖。

点击“连接”后，再点击“初始化（寻零/使能）”。未建立参考点的轴会执行寻零，
禁用的轴会被使能，已就绪的轴保持当前位置。初始化在后台依次处理 X/Y 轴，
每轴最多等待 60 秒；双轴就绪后才允许移动或扫描。失败原因显示在日志中，
排除问题后可再次点击初始化。寻零超时会尝试停止该轴。

“归零”返回初始化完成时记录的位置；初始化不会修改现有坐标偏移
`init_pos=(-13.0, -13.0)`，因此参考点处的逻辑坐标通常显示为 -13 mm。

模拟测试（无需连接硬件）：

```powershell
python -m unittest discover -s tests -p "test_newport_initialization.py" -v
```

命令及状态处理依据 Newport 官方
[控制器手册](https://www.newport.com/mam/celum/celum_assets/resources/CONEX-CC_-_Controller_Documentation.pdf)
和[命令接口手册](https://www.newport.com/medias/sys_master/resources/hb8/h1c/9954226831390/CONEX-CC%20-%20Command%20Interface%20Manual/CONEX-CC-Command-Interface-Manual.pdf)。

### Newport XPS（网口）

在“位移台”中选择 `NewPort`（`motion_controller.xps`）。控制器 IP 默认取环境变量
`XPS_IP`，未设置时用 Newport 出厂默认 `192.168.0.254`。

“轴组 X/Y”下拉框选择本次扫描使用的两个轴组（Group1–Group6 任选，不能相同），
按顺序映射到逻辑轴 0/1：

```python
device_instance.init_groups([x_group, y_group])   # 轴0 -> X, 轴1 -> Y
```

默认 X=Group1、Y=Group2（可在界面改；轴组数量以控制器 system.ini 为准，
界面六个选项覆盖现场全部轴组）。其余轴组保持空闲，适合多轴光路按实验切换两轴。
修改轴组后需重新连接位移台（或重启程序）才生效。如实际接线与 X/Y 相反，在界面
勾选“交换 XY”即可，无需改代码。

**Group6 是高速台**（IMS300CCHA，行程 0–300 mm，最大 200 mm/s、600 mm/s²；
其余 Group1–5 为 MFA，25 mm、2.5 mm/s、7.5 mm/s²）。飞扫时软件会按所选轴的
`axis_max_velocity/axis_accel` 更新速度上限，并用 `v_peak≈sqrt(a·L)` 提示短行程
达不到设定速度。加速度取控制器当前 SGamma 值（不是 system.ini 的 450）。注意：XPS 上未 homed 的轴组（`Not referenced`）不能直接参与
XY 连接，程序不会自动回零；先把第二个轴回零再连。

## PCO 相机

PCO 使用官方 `pco` 库，独立集成文件为 `hardware/PCO/pco_camera.py`。
在界面选择 PCO 即可；原有 `from camera import PCOCamera` 仍然可用。

### 安装

使用项目配置的 Python 3.11 环境，安装相机对应的 PCO 驱动，再执行：

```powershell
python -m pip install pco==2.6.0
```

`pco 2.6.0` 要求 Python >=3.8 且 <3.13；不要在 Python 3.13 环境安装。
启动程序前关闭占用相机的 Camware。PCO 接入不再依赖 pylablib 的 SC2 DLL
搜索路径或 `PCO_SC2_DLL`；其他使用 pylablib 的相机不受影响。

### 独立采集

在项目根目录运行下面的 Python 代码：

```python
from hardware.PCO import PCOCamera

with PCOCamera(frame_timeout_s=5.0, buffer_count=8) as cam:
    cam.set_ex_time(0.01)  # 秒，即 10 ms
    cam.start_acquisition()
    image = cam.read_newest_image()
    print(image.shape, image.dtype, cam.get_bit_depth())
    print(cam.last_metadata)
```

多相机时可以指定 `serial_number=相机序列号` 和 `interface="USB 3.0"`。
连续预览使用环形缓冲（至少 4 帧），输出独立的二维 Mono16 数组；
`get_bit_depth()` 返回传感器位深。每次读取等待未读的新帧，超时或 SDK 错误
会传到界面日志，不再静默返回 `None`。默认等待上限为 5 秒，长曝光时自动延长
至相机帧周期加 2 秒。修改曝光会重建正在使用的缓冲，排除旧曝光图像。

扫描流程自动切换到软件触发，每个位移点到位后触发一次；独立使用时依次调用
`set_trigger_mode("software")`、`start_acquisition()`、`trigger()`、
`read_newest_image()`。`flush_image_queue()` 跳过已完成的旧帧；连续模式下已开始
曝光的帧仍可能在清空后到达，因此按点扫描应使用软件触发。

### 验证与排查

```powershell
python -m unittest discover -s tests -p "test_pco_camera.py" -v
```

这些测试使用模拟 SDK，验证新帧等待、清空缓冲、曝光切换、软件触发和资源释放。
实机还需验证连续预览、修改曝光、短扫描及关闭后重连。若报错，保留完整错误码；
先在 Camware 确认相机能够取图，再关闭 Camware 重试程序。

接口依据：[官方 pco 包](https://pypi.org/project/pco/2.6.0/)、
[pco.python 手册](https://filehub.excelitas.com/api/public/dl/MMIlwdGz/PCO_MA_PCOPYTHON.pdf)。

## Andor 相机（Zyla / SDK3）

Andor 相机通过厂商 SDK3 运行库 `atcore.dll` 采集，独立集成文件为
`hardware/Andor/andor_camera.py`。在界面“相机”中选择 `Andor` 即可连接到
第一台真实相机（会自动跳过 SDK 自带的 `SFT-####` 模拟相机）。

### 读到的型号信息

打开相机后会从 SDK 读取只读标识，并写进“系统日志”：

- `CameraModel`（型号，如 `ZYLA-5.5-USB3`）、`CameraName`（`Zyla`）、
  `CameraFamily`、`FirmwareVersion` → `AndorCamera.camera_model` /
  `.camera_name` / `.camera_family` / `.firmware_version`；
- 日志出现两行：初始化行（型号、SN、分辨率、快门、位深、SDK 路径），以及
  `相机就绪 | 型号: ZYLA-5.5-USB3 | 位深: 16 | 饱和阈值: 65535`；
- 完整的 `AndorCamera.info()` 还带传感器尺寸、像元、读出档、固件版本，便于排查。
  未实现某项特性的机型对应字段留空，不影响采集。

### 像元大小（pixel_sizes.json）

像元不再写死，按**型号查表**得到：

- 表文件 `app/pixel_sizes.json`，格式就是 `{"型号": 像元µm}`，可直接手工编辑；
  环境变量 `ACQ_PIXEL_SIZE_FILE` 可指向别的文件；
- Andor 用 SDK 的 `CameraModel`（如 `ZYLA-5.5-USB3`）作键；PCO 先用传感器尺寸
  自动判断（2048²→6.5 µm、5120²→2.5 µm），判断不出再用 description 的 `type` 查表；
- 匹配忽略大小写/空格/标点，一方是另一方前缀（≥5 字符）也算命中，例如表里写
  `ZYLA-5.5` 可以覆盖 `ZYLA-5.5-USB3`；命中的多个型号像元一致时直接采用；
- **查不到时**弹窗询问一次：填完立即生效，并写回 `pixel_sizes.json`，
  下次同型号自动匹配（日志会打印 `像元大小: 6.5 µm（型号表(...)）`）；
  取消填写则按界面当前值计算，并在日志里警告；
- 文件缺失、损坏或目录不可写都不会影响启动：内置常见机型兜底，
  写不进去时退到 `%LOCALAPPDATA%\acquisition_app\pixel_sizes.json`。

### 依赖与查找顺序

需要安装 Andor SDK3（默认路径 `C:\Program Files\Andor SDK3`，可用 `ANDOR_SDK3_DIR` 指定）和相机 WinUSB 驱动，
不需要额外的 pip 包。程序按以下顺序查找 `atcore.dll` 所在目录：

1. `AndorCamera(sdk_dir=...)` 参数；
2. 环境变量 `ANDOR_SDK3_DIR` / `ANDOR_SDK3_HOME` / `ANDOR_SDK_HOME`；
3. 注册表卸载项中名称含 `Andor` 的安装目录（SDK3 优先于 SOLIS）；
4. `C:\Program Files`、`C:\Program Files (x86)` 及各固定磁盘根目录下的
   `Andor SDK3` / `Andor SOLIS`。

`atcore.dll` 通过进程 DLL 搜索路径加载设备插件，驱动会在加载前把 SDK 目录加入
`PATH`；缺少这一步时 `DeviceCount` 会报 0。启动程序前请关闭 SOLIS，否则
`AT_Open` 返回 38（相机被占用）。

USB3 相机 `AT_Open` 通常需要 5–15 秒。连接期间“打开”按钮会显示
“连接中… Ns”并持续计时，成功后变为“已就绪”，失败会弹窗并在日志中给出原因。

### 默认参数

打开相机即应用本光路要求的默认值，初始化日志会打印实际快门模式与位深：

- `ElectronicShutteringMode = Global`：全局曝光（全局快门）；
- `SimplePreAmpGainControl = 16-bit (low noise & high well capacity)`：**16-bit 读出档**；
- `PixelEncoding = Mono16`：16-bit 数据容器，`BitDepth` 回读 16；
- `CycleMode = Continuous`、`TriggerMode = Internal`，并启用传感器制冷。

**12-bit / 16-bit 的关键**：Zyla 的位深由增益档 `SimplePreAmpGainControl` 决定，
只设 `PixelEncoding=Mono16` 只是换数据容器，ADC 仍是 12 bit（`BitDepth` 回读
`12 Bit`、饱和值 4095）。驱动现在默认选 `16-bit (low noise & high well capacity)`
档，实测 Zyla（2560×2160、6.5 µm）：

```
SimplePreAmpGainControl = 16-bit (low noise & high well capacity)
PixelEncoding = Mono16   BitDepth = 16 Bit   PixelReadoutRate = 280 MHz
```

饱和阈值因此为 **65535**。若某台相机没有 16-bit 档，驱动打印提示后按实际位深运行，
不会中断采集；“卷帘/全局”切换后也会重新选回 16-bit 档。

**快门模式可在界面切换**：“硬件控制 → 3. 相机参数 → 快门模式”可选
**全局 (Global)** / **卷帘 (Rolling)**，切换时会自动停/起采集，并在切换后重新
应用 16-bit 档位；当前快门、位深、读出速率和增益会显示在下方并写入日志。
扫运动物体或飞扫时建议用 Global（Rolling 是逐行曝光，行间存在时间差，会产生
倾斜/畸变）。

**560 MHz 读出模式**：“3. 相机参数 → 读出速率”实际填充的是相机的
`PixelReadoutRateMapper`，Zyla 5.5 有两个模式：

- **560 MHz - fastest readout**：高速档，**保持 16-bit**；实际
  `PixelReadoutRate` 回读 280 MHz，但读出时间约 9.5–10 ms（200 模式约 26–27 ms）。
  实测约：1024² 52 fps、2048² 44 fps、全幅 2560×2160 34 fps（全幅受 USB3
  吞吐限制）；
- **200 MHz - lowest noise**：默认低噪声档，实际 `PixelReadoutRate` 100 MHz，
  1024² 约 19 fps，2048² 约 18 fps。

560 不是 `PixelReadoutRate` 的枚举值，只查那个特性会看不到 560；驱动用
`readout_modes()/get_readout_mode()/set_readout_mode()` 走 mapper。切换时自动
停/起采集，并重新应用 16-bit 档；扫描中禁止切换。实测最低曝光：560 模式
**9.24 µs**，200 模式 **25.41 µs**（16/12-bit 相同）。

当前模式写入 H5 根属性 `camera_readout_mode`（如 `560 MHz - fastest readout`），
实际速率写入 `camera_readout_rate`（如 `280 MHz`）。完整实测表见
`docs/ANDOR_READOUT_2026-12-02.md`。

**最短帧周期/最高帧率**：飞扫页“帧周期”旁有 **“最短”** 按钮，下面显示
“相机最短帧周期: X ms（最高 Y fps）”。数字由相机 `FrameRate` 上限按当前
ROI/曝光计算；点“最短”只更新计划和预计帧数，不会立刻改变实时预览帧率。
真正开始飞扫时才把该周期下发相机；调光/预览统一限制在 30 fps，避免高帧率
把相机队列堆满导致刷新延迟。改变 ROI、曝光、读出模式后提示会自动更新，
扫描中按钮禁用。

Andor 的“硬件 ROI”会真正设置 `AOIWidth/AOIHeight/AOILeft/AOITop`
（按 4 px 对齐；`SensorWidth/SensorHeight` 作全幅坐标），H5 根属性会出现
`hw_roi_size` / `hw_roi_offset`。如果 1024×1024 提示的最短周期约 20 ms
而不是约 10 ms，说明当前仍是全幅读出，检查“硬件 ROI”是否勾选。

Zyla 4.2 在全局曝光 + 16-bit 下满幅帧周期约 30 ms（≈33 fps）；曝光长于读出
时间时，帧周期约为“曝光时间 + 20 ms”。界面默认曝光 0.1 ms 可用；Zyla 全局
曝光下最短曝光约 0.01 ms，超出范围会给出明确提示。

连续预览会把相机帧率限制在 25 fps（`continuous_fps` 参数），让相机略慢于界面
30 fps 的读取节奏。相机若比程序读得快，缓冲队列会被填满，SDK 会停止出图
（表现为 `AT_WaitBuffer` 超时）；限制帧率后不会再出现。若 USB 链路偶尔卡住，
驱动会在连续模式下自动重启一次采集（控制台打印“取流超时，正在重启采集”），
预览不会因此中断；软件触发扫描时的超时会正常报错。

### 独立采集

```python
from hardware.Andor.andor_camera import AndorCamera

with AndorCamera(exposure_s=0.01) as cam:
    cam.set_ex_time(0.01)          # 秒
    cam.start_acquisition()
    image = cam.read_newest_image()
    print(image.shape, image.dtype, cam.get_bit_depth(), cam.get_frame_period())
```

扫描流程会自动切换到软件触发：每个位移点到位后依次调用
`set_trigger_mode("software")`、`flush_image_queue()`、`trigger()`、
`read_newest_image()`，扫描结束恢复连续采集。多相机时用
`AndorCamera(serial_number="<序列号>")` 指定序列号。

### 排查

- “未发现 Andor 相机”：确认 USB3 线缆与供电、设备管理器中能看到 Zyla、SOLIS 已关闭；
- 错误码 38：相机被 SOLIS 或 SDK 示例程序占用，关闭后重试；
- 曝光设置报超出范围：全局曝光下最短约 0.01 ms，请调大曝光；
- 帧率偏低：确认仍处于全局曝光 + 16-bit（初始化日志），并检查是否误开了长曝光；
- 相机刚上电就点“打开”报“提交缓冲区失败（错误码 15）”：相机尚未就绪，
  驱动会自动重试约 6 秒；若仍失败，程序会释放相机并把按钮复位成“打开”，
  等几秒再点一次即可，不需要重启界面。
- 扫描中偶发“Andor 等待图像超时”：多为 USB 偶发停顿或触发落在读出期间。
  软触发模式下驱动会自动重启采集并补发触发（最多 2 次），该点继续采集，
  不会让整次扫描退出；切到软触发后也会先等 0.3 s 让相机重新就绪。
- 扫描结束后恢复连续采集：驱动会校验触发模式，失败时重试 4 次
  （`ensure_continuous`）；若仍未恢复，日志会提示重新“打开”相机或断电重启，
  同时不再启动实时预览，避免相机停在软触发模式里空转、越弄越死。
- 实时预览线程遇到偶发取流异常会自动重启连续采集并重试（最多 3 次），
  不会静默停住画面。

## IDS 相机（uEye）

驱动在 `camera.py` 的 `IDS` 类，使用 pylablib 的 uc480 后端。

- **打开相机的兼容处理**：部分 uEye 驱动对不支持的颜色模式返回
  `IS_NO_SUCCESS`（错误码 1），而原版 pylablib 只把
  `IS_INVALID_COLOR_FORMAT` 当作“该模式不支持”，会在打开相机时直接抛错。
  `_open_uc480_camera()` 在打开期间把这两种返回码都当作“该模式不支持”，
  因此新机器装好 pylablib 即可，无需手工改 `site-packages`。

- **12-bit 全幅需要限速**：UI-388x 在 12-bit、全幅 3088×2076 下若沿用默认像素
  时钟，会出现 `acquired=0`（一帧都不出）；驱动初始化时自动
  `set_pixel_rate(70 MHz)`，此时全幅帧周期约 133 ms。
- **逐点扫描使用软件触发**：`set_trigger_mode("software")` +
  `cam.lib.is_ForceTrigger()`，每个点等位移台到位并清空旧帧后才触发曝光。
  旧实现直接读“最新帧”，而 12-bit 全幅帧周期约 133 ms、扫描只等曝光×1.1
  （几毫秒），于是相邻扫描点经常拿到上一位置甚至更早的图像，表现为两张衍射图
  “几乎一样、只差一个平移”。软件触发后每帧都对应到位后的新曝光。
- 软触发超时会补发一次触发，仍失败则重启采集再试；返回的图像会 `copy()`，
  避免被后续帧覆盖。
- 连续预览（`启动`）仍是自由运行模式；扫描结束后自动恢复连续模式。

## 飞行扫描参数

“飞行扫描”标签页用于设置飞扫轴的扫描速度、曝光时间和运动模糊。像素尺寸按
Andor Zyla 4.2 取 **6.5 µm（0.0065 mm）**，并提供两种参数设置模式：

- **常规**：输入扫描速度（mm/s）和曝光时间（ms），自动计算模糊像素数；
- **反算**：输入模糊像素数，再指定“已知速度”或“已知曝光”，自动计算另一个量；
  另外新增“已知帧距 → 算速度”：输入想要的沿飞扫方向帧距（mm）和曝光，反算所需速度，
  模糊随之确定。

计算关系：

```text
模糊(px)     = 速度(mm/s) × 曝光(s) ÷ 像素大小(mm)
曝光(s)      = 模糊(px) × 像素大小(mm) ÷ 速度(mm/s)
速度(mm/s)   = 模糊(px) × 像素大小(mm) ÷ 曝光(s)
帧距(mm)     = 速度(mm/s) × 相机帧周期(s)
```

**像素大小可填**：飞扫参数里的“像素大小 (µm)”默认 6.5，连接相机后自动填入
（PCO panda 2.5 µm、Andor Zyla 6.5 µm），也可以手动改（换镜头/换相机时用）。
它参与模糊/速度/曝光的所有正反算，并写入 H5（`pixel_size`、`pixel_size_um`、
`fly_pixel_size_um`），载入参数时一并恢复。

结果行同时给出“曝光内位移”（µm），模糊超过 1 px 时显示为红色提示。计算出来的
那一项会以灰底、无箭头的只读框显示，避免和输入项混淆。参数可通过
`LogicWindow.get_fly_scan_settings()` 读取（axis / mode / speed_mm_s /
exposure_ms / blur_px）。

**反算出的曝光会立即下发相机**（防抖 250 ms），实时预览里能直接看到该曝光下的
光子数变化，扫描时也使用这个值。

**步长只决定慢轴方向的行距/行数**：行位置在设定范围内均匀铺开（首末行正好在
±范围/2；步长大于范围时只有一行、居中）。飞扫轴方向是连续出图，相邻帧的间距
= 速度 × 帧周期，可在“帧距(mm)”里直接查看；需要指定帧距时用
“反算：已知帧距 → 算速度”，由帧距反推速度。

**帧周期和速度上限都从硬件读取**：连接相机后，“帧周期”框自动填入相机实际周期
（Andor 约 40 ms 起、IDS 12-bit 约 133 ms）；可以直接修改该值，程序会调用相机的
帧周期接口下发并回读实际生效值，帧距随之变化（帧距 = 速度 × 帧周期）。
连接位移台后，速度框上限自动取该轴的硬件最大速度（XPS 的 `max_velo`，例如 2.5 mm/s），
超出的设置会被限制。

**线长不足时实际速度达不到设定值**：位移台按加速度梯形曲线运动，短线内可能还没
加速到位就要减速。程序会按“线长 + 加速度”估算实际峰值速度，并在结果下方提示，
例如“线长 0.2 mm、加速度 7.5 mm/s²：实际峰值约 1.22 mm/s（设定 2.5），实际模糊约
0.49 px”——这就是设定 2.5 mm/s 时模糊看起来不明显的常见原因。需要更明显的模糊
时应加长线长或提高设定速度（在加速度允许的范围内）。

### 两种采集方式

- **逐点扫描**：在“自动扫描”标签页点“🔴 采集”，逐点移动到位→触发→读图；
- **飞行扫描**：在“飞行扫描”标签页点 **🚀 开始飞行扫描**（或停在该页点“采集”），
  飞扫轴连续匀速运动，相机连续出图，逐帧记录位移台坐标。

“自动扫描”页的“采集方式”下拉现已只保留“逐点扫描”，飞扫参数和启动都在
“飞行扫描”页，避免两种扫描参数混用。

飞行扫描页新增**扫描路径预览**：蓝线/蓝点是按当前范围、步长、飞扫轴计算的预计
采样路径（蛇形走线），红点采集过程中实时叠加的实际帧位置（每 0.5 s 刷新一次），
扫完后保留完整对比；下方“实际”标签同时给出帧数和 X/Y 范围。蓝点数量按“预计每行
帧数”画，与预计总帧数一致，改范围/步长/速度/曝光/帧周期后 0.15 s 防抖自动重绘。
**蓝点位置按速度曲线计算**：短线到不了设定速度时按三角形曲线、长线按“加速-匀速-减速”
梯形曲线，给每一帧算出实际位移，所以加速段/减速段的点明显更密，和实际采集的
疏密一致（预计每行帧数也按同样的曲线时间估算）。
预览图会铺满预览区，点击图像可在更大的窗口里按大尺寸重新渲染查看（不是拉伸放大的
模糊图），图例放在坐标区上方，不遮挡数据点。

扫描开始时会把**预计路径图**保存为 `<保存目录>/fly_path_plan.png`，扫描结束时把
**预计 + 实际点对比图**保存为 `<保存目录>/fly_path_actual.png`，方便事后查看。

**改目录名再采下一组是安全的**：每次点“采集”都会按界面上填写的路径重新确认目录；
即使目标目录里已有 `scandata.h5`（选择覆写或追加），也会先把本次保存目录真正切换
到该路径再写入，不会写回上一组目录（旧版本在“已存在数据”分支提前返回，曾可能
把新数据追加到上一个目录）。

飞扫页和主界面的**曝光时间双向同步**：任意一边修改，另一边立即跟着变，并按原有
防抖逻辑下发相机；反算模式算出的曝光也会同步到主界面。

飞行扫描的实现要点：

- 仅支持“矩形”扫描模式；**范围 X/Y、步长、速度、曝光、飞扫轴全部在
  “飞行扫描”页设置**，不与“自动扫描”页共用；
- 连接位移台后按软限位自动选择**行程余量更大**的轴作为飞扫轴，并把 X/Y 余量
  显示在“飞行扫描”页；**手动选过飞扫轴后不会再被自动改回**（重连位移台/切页签都保持）；
- 速度默认 **2.5 mm/s**（位移台最大值）；每行开始前用
  `PositionerSGammaParametersSet` 把该轴速度设为设定值（**只改速度，加速度/加加速度
  保持控制器原值**），运动按 S-gamma 曲线加速-匀速-减速；飞扫结束后把该轴速度恢复
  为扫描前的值，避免影响后续逐点扫描；
- “预计”一栏按当前范围/步长/速度/帧周期给出**行数、每行帧数、总帧数和行位置**
  （每行耗时按“线长/速度 + 速度/加速度”估算）；扫描过程中“实际”一栏实时显示
  已采帧数与 X/Y 位置范围，结束后对比预计值；
- 修改“飞行扫描”页的曝光时间会**直接下发相机**（250 ms 防抖），无需启动扫描，
  预览画面即可看到光子数变化，并同步到主曝光框，扫描结束后不会被切回旧值；
- 相机切到连续采集（约 25 fps），每行开始前清空积压帧；XPS 的移动命令会阻塞
  到运动结束，因此飞扫轴移动放在**第二条 XPS 连接的独立线程**中执行，主连接
  持续回读位置作为逐帧坐标；
- 逐帧坐标来自位移台回读（不做事后时间对齐），精度足够定位图像但不追求微米级；
- 逐行蛇形往返，行末停稳后再定位下一行。

2.5 mm/s 配合 25 fps 时每帧约 100 µm；需要更密的采样时降低速度。写入 H5 时
会额外记录 `acquisition`（逐点/飞行）、`fly_axis`、`fly_speed_mm_s`、
`fly_blur_px` 等属性。

## 界面操作

鼠标滚轮不会修改数值框（曝光、速度、模糊像素等）和下拉框的值，滚轮只用于滚动
页面，避免悬停时误改参数。

图像下方勾选“中心标记”会显示**过图像中心的十字线**，以及**以图像中心为圆心、
直径可调**的圆（“直径”框，单位像素，默认 1024），用来辅助调节相机的物理位置；
勾选/取消、改直径都会立即重绘，实时预览和扫描预览都生效。

“Log”勾选同样对**实时预览和扫描采集过程**生效（对数显示压缩动态范围），切换时
立即用当前帧重绘；它只影响屏幕显示，保存的 TIF/H5 仍是原始像素值，鼠标读数也
显示原始值。

## 断开与重连（无需重启程序）

“1. 设备连接”里相机和位移台各有一个“断开”按钮：

- **相机**：点“断开”会停止实时预览、关闭相机并重新启用型号下拉框；断电或换相机后
  插电再点“打开”即可。相机已断电导致 SDK 关闭报错时，程序仍会释放连接并允许重开。
- **位移台**：点“断开”会关闭 XPS 主连接和飞扫用的第二条异步连接，随后可重新选择
  “轴组 X/Y”（Group1–Group6）或位移台型号再点“连接”，换另一组台子扫描不必重启。
- 扫描进行中禁止断开设备；相机断开后旧暗场会被清空（断电/换机后暗场已无效），
  位移台断开后 X/Y 显示归零。
