# 验证记录：写盘保护、会话记录与旧数据拆分（v1.4.0）

日期：2026-12-01
范围：`app/main.py`（写盘/收尾/会话）、`app/tools/split_appended_scan.py`、`tests/sim/`
方法：Qt 离屏后端 + 离线夹具（假相机/假位移台）驱动真实采集代码路径，**未接触硬件**。

## 1. 验证方式

- `tests/sim/fake_devices.py` 提供 160×120 假相机（可调帧间隔）与瞬时/匀速假位移台。
- `tests/sim/run_scenarios.py` 创建真实 `LogicWindow`，调用 `start_scan()`、
  `start_fly_scan()`、`on_manual_save()`；弹窗按场景应答（暗场、覆写/追加/取消、
  错误框），matplotlib 预览替换为打桩。
- 写盘失败用“第 3 帧起抛错”模拟；节点缺失用收尾前删除 `/frame_id` 模拟；
  目标文件抢占用“启动检查后再创建 H5”模拟；附件占用用同进程文件句柄模拟
  Windows 删除/覆盖失败。
- 产物写入 `samples/<场景>/`，`tests/verify_samples.py` 逐项断言 **169 项**，全部通过。

复现：

```powershell
cd acquisition_app_v1.4.0
python tests\sim\run_scenarios.py     # 22 个场景 + 拆分演示
python tests\verify_samples.py        # 169 项断言
python -m unittest discover -s tests  # 像元表单元测试
python deploy\smoke_test.py           # 依赖 + 离屏 GUI 自检
```

## 2. 场景与结果

| 场景 | 覆盖点 | 结果 |
|---|---|---|
| `point_dark_on_tiff_on` | 逐点、扣暗、逐帧 TIFF | 4 帧，`completed`，TIFF `scan_000..003`，暗场 `dark_session001.tif`+`dark.tif` |
| `point_reuse_dark_tiff_off` | 复用暗场、无 TIFF | 4 帧，`dark_source=reused_session` |
| `point_aborted` | 中途停止 | 2/4 帧，`aborted` |
| `fly_trace_missing` | 飞扫无轨迹 | `fly_trace_available=0` + 原因 |
| `fly_trace_available` | 飞扫有轨迹 | 轨迹 `frame_idx` 全局，`frame_index_scope=file` |
| `manual_cmi_dark` / `manual_cmi_no_dark` | 手动单帧 | 二维 `/data`，无 `/sessions`，扣暗前 TIFF 保留 |
| `legacy_append` | 旧文件（无 frame_id）追加 | 补 `frame_id=[0,1]`，旧帧时刻 NaN，旧帧记为 `legacy_unknown` |
| `overwrite_cancel` | 写入方式选“取消” | 采集不启动，旧文件仍 5 帧 |
| `backup_locked` | 旧 H5 被占用时选择覆写 | 备份失败 → 不采集，旧文件 5 帧，无备份残留 |
| `overwrite_ok` | 覆写 | 旧目录备份 5 帧；新文件 4 帧，1 段会话 |
| `append_explicit` | 明确追加一次 | 5+4=9 帧，2 段会话，TIFF `scan_005..008` |
| `append_twice` | 连续两次追加 | 5+4+4=13 帧，3 段会话，区间连续 |
| `append_fly` | 逐点文件后追加飞扫 | 5+11 帧；轨迹 `frame_index_base=5`，`frame_idx>=5` |
| `append_fly_conflict` | 已有轨迹再追加飞扫 | 写入前拒绝，文件不变 |
| `append_roi_mismatch` | ROI 与文件不一致 | 写入前拒绝，文件不变 |
| `append_manual_2d` | 手动单帧文件追加 | 写入前拒绝，仍为二维 |
| `target_appears` | 启动检查后目标 H5 出现 | 独占创建失败，`write_failed`，旧文件未动 |
| `write_failure` | 第 3 帧起写盘失败 | 保留前 2 帧，`write_failed`，`scan_error` 为真实错误 |
| `missing_node` | 收尾前删除 `/frame_id` | `aborted`，`missing_nodes=frame_id`，`length_check=mismatch` |
| `frame_time_delay` | 每帧写盘人为延迟 0.25 s | 帧间隔仍约 0.035 s（来自 worker 读帧），`host_read` |
| `tiff_locked` | 逐帧 TIFF 被占用 | TIFF 该帧失败仅警告，H5 仍 4 帧 `completed` |

## 3. 关键断言（节选）

- **覆写保护**：旧数据备份帧数=5；取消/占用/不兼容时 `worker` 不启动、旧文件帧数不变。
- **独占创建**：新建模式目标已存在时 `write_ok=False`，`scan_status=write_failed`，
  旧文件帧数不变。
- **会话**：`[start,end)` 连续覆盖全部帧；每段 `frames=end-start`；每段首帧 `/x=/y=0`；
  旧段 `status=legacy_unknown` 且时刻为 NaN；新段时刻有限且单调。
- **帧号**：`/frame_id` 为 0…K-1 全局连续；拆分副本保留源全局帧号。
- **失败收尾**：`write_failed` 时 `write_failures>0`、`scan_error` 是写盘错误而非
  “采集完成”；`aborted` 时 `missing_nodes` 指出缺失节点。
- **附件**：TIFF 全局帧号命名；暗场按会话命名；`position_trace.frame_idx` 带
  `frame_index_scope=file` 与 `frame_index_base`。
- **拆分**：`append_explicit` 的 9 帧按 `[0,5)`、`[5,9)` 拆成 5+4，像素、`/x`、`/y`、
  `frame_id` 与源文件逐帧一致；预览默认不写文件。

## 4. 离线夹具 vs 实机

| 项 | 验证方式 |
|---|---|
| 相机读帧/ROI/暗场/飞扫时序 | 离线夹具（假相机、假位移台） |
| 写盘失败、节点缺失、目标抢占、附件占用 | 离线注入（抛错/删节点/锁文件） |
| 覆写备份、取消、追加校验 | 离线夹具 + 临时目录 |
| 真实 Andor/PCO 相机、真实 XPS Gathering 轨迹 | **未验证**（本轮无硬件） |
| 真实 MATLAB/HDFView 占用 | **未验证**（用同进程文件句柄模拟） |
| 磁盘写满、超大文件、长时间运行 | **未验证** |

## 5. 未覆盖 / 限制

- 真实 XPS `xps_gathering` 采样、SDK 时间戳分支、`truncated` 情况未跑；
  飞扫轨迹仍用合成桩。
- 真实相机 12/16-bit 数据、PCO 硬件时间戳进入 `frame_time_src` 的路径未跑。
- MATLAB 实机读取未验证；按 `h5read`/`h5readatt` 语义与旧读取端模拟检查。
- 备份采用同卷改名；跨卷目录、网络盘上的行为未验证。
- 写盘中途进程崩溃（HDF5 文件截断）未验证；现有收尾只能处理“节点缺失/长度不一致”。
- 拆分工具依赖“每段扫描从原点开始”或用户给定边界；若未来坐标改为绝对坐标，
  需要会话记录里的 `start_frame` 才能拆。
