# 缺陷修复：覆写被静默降级为追加（v1.3.1）

日期：2026-11-30
触发样本：`data/261130_usaf_anodor/scandata.h5`

## 1. 现象

目录里已有 `scandata.h5` 时，界面询问“是否覆写？”选择“是”，偶尔会提示文件被
占用，但采集照常开始；结果并不是覆写，而是把新数据追加进了旧文件。

实测样本：`/data` 共 **273 帧**，`/x`、`/y` 在 0、91、182 三处回到 `(0, 0)`，
即 **3 次扫描 × 91 帧**；目录里的 TIFF 只有最后一次的 91 张。根属性里的
`timestamp` 仍是第一次采集的时间（属性只在创建时写）。

## 2. 根因

`confirm_directory()` 中：

```python
if confirm == Yes:
    try:
        shutil.rmtree(current_dir)          # 文件被占用 → 抛异常
        self.log_info("已删除已存在目录")
    except Exception as exc:
        self.log_error(f"删除旧目录失败: {exc}")   # 只记日志，继续
```

删除失败后函数仍返回 `True`，随后 `_write_scan_to_h5()` 看到 `data` 已存在，
走追加分支（`else`），于是新扫描被接到旧帧后面。触发条件：`scandata.h5` 被
MATLAB、HDFView、Python 脚本或资源管理器预览打开，或被杀毒软件扫描占用。

## 3. 修复

`app/main.py`：

1. **不再吞异常**：删除失败时弹出“无法覆写目录”，列出具体路径与系统错误，
   提供 `重试 / 取消`；取消则 `confirm_directory()` 返回 `False`，整次采集不启动。
2. **更可靠的删除**：先以 `r+b` 探测 `scandata.h5` 是否可写（给出准确占用文件），
   清只读属性后删除，并对短暂占用重试 3 次（0.4/0.8/1.2 s）。
3. **写盘前兜底**：`start_scan()` 在确认“本次为新文件”后再次检查目标 H5；
   若仍存在则中止采集并提示，不进入扫描线程。
4. **追加仍可用**：用户明确选“否（追加）”时保留原行为，并在文件里写
   `append_sessions`、`last_append_utc`、`appended_from_frame`，事后可识别。

## 4. 回归验证

离线夹具新增 4 个场景（`tests/sim/run_scenarios.py`）：

| 场景 | 断言 |
|---|---|
| `overwrite_locked` | 文件被占用时 `confirm_directory()` 返回 `False`，旧文件仍是 5 帧（没有被追加） |
| `overwrite_ok` | 覆写后目录清空，新扫描只包含本次 4 帧，`scan_status=completed` |
| `append_explicit` | 明确追加：5 + 4 = 9 帧，`append_sessions=1`、`appended_from_frame=5` |
| `overwrite_guard` | 模拟删除未生效：采集线程不启动，旧文件保持 5 帧 |

全部 12 个场景、145 项断言通过（`python tests/verify_samples.py`）。

## 5. 已受影响数据的恢复

`app/tools/split_appended_scan.py`：按 `/x`、`/y` 回到原点识别会话边界，把一份
混合文件拆成多个 `scandata_sessionN.h5`，只读源文件、另存副本，并生成
`split_report.json`。

对 `261130_usaf_anodor` 的执行结果：

```
total_frames: 273
boundaries: [[0, 91], [91, 182], [182, 273]]
→ recovered/scandata_session1.h5  91 帧
→ recovered/scandata_session2.h5  91 帧
→ recovered/scandata_session3.h5  91 帧
```

每个副本保留原根属性，并附 `recovered_from`、`session_index`、`session_frames`、
`source_session_starts` 等恢复信息；`raw_data/` 里的 TIFF 仍只对应最后一段扫描
（工具不拆分 TIFF）。

## 6. 未覆盖

- 未在真实 MATLAB/HDFView 占用下复现（用同进程文件句柄模拟 Windows 删除失败）；
  杀毒软件的短暂占用只通过重试逻辑覆盖，未做专门压测。
- 拆分工具依赖“每次扫描都从原点开始”这一现有行为；若将来 /x、/y 改为绝对坐标，
  需要同时提供会话起止记录再拆分。
