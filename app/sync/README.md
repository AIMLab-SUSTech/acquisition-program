# XPS-D 外部锁存适配层（app/sync）

本目录是离线开发产物：`xps_latch.py` 为适配层，`mock_xps.py` 为离线 Mock。
不连接控制器、不操作相机/运动/回零/GPIO，不修改 `main.py`、`UI.py`、
`motion_controller.py` 或相机实现。真实接线、固件配置、轴上启用、回零和
运动均留到另行批准的现场阶段。

## 文件

| 文件 | 用途 |
|---|---|
| `app/sync/xps_latch.py` | `XpsExternalLatch`、只读 `inspect()`、配置/启动/计数/批读/停止/清理、坐标标定、`XpsDriverTransport` |
| `app/sync/mock_xps.py` | `MockXpsTransport`：可注入错误、坏行、触发和外部事件的离线传输 |
| `tests/test_sync_xps.py` | 22 个离线 unittest |
| `app/sync/README.md` | 本说明、API 核对依据、测试结果与现场未验证项 |

## 最小调用示例（离线）

```python
from sync.mock_xps import MockXpsTransport
from sync.xps_latch import XpsExternalLatch

mock = MockXpsTransport(positioners=("Group2.X", "Group2.Y"))
latch = XpsExternalLatch(mock, ("Group2.X", "Group2.Y"))
cap = latch.inspect()                 # 只读
latch.configure(3)                    # Set + Get 回读；Divisor 固定 1
latch.start()                         # Immediate + ExternalGatheringRun(3,1,0,0)
mock.inject_triggers([("1.25", "-2.5"), ("1.75", "-2.0"), ("2.25", "-1.5")])
rows = latch.read_rows(0, 3)          # 两轴原始 ExternalLatchPosition
latch.stop_and_save()                 # 停机并保存；必须等运动全部结束
report = latch.cleanup()              # 只删本实例事件、释放进程内租约
```

真实连接只复用调用方已有连接，适配层自己不连接/登录：

```python
from sync.xps_latch import XpsDriverTransport, XpsExternalLatch

transport = XpsDriverTransport(motion.xps._xps, motion.xps._sid)
latch = XpsExternalLatch(transport, ("<当前Group>.<当前Positioner>", "<当前Group>.<当前Positioner>"))
# 以下仍需现场批准后再执行；本仓库没有自动运行入口：
# cap = latch.inspect(); latch.configure(N); latch.start(); ...
```

`positioners` 必须是当前界面/映射解析出的两个完整 positioner 名，禁止硬编码
Group2 / Group6 / GroupTraj 等旧名称。需要两轴都有编码器；`GatheringExternalListGet`
可先检查 `.ExternalLatchPosition` 是否可用。

## 适配层契约

- `inspect()` 只调用只读接口：`FirmwareVersionGet`、`GatheringExternalListGet`、
  `GatheringExternalConfigurationGet`、`GatheringExternalCurrentNumberGet`、
  `EventExtendedAllGet/Get`、`EventExtendedConfigurationTriggerGet/ActionGet`、
  `PositionerHardInterpolatorFactorGet`。返回 `XpsLatchCapabilities`：类型是否
  支持、当前配置、当前计数、活动事件、阻塞原因 `blockers`、警告和错误。
- `configure(nb_points, divisor=1, allow_overwrite_existing_data=False)`：
  - 固定两列 `.ExternalLatchPosition`，`Divisor` 必须恰为 1，否则 `ValueError`；
  - 容量按两列 **499,999** 点保守上限，超过抛 `XpsLatchCapacityError`；
  - 已有不同配置、活动 `ExternalGatheringRun`/`GatheringStop` 事件、调度器
    不可读或已有未确认数据时抛 `XpsLatchConflict`，**不会覆盖**；
  - Set 后必须 `GatheringExternalConfigurationGet` 回读严格等于目标两列。
- `start()`：启动前再次只读检查；只接受一次性 `Immediate` 触发；设
  `ExternalGatheringRun(N,1,0,0)` 并回读 Trigger/Action 名称和关键参数；
  `EventExtendedStart` 返回的 `(error, event_id)` 中 event_id 必须为 0..49。
- `get_count()` / `wait_for_count(target, timeout_s)`：读取 current/maximum；
  超时抛 `XpsLatchTimeout`，保留当前数据，不截断、不补齐。轮询只用于等待，
  不用于替代硬件锁存或给锁存打时间戳。
- `read_rows(start, count)` / `read_all()`：逐行调用
  `GatheringExternalDataGet(index)`；索引 0 起算、分号分隔。行解析或传输失败
  进入 `issues` 并保留可得的原始行文本，失败行不进入 `rows`；连续传输失败
  会中止并标记未读区间。请求超过 current 默认报错，`allow_partial=True` 只
  返回已有行并标 `shortfall`。**不会用 NaN、0 或邻近值补齐**。
- `stop_and_save()`：只对已 start 的本实例调用
  `GatheringExternalStopAndSave`；重复调用幂等。若因 0 数据返回 -30，会报错而
  不是改用全局停机命令。
- `remove_event()` / `cleanup()`：只删除本实例 `event_id`，绝不使用
  `EventExtendedRemove(-1)`；`-83`（已在 Immediate 后自动结束）视为正常。
  cleanup 返回 `XpsLatchCleanupReport`；有残留风险时不释放进程内租约、
  `report.ok=False`。
- 适配层**不调用** `GatheringStop`、`GatheringStopAndSave`、`GatheringReset`、
  内部 `GatheringRun*`、任何运动/回零/GPIO 命令。Mock 也不提供这些方法。
- 进程内租约仅能阻止同一进程里另一个 `XpsExternalLatch` 抢占；跨进程或外部
  程序占用无法完全检测（见未验证项）。

## API 核对依据

已离线阅读并提取正文的版本：

- **XPS-D Features Manual**，正文标识 EDH0407En1052（08/22），§8.4 印刷页
  94–95、§7.2 动作表及 `ExternalGatheringRun` 说明。镜像：
  [XPS-D Features Manual](https://www.newport.com.cn/medias/sys_master/npresources/h0f/h6d/9954434908190/EDH0407En1041_XPS-D%20Features%20Manual/EDH0407En1041-XPS-D-Features-Manual.pdf)
- **XPS Unified Programmer's Manual**，EDH0373En1045（04/25）。镜像：
  [XPS Unified Programmer's Manual](https://www.newport.com.cn/medias/sys_master/npresources/he9/h2a/9982620041246/XPS%20Unified%20-%20Programmer's%20Manual/XPS-Unified-Programmer-s-Manual.pdf)
- 本机环境 `newportxps==2026.1.1` 的
  `XPS_C8_drivers.py`（已确认 `EventExtended*`、`GatheringExternal*` 方法存
  在；未连接控制器）。离线 C# GAC 符号清单（主附件 `offline_symbols.txt`）
  也包含同一组函数名，但这只证明组件符号存在，不等于现场固件支持。

| 接口 | 手册/包装器核对结果 | 适配层处理 |
|---|---|---|
| `GatheringExternalConfigurationSet/Get` | Programmer §7.2.1.53/52：Set 最多 25 种数据类型、最多 1,000,000 点；Set 在采集中返回 -43，未知类型 -29；Get 未配置返回 -32、类型列表分号分隔。Features §8.4 列出 `PositionerName.ExternalLatchPosition`。`newportxps` 包装器把类型列表拼成逗号分隔命令。 | 两轴类型；Set 后 Get 严格回读；-29/-43 转为明确错误/冲突。 |
| `ExternalGatheringRun` | Features §7.2：Action Parameter #1 = NbPoints，#2 = Divisor；"NbPoints multiplied by the number of gathered data types must be smaller than 1,000,000"；Divisor ≥1；必须由 punctual event 启动，不能用于有持续时间的事件。 | 动作参数固定 `(N, 1, 0, 0)`；只允许 Immediate；两列 N 上限按严格小于取 499,999。 |
| `EventExtendedConfigurationTriggerSet/ActionSet`、`Start/Remove/Get/AllGet` | Programmer §7.2.1.23–.31；Start 返回 event id 0..49，-82 表示调度器满；`Immediate` 触发后事件自动删除；Remove(-1) 删除所有事件；AllGet 只返回当前 event id（无事件 -83），要读 action 需再调用 Get。 | 只设置一个 Immediate 事件；启动前/GC 后逐个 Get 检查 action；清理只 Remove 本实例 ID，-83 视为已自动结束。 |
| `GatheringExternalCurrentNumberGet` | Programmer §7.2.1.54：返回 current、maximum；未配置 -32。Features §8.0 另解释索引 0 为第 1 行。 | 解析为 `XpsLatchCount`；超时不自动改变计数。 |
| `GatheringExternalDataGet` | Programmer §7.2.1.55：一次只读一行；索引 0 起、必须小于当前条数；分号分隔；索引越界 -17，未配置 -32。外部采集没有 `...MultipleLinesGet`。 | 批读逐行循环；坏行/错误进入 `issues`；不填补、不静默截断。 |
| `GatheringExternalStopAndSave` | Programmer §7.2.1.56：停止外部采集并保存到 `ExternalGathering.dat`；数据数为 0 时 -30；手册明确警告**运动/回零期间禁止调用 StopAndSave 系列**。 | 仅在已 start 后调用；0 数据 -30 作为错误/残留风险上报；不调用全局 Stop 去补救。 |
| `GatheringStop` / `GatheringStopAndSave` | Programmer §7.2.1.60 明确 `GatheringStop` 同时停止内部和外部采集。内部轨迹使用 `Gathering.dat`，外部用 `ExternalGathering.dat`，两个文件可并存。 | **绝不调用**；避免破坏内部位置轨迹或相机/其他会话。 |
| `GatheringReset` | Programmer §7.2.1.57：重置内部采集缓冲，采集中 -43；不是外部专用清理接口。 | 不调用；不用于清空外部缓冲。 |
| `PositionerHardInterpolatorFactorGet` | Programmer §7.2.1.298：仅 `AnalogInterpolated` 编码器，返回插补系数；XPS-D 的 FactorSet 仅为兼容且无效果。Features §8.4 说明 RS422 分辨率等于编码器分辨率；1 Vpp 为标尺节距/硬插补系数，通常固定 65536。 | 只读查询并在 `inspect` 记录；失败只警告（RS422 属正常）；不硬编码 65536。 |
| `newportxps` Return 约定 | 本机 `XPS_C8_drivers.py`：`EventExtendedStart` 使用 `XPSOutputs('int')`，返回 `[error, event_id]`；其包内示例把第一个值当 eventID 命名，容易误读。`CurrentNumberGet` 返回 `[error, current, max]`；空指针输出函数返回 `(error, message)`。 | `XpsDriverTransport` 统一把第一项当错误码，绝不交换；有专门测试（FakeDriver）验证返回布局。 |

### 容量歧义与本实现的取舍

- `ExternalGatheringRun` 条目写“NbPoints × 数据类型数 **must be smaller than** 1,000,000”，例子为 `4*250000=1,000,000`，本身自相矛盾；
- Programmer §7.2.1.53 与 Features §8.0 又写“最多 1,000,000 条数据 / 最多 25 种数据类型”。
- 本适配层按更保守的“严格小于”执行：两列上限 **499,999**。若现场固件确认可接受
  500,000（4 列 250,000），再显式调整 `max_points_for_columns` 并做现场验证；
  当前不冒险压线。最终还必须以 `GatheringExternalCurrentNumberGet` 回读的
  maximum 为准。

## 坐标与时间语义（写入下游前必读）

- `ExternalLatchPosition` 是**未作位置误差校正的编码器位置**，不是用户坐标、
  不是 mm、不是原始计数，也没有时间戳。Features §8.4 明确这一点。
- RS422 差分编码器：位置分辨率等于编码器分辨率；1 Vpp 正余弦：标尺节距除以
  硬插补系数（XPS-D 通常固定 65536，但应由 Get 读回，不能硬编码）。轴的实际
  单位、方向、零点、编码器类型、补偿表和交叉耦合均须逐轴现场核实。
- 适配层读取结果保留原始 XY 字符串；`x/y` 只是 float 解析，仍为控制器未校正
  编码器坐标。只有显式提供 `raw_units`、`user_unit`、`scale`、`zero_raw`、
  `direction`(±1) 才通过 `convert_row` 得到用户值；任一缺失则该轴为 `None`
  并列出原因。公式为
  `user = (raw - zero_raw) * scale * direction`。不要把本适配层未做的轴误差
  补偿和上位机标定重复施加。原始值、变换版本与残差应一起保存。
- 锁存行**没有时间戳**；`LatchRow` 只有 index/raw_line/raw_x/raw_y/x/y。
  行号不是时间，也不是相机帧号。不要把控制器接收触发的主机时刻或
  `Immediate` 事件的伺服周期时刻当作曝光边沿时间。
- 适配层**不产生** `frame_position_map`、不判定 `match_valid`、不做首尾配对
  或补帧。`read_rows` 只给出缓冲下标和原始值。数量相等也可能整体错位；边沿
  物理语义（负逻辑 ≠ 锁存边沿）、曝光中心延迟、双时钟映射都必须在更高层
  用相机 ticks 与多点锚定验证。手册未给出 Sync Input 1 锁存所用物理边沿的
  明确保证，不能从负逻辑推断。状态行里 `edge_state` 固定为 `unknown`。
- 锁存轮询/批量读取只用于等计数和取回，不是硬件锁存的替代品，也不能用来
  重建真实触发时刻。

## 只清理自身资源与冲突边界

- 资源归属：实例 `event_id`、进程内租约、`configuration_owned` 标志。
- 冲突检查：外部采集当前配置是否匹配、当前缓冲是否已有数据、调度器是否有
  action 含 `ExternalGatheringRun` 或 `GatheringStop` 的活动事件、调度器/配置
  是否可读。发现冲突立即抛 `XpsLatchConflict`，不 Set、不 Start。
- 已知检测盲区：
  1. `Immediate` 事件一旦触发会从调度器自动删除，若另一个程序刚启动了外部
     采集但还没有收到任何触发（current=0），事件列表里可能看不到；本模块只
     能靠配置匹配/进程内租约和现场操作纪律避免抢占，**不能完全排除跨进程
     竞态**。
  2. 手册没有“只清外部配置”且不产生副作用的 unconfigure API；cleanup 因此
     保留配置，仅在报告中回读其是否仍配置。本模块自己的配置在下次可复用
     （默认对“未证明归属的相同配置”仍保守拒绝，需显式
     `allow_reuse_matching_configuration=True`）。
  3. `GatheringExternalStopAndSave` 在 0 数据时返回 -30；没有只停外部采集且
     不影响内部 Gathering 的替代命令。此时本模块保留租约并报告残留风险，
     不会偷偷调用 `GatheringStop`。
  4. `GatheringExternalStopAndSave` 保存的是控制器端 `ExternalGathering.dat`，
     会覆盖同名旧文件；本模块不下载/重命名，需上层按现场流程处理。
- 进程内租约仅对相同的 transport 对象（或显式 `controller_key`）生效，且只
  覆盖本进程；不是跨进程锁。

## 与内部 Gathering / PVT 并用

- 手册允许内部（`Gathering.dat`）与外部（`ExternalGathering.dat`）并行。
  本适配层不停止、不重置内部采集，也不配置内部采集。
- 两者仍共用全局事件配置缓冲（`EventExtendedConfigurationTriggerSet/ActionSet`
  是“最后一次配置”的缓冲）和事件调度器（最多 50 个事件）。另一个会话进入
  配置/启动时可能覆盖缓冲或占满槽位；适配层通过 `EventExtendedAllGet/Get`
  和回读检查能报告部分冲突，但不能阻止其他程序发起写入。
- 分段空隙：每次外部触发缺脉冲、多脉冲、首帧偏移，都必须在更高层保留原始
  行并标记可疑区间；本模块不按相机帧数截断、不补齐、不把计数相等当有效配对。
- 最小触发间隔 = 一个 **CorrectorISRPeriod**（Features §8.4；理论输入频率
  上限为其倒数）。适配层不读取 system.ref，也不从 100 µs 假设推导；调用方
  必须向现场确认实际 `CorrectorISRPeriod`、触发频率、脉宽和信号链延迟。相机
  400 µs 曝光、11.73 ms 周期不等于任何已确认的锁存间隔。
- 适配层不配置 GPIO5 / Sync Input 1，也不控制 LT1016 或相机 AUX OUT。预期
  信号链（FireAll → LT1016 → GPIO5 Sync Input 1，16 信号 / 33 GND，禁止
  AUX 直连）必须由硬件/电气验收；软件不会也不应绕过。
- 手册警告：运动/回零期间禁止 StopAndSave；cleanup/stop_and_save 的调用方
  必须先停采并确认所有运动结束。适配层不检查运动状态。

## 测试

环境：`D:\miniconda\envs\acquisition_env\python.exe`（Python 3.11.18，
`newportxps==2026.1.1`），测试本身不导入 newportxps，不访问网络/硬件。

```powershell
cd F:\yunshu\acquisition_app
# 只跑 XPS 适配层
& 'D:\miniconda\envs\acquisition_env\python.exe' -m unittest discover -s tests -p 'test_sync_xps.py' -v
# 全部项目测试（回归）
& 'D:\miniconda\envs\acquisition_env\python.exe' -m unittest discover -s tests -v
```

最近离线结果：

- `test_sync_xps.py`：**22 tests, OK**（0.008 s）
- 全项目：**68 tests, OK**（0.128 s）

覆盖内容：

- 只读 `inspect()` 不调用任何 Set/Start/Remove/DataGet/StopAndSave；读取能力、
  当前配置、计数、活动事件、类型支持和插补系数。
- `GatheringExternalConfigurationSet/Get`：两轴类型、Set 后回读、`Divisor=1`、
  拒绝 `Divisor≠1`；`ExternalGatheringRun` 参数 `(N,1,0,0)`。
- 容量：两列 499,999 允许；500,000/1,000,001 拒绝；0/负/非整数拒绝；
  三个 positioner 或重复/非法名拒绝。
- 正常流程：配置→启动→N 次触发自动完成→计数→批读原始双轴→StopAndSave→
  cleanup 释放租约；Mock 逐项记录 `ExternalGathering.dat` 内容。
- 中断/停止：中途停止、0 数据时 StopAndSave 返回 -30 的残留上报、不调用
  `GatheringStop`、保留租约、重复 cleanup 幂等。
- 冲突：已有不同配置不覆盖、活动 `ExternalGatheringRun` 事件阻止、
  configure 后新出现的事件在 start 前再次被拦截、调度器/配置回读不可读。
- 漏读/异常：缺列、非数字、NaN、索引越界、数据行传输错误、连续失败中止并
  标记未读区间、请求超过 current 默认拒绝、`allow_partial` 只返回已有行。
- 超时：`wait_for_count` 超时携带 current/target/elapsed，保留数据；随后正常
  触发可继续收尾。
- 事件所有权：预置其他会话的 `GatheringOneData` 事件，cleanup 后其仍存在；
  只 Remove 自己的 event id；绝无 `EventExtendedRemove(-1)` 或全局
  `GatheringStop*`/`GatheringReset` 调用。
- 语义：锁存行无 timestamp 字段、无配对字段；edge_state 为 unknown；
  未标定时不做 mm 转换；显式标定的单位/方向/零点/比例公式；轴标定与
  positioner 绑定。
- `newportxps` 返回布局：以 FakeDriver 验证 `[err,id]`、`[err,current,max]`
  不被交换，触发/动作参数正确展开，驱动异常转为错误返回。

测试使用合成数据；不是现场回放，也不是硬件通过证据。

## 现场未验证项（必须在批准后逐项确认）

1. 现场 XPS-D 实际固件版本是否支持全部 `GatheringExternal*` 和
   `EventExtended*`；离线只能看到本地 C# 组件符号，不能代表现场固件。
2. 现场两个真实 positioner 名、所在 Group、是否双轴同时有编码器、外部采集
   类型列表是否真的列出两轴 `.ExternalLatchPosition`。
3. 实际 `CorrectorISRPeriod`、最小触发间隔、脉宽/抖动、Sync Input 1 的物理
   锁存边沿、IOInvert/调理器极性、LT1016 传播延迟和电平/负压下冲裕量。
4. 两轴编码器类型（RS422 或 1 Vpp）、单位、方向、零点、轴参考、位置误差
   补偿/交叉补偿、硬插补系数及 65536 假设。
5. `GatheringExternalConfigurationGet`、TriggerGet、ActionGet 的真实字符串格式；
   ActionGet 是否总是回显 NbPoints/Divisor 和尾部零；本模块对“看不到参数”只
   告警，对参数不匹配会拒绝启动。
6. 500,000 点两列是否被现场固件接受；以及 `GatheringExternalCurrentNumberGet`
   的 maximum 在启动前/自动完成后/StopAndSave 后的实际值。
7. `GatheringExternalStopAndSave` 后缓冲是否仍可 `GatheringExternalDataGet`
   读取；0 数据时 -30 是否真的不停止待触发的采集。当前 Mock 按手册输入测试
   建模（保留缓冲、-30 不停止），但这不是固件实测结论。建议现场同时验证
   “先读后停”和“先停后读”，以确定正式状态机顺序。
8. 外部采集配置和事件配置缓冲在 `StopAndSave`、会话重连、断网后的持久性；
   是否/如何安全清除外部配置而不碰内部采集。
9. 与内部轨迹 Gathering、PVT 轨迹事件、行扫描/双向/换行、分段空隙并存的
   实际行为；事件调度器剩余槽位和缓冲覆盖竞态。
10. 真实设备上是否存在 `Immediate` 事件被删除但外部采集仍处于运行状态的
    可观测标志（本模块只能看到配置/计数/事件 ID，无法完全证明“无其他会话”）。
11. 相机 FIRE/FireAll 与锁存之间的固定延迟、首尾帧偏移、接触曝光中心/终点
    的标定；锁存行不带时间戳时，必须另行建立相机 ticks 与锁存序号/位置的
    跨时钟映射和轨迹插值，不能用本模块的行号冒充时间。
12. 磁盘/网络写盘失败、控制器通信中断、队列溢出在正式程序中的联动；本模块
    仅提供错误和异常信号，尚未接入正式采集主流程（按任务边界未修改
    main.py/UI.py）。

## 未决项/建议给上层

- 上层 `main`/UI 需选择“仅相机时间戳 / 时间戳+XPS 外部锁存”模式并默认保持
  旧模式；本适配层尚未被接入，不能用“能力不足静默降级”的方式处理。
- 正式接线与验收前不要调用本适配层的 `configure/start`；仅可在离线 Mock 上
  演练。真实调用需要现场批准的入口、停止职责、写盘和异常上报路径。
- `configure/start` 的调用顺序、`stop_and_save` 与“停采排空”的时序、cleanup
  后的配置复用策略，应由上层状态机决定，并在现场先测 0 数据/部分数据/满容量
  三种情况。
- 本适配层不负责 `sync/` 下的数据文件命名、CSV 头、版本号或相机帧映射；
  这些由采集端主流程实现，字段中必须写明来源、单位/坐标系、有效性和缺失原因。
