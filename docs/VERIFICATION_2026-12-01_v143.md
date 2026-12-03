# 验证记录：首帧后目标替换与拆分轨迹串段（v1.4.3）

日期：2026-12-01
范围：`app/main.py`（逐帧打开/身份）、`app/tools/split_appended_scan.py`、`tests/sim/`
方法：Qt 离屏 + 离线夹具驱动真实采集代码路径；**未接触硬件**。

## 1. 复审问题与修复结果

| 复审问题 | 复现方式 | 修复后结果 |
|---|---|---|
| 首帧成功后替换目标，后续帧仍写入 | 首帧提交后把 H5 换成 5 帧文件（新建）或 6 帧文件（追加） | 后续帧因身份不符直接失败；替换文件帧数/字节/`marker`/`scan_status` 全部不变，`write_failed` |
| 首帧后把目标移走，写入创建残缺 H5 | 首帧提交后 `os.replace` 移走文件 | 后续帧用 `r+` 打开失败；目标路径不存在，没有新建残缺文件；移走的文件保留首帧 |
| 副本再拆分串轨迹帧号 | 飞扫文件拆成两段，再拆第二段 | 副本 `frame_id` 5–9，轨迹 `frame_idx` 也是 5–9，不再出现 5–9 对 8–14 的错位 |
| 只有部分帧有轨迹却标 covers=1 | 10 帧副本只有帧 5 有轨迹 | `fly_trace_available=1` 但 `fly_trace_covers_frames=0`，`fly_trace_frames_with_trace=1` |

## 2. 场景与断言

新增 5 个场景，总计 **38 个场景、192 项断言**，全部通过：

| 场景 | 结果 |
|---|---|
| `replace_after_first_new` | 替换文件 5 帧、`marker=replacement`、字节不变 |
| `replace_after_first_append` | 替换文件 6 帧、`marker=replacement-append`、字节不变 |
| `remove_after_first` | 目标路径不存在、移走的文件保留 1 帧 |
| `resplit_copy_trace` | 副本 `frame_id` 5–9，轨迹 `frame_idx` 5–9，covers=1 |
| `split_coverage_partial` | available=1、covers=0、frames_with_trace=1 |

原有场景保持通过：追加 9/13 帧、飞扫追加、覆写备份、目标抢占、半帧回滚、
收尾修复、写盘延迟、拆分独占创建等。

## 3. 关键断言

- 后续帧只以 `r+` 打开既有文件，并在打开前核对 `(st_dev, st_ino)`；
- 替换/移走后不再产生任何写入，替换文件 SHA-256 不变；
- 拆分轨迹筛选使用 `frame_id[a:b]` 集合，覆盖状态用 `mapped ∩ frame_ids` 判断；
- 组属性 `frames_with_trace`、`covers_all_frames` 与根属性一致。

## 4. 未覆盖

- 真实相机/XPS、真实 MATLAB/HDFView 占用、满盘、网络盘、崩溃截断；
- 文件身份使用 `(st_dev, st_ino)`，在某些网络文件系统上索引可能不可靠；
- 拆分轨迹仅按 `frame_idx` 集合筛选，未处理源轨迹 `frame_idx` 部分缺失的逐采样修复。
