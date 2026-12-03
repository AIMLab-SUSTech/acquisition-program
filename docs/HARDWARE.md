# 支持的硬件

程序按“相机 + 位移台”组合工作：相机负责取图，位移台负责扫描定位。下表是仓库里
**已集成并有适配代码**的设备；带 ★ 的是主要维护路径，其余按需启用。

## 相机

| 型号族 | 适配文件 | 依赖 | 说明 |
|---|---|---|---|
| ★ Andor Zyla（sCMOS） | `app/hardware/Andor/andor_camera.py` | Andor SDK3（`atcore.dll`） | ctypes 直接调 SDK3，无需额外 pip 包；默认 16-bit，按 `CameraModel` 查像元 |
| ★ PCO panda | `app/hardware/PCO/pco_camera.py` | `pco==2.6.0` + 相机驱动 | 像元按传感器尺寸自动识别；ROI 有步长（如 32/8 px），程序做软硬结合补齐 |
| 海康 Hikvision | `app/hardware/Hik/` | MVS（SDK + Runtime） | Python 驱动 + MATLAB 驱动各一份 |
| Thorlabs / SSZN / IDS / Galaxy / QHY / SC | `app/camera.py`、`app/hardware/*` | 各自厂商 SDK | 界面里有选项，按需装对应依赖 |

通用能力（各相机一致）：

- 曝光、可选暗场、软件触发 / 连续采集
- 断开 / 重连（换相机、相机断电后无需重启程序）
- 位深自适应（8/12/16 bit 决定饱和阈值）
- 像元自动匹配：型号 → `app/pixel_sizes.json`，未知型号弹窗询问一次并记住

## 位移台

| 型号 | 适配文件 | 连接方式 | 说明 |
|---|---|---|---|
| ★ Newport XPS | `app/motion_controller.py`（`xps` 类） | 网口 TCP 5001 | 多轴组，可任选两个作为 X/Y；飞扫支持硬件 Gathering 位置轨迹 |
| Newport CONEX-CC | `app/hardware/NewPort/conexcc_controller.py` | 串口 | 双轴台，串口号在文件里配置 |
| AMI / AMI 双控制器 | `app/hardware/Ami/` | 厂商服务 | 按需启用 |

XPS 注意点：

- 轴组数量、行程、速度以控制器 `system.ini` 为准，程序只读不假设；
- 连接时**只对未就绪的轴做 initialize，不自动 home**——避免未知行程上的长距离运动；
  需要回零时先在 XPS 面板/网页操作；
- 速度/加速度上限从控制器读取（`PositionerMaximumVelocityAndAccelerationGet`）；
- 扫描一次只用界面选中的两个轴组，其余保持空闲；换轴组要先“断开”再“连接”。

## 最小验证组合

没有全套硬件也能验证软件链路：

```powershell
python deploy\smoke_test.py     # 依赖 + 模块导入 + 离屏 GUI
python -m unittest discover -s tests -v   # 纯逻辑测试
```

只有在 `--hardware` 和界面里点“打开/连接”时才会访问真实设备。
