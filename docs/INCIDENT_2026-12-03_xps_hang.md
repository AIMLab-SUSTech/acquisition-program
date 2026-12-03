# 2026-12-03 扫描挂起事件（91 点圆形扫描）

## 现场

- 程序：`F:\yunshu\acquisition_app\app\main.py`（PID 9844，9:45 启动）
- 时间：15:57:55 开始 91 点圆形逐点扫描；15:58:10 写完第 1 帧后无更新
- 数据：`V:\ptycho\data\261203_usaf_andor_near_1\scandata.h5`
  - `/data` 形状 `(1, 1024, 1024)`
  - `raw_data/dark.tif`、`raw_data/scan_000.tif` 已生成
- 界面：一直显示“采集中…”，日志停在“开始采集 91 点”，无报错

## 线程栈（py-spy）

```
Thread 22360 (idle)
    XPS.__sendAndReceive (newportxps\XPS_C8_drivers.py:96)
    XPS.GroupMoveAbsolute (newportxps\XPS_C8_drivers.py:607)
    NewportXPS.move_stage (newportxps\newportxps.py:696)
    xps.move_by (motion_controller.py:245)
    ScanWorker.run (main.py:471)
```

`main.py:471` 是第二点 Y 方向 `move_by`。此时 XPS 网页/独立连接显示：
Group1 = 14.000 mm，Group2 = 13.100 mm，两个轴都是 `Ready state from motion`，
说明**运动已完成，但这条命令的响应没有返回**。

## 为什么没有报错

`newportxps/XPS_C8_drivers.py` 在每条命令前执行：

```python
XPS.__sockets[socketId].settimeout(3600.0)
```

即单条 XPS 命令最多等 **1 小时**。响应丢失时，线程一直阻塞在 `recv`，
`ScanWorker` 的 `wait_for_stage_target` 和异常处理都没有机会执行，所以界面
既不结束也不报错。

## 触发条件

- XPS 偶发丢响应/网络停顿；
- 15:57:36 曾取消过一次扫描，15:57:55 又启动新扫描；旧 worker 若还卡在
  XPS 命令上，新扫描会继续使用同一个 `NewportXPS` 主连接，响应容易串线。
  （程序原逻辑只等旧线程 50 ms 就继续。）

## 修复（v1.4.9）

1. 替换 XPS 的 `__sendAndReceive`：单条命令 **10 s** 超时，不再等 3600 s；
2. 同一 socket 加锁串行化，超时/连接错误时关闭 socket；
3. `start_scan` 等旧 worker 最多 3 s，仍在运行则拒绝新扫描并报错；
4. 超时后日志会提示“XPS 响应超时”，需要“断开位移台→重新连接”。

## 数据恢复

已把原 H5 复制到 `F:\yunshu\_hung_scandata_after_kill.h5`（1 帧，可正常打开）。
原始目录未改动；这次扫描只有 1 个点，建议丢弃该目录后重跑。
