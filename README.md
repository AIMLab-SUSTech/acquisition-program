# 采集程序（Acquisition App）

面向光机扫描的桌面采集程序：相机取图 + 位移台扫描 + HDF5 落盘，Windows / PyQt6。

> **内部项目，未开源**：本仓库未附许可证，未经许可请勿对外分发。

## 功能

- **相机**：Andor Zyla（SDK3，默认 16-bit）、PCO panda（`pco` 2.6）、海康（可选）；
  打开后按型号自动匹配像元大小（未知型号弹窗询问一次并记住）
- **位移台**：Newport XPS（网口，可任选两个轴组作 X/Y）、CONEX-CC 串口台、AMI
- **扫描**：矩形 / 圆形 / 螺旋点扫；飞扫（连续匀速 + 每帧位置插值）
- **数据**：`scandata.h5`（uint16 帧、逐帧坐标与帧号、采集参数 attrs、飞扫
  `/position_trace`），可选逐帧 TIFF
- **数据语义（v1.3.0+）**：单位/来源显式声明、`processing_state` 按实际分支标记、
  `/frame_id` + `/frame_time_s`、飞扫轨迹可用性与帧对应、收尾长度核对与
  `completed/aborted` 标记；布局不变，旧读取端不受影响
- **写盘保护（v1.4.0）**：覆写改为改名备份、新建会话独占创建、追加前校验
  ROI/类型/轨迹冲突；`/sessions` 记录每段会话区间、暗场/TIFF/轨迹与状态，
  写盘失败或节点缺失按实际成功帧数标 `write_failed`/`aborted`
- **其它**：软硬结合 ROI（1 px 精度）、暗场扣除、相机/位移台断开重连、参数从 H5 回填

## 环境要求

| 项 | 要求 |
|---|---|
| 系统 | Windows 10/11 64 位 |
| Python | 3.11（本仓库固定 3.11.18，装在 conda 环境 `acquisition_env`） |
| 依赖 | numpy 2.4.6、h5py 3.16.0、scipy 1.17.1、matplotlib 3.11.2、pillow 13.0.0、PyQt6 6.12.0、pylablib 1.4.5、newportxps 2026.1.1、pythonnet 3.2.1、requests 2.34.2、pco 2.6.0 |
| 厂商驱动 | Andor SDK3（`atcore.dll`）、PCO 相机驱动、海康 MVS（按实际设备） |

## 快速开始

```powershell
cd deploy
Set-ExecutionPolicy -Scope Process Bypass -Force
.\install_env.ps1 -AcceptTos     # 建 conda 环境 + 装依赖
python smoke_test.py             # 无硬件自检，必须 SMOKE TEST PASS
.\start.bat                      # 启动程序（或双击）
```

接好硬件后可选：

```powershell
python smoke_test.py --hardware  # 只读检查：XPS 轴组状态 + 抓一帧相机图像
```

## 目录

```
app/                 采集程序（工作目录）
  main.py            入口（GUI + 扫描流程）
  UI.py              界面布局
  camera.py          相机基类
  motion_controller.py  Newport XPS / CONEX-CC 等位移台适配
  Scanner.py         点扫路径
  position_trace.py  飞扫高频位置轨迹
  pixel_size_table.py / pixel_sizes.json   按型号查像元
  hardware/          PCO / Andor / 海康 / CONEX-CC 驱动
  tools/             位置轨迹分析出图
  README.md          程序功能、参数、H5 字段说明（详细手册）
deploy/              一键装环境、启动、自检
docs/                部署、硬件、排障、部署记录模板
tests/               纯 Python 单元测试（不需硬件）
```

## 配置

| 环境变量 | 作用 | 默认 |
|---|---|---|
| `XPS_IP` | XPS 控制器地址 | `192.168.0.254`（Newport 出厂值） |
| `XPS_USER` / `XPS_PASSWORD` | XPS 登录账号 | `Administrator` / `Administrator` |
| `ACQ_AXIS_X` / `ACQ_AXIS_Y` | `smoke_test --hardware` 检查的轴组 | `Group1` / `Group2` |
| `PCO_PIXEL_SIZE_UM` | 覆盖 PCO 像元推断 | 未设置 |
| `ANDOR_SDK3_DIR` | Andor SDK3 目录 | 自动查找 `C:\Program Files\Andor SDK3` 等 |
| `ACQ_PIXEL_SIZE_FILE` | 像元表文件位置 | `app/pixel_sizes.json` |
| `MVS_ROOT` | 海康 MVS 安装目录 | 未设置 |

设置后需重开终端 / 程序。

## 数据格式

`<保存目录>\<扫描名>\scandata.h5`：`/data`(N,H,W uint16)、`/x`、`/y`、`/frame_id`、
`/frame_time_s`，根属性记录采集参数与语义（单位、来源、处理状态、写盘状态），
飞扫另有 `/position_trace` 组。

字段清单：[docs/H5_FIELDS_ACQUISITION.md](docs/H5_FIELDS_ACQUISITION.md)；
实现细节见 [app/README.md](app/README.md)。

## 测试

```powershell
python -m unittest discover -s tests -v   # 纯 Python，不需要相机/位移台
python deploy\smoke_test.py               # 依赖 + 离屏 GUI 自检

# 离线夹具：用假相机/假位移台跑真实采集流程，生成样例并逐项断言
python tests\sim\run_scenarios.py         # → samples/（44 个场景 + 拆分演示）
python tests\verify_samples.py            # 203 项字段/写盘/会话/读出模式断言
```

## 文档

- [app/README.md](app/README.md)：技术手册（功能、参数、H5 字段、各相机/位移台细节）
- [docs/H5_FIELDS_ACQUISITION.md](docs/H5_FIELDS_ACQUISITION.md)：采集端 H5 字段清单与兼容性
- [docs/VERIFICATION_2026-12-01_v145.md](docs/VERIFICATION_2026-12-01_v145.md)：v1.4.5 预检身份一致性验证
- [docs/INCIDENT_2026-12-02_nan_and_poweroff.md](docs/INCIDENT_2026-12-02_nan_and_poweroff.md)：飞扫 NaN 与相机断电退出记录
- [docs/ANDOR_READOUT_2026-12-02.md](docs/ANDOR_READOUT_2026-12-02.md)：560 MHz 模式与实测最低曝光/帧周期
- [docs/XPS_GROUP6_TEST_2026-12-03.md](docs/XPS_GROUP6_TEST_2026-12-03.md)：Group6 高速台驱动/速度/轨迹实测
- [docs/INCIDENT_2026-12-03_xps_hang.md](docs/INCIDENT_2026-12-03_xps_hang.md)：XPS 丢响应导致扫描挂起的堆栈与修复
- [docs/ANDOR_560_1024_STABILITY_2026-12-03.md](docs/ANDOR_560_1024_STABILITY_2026-12-03.md)：560 MHz / 1024² / 最短曝光稳定性实测
- [docs/INCIDENT_2026-12-04_fly_frame_period.md](docs/INCIDENT_2026-12-04_fly_frame_period.md)：飞扫实际帧数偏少的帧周期原因与修复
- [docs/VERIFICATION_2026-12-01.md](docs/VERIFICATION_2026-12-01.md)：v1.4.0 写盘保护/会话/拆分验证
- [docs/VERIFICATION_2026-11-29.md](docs/VERIFICATION_2026-11-29.md)：v1.3.0 字段语义验证
- [docs/BUGFIX_2026-11-30_overwrite.md](docs/BUGFIX_2026-11-30_overwrite.md)：覆写变追加的缺陷分析
- [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md)：从零部署到验收
- [docs/HARDWARE.md](docs/HARDWARE.md)：支持的硬件与驱动要求
- [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md)：常见故障
- [docs/DEPLOYMENT_RECORD_TEMPLATE.md](docs/DEPLOYMENT_RECORD_TEMPLATE.md)：现场部署记录模板

## 版本

当前版本见 [VERSION](VERSION)，变更见 [CHANGELOG.md](CHANGELOG.md)。
