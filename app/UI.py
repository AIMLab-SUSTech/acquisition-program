import sys
import time
from PyQt6.QtWidgets import (QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, 
                             QGroupBox, QFormLayout, QLabel, QLineEdit, QPushButton, 
                             QComboBox, QCheckBox, QDoubleSpinBox, QSpinBox, QTabWidget, QGridLayout, 
                             QFrame, QPlainTextEdit, QSizePolicy, QScrollArea, QSplitter,
                             QAbstractSpinBox)
from PyQt6.QtCore import Qt, QObject, QEvent

# ==========================================
# 0. 预定义样式 (保持性能)
# ==========================================
STYLE_COORD = "font-weight: bold; font-size: 14px; color: #007BFF;"
STYLE_BTN_DIR = "font-size: 18px; font-family: Arial; padding: 0px;"
STYLE_IMG_BG = "background-color: #202020; border: 1px solid #555;"
STYLE_TEXT_GRAY = "color: #666; font-size: 20px;"
STYLE_VAL_RED = "color: red; font-weight: bold; background: #f0f0f0;"
STYLE_VAL_BLUE = "color: blue; font-weight: bold; background: #f0f0f0;"


class ScanPreviewLabel(QLabel):
    """保持 4:3 的扫描路径预览区，尺寸不受 pixmap 原始分辨率影响。"""

    ASPECT_RATIO = 4 / 3

    def __init__(self, text="", parent=None):
        super().__init__(text, parent)
        policy = QSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        policy.setHeightForWidth(True)
        self.setSizePolicy(policy)
        self.setMinimumHeight(160)

    def hasHeightForWidth(self):
        return True

    def heightForWidth(self, width):
        return max(self.minimumHeight(), round(width / self.ASPECT_RATIO))


class ClickablePreviewLabel(ScanPreviewLabel):
    """可点击的预览区：点击时调用 on_click（用于放大查看）。"""

    def __init__(self, text="", parent=None):
        super().__init__(text, parent)
        self.on_click = None
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip("点击放大查看")

    def mousePressEvent(self, event):
        if self.on_click is not None:
            self.on_click()
        super().mousePressEvent(event)


class WheelGuard(QObject):
    """禁用鼠标滚轮修改数值/下拉项：滚轮只用于滚动页面，避免误改参数。"""

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Type.Wheel and isinstance(
            obj, (QAbstractSpinBox, QComboBox)
        ):
            return True
        return False


# ==========================================
# 1. 增强版位移台控制
# ==========================================
class StageControlWidget(QWidget):
    def __init__(self):
        super().__init__()
        self.init_ui()

    def init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0); layout.setSpacing(8)

        # --- A. 实时坐标 ---
        pos_layout = QHBoxLayout()
        self.lbl_x = QLabel("X: 0.000 mm"); self.lbl_x.setStyleSheet(STYLE_COORD)
        self.lbl_y = QLabel("Y: 0.000 mm"); self.lbl_y.setStyleSheet(STYLE_COORD)
        self.btn_zero = QPushButton("归零"); self.btn_zero.setMinimumSize(50, 28)
        
        pos_layout.addWidget(self.lbl_x); pos_layout.addSpacing(20)
        pos_layout.addWidget(self.lbl_y); pos_layout.addStretch()
        pos_layout.addWidget(self.btn_zero)
        layout.addLayout(pos_layout)

        # --- B. 运动控制 ---
        move_container = QHBoxLayout()
        
        # 摇杆
        joystick_frame = QFrame()
        j_layout = QGridLayout(joystick_frame); j_layout.setContentsMargins(0,0,0,0)
        self.btn_up = self.mk_btn("^"); self.btn_down = self.mk_btn("v")
        self.btn_left = self.mk_btn("<"); self.btn_right = self.mk_btn(">")
        j_layout.addWidget(self.btn_up, 0, 1); j_layout.addWidget(self.btn_left, 1, 0)
        j_layout.addWidget(self.btn_right, 1, 2); j_layout.addWidget(self.btn_down, 2, 1)
        move_container.addWidget(joystick_frame); move_container.addSpacing(15)

        # 参数
        p_layout = QFormLayout()
        self.step_spin = QDoubleSpinBox()
        self.step_spin.setRange(0.001, 100.0); self.step_spin.setValue(0.1)
        self.step_spin.setSingleStep(0.01); self.step_spin.setSuffix(" mm")
        self.step_spin.setAlignment(Qt.AlignmentFlag.AlignRight)
        self.step_spin.setKeyboardTracking(False) # 防误触
        p_layout.addRow("点动步长:", self.step_spin)

        self.target_x = QLineEdit(); self.target_x.setAlignment(Qt.AlignmentFlag.AlignRight)
        self.target_y = QLineEdit(); self.target_y.setAlignment(Qt.AlignmentFlag.AlignRight)
        p_layout.addRow("X:", self.target_x); p_layout.addRow("Y:", self.target_y)
        self.btn_go = QPushButton("移动到目标位置"); p_layout.addRow(self.btn_go)
        
        move_container.addLayout(p_layout); layout.addLayout(move_container)

        # --- C. 配置 ---
        c_layout = QHBoxLayout()
        self.check_swap = QCheckBox("交换XY")
        self.check_inv_x = QCheckBox("X反转"); self.check_inv_y = QCheckBox("Y反转")
        c_layout.addWidget(QLabel("配置:")); c_layout.addWidget(self.check_swap)
        c_layout.addWidget(self.check_inv_x); c_layout.addWidget(self.check_inv_y)
        c_layout.addStretch(); layout.addLayout(c_layout)

    def mk_btn(self, text):
        b = QPushButton(text); b.setMinimumSize(40, 40); b.setStyleSheet(STYLE_BTN_DIR)
        b.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        return b

# ==========================================
# 2. 主界面 (ModernUI) - 完整修复版 (取消懒加载)
# ==========================================
class ModernUI(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("采集控制系统")
        screen = QApplication.primaryScreen()
        if screen:
            available = screen.availableGeometry()
            self.resize(min(1280, max(640, int(available.width() * 0.9))),
                        min(950, max(560, int(available.height() * 0.9))))
        else:
            self.resize(1100, 760)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)

        # 滚轮只滚动页面，不修改 spinbox / combobox 的值
        self._wheel_guard = WheelGuard(self)
        QApplication.instance().installEventFilter(self._wheel_guard)

        central = QWidget(); self.setCentralWidget(central)
        main_layout = QHBoxLayout(central)
        main_layout.setContentsMargins(5, 5, 5, 5); main_layout.setSpacing(5)

        # 左侧图像区
        self.image_area = QFrame(); self.image_area.setStyleSheet(STYLE_IMG_BG)
        self.image_area.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        # 这里仅放一个占位，逻辑代码会替换它
        lbl_img = QLabel("Initializing Camera...", self.image_area)
        lbl_img.setStyleSheet(STYLE_TEXT_GRAY); lbl_img.setAlignment(Qt.AlignmentFlag.AlignCenter)
        img_layout = QVBoxLayout(self.image_area)
        img_layout.addWidget(lbl_img)
        
        # 右侧面板
        self.right_panel = QWidget()
        self.right_panel.setMinimumWidth(300); self.right_panel.setMaximumWidth(520)
        self.right_panel.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Expanding)
        r_layout = QVBoxLayout(self.right_panel)
        r_layout.setContentsMargins(5, 0, 5, 0); r_layout.setSpacing(8)

        # Tabs - 立即初始化所有 Tab，保证 main.py 能找到 self.btn_show_path 等变量
        self.tabs = QTabWidget()
        self.setup_hardware_tab() 
        self.setup_scan_tab() 
        self.setup_fly_tab()
        self.setup_laser_tab()
        self.setup_shutter_tab()
        self.tabs.addTab(self.tab_hardware, "硬件控制")
        self.tabs.addTab(self.tab_scan, "自动扫描")
        self.tabs.addTab(self.tab_fly, "飞行扫描")
        self.tabs.addTab(self.tab_laser, "激光器")
        self.tabs.addTab(self.tab_shutter, "快门")
        # 按表单的实际最小宽度确定右侧栏，避免关闭横向滚动后裁掉最右侧控件。
        content_width = max(
            self.tab_hardware.widget().minimumSizeHint().width(),
            self.tab_scan.widget().minimumSizeHint().width(),
            self.tab_fly.widget().minimumSizeHint().width(),
        )
        self.control_panel_width = min(520, max(420, content_width + 40))
        self.right_panel.setFixedWidth(self.control_panel_width)
        self.tabs.setMinimumHeight(120)
        r_layout.addWidget(self.tabs, 1)

        # 底部面板 (光子数 / 按钮 / 日志)
        r_layout.addWidget(self.create_photon_panel(), 0)
        self.action_bar = self.create_big_btns()
        r_layout.addWidget(self.action_bar, 0)
        r_layout.addWidget(self.create_log_panel(), 0)

        self.main_splitter = QSplitter(Qt.Orientation.Horizontal)
        self.main_splitter.setChildrenCollapsible(False)
        self.main_splitter.addWidget(self.image_area); self.main_splitter.addWidget(self.right_panel)
        self.main_splitter.setStretchFactor(0, 1); self.main_splitter.setStretchFactor(1, 0)
        self.main_splitter.setSizes([
            max(320, self.width() - self.control_panel_width),
            self.control_panel_width,
        ])
        # 右侧控制区保持稳定宽度，不允许用户左右拖动分隔条。
        self.main_splitter.setHandleWidth(0)
        self.main_splitter.handle(1).setEnabled(False)
        main_layout.addWidget(self.main_splitter)

    def setup_hardware_tab(self):
        self.tab_hardware = QScrollArea(); self.tab_hardware.setWidgetResizable(True)
        self.tab_hardware.setFrameShape(QFrame.Shape.NoFrame)
        self.tab_hardware.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        hardware_content = QWidget(); hardware_content.setMinimumWidth(0)
        self.tab_hardware.setWidget(hardware_content)
        layout = QVBoxLayout(hardware_content)
        layout.setSpacing(10); layout.setContentsMargins(10, 10, 10, 10)

        # 1. 连接
        g_dev = QGroupBox("1. 设备连接"); l_dev = QGridLayout()
        l_dev.setContentsMargins(5, 10, 5, 10)
        l_dev.addWidget(QLabel("相机:"), 0, 0)
        self.combo_camera = self.mk_combo(
            ["Thorlabs", "SSZN", "Hik", "IDS", "Galaxy", "QHY", "PCO", "Andor", "SC"]
        )
        # 默认选中 Andor（SDK3 相机），避免每次启动手动切换；用别的相机时改选即可。
        self.combo_camera.setCurrentText("Andor")
        l_dev.addWidget(self.combo_camera, 0, 1)
        
        # [修复] 显式赋值给 self
        self.btn_open_cam = QPushButton("打开")
        l_dev.addWidget(self.btn_open_cam, 0, 2)
        self.btn_disconnect_cam = QPushButton("断开")
        self.btn_disconnect_cam.setEnabled(False)
        self.btn_disconnect_cam.setToolTip(
            "关闭当前相机并释放设备，之后可重新选择相机型号再点“打开”。\n"
            "相机断电/换相机时无需重启程序：先断电、点“断开”，插电后再点“打开”。"
        )
        l_dev.addWidget(self.btn_disconnect_cam, 0, 3)
        
        l_dev.addWidget(QLabel("位移台:"), 1, 0)
        self.combo_stage = self.mk_combo(["NewPort", "newports", "Ami", "Ami(双控制器)"])
        l_dev.addWidget(self.combo_stage, 1, 1)
        
        # [修复] 显式赋值给 self
        self.btn_connect_stage = QPushButton("连接")
        l_dev.addWidget(self.btn_connect_stage, 1, 2)
        self.btn_disconnect_stage = QPushButton("断开")
        self.btn_disconnect_stage.setEnabled(False)
        self.btn_disconnect_stage.setToolTip(
            "断开位移台连接（会关闭 XPS 主连接和飞扫异步连接）。\n"
            "之后可重新选择轴组/位移台型号再点“连接”，无需重启程序。"
        )
        l_dev.addWidget(self.btn_disconnect_stage, 1, 3)

        # 轴组选择：一次扫描只用两个 XPS 轴组（X/Y），其余轴组保持空闲。
        # XPS 现场有 6 个轴组；Group5/6 也允许选，Group6 目前是 IMS300 高速台。
        self.combo_axis_x = self.mk_combo(["Group1", "Group2", "Group3", "Group4", "Group5", "Group6", "GroupTraj"])
        self.combo_axis_x.setCurrentText("GroupTraj")
        self.combo_axis_y = self.mk_combo(["Group1", "Group2", "Group3", "Group4", "Group5", "Group6", "GroupTraj"])
        self.combo_axis_y.setCurrentText("GroupTraj")
        for combo in (self.combo_axis_x, self.combo_axis_y):
            combo.setToolTip(
                "选择本次扫描使用的两个 XPS 轴组（X/Y 各一个，不能相同）。"
                "切换后需重新连接位移台或重启程序才生效。"
            )
        l_dev.addWidget(QLabel("轴组 X/Y:"), 2, 0)
        axis_row = QWidget()
        axis_layout = QHBoxLayout(axis_row)
        axis_layout.setContentsMargins(0, 0, 0, 0)
        axis_layout.addWidget(self.combo_axis_x)
        axis_layout.addWidget(QLabel("Y:"))
        axis_layout.addWidget(self.combo_axis_y)
        l_dev.addWidget(axis_row, 2, 1, 1, 3)

        self.serial_stage_initialization = QWidget()
        serial_layout = QFormLayout(self.serial_stage_initialization)
        serial_layout.setContentsMargins(0, 0, 0, 0)
        self.btn_initialize_stage = QPushButton("初始化（寻零/使能）")
        self.btn_initialize_stage.setToolTip("未寻零的轴会运动到参考点；已就绪的轴保持当前位置。")
        self.btn_initialize_stage.setEnabled(False)
        serial_layout.addRow(self.btn_initialize_stage)
        self.lbl_stage_status = QLabel("未连接")
        serial_layout.addRow("状态:", self.lbl_stage_status)
        l_dev.addWidget(self.serial_stage_initialization, 3, 0, 1, 4)
        self.serial_stage_initialization.setVisible(False)
        self.combo_stage.currentTextChanged.connect(self._on_stage_type_changed)
        self._on_stage_type_changed(self.combo_stage.currentText())
        g_dev.setLayout(l_dev); layout.addWidget(g_dev)

        # 2. 位移台
        g_stg = QGroupBox("2. 位移台控制"); l_stg = QVBoxLayout()
        self.stage_widget = StageControlWidget()
        l_stg.addWidget(self.stage_widget); g_stg.setLayout(l_stg)
        layout.addWidget(g_stg)

        # 3. 相机参数
        g_cam = QGroupBox("3. 相机参数"); l_cam = QGridLayout()
        l_cam.addWidget(QLabel("曝光(ms):"), 0, 0)
        self.exposure_spin = QDoubleSpinBox(); self.exposure_spin.setRange(0.001, 10000); self.exposure_spin.setValue(0.1)
        self.exposure_spin.setAlignment(Qt.AlignmentFlag.AlignRight); self.exposure_spin.setKeyboardTracking(False)
        l_cam.addWidget(self.exposure_spin, 0, 1)
        l_cam.addWidget(QLabel("波长(nm):"), 1, 0)
        self.wavelength_spin = QLineEdit("632.8"); self.wavelength_spin.setAlignment(Qt.AlignmentFlag.AlignRight)
        l_cam.addWidget(self.wavelength_spin, 1, 1)
        l_cam.addWidget(QLabel("采样:"), 2, 0)
        self.combo_sampling = self.mk_combo(["1x1", "2x2", "4x4"])
        l_cam.addWidget(self.combo_sampling, 2, 1)
        l_cam.addWidget(QLabel("快门模式:"), 3, 0)
        self.combo_shutter = self.mk_combo(["全局 (Global)", "卷帘 (Rolling)"])
        self.combo_shutter.setEnabled(False)
        self.combo_shutter.setToolTip("Andor 电子快门：全局曝光 / 卷帘曝光（Rolling）")
        l_cam.addWidget(self.combo_shutter, 3, 1)
        l_cam.addWidget(QLabel("读出速率:"), 4, 0)
        self.combo_readout_rate = self.mk_combo(["560 MHz"])
        self.combo_readout_rate.setEnabled(False)
        self.combo_readout_rate.setToolTip(
            "Andor PixelReadoutRateMapper：560 MHz（最快，保持 16-bit）/ "
            "200 MHz（最低噪声）；切换会短暂重启采集"
        )
        l_cam.addWidget(self.combo_readout_rate, 4, 1)
        self.lbl_readout = QLabel("-")
        self.lbl_readout.setStyleSheet("color: #666;")
        self.lbl_readout.setWordWrap(True)
        l_cam.addWidget(self.lbl_readout, 5, 0, 1, 2)
        g_cam.setLayout(l_cam); layout.addWidget(g_cam)

        # 4. ROI
        g_roi = QGroupBox("4. 采集区域与偏移"); l_roi = QGridLayout()
        h_sz = QHBoxLayout()
        self.roi_w = QLineEdit("2048"); self.roi_w.setAlignment(Qt.AlignmentFlag.AlignRight); self.roi_w.editingFinished.connect(lambda: print(f"更新宽: {self.roi_w.text()}"))
        self.roi_h = QLineEdit("2048"); self.roi_h.setAlignment(Qt.AlignmentFlag.AlignRight); self.roi_h.editingFinished.connect(lambda: print(f"更新高: {self.roi_h.text()}"))
        h_sz.addWidget(self.roi_w); h_sz.addWidget(QLabel("x")); h_sz.addWidget(self.roi_h)
        l_roi.addWidget(QLabel("Size W/H:"), 0, 0); l_roi.addLayout(h_sz, 0, 1)
        
        l_roi.addWidget(QLabel("Offset X/Y:"), 1, 0)
        h_off = QHBoxLayout()
        self.off_x = QLineEdit("0"); self.off_x.setAlignment(Qt.AlignmentFlag.AlignRight)
        self.off_y = QLineEdit("0"); self.off_y.setAlignment(Qt.AlignmentFlag.AlignRight)
        h_off.addWidget(self.off_x); h_off.addWidget(self.off_y)
        l_roi.addLayout(h_off, 1, 1)

        self.btn_center = QPushButton("获取采集区域中心")
        l_roi.addWidget(self.btn_center, 2, 0, 1, 2)
        self.chk_hw_roi = QCheckBox("硬件 ROI + 软件补齐（1 px 精度）")
        self.chk_hw_roi.setChecked(True)
        self.chk_hw_roi.setToolTip(
            "勾选后由硬件按相机步长裁剪传感器（pco.panda 4.2：X=32 / Y=8 px），"
            "不到一个步长的偏移、以及宽高不是步长整数倍的零头，由软件精确裁剪补齐；"
            "界面里的 Size/Offset 始终按 1 px 生效。取消勾选则全幅读出，全部用软件裁剪。"
        )
        l_roi.addWidget(self.chk_hw_roi, 3, 0, 1, 2)
        self.lbl_roi_actual = QLabel("当前：-")
        self.lbl_roi_actual.setStyleSheet("color: #666;")
        self.lbl_roi_actual.setWordWrap(True)
        l_roi.addWidget(self.lbl_roi_actual, 4, 0, 1, 2)
        g_roi.setLayout(l_roi); layout.addWidget(g_roi)
        layout.addStretch()

    def setup_scan_tab(self):
        # [修复] 立即初始化，不使用 load_scan_tab_content 懒加载
        self.tab_scan = QScrollArea(); self.tab_scan.setWidgetResizable(True)
        self.tab_scan.setFrameShape(QFrame.Shape.NoFrame)
        self.tab_scan.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scan_content = QWidget(); scan_content.setMinimumWidth(0)
        self.tab_scan.setWidget(scan_content)
        layout = QVBoxLayout(scan_content); layout.setSpacing(10)
        
        # 保存设置
        g_save = QGroupBox("保存设置"); l_save = QVBoxLayout(); l_save.setContentsMargins(10, 10, 10, 10)
        h_path = QHBoxLayout()
        self.save_dir_edit = QLineEdit("please change this to your own path"); h_path.addWidget(self.save_dir_edit)
        self.btn_browse = QPushButton("..."); self.btn_browse.setMinimumWidth(40); h_path.addWidget(self.btn_browse)
        self.btn_clean_backups = QPushButton("清备份"); self.btn_clean_backups.setMinimumWidth(55)
        self.btn_clean_backups.setToolTip("删除当前扫描目录同级的 __backup_* 和目录内 _backup_*")
        h_path.addWidget(self.btn_clean_backups)
        l_save.addLayout(h_path)
        h_params = QHBoxLayout()
        self.lbl_params_file = QLabel("未载入参数")
        self.lbl_params_file.setStyleSheet("color: #666;")
        self.btn_load_params = QPushButton("📂 载入参数")
        self.btn_load_params.setToolTip("从已有的 scandata.h5 中读取曝光、ROI、扫描范围等参数")
        h_params.addWidget(self.lbl_params_file, 1)
        h_params.addWidget(self.btn_load_params)
        l_save.addLayout(h_params)
        # 逐帧 TIFF 是可选的重复存储：H5 里已有同一份像素，关掉可省大量空间。
        self.chk_save_raw_frames = QCheckBox("同时保存逐帧 TIFF（raw_data\\scan_###.tif）")
        self.chk_save_raw_frames.setChecked(True)
        self.chk_save_raw_frames.setToolTip(
            "勾选时每帧额外存一张 TIFF（旧行为）；取消后只写 H5。\n"
            "暗场 TIFF、手动单帧的扣暗前 TIFF 不受此选项影响，仍会保存。"
        )
        l_save.addWidget(self.chk_save_raw_frames)
        g_save.setLayout(l_save); layout.addWidget(g_save)

        # 扫描参数
        g_scan = QGroupBox("自动扫描参数"); form = QFormLayout()
        self.combo_scan_mode = self.mk_combo(["矩形", "圆形", "螺旋"]); form.addRow("模式:", self.combo_scan_mode)
        self.combo_acq_mode = self.mk_combo(["逐点扫描"]); form.addRow("采集方式:", self.combo_acq_mode)
        h_rng = QHBoxLayout()
        self.scan_range_x = QLineEdit("0.2"); self.scan_range_x.setAlignment(Qt.AlignmentFlag.AlignRight)
        self.scan_range_y = QLineEdit("0.2"); self.scan_range_y.setAlignment(Qt.AlignmentFlag.AlignRight)
        h_rng.addWidget(self.scan_range_x); h_rng.addWidget(self.scan_range_y); form.addRow("范围(mm):", h_rng)
        self.scan_step = QLineEdit("0.1"); self.scan_step.setAlignment(Qt.AlignmentFlag.AlignRight); form.addRow("步长(mm):", self.scan_step)
        
        # 显式赋值 self，给 main.py 调用
        self.scan_points = QLineEdit(); self.scan_points.setReadOnly(True); self.scan_points.setAlignment(Qt.AlignmentFlag.AlignRight)
        form.addRow("预计点数:", self.scan_points)
        
        self.btn_show_path = QPushButton("显示路径"); form.addRow(self.btn_show_path)
        self.lbl_scan_preview = ScanPreviewLabel("Preview Area")
        self.lbl_scan_preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        # 宽度随功能区变化，高度由 ScanPreviewLabel 按 4:3 自动计算。
        self.lbl_scan_preview.setMinimumWidth(0)
        self.lbl_scan_preview.setStyleSheet("border: 1px dashed #aaa; background: #f9f9f9;")
        form.addRow(self.lbl_scan_preview); g_scan.setLayout(form); layout.addWidget(g_scan)
        layout.addStretch()

    def setup_laser_tab(self):
        """YSL SC-5-FC 激光器：串口连接、开关光、功率、状态。"""
        self.tab_laser = QScrollArea(); self.tab_laser.setWidgetResizable(True)
        self.tab_laser.setFrameShape(QFrame.Shape.NoFrame)
        content = QWidget(); self.tab_laser.setWidget(content)
        layout = QVBoxLayout(content)
        layout.setSpacing(10); layout.setContentsMargins(10, 10, 10, 10)

        g_conn = QGroupBox("激光器连接")
        f = QFormLayout(g_conn)
        self.combo_laser_port = self.mk_combo([])
        self.btn_laser_refresh = QPushButton("刷新")
        self.btn_laser_connect = QPushButton("连接")
        self.btn_laser_disconnect = QPushButton("断开")
        self.btn_laser_disconnect.setEnabled(False)
        row = QHBoxLayout(); row.addWidget(self.combo_laser_port, 1)
        row.addWidget(self.btn_laser_refresh); row.addWidget(self.btn_laser_connect)
        row.addWidget(self.btn_laser_disconnect)
        f.addRow("串口:", row)
        self.lbl_laser_status = QLabel("未连接")
        self.lbl_laser_status.setWordWrap(True)
        f.addRow("状态:", self.lbl_laser_status)
        layout.addWidget(g_conn)

        g_power = QGroupBox("功率 / 开关")
        f2 = QFormLayout(g_power)
        self.spin_laser_power = QDoubleSpinBox()
        self.spin_laser_power.setRange(0, 100)
        self.spin_laser_power.setDecimals(0)
        self.spin_laser_power.setValue(0)
        self.spin_laser_power.setSuffix(" %")
        self.spin_laser_power.setKeyboardTracking(False)
        self.btn_laser_set_power = QPushButton("设置功率")
        row2 = QHBoxLayout(); row2.addWidget(self.spin_laser_power, 1)
        row2.addWidget(self.btn_laser_set_power)
        f2.addRow("功率:", row2)
        self.btn_laser_on = QPushButton("开光")
        self.btn_laser_off = QPushButton("关光")
        self.btn_laser_error = QPushButton("故障查询")
        row3 = QHBoxLayout(); row3.addWidget(self.btn_laser_on)
        row3.addWidget(self.btn_laser_off); row3.addWidget(self.btn_laser_error)
        f2.addRow("", row3)
        tip = QLabel(
            "安全：开光前确认 Interlock 已拧紧、输出端固定、无镜面反射；"
            "功率按 0→30→50→80→100% 逐级设置。采集程序不自动开光。"
        )
        tip.setWordWrap(True); tip.setStyleSheet("color:#a33;")
        f2.addRow("", tip)
        layout.addWidget(g_power)
        layout.addStretch(1)

    def setup_shutter_tab(self):
        """大恒 GCI-73M 快门：RS232 单字节控制。"""
        self.tab_shutter = QScrollArea(); self.tab_shutter.setWidgetResizable(True)
        self.tab_shutter.setFrameShape(QFrame.Shape.NoFrame)
        content = QWidget(); self.tab_shutter.setWidget(content)
        layout = QVBoxLayout(content)
        layout.setSpacing(10); layout.setContentsMargins(10, 10, 10, 10)

        g_conn = QGroupBox("快门连接（RS232）")
        f = QFormLayout(g_conn)
        self.combo_shutter_port = self.mk_combo([])
        self.btn_shutter_refresh = QPushButton("刷新")
        self.btn_shutter_connect = QPushButton("连接")
        self.btn_shutter_disconnect = QPushButton("断开")
        self.btn_shutter_disconnect.setEnabled(False)
        row = QHBoxLayout(); row.addWidget(self.combo_shutter_port, 1)
        row.addWidget(self.btn_shutter_refresh)
        row.addWidget(self.btn_shutter_connect)
        row.addWidget(self.btn_shutter_disconnect)
        f.addRow("串口:", row)
        self.lbl_shutter_status = QLabel("未连接")
        self.lbl_shutter_status.setWordWrap(True)
        f.addRow("状态:", self.lbl_shutter_status)
        layout.addWidget(g_conn)

        g_ctrl = QGroupBox("快门控制")
        f2 = QFormLayout(g_ctrl)
        self.btn_shutter_close = QPushButton("全关")
        self.btn_shutter_open_all = QPushButton("全开")
        row2 = QHBoxLayout(); row2.addWidget(self.btn_shutter_close)
        row2.addWidget(self.btn_shutter_open_all)
        f2.addRow("", row2)
        self.btn_shutter_open1 = QPushButton("开快门 I")
        self.btn_shutter_open2 = QPushButton("开快门 II")
        self.btn_shutter_open3 = QPushButton("开快门 III")
        row3 = QHBoxLayout(); row3.addWidget(self.btn_shutter_open1)
        row3.addWidget(self.btn_shutter_open2); row3.addWidget(self.btn_shutter_open3)
        f2.addRow("", row3)
        tip = QLabel(
            "安全：开快门会放行光路。开之前确认激光已关闭或已做好防护。"
            "连接时默认先执行“全关”。"
        )
        tip.setWordWrap(True); tip.setStyleSheet("color:#a33;")
        f2.addRow("", tip)
        layout.addWidget(g_ctrl)
        layout.addStretch(1)

    def setup_fly_tab(self):
        """飞行扫描参数：两种模式互相推算速度/曝光/模糊像素。"""
        self.tab_fly = QScrollArea(); self.tab_fly.setWidgetResizable(True)
        self.tab_fly.setFrameShape(QFrame.Shape.NoFrame)
        self.tab_fly.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        fly_content = QWidget(); fly_content.setMinimumWidth(0)
        self.tab_fly.setWidget(fly_content)
        layout = QVBoxLayout(fly_content)
        layout.setSpacing(10); layout.setContentsMargins(10, 10, 10, 10)

        g_mode = QGroupBox("参数模式"); f_mode = QFormLayout()
        self.combo_fly_mode = self.mk_combo([
            "常规：速度+曝光 → 模糊",
            "反算：模糊+其一 → 另一项",
        ])
        f_mode.addRow("模式:", self.combo_fly_mode)
        g_mode.setLayout(f_mode); layout.addWidget(g_mode)

        g_range = QGroupBox("飞扫范围（矩形）"); f_range = QFormLayout()
        f_range.addRow("扫描模式:", QLabel("矩形（固定）"))
        fly_path_options = [
            "逐行往返（默认）",
            "控制器 PVT（自动生成）",
        ]
        try:
            from r2_paths import r2_cases

            fly_path_options.extend(item["label"] for item in r2_cases())
        except Exception:
            pass
        fly_path_options.append("逐行往返（匀速范围+加速保护）")
        self.combo_fly_path = self.mk_combo(fly_path_options)
        f_range.addRow("轨迹:", self.combo_fly_path)
        self.fly_fast_range = QLineEdit("0.2"); self.fly_fast_range.setAlignment(Qt.AlignmentFlag.AlignRight)
        self.fly_fast_range.setToolTip("快轴范围；新模式下这是匀速成像段范围，加速段/保护段加在两侧")
        self.fly_slow_step = QLineEdit("0.1"); self.fly_slow_step.setAlignment(Qt.AlignmentFlag.AlignRight)
        self.fly_slow_step.setToolTip("慢轴相邻行间距；所有飞扫模式统一用步长+步数")
        self.fly_slow_steps = QSpinBox()
        self.fly_slow_steps.setRange(1, 100000)
        self.fly_slow_steps.setValue(2)
        self.fly_slow_steps.setSuffix(" 步")
        self.fly_slow_steps.setToolTip("慢轴步数；扫描行数 = 步数 + 1")
        f_range.addRow("快轴范围 (mm):", self.fly_fast_range)
        f_range.addRow("慢轴步长 (mm):", self.fly_slow_step)
        f_range.addRow("慢轴步数:", self.fly_slow_steps)
        self.lbl_fly_rows = QLabel("慢轴行数 = 步数 + 1 = 3")
        self.lbl_fly_rows.setStyleSheet("color: #666;")
        f_range.addRow("", self.lbl_fly_rows)
        g_range.setLayout(f_range); layout.addWidget(g_range)

        g_param = QGroupBox("飞扫参数"); form = QFormLayout()
        self.combo_fly_axis = self.mk_combo(["X 轴", "Y 轴"])
        form.addRow("飞扫轴:", self.combo_fly_axis)
        self.lbl_fly_margin = QLabel("连接位移台后显示各轴行程余量")
        self.lbl_fly_margin.setStyleSheet("color: #666;")
        self.lbl_fly_margin.setWordWrap(True)
        form.addRow("轴余量:", self.lbl_fly_margin)

        self.spin_fly_speed = QDoubleSpinBox()
        self.spin_fly_speed.setRange(0.0001, 2.5)   # 位移台最大 2.5 mm/s
        self.spin_fly_speed.setDecimals(4)
        self.spin_fly_speed.setValue(2.5)
        self.spin_fly_speed.setSuffix(" mm/s")
        self.spin_fly_speed.setKeyboardTracking(False)
        self.spin_fly_speed.setAlignment(Qt.AlignmentFlag.AlignRight)
        form.addRow("扫描速度:", self.spin_fly_speed)
        self.spin_fly_accel = QDoubleSpinBox()
        self.spin_fly_accel.setRange(0.01, 600.0)
        self.spin_fly_accel.setDecimals(3)
        self.spin_fly_accel.setValue(7.5)
        self.spin_fly_accel.setSuffix(" mm/s²")
        self.spin_fly_accel.setKeyboardTracking(False)
        self.spin_fly_accel.setAlignment(Qt.AlignmentFlag.AlignRight)
        self.spin_fly_accel.setToolTip("新“匀速范围+加速保护”模式用于计算加速距离；不得超过该轴控制器上限")
        form.addRow("扫描加速度:", self.spin_fly_accel)
        self.spin_fly_guard = QDoubleSpinBox()
        self.spin_fly_guard.setRange(0.0, 100.0)
        self.spin_fly_guard.setDecimals(3)
        self.spin_fly_guard.setValue(0.1)
        self.spin_fly_guard.setSuffix(" mm")
        self.spin_fly_guard.setKeyboardTracking(False)
        self.spin_fly_guard.setAlignment(Qt.AlignmentFlag.AlignRight)
        self.spin_fly_guard.setToolTip("新模式下匀速段两侧各保留的保护段")
        form.addRow("保护段:", self.spin_fly_guard)
        self.combo_sync_mode = self.mk_combo([
            "旧模式（不写同步）",
            "仅相机时间戳",
            "相机时间戳 + XPS外部锁存",
        ])
        self.combo_sync_mode.setToolTip(
            "旧模式保持原行为；后两种模式在实验目录写 sync\\；"
            "XPS锁存需现场完成信号调理与电气验收后才可使用"
        )
        form.addRow("同步模式:", self.combo_sync_mode)
        self.lbl_sync_status = QLabel("同步：旧模式")
        self.lbl_sync_status.setWordWrap(True)
        self.lbl_sync_status.setStyleSheet("color: #666;")
        form.addRow("同步状态:", self.lbl_sync_status)

        self.spin_fly_exposure = QDoubleSpinBox()
        self.spin_fly_exposure.setRange(0.001, 10000.0)
        self.spin_fly_exposure.setDecimals(3)
        self.spin_fly_exposure.setValue(2.6)
        self.spin_fly_exposure.setSuffix(" ms")
        self.spin_fly_exposure.setKeyboardTracking(False)
        self.spin_fly_exposure.setAlignment(Qt.AlignmentFlag.AlignRight)
        form.addRow("曝光时间:", self.spin_fly_exposure)

        self.spin_fly_period = QDoubleSpinBox()
        self.spin_fly_period.setRange(0.5, 10000.0)
        self.spin_fly_period.setDecimals(2)
        self.spin_fly_period.setValue(40.0)
        self.spin_fly_period.setSuffix(" ms")
        self.spin_fly_period.setKeyboardTracking(False)
        self.spin_fly_period.setAlignment(Qt.AlignmentFlag.AlignRight)
        self.spin_fly_period.setToolTip(
            "相机帧周期（= 1/帧率）。连接相机后自动读取；修改后会下发相机，"
            "帧距 = 速度 × 帧周期"
        )
        period_row = QHBoxLayout()
        period_row.addWidget(self.spin_fly_period, 1)
        self.btn_fly_period_min = QPushButton("最短")
        self.btn_fly_period_min.setToolTip(
            "把帧周期设为当前相机/曝光下允许的最短值（最高帧率）"
        )
        self.btn_fly_period_min.setEnabled(False)
        period_row.addWidget(self.btn_fly_period_min)
        form.addRow("帧周期:", period_row)

        self.lbl_fly_period_min = QLabel("相机最短帧周期: -")
        self.lbl_fly_period_min.setStyleSheet("color: #666;")
        self.lbl_fly_period_min.setWordWrap(True)
        self.lbl_fly_period_min.setToolTip(
            "由相机 FrameRate 上限计算；改变 ROI、曝光或读出模式后会更新"
        )
        form.addRow("", self.lbl_fly_period_min)

        self.spin_fly_blur = QDoubleSpinBox()
        self.spin_fly_blur.setRange(0.0, 10000.0)
        self.spin_fly_blur.setDecimals(3)
        self.spin_fly_blur.setValue(0.154)
        self.spin_fly_blur.setSuffix(" px")
        self.spin_fly_blur.setKeyboardTracking(False)
        self.spin_fly_blur.setAlignment(Qt.AlignmentFlag.AlignRight)
        form.addRow("模糊像素:", self.spin_fly_blur)

        self.spin_fly_pixel = QDoubleSpinBox()
        self.spin_fly_pixel.setRange(0.1, 100.0)
        self.spin_fly_pixel.setDecimals(3)
        self.spin_fly_pixel.setValue(6.5)
        self.spin_fly_pixel.setSuffix(" µm")
        self.spin_fly_pixel.setKeyboardTracking(False)
        self.spin_fly_pixel.setAlignment(Qt.AlignmentFlag.AlignRight)
        self.spin_fly_pixel.setToolTip(
            "相机像元大小，用于模糊/速度/曝光反算。连接相机后按型号查\n"
            "app\\pixel_sizes.json 自动填入；型号不在表里会弹窗询问一次，\n"
            "填完写回该文件，下次自动匹配；也可以在这里手动修改。"
        )
        form.addRow("像素大小:", self.spin_fly_pixel)

        # 物面标定与相机像元不是一回事：有放大率/标定值时填这里，留空则不记录。
        self.edit_object_pixel = QLineEdit("")
        self.edit_object_pixel.setPlaceholderText("可选，物面像元 µm")
        self.edit_object_pixel.setToolTip(
            "物面采样（µm/像素），用于区分相机物理像元与物面标定。\n"
            "已知放大率或做过标定时填写，会作为 object_pixel_size_um 写入 H5；\n"
            "留空表示未知，不写 0 也不猜。"
        )
        form.addRow("物面像元(µm):", self.edit_object_pixel)

        self.spin_fly_spacing = QDoubleSpinBox()
        self.spin_fly_spacing.setRange(0.0001, 100.0)
        self.spin_fly_spacing.setDecimals(4)
        self.spin_fly_spacing.setValue(0.1)
        self.spin_fly_spacing.setSuffix(" mm")
        self.spin_fly_spacing.setKeyboardTracking(False)
        self.spin_fly_spacing.setAlignment(Qt.AlignmentFlag.AlignRight)
        self.spin_fly_spacing.setToolTip(
            "沿飞扫方向相邻帧的间距 = 速度 × 相机帧周期；"
            "可在“反算：已知帧距”模式下设置它来反算速度"
        )
        form.addRow("帧距(mm):", self.spin_fly_spacing)

        self.combo_fly_known = self.mk_combo([
            "已知速度 → 算曝光",
            "已知曝光 → 算速度",
            "已知帧距 → 算速度",
        ])
        form.addRow("反算项:", self.combo_fly_known)
        g_param.setLayout(form); layout.addWidget(g_param)

        g_res = QGroupBox("计算结果"); f_res = QFormLayout()
        self.lbl_fly_result = QLabel("-")
        self.lbl_fly_result.setStyleSheet("font-weight: bold; color: #007BFF;")
        self.lbl_fly_result.setWordWrap(True)
        f_res.addRow("当前:", self.lbl_fly_result)
        self.lbl_fly_hint = QLabel("模糊(px) = 速度(mm/s) × 曝光(s) ÷ 0.0065 mm")
        self.lbl_fly_hint.setStyleSheet("color: #666;")
        self.lbl_fly_hint.setWordWrap(True)
        f_res.addRow("公式:", self.lbl_fly_hint)
        self.lbl_fly_plan = QLabel("连接相机后显示预计张数与位置")
        self.lbl_fly_plan.setWordWrap(True)
        self.lbl_fly_plan.setStyleSheet("color: #333;")
        f_res.addRow("预计:", self.lbl_fly_plan)
        self.lbl_fly_actual = QLabel("实际：尚未开始")
        self.lbl_fly_actual.setWordWrap(True)
        self.lbl_fly_actual.setStyleSheet("color: #333;")
        f_res.addRow("实际:", self.lbl_fly_actual)
        g_res.setLayout(f_res); layout.addWidget(g_res)

        g_path = QGroupBox("扫描路径预览")
        v_path = QVBoxLayout(g_path)
        v_path.setContentsMargins(6, 6, 6, 6)
        self.lbl_fly_preview = ClickablePreviewLabel("飞扫路径预览（点击放大）")
        self.lbl_fly_preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_fly_preview.setMinimumWidth(0)
        self.lbl_fly_preview.setMinimumHeight(240)
        self.lbl_fly_preview.setStyleSheet(
            "border: 1px dashed #aaa; background: #f9f9f9;"
        )
        v_path.addWidget(self.lbl_fly_preview)
        layout.addWidget(g_path)

        self.btn_fly_scan = QPushButton("🚀 开始飞行扫描")
        self.btn_fly_scan.setMinimumHeight(40)
        self.btn_fly_scan.setStyleSheet(
            "background:#8e44ad;color:white;font-weight:bold;"
        )
        layout.addWidget(self.btn_fly_scan)
        layout.addStretch()

    def mk_combo(self, items):
        c = QComboBox(); c.addItems(items); c.setEditable(True)
        c.lineEdit().setReadOnly(True); c.lineEdit().setAlignment(Qt.AlignmentFlag.AlignCenter)
        for i in range(c.count()): c.setItemData(i, Qt.AlignmentFlag.AlignCenter, Qt.ItemDataRole.TextAlignmentRole)
        return c

    def _on_stage_type_changed(self, name):
        """NewPort（XPS）才启用轴组选择；串口台仍显示初始化区。"""
        self.serial_stage_initialization.setVisible(name == "newports")
        is_xps = name == "NewPort"
        for combo in (self.combo_axis_x, self.combo_axis_y):
            combo.setEnabled(is_xps)
            combo.setToolTip(
                "选择本次扫描使用的两个 XPS 轴组（X/Y 各一个，不能相同）。"
                "切换后需重新连接位移台或重启程序才生效。"
                if is_xps
                else "该位移台不使用 XPS 轴组选择。"
            )

    def create_photon_panel(self):
        g = QGroupBox("光子数监测"); f = QFormLayout(); f.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        self.line_cam_max = QLabel("-"); self.line_cam_max.setAlignment(Qt.AlignmentFlag.AlignRight)
        f.addRow("相机饱和:", self.line_cam_max)

        self.line_global_max = QLabel("0"); self.line_global_max.setStyleSheet(STYLE_VAL_RED)
        self.line_global_max.setAlignment(Qt.AlignmentFlag.AlignRight)
        f.addRow("全图Max:", self.line_global_max)

        self.line_mouse_val = QLabel("0"); self.line_mouse_val.setStyleSheet(STYLE_VAL_BLUE)
        self.line_mouse_val.setAlignment(Qt.AlignmentFlag.AlignRight)
        f.addRow("鼠标Val:", self.line_mouse_val)
        g.setLayout(f); return g

    def create_big_btns(self):
        w = QWidget(); l = QGridLayout(w); l.setContentsMargins(0, 5, 0, 5)
        # 显式赋值
        self.btn_live = QPushButton("👁 启动"); self.btn_live.setStyleSheet("background:#27ae60;color:white;font-weight:bold;min-height:40px;")
        self.btn_cap = QPushButton("🔴 采集"); self.btn_cap.setStyleSheet("background:#c0392b;color:white;font-weight:bold;min-height:40px;")
        self.btn_save = QPushButton("💾 保存"); self.btn_save.setStyleSheet("background:#2980b9;color:white;font-weight:bold;min-height:40px;")
        l.addWidget(self.btn_live, 0, 0); l.addWidget(self.btn_cap, 0, 1); l.addWidget(self.btn_save, 0, 2)
        
        aux = QHBoxLayout()
        self.chk_log = QCheckBox("Log")
        self.chk_mask = QCheckBox("中心标记")
        self.spin_circle_diameter = QDoubleSpinBox()
        self.spin_circle_diameter.setRange(16, 10000)
        self.spin_circle_diameter.setDecimals(0)
        self.spin_circle_diameter.setSingleStep(10)
        self.spin_circle_diameter.setValue(1024)
        self.spin_circle_diameter.setSuffix(" px")
        self.spin_circle_diameter.setToolTip(
            "以图像中心为圆心的圆直径（像素）；十字线始终穿过图像中心"
        )
        aux.addWidget(self.chk_log)
        aux.addWidget(self.chk_mask)
        aux.addWidget(QLabel("直径"))
        aux.addWidget(self.spin_circle_diameter)
        l.addLayout(aux, 1, 0, 1, 3)
        return w

    def create_log_panel(self):
        w = QWidget(); l = QVBoxLayout(w); l.setContentsMargins(0,0,0,0); l.setSpacing(0)
        l.addWidget(QLabel("系统日志:"))
        self.txt_log = QPlainTextEdit(); self.txt_log.setReadOnly(True)
        self.txt_log.setMinimumHeight(64); self.txt_log.setMaximumHeight(120)
        self.txt_log.document().setMaximumBlockCount(500)
        l.addWidget(self.txt_log); return w

if __name__ == "__main__":
    app = QApplication(sys.argv)
    window = ModernUI()
    window.show()
    sys.exit(app.exec())
