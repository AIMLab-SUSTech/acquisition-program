# 验证记录：句柄级身份与二次拆分偏移（v1.4.4）

日期：2026-12-01
范围：`app/main.py`（逐帧/轨迹/收尾身份）、`app/tools/split_appended_scan.py`、`tests/sim/`
方法：Qt 离屏 + 离线夹具驱动真实采集代码路径；**未接触硬件**。

## 1. 复审问题与修复结果

| 复审问题 | 复现方式 | 修复后结果 |
|---|---|---|
| 身份检查与 open 之间被替换，下一帧仍写替换文件 | 路径检查伪装通过后替换目标（新建 5 帧 / 追加 6 帧） | 打开后按句柄 `fstat` 识别替换，立即关闭拒绝；替换文件帧数、字节、`marker`、`scan_status` 均不变 |
| 轨迹/收尾同样有竞态 | 替换后直接调用轨迹写入、收尾 | 句柄身份不符，跳过写入；替换文件字节不变 |
| 二次拆分 `frame_id_offset` 写成局部下标 | 副本 `frame_id` 为 4–8，再次拆分 | `frame_id_offset=4`（副本首个真实帧号），与 `/frame_id`、轨迹 `frame_idx` 对齐 |

## 2. 场景与断言

新增 4 个竞态场景，总计 **42 个场景、198 项断言**，全部通过：

| 场景 | 结果 |
|---|---|
| `race_handle_replace_new` | 替换文件 5 帧、`marker=race-replacement`、字节不变 |
| `race_handle_replace_append` | 替换文件 6 帧、`marker=race-replacement-append`、字节不变 |
| `race_trace_replace` | 替换文件无轨迹组、字节不变 |
| `race_finalize_replace` | 替换文件 6 帧、状态 `completed` 保留、字节不变，收尾返回 `write_failed` |

同时保留并通过：`replace_after_first_new/append`、`remove_after_first`、
`resplit_copy_trace`（offset=true）、`split_coverage_partial`（offset=5）等。

## 3. 关键断言

- 句柄身份用 `os.fstat(f.id.get_vfd_handle())` 取得 `(st_dev, st_ino)`；
  与本会话登记的所有权句柄比较；
- 逐帧、轨迹、收尾均在**同一句柄**上完成核验与写入；
- 替换/移走后不产生任何写入，替换文件 SHA-256 不变；
- `frame_id_offset` 取副本 `frame_id[0]`，二次拆分后不再错位。

## 4. 未覆盖

- 真实相机/XPS、真实 MATLAB/HDFView 占用、满盘、网络盘、崩溃截断；
- `get_vfd_handle`/`fstat` 在非 sec2 VFD 或网络文件系统上的行为未验证；
- 竞态注入用“替换 + 伪造路径检查”模拟，未做大规模并发压测。
