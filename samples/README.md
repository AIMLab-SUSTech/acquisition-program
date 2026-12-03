# 样例数据（v1.4.0 离线夹具产出）

每个子目录是一份 `scandata.h5` + `raw_data/`（TIFF），由
`tests/sim/run_scenarios.py` 用假相机/假位移台跑真实采集流程生成，
`tests/verify_samples.py` 对它们逐项断言（203 项）。

| 目录 | 说明 | 关键字段 |
|---|---|---|
| `readout_rate_switch/` | Andor 560/200 读出模式切换 | 560 保持 16-bit、200 切回低噪声、H5 写 `camera_readout_mode`/`camera_readout_rate` |
| `point_dark_on_tiff_on/` | 逐点，本次采暗场，逐帧 TIFF 开 | `completed`、`dark_session001.tif`、`scan_000..003.tif` |
| `point_reuse_dark_tiff_off/` | 逐点，复用会话暗场，无 TIFF | `dark_source=reused_session` |
| `point_aborted/` | 采集中途停止 | `scan_status=aborted`、2/4 帧 |
| `fly_trace_missing/` | 飞扫，轨迹不可用 | `fly_trace_available=0` + 原因 |
| `fly_trace_available/` | 飞扫，轨迹可用 | `frame_index_scope=file`、轨迹覆盖全部帧 |
| `manual_cmi_dark/` | 手动单帧，采集暗场 | 二维 `/data`、扣暗前 TIFF |
| `manual_cmi_no_dark/` | 手动单帧，无暗场 | `processing_state=raw` |
| `legacy_append/` | 旧版文件追加一帧 | 补 `/frame_id=[0,1]`、旧帧时刻 NaN、`legacy_unknown` |
| `overwrite_cancel/` | 写入方式选取消 | 不启动、旧文件 5 帧不变 |
| `backup_locked/` | 覆写时旧 H5 被占用 | 备份失败、不启动、旧文件 5 帧 |
| `overwrite_ok/` | 覆写 | 旧数据备份 5 帧；新文件 4 帧 |
| `append_explicit/` | 明确追加一次 | 9 帧、2 段会话、`appended_from_frame=5` |
| `append_explicit/recovered/` | 按 `[0,5)`、`[5,9)` 拆出的副本 | 5 帧 + 4 帧，像素/位置/帧号与源一致 |
| `append_twice/` | 连续两次追加 | 13 帧、3 段会话 `[0,5)` `[5,9)` `[9,13)` |
| `append_fly/` | 逐点文件后追加飞扫 | 轨迹 `frame_index_base=5` |
| `append_fly_conflict/` | 已有轨迹再追加飞扫 | 写入前拒绝，文件不变 |
| `append_roi_mismatch/` | ROI 不一致 | 写入前拒绝，文件不变 |
| `append_manual_2d/` | 手动单帧（二维）文件追加 | 写入前拒绝 |
| `target_appears/` | 启动检查后目标 H5 出现 | 独占创建失败、`write_failed` |
| `write_failure/` | 第 3 帧起写盘失败 | 保留前 2 帧、`write_failed` |
| `missing_node/` | 收尾前丢失 `/frame_id` | `aborted`、`missing_nodes=frame_id` |
| `frame_time_delay/` | 每帧写盘延迟 0.25 s | 帧时刻仍来自 worker，`host_read` |
| `tiff_locked/` | 逐帧 TIFF 被占用 | H5 仍 4 帧 `completed` |
| `partial_rollback/` | 写 `/y` 失败 | 五个数组回滚到 1 帧 |
| `finalize_repair/` | 收尾时长度不一致 | 截断到 1 帧、`repaired_prefix=true` |
| `append_roi_offset/` | 同尺寸不同 ROI 偏移 | 写入前拒绝，旧文件 5 帧 |
| `append_mapping/` | 坐标映射不同 | 写入前拒绝，旧文件 5 帧 |
| `append_processing_state/` | 扣暗状态不同 | 写入前拒绝，旧文件 5 帧 |
| `split_fly/` | 拆分飞扫样例 | 轨迹随副本复制、`recovered/`，第二次独占失败 |
| `append_hw_roi/` | 硬件 ROI 偏移不同 | 追加前拒绝，旧文件 5 帧 |
| `append_object_cal/` | 物面采样不同 | 追加前拒绝，旧文件 5 帧 |
| `append_swapped/` | 校验后目标被替换 | 追加拒绝，替换文件字节不变 |
| `write_failure_middle/` | 中间帧失败 | 停止采集，H5 `[0,1]`，TIFF `scan_000/001` |
| `split_trace_no_frame_idx/` | 源轨迹缺 frame_idx | 副本不生成轨迹组、标不可用 |
| `replace_after_first_new/` | 首帧后替换目标（新建） | 替换文件 5 帧不变 |
| `replace_after_first_append/` | 首帧后替换目标（追加） | 替换文件 6 帧不变 |
| `remove_after_first/` | 首帧后移走目标 | 目标路径不存在、无残缺文件 |
| `resplit_copy_trace/` | 副本再次拆分 | 轨迹帧号与副本 frame_id 一致 |
| `split_coverage_partial/` | 仅部分帧有轨迹 | covers=0、frames_with_trace=1 |
| `race_handle_replace_new/` | 身份检查后替换（新建） | 句柄识别替换、5 帧不变 |
| `race_precheck_swap/` | 预检后换入同帧数不同 ROI 文件 | 替换件 5 帧不变、偏移 18 保留 |
| `race_handle_replace_append/` | 身份检查后替换（追加） | 句柄识别替换、6 帧不变 |
| `race_trace_replace/` | 轨迹写入前替换 | 未写轨迹、字节不变 |
| `race_finalize_replace/` | 收尾前替换 | 未改写、状态与字节不变 |

`verification.json` 是全部场景的字段快照（数据集形状、压缩方式、根属性、`/sessions`）。
这些是**模拟相机**数据，只用于字段与流程验证，不是实验测量结果。
