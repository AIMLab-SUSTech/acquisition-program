# 变更记录

## v1.4.49（开发修正，未部署）

- Global 正式 ROI 验证（`global_formal_param_check.py`）改为轻量计时路径：
  去掉启动后固定 150 ms 等待，热循环只立即复制时间戳、序号、原始 ticks、
  频率、有效性、丢帧标志、尺寸/类型，以及驱动/主机 `perf_counter_ns`、
  读帧/处理耗时；不再同步计算全图统计，也不在循环中写盘。停采后再汇总
  并写 CSV/JSON。暗场和涉光脚本继续使用原有 `frame_row()` 图像统计。
- Global CSV 新增 `capture_index`、`dtype`、驱动/主机 perf_counter 及
  read/process 耗时等列；未计算的像素统计列保留但留空。`phase_summary`
  对未计算统计输出空值；`write_frames_csv` 支持显式字段列表。
- Global 验证启用相机验证专用失败即停止模式（`set_verification_mode`）：
  取流超时直接停止，不再自动重启；默认预览仍保留原来的超时自动恢复。
  相机会记录 `stream_timeout`/`auto_restart` 事件、帧号、超时和主机时钟；
  连续段变化、超时/重启事件、重复/无效时间戳、缺帧、尺寸/类型不符均会使
  验证失败。摘要、控制台和退出码一致，失败不再打印 `OK`；CSV/摘要写失败
  也报错并非零退出。
- 新增 `host_diagnostics`：统计读帧、处理、驱动到主机延迟，并按验证连续段
  给出相机跨度、主机跨度、相对滞后及四分位滞后；时间差只用同钟区间，
  不混用不同时钟的绝对值。
- 用首次实地 CSV 离线回放：仍准确识别 frame 204/432；三段相对滞后约
  1931.86 / 2103.46 / 652.44 ms，与复核一致。新增 `tests/test_global_validation.py`
  12 项：正常连续、重复/无效时间戳、缺帧、重启但标志正常、超时/自动重启
  事件、失败即时停止与预览恢复、CSV/摘要写失败、失败不打印 OK、10,000 帧
  合成序列等。
- 同机离线合成基准（假读帧、无 SDK/无相机/无盘循环）：旧全图统计路径
  500 帧均值 12.439 ms/帧（80.37 fps），新轻量路径 0.0150 ms/帧
  （64,874 fps），10000 帧 0.150 s；仅比较主机处理，不代表真实 SDK 采集
  吞吐，仍需复核后现场重跑。
- 全套 243 项、原现场脚本 43 项、清理预算 5 项继续通过；未改正式飞扫采集
  逻辑。未操作硬件、未部署、未启动心跳。

## v1.4.48（开发修正，未部署）

- 新增纯时序模型 `app/laser_timing.py`：控制器与现场脚本共用同一组
  重试/确认参数。默认最坏清理等待为
  `0.25 + 3×(0.60+0.20+3×0.35+3×0.12) + 2×0.20 = 7.28 s`（归零请求后
  完整去零+关光、全部重试失败、连续两次确认仍保留）。
- 清理预算统一加上显式软件余量：13 次串口事务×0.10 s = 1.30 s、调度
  0.50 s、采集读帧 0.50 s；派生 `CLEANUP_RESERVE_S=9.58 s`。预检、初始
  关光、直接关光、循环完整关光、最终清理及六组排程全部使用该派生值；
  控制器自身的命令等待/重试默认值直接引用同一时序常量。
- 六组排程更新：post_off 80%/100% 为 56.04/59.04 s；dark power_zero 为
  93.16/111.16 s；full_off_restart 为 136.40/154.40 s。默认总预算仍为
  post 60 s、dark 180 s（不自动扩大现场授权）。
- 新增清理预算回归：末次成功 7.16 s、全部重试失败 7.28 s、含串口 I/O
  与调度/采集读帧余量达到 9.58 s、临界预算相等可接受/低 1 ms 拒绝；
  全部关光重试失败时实际开光时长仍标记 unknown。
- 测试：全套 231 项、现场脚本 43 项、读回专项 20 项、清理预算专项 5 项
  通过；终检 `check_field_1447.py` 退出码 0；未操作硬件、未部署、未启动
  心跳。清理预算仍是规划余量，不是阻塞驱动/进程挂起的硬实时上界。

## v1.4.47（开发修正，未部署）

- 总预算/连续开光保护改为操作前预检：`Deadline.require`、
  `OnTimeGuard.require` 与共用 `require_operation_window` 在每次等待、
  开光、升/降档步骤和采集前核对“完整操作 + 归零关光确认预留（7 s）”。
  剩余不足时在操作开始前抛超时/预留不足并直接进入正常清理；不允许缩短
  2 s 停留或采集窗口后继续；`Deadline.sleep` 不再按剩余时间截断。
- 清理路径不使用预检，超时异常不会阻断 `independent_off` 的去零+关光尝试
  与最终清理；新增操作预检的模拟时钟回归和真实入口清理验证。
- 实际连续开光时长与关光确认绑定：只要任一开光状态或归零/关光确认缺失，
  `actual_laser_on_duration_known=false`，数值字段为 `null`，并在 notes
  写明原因；`within_max_on` 也要求实际时长可判定。即使确认成功，时长仍
  标记为主机调用边界而非物理时刻。
- 功率批次统一拒绝损坏帧：`LaserController` 的 `set_power` / `query_all`
  / `_evaluate_frames` 以及共用 `power_readback_confirms`、
  `verify_fresh_zero_after_on` 对含任意无效功率帧的批次一律不确认，保留
  `invalid_power_frames` 等原始诊断；归零失败仍会独立调用 `laser_off`。
- 补充反向/正向混合功率帧和纯有效包对照、模拟时钟与清理调用时间测试；
  全套 226 项、现场脚本专项 43 项通过；未操作硬件、未部署、未启动心跳。

## v1.4.46（开发修正，未部署）

- 开光后 0% 确认改为独立的新回读：`laser_on_with_fresh_zero` 在开光状态
  确认后立即再发一次 0% 功率事务，必须取得新的有效、无冲突回读（事务对象、
  高分辨率读回时间均更新），记录事务与时间；仅旧缓存、无功率帧、错误或冲突
  立即清理，不能先停留 2 s 或升档。相机/激光入口共用该函数。
- `LaserController` 的 `power_read_at_monotonic` 改用高分辨率单调
  `perf_counter` 时间戳（只改时间戳分辨率，不改回读/帧/功率逻辑），用于
  区分连续功率事务。
- 所有现场脚本时长、阈值、功率、曝光/周期增加有限性与范围校验；
  `Deadline`/`OnTimeGuard` 自身拒绝 NaN/Inf 与非法时长；自定义调档
  `--ramp-levels` 不得缺少约定的中间档位。
- 重新核算总预算（串口+调档+观察+清理）：post_off 80%/100% 为 48.3/51.3 s；
  darkfield power_zero 为 88.0/106.0 s；full_off_restart 为 123.5/141.5 s。
  新增独立的 `--max-on-s`（执行时必须显式给出）与连续开光监控，不能以总
  预算代替开光时限授权；完整关光模式补上关光前 settle 预算。
- 暗场两模式都先记录同配置、初始全关+归零双确认后的初始暗场
  （`initial_dark_0pct`）；评价新增各循环相对基线的绝对漂移、暗场局部高值/
  异常亮点（≥1000 计数）、扣除暗场后的亮场净信号重复性；至少 3 个循环才
  评价重复性，单循环仅作流程检查。阈值暂用初筛值，待实际基线标定。
- `independent_off` 的去零/关光时间明确标记为“去零后关光组合过程”的
  主机调用边界，不是串口实际发出或物理灭光时间。
- Global 相机脚本增加有限性校验与显式 `--roi-role`：默认
  `centered_baseline` 仅允许 (0,0)，正式光路 `formal_optical_path` 要求
  (2,82)。
- 新增/扩充现场脚本回归测试；全套 213 项通过；未操作硬件、未部署、未启动心跳。
## v1.4.45（开发修正，未部署）

- 现场脚本安全重构（仍默认 dry-run；本轮未打开硬件）：
  - 共用独立清理函数 `independent_off`：先尝试归零，无论归零抛异常或确认失败，
    随后一定调用关光；事务摘要序列化失败只在关光动作完成后记录，不再阻断关光。
  - 开光前必须同时确认初始关光和功率归零；任何一档功率回读未确认即停止后续
    开光/调档；开光后再次确认 0% 回读。暗场模拟中兜底清理前后均检查确认。
  - 正常顺序改为“先开光（0%）→ 按档位逐级调功率，每档默认停留 2 s”；
    支持正常升/降档。直接关光/应急关光与正常调档分开实现。
  - 暗场测试区分两种实验：`--mode power_zero`（激光保持开启、功率归零暗场）
    与 `--mode full_off_restart`（每循环完整关光再开光）。另设亮场响应、
    档位回读、亮场/暗场重复性评价；返回 `run_completed`/`experiment_valid`，
    明确区分运行完成与实验有效。
  - 新增串口预算、调档、观察窗和最终清理的总时长预算与逐操作/逐帧超时检查；
    超时后仍执行关光清理；最终清理失败或确认缺失反映到 `ok` 与退出码。
  - 归零请求与真实 `laser_off` 命令分开计时；后处理使用实际关光命令
    时间，归零请求另记。相机线程异常/停止异常不阻断先行的关光尝试。
  - ROI 位置按相机全幅和居中原点规则校验绝对起点；非法偏移/越界/未居中
    均拒绝，并同时保存正式请求位置与居中基准。
- 控制器回读逻辑（v1.4.44）保持不变。新增/扩充现场脚本离线回归测试；
  全套 200 项通过；未运行相机/激光硬件、未部署、未启动心跳。

## v1.4.44（开发修正，未部署）

- `query_all` 改为整次查询聚合后提交：解析期间暂缓缓存更新；跨批
  on/off 状态冲突→`unknown`、跨批功率冲突→保留上次无冲突回读及其
  时间戳；无有效回读或冲突时匹配标志为 `None`，不残留旧的 True。
  返回结果增加 `state_conflict`、`power_matches_request`、无效帧计数
  和查询错误字段，解析摘要保留全部批次的证据。
- 串口拆帧按固定长度解析标准 8 字节响应（`AA 55 01 ...`），不再按首个
  `0D` 截断；数据/校验字节为 `0D` 的合法功率帧（如 13%）可完整解析。
  文本信息帧仍按 `0D` 终止；支持逐字节到达、粘包、噪声和截断后重同步。
- 功率值严格限 0–100；255 等越界值不更新功率缓存并记入无效帧。
- `LogicWindow.laser_off` 返回结构化结果：
  `off_confirmed` 与 `zero_confirmed` 独立记录并保存到
  `last_laser_off_result`；后者必须来自本次有效且等于 0% 的回读。
  关光仍独立执行；仅关光确认时提示“已确认关光，功率归零未确认”。
- 新增离线准备好的现场脚本（默认 dry-run，不打开设备）：
  `app/tools/post_off_frame_stats.py`（关光后逐帧统计，不存图像）、
  `app/tools/darkfield_recovery_test.py`（暗场归零及恢复重复性）、
  `app/tools/global_formal_param_check.py`（Global 正式采集参数，仅相机）。
  本轮未运行任何硬件脚本。
- 新增/更新测试；全套 182 项通过（其中现场脚本仅有不打开硬件的冒烟/纯函数测试）。

## v1.4.43（开发修正，未部署）

- 功率状态独立于请求：初始 `power=None`；新增 `power_requested`、
  `power_query_valid`、`power_read_at_monotonic`/wall、
  `power_readback_matches_request`、`last_power_transaction`。
  `set_power` 无响应或校验失败时不再把请求值写入 `power`；
  无回复时 `query_all()` 返回 `power=None`、`power_valid=false`，
  同时保留 `power_requested` 和 `power_last_valid`。
- 响应帧校验：新增 8 字节帧长、AA55 帧头、字段、校验和与 0D 结尾验证；
  不完整状态帧、校验失败帧不再参与状态判定；同一响应内同时出现
  on/off 等冲突状态时置 `unknown`，不确认开或关。
- `laser_on/laser_off` 事务的每条命令回执和状态查询记录原始帧、
  解析结果（状态值、冲突、无效帧）和功率读数；事务稳定确认只接受
  校验通过的连续新鲜状态查询。
- GUI 功率显示改为“未确认”并区分请求值与最近有效回读；功率日志不再
  声称设置成功，只报告回读一致性/未确认。
- 新增 6 项回读边界/功率测试（截短状态帧、冲突 on/off、空回包功率、
  有效功率帧、坏校验功率帧、UI 未确认显示），更新现有测试；全套 173 项通过。
- 本版仅源码开发/离线测试，未构建、未部署；真实硬件/帧协议需现场复核。
## v1.4.42（开发修正，未部署）

- LaserController 的 on/off 事务现在独立记录并验证：
  - command_sent：串口命令写入是否成功（不代表设备已执行）；
  - command_responses/status_queries：记录每次回读帧、时间、状态序列及功率读数；
  - stable_state/confirmed：只有连续 2 次新鲜状态查询都等于目标才确认；
    关光最多 3 次命令尝试，每次最多 3 次状态查询；开光只发送 1 次，
    状态不一致不自动重发。
- laser_on 在发送前和每次状态查询前清除缓存；不再用历史 on/off 状态
  作为开光结果。命令回执自身的状态不单独作为稳定确认。开光状态未确认时
  返回 False，由上层锁定后续任务，不盲重发开光命令。
- laser_off 同样要求连续稳定的 off 回读；单次 off/旧缓存/相机画面较暗
  均不视为关光确认。命令发送失败仍抛出 LaserError 并在 last_transaction
  中留下 command_sent=false。
- verify=False 仅保留兼容的单次命令回执语义，记录 verified=false、
  confirmed=false，不能作为安全关光确认。相机光学响应是独立交叉验证，
  不是驱动确认，也不能替代硬件联锁或关光确认。
- 新增 tests/test_laser_readback.py 七项单元测试（缓存失效、两次新鲜读、
  命令回执不单独确认、开光不盲重发、关光重发、单次 read 不确认、
  发送失败记录、verify=False 语义）；更新旧测试。
- 本版仅源码开发/离线测试，未构建或部署；真实串口/光闸/硬件联锁仍待现场。
## v1.4.41（开发修正，未部署）

- LogicWindow.laser_off 将 set_power(0) 与 laser_off() 独立尝试；
  set_power(0) 异常不再跳过 laser_off，未确认关光不再写成功日志，
  返回 False；功率归零异常但关光确认时写警告并返回 True。
- LaserController.laser_off 在发送关光前清除缓存的 "off" 状态，
  避免旧状态被当作本次确认。
- 新增 tests/test_laser_off.py 覆盖异常注入、未确认和驱动旧状态。
- 本版仅源码开发/离线测试，未构建或部署到运行目录；真实光闸、
  硬件联锁和激光器确认仍待现场。
## v1.4.40

- 修正仅相机入口 ROI 回读校验：按 Andor set_roi 的中心相对偏移语义
  读取 info() 的全幅尺寸，计算期望的绝对 x0/y0（如 2560×2160 上
  1024×1024 居中为 768,568），不再错误要求 x0=y0=0。
- 保留请求尺寸、硬件回读尺寸和实际返回偏移核对；无 info() 的测试替身
  继续按零偏移兼容。
- 本版由真实相机 15 ms timing-only 首轮采集暴露并修复；首轮采集只读
  相机，未连接 XPS/运动/外部锁存。
## v1.4.39

修正第五次复核问题，强化仅相机入口的人工验收字段与运动导出语义。

- 仅相机入口时间戳间隔改为双向容差（默认 max(50 µs, 1% 回读周期)）：
  要求 N-1 个可验证间隔；频率必须有效且一致；同一次连续采集 segment 变化
  不再跳过，记录最大偏差、失败帧和逐间隔失败原因；tick 统计不再忽略 segment
  变化。正常 11.725 ms 对 11.73 ms 通过，5.865 ms 与全不同 segment 拒绝。
- 仅相机入口核对请求 ROI、硬件 ROI 回读与每帧图像形状；ROI/形状异常写入
  capture_summary 与 acquisition_config，并阻断 validation_passed。
- 离线 H5 归属支持带目录目标：按完整相对/绝对路径核对，不再仅按 basename
  回退；保留纯文件名兼容和显式 h5_path_map 迁移。不同目录同名文件只有
  实际路径匹配的帧可验证。
- motion_estimate.csv 的 export_ready 改为运动补偿导出语义，新增
  image_export_ready 与 motion_export_ready；无速度时图像仍可导出
  （frame_position_map.export_ready=true），运动表 export_ready=false；
  质量报告增加 motion_estimates_image_export_ready /
  motion_estimates_motion_export_ready 计数。

## v1.4.38

修正第四次复核发现的四项问题，并完善仅相机实机入口质量门。

- 行号 0 → 空 → 1 等中间缺失不再跨行配对：只要范围内出现过 line/segment 元数据，
  元数据丢失/变化都切断固定偏移信任，需匹配当前 line/segment 的独立锚点；
  全程无行号的连续轨迹仍可用。segment 中间缺失同样切断。
- H5 文件归属逐帧核对：显式 h5_path 缺失禁止回退默认文件；帧引用的文件名必须
  与解析文件身份一致；支持显式 h5_path_map + migration evidence 记录路径迁移。
  新增 h5_file_verified/h5_validation_status/export_ready；无图回放保留物理配对
  与运动结果但标记文件未验证，正式导出需验证通过。
- 仅相机入口在 ROI/曝光/周期/触发设置后重新回读 metadata 并校验曝光与周期；
  初始/配置后/捕获后元数据分开保存，H5（全量与抽样路径）写入配置后元数据。
- 新增 validation_checks/validation_failures/validation_passed 和失败退出码；
  重复时间戳即使 errors 为空也 validation_passed=False、CLI 返回非 0，保留采满
  与质量两个独立状态。
## v1.4.37

修正第三次独立复核（P0 轴映射/软限位、P1 分段/保存索引/绑定/质量统计）。

- P0：统一逻辑飞扫轴与物理控制器轴。速度/加速度读取、设置、回读、回滚、
  恢复、软限位、abort/异步运动目标、反馈和保存轴映射均按 is_swap 转换；
  GUI 默认选轴、速度/加速度上限也使用物理轴。PVT/R2 固定物理轴组合在运动前
  明确拒绝轴交换。四组合回归覆盖 (swap False/True)×(逻辑 X/Y)。
- P0：匀速保护模式软限位必须可读且两端非 None、有限；接口缺失或任一端未知
  均阻止自动运动并明确提示。
- P1：时间戳跳变/丢帧标记使帧无效并切断固定偏移信任；无显式 nominal 时用
  最小正间隔识别孤立跳变；重复时间戳质量在过滤无效帧前统计并报错。
- P1：行/segment 变化切断信任，独立锚点必须带匹配的 line/segment 证据；
  未验证后续记录明确拒绝（本版仍只支持单一偏移，偏移冲突显式报错）。
- P1：区分物理配对与可重建状态。重复 saved_index、重复 H5 target、行号
  越界/不匹配、未保存帧标记 reconstruction_valid=False 并报错；可选实际
  H5 row 校验；锁存容量超限继续拒绝。
- P1：原始 edge_state/edge/raw_edge_state 显式冲突时拒绝；标定派生必须与
  采集记录中的相机序号、设备、控制器、输入通道、FIRE 极性和接线版本核对，
  缺证据进入人工核验；顶层与内层 calibration version 冲突拒绝。
- 仅相机现场入口版本更新；未执行真实相机/运动/外部锁存。
## v1.4.36

修正第二次独立复核（v1.4.35）提出的问题，准备仅相机时间戳现场验证。

- 原始锁存边沿与独立标定统一：原始 start/end 与 calibration.edge 冲突、非法枚举、
  字段互相矛盾时全部拒绝；原始 unknown 只有在提供结构化 edge_derivation
  （设备、FIRE 极性、接线、版本、校验标记、evidence）且与标定一致时，才派生
  有效边沿；原始 raw_edge_state/effective_edge/edge_source/来源版本全程保留。
- 匀速保护模式：启动任何行运动前必须读取扫描前速度和加速度，写入后严格回读；
  setter 缺失/返回 False/被限幅/回读失败均阻止运动、回滚已改参数并报告。
- 恢复速度/加速度失败会显式报错、标记运动参数不可信、阻止下一次自动运动；
  异常/取消的 finally 路径同样执行恢复并检查回读。
- 锁存容量：离线入口读取 raw 的 latch.nb_points，行数超过容量时显式报错并
  不再把记录用于有效配对；保留原始行和审计信息。
- 新增逐行相机重启/定位额外曝光/未读取帧测试：每行独立锚点、异常区间、
  保存索引保持、等计数但跨行偏移变化不配对、尾部未读锁存容量/跨度检查；
  锚点支持 line/segment 独立证据字段。
- 仅相机现场入口支持 Global 快门回读、--timing-only 与 --save-h5-all 分离、
  时间戳连续性/violations 与全帧落盘汇总；仍未执行真实相机。
- 测试由 111 项增至 129 项（新增边沿、失败回滚、恢复阻断、容量、逐行重启）。
## v1.4.35

修正独立复核提出的同步数据处理问题并补充 v1.4.33 模式回归证据。

- 首尾锚点校验：双方索引必须存在、有效、唯一；要求非空 evidence、
  唯一 start/end 且位于真实配对区间端点；可显式裁剪范围并附排除依据；
  异常后直到新的独立锚点前不再按固定偏移配对。
- 运动估计：延迟符号与起止/中心公式统一为 t0=-tau（起始边沿）或
  -T-tau（结束边沿），end-start 恒等于 v*T；缺少延迟、单位比例、方向、
  零点、速度分量、曝光或非有限值一律输出 motion_valid=False 且空估计。
- 新增独立离线入口 app/sync/offline_process.py：读取真实 7 文件原始 sync，
  接受独立标定/锚点/速度来源配置，输出到新目录；原始文件逐字节保留在
  raw_input/，并写 offline_manifest.json 与哈希。
- 修正 CSV 布尔字符串（"False"）、空字段、重复索引与 uint64 读取检查。
- 新增 fly_geometry.py 与真值测试，覆盖 v1.4.33 匀速范围+加速保护、
  慢轴步长×步数（行数+1）、软限位、速度/加速度恢复与异常 finally 路径。
- 新增 tools/camera_timestamp_field_test.py：仅相机时间戳现场入口，
  不连接 XPS、不接管锁存、不运动；支持样本或全量 H5 保存/磁盘预检。
- 测试由 78 项增至 108 项。
## v1.4.34

接入 Zyla SDK3 相机时间戳与 XPS-D 外部锁存同步采集（默认旧模式不变）。

- UI 飞扫参数新增“同步模式”：旧模式（默认）/仅相机时间戳/相机时间戳+XPS外部锁存。
- Andor 驱动新增 SDK3 MetadataEnable/MetadataTimestamp 开启与回读、ImageSizeBytes 缓冲、
  变长元数据解析、相机 ticks/频率/曝光/主机诊断时间；旧模式继续使用原图像路径。
- 飞扫 worker 记录逐帧相机时序；实验结束在本地 sync\ 写：
  cquisition_config.json、camera_frames.csv、xps_external_latch.csv、
  rame_position_map.csv、motion_estimate.csv、sync_quality_report.json、sync_log.txt。
- XPS 外部锁存适配层（app/sync）：ExternalLatchPosition 两轴、Divisor=1、
  事件/计数/批读/停止清理；仅配对证据充分时配对，等计数不视为证据；默认不填未标定坐标。
- 新增离线测试：camera_timestamp / xps_latch / pipeline / Andor 驱动 / 主程序集成；
  当前未做真实相机/XPS 硬件验证。
## v1.4.33

飞扫新“逐行往返（匀速范围+加速保护）”模式和慢轴步长+步数设置。

- 飞扫新轨迹选项：快轴范围为匀速成像段；按设定速度和加速度计算两侧加速段，
  另加两侧可设保护段；实际行程=匀速段+2×(加速距离+保护段)，软限位校验。
- 飞扫参数新增“扫描加速度”“保护段”，并在实际运动时设置/恢复该轴加速度。
- 飞扫慢轴所有模式改为“慢轴步长+慢轴步数”，行数=步数+1；不再用范围/步长推步数。
- 旧 H5 载入兼容：从旧 fly_range/fly_step 推导快轴范围、慢轴步长和步数。
- H5 增量记录新字段和 fly_path_mode=uniform_raster；旧字段保持兼容。
- 逐点扫描/步进式参数未改；R2/PVT/旧逐行往返保持原有用法。

## v1.4.32

接入 R2 预验证 PVT 轨迹。

- 飞扫“轨迹”下拉新增 6 条 R2：var50/equal50/var55/equal55/var60/equal60；
- 选择 R2 时固定物理 Y 快轴/X 慢轴，自动设置名义参数：曝光 0.4 ms、
  帧周期 11.73 ms、像元 6.5 µm、速度 50/55/60 mm/s；
- R2 使用内嵌 `.trj` 文件（app/pvt_paths/R2）；上传前仍做官方验证并检查返回码；
- R2 起点要求 `0≤X≤1.0 mm、0≤Y≤262 mm`，不自动大范围定位；起点不满足会拒绝启动；
- R2 结束后留在轨迹终点，不自动 `GroupMoveAbsolute` 回零；
- 长 PVT：执行时把本连接 XPS 命令超时临时提高到 max(120 s, 轨迹时长+30 s)，
  结束后恢复 10 s；之前的 10 s 会中断 37–42 s 轨迹；
- H5 记录 `fly_path_mode`、`fly_r2_case`、`fly_r2_source`。

## v1.4.31

- 修正飞扫帧周期被改回 40 ms：修改飞扫曝光后，旧代码把
  `camera.get_frame_period()` 回写到“帧周期”框，而预览线程把相机
  压在 25 fps（40 ms），导致用户设的 13 ms 等值被覆盖；
- 现在修改曝光只更新曝光/模糊/帧距计算，不再回写帧周期；
- 帧周期仍只在相机连接、切换读出模式、点“最短”、扫描启动时按硬件
  实际能力更新。

## v1.4.30

- 修正控制器 PVT 飞扫的相机帧周期：旧代码写死 10.43 ms，
  在当前 1024 ROI/读出模式下低于 Andor 最短帧周期 13 ms，
  设置 FrameRate 报 SDK 错误 6，扫描未写入数据；
- 现在 PVT 使用界面当前帧周期，并自动钳到相机最短帧周期；
- 日志会打印实际使用帧周期和相机最短帧周期。

## v1.4.29

- 修正点扫描容差计算：某一轴增量为 0 时，旧逻辑把该轴容差压到
  1 µm，导致实际已停在 3 µm 内仍报“位移台到位超时”；
- 现在按本次移动的最大跨度统一计算容差，单轴最小 5 µm、GroupTraj
  最小 20 µm、最大 50 µm；
- 保留控制器 setpoint 到位判据和 15 s 超时。

## v1.4.28

- 快门页状态改为“COMx 串口已打开（单向发送，无设备回读）”，
  不再把“串口打开”显示成“快门已连接”；
- 增加串口热插拔检测：USB-RS232 适配器被拔出时自动断开；
- 注意：拔掉适配器到定时器之间的 DB9 线不会让 COM 口消失，
  软件无法感知，只能靠相机/人工确认。

## v1.4.27

新增大恒 GCI-73M 电子快门 RS232 控制。

- 新“快门”页：串口刷新/连接/断开、全关、全开、快门 I/II/III；
- 连接后默认先发 `0x0A` 全关；
- 开快门前二次确认，提示确认激光安全；
- 协议：19200, 8N1，单字节 `0x0A/0x8A/0x4A/0x2A/0xEA`；
- 安装 Prolific PL23XX 驱动，RS232 适配器识别为 `COM6`；
- 不使用定时器 CH375 USB 口。

## v1.4.26

- 点扫描到位判定改为“位置稳定 + 控制器 setpoint 到位”；
  GroupTraj 的 `GroupMoveAbsolute` 已阻塞到运动完成，编码器静态偏差
  （本次 11.9 µm）不再被误判为超时；
- 单轴仍保留 10 µm 判据，多轴组额外使用 `GroupPositionSetpointGet`
  核对目标，允许 10–20 µm 的静态停位偏差；
- 超时仍保留，避免真正没动时无限等待。

## v1.4.25

- GroupTraj 点扫描到位容差从 5 µm 放宽到 10 µm、超时从 10 s 放宽到 15 s，
  解决多轴组停在 6.5 µm 处反复报“位移台到位超时”；
- 覆写对话框改为四个明确选项：覆写（不备份）/ 备份后覆写 / 追加 / 取消；
  默认按钮为“取消”，不再默认备份；
- 新增“清备份”按钮，可删除当前扫描目录的 `__backup_*` 与 `_backup_*`；
- 已删除 `261211_usaf_18u_amp_andor` 两次报错采集留下的两个备份目录。

## v1.4.24

- 修正激光器型号字符串解析：`SC-5\nST...\n...` 不再丢首字母 `S`；
- 驱动安装脚本改为纯 ASCII，避免 cmd 按本地代码页解析中文导致双击闪退。

## v1.4.23

新增 YSL SC-5-FC 激光器控制模块。

### 变化

- 新“激光器”页：串口刷新/连接/断开、状态、功率、开光/关光、故障查询；
- `laser_controller.py` 直接走 USB-Serial，不依赖厂家上位机常驻；
- 开光前二次确认；关光前先功率降 0%；
- 采集程序不自动开光/关光；
- 安装包放到 `acquisition_app\tools\YSL_SC5_Controller`，驱动在 `driver\ser2pl.inf`；
- 时间解锁工具 STC-ISP 放到 `tools\STC_ISP`，未自动运行/下载固件。

### 硬件前提

设备管理器当前是 `USB-Serial Controller (VID_067B&PID_2303) Error`，
需要管理员运行 `tools\安装激光器USB驱动_管理员运行.bat` 安装 Prolific 驱动，
出现 `Prolific USB-to-Serial Comm Port (COMx)` 后软件才能连接。

## v1.4.22

接入 XPS `GroupTraj`（MultipleAxes）整条 PVT 轨迹飞扫。

### 变化

- 运动层支持 `GroupTraj`：组内 X/Y 双 positioner 映射、组坐标移动、速度/位置读取；
- 飞扫页新增“轨迹: 控制器 PVT”；
- PVT Worker：一次上传 `.trj`，XPS 连续执行，相机全程连续取帧；
- 帧标签、H5/TIFF、position_trace 沿用现有写盘路径；
- 修复单组 GroupTraj 连接日志的 `groups[1]` IndexError；
- 修复 PVT 预计路径预览：按整条连续轨迹（含掉头）绘制，不再用逐行点；
- 修复 position_trace 首帧 NaN 导致 H5 `/x`、`/y` 全 NaN。

### 实测（同路径同相机）

```text
Y 4.4 mm，X 3.2 mm，5 行，0.8 mm，25 mm/s，0.2 ms，10.43 ms
逐行：141 帧，首末帧 6.108 s
PVT：300 帧，首末帧 3.129 s
```

扫描时间缩短约 2.98 s（49%）；但 PVT 全程取帧 300 帧，逐帧 H5 写盘约 13.6 s，
开始→数据可用反而为 24.74 s（逐行 18.65 s）。写盘批量化尚未完成。

### 限制

- PVT 帧标签目前统一为 `0/pvt`，尚未细分直线/掉头/行号；
- 暗场测试用全零；正式采集需真实暗场。

## v1.4.21

修复相机连接时报 Andor SDK 错误码 12（`AT_ERR_INVALIDHANDLE`）。

### 现象

- 相机已连接、设备管理器可见，Andor 自己的软件正常；
- 采集程序点“打开”报“查询 Andor 相机数量失败（SDK 错误码 12）”；
- 新开一个进程用同一 SDK 能正常打开相机。

### 原因

SDK 错误码 12 是 `AT_ERR_INVALIDHANDLE`，不是“相机没插好”。
同一个进程里上一次连接没有正常 `AT_Close`/`AT_FinaliseLibrary` 时，
再点“打开”会复用失效的 system handle，`AT_GetInt(DeviceCount)` 返回 12。

### 修复

- 查询 `DeviceCount` 遇到 12 时，先 `AT_FinaliseLibrary()` 再
  `AT_InitialiseLibrary()`，重试一次；
- 仍失败时给出明确提示：完全关闭采集程序再重开；
- 不会影响正常连接路径。

### 实机复采

v1.4.20 行尾修复已实机复采：5 行帧数 24/23/22/21/23，共 113 帧，
每行完整覆盖 4.4 mm，末帧在运动完成后 2–13.6 ms，不再提前 0.66–1.90 mm。

## v1.4.20

修复 Global 连续飞扫行尾提前退出、末帧距终点 0.66–1.90 mm。

### 原因

v1.4.18 为了降低每帧开销，用“指令速度 + 梯形曲线”估算位置，并在
`pos >= end` 时退出取帧循环。指令 50 mm/s、台面实际峰值约 39 mm/s 时，
估算位置先到终点，worker 提前 break，行尾减速段和仍在相机队列里的帧没有读完。

### 修复

- 删除按估算位置 `reached` 退出的条件；行结束只认后台运动线程实际完成
  （`mover.is_alive()` 为 False）；
- 运动完成后再补读一帧，覆盖减速末段已曝光但还在队列里的帧；
- 补读帧同时写 trace 标记，保证 H5 帧数/轨迹/行事件一致；
- 新增 `line_events_json`：逐行记录运动开始、运动完成、末帧主机时刻、帧号范围、
  帧数，供对账；
- 日志逐行打印“末帧比运动完成早多少 ms”。

### 验证状态

离线 44 场景/203 断言、13 单元测试、smoke 通过。实机复采需要 Andor 相机
重新枚举；当前测试机 SDK 只看到模拟相机，待相机恢复后按原参数复采。

## v1.4.19

飞扫写盘改成“采集时只收进内存，扫描结束后统一落盘”。

### 变化

- `_ScanFrameWriter` 采集时只把帧追加到内存列表，不写 H5/TIFF；
- 采集线程只做裁剪，暗场减法移到写盘阶段；
- 扫描结束后写 H5（飞扫用 lzf 压缩）和异步 TIFF；
- 飞扫预览降到每 20 帧一次（约 5 fps）；
- 实测 15 mm/s、0.5 ms、10.72 ms、axes Group2/Group6、3.2×3.2、step 0.5：
  H5 144 帧（计划 154），7 行分别为 21/21/20/21/20/20/21 帧；
  每行时间 0.219 s，相当于约 10.4 ms/帧。

### 内存

1024² 帧约 2 MB；144 帧约 290 MB。当前版本适合几百帧级飞扫；
更长扫描需要改成顺序 raw 文件或分块落盘。

## v1.4.18

飞扫采集线程不再逐帧发 Qt 信号，也不每帧回读 XPS。

### 变化

- `FlyScanWorker` 直接持有 `_ScanFrameWriter` 队列，帧不再逐帧进入主线程；
- 主线程只每 5 帧收一次预览（约 12 fps），不再参与 H5/TIFF；
- 去掉每帧两次 `motion.get_position()`；飞行位置按梯形速度曲线估算，
  扫描结束后用 `position_trace` 的实际 `stage_x_mm/stage_y_mm` 回填 H5 `/x`、`/y`；
- 帧实际位置以 Gathering 轨迹为准，重建不再使用每帧网络回读的近似值。

### 实测

15 mm/s、0.5 ms、1028 ROI、10.72 ms：

```text
FlyScanWorker + 真实 Andor + XPS
42 帧，帧间隔中位 10.71 ms，平均 10.73 ms，最大 11.95 ms
```

改造前同参数 H5 中位约 31 ms，说明瓶颈确实在 worker 的 Qt 信号/XPS 回读，
不是相机或位移台。

### 验证

离线 44 场景/203 断言、13 单元测试、smoke 通过；飞扫 H5 帧数/轨迹/预览一致。

## v1.4.17

修复关灯后预览延迟数秒才变暗、暗场读到旧帧。

### 变化

- 预览相机帧率从 **30 fps 降到 25 fps**（40 ms），预览线程仍按 30 fps 取帧；
  消费快于生产，队列不会随时间累积，避免预览显示几秒前的画面；
- 采集暗场前先 `flush_image_queue()` 丢掉关灯前的旧帧，再读一帧；
- 手动暗场同样使用 fresh frame。

### 原因

预览线程和相机都在 30 fps 附近，调度抖动会让相机队列慢慢积压；关灯后
队列里仍是亮场旧帧，看起来要过几秒才变暗。相机 25 fps、读取线程 30 fps
后，队列始终能被排空。暗场原先直接 `read_newest_image()`，也可能读到
队列头的旧亮帧；现在先清空再读。

### 验证

实机 1024×1024：预览周期 40 ms，`_read_fresh_camera_frame()` 返回新帧；
离线 44 场景/203 断言、13 单元测试、smoke 通过。

## v1.4.16

飞扫采集路径与写盘解耦。

### 变化

- 飞扫帧不再在主线程写 H5/TIFF：主线程只把帧放进 `_ScanFrameWriter` 队列，
  由独立 QThread 串行写 H5 和扣暗前 TIFF；
- 飞扫 GUI 预览限制到约 **12 fps**，不再逐帧刷新；
- 写盘线程队列 128 帧；H5 每帧 open/write/close 仍在写盘线程内，不占采集/GUI；
- 收尾先排空写盘队列，再写轨迹/元数据，保证 H5 帧数、轨迹、TIFF 一致；
- 点扫描保持原同步写盘 + 异步 TIFF 路径，不受影响。

### 目的

16 ms 高帧率下，主线程的 H5/TIFF IO 会顶满相机缓冲，出现 31 ms 间隔和
mosaic 空洞。把 IO 全部移出采集路径后，相机读取只受 worker 和 USB 限制。

### 验证

离线 44 场景/203 项断言、13 单元测试、smoke 全部通过；飞扫 H5 帧数、
position_trace 长度、TIFF 计数一致。

## v1.4.15

调光时不再被飞扫高帧率拖慢预览。

### 变化

- 飞扫页改帧周期/点“最短”只更新计算和预计帧数，**不再立刻改相机帧率**；
  只有真正开始飞扫时才把 11 ms 等高速周期下发相机；
- 实时预览统一限制在 **30 fps**；启动/恢复预览前先设回 30 fps 并清空相机缓冲，
  避免高帧率留下的旧帧造成刷新延迟；
- 扫描结束恢复预览时同样先回 30 fps。

### 原因

之前改飞扫帧周期会立刻把相机设到 60–90 fps，而预览线程只按 30 fps 取帧，
相机队列越积越多，预览显示的是几帧甚至几十帧前的图；调光时看起来“刷新延迟”。
这些积压帧在飞扫开始前虽然会被 `flush_image_queue()` 清掉，但预览仍然难受，
而且行首更容易读到旧帧。

### 验证

- 实机：相机初始 40 ms；UI 设 11 ms 后仍 40 ms；预览限制后 33.3 ms；
  扫描启动下发后 11.0 ms；
- 离线 44 场景/203 断言、13 单元测试、smoke 通过。

## v1.4.14

降低高帧率飞扫的整帧丢失（16 ms 帧周期下出现大量 31 ms 间隔）。

### 变化

- 逐帧 TIFF 改为**后台写线程 + 队列**：主线程只入队，不再同步写 2 MB TIFF；
  队列满时丢 TIFF，不阻塞采集，收尾时把实际写入/丢弃数写日志和 H5；
- Andor 相机缓冲从 8 提到 **16**，吸收写盘短时抖动；
- 行首同步问题仍是独立问题（相机流水线延迟），没有在本版改动。

### 原因

16 ms 帧周期下，PIL 同步写 2 MB TIFF 经常超过一帧时间，GUI 主线程被占住后
相机 8 个缓冲很快填满，SDK 开始丢帧；日志/轨迹里表现为 16 ms 中夹 31 ms，
H5 帧号仍连续但位置跳 0.8–1.0 mm，mosaic 中间出现空洞。

### 验证

离线 44 场景/203 项断言、13 单元测试、smoke 全部通过；异步 TIFF 的帧数、
暗场、H5/TIFF 帧号仍一一对应。

## v1.4.13

给 H5 增加显式扣暗标记，避免 MATLAB 读取端二次扣暗。

### 背景

`ptycho_load_scan_h5.m` 对 v1 布局默认认为 `/data` 是原始计数；但采集程序
在 `has_dark=True` 时写入的是**已扣暗**数组。H5 原来只有 `has_dark` /
`processing_state`，外部读取端没有稳定字段判断，若再接一份 `dark.tif`
就会扣第二次暗，导致大量像素被夹到 0、重建出现重复/低对比 tile。

### 变化

- H5 根属性新增：
  - `dark_subtracted`：1/0，`/data` 是否已扣暗；
  - `data_semantics`：`dark-subtracted_clipped` 或 `raw`；
- `ptycho_load_scan_h5.m` 已支持 `dark_subtracted` 属性，优先于布局默认；
- 旧数据没有这两个属性，MATLAB 读取时请显式设置 `p.h5_dark_subtracted=1`
  （这些 H5 的 `/data` 已经扣暗）。

## v1.4.12

逐帧 TIFF 改为保存**扣暗前**的原始帧。

### 变化

- H5 `/data`：不变，仍是扣暗、负值截 0 后的数组；
- `raw_data/scan_###.tif`：改为保存**扣暗前、裁剪后**的原始帧，可用于重新扣暗；
- 暗场 `raw_data/dark_session###.tif` / `dark.tif`：不变，仍是原始暗场；
- H5 `tiff_frames_state` 固定写 `"raw"`；`processing_state` 仍描述 H5 数组。

### 原因

此前 worker 先扣暗再 emit，H5 和 TIFF 都写同一份 `img_data`，所以
`scan_027.tif` 与 H5 第 28 帧逐像素相同。现在 worker 同时传出
`raw_for_tiff`，主线程用它写 TIFF，H5 仍写扣暗后的 `img_data`。

### 兼容性

- 旧数据不会被改写：旧目录的 `scan_###.tif` 仍是扣暗后副本；
- 读取端若之前假设 TIFF == H5，需要改为分别读取；
- 逐点扫描和飞扫两条路径都已改；测试快照中
  `tiff_frames_state=raw`，且 TIFF 与 H5 不再相等。

## v1.4.11

修复 1024×1024 高帧率仍只有约 31 fps、实际 48 帧的问题。

### 根因

1. Andor 驱动没有实现 `set_roi()`，所以“硬件 ROI”对 Andor 不生效；
   1024×1024 只是全幅读出后的软件裁剪，全幅 560/16-bit 只有约 31–34 fps；
2. `_apply_frame_rate_cap()` 里有一条过保守的保护：
   `曝光 + 0.02 >= 目标周期` 就不下发帧率。目标 19.1 ms / 11 ms 都被这条
   判断跳过，相机保持 25–30 fps；
3. 飞扫启动时帧周期是在**软件触发**模式下设置的，随后飞扫线程切到连续模式，
   帧率又被重置。

### 修复

- Andor 实现硬件 ROI：`set_roi()` / `get_roi_steps()`，用
  `SensorWidth/SensorHeight` 作全幅坐标，AOI 宽高按 4 px 对齐；
  `info()` 现在返回真实传感器尺寸和 `width/height`；
- 去掉 `+0.02` 的帧率保护，只保留“曝光本身超过目标周期”时才跳过；
- 飞扫启动时先切连续模式，再下发曝光、按连续模式最短帧周期钳位，
  最后下发并核对帧周期。

### 实测

- 1024×1024 硬件 ROI、0.1 ms 曝光、560 MHz：
  - 最短帧周期 **9.73 ms（102.8 fps）**；
  - 设 11 ms 后连续 100 帧中位 **11.03 ms**；
  - 读图 + 两次 XPS 位置读取的飞扫循环中位 **11.01 ms**；
- 全幅 2560×2160、0.1 ms：最短约 **20.23 ms**，设 11 ms 会被相机拒绝并恢复实际值。
- 因此 25 mm/s、3.2 mm、9 行、11 ms 的“约 135 帧”在硬件 ROI 下是可达的。

### 注意

- 硬件 ROI 勾选框保持默认勾选；“相机最短帧周期”提示会按实际 AOI 显示；
- 如果提示显示约 20.2 ms（而不是约 10–11 ms），说明当前仍是全幅读出，
  请检查硬件 ROI 是否勾选、相机是否被其他程序占用；
- 全幅下 11 ms 不可能达到，程序会自动按实际最短值钳位并写日志。

## v1.4.10

修复飞扫“预计帧数远多于实际帧数”：相机实际帧周期与飞扫页设定不一致。

### 现象

2026-12-04 的 5 组飞扫（30/25 mm/s、step 0.4/0.5）计划 22 ms 帧周期，
实际 H5 里 `frame_period_median_measured_ms` 为 **31–32 ms**，因此实际只有
38/45/46/54 帧，而界面预计约 64 帧。

### 原因

- 帧周期原来只在 `spin_fly_period.valueChanged` 时下发相机；
- 参数载入、相机重连、或先设周期后设曝光时，界面显示 22 ms，相机实际仍是
  默认约 30 fps（31–32 ms）；
- `FlyScanWorker` 不会重新下发帧周期，计划却用界面 22 ms 计算，所以预计帧数
  偏多。
- 直接驱动实机验证：曝光 0.1 ms 时 `set_frame_period(0.022)` 可以稳定得到
  45.45 fps / 22.07 ms，不是相机或位移台能力问题。

### 修复

- 飞扫启动时先下发飞扫曝光（帧周期必须大于曝光+读出），再强制调用
  `set_frame_period()`，然后读回实际帧周期；
- 新增 `_verify_fly_period()`：实际值与设定偏差 >5% 时，把飞扫页帧周期改成
  实际值并重算预计帧数，同时日志警告；
- 实际帧周期已确认时日志打印“飞扫帧周期已确认: XX ms”。

### 最短帧周期提示/一键设置

- 飞扫页“帧周期”旁新增 **“最短”** 按钮，下方显示
  `相机最短帧周期: 19.19 ms（最高 52.1 fps）`；
- 按钮会先下发当前飞扫曝光，再按相机 `FrameRate` 上限取最短帧周期
  （向上取到 0.01 ms），然后走正常的帧周期下发/核对流程；
- 改变 ROI、曝光、读出模式后提示自动更新；扫描中按钮禁用；
- 实测 1024×1024、0.1 ms 曝光、560 模式：最短 19.19 ms（52.1 fps），
  一键设置后相机回读 19.2 ms。

### 验证

- 实机：1024×1024、0.1 ms 曝光、22 ms 设定 → 相机回读 22.0 ms，
  100 帧流式周期中位 22.07 ms；
- 离线 44 场景 / 203 断言、13 单元测试、smoke 全部通过。

## v1.4.9

修复 XPS 位移台命令丢失响应时扫描无限挂起的问题。

### 现象

2026-12-03 15:57 的 91 点圆形扫描只写了第 1 帧（H5 `/data` 形状 `(1,1024,1024)`），
之后 7 分钟无日志、无报错；`py-spy` 显示扫描线程卡在：

```
xps.move_by (motion_controller.py:245)
  -> NewportXPS.move_stage
  -> XPS.GroupMoveAbsolute
  -> XPS.__sendAndReceive
  -> socket.recv  (newportxps/XPS_C8_drivers.py:96)
```

此时 Y 轴实际已经到 13.1 mm、状态 Ready，说明运动完成了，但 XPS 的响应
没有回到这一条命令；`newportxps` 把 socket 超时写死为 **3600 s**，所以线程
静默等待，上层拿不到异常。

### 修复

- `motion_controller.xps` 替换 `newportxps` 的 `__sendAndReceive`：
  - 单条 XPS 命令超时从 3600 s 降为 **10 s**；
  - 同一 socket 的命令用锁串行化，避免取消/重启扫描时两个线程读串响应；
  - 超时/连接错误时关闭该 socket，提示用户“断开→重新连接位移台”。
- `start_scan` 不再只等旧 worker 50 ms：最多等 3 s，旧线程仍在跑就拒绝
  新扫描并明确报错，避免新扫描继续抢同一个 XPS socket。
- 新增 `docs/INCIDENT_2026-12-03_xps_hang.md` 记录现场堆栈和恢复方式。

### 验证

- 合成 socket 测试：10 s 后返回 `(-2, timeout after 10s; XPS socket closed)`，
  不再无限等待；
- 正常 XPS 连接/读位置/读加速度仍通过；
- 离线 44 场景、203 断言、13 单元测试、smoke 全部通过。

## v1.4.8

XPS 轴组扩展到 Group5/Group6，适配 Group6 的 IMS300CCHA 高速台。

### 轴组与飞扫

- “轴组 X/Y”下拉框从 Group1–4 扩展到 **Group1–6**；Group6 映射为
  IMS300CCHA 高速台（0–300 mm，最大 200 mm/s、**600 mm/s²**），其余为 MFA
  （25 mm、2.5 mm/s、7.5 mm/s²）。
- 修正加速度读数：`axis_accel()` 原来读 `newportxps` 的 stage 元数据
  `max_accel`（system.ini 的 450），现改为读控制器当前 SGamma 的
  `PositionerSGammaParametersGet`（600）；另加 `axis_max_acceleration()` 读
  `PositionerMaximumVelocityAndAccelerationGet`（600），`axis_max_velocity()`
  也改读控制器上限（200），不再依赖 system.ini 缓存。
- 飞扫位置轨迹的时长估算改用所选轴的真实 `axis_accel`（原来硬编码 7.5），
  高速轴不会再被高估几十倍。
- 飞扫速度上限仍由 `axis_max_velocity` 自动更新；短行程会按
  `v_peak≈sqrt(a·L)` 提示达不到设定速度。
- 未 homed 的轴组（`Not referenced`）仍拒绝连接、不会自动回零；Group6 当前
  `Ready`，但 Group1–3 未 homed，GUI 选 Group6 + Group1 连接会明确报错。

### 实机验证（2026-12-03，Group6）

- 最大速度/加速度/行程读取：200 mm/s、600 mm/s²、0–300 mm；
- 速度设置 20/50/100/200 mm/s 回读正确；
- 0.5 mm 小行程 + 0.2 mm 异步移动 + 3 mm@50 mm/s 均正常，位置回到 8.000 mm；
- `/position_trace`（XPS Gathering，divisor=5）约 **1.96–2.00 kHz**，
  短测 811/1013 点，未截断；
- 详见 `docs/XPS_GROUP6_TEST_2026-12-03.md`。

## v1.4.7

新增 Andor 560 MHz 读出模式切换。

### 560 MHz 的正确入口

- 实机确认：560 MHz 不是 `PixelReadoutRate` 的枚举值（SDK 只列
  10/100/200/280 MHz），而是 **`PixelReadoutRateMapper`** 的两个模式：
  `200 MHz - lowest noise`（默认）与 `560 MHz - fastest readout`。SOLIS 的
  “560 MHz - fastest readout”下拉就是后者。
- 驱动新增 `readout_modes()`、`get_readout_mode()`、`set_readout_mode()`；
  原 `readout_rates()/set_readout_rate()` 保留作底层枚举/兼容。
- “3. 相机参数 → 读出速率”改为按 mapper 填充，选 560 后保持 16-bit：
  实机回读 `BitDepth=16 Bit`，`PixelReadoutRate=280 MHz`，`ReadoutTime` 约
  9.5–10 ms（200 模式约 26–27 ms）。

### 其他

- 切换时停/起采集，重新应用 16-bit 档，同步界面位深/饱和度；扫描中禁止切换，
  扫描结束自动恢复可用。
- H5 根属性新增 `camera_readout_mode`（如 `560 MHz - fastest readout`）；
  `camera_readout_rate` 记录实际 `PixelReadoutRate`（如 `280 MHz`）。
- 相机断开、重新打开、切换快门后都会刷新下拉框。

### 实测（2026-12-02，Zyla 5.5 SN VSC-07377）

- 最低曝光：200 模式 25.41 µs，560 模式 9.24 µs；16/12-bit 相同。
- 1024²：560 模式帧周期约 19.1 ms（52.4 fps），200 模式约 52.3 ms（19.1 fps）。
- 2048²：560 模式实测约 22.6–22.8 ms（43.8–44.3 fps），200 模式约 54.6–54.8 ms。
- 全幅 2560×2160：560 模式约 29.3–29.9 ms（33.4–34.1 fps，受 USB3 吞吐限制），
  200 模式约 54.5–55.3 ms（18.1–18.4 fps）。
- 详见 `docs/ANDOR_READOUT_2026-12-02.md`。

### 验证

- `readout_rate_switch` 场景：下拉包含 560/200 模式，560 保持 16-bit，
  200 切回低噪声，H5 写入 `camera_readout_mode`/`camera_readout_rate`。
- 离线场景 44 个、断言 203 项全部通过。

## v1.4.6

处理飞扫短曝光下的 NaN 诊断量与相机断电导致的 SDK 崩溃说明。

### 飞扫窗口统计的 NaN

- `median_speed`、`spacing_all` 改为先过滤非有限值再取中位数：曝光窗内轨迹样本
  不足（每帧 <2 点）时不再触发 `Mean of empty slice` / `All-NaN slice` 等
  RuntimeWarning，结果仍为 NaN。
- `/position_trace` 新增 `window_stats_valid_frames`（有效帧数）与
  `window_stats_note`（不可用原因：窗口样本不足，可增大曝光或提高轨迹采样率）；
  根属性同步写 `fly_trace_window_stats_frames`、`fly_trace_window_stats_note`。
- 25 µs 曝光 + 2 kHz 轨迹时，每帧曝光窗平均不到 1 个采样点，`median_window_*`
  全为 NaN 属于预期；这些是诊断量，不影响 `/data`、`/x`、`/y`。

### 相机断电提示

- 相机打开成功后日志提示：“实时预览/采集期间不要直接给相机断电；需要断电请先点
  ‘断开相机’”。本次实测的退出是 `atdevregcam.dll` 的 0xC0000005 访问冲突
  （Windows 事件日志确认），不是 Python 异常，程序内无法捕获。

### 验证

- 新增 `tests/test_position_trace_nan.py`：25 µs 与 5 ms 两种曝光，前者安静返回 NaN
  并给出原因，后者统计量有效且无警告。
- 离线 H5 场景 43 个、断言 199 项仍全部通过。

## v1.4.5

按复审（20261201-03 第五轮）修复追加预检与登记之间的身份不一致。

### 预检身份随句柄返回

- `_validate_append_target()` 打开 H5 后立即对**该句柄**取身份（`fstat`），
  并随校验结果返回 `file_key`；取不到身份则拒绝追加。
- `_prepare_scan_target()` 直接登记返回的 `file_key`，不再在关闭校验句柄后
  按路径重新 `stat`——消除了“校验的是一份、登记的是另一份”的窗口。
- 追加首帧仍用 `r+` 打开后按句柄核验，与预检返回的身份比较；不符即拒绝。

### 验证

- 新增 `race_precheck_swap`：预检通过后换入同帧数、不同 ROI 偏移的 H5；
  替换文件 SHA-256 不变、帧数仍 5、状态与 `marker` 保留。
- 离线场景 43 个、断言 199 项全部通过。

## v1.4.4

按复审（20261201-03 第四轮）修复身份检查与打开之间的竞态，以及二次拆分偏移。

### 句柄级文件身份

- 逐帧写入改为**先打开、再核验该句柄的身份**（`os.fstat(f.id.get_vfd_handle())`），
  并用同一个句柄写入；不再依赖“先 stat 路径、再 open”的检查，消除了中间被替换的
  窗口。
- 新建首帧用 `x`；追加首帧和后续帧用 `r+`，打开后句柄身份不符立即关闭并拒绝写入。
- 轨迹写入与收尾同样先打开 `r+`、核对句柄身份后再写；`_committed_frames` 也按句柄
  核对，身份不符返回 0。
- 回归覆盖：路径检查被伪造成通过后替换文件（新建/追加）、轨迹写入前替换、收尾前
  替换；替换文件字节与状态均保持不变。

### 二次拆分的 `frame_id_offset`

- `frame_id_offset` 改为副本实际保留的第一个 `frame_id`，不再用分段下标；
  副本再次拆分后偏移仍与 `/frame_id`、轨迹 `frame_idx` 对齐。

### 验证

- 离线场景 42 个、断言 198 项全部通过。

## v1.4.3

按复审（20261201-03 第三轮）修复首帧后的目标替换与拆分副本轨迹串段。

### 后续帧的文件身份

- 新建首帧用 `x` 独占创建；追加首帧用 `r+` 打开既有文件（不会凭空新建）。
- 此后每一帧打开前都核对文件身份（卷号 + 文件索引），并统一用 `r+`：
  首帧提交后目标被替换/移走时，后续帧直接失败，不会写进替换文件，也不会在
  目标被移走时新建只有部分数据集的残缺 H5。
- 收尾/轨迹的身份核对保留；此时写入已不会发生。

### 拆分副本的轨迹帧号与覆盖状态

- 轨迹按副本实际保留的 `frame_id` 集合筛选 `frame_idx`，不再用文件位置区间；
  对副本再次拆分时不会把另一段的轨迹串进来。
- 根属性 `fly_trace_covers_frames` 改为“获得轨迹映射的帧集合是否覆盖副本全部帧”，
  并新增 `fly_trace_frames_with_trace`；组内同步 `frames_with_trace`/`covers_all_frames`。
- 采样数与 `frame_index_base` 仍按副本内容重算。

### 验证

- 离线场景 38 个、断言 192 项全部通过。

## v1.4.2

按复审（20261201-03 第二轮）修复追加写入与飞扫帧号的剩余问题。

### 追加目标身份与归属

- 追加校验通过时登记文件身份（卷号 + 文件索引）；首帧写入前再核对，目标被替换/
  重建则拒绝写入，**不登记归属**，收尾与轨迹都不会碰替换后的文件。
- 收尾与轨迹写入前也核对身份；文件在写入过程中被换掉时放弃写入并记录原因。
- 复现场景：5 帧目标校验后换成 6 帧文件 → 首次追加拒绝，替换文件 SHA-256 不变、
  原 `scan_status=completed` 保留。

### 单帧失败后的帧号一致性

- 首帧写盘失败即停止采集（`worker.stop()`），后续帧不再提交；
  不再出现“采集了 0/2、H5 只有 0/1、TIFF 是 scan_000/scan_002”的错位。
- 有失败计数时 `_write_scan_to_h5` 直接拒绝后续帧，TIFF 只在 H5 提交成功后写。

### 追加前的几何与标定校验

- 增加实际硬件 ROI（`hw_roi_size`/`hw_roi_offset`/`sw_crop_offset`/`roi_steps`）
  与物面标定（`object_pixel_size_um`）校验；软件偏移相同、硬件 ROI 或物面采样
  不同也会拒绝。
- 会话记录保存本段硬件 ROI、物面标定与台面绝对原点
  （`stage_origin_x_mm`/`stage_origin_y_mm`）。

### 拆分工具轨迹元数据

- 源轨迹缺 `frame_idx`、区间内无采样或本身无轨迹时，不生成轨迹组，
  根属性 `fly_trace_available=0`、`fly_trace_samples=0` 并写明原因；
- 有轨迹时按副本实际内容重算 `fly_trace_samples`/`frame_max_idx`/`covers_frames`，
  组内 `available`/`n_samples` 同步更新，不再保留源文件的 50 个采样计数。

### 验证

- 离线场景 33 个、断言 187 项全部通过。

## v1.4.1

按复审（20261201-03）修复三处数据完整性问题。

### 目标文件归属

- 新增 `_session_owns_file`：只有本会话用独占创建成功、或追加打开并通过预检的文件，
  才允许写收尾元数据、`/position_trace` 和逐帧 TIFF。
- 目标文件在启动检查后被抢占时：写入失败、收尾**完全不打开**该文件（字节不变、
  原有 `scan_status` 不被改写），也不产生新的 TIFF。
- TIFF 改为在 H5 写成功之后才写；H5 没提交的帧不会留下 TIFF。

### 半帧失败回滚

- `_append_frame` 把五个帧级数组的写入包成一个提交点：任一数组失败就一起回滚到
  写入前长度，不再出现 `/data` 比 `/y`、`/frame_id` 长。
- 首帧建数据集失败时删除半成品节点。
- 收尾若发现长度仍不一致，统一截断到共同完整前缀，记 `repaired_prefix=true`，
  并按前缀帧数报告；`scan_error` 写明“已截断到 N 帧完整前缀”。
- 轨迹写入接受 `max_frames`：超出已提交帧的采样标 `frame_idx=-1` 并记
  `truncated`；帧级轨迹数组按文件全长对齐（前置会话补 NaN）。

### 追加参数校验

- 追加前除 ROI 尺寸外，还核对 ROI **偏移**、`position_axis_mapping`、坐标原点/
  坐标系、`camera_pixel_size_um`、`fly_calc_pixel_size_um`、`processing_state`、
  `has_dark`；任一项存在且不同即拒绝，提示新建目录。
- 允许变化的曝光、波长写入各自会话（`exposure_ms`、`wavelength_nm`）。
- 会话记录新增 `roi_w`/`roi_h`/`offset_x`/`offset_y`/`position_axis_mapping`/
  `position_origin`/`position_coordinate_frame`/`camera_pixel_size_um`/
  `fly_calc_pixel_size_um`/`processing_state`。

### 拆分工具

- 默认预览不写文件；副本默认**独占创建**，`--overwrite` 才覆盖。
- 轨迹随副本复制并按区间过滤，更新 `frame_index_base`/`truncated`；
  无轨迹或无采样时把根属性 `fly_trace_available` 置 0 并写明原因。
- 会话记录按副本重算区间，跨边界标 `split_partial`。

### 文档与时间

- 所有 `*_utc` 改为 UTC（`+00:00`）ISO-8601。
- 字段表补 `scan_status=write_failed`、`repaired_prefix`、追加校验与会话新增属性。
- 离线场景 28 个、断言 180 项全部通过。

## v1.4.0

按复审意见（P1/P2）加强写盘保护与会话可追溯性。布局仍是 `/data`、`/x`、`/y`
加根属性，新增 `/sessions` 与若干增量字段。

### 写盘保护

- **覆写不再删目录**：目录确认只做路径检查；覆写/追加询问移到最终确认之后。
  覆写改为把旧目录改名为 `<name>__backup_<时间>`（同卷），失败时退到目录内
  `_backup_<时间>/`，仍失败则中止且不动旧数据。
- **新建独占创建**：本次会话第一次写盘用 `h5py` 模式 `x`；目标文件若在启动检查后
  出现，写入失败并标 `write_failed`，不会静默追加。
- **追加先校验**：`/data` 必须三维、uint16、可扩展、按帧分块，ROI 尺寸一致，
  `/x`、`/y`（以及已有 `/frame_id`、`/frame_time_s`）长度一致；手动单帧文件拒绝追加；
  已有非空飞扫轨迹时拒绝追加飞扫，提示改用新目录。
- **写盘结果进入收尾**：写帧失败会计数，收尾核对 `data/x/y/frame_id/frame_time_s`
  五个节点是否齐全、长度是否一致；`completed` 只给“写完且一致”，否则标
  `aborted` / `write_failed`，`scan_error` 写真实原因，并只报告实际写成功的前缀帧数。

### 会话记录

- 新增 `/sessions/session_NNN`：`[start_frame,end_frame)`、`frames`、`status`、
  `acquisition_mode`、`frame_time_source`、`exposure_ms`、`dark_source`、
  `dark_tiff_path`、`tiff_first_frame`/`tiff_count`、`trace_available`/
  `trace_frame_base`、`created_utc`/`finished_utc`。
- 旧文件首次追加时先补一段 `legacy_unknown`（边界可知、时刻 NaN）。
- 保留 `append_sessions`、`appended_from_frame`（指向最后一段），旧代码仍可读。
- TIFF 改为按文件内全局帧号命名（`scan_005.tif`…），追加不覆盖历史；
  暗场按会话命名（`dark_session001.tif`），第一段会话另写 `dark.tif` 兼容旧脚本。
- `/position_trace` 的 `frame_idx` 统一为文件内全局帧号，记录 `frame_index_scope`、
  `frame_index_base`。

### 帧时刻

- worker 读到帧时取 `time.perf_counter()` 并随信号传给主线程，`/frame_time_s`
  记录该时刻（`frame_time_source=host_read`），不再受显示/TIFF/H5 写盘延迟影响；
  旧调用回退写盘时刻时标 `write_side`。
- 新写的 `*_utc` 使用带时区偏移的 ISO-8601；历史无时区文本保持原样。

### 拆分工具

- `app/tools/split_appended_scan.py` 默认只打印候选区间预览（含原点命中、已有会话、
  `appended_from_frame`），不写文件；用 `--boundaries 0,5,9` 或
  `--frames-per-scan N` 确认后才生成副本，副本重算帧数/长度状态并保留全局帧号。

### 验证与文档

- 离线场景 20 个、断言 166 项全部通过（覆写取消、备份被占用、目标文件抢占、
  写盘失败、节点缺失、连续两次追加、飞扫追加与冲突、ROI 不一致、写盘延迟等）。
- 更新 `docs/H5_FIELDS_ACQUISITION.md`；新增
  `docs/VERIFICATION_2026-12-01.md`；样例见 `samples/`。

## v1.3.1

### 修复：选“覆写”却变成“追加”

现象：目录里已有 `scandata.h5` 时选择覆写，偶尔提示文件被占用，采集仍然开始，
新数据被追加到旧文件（例如 `data/261130_usaf_anodor/scandata.h5` 里出现
273 帧 = 3 次 91 帧扫描；每次扫描的 `/x`、`/y` 都从 0 重新开始）。

原因：`confirm_directory()` 用 `shutil.rmtree()` 删除旧目录，异常只写一行日志就
继续；随后 `_write_scan_to_h5()` 发现文件还在，按“追加”分支写入。文件被
MATLAB/HDFView/其他脚本打开、或杀毒软件短暂占用时就会触发。

修复：

- 删除失败时弹出“无法覆写目录”，指明具体被占用的文件，可**重试**或**取消**；
  取消则整次采集不启动，绝不静默降级为追加；
- 删除前先探测 `scandata.h5` 可写性；清只读属性后删除，并对短暂占用重试 3 次；
- 采集开始前再检查一次目标文件：确认覆写后文件仍存在就中止（写盘前兜底）；
- 用户**明确选“追加”**时保留原行为，并写入 `append_sessions`、
  `last_append_utc`、`appended_from_frame`，事后能看出文件被追加过。

### 新增：拆分被追加写坏的数据

`app/tools/split_appended_scan.py`：按 `/x`、`/y` 回到原点把一份混合文件切成
多个 `scandata_sessionN.h5`（只读源文件，另存副本），并写 `split_report.json`。
已用 `data/261130_usaf_anodor` 验证：273 帧 → 3×91 帧。

### 验证

离线夹具新增 4 个覆写/追加场景（占用时取消、正常覆写、显式追加、写盘前兜底），
场景总数 12、断言 145 项全部通过。

## v1.3.0

按交接文档（`docs/reference/TASK.md`、`hdf5_files.md`）完善 H5 数据语义。**布局不变**：
仍是 `/data`、`/x`、`/y` 加根属性，新增内容全部是增量字段，旧读取端不受影响。
完整字段表见 [docs/H5_FIELDS_ACQUISITION.md](docs/H5_FIELDS_ACQUISITION.md)。

### 单位与参数来源

- 新增 `software_version`、`acquisition_mode`（逐点/飞扫/手动单帧）、`intensity_axes`、
  `intensity_unit`、`wavelength_unit`、`exposure_time_unit`、`frame_time_unit` 等，
  不再需要按版本猜单位。
- 像元拆成三个概念并带来源：相机物理像元 `camera_pixel_size_um`（来源记在
  `camera_pixel_size_source`）、飞扫计算像元 `fly_calc_pixel_size_um`（来源
  `gui_fly_pixel_setting`）、可选物面标定 `object_pixel_size_um`（飞扫页新增输入框，
  留空则不写，不用 0 冒充未知）。
- 旧字段 `pixel_size`、`pixel_size_um`、`wavelength`、`exposure_time` 原样保留，
  由 `legacy_pixel_size_note` 说明含义。

### 处理状态

- 新增 `processing_state`：按实际执行分支写 `raw` 或 `dark_subtracted_clipped`，
  同时记录 `processing_state_source`、`dark_source`（本次采集/复用会话/无）、
  `dark_shape`、`dark_tiff_path`。
- 修复手动单帧 `has_dark` 读取扫描暗场变量的问题：现在取本分支实际使用的 `cmi_dark`，
  没有暗场时按未扣暗处理，不再对 `None` 做减法。
- TIFF 处理阶段单独记录：`tiff_frames_enabled`、`tiff_frames_state`、
  `tiff_frame_count`；手动单帧保留扣暗前 `raw_data/scandata.tif` 并记录路径与阶段。
- 手动单帧不再覆盖同目录的扫描文件：已有三维 `/data` 时改存 `scandata_manual.h5`。

### 位置、时间与写盘状态

- 新增 `/frame_id`（int64，0…K-1，与写盘帧一一对应）和 `/frame_time_s`
  （主机单调时钟，相对扫描起点）。
- `/x`、`/y` 明确 `position_unit=mm`、`position_origin=first_frame`、
  `position_coordinate_frame=logical_scan_xy`、`position_axis_mapping`；
  另记台面绝对原点 `stage_origin_x_mm`、`stage_origin_y_mm`。
- 飞扫：根属性记录 `fly_trace_available` / `fly_trace_reason` / `fly_trace_source` /
  `fly_trace_time_base` / `fly_frame_position_source` / `fly_trace_covers_frames`，
  区分计划（`*_plan`、`fly_planned_frames`）、实测（`*_measured`、`fly_actual_frames`）
  与插值（`trace_interp`）；轨迹不可用时仍写空组并保留原因。
- 收尾核对 `data/x/y/frame_id/frame_time_s` 长度，写 `scan_status`
  （`in_progress`/`completed`/`aborted`）、`scan_error`、`frame_count`、
  `frame_count_expected`、`length_check`、`scan_finished_utc`、`scan_duration_s`。
- 向旧文件追加时自动补 `/frame_id`、`/frame_time_s`，旧帧时刻填 NaN（未知）。

### 存储

- 新增“同时保存逐帧 TIFF”开关（默认开，保持旧行为）：关掉后逐帧 TIFF 不再产生，
  暗场 TIFF 与手动单帧的扣暗前 TIFF 仍保存。
- `/data` 仍为 uint16、按帧分块、gzip + shuffle 无损压缩；手动单帧也改为无损压缩。

### 验证与文档

- 新增离线夹具 `tests/sim/`（假相机 + 假位移台），用真实采集代码路径跑逐点、飞扫、
  手动单帧、中断、轨迹缺失/可用、旧文件追加共 8 个场景；`tests/verify_samples.py`
  执行 140 项断言全部通过。样例在 `samples/`，结果见
  [docs/VERIFICATION_2026-11-29.md](docs/VERIFICATION_2026-11-29.md)。
- 新增 `docs/H5_FIELDS_ACQUISITION.md`（字段清单与兼容性说明），
  `app/README.md` 补充新字段与开关说明。

## v1.2.0

### 相机

- **Andor 默认 16-bit 读出**：Zyla 的位深由增益档 `SimplePreAmpGainControl` 决定，
  以前只设 `PixelEncoding=Mono16` 时 ADC 仍是 12 bit（`BitDepth` 回读 12、饱和值 4095）。
  现在打开相机即选 `16-bit (low noise & high well capacity)`，切「全局/卷帘」后也会重新选回；
  没有 16-bit 档的机型打印提示后按实际位深运行。饱和值随之变为 65535。
- **回读相机型号**：`CameraModel` / `CameraName` / `CameraFamily` / `FirmwareVersion`
  作为 `AndorCamera.camera_model` 等属性，初始化日志与“相机就绪”日志都会显示型号；
  `info()` 汇总型号、SN、传感器、像元、位深、快门、固件、读出档。
- **像元按型号自动获取**：新增 `app/pixel_size_table.py` 与 `app/pixel_sizes.json`。
  Andor 用 `CameraModel`、PCO 先用传感器尺寸再用 `description.type` 查表；查不到时界面
  弹窗询问一次，写回 json 后下次自动匹配。未知型号不再静默按 6.5 / 2.5 µm 计算。
  文件可用 `ACQ_PIXEL_SIZE_FILE` 指定；损坏或不可写时回退到内置表 / `%LOCALAPPDATA%`。

### 位移台 / 配置

- 界面默认轴组改为 `Group1` / `Group2`（原来 `Group3` / `Group4`），`main.py` 兜底同步；
  `motion_controller` 的 `__main__` 示例也改成 Group1/2。
- XPS 连接参数改为读环境变量：`XPS_IP`（默认 Newport 出厂 `192.168.0.254`）、
  `XPS_USER` / `XPS_PASSWORD`；异步连接复用同一账号，不再写死 Administrator。
- “末就绪轴不自动 home”的行为保留；相关注释去掉机型专属说法。

### 部署脚本

- `deploy/install_env.ps1`：原版把 `numpy 2.4.6`、`pyqt 6.12.0` 等交给 conda 解析，
  实际解不出环境（conda 的 `pyqt` 是 PyQt5，且这批固定版本只在 pip 上齐全）。
  改为 **conda 只装 `python=3.11.18` + `pip`，其余依赖走 pip**；固定版本失败自动去掉
  版本号重试；`vendor` 离线 pco wheel 缺席时改从 PyPI 装 `pco==2.6.0`。
- `deploy/start.bat`：原版 `where conda` 后直接 `conda activate`，且退路只找 `miniconda3`；
  改为用 `conda env list` / `conda info --base` 定位环境并用环境内 `python.exe` 启动。
- `deploy/smoke_test.py`：`--hardware` 原来连接 PCO + `Group3/Group4`，改为**只读**检查
  XPS 轴组状态（不初始化、不移动）并抓一帧 Andor 图像；轴组可用 `ACQ_AXIS_X/Y` 覆盖。

### 文档

- `app/README.md`：补全 H5 根属性（含 `fly_pixel_size_um`、`stage_accel_mm_s2`、
  ROI 几何四项）与 `/position_trace` 全部数据集/属性；新增“像元大小”一节；
  修正 Andor 读出、XPS 默认 IP 等描述。
- 新增根 `README.md`、`docs/`（部署、硬件、排障、部署记录模板）、`tests/`。

## v1.1

- XPS 轴组选择（Group1–Group4 任选两个作为 X/Y，一次扫描只用这两个）
- 软硬结合 ROI：硬件按相机步长裁剪，残余偏移/尺寸由软件补齐，Offset/Size 按 1 px 生效
- 相机/位移台“断开”与重连：换轴组、相机断电、换相机均无需重启程序
- PCO 像元按传感器自动识别（panda 4.2 2048²→6.5 µm；panda 26 5120²→2.5 µm）
- 连接未就绪的 XPS 轴组时不再自动 home，避免缺润滑轴长距离运动
- 部署脚本修复：PowerShell 5.1 编码/stderr 误判、Anaconda ToS、requests 依赖
- 高频位置轨迹 `/position_trace`（XPS Gathering，约 2 kHz）
- PCO 硬件时间戳（timestamp bcd，不烧录叠加）
- H5 gzip4 + shuffle，`/data`、`/x`、`/y`、`/position_trace`，以及 ROI 几何属性

## v1.0

- 首版：点扫 / 飞扫、暗场、TIF 与 HDF5 落盘、PCO 与 Newport XPS 支持
