# 验证记录：追加预检与登记的身份一致性（v1.4.5）

日期：2026-12-01
范围：`app/main.py`（`_validate_append_target` / `_prepare_scan_target`）、`tests/sim/`
方法：Qt 离屏 + 离线夹具驱动真实采集代码路径；**未接触硬件**。

## 1. 复审问题与修复结果

| 复审问题 | 复现方式 | 修复后结果 |
|---|---|---|
| 预检验证的文件与登记身份的文件可能不是同一份 | 预检通过后、登记前换入**同为 5 帧、ROI 偏移不同**的 H5 | 预检从正在校验的句柄取得身份并随结果返回；追加首帧按句柄核验失败，替换件保持 5 帧、偏移 18、`marker`/`scan_status` 不变、SHA-256 不变 |

修复前：登记的是按路径重新 `stat` 的替换件身份，首帧写入通过，替换件被追加到 6 帧。
修复后：`meta["file_key"]` 来自校验句柄的 `fstat`；`_prepare_scan_target` 直接登记它，
不再二次按路径取；追加首帧继续用句柄核验与它比较。

## 2. 场景与断言

新增 1 个场景，总计 **43 个场景、199 项断言**，全部通过：

| 场景 | 结果 |
|---|---|
| `race_precheck_swap` | 替换件 5 帧、`offset_x=18`、`marker=precheck-replacement`、状态 `completed`、SHA-256 不变 |

原有场景保持通过：逐帧/轨迹/收尾的句柄竞态、二次拆分轨迹与 `frame_id_offset`、
部分覆盖重算、追加 9/13 帧、覆写备份、半帧回滚等。

## 3. 关键断言

- `_validate_append_target` 打开后立即 `fstat` 句柄，身份随 `meta["file_key"]` 返回；
- 预检句柄取不到身份时直接拒绝追加；
- `_prepare_scan_target` 只登记 `meta["file_key"]`，不再按路径 `stat`；
- 追加首帧 `r+` 打开后按句柄身份比较，不符即拒绝，不产生任何写入。

## 4. 未覆盖

- 真实相机/XPS、真实 MATLAB/HDFView 占用、满盘、网络盘、崩溃截断；
- `get_vfd_handle`/`fstat` 在非 sec2 VFD 或网络文件系统上的行为未验证；
- 竞态用“预检后替换”注入，未做并发压测。
