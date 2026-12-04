# 故障排查

日志位置：界面“系统日志”文本框；程序不单独写日志文件（需要时用
`start.bat` 的终端输出或 `python main.py` 的控制台输出）。

## 环境

| 现象 | 原因 / 处理 |
|---|---|
| `ModuleNotFoundError: PyQt6` | 没激活环境：`conda activate acquisition_env` |
| `install_env.ps1` 报 conda 找不到 | PATH 未生效：重开终端；或把 conda 装到默认路径 |
| `install_env.ps1` 报 ToS 错误 | 加 `-AcceptTos` 重跑；或手动 `conda tos accept ...` |
| 固定版本依赖装不上 | 仓库镜像可能已下架某个版本；脚本会自动去掉版本号重试，实际版本记在自检输出里 |
| pip 装 `pco` 失败 | 有 `vendor\PCO_SW_PCOPYTHON.zip` 时脚本离线装；否则从 PCO 官网下载 PCOPYTHON 后手动装 wheel |
| 双击 `start.bat` 提示找不到环境 | 先跑 `deploy\install_env.ps1`；或手动 `conda activate acquisition_env` + `python main.py` |

## 相机

| 现象 | 原因 / 处理 |
|---|---|
| Andor 报“只枚举到模拟相机 `SFT-####`” | 相机没上电 / USB 线松 / 口不对：查设备管理器里的相机设备，接好后“断开→打开” |
| Andor `atcore.dll` 找不到 | 未装 SDK3，或路径不对：设 `ANDOR_SDK3_DIR` 后重启程序 |
| Andor “only one process” / 打开失败 | 关闭 SOLIS 或其它占用相机的程序 |
| PCO 报 `No camera found` | 关掉 CamWare（会独占相机）、换 USB3 口、重新上电 |
| 相机断电后想继续用 | 插电等枚举 → 已连接则点“断开” → “打开”，不用重启程序 |
| 位深不是 16（如 12） | 看日志里的 `SimplePreAmpGainControl`；机身没有 16-bit 档时会回退，属硬件限制 |
| 像元弹窗反复出现 | 填完没写进 `app/pixel_sizes.json`（目录只读）；看日志里的写入提示，或用 `ACQ_PIXEL_SIZE_FILE` 指到可写位置 |
| 图像左上角有固定亮点/白字 | PCO ascii 时间戳被烧进画面；关掉 `timestamp_overlay` 后重启 |
| 给相机断电后程序直接退出（无 Python 报错） | Andor SDK3 的 `atdevregcam.dll` 访问冲突（0xC0000005），属进程级原生崩溃，Python 无法捕获。断电前先点“断开相机”；频繁热插拔需把采集放到独立进程（当前未实现）。详见 `docs/INCIDENT_2026-12-02_nan_and_poweroff.md` |
| 切到 560 MHz 后位深变 12-bit | v1.4.7 起不会：560 走 `PixelReadoutRateMapper`，保持 16-bit（实机回读 16 Bit）。若仍只有 280/200 档，说明程序不是 v1.4.7 或相机不支持 mapper，日志会打印实际 `PixelReadoutRate` |
| 下拉框看不到 560 MHz | 560 不是 `PixelReadoutRate` 的枚举值，而是 `PixelReadoutRateMapper`；v1.4.7 已改为读 mapper。老版本只能看到 10/100/200/280 |

## 位移台 / 扫描

| 现象 | 原因 / 处理 |
|---|---|
| XPS 连接超时 | `ping <XPS_IP>`；检查网线/网段，改 `XPS_IP`；XPS 是否上电 |
| 连接轴组报“未就绪”、不自动回零 | 先在 XPS 面板/网页把该轴回零到 Ready，再“连接” |
| 提示轴组不存在 | 控制器里没有这个名字：看 XPS 的 `system.ini`，改界面“轴组 X/Y” |
| 换轴组后连不上 | 先“断开”位移台，改轴组后再“连接”（连接中不允许切换） |
| 飞扫没有 `/position_trace` | 看日志“位置轨迹不可用”：XPS 未连接或 Gathering 被占用；扫描本身不受影响 |
| 飞扫速度上不去 | 速度上限取控制器 `max_velo`；线长太短时加速度限制会压低峰值速度（界面会提示实际峰值） |
| 扫描卡住、无日志无报错 | v1.4.9 起 XPS 单条命令 10 s 超时并报错；若仍卡住，检查 XPS 网线/网页是否响应，然后“断开位移台→重新连接”。旧版本可能因 `newportxps` 的 3600 s 超时静默等待，详见 `docs/INCIDENT_2026-12-03_xps_hang.md` |
| 飞扫实际帧数远少于预计 | v1.4.10 起飞扫启动会强制下发并核对帧周期；若日志警告“飞扫帧周期未生效”，说明相机不接受该周期，按实际值重算即可。旧数据检查 H5 的 `frame_period_median_measured_ms` 与 `fly_frame_period_ms_plan` 是否一致 |
| 扫描中点动/移动无效 | 扫描进行中禁止手动移动，等扫描结束 |

## 数据

| 现象 | 原因 / 处理 |
|---|---|
| H5 打不开 / 属性乱码 | 新版本字符串为变长 UTF-8，MATLAB `h5readatt` 直接可读；旧文件是字节数组，需转存 |
| 保存按钮无反应 | 保存目录未设置或不可写，重选目录 |
| 选“覆写”却提示文件被占用 | 通常是 `scandata.h5` 正被 MATLAB/HDFView/脚本打开。v1.3.1 起会列出占用文件并允许“重试/取消”；取消后不会写入任何数据，也不会退化成追加 |
| 发现一个 H5 里有多组扫描 | 旧版本覆写失败时可能追加写坏；用 `app/tools/split_appended_scan.py <scandata.h5>` 按原点切分（只读源文件） |
| H5 很大 | 关掉“保存原始帧”，或缩小 ROI；`data` 已 gzip+shuffle |
| 载入参数后相机没生效 | 载入会重新下发 ROI/偏移；看日志是否有相机未连接提示 |
| 飞扫 H5 里 `median_window_*` 或 `spacing_*` 是 NaN | 曝光太短时曝光窗内轨迹样本 <2 点，逐帧统计不可测。v1.4.6 起不再打印 RuntimeWarning，并在 `/position_trace` 写 `window_stats_note`；需要这些量请把曝光增到至少 2 个轨迹采样间隔。不影响 `/data`、`/x`、`/y` |
