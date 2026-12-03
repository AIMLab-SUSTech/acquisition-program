# 采集、交换与重建文件字段

更新日期 2026-11-29。本文按文件列出必填和选填字段。采集格式依据本地 `acquisition_app_v1.2.0_src.zip`；交换格式依据 `torchpty.data` 的实际 H5 读写。读旧文件时保留原始字段；导入、回填或重打包生成新文件。

## 采集端 scandata.h5（逐点扫描、飞扫）

本节对应采集程序 1.2.0 的 `app/main.py` 中 `_write_scan_to_h5`、`_collect_acquisition_params`、`_write_position_trace`。它使用原生采集布局，通常没有 torchpty 文件头。

**必填**（完成采集后）

| 节点 | 类型和含义 |
| --- | --- |
| `/data` | uint16 `[K,H,W]` 相机 ROI 强度。按 `frame,y,x` 追加，8/12 位原计数提升容器位宽，原值不移位或缩放。当前 writer 按帧分块、gzip + shuffle |
| `/x`、`/y` | 各为 float64 `[K]`，逐帧对应，单位 mm。采集程序的逻辑坐标减首帧。飞扫的这两个数组是采集记录的位置，插值轨迹另存 |

**选填**（部分字段在正常写出时默认存在，历史或采集失败文件可能缺项）

| 节点或属性 | 类型和含义 |
| --- | --- |
| 根 `software`、`timestamp`、`camera`、`camera_serial` | 采集软件标识、本地采集时间、相机类与序列号 |
| 根 `acquisition` / `acquisition_id`、`scan_method` / `scan_method_id`、`scan_range`、`scan_step` | 采集模式、轨迹类型、计划扫描范围和步长。范围、步长为 mm |
| 根 `bit_depth`、`sampling`、`has_dark`、`exposure_time` | 相机有效位深、采样标记、采集端暗场标记、曝光 ms。逐点和飞扫 worker 有暗场时在写 H5 前扣除并截到非负；导入时保留处理状态 |
| 根 `detector_size`、`offset_x/y`、`hw_roi_size`、`hw_roi_offset`、`sw_crop_offset`、`roi_steps` | 相机 ROI 宽高、偏移及步长，单位 px；二元尺寸按宽、高。实际交付尺寸以 `/data.shape` 为准 |
| 根 `wavelength`、`pixel_size`、`pixel_size_um` | GUI 记录。v1.2.0 的 `wavelength` 来自 nm 输入框；`pixel_size` 来自飞扫像素尺寸设置（mm），`pixel_size_um` 为同值的 µm 表示。归属到相机或物面前需结合实验配置；其他历史版本的裸波长依来源解释 |
| 根 `fly_range`、`fly_step`、`fly_axis`、`fly_mode`、`fly_known`、`fly_*_plan` 及其余 `fly_*` | 飞扫计划参数，包括速度 mm/s、曝光与周期 ms、间隔 mm、模糊量 px 和输入像素尺寸 µm。逐点文件也可能保存飞扫页配置，以采集模式字段判定 |
| 根实测统计、`x0_stage_mm`、`y0_stage_mm`、`/position_trace` | 飞扫专用。计划与实测值分别记录；轨迹可用性由 `position_trace.attrs.available` 表示 |
| `/ptycho_params` | 某些旧数据中 MATLAB 或后处理写入的几何回填。它是独立来源，不改变原始采集计数和位置 |

### 飞扫位置轨迹

整个 `/position_trace` 为选填。轨迹可用时，采样级的 `t_s,x_mm,y_mm` 和时间参考应配套；恢复需要逐帧轨迹时应另外验证帧对应关系。1.2.0 会写空数组或 `available=False`，不能用节点存在性判断成功。

| 字段 | 作用域和单位 |
| --- | --- |
| `t_s,x_mm,y_mm,x_cmd_mm,y_cmd_mm` | 采样级时刻 s、读数及命令位置 mm。轨迹位置用物理台坐标 |
| `exposure,frame_idx` | 轨迹采样级曝光标志 uint8、关联帧号 int32，可含未关联项 |
| `frame_time_s,frame_exposure_s,t_detect_s` | 帧时间、曝光和主机检测时间，单位 s；按实际写入长度核对 |
| `stage_x_mm,stage_y_mm,raw_x_mm,raw_y_mm` | 与帧关联的轨迹插值及采帧时读数，单位 mm。绝对台坐标和根相对逻辑坐标分开 |
| `L_um,end_frame,raw_dev_um` | 窗口运动量、末端帧标志及有限偏差样本；`raw_dev_um` 经有限值筛选，长度可小于 K |
| group 属性 | `available,source,t0_epoch,frame_time_src,timestamp_ref,frame_pos_source,clock_offset_s,truncated` 等。曝光时间对应起点、终点或主机检测应读来源字段，缺失时保留未知 |

## 采集端 scandata.h5（手动单帧 CMI）

依据 `app/main.py::on_manual_save`。

- **必填**为 `/data`，uint16 `[H,W]`。生成过程为 ROI 图像减 `cmi_dark`，然后裁剪到 `[0,65535]`。导入标准 scan 时补帧轴并标记 `dark_subtracted_clipped`。
- **选填**为采集根属性和关联的 TIFF。源码共用扫描属性写入函数，根 `has_dark` 读取的是扫描暗场变量，不能用它否定手动 CMI 分支已执行扣暗。手动 CMI 没有 `/x`、`/y` 的要求。

## 采集端 TIFF 与附图

| 文件 | 必填内容 | 选填及说明 |
| --- | --- | --- |
| `raw_data/scan_###.tif` | 单帧 ROI 图像 `[H,W]`，8 位容器用 uint8，其余用 uint16 | 当前由扫描 worker 输出的同帧数据保存，可能已扣暗。帧映射、曝光、坐标从同次 H5 获得 |
| `raw_data/dark.tif` | 保存时为扫描暗场 ROI | 本文件在采集暗场时才写。可随标准 scan 作为标定来源保存 |
| `raw_data/scandata.tif` / `scandata_dark.tif` | 手动 CMI 的扣暗前 ROI / 对应暗场 `[H,W]` | 暗场可能沿用当前会话内已有数据。需要重新做扣暗时保留两张图和来源 |
| `raw_data/capture_*.tif`、飞扫预览图等 | 现有图像内容 | 选填附件；预览图用于定位和显示 |

未来采集归档如已有标准 H5 包含同样数据，可只保留一份完整帧栈。沿用 TIFF 作审计或唯一扣暗前来源时保留。采集 ZIP 和历史 H5/TIFF 保持原状。

## 交换文件共用 H5 文件头

以下 torchpty 文件均须有根属性 `schema_name, schema_version, record_kind, record_id, experiment_id, created_utc, writer`。文件类型和版本按文件头分派。标准长度几何用 mm，相机像元与传播网格步长分别保存。共同数组约定为帧栈 `[K,H,W]`、单场 `[1,H,W]`、位置 `[K,2]` 按 `x,y`。

## 标准 scandata.h5（scan 1.1）

| 要求 | 字段 |
| --- | --- |
| 必填 | 共用文件头，`measurement/intensity` 与属性 `axes,quantity,unit,processing_state`，`measurement/frame_id` 为 K 个整数，写出端缺省生成 |
| 按构型必填 | 扫描重建需要 `scan/positions_nominal`，注明 `unit,columns,coordinate_frame`；单帧 CMI 可以没有位置。需匹配已知调制器或支撑时，提供 `optics/modulator`、`optics/support` 或可核对的外部场引用 |
| 选填 | `scan/positions_readout`、`measurement/exposure_s`、`measurement/timestamp_s`、`measurement/empty/*`、`calibration/dark`、`calibration/flat`、`calibration/valid_pixels`、`optics/probe`、`optics/modulator`、`optics/support`、`provenance`。导入采集文件时推荐记录来源、实际处理状态、位置和几何的解释 |

读回可兼容标准 1.0。采集端的 `/data,/x,/y` 由历史适配路径读取，轴序和状态由来源决定。飞扫轨迹、坐标变换、计划与实测间隔应分别保留在原件或明确的来源引用中。

## result.h5（run 1.1）

| 要求 | 字段 |
| --- | --- |
| 必填 | 共用文件头，`parameters/effective`。标准重建入口还保存输入标识或可定位来源、实际帧号、有效几何和本次算法的主恢复场 |
| 按构型必填 | 有 `reconstruction/positions` 时使用 float64 `[K,2]` 并声明 `unit,columns,coordinate_frame`；若有 `input/frame_ids`，数量与位置一致 |
| 选填 | `input/measurement_digest`、标定坐标等附加输入信息、`initialization/*`、其他恢复复场和 `metrics`。复场使用 `real/imag`，默认 gzip + shuffle 无损压缩，dtype 和轴序保持原样。参数、输入关联、几何和指标保留类型化节点 |

初场支持完整复场或配方。Ptychography 的 `initialization/object_recipe` 支持 `ptycho.uniform_object.v1`（全一复透射率，保存 `kind,shape,dtype`）；`initialization/probe_recipe` 支持 `ptycho.parallel_hard_probe.v1`（平行光硬孔、AS 传播，另存 `diameter_mm,dx_mm,wavelength_mm,distance_mm`）。实现只有在写出端用同设备重生成并通过精确比较后才省略探针数组。非均匀物体、实测探针、热初值、测量派生探针或验证未通过的场保留完整复场。未知配方应报错。结果字段和老式完整初场的 reader 保持兼容。

Python 可用 `torchpty.ptychography.restore_ptycho_initial_field(run.initialization, "probe", device="cpu")` 显式得到 `[1,H,W]`。普通读结果不会执行配方。跨设备或数值库版本重建探针可有舍入差异。需要和外部 MATLAB 工具直接交换完整初场或要求跨设备逐位复现时，用重建/模拟脚本的 `--save-initial-fields` 写完整初场。

以 `261120_usaf_pco/result.h5` 为实测，217,121,872 B 的结果重打包后为 65,676,388 B（减少 69.75%）。旧文件的全一物体初值约 74.9 MB，初始探针约 33.6 MB，均转换成配方。复场输出、输出位置和输入帧号逐位一致。CUDA 重生成初场逐位一致，CPU 重生成探针对原 CUDA 探针的相对 L2 差为 3.70e-7。压缩副本不改写原始结果。

## checkpoint_<step>.h5（checkpoint 1.0）

| 要求 | 字段 |
| --- | --- |
| 必填 | 共用文件头、`input/dataset_id`、`parameters/effective`、`resume_capability=warm_start`、`state/progress` 与 `state/algorithm_buffers` 分组 |
| 选填 | `geometry/effective` 和恢复需要的进度及状态内容。输入原始衍射图引用 scan 文件；算法专用 `.pt` 续训协议另行验证 |

## 光学资产与仿真真值（预留格式）

当前共用 H5 writer 尚未提供这两类文件的标准调用入口。以下字段用于未来文件设计。

| 文件 | 必填 | 选填 |
| --- | --- | --- |
| `<asset_id>.h5`（optical_asset） | 共用文件头、`asset_type` 和单个带轴序的光学场。复场填 `field/real,field/imag`，实值场填 `field/value` | 采样、波长、坐标约定、生成参数、测量来源 |
| `truth.h5`（truth） | 共用文件头、`input/dataset_id`，至少一项真值 | 物体、探针、调制器、位置、几何、支撑、生成参数及版本。真值文件与默认恢复输入隔离 |
