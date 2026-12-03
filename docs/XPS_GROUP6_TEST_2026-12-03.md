# XPS Group6（IMS300CCHA 高速台）实机测试（2026-12-03）

控制器：Newport XPS，IP 192.168.254.254，6 个轴组。
本次只测 **Group6**，小行程，不涉及大范围移动。

## 1. 控制器读数

| 轴组 | 台子 | 行程 | 最大速度 | 最大加速度 | 状态 |
|---|---|---|---|---|---|
| Group1–5 | MFA | 25 mm | 2.5 mm/s | 7.5 mm/s² | Group1/2 Ready (homed)，Group3 Not initialized，Group4/5 急停 |
| **Group6** | **IMS300CCHA** | **0–300 mm** | **200 mm/s** | **600 mm/s²** | **Ready (homing)** |

## 2. 驱动测试

| 项目 | 结果 |
|---|---|
| `xps.init_groups(['Group6','Group6'])` | 成功，映射 `Group6.Pos` |
| 当前位置 | 8.000 mm |
| `set_axis_velocity` 20/50/100/200 | 全部回读正确 |
| `move_by(+0.5 mm)` @10 mm/s | 0.084 s，位置 8.515 mm |
| `move_axis_async(+0.2 mm)` | rc=0，0.055 s |
| `move_by(+3 mm)` @50 mm/s | 0.202 s，位置 11.005 mm |
| 回 8.000 mm | 8.000 mm，速度恢复 200 mm/s |

结论：**驱动层可以正常驱动 Group6**，速度/加速度/异步移动都走通；3 mm 小行程
没有异常，未触发限位或跟随误差。

### 2.1 加速度为什么读到 450

三个来源不是同一个参数：

| 来源 | 值 | 说明 |
|---|---|---|
| `newportxps` 的 `stages['Group6.Pos']['max_accel']` | 450 | system.ini 里的台子最大加速度（程序原来读这个） |
| `PositionerMaximumVelocityAndAccelerationGet` | **600** | 控制器允许的最大加速度，和网页 Maximum 一致 |
| `PositionerSGammaParametersGet` | **500 → 600** | 当前 MOVE 实际使用的加速度；刚才是 500，重新 SET 600 后回读 600 |

所以程序显示 450 不是网页读错，而是读到了 system.ini 的 `max_accel` 字段。
v1.4.8 已改为：

- `axis_accel()` 读 **当前 SGamma**（`PositionerSGammaParametersGet`）；
- `axis_max_acceleration()` 读控制器最大（`PositionerMaximumVelocityAndAccelerationGet`）；
- `axis_max_velocity()` 也改读控制器上限，不再依赖 system.ini 缓存。

修正后实机回读 `axis_accel(0)=600`、`axis_max_acceleration(0)=600`、
`axis_max_velocity(0)=200`。用 `set_axis_velocity()` 改速度时会保留当前加速度
（`newportxps` 内部先读 `a_cur` 再下发），不会再把 600 覆盖成默认值。

## 3. 位置轨迹日志

`PositionTraceRecorder` 用 XPS 原生 Gathering：

```
available=true, source=xps_gathering, divisor=5,
rate≈1963–1998 Hz, n_samples=811（0.4 s）/1013（0.5 s）, truncated=false
```

即约 **2 kHz** 位置轨迹可正常采集；飞扫时会写入 H5 `/position_trace`。
另外控制器 `status_report()` 可读 group/stage 状态，GUI 日志能显示连接/移动错误
（例：`位移台错误: 轴组 Group1 初始化失败 ... Not allowed action`）。

## 4. GUI 连接与飞扫

Group1/Group2 已 homed 后，GUI 可以正常连接：

```
X=Group6, Y=Group1 → 连接成功，位置 (8.000, 0.000)
飞扫速度上限自动更新为 200 mm/s
```

用假相机 + 真实 Group6/Group1 跑了一次小飞扫（范围 0.2 mm、步长 0.1 mm、
5 mm/s、3 条线）：

- 运动链走通，Group6 往返后回到 8.000 mm，Group1 回到 0；
- 轨迹 `available=true, source=xps_gathering, rate≈1993 Hz, n_samples=2148`，
  未截断；
- 因相机当前未枚举到（USB 只看到模拟相机），真实相机下的飞扫/写盘还没跑，
  等相机上电后再补。

注意：Group3 仍未初始化，Group4/5 急停；换轴组时选已 homed 的 Group1/2 作为
另一轴即可。程序仍不会自动回零。

## 5. 飞扫速度需求

飞扫速度由“帧距 / 帧周期”决定：`v = spacing / T`。相机 560 模式下：

| 相机配置 | 帧周期 T | 0.1 mm 帧距 | 0.5 mm | 1 mm | 2 mm |
|---|---|---|---|---|---|
| 1024² 560 | 19.1 ms | 5.2 mm/s | 26.2 | 52.4 | 104.7 |
| 2048² 560 | 22.7 ms | 4.4 mm/s | 22.0 | 44.0 | 88.1 |
| 全幅 560 | 29.3 ms | 3.4 mm/s | 17.1 | 34.1 | 68.3 |
| 1024² 200 | 52.3 ms | 1.9 mm/s | 9.6 | 19.1 | 38.2 |
| 全幅 200 | 55.3 ms | 1.8 mm/s | 9.0 | 18.1 | 36.2 |

Group6 上限 200 mm/s，远高于上表；真正的限制是**线长**：短行程来不及加速，

```
v_peak ≈ sqrt(a·L) = sqrt(600·L)
```

| 线长 L | 0.2 mm | 0.5 | 1 | 2 | 5 | 10 | 20 | 50 | 66.7 |
|---|---|---|---|---|---|---|---|---|---|
| 可达峰值 | 11.0 mm/s | 17.3 | 24.5 | 34.6 | 54.8 | 77.5 | 109.5 | 173.2 | 200 |

所以：

- 默认 0.2 mm 线长时，即使 Group6 也只能到约 **11.0 mm/s**；
- 想跑 50 mm/s 需要至少 **4.2 mm** 线长，100 mm/s 需要 **16.7 mm**，
  200 mm/s 需要 **66.7 mm**；
- 按 1024²/560 的 0.1 mm 帧距只需 5.2 mm/s，默认 0.2 mm 线长够用；
- 要跑到 50 mm/s 并把帧距保持在 0.1 mm，需要把帧周期压到 2 ms——相机做不到，
  所以实际飞扫速度由“帧周期 × 帧距”约束，Group6 的 200 mm/s 通常用不满。

程序会在飞扫页用 `sqrt(a·L)` 估算实际峰值并给出红色提示，选择 Group6 后
加速度自动取 600，而不是 MFA 的 7.5。
