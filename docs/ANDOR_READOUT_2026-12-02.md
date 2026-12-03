# Andor Zyla 5.5：560 MHz 模式与曝光/帧周期实测（2026-12-02）

相机：ZYLA-5.5-USB3，SN **VSC-07377**，固件 15.8.12.0，SDK3 3.13.30032.0。
软件：`acquisition_app_v1.4.7` 驱动 + 本页脚本，Global 快门，Full well 16-bit 档，
实测环境为同一台采集机（USB3）。

## 1. 560 MHz 是 mapper，不是 PixelReadoutRate

SDK3 的 `PixelReadoutRate` 枚举只有：

```
10 MHz, 100 MHz, 200 MHz, 280 MHz
```

SOLIS 里的 “560 MHz - fastest readout” 对应 **`PixelReadoutRateMapper`**：

```
200 MHz - lowest noise       （默认，实际 PixelReadoutRate = 100 MHz）
560 MHz - fastest readout    （实际 PixelReadoutRate = 280 MHz）
```

两种 mapper 都允许 **16-bit** 增益档。选 560 后 `BitDepth` 回读 `16 Bit`，
`ReadoutTime` 从约 26–27 ms 降到约 9.5–10 ms，所以之前“560 只能 12-bit”的判断
不成立——那只是查错了特性。

## 2. 实测结果

条件：AOI 左上角 (1,1)，Global 快门，曝光取当前模式允许的最小值，
`FrameRate` 设为该模式最大值，连续采 8 帧取平均帧周期。

| ROI | 模式 | 位深 | 最低曝光 | ReadoutTime | SDK 帧率上限 | 实测帧周期 | 实测 fps |
|---|---|---|---|---|---|---|---|
| 1024×1024 | 560 fastest | 16 | **9.24 µs** | 9.46 ms | 52.36 | **19.09 ms** | **52.38** |
| 1024×1024 | 560 fastest | 12 | 9.24 µs | 9.46 ms | 52.36 | 19.10 ms | 52.36 |
| 1024×1024 | 200 low noise | 16 | 25.41 µs | 26.02 ms | 19.04 | 52.28 ms | 19.13 |
| 1024×1024 | 200 low noise | 12 | 25.41 µs | 26.02 ms | 19.04 | 52.48 ms | 19.06 |
| 2048×2048 | 560 fastest | 16 | **9.24 µs** | 9.98 ms | 49.67 | **22.83 ms** | **43.80** |
| 2048×2048 | 560 fastest | 12 | 9.24 µs | 9.98 ms | 49.67 | 22.59 ms | 44.27 |
| 2048×2048 | 200 low noise | 16 | 25.41 µs | 27.44 ms | 18.06 | 54.57 ms | 18.33 |
| 2048×2048 | 200 low noise | 12 | 25.41 µs | 27.44 ms | 18.06 | 54.82 ms | 18.24 |
| 2560×2160 | 560 fastest | 16 | **9.24 µs** | 9.98 ms | 49.67 | **29.32 ms** | **34.11** |
| 2560×2160 | 560 fastest | 12 | 9.24 µs | 9.98 ms | 49.67 | 29.93 ms | 33.41 |
| 2560×2160 | 200 low noise | 16 | 25.41 µs | 27.44 ms | 18.06 | 55.33 ms | 18.07 |
| 2560×2160 | 200 low noise | 12 | 25.41 µs | 27.44 ms | 18.06 | 54.49 ms | 18.35 |

（2560 行为 2026-12-03 接相机补测；其余为 2026-12-02 数据。）

结论：

- **最低曝光由 mapper 决定**：560 模式 9.24 µs，200 模式 25.41 µs；16/12-bit 相同。
- **帧周期主要由 mapper 决定**：1024² 下 560 比 200 快约 2.7 倍，2048² 下快约 2.4 倍，
  全幅下快约 1.9 倍。
- **全幅 560 只有约 34 fps**，不是 SDK 报的 49.67 fps：全幅 16-bit 34 fps 已约
  377 MB/s，接近 USB3 实际吞吐上限；2048² 的 44 fps 也是同一上限
  （约 369 MB/s），1024² 的 52 fps 才落在读出速度以内。
  实际选 560 时按“小 ROI 52 fps、2048² 44 fps、全幅 34 fps”估算。
- `ReadoutTime` 几乎不随 ROI 变化（9.46→9.98 ms），不能直接当 ROI 读出时间用；
  帧周期以实测为准。

## 3. 复现

```powershell
conda activate acquisition_env
python tools\andor_readout_benchmark.py --sizes 1024,2048,2560 --frames 8
```

脚本会打印每个组合的 JSON，并在结束时恢复打开时的 mapper、增益档、ROI 和曝光。

注意：脚本会独占相机，运行前先关掉 SOLIS/其它采集程序；测完不要直接给相机断电，
先等脚本 `close()` 完成。
