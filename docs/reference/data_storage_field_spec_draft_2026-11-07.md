# torch-pty 数据字段规范草稿

现行写入字段及采集程序 1.2.0 的原始文件布局见[按文件字段表](../conventions/hdf5_files.md)。该表区分已实现接口与预留格式。

初稿：2026-11-07；修订：2026-11-10。状态：字段规范草稿；H5 基础记录层已完成受限审阅，其余能力按 §9.1 分步对接，不宣称整个规范已实现。

2026-11-14 布局修订：用户要求单场及其他图像类数据统一保留前导维，单张为 `[1,H,W]`。下文相关字段据此更新。2026-11-20 C 阶段状态：H5 scan/run 的 schema 1.1 首批字段已按本规范接入 `data/fields.py`，1.0 读取在交付边界适配。F1 修复后已通过复核，SOL 已签署 C8 汇总通过，待 Codex 最终复审。NPZ/PTH、历史 MAT 入口和旧二维算子仍未全量迁移。

本文以 Python 侧的统一数据模型为中心；HDF5 用作 MATLAB / Python 唯一共同交换格式，各侧原生格式不弃用。文件格式、字段语义与算法参数类分别管理。

## 1. 已确认约定与适用范围

以下四点来自本轮用户明确要求：

1. 衍射图如无特殊说明，默认是 `max(frame - dark, 0)`，不是未扣暗场的原始计数。
2. H5 是 MATLAB / Python 唯一共同兼容的数据格式；各侧原生格式继续保留，由各侧自行处理。Python 侧三种格式应对齐同一个语义标准。
3. 可以直接传入算法参数类实例保存；新增、删除普通参数不应要求逐项同步 IO 映射。
4. 几何允许回填，尤其是不能直接物理测量、需要通过算法估计的传播距离。

按用户补充，Python 三种目标容器调整为 **H5、NPZ、PTH**，用 NPZ 单文件替代原建议的 NPY 目录包。三者对齐本规范的一份语义标准；MATLAB / Python 双方只通过 H5 交换。MAT 不属于本轮 Python 新规范的正式目标容器，MATLAB 可以继续自行使用 MAT；现有 Python MAT 路径和历史文件不因本稿自动删除或改写。

本规范不要求立刻移动、改写或删除历史数据，也不要求 MATLAB 放弃自己的原生保存方式。

## 2. 总体结构：一个标准、多个容器适配

```text
NPZ ─┐
PTH ─┼─ reader/writer ─ 标准数据与参数快照 ─ 技术包 / 算法
H5  ─┘
  ↕ 同一份交换字段契约
MATLAB HDF5 reader/writer
```

- “统一”指字段的含义、单位、轴序、默认处理状态一致，不要求三种容器的物理布局逐字相同。
- 数组在内存中仍可使用 NumPy / PyTorch；容器格式与内存类型不是同一问题。
- 共享读写、字段校验和容器适配归 `torchpty.data`，各技术包不自行解析磁盘节点。
- 继续复用 `DiffractionDataset` 的规范强度与扫描位置接口；需要的扩展组合进标准记录，不另建三套数据模型。
- 现有 `SerialExperimentData` 的空拍、support、modulator 等能力应纳入统一记录；真值仍单独管理。
- 核心计算层不因本规范直接依赖 h5py / scipy。格式依赖留在数据层及对应可选依赖中。

### 2.1 文件类型

| 文件用途 | 建议文件名（H5 示例） | record_kind | 字段清单 |
|---|---|---|---|
| 实验数据 | `scandata.h5` | `scan` | §4：衍射图、位置、标定、已知器件、可回填几何 |
| 一次重建 | `result.h5` | `run` | §7.1：输入关联、参数实例、实际几何、初值、结果、指标 |
| 中断恢复 | `checkpoint_<step>.h5` | `checkpoint` | §7.2：当前变量、算法状态、优化器、随机数和进度 |
| 可复用光学场 | `<asset_id>.h5` | `optical_asset` | §7.3：单个 probe / modulator / support 及其采样与生成信息 |
| 仿真真值 | `truth.h5` | `truth` | §7.4：真实 object / probe / modulator / 位置 / 几何 |

这里按“文件用途”列字段，`.h5` / `.npz` / `.pth` 只改变封装方式。下文逻辑字段相同，文件名可替换后缀，不要求同时保存三份。需要 MATLAB 交换时导出 H5。

所有文件共用 §3.1 的自动文件头，调用方不手填格式名、版本、创建时间等信息。下文“必需”表示记录中需要存在；“自动”表示工具生成；“可选”表示有实际内容时才保存，“按算法”表示只保存该算法实际需要的状态。不适用节点不创建空壳。

建议目录保持现有实验组织，不强制重命名历史目录：

```text
E:/python_code/data/Ptychography/<experiment_id>/
  scandata.h5
  runs/<run_id>/
    result.h5
    checkpoints/checkpoint_<step>.h5
```

`run_id` 在整个实验内唯一。仓库保存规范、读写实现和小测试样本，大型数据放数据根目录；数据根目录可配置。

### 2.2 三种容器的建议映射

| 容器 | 建议入口 | 内容映射 |
|---|---|---|
| H5 | `scandata.h5` / `result.h5` | group / dataset / attribute 表达标准记录 |
| NPZ | `scandata.npz` / `result.npz` | 多个命名数组 + 文件内的 `__metadata__` 字符串数组 |
| PTH | `scandata.pth` / `result.pth` | 单文件标准记录字典，包含 header、类型化参数树和 CPU tensor 数据 |

NPZ 把数组和元数据一起装进一个文件，不再建立 NPY 目录包或外置 JSON 清单。建议结构：

```text
scandata.npz
  __metadata__                       标量 Unicode 数组，内容为类型化 JSON 元数据
  a000001                            intensity 数组
  a000002                            frame_id 数组
  a000003                            positions 数组
  ...
```

- 数组键由工具分配；`__metadata__` 自动记录逻辑字段路径、数组键、shape、dtype，以及 header、单位、几何和参数类型树，不要求人工维护映射。
- None、元组、dtype/device、嵌套参数类等使用同一 codec 保留类型；大数组不重复写入 JSON。保留 `__metadata__` 名称，不用 object 数组包装参数实例。
- 数值及复数数组原生保存在 NPZ；统一用 `np.load(..., allow_pickle=False)` 读取。导出 H5 时将复数映射为 real / imag。
- `np.savez` 和 `np.savez_compressed` 对应相同字段标准；是否压缩只影响存储策略。
- H5 优先用于双方交换、大型数据和按批读取；NPZ 用于便于携带的单文件数组记录；PTH 用于 Python / PyTorch 原生记录。NPZ 不承担 H5 式分块切片和原地增量更新的职责。
- 三者均由通用收集器保存参数，不逐算法维护字段列表；按需导出，不自动生成三份镜像。

依据：[NumPy savez](https://numpy.org/doc/stable/reference/generated/numpy.savez.html)、[savez_compressed](https://numpy.org/doc/stable/reference/generated/numpy.savez_compressed.html)、[NumPy load](https://numpy.org/doc/stable/reference/generated/numpy.load.html)。

## 3. HDF5 通用约定

### 3.1 文件头：所有新规范文件必填

以下内容是 HDF5 根 attribute；NPZ 的 `__metadata__` 和 PTH 记录中的 header 保存对应字段。后文以 H5 路径描述逻辑节点，NPZ / PTH 按同一节点树映射，不要求它们包含真正的 HDF5 group。

| 名称 | 类型 | 含义 |
|---|---|---|
| `schema_name` | UTF-8 string | 固定 `torchpty.data` |
| `schema_version` | string | 当前 H5 scan/run 写 `1.1`，兼容读取 `1.0`；checkpoint 保持 `1.0`。历史 scan 的 v1/v2 布局另行识别 |
| `record_kind` | string | `scan` / `run` / `checkpoint` / `optical_asset` / `truth` |
| `record_id` | string | 本记录稳定唯一 ID |
| `experiment_id` | string | 所属实验 ID |
| `created_utc` | string | UTC ISO-8601 时间 |
| `writer` | string | 写入软件及版本 |

读取器明确识别字段契约版本；不通过扩展名以外的信息猜容器，更不以“第一个浮点数据集”猜强度。现有旧布局由显式旧版适配器映射，不冒充新规范。

### 3.2 类型、缺失值与轴序

- 字符串统一 UTF-8；短、固定描述用 attribute，参数值和数组用 dataset / group。
- 缺失的可选科学字段用“节点不存在”表示，不用 0 冒充未知距离或未知波长。
- 参数快照里的 `None` 是显式值，使用专门的类型节点，不能和缺失字段混淆。
- 已定义节点的轴序由本规范固定，读写函数自动处理 `axes`，调用方不必填写；自定义或特殊布局必须明确声明轴序。
- 磁盘规范以 h5py 读取的 shape / 索引为准：扫描强度 `[K,H,W]`，单场/单图 `[1,H,W]`。复场、暗场、平场、support、掩膜等图像类数据同样保留前导维；共享单场不复制成 K 份，序列/模式等轴须明确语义。位置 `[K,2]`、科学标量和真正三维体数据保持各自轴定义，不机械套用图像形状。
- MATLAB 可在内存使用 `[H,W,K]`，轴变换集中在它的 H5 适配层，不能让算法自行判断写入者。
- 新规范不通过数组大小、作者名称或旁边 TIFF 猜转置方向。
- 空间轴 `x` 为列、`y` 为行；扫描台坐标不自动等同于图像坐标，另有坐标系字段。
- 默认图像左上角像素中心为 `(0,0)`，x 向右、y 向下；左/上外边界位于 `-0.5` 像素。扫描位移零点及光学居中网格偏移另行说明，不直接等同图像原点（2026-11-14 用户确认基础约定）。
- 所有位置列顺序为 `x,y`，读取器向 `DiffractionDataset.metadata` 显式交付 `pos_unit`。
- 保留保存精度；不在通用读取阶段无条件把所有浮点数据转为 float32。计算精度由算法入口显式选择。

### 3.3 复数、掩膜与标量

- H5 交换层采用一个 group 下 `real` / `imag` 两个同 shape、同 dtype 的实数 dataset，group 类型和标准轴序由保存函数自动记录。
- complex64 对应两份 float32，complex128 对应两份 float64。
- Python 原生容器可使用原生复数张量，但必须映射到同一复数语义。
- 二值有效性掩膜用 uint8，0=无效、1=有效；软 support / 振幅权重用浮点，不能强制二值化。
- 科学标量在 H5 中用 rank-0 dataset；MATLAB 适配层负责高层接口所需的标量表示转换。

## 4. 实验数据字段

```text
scandata.h5
  /measurement/intensity
  /measurement/frame_id                          首次导入可自动生成
  /measurement/exposure_s                         可选
  /measurement/timestamp_s                        可选
  /measurement/empty/intensity                    可选
  /measurement/empty/frame_id                     可选
  /measurement/empty/exposure_s                   可选
  /scan/positions_nominal                         可选
  /scan/positions_readout                         可选
  /calibration/dark                               可选
  /calibration/flat                               可选
  /calibration/valid_pixels                       可选
  /optics/modulator/{real,imag}                    可选
  /optics/probe/{real,imag}                        可选
  /optics/support                                 可选
  /geometry/revisions/<revision_id>/...
  /geometry/active_revision
  /provenance/...
```

本文件的分组清单：

| 字段 / 分组 | 要求 | 保存什么 |
|---|---|---|
| `measurement/intensity` | 必需 | `[K,H,W]` 强度，默认 `max(frame-dark,0)` |
| `measurement/frame_id` | H5 1.1 必需 | `[K]` 整数源帧编号；首次导入无源编号时可生成，抽样后保留 |
| `measurement/exposure_s`、`timestamp_s` | 可选 | 曝光和采集时间 |
| `measurement/empty/*` | 可选 | 空拍强度、帧编号和曝光，独立于带物体帧 |
| `scan/positions_nominal` | 扫描实验需要 | 名义位置 `[K,2]`，顺序 x,y，单位明确 |
| `scan/positions_readout` | 可选 | 实际仪器读数，不能覆盖名义位置 |
| `calibration/*` | 可选 | 暗场、平场、有效像素掩膜 |
| `optics/*` | 可选 | 实验已知的 probe / modulator / support；不保存某次任意初值 |
| `geometry/revisions/*` | 有已知几何时 | 当前已知量或算法回填版本，具体字段见 §5 |
| `geometry/active_revision` | 自动维护 | 指向完整有效的几何版本；几何完全未知时可缺省 |
| `provenance` | 自动记录已有信息 | 数据来源、转换和预处理历史，不虚构未知记录 |

波长、像素尺寸和距离不要求在采集时已经全部确定。缺失量留空缺，算法估计后按 §5 回填，不用 0 作占位。

### 4.1 强度及处理状态

| 节点 / attribute | 填写方式 | 类型 / shape | 默认值 / 约定 |
|---|---|---|---|
| `/measurement/intensity` | 调用方提供 | uint16/uint32/float32/float64 `[K,H,W]` | 强度数组；单帧也保留 K=1 |
| `axes` | 自动默认 | string | `frame,y,x` |
| `quantity` | 自动默认 | string | `intensity`；幅值、复场不能放在此节点 |
| `unit` | 可选 | string | 默认 `unknown`；已知时填 `adu` / `photons` / `relative` |
| `processing_state` | 自动默认，例外才填 | string | `dark_subtracted_clipped`；原始计数须明确标为 `raw` |
| `processing_state_source` | 可选溯源 | string | 可记录 `declared` / `project_default` / `migration_verified` |
| `/measurement/frame_id` | 自动生成或沿用源编号 | int64 `[K]` | 首次导入无源编号时生成 `0…K-1`；后续抽样、排序保留原编号 |
| `/measurement/exposure_s` | 有记录时 | float64 `[K]` | 每帧曝光，单位 s；统一展开常量曝光 |
| `/measurement/timestamp_s` | 有记录时 | float64 `[K]` | 必须声明时间基准，不能混用相对时间与 Unix 时间 |

常规保存只需提供强度数组及实际需要的位置 / 参数，不要求调用方逐项填写上述描述。保存函数自动补齐固定默认值；读取时这些描述缺失也按本节默认解释，有显式值时必须校验其与本节点契约一致。

默认强度含义是 `max(frame - dark, 0)`。读取器不再扣暗场或再次截断；保存暗场仅用于溯源，不构成再次处理的指令。默认标签只描述已有数组，不代表保存函数执行了扣暗场。

新旧文件均以明确的特殊说明为准；没有特殊说明时采用项目默认。`processing_state_source` 不作为读写前提，读取不自动改写源文件。

`frame_id` 表示源帧身份，不是当前数组下标。首次导入无源编号时可以生成；后续抽样、拼接、排序需同步保留已有身份，不能丢失后重新从零编号。不同来源拼接还需保留来源关联。

仿真或归一化数据应说明 `origin=simulation`、强度单位和噪声模型；默认约定不能被写成“确实存在一张实测暗场并已执行扣除”的虚构处理历史。无暗场时可声明零暗场模型，或给出特殊处理状态。

负值、背景扣除、binning、裁剪、旋转、平移、强度缩放等额外操作必须有处理记录。强度标准化不属于容器读取的隐式动作。

有损截断后的数据不宣称可恢复原始计数；即使保留暗场，也不能重建被截断的负残差。已有 uint16 不强制改为浮点；用浮点计算过的背景校正结果也不强制量化回整数。

空拍与带物体帧分开保存；空拍具有独立帧身份、曝光和处理属性，不混入带物体帧数 K。

### 4.2 位置、标定与光学场

| 节点 | 类型 / shape | 约定 |
|---|---|---|
| `positions_nominal` | float64 `[K,2]` | 名义 / 指令位置；列 x,y |
| `positions_readout` | float64 `[K,2]` | 仪器读数，不覆盖名义位置 |
| `dark` | 整数或浮点 `[1,H,W]` / `[D,H,W]` | 说明单张、平均值或暗场帧栈；D 是暗场帧轴 |
| `flat` | 浮点 `[1,H,W]` | 必须说明是原始平场还是校正系数 |
| `valid_pixels` | uint8 `[1,H,W]` / `[K,H,W]` | 明确共享掩膜或逐帧掩膜 |
| `optics` 中复场 | 实部 / 虚部 `[1,H,W]` 或带明确轴的序列 | 实验已知器件、测得的场或已标定输入，不放某次任意初值 |

位置必带 `unit=mm` 或 `pixels`、`columns=x,y`、`coordinate_frame` 和坐标方向说明。不知道物理比例时保留 pixels，不猜换算系数。扫描位置与图像坐标的换轴、反号、原点变换，记录为明确的变换关系。

实验数据可保留已标定 probe / modulator，运行实际选用的初值另存 `/initialization`。禁止仅按历史文件名判断物理意义：现有某些 `modulator` 实际是 object 诊断切片，迁移时应保留真实角色。

## 5. 几何回填：允许更新，保留版本和证据

### 5.1 几何字段及版本

`/geometry/revisions/<revision_id>` 是一份完整的已知几何记录；不存在的未知量不填 0。每份版本带 `complete=1` 后才允许被 `/geometry/active_revision` 引用。

| 相对节点 | 类型 / shape | 含义 |
|---|---|---|
| `wavelength` | float64 scalar | 波长，unit=mm |
| `detector_pixel_size` | float64 `[2]` | 探测器像素尺寸，unit=mm，components=dy,dx |
| `object_pixel_size` | float64 `[2]`，可选 | 物面采样，unit=mm，components=dy,dx；不能与探测器像素混淆 |
| `propagation/plane_names` | string `[S+1]` | 按前向链顺序排列的平面名称 |
| `propagation/types` | string `[S]` | 已支持传播类型的正式名称；具体名称沿用传播器公开契约 |
| `propagation/distances` | float64 `[S]` | 相邻平面距离，unit=mm，方向和正负号约定必填 |
| `magnification` | float64，可选 | 仅在该模型有明确放大率语义时保存 |
| `coordinate_convention` | 结构 / 字符串 | 明确图像轴、扫描台轴、传播方向和原点约定 |

具体技术还可有扩展字段，但不能用匿名 `z1/z2` 取代平面身份。负传播距离可以合法，按传播模型校验，不使用“所有距离必须正数”的通用规则。

每个已知几何量记录来源类型：`instrument` / `user_supplied` / `algorithm_estimate` / `derived` / `legacy_import`。混合来源允许存在，例如波长来自仪器、距离来自算法。

版本级元数据至少包含：`parent_revision`、`created_utc`、`source_run_id`（若来自算法）、`method`、`update_reason`、`validation_status`、`complete`。有估计区间或不确定度时保存，未估计时不得填写虚构精度。

### 5.2 回填流程

1. 启动重建时读取 active 几何版本，冻结其 ID 和实际数值到本次运行记录。
2. 明确的运行参数可覆盖起始几何；记录覆盖差异，解析完成后冻结 `params_effective`。
3. 算法产生几何估计时，在本次结果中保存估计值、方法、评价依据和适用模型。
4. 回填时追加一个新几何版本，不删除或原地覆盖旧版本；本次运行的距离应与对应平面逐项关联。
5. active 指针可按实验预先指定的策略切换为新版本；新运行默认读取它，旧运行始终引用冻结版本。

回填策略显式记录：`append_only`（只保存候选）、`activate_if_valid`（通过预设校验后生效）、`activate_explicit`（调用方明确指定生效）。用户已允许几何回填；不把“每次必须再征求人工许可”写成通用前提。草稿不预先裁决默认激活策略。

“算法跑完”不自动等价于“几何估计可信”。校验可以包含拟合指标、边界命中、独立数据或其他适用证据，其规则由具体估计任务声明。不得仅因文件较新就无条件取代当前几何。

多次运行同时回填时，只允许单写者；active 更新前核对 parent 是否仍匹配，发现冲突保留候选并显式报告，不静默覆盖另一个结果。只读数据文件不能回填时，将候选留在结果中并报告未生效，不能把整个重建伪报失败或伪报回填成功。

### 5.3 参数快照与公共几何的关系

- `/parameters/effective` 是某次运行实际使用的参数实例快照，运行内不可因后续回填而改变。
- `/geometry` 是实验可供后续运行使用的公共几何，有明确版本。
- 几何只是参数类中的稳定语义子集，不能用它代替完整参数快照。
- 参数类自动保存不需要逐字段 IO 映射；将参数投影到公共几何时仍需要少量明确语义映射或字段元数据，例如平面、单位、几何角色。新学习率字段无需映射，新几何含义才需要补充契约。
- 对同一量，`params_effective` 与本次几何快照应一致；算法在线优化后的值保存在 `final`，不能倒改起始 `effective`。

## 6. 算法参数类的自动保存和恢复

### 6.1 使用目标

以下是目标接口示意，不是当前已实现 API：

```python
save_run(path, params=params, dataset=dataset, result=result)
record = load_run(path)
params = record.restore_params(device="cpu")
```

调用方直接传 dataclass 实例；不要求每次手写 `{"lr": params.lr, ...}`。普通受支持类型的字段增减由通用 codec 自动处理。文件保存的是类身份及实例数据；不保存类源码、方法、闭包或 GPU 运行环境。

### 6.2 参数快照结构

```text
/parameters/
  requested/                      可选；调用方最初传入的实例快照
  effective/                      必需；解析和初始化准备完成、正式迭代前的实际实例
    @node_type = dataclass
    @class_id = torchpty.<module>.<ClassName>
    @codec_version = 1
    @code_revision = <commit>
    @working_tree_dirty = 0/1
    fields/<field_name>/...
    derived/<field_name>/...
    extras/<attribute_name>/...
  final/                          可选；迭代结束后实际参数状态
```

同一结构适用于独立参数记录。`class_id` 是身份信息，不是允许任意 import 的执行指令。

### 6.3 自动收集规则

1. 用 `dataclasses.fields(instance)` 获取最终生效的继承字段；同名覆盖按子类定义处理。
2. 保存实际实例值，不只保存偏离默认值的部分，避免以后默认值改变导致旧实验含义漂移。
3. `init=True` 字段放 `fields`；`init=False` 字段放 `derived`，后者不传给构造函数。
4. `ClassVar` 不作为实例字段；property 不自动求值，不执行 `dx` 或可能有副作用的计算。
5. 嵌套 dataclass 递归处理；列表、元组、字典及 None 保留类型，不全部摊平成字符串。
6. dataclass 之外实际挂载的实例属性列入 extras 清单。支持的值可保存；不支持的非忽略值必须报告字段路径并拒绝不完整快照，不得静默漏字段。恢复 extras 采用明确策略，不自动把任意键 setattr 到实例。
7. 可定义字段级 `persist=False` 排除缓存等运行资源；排除原因进入清单。普通参数默认保存，不需要逐项开启。

### 6.4 通用 codec 类型

| Python 值 | H5 表示 | Python 恢复 |
|---|---|---|
| bool / int / float / str | 带 `node_type` 的标量 dataset | 对应基本类型；整数溢出显式报错 |
| None | `node_type=none` 的空 group | None |
| list / tuple | 带类型、长度及有序索引子节点的 group | 保留 list / tuple 区别 |
| dict | 带编码键的条目 group | 保留键；首版仅承诺 string 键，其他键显式报错 |
| Path | string + `node_type=path` | Path；不自动创建或访问路径 |
| torch.device | string + `node_type=torch_device` | 设备声明；可显式映射到当前设备 |
| torch.dtype | `float32` / `complex64` 等正式名称和类型标记 | 已支持的 torch.dtype |
| NumPy ndarray | 数值 dataset，保留 shape / dtype | ndarray；复数走 real / imag |
| torch.Tensor / Parameter | CPU 数值及类型、原设备、requires_grad 等描述 | 默认作为数据在 CPU 恢复；迁移和训练身份由明确恢复模式处理 |
| Enum | 已知枚举身份 + 值 | 由受支持枚举映射恢复 |
| 嵌套 dataclass | 类身份 + 递归字段 | 由已知类型恢复 |

H5 和 NPZ 的参数记录不依赖 pickle，使用通用 codec 自动保存字段。原生 PTH 可以保留其原生能力，但跨容器导出同样经过该 codec，不能仅 pickle 一个实例就宣称已实现标准对齐。

### 6.5 恢复与字段演进

- “读到快照”与“构造当前版本参数类”是两个步骤。即使当前没有对应类，仍应能够检查字段和数值。
- 类只能由本地已知类型映射 / 调用方显式提供的类型恢复，不按文件字符串执行任意代码。
- 同一类兼容版本下，自动把字段传给构造函数；新增受支持字段不修改 IO。
- 删除、改名字段或新增必填字段时，旧实例不可能自动无歧义适配。严格恢复应报告差异；允许模式可采用当前默认值或明确迁移规则，但必须列出补填、忽略和迁移项目。
- 改类型或单位属于参数契约变化，必须迁移，不能只靠名字一致就强制转换。
- 构造会执行 `__post_init__`。当前部分参数类会设置全局 RNG，并生成算法序列；恢复实现应保护调用方 RNG，重建后比较派生字段，不用 `__new__` 绕过必要校验。
- 结果读取不默认申请 GPU，不默认执行优化器 / 参数类构造。显式恢复到 CPU 的映射记录到恢复报告，不篡改源快照中原设备信息。
- `derived` 是核查依据；派生结果因代码版本变化而不一致时必须报告，不能无条件覆盖构造结果。

MATLAB 从 H5 读取这份参数记录后得到 struct / 基本数组，不要求创建 Python 类。它自己的参数类也可导出字段树，但不能标为 Python class_id。双方不认识的附加字段可以原样保留，不影响读取已知测量和几何。

## 7. 按文件用途列出的其他字段

### 7.1 `result.*`：一次重建结果

```text
result.h5
  /input/dataset_id
  /input/measurement_digest
  /input/source_uri
  /input/frame_ids
  /input/geometry_revision
  /geometry/effective/...                         起始实际几何
  /geometry/estimated/...                         本次估计值，可选
  /geometry/writeback/...                         候选版本、生效状态或失败原因
  /parameters/{requested,effective,final}/...
  /preprocessing/steps/...
  /initialization/object/{real,imag}
  /initialization/probe/{real,imag}
  /initialization/modulator/{real,imag}            可选
  /initialization/support                         可选
  /reconstruction/object/{real,imag}
  /reconstruction/probe/{real,imag}
  /reconstruction/modulator/{real,imag}            可选
  /reconstruction/positions                       可选
  /history/iteration
  /history/metrics/<metric_name>
  /postprocessing/refocus/...
  /provenance/...
```

| 字段 / 分组 | 要求 | 保存什么 |
|---|---|---|
| `input/dataset_id`、`measurement_digest` | 必需 / 自动 | 输入记录身份及测量内容摘要 |
| `input/source_uri` | 自动记录 | 输入文件相对路径或定位信息；不只依赖绝对路径 |
| `input/frame_ids` | 自动记录 | 本次实际使用的源帧编号及顺序 |
| `input/geometry_revision` | 使用公共几何时 | 本次起始几何版本 ID |
| `geometry/effective` | 必需 | 本次实际采用的起始几何快照 |
| `geometry/estimated` | 可选 | 本次算法估计的几何量及依据 |
| `geometry/writeback` | 发生回填时 | 目标文件、版本、是否生效及失败原因 |
| `parameters/effective` | 必需，自动收集 | 算法参数类实例的完整字段树，见 §6 |
| `parameters/requested`、`final` | 可选 | 原始请求与迭代结束状态，有记录需要时保存 |
| `preprocessing/steps` | 自动记录实际步骤 | 裁剪、平移、缩放等有序操作；无额外步骤时为空列表 |
| `initialization/*` | 按算法 | 实际使用的 object / probe / modulator / support 初值或可验证的生成记录 |
| `reconstruction/*` | 至少有一个实际输出 | object / probe / modulator 复场或位置；不要求每种算法都有全部变量 |
| `history/iteration`、`history/metrics/*` | 可选 | 实际记录的迭代步与有效指标曲线 |
| `postprocessing/refocus` | 可选 | 重聚焦距离、传播器及重聚焦后的场 |
| `provenance` | 自动记录 | run_id、算法身份、代码版本和可得的运行环境信息 |

`effective` 在本文件中是运行快照，后续修改参数类默认值或回填几何，不会改动它。H5 内的复场按 real / imag 保存；NPZ / PTH 可以保存原生复数数组 / 张量。

- 仿真物体真值不放入默认恢复输入；单独 truth 文件及清单不在公共几何中泄露可重建真值的信息。
- 支持静态物体和时序物体；后者用 `[T,H,W]` 并标注 axes，T 不默认等于扫描帧数 K。
- 每条预处理操作保留顺序、参数、输入输出单位及坐标变换；不能只存一组丢失执行顺序的开关。
- `/initialization` 保存实际用到的初值；可对完全确定且已验证可重建的初值保存生成记录与数值摘要。对版本敏感、外部输入或随机初值优先保存实际数组。
- 每个指标注明定义、采样步和是否有效，历史占位负值不能冒充有效损失。
- `/postprocessing/refocus` 记录传播距离、传播器和对应结果；不覆盖正式重建场。
- 原始扫描位置保留在 scan；优化后位置位于运行结果，注明单位与坐标系。

### 7.2 `checkpoint_<step>.*`：中断恢复

检查点不是必须附带所有结果曲线的 `result` 副本，只保存继续运行需要的记录。输入衍射图可引用 `scandata`，不必在每个检查点重复保存。

| 字段 / 分组 | 要求 | 保存什么 |
|---|---|---|
| `input/*` | 必需 | 输入 ID、内容摘要、位置及实际帧顺序；复用 §7.1 定义 |
| `parameters/effective` | 必需，自动收集 | 当前阶段使用的参数实例快照 |
| `geometry/effective` | 必需 | 本次实际几何快照，不能续跑时改用最新回填值 |
| `state/variables/*` | 必需 | 当前 object / probe / modulator / 位置等实际变量，按名称保存 |
| `state/progress` | 必需，自动记录 | 完成的迭代 / epoch、下一批次游标及算法阶段，定义清楚是否已完成当前步 |
| `state/algorithm_buffers/*` | 按算法 | DM/HIO 历史波场、动量、累计量或缓存等影响下一步的状态 |
| `state/optimizer/*` | 使用优化器时 | 参数组、步数、动量等优化器状态 |
| `state/scheduler/*` | 使用调度器时 | 学习率调度、批大小增长等有状态控制器 |
| `state/rng/*` | 精确续跑需要时 | 实际使用的 Python / NumPy / torch CPU / CUDA 及局部 generator 状态 |
| `state/sampling` | 按算法 | 抽样器、打乱顺序和其他影响帧访问的状态 |
| `resume_capability` | 自动标记 | `warm_start` / `exact_resume`，不超出该算法实际支持能力 |
| `provenance` | 自动记录 | 源 run_id、代码及恢复所需环境信息 |

用命名变量关联优化器状态，不把临时内存 ID 当持久标识。结果文件还可以声明 `result_only`；只有覆盖必要状态并通过续跑验证的检查点，才声明 `exact_resume`。记录需要的状态类型取决于算法，不要求无优化器的算法保存空优化器。

参数快照本身不等于检查点，单个 seed 也不等于全部 RNG 状态。优化器等新种类状态可以有各自的状态适配器，这与普通算法参数字段自动序列化是不同职责。

### 7.3 `<asset_id>.*`：一个可复用光学场

一个文件表达一个光学场，按 `asset_type` 区分 probe / modulator / support。只有需要独立复用时才单独存文件；已经随实验或运行保存的场不要求再复制一份。

| 字段 / 分组 | 要求 | 保存什么 |
|---|---|---|
| `asset_type` | 必需 | `probe` / `modulator` / `support` |
| `field/real`、`field/imag` | 复场必需 | probe 复振幅或 modulator 复透射函数，单场 `[1,H,W]` |
| `field/value` | 实值场必需 | support、振幅权重或其他明确角色的实值场；不与 real / imag 重复保存 |
| `field` 的说明 | 自动默认 / 特殊情况填写 | shape、dtype、轴序；物理角色由 asset_type 和 quantity 明确 |
| `sampling/pixel_size` | 已知时保存 | float64 `[dy,dx]`，单位 mm；未知则缺省 |
| `sampling/wavelength` | 已知且有关时 | 波长，单位 mm |
| `sampling/coordinate_convention` | 自动采用标准或显式提供 | 原点、轴方向和单位；自定义坐标必须注明 |
| `parameters/effective` | 生成场时 | 自动保存生成参数类或类型化参数字典，不手写逐字段 IO |
| `provenance` | 自动记录已有信息 | `generated` / `measured` / `imported`，以及生成函数、源记录和可得的处理信息 |

probe 归一化、modulator 透射率、support 的二值 / 软权重语义按实际记录，读取不自动改变幅值。复数表示与实数表示二选一。多模态 / 时序场允许有额外轴，但必须明确含义，不能从 shape 猜模式轴还是时间轴。

### 7.4 `truth.*`：仿真真值

只用于仿真生成和评估，恢复默认不加载。它不是实验数据中“已知器件”的同义词。

| 字段 / 分组 | 要求 | 保存什么 |
|---|---|---|
| `input/dataset_id` | 必需 | 对应仿真测量记录的 ID |
| `truth/object` | 按仿真任务，至少一个真值字段 | 真实物体复场，静态 `[1,H,W]` 或时序 `[T,H,W]` |
| `truth/probe` | 同上 | 真实照明复场 |
| `truth/modulator` | 同上 | 真实调制器复透射函数 |
| `truth/positions` | 存在位置真值时 | 真实位置 `[K,2]`；单位、坐标系和 frame_id 对应关系明确 |
| `truth/geometry` | 存在几何真值时 | 真实波长、像素尺寸、平面及距离；沿用 §5 的量定义 |
| `truth/support` | 可选 | 真值支撑域或评估区域，声明二值 / 权重语义 |
| `parameters/effective` | 有生成参数实例时 | 自动保存仿真参数类；不复制到公共恢复输入中泄露真值 |
| `provenance` | 自动记录 | 生成器、版本、随机性和其他可得生成信息 |

复场在 H5 中使用 `.../real`、`.../imag`；NPZ / PTH 映射为相同逻辑字段的原生复数值。truth 可以引用公共测量 ID，公共输入中不得反向包含可重建真值的参数或默认加载真值的路径。真值身份与统计清单仍按已有 truth 管理约定保存。

## 8. 完整性、可变元数据和写入规则

- 测量数组默认不被重建修改；几何版本追加属于允许的元数据回填。
- 测量身份摘要覆盖强度、帧身份和必要轴 / 处理语义，不把可更新的 active 几何指针纳入不可变身份。整文件 SHA256 可以记录，但几何回填后会变化，不能误判成测量数组被改动。
- 新结果 / 检查点通过临时文件完成写入、校验和关闭后再替换目标文件；禁止未写完即标记完成。
- 现有 scan 文件的几何更新采用单写者、追加完整 revision 后切换指针。HDF5 多节点更新不宣称具备数据库事务；异常时校验指针有效性，保留上一有效版本及更新日志。
- 标准读取器忽略未完成的新 revision；active 指向未完成或不存在版本时显式报告，并按记录的上一有效指针恢复，不能猜取最新 group。
- 设备记录与磁盘数据分离，所有持久化数值不依赖 GPU 对象序列化。
- H5 大数组支持按帧 / 批次读取，压缩优先标准 gzip/deflate，chunk 按访问模式测试；不把整个实验无条件搬到 GPU。
- NPZ / PTH 的几何回填采用完整记录写入临时文件、校验关闭后再替换；不追加重复 ZIP 成员模拟 NPZ 原地修改。三者都需校验 parent 版本和避免多写者冲突。
- 每个实验明确当前主记录的位置及其几何版本；同一记录导出成另一格式后，不自动回填所有副本。回填目标和导出时的版本关系均进入运行记录。

## 9. 容器适配与历史文件迁移

1. 先走通 H5，再完成 Ptychography / CMI 的模拟、恢复与 data 模块对接及测试；完成后再处理 NPZ / PTH 适配器。三种容器仍共用本规范的字段语义。
2. 旧 H5 `/data,/x,/y`、`/data/raw_dps,/meta/pos/*` 等布局通过明确旧版 reader 映射；不要求马上重写已有文件。
3. 非 H5 原生容器可继续由各侧使用；双方交换只走符合本契约的 H5。
4. Python 新写三种容器均显式保存相同默认处理语义、单位和参数类型信息；不要求它们都转成 H5 才能运行 Python。
5. 迁移保留来源路径、旧变量名、旧轴序和转换记录。单位 / 朝向没有证据时，显式标为未解析，由数据准备阶段解决，不在算法中猜。
6. 对新 H5 契约，两端适配器按同一方向约定读写；历史作者差异只留在旧版适配器。
7. 不修改冻结参考资产，不自动删除 MAT / PTH / NPY 等历史文件；格式支持收敛不等于资产清理授权。
8. 当前 Python MAT reader/writer 可作为历史接口保留，是否退役另行安排；不要求为其补齐本轮新标准的全部写出能力。MATLAB 自行处理其原生格式，交换适配只规定 H5。

### 9.1 当前实施顺序（用户 2026-11-10 明确调整）

NPZ / PTH 的新标准适配暂缓；保留现有原生能力，不因暂缓删除接口。当前先完成下列 H5 主链路，再进入容器扩展。

| 顺序 | 工作 | 交付与验收 |
|---|---|---|
| 1. H5 最小闭环 | 复用已审阅的基础记录层，补齐结果记录及当前模拟 / 恢复实际需要的 H5 字段 | 强度、位置、参数实例、实际几何与重建输出可以保存、读取；初值、已知器件、空拍按当前常用路径需要补齐 |
| 2. Ptychography | 完善现有模拟代码及恢复入口，统一经 data 模块交付与落盘 | 跑通“模拟 → H5 → data 读取 → 初始化 / 恢复 → result.h5 → 回读”；核对帧序、位置、单位、复场和参数快照 |
| 3. CMI | 完善现有常用 CMI 模拟和恢复流程，接入相同的数据层 | 跑通同一闭环；覆盖该路径实际使用的调制器、support、传播几何，有空拍时同时验证空拍；不为了形式对齐复制一套 IO |
| 4. data 联合验收 | 根据两条实际链路补齐 data 测试，修复接线中发现的问题 | 常用字段 H5 往返正确；同一输入“直接使用内存数据”与“H5 回读后使用”数值一致或满足预先说明的计算容差；结果可回读检查 |
| 5. NPZ / PTH | 前四项完成后，再接入新标准容器适配 | 复用已通过 H5 链路验证的字段模型和参数 codec，以相同样本验证跨容器一致性 |

阶段 1–4 的实施边界：

- 先组合、修正现有 simulation / initialization / reconstruction 和 data 接口，不重新设计算法体系。
- 技术包负责物理模拟、初始化和恢复；data 负责读写、字段校验及规范数据交付。统一常用入口，减少技术流程中散落的直接文件 IO。
- 算法参数类自动快照继续复用现有 codec；当前实际几何快照先采用简单结构，不等待复杂几何对象或公共回填激活策略裁决。
- 仿真真值按已有 truth 管理约定单独保存，仅供评估；不默认进入恢复输入。只有实际生成 / 评估需要时才实现相应 H5 真值保存，不先建设完整器件库。
- data 测试随每一步对接补充，不等到阶段 4 才开始；阶段 4 是两条链路的汇总验收。
- 验证优先采用小规模、固定输入 / 初值的模拟和少量恢复迭代，比较 IO 前后的行为；不以长时间收敛实验代替数据接口验证，不展开全部算法和罕见参数组合。
- 周期检查点接线、exact_resume 验证、复杂几何版本管理、全量历史迁移均不作为这轮 H5 模拟 / 恢复闭环的前置任务。
- 现有 H5 基础层的受限审阅结论，不代替上述整链路验收；每一步记录实际修改、测试结果与尚未覆盖的范围。

## 10. 实施验收

当前阶段先执行 H5 与两条常用技术链路相关的验收；表中“三容器一致”和“NPZ 完整性”延期到 §9.1 阶段 5，不作为阶段 1–4 的门槛。

| 项目 | 最低验收 |
|---|---|
| 默认衍射语义 | 不手填描述也可正常保存读取；固定字段自动补齐，缺失时按默认解释；不再次扣暗，溯源字段可省略 |
| 帧身份 | 首次导入可自动编号；抽样和排序后仍对应原帧，不能重新编号掩盖来源 |
| 明确例外 | raw、仿真、幅值输入等被正确标记或拒绝，不能默默套用默认 |
| 轴序 | 非方形非对称数组，K=1 和 K>1，MATLAB ↔ Python 双向逐元素验证 |
| 类型 | 整数计数、float32/64、复数 real/imag、bool、None、list/tuple、dtype/device 均往返正确 |
| 三容器一致 | 同一标准记录经 H5 / NPZ / PTH 读回后，值、单位、轴序、参数类型和状态相同；不只比较 shape |
| NPZ 完整性 | 内置元数据与数组引用一致；复数、None、元组和参数类字段可往返，使用 allow_pickle=False 读取；缺项或 shape/dtype 不符时显式报错 |
| 参数自动化 | 继承覆盖、嵌套类、可选值、init=False、额外属性；新增普通字段不修改 IO 即可保存恢复 |
| 参数演进 | 缺失必填、已删除、改名、改类型字段均有可解释的恢复报告 |
| 副作用 | 默认读取不改全局 RNG、不申请 GPU；显式恢复参数对象后调用方 RNG 不被意外重置 |
| 几何回填 | 新 revision、parent 冲突、active 切换、失败回填、旧运行几何不漂移 |
| 输入身份 | 几何回填后 measurement_digest 不变，测量数组不变；版本关联仍可验证 |
| 续跑能力 | 只存参数或场的文件不冒充 exact_resume；声明精确续跑的算法须独立验证 |

## 11. 本草稿的未定事项

1. 几何回填默认激活策略及各估计任务的有效性门槛。
2. 本文新 H5 节点命名是否接受；现有布局采用旧版适配还是选定批次迁移，不在本稿中代作决定。
3. 参数类身份重命名的迁移表、算法检查点状态适配属于实施细节；本稿只规定需要报告和验证的行为。

## 12. 本次编写依据与边界

- 用户明确的四条约定优先于此前建议；2026-11-09 根据用户补充，以 H5 / NPZ / PTH 替代原先的 H5 / NPY / PTH 方案，并简化为单文件封装。
- 参考当前 `src/torchpty/data/dataset.py`、HDF5 / MAT / PTH readers/writers、`SerialExperimentData` 和当前参数 dataclass 定义。
- 参考 `E:/python_code/data/Ptychography_code/README.md`、共享 MATLAB H5 读取 / 回写代码以及 `Ptychography/_migration/README.md`。
- 当前参数类已有 `__post_init__` 设置 RNG、产生派生序列的实际行为，因此恢复过程不能简单等同于不带副作用的字典解包。
- 2026-11-10 的源码审阅已确认 H5 基础记录层及参数 codec 的受限修复，数据测试 45 passed、能力索引检查通过；不代表已完成模拟 / 恢复接线或本规范全部功能。
- 本次按用户调整只更新本文的实施顺序，未修改模拟、恢复或 IO 源码，未转换数据；未新增 MATLAB 端新契约验证结论。
