# 部署指南

从一台干净的 Windows 机器开始，按“环境 → 驱动 → 启动 → 验收”四步走。以下命令都在
PowerShell 里执行，路径按实际解压位置替换。

## 0. 前置条件

| 项 | 要求 |
|---|---|
| 系统 | Windows 10/11 64 位 |
| 权限 | 装厂商驱动需管理员；Python/conda 环境普通用户即可 |
| Conda | Miniconda / Anaconda（默认装当前用户即可） |
| 磁盘 | ≥ 20 GB 空闲（2048² 飞扫约 2–4 MB/帧） |
| 屏幕 | 1920×1080 以上（界面较宽） |
| 网络 | XPS 与电脑同网段；相机走 USB3 |

## 1. 装 conda（没有时）

推荐 Miniconda3 x86_64，静默安装到当前用户：

```powershell
Start-Process .\Miniconda3-latest-Windows-x86_64.exe -ArgumentList `
  "/InstallationType=JustMe","/AddToPath=1","/RegisterPython=0","/S","/D=D:\miniconda3" -Wait
```

安装后**重新打开终端**，确认 `conda --version` 可用。

## 2. 建环境（15–30 分钟）

```powershell
cd <解压目录>\deploy
Set-ExecutionPolicy -Scope Process Bypass -Force
.\install_env.ps1 -AcceptTos
```

脚本做的事：

1. `conda create -n acquisition_env python=3.11.18 pip`（如果环境已存在则只对齐解释器）；
2. 用 pip 装固定版本依赖（`numpy 2.4.6`、`h5py 3.16.0`、`PyQt6 6.12.0`…，见
   `requirements.txt`），固定版本装不上时自动去掉版本号重试；
3. 安装 `pco`：有 `vendor\PCO_SW_PCOPYTHON.zip` 时离线装 wheel，没有则从 PyPI 装
   `pco==2.6.0`；
4. 打印 Python/依赖自检结果。

> 网络慢可先设镜像：`$env:PIP_INDEX_URL="https://pypi.tuna.tsinghua.edu.cn/simple"`。
> 需要 `-AcceptTos` 是因为 conda ≥ 25 首次非交互建环境必须接受默认频道 ToS；
> 旧版 conda 没有该子命令，脚本会忽略错误。

## 3. 装厂商驱动（按实际设备）

- **Andor**：安装 Andor SDK3（SOLIS 安装包内含），确认 `atcore.dll` 存在；
  非默认路径时设 `ANDOR_SDK3_DIR`。装完重启，调试时关闭 SOLIS（只允许一个进程占用）。
- **PCO**：`pco` 包自带 `sc2_cam.dll`，只需系统里相机驱动正常（设备管理器可见），
  使用 USB3 口；**不要**再装旧版 CamWare SDK。使用前关闭 CamWare（会独占相机）。
- **Newport XPS**：不需要厂商软件，程序走 TCP 5001。确认 `ping <XPS_IP>` 通；
  IP/账号不同时设 `XPS_IP` / `XPS_USER` / `XPS_PASSWORD`。
- **海康（可选）**：装 MVS（勾选 SDK/Development + Runtime）；非默认路径设 `MVS_ROOT`。

## 4. 环境自检

```powershell
conda activate acquisition_env
cd <解压目录>\deploy
python smoke_test.py
```

预期逐项 `[PASS]`，最后输出 `SMOKE TEST PASS`。它检查依赖版本、PyQt6、`pco`、
`newportxps`、程序模块导入、离屏 GUI 能否创建、v1.1+ 控件是否齐全。

接好硬件后可再跑（**会连 XPS 并抓一帧相机，不会移动位移台**）：

```powershell
python smoke_test.py --hardware
```

轴组默认 `Group1/Group2`，可用 `ACQ_AXIS_X` / `ACQ_AXIS_Y` 覆盖。

## 5. 启动与首次配置

双击 `deploy\start.bat`，或：

```powershell
conda activate acquisition_env
cd <解压目录>\app
python main.py
```

首次启动必须做：

1. **保存目录**：选非系统盘、空间足够的目录；默认占位符不能用于采集。
2. **相机**：选型号 → “打开”。日志会打印型号、SN、分辨率、快门、位深、像元；
   未知型号会弹窗询问像元（填一次写回 `app/pixel_sizes.json`）。
3. **位移台**：选 `NewPort`，在“轴组 X/Y”里选本次使用的两个轴组 → “连接”。
   未就绪的轴组不会被自动回零，需要先在 XPS 面板/网页回零。
4. **曝光 / ROI**：按实验设置；勾选“硬件 ROI + 软件补齐”时按 1 px 精度生效。

## 6. 验收清单

- [ ] 相机预览正常，“全图Max / 鼠标Val”随光强变化
- [ ] ROI 设成非步长整数倍（如 `500×501`）时输出尺寸严格一致
- [ ] 位移台坐标可读；点动方向正确（必要时勾“交换XY / 反转”）
- [ ] 点扫 0.2×0.2 mm、步长 0.1 mm 能跑完并生成 `scandata.h5`
- [ ] H5 的 `data` 形状为（帧数, H, W），`x/y` 长度一致，属性齐全
- [ ] 飞扫出现 `/position_trace`，`available=1`，`rate_hz≈2000`
- [ ] 数据目录结构为 `<保存目录>\<扫描名>\scandata.h5`（+ 可选 `raw_data\*.tif`）

## 7. 升级与回滚

- **升级**：保留 `data/`，用新包覆盖 `app/`；`requirements.txt` 变了就重跑
  `install_env.ps1`（不加 `--prune`，保留可选驱动）。
- **回滚**：保留旧版 `app/` 目录，改回 `start.bat` 的路径即可。
- 版本记录见根目录 `VERSION` 与 `CHANGELOG.md`。
