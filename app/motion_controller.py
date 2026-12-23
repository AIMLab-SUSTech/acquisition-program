from abc import ABC, abstractmethod
import ctypes
from ctypes import create_string_buffer, c_uint
import os
import socket
import threading
import time

# XPS 的 newportxps 把 socket 超时写死为 3600 s，且同一连接没有命令锁；
# 这里按 socket 加锁并把单条命令超时限制为 10 s，避免取消扫描后旧命令
# 把新扫描永久卡死。
_XPS_SOCKET_LOCKS: dict[int, threading.RLock] = {}
_XPS_LOCKS_GUARD = threading.Lock()


def _xps_socket_lock(sock) -> threading.RLock:
    with _XPS_LOCKS_GUARD:
        return _XPS_SOCKET_LOCKS.setdefault(id(sock), threading.RLock())

class MotionController(ABC):
    def __init__(self):
        super().__init__()

    @abstractmethod
    def move_by(self, distance: float, axis: int):
        """相对移动: distance (mm), axis (0=X, 1=Y)"""
        pass

    @abstractmethod
    def move_to(self, position: float, axis: int):
        """绝对移动: position (mm), axis (0=X, 1=Y)"""
        pass

    @abstractmethod
    def get_position(self, axis: int) -> float:
        """获取当前位置: return mm"""
        pass


class smartact(MotionController):
    def __init__(self):
        super().__init__()
        try:
            from pylablib.devices import SmarAct
            devices = SmarAct.list_msc2_devices()
            if not devices:
                print('SmartAct: 未找到设备')
                self.motion = None
            else:
                print(f'SmartAct: 连接到 {devices[0]}')
                self.motion = SmarAct.MCS2(devices[0])
        except Exception as e:
            print(f'SmartAct 初始化失败: {e}')
            self.motion = None

    def move_by(self, distance, axis=0):
        if self.motion:
            # SmartAct 单位通常是米，这里做 mm -> m 转换
            self.motion.move_by(distance / 1000.0, axis=axis)

    def move_to(self, position, axis=0):
        if self.motion:
            self.motion.move_to(position / 1000.0, axis=axis)

    def get_position(self, axis=0):
        if self.motion:
            return self.motion.get_position(axis) * 1000.0
        return 0.0

    def home(self, axis=0):
        if self.motion:
            self.motion.home(axis=axis)

class xps(MotionController):
    """
    适配 newportxps 的 XPS 控制器类
    主要改进:
    1. 使用高层 NewportXPS 接口，自动读取 system.ini
    2. 使用 stages 字典管理轴组，避免手动初始化
    3. 智能状态检测，只在必要时 home

    连接参数默认取环境变量：``XPS_IP``（默认 Newport 出厂 192.168.0.254）、
    ``XPS_USER`` / ``XPS_PASSWORD``（默认 Administrator/Administrator）。
    """
    def __init__(self, IP=None, username=None, password=None):
        super().__init__()
        IP = IP or os.environ.get("XPS_IP", "192.168.0.254")
        username = username or os.environ.get("XPS_USER", "Administrator")
        password = password or os.environ.get("XPS_PASSWORD", "Administrator")
        self.ip = IP
        self.username = username
        self.password = password
        self.xps = None
        self.groups = []
        self.stages = {}  # 存储 stage 信息
        self._stage_to_axis = {}  # axis index 到 stage name 的映射
        self._axis_group = {}
        self._axis_posname = {}
        self._multi_group_axes = {}
        self._async_sid = None
        self._acq_motion_params_untrusted = False
        self._acq_motion_params_error = ""
        
        try:
            from newportxps import NewportXPS
            # 新版本会自动读取控制器上的 system.ini
            self.xps = NewportXPS(IP, username=username, password=password)
            print(f"XPS: 已连接到 {IP}")
            
        except Exception as e:
            print(f'XPS 初始化失败: {e}')
            print('尝试使用底层驱动...')
            self._init_lowlevel(IP, username, password)
        self._install_xps_socket_timeout()

    def _install_xps_socket_timeout(self, timeout: float = 10.0) -> None:
        """限制 newportxps 的单条 XPS 命令等待时间，并按 socket 串行化。

        newportxps 的 ``XPS.__sendAndReceive`` 每次把 socket 超时设成 3600 s；
        控制器偶发丢响应时，扫描线程会静默卡住数十分钟。这里替换成 10 s
        超时；同一 socket 上的命令用锁串行化，避免响应被另一个线程读走。
        """
        try:
            from newportxps.XPS_C8_drivers import XPS, bytes2str, str2bytes
        except Exception as exc:
            print(f"XPS 超时补丁不可用: {exc}")
            return
        if getattr(XPS, "_acq_timeout_patched", False):
            return

        def send_receive(driver_self, socket_id, command):
            sockets = getattr(driver_self, "_XPS__sockets", None)
            sock = sockets.get(socket_id) if sockets else None
            if sock is None:
                return -2, "invalid socket"
            with _xps_socket_lock(sock):
                try:
                    # 长 PVT 轨迹（37–42 s）可临时把该连接的命令超时调大；
                    # 默认仍是 10 s，避免普通命令静默卡住。
                    effective_timeout = float(
                        getattr(driver_self, "_acq_command_timeout", timeout)
                    )
                    sock.settimeout(effective_timeout)
                    sock.sendall(str2bytes(command))
                    ret = bytes2str(sock.recv(4096))
                    while ",EndOfAPI" not in ret:
                        chunk = bytes2str(sock.recv(4096))
                        if not chunk:
                            return -2, "connection closed"
                        ret += chunk
                except socket.timeout:
                    # 超时后关掉这条连接：晚到的响应会污染下一条命令，
                    # 必须让用户重新“断开/连接位移台”。
                    try:
                        sock.close()
                    except Exception:
                        pass
                    return -2, f"timeout after {effective_timeout:g}s; XPS socket closed"
                except OSError as exc:
                    try:
                        sock.close()
                    except Exception:
                        pass
                    return -2, str(exc)
            try:
                head, rest = ret[:-len(",EndOfAPI")].split(",", 1)
                return int(head), rest
            except Exception:
                return -2, ret

        XPS._XPS__sendAndReceive = send_receive
        XPS._acq_timeout_patched = True

    def _init_lowlevel(self, IP, username, password):
        """备用方案：使用底层驱动"""
        try:
            from newportxps.XPS_C8_drivers import XPS
            self._xps = XPS()
            self._sid = self._xps.TCP_ConnectToServer(IP, 5001, 10)
            
            if self._sid < 0:
                print(f"XPS 连接失败: 无效的 socket ID {self._sid}")
                self._sid = None
            else:
                err, msg = self._xps.Login(self._sid, username, password)
                if err != 0:
                    print(f"XPS 登录失败: 错误码 {err}, {msg}")
                    self._sid = None
                else:
                    print(f"XPS: 已通过底层驱动连接到 {IP}")
        except Exception as e:
            print(f'底层驱动初始化失败: {e}')
            self._xps = None
            self._sid = None

    def init_groups(self, group_list=[]):
        """
        初始化轴组（兼容旧代码）
        """
        if self.xps is not None:
            # 使用高层接口
            self._init_groups_highlevel(group_list)
        else:
            # 使用底层驱动
            self._init_groups_lowlevel(group_list)

    def _init_groups_highlevel(self, group_list):
        """使用高层 NewportXPS 接口初始化"""
        self.groups = []
        self._stage_to_axis = {}
        
        # 获取当前轴组状态
        status = self.xps.get_group_status()
        next_axis = 0
        
        for idx, group_name in enumerate(group_list):
            if group_name not in self.xps.groups:
                print(f"警告: 轴组 {group_name} 不在配置中")
                continue
            
            # 检查状态
            current_status = status.get(group_name, '')
            
            # 如果已经 Ready，直接使用
            if current_status.startswith('Ready'):
                print(f"轴组 {group_name} 已就绪 (状态: {current_status})，保持当前位置")
                self.groups.append(group_name)
                
                # 映射 axis 到对应的 stage
                group_info = self.xps.groups.get(group_name, {})
                positioners = group_info.get('positioners', [])
                if len(positioners) > 1:
                    self._multi_group_axes[group_name] = list(positioners)
                for posname in positioners:
                    stage_name = f"{group_name}.{posname}"
                    self._stage_to_axis[next_axis] = stage_name
                    self._axis_group[next_axis] = group_name
                    self._axis_posname[next_axis] = posname
                    print(f"  Axis {next_axis} -> Stage {stage_name}")
                    next_axis += 1
            else:
                # 需要初始化：只做 initialize，不自动 home。
                # 未知行程/润滑状态的轴不能自动 home，否则会全行程运动到参考点；
                # 未就绪时直接报错，要求现场先手动回零。
                print(f"轴组 {group_name} 未就绪 (状态: {current_status})，尝试初始化（不自动回零）")
                try:
                    self.xps.initialize_group(group_name)
                    deadline = time.monotonic() + 5.0
                    new_status = current_status
                    while time.monotonic() < deadline:
                        new_status = self.xps.get_group_status().get(group_name, '')
                        if new_status.startswith('Ready') or 'Not referenced' in new_status:
                            break
                        time.sleep(0.2)
                    if not new_status.startswith('Ready'):
                        raise RuntimeError(
                            f"轴组 {group_name} 初始化后仍未就绪（{new_status}）。"
                            "程序不会自动回零以免长距离运动；"
                            "请先在 XPS 上回零，再重新连接。"
                        )
                    print(f"轴组 {group_name} 初始化成功，无需 home")
                    self.groups.append(group_name)

                    # 映射 axis
                    group_info = self.xps.groups.get(group_name, {})
                    positioners = group_info.get('positioners', [])
                    if len(positioners) > 1:
                        self._multi_group_axes[group_name] = list(positioners)
                    for posname in positioners:
                        stage_name = f"{group_name}.{posname}"
                        self._stage_to_axis[next_axis] = stage_name
                        self._axis_group[next_axis] = group_name
                        self._axis_posname[next_axis] = posname
                        print(f"  Axis {next_axis} -> Stage {stage_name}")
                        next_axis += 1
                except RuntimeError:
                    raise
                except Exception as e:
                    raise RuntimeError(f"轴组 {group_name} 初始化失败: {e}") from e

    def _init_groups_lowlevel(self, group_list):
        """使用底层驱动初始化（原有逻辑的改进版）"""
        if not hasattr(self, '_xps') or self._sid is None:
            print("底层驱动未初始化")
            return
        
        self.groups = []
        
        for group_name in group_list:
            try:
                # 检查状态
                status_result = self._xps.GroupStatusGet(self._sid, group_name)
                # 状态码 10-19: Ready states
                # 状态码 42-46: Ready from various operations
                if status_result[0] == 0:
                    status_code = status_result[1]
                    
                    if (10 <= status_code < 20) or (42 <= status_code <= 46):
                        print(f"轴组 {group_name} 已就绪 (状态码: {status_code})，保持位置")
                        self.groups.append(group_name)
                        continue
                
                # 需要初始化
                print(f"轴组 {group_name} 需要初始化 (状态码: {status_result[1] if status_result[0] == 0 else 'unknown'})")
                
                # Kill -> Initialize (不 home)
                self._xps.GroupKill(self._sid, group_name)
                init_result = self._xps.GroupInitialize(self._sid, group_name)
                
                if init_result[0] == 0:
                    # 再次检查状态
                    status_result = self._xps.GroupStatusGet(self._sid, group_name)
                    if status_result[0] == 0 and 10 <= status_result[1] < 50:
                        print(f"轴组 {group_name} 初始化成功，跳过 home")
                        self.groups.append(group_name)
                    else:
                        print(f"轴组 {group_name} 初始化后需要 home (状态: {status_result[1]})")
                        print(f"如需 home，请手动调用底层命令")
                else:
                    print(f"轴组 {group_name} 初始化失败: {init_result}")
                    
            except Exception as e:
                print(f"处理轴组 {group_name} 时出错: {e}")

    def move_by(self, distance, axis):
        """相对移动"""
        if self.xps is not None:
            try:
                self.move_to(float(self.get_position(axis)) + float(distance), axis)
                return
            except Exception:
                pass
            # 使用高层接口
            stage_name = self._stage_to_axis.get(axis)
            if stage_name:
                try:
                    current_pos = self.xps.get_stage_position(stage_name)
                    target_pos = current_pos + distance
                    self.xps.move_stage(stage_name, target_pos)
                except Exception as e:
                    print(f"XPS 移动失败 (Axis {axis}, Stage {stage_name}): {e}")
            else:
                print(f"Axis {axis} 未映射到 stage")
        else:
            # 使用底层驱动（原有逻辑）
            self._move_by_lowlevel(distance, axis)

    def _move_by_lowlevel(self, distance, axis):
        """底层驱动的相对移动"""
        if axis < 0 or axis >= len(self.groups):
            return
        
        group_name = self.groups[axis]
        if not hasattr(self, '_xps') or self._sid is None:
            return
        
        try:
            # 获取当前位置
            pos_result = self._xps.GroupPositionCurrentGet(self._sid, group_name, 1)
            if pos_result[0] != 0 or len(pos_result) < 2 or pos_result[1] is None:
                print(f"XPS 无法获取位置 (Axis {axis})")
                return
            
            current_pos = pos_result[1]
            target_pos = current_pos + distance
            
            # 执行移动
            move_result = self._xps.GroupMoveAbsolute(self._sid, group_name, [target_pos])
            if move_result[0] != 0:
                print(f"XPS 移动失败 (Axis {axis}): 错误码 {move_result[0]}")
        except Exception as e:
            print(f"XPS 相对移动失败 (Axis {axis}): {e}")

    def move_to(self, position, axis):
        """绝对移动"""
        if self.xps is not None:
            group = self._axis_group.get(axis)
            if group in getattr(self, "_multi_group_axes", {}):
                try:
                    names = self._multi_group_axes[group]
                    ret = self.xps._xps.GroupPositionCurrentGet(
                        self.xps._sid, group, len(names)
                    )
                    if ret[0] != 0:
                        raise RuntimeError(f"读取 {group} 位置失败: {ret}")
                    vals = list(ret[1:])
                    posname = self._axis_posname.get(axis)
                    vals[names.index(posname)] = float(position)
                    self.xps.move_group(
                        group, **{n.lower(): v for n, v in zip(names, vals)}
                    )
                    return
                except Exception as e:
                    print(f"XPS 组移动失败 (Axis {axis}, Group {group}): {e}")
                    return
            # 使用高层接口
            stage_name = self._stage_to_axis.get(axis)
            if stage_name:
                try:
                    self.xps.move_stage(stage_name, position)
                except Exception as e:
                    print(f"XPS 移动失败 (Axis {axis}, Stage {stage_name}): {e}")
            else:
                print(f"Axis {axis} 未映射到 stage")
        else:
            # 使用底层驱动（原有逻辑）
            self._move_to_lowlevel(position, axis)

    def _move_to_lowlevel(self, position, axis):
        """底层驱动的绝对移动"""
        if axis < 0 or axis >= len(self.groups):
            return
        
        group_name = self.groups[axis]
        if not hasattr(self, '_xps') or self._sid is None:
            return
        
        try:
            move_result = self._xps.GroupMoveAbsolute(self._sid, group_name, [position])
            if move_result[0] != 0:
                print(f"XPS 移动失败 (Axis {axis}): 错误码 {move_result[0]}")
        except Exception as e:
            print(f"XPS 绝对移动失败 (Axis {axis}): {e}")

    def get_position(self, axis):
        """获取当前位置"""
        if self.xps is not None:
            # 使用高层接口
            stage_name = self._stage_to_axis.get(axis)
            if stage_name:
                try:
                    return self.xps.get_stage_position(stage_name)
                except Exception as e:
                    print(f"XPS 读取位置失败 (Axis {axis}, Stage {stage_name}): {e}")
                    return 0.0
            else:
                print(f"Axis {axis} 未映射到 stage")
                return 0.0
        else:
            # 使用底层驱动
            return self._get_position_lowlevel(axis)

    def _get_position_lowlevel(self, axis):
        """底层驱动获取位置"""
        if axis < 0 or axis >= len(self.groups):
            return 0.0
        
        group_name = self.groups[axis]
        if not hasattr(self, '_xps') or self._sid is None:
            return 0.0
        
        try:
            pos_result = self._xps.GroupPositionCurrentGet(self._sid, group_name, 1)
            if pos_result[0] != 0 or len(pos_result) < 2 or pos_result[1] is None:
                return 0.0
            return pos_result[1]
        except Exception as e:
            print(f"XPS 读取位置失败 (Axis {axis}): {e}")
            return 0.0

    # ---- 飞行扫描辅助（速度、行程余量、急停） ----
    def axis_stage(self, axis):
        """逻辑轴 0/1 对应的 stage 名（如 Group3.Pos）。"""
        return self._stage_to_axis.get(axis)

    def axis_group(self, axis):
        stage = self.axis_stage(axis)
        return stage.split('.')[0] if stage else None

    def axis_limits(self, axis):
        """返回该轴的软限位 (low, high)，单位 mm；未知时返回 (None, None)。"""
        stage = self.axis_stage(axis)
        if stage and self.xps is not None:
            info = self.xps.stages.get(stage, {})
            return info.get('low_limit'), info.get('high_limit')
        return None, None

    def axis_margin(self, axis):
        """当前位置到最近软限位的距离（mm），用于挑选余量更大的飞扫轴。"""
        low, high = self.axis_limits(axis)
        if low is None or high is None:
            return None
        position = float(self.get_position(axis))
        return min(position - float(low), float(high) - position)

    def mark_motion_params_untrusted(self, reason):
        """记录飞扫速度/加速度恢复失败，阻止下一次自动运动。"""
        self._acq_motion_params_untrusted = True
        self._acq_motion_params_error = str(reason)

    def clear_motion_params_untrusted(self):
        self._acq_motion_params_untrusted = False
        self._acq_motion_params_error = ""

    def axis_accel_exact(self, axis):
        """仅返回 SGamma 实际读回加速度；读取失败返回 None（不回退到台子最大值）。"""
        stage = self.axis_stage(axis)
        if stage and self.xps is not None:
            try:
                ret, _velo, accl, _jt0, _jt1 = (
                    self.xps._xps.PositionerSGammaParametersGet(
                        self.xps._sid, stage
                    )
                )
                if ret == 0 and accl is not None:
                    return float(accl)
            except Exception:
                pass
        return None

    def axis_accel(self, axis):
        """该轴当前 SGamma 加速度（mm/s²），未知时返回 None。

        不能读 ``newportxps`` 的 ``stages[stage]['max_accel']``：那是
        system.ini 里的台子最大加速度（Group6 为 450），而控制器实际 MOVE
        参数（网页 Active values / ``PositionerSGammaParametersGet``）是 600。
        """
        stage = self.axis_stage(axis)
        if stage and self.xps is not None:
            try:
                ret, _velo, accl, _jt0, _jt1 = (
                    self.xps._xps.PositionerSGammaParametersGet(
                        self.xps._sid, stage
                    )
                )
                if ret == 0 and accl:
                    return float(accl)
            except Exception:
                pass
            info = self.xps.stages.get(stage, {})
            return info.get('max_accel')
        return None

    def axis_max_acceleration(self, axis):
        """该轴控制器允许的最大加速度（mm/s²），未知时返回 None。"""
        stage = self.axis_stage(axis)
        if stage and self.xps is not None:
            try:
                ret, _vmax, amax = (
                    self.xps._xps.PositionerMaximumVelocityAndAccelerationGet(
                        self.xps._sid, stage
                    )
                )
                if ret == 0 and amax:
                    return float(amax)
            except Exception:
                pass
            info = self.xps.stages.get(stage, {})
            return info.get('max_accel')
        return None

    def axis_max_velocity(self, axis):
        """该轴硬件允许的最大速度（mm/s），未知时返回 None。"""
        stage = self.axis_stage(axis)
        if stage and self.xps is not None:
            try:
                ret, vmax, _amax = (
                    self.xps._xps.PositionerMaximumVelocityAndAccelerationGet(
                        self.xps._sid, stage
                    )
                )
                if ret == 0 and vmax:
                    return float(vmax)
            except Exception:
                pass
            info = self.xps.stages.get(stage, {})
            return info.get('max_velo', info.get('max_vel'))
        return None

    def axis_velocity(self, axis):
        """该轴当前设定速度（mm/s），读取失败返回 None。"""
        stage = self.axis_stage(axis)
        if stage and self.xps is not None:
            try:
                ret, velo, accl, jt0, jt1 = self.xps._xps.PositionerSGammaParametersGet(
                    self.xps._sid, stage
                )
                if ret != 0 or velo is None:
                    return None
                return float(velo)
            except Exception:
                return None
        return None

    def set_axis_velocity(self, axis, velocity):
        """设置单轴运动速度（mm/s），用于飞扫匀速段。"""
        stage = self.axis_stage(axis)
        if stage and self.xps is not None:
            vmax = self.axis_max_velocity(axis)
            if vmax:
                velocity = min(float(velocity), float(vmax))
            self.xps.set_velocity(stage, float(velocity))
            return True
        return False

    def set_axis_acceleration(self, axis, acceleration):
        """设置单轴 SGamma 加速度（mm/s²），沿用当前速度/抖动参数。"""
        stage = self.axis_stage(axis)
        if stage and self.xps is not None:
            amax = self.axis_max_acceleration(axis)
            if amax:
                acceleration = min(float(acceleration), float(amax))
            ret, velo, _old_acc, jt0, jt1 = (
                self.xps._xps.PositionerSGammaParametersGet(
                    self.xps._sid, stage
                )
            )
            if ret != 0:
                raise RuntimeError(f"SGamma 参数读取失败: {ret}")
            ret, msg = self.xps._xps.PositionerSGammaParametersSet(
                self.xps._sid, stage, float(velo), float(acceleration),
                float(jt0), float(jt1)
            )
            if ret != 0:
                raise RuntimeError(f"SGamma 加速度设置失败: {ret} {msg}")
            return True
        return False

    def ensure_async_connection(self):
        """建立第二条 XPS 连接：移动命令会阻塞到运动结束，放在该连接上执行，
        主连接即可在运动过程中持续读取位置。"""
        if getattr(self, "_async_sid", None):
            return True
        from newportxps.XPS_C8_drivers import XPS
        self._async_driver = XPS()
        host = getattr(self.xps, "host", None)
        sid = self._async_driver.TCP_ConnectToServer(host, 5001, 10)
        if sid < 0:
            raise RuntimeError("XPS 异步控制连接失败")
        err, msg = self._async_driver.Login(sid, self.username, self.password)
        # 错误码 -123 表示该用户已在主连接上登录；XPS 仍允许通过该 socket
        # 下发运动命令，因此不作为失败处理。
        if err not in (0, -123):
            raise RuntimeError(f"XPS 异步控制登录失败: 错误码 {err}")
        self._async_sid = sid
        return True

    def move_axis_async(self, axis, target):
        """在异步连接上做绝对移动；该调用会阻塞到运动完成，应由调用线程执行。"""
        self.ensure_async_connection()
        group = self._axis_group.get(axis)
        if group in getattr(self, "_multi_group_axes", {}):
            names = self._multi_group_axes[group]
            ret = self._async_driver.GroupPositionCurrentGet(
                self._async_sid, group, len(names)
            )
            if ret[0] != 0:
                return ret[0]
            vals = list(ret[1:])
            posname = self._axis_posname.get(axis)
            vals[names.index(posname)] = float(target)
            err, _ = self._async_driver.GroupMoveAbsolute(
                self._async_sid, group, vals
            )
            return err
        stage = self.axis_stage(axis)
        err, ret = self._async_driver.GroupMoveAbsolute(
            self._async_sid, stage, [float(target)]
        )
        return err

    def abort_axis(self, axis):
        """立即停止该轴运动。"""
        group = self.axis_group(axis)
        if group and self.xps is not None:
            try:
                self.xps.abort_group(group)
            except Exception as e:
                print(f"停止轴 {axis} 失败: {e}")

    def status_report(self):
        """返回状态报告"""
        if self.xps is not None:
            # 使用高层接口
            try:
                report = self.xps.status_report()
                return {
                    "report": report,
                    "groups": self.groups,
                    "stages": list(self._stage_to_axis.values())
                }
            except Exception as e:
                print(f"获取状态报告失败: {e}")
                return {"groups": self.groups}
        else:
            # 使用底层驱动（原有逻辑）
            return self._status_report_lowlevel()

    def _status_report_lowlevel(self):
        """底层驱动状态报告"""
        if not hasattr(self, '_xps') or self._sid is None:
            return {}
        
        try:
            err, uptime = self._xps.ElapsedTimeGet(self._sid)
            if err != 0:
                uptime = 0
            
            err, firmware = self._xps.FirmwareVersionGet(self._sid)
            if err != 0:
                firmware = "Unknown"
            
            return {
                "uptime": uptime,
                "firmware": firmware,
                "groups": self.groups
            }
        except Exception as e:
            print(f"获取状态报告失败: {e}")
            return {}

    def set_velocity(self, stage: str = None, velocity: float = 2.5, 
                     acceleration: float = None, min_jerktime: float = None,
                     max_jerktime: float = None):
        """设置速度参数"""
        if self.xps is not None and hasattr(self.xps, 'set_velocity'):
            try:
                self.xps.set_velocity(stage, velocity, acceleration, 
                                     min_jerktime, max_jerktime)
            except Exception as e:
                print(f"设置速度失败: {e}")
        else:
            print("set_velocity 仅在高层接口中可用")

            return {}

    def close(self):
        """断开 XPS 主连接和飞扫用的异步连接，允许之后重新连接。"""
        async_driver = getattr(self, "_async_driver", None)
        async_sid = getattr(self, "_async_sid", None)
        if async_driver is not None and async_sid is not None:
            try:
                async_driver.TCP_CloseSocket(async_sid)
            except Exception as e:
                print(f"关闭 XPS 异步连接失败: {e}")
        self._async_driver = None
        self._async_sid = None

        if self.xps is not None:
            try:
                self.xps.disconnect()
            except Exception as e:
                print(f"关闭 XPS 主连接失败: {e}")
            self.xps = None

        low = getattr(self, "_xps", None)
        sid = getattr(self, "_sid", None)
        if low is not None and sid is not None:
            try:
                low.TCP_CloseSocket(sid)
            except Exception as e:
                print(f"关闭 XPS 底层连接失败: {e}")
        self._sid = None
        self.groups = []
        self._stage_to_axis = {}

import ctypes
from ctypes import create_string_buffer, c_uint

class nators():
    def __init__(self):
        super().__init__()
        dll_path = 'C:/Windows/System32/NTControl.dll'
        self._x = 0.0  # 【新增】防止报错
        self._y = 0.0  # 【新增】防止报错
        # 加载 DLL
        try:
            self.stage_dll = ctypes.CDLL(dll_path)
            print(f"成功加载 DLL: {dll_path}")
        except Exception as e:
            print(f"加载 DLL 时发生错误: {e}")
            self.stage_dll = None

        # 定义 C 数据类型
        self.NT_STATUS = ctypes.c_int
        self.NT_INDEX = ctypes.c_uint

        # 设置 NT_GotoPositionRelative_S 函数的参数类型
        if self.stage_dll:
            self.stage_dll.NT_GotoPositionRelative_S.argtypes = [
                self.NT_INDEX,  # systemIndex
                self.NT_INDEX,  # channelIndex
                ctypes.c_int  # diff
            ]

            self.stage_dll.NT_GotoPositionRelative_S.restype = self.NT_STATUS

        self.system_index = None

    def get_position(self, axis):
        return self._x if axis == 0 else self._y

    def open_system(self, system_locator='usb:id:0685782677', options="sync"):
        """打开系统并返回系统索引"""
        try:
            system_index = self.NT_INDEX(0)
            options_encoded = options.encode('utf-8')

            result = self.stage_dll.NT_OpenSystem(
                ctypes.byref(system_index),
                system_locator.encode('utf-8'),
                options_encoded
            )

            if result == 0:
                self.system_index = system_index.value
                print(f"成功连接到系统: {system_locator}")
                return self.system_index
            else:
                print(f"Error: Failed to open system, result code {result}")
                return None
        except Exception as e:
            print(f"在打开系统时发生错误: {e}")
            return None

    def close_system(self):
        try:
            result = self.stage_dll.NT_CloseSystem(self.NT_INDEX(self.system_index))
            if result == 0:
                self.system_index = None
            return result
        except Exception as e:
            print(f"在关闭系统时发生错误: {e}")
            return None

    def call_nt_find_systems(self, options=""):
        """查找可用系统并返回系统定位符列表"""
        try:
            options_encoded = options.encode('utf-8')

            out_buffer_size = 4096
            out_buffer = create_string_buffer(out_buffer_size)

            io_buffer_size = c_uint(out_buffer_size)

            result = self.stage_dll.NT_FindSystems(options_encoded, out_buffer, ctypes.byref(io_buffer_size))

            actual_size = io_buffer_size.value

            result_data = out_buffer.raw[:actual_size]
            print(f"成功找到系统: {result_data}")
            return result_data
        except Exception as e:
            print(f"查找系统时发生错误: {e}")
            return None

    def move_by(self, distance, axis):
        """ input:distance(mm)
            channel(正放): 2 垂直方向 1 水平方向 0 前后方向 """

        channel = [1, 2, 0]
        try:
            if self.system_index is None:
                print("系统未打开，无法移动")
                return

            diff_nanometers = int(distance * 1e6)

            result = self.stage_dll.NT_GotoPositionRelative_S(self.system_index, channel[axis],
                                                              ctypes.c_int(diff_nanometers))

            if result == 0:
                print(f"成功将通道 {channel[axis]} 移动 {distance} 毫米")
            else:
                print(f"错误: 无法移动通道 {channel[axis]}，错误代码: {result}")
        except Exception as e:
            print(f"移动定位台时发生错误: {e}")


if __name__ == "__main__":
    a = xps()
    a.init_groups(['Group1', 'Group2'])
    a.move_by(0.1, 0)
    # print(a.status_report())
    # a.kill_all_groups()
