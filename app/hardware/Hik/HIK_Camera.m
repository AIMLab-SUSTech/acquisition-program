classdef HIK_Camera < handle
    % 海康 MVS 相机 MATLAB 驱动（纯 MATLAB，调用官方 .NET SDK）。
    % Windows 64 位 MATLAB + MVS（net40 版 MvCameraControl.Net.dll）。
    % 自动搜索 MVS 安装目录（注册表 / MVS_ROOT / 常见路径），也可第三个参数指定 DLL。
    %
    % cam = HIK_Camera('D:\Images');       % 自动连接、打开，默认第 1 台
    % cam.Camera_Set_exposure_time(0.02);  % 秒
    % Img = cam.Camera_GetImage();         % 第一次读图自动开流
    % cam.Camera_Save_Img('test', 'tif');
    % delete(cam);
    %
    % 接口名与 HIK_Camera 保持一致：Camera_Connect / Camera_Open /
    % Camera_Start_Acquisition / Camera_Stop_Acquisition / Camera_Flush_ImageQueue /
    % Camera_GetImage / Camera_Set_exposure_time / Camera_Get_exposure_time /
    % Camera_Get_frame_period / Camera_Get_bit_depth / Camera_Set_PixelClock /
    % Camera_Save_Img / Camera_Close / Camera_DisConnect。
    %
    % Img 维度 [高度, 宽度] 或 [高度, 宽度, 3]；Mono10/12/16 保留原始 uint16 数值。

    properties
        ImgFileSave_path;
        CameraLib_path = '';
        CameraLib_floder_name = 'Camera_Lib'; % 保留原示例中的拼写
        dll_name = 'MvCameraControl.Net.dll';
        Camera_index = 1;       % MATLAB 索引从 1 开始；Python 从 0 开始
        Timeout_ms = 1000;      % 读图下限；长曝光自动延长等待
    end

    properties (SetAccess = private)
        handle_camera = [];
        Camera_Parameter = struct();
        Camera_ImageFrame = uint8([]); % SDK 原始字节
        Camera_ImageData = [];
        Camera_ImageData_2D = [];       % 单色帧；彩色帧时为空
        Image_Height = 0;
        Image_Width = 0;
        Flag_Is_CameraOpen = false;
        Flag_Is_CameraConnect = false;
        Flag_Is_CameraAcquiring = false;
        Framerate = 0;
        exposure_time = 0.003;  % 对外始终用秒，SDK 使用微秒
        array_size = [0, 0];
        array_center = [0, 0];  % 当前 ROI 中心相对完整传感器中心的偏移
        maxWidth = 0;
        maxHeight = 0;
        BitDepth = 0;
        Frame_period = 0;
    end

    properties (Access = private)
        SDK_Assembly = [];
        SDK_Acquired = false;
        Device_Created = false;
        Device_Opened = false;
        Frame_Buffer = [];     % 非托管内存，关闭时释放
        Frame_Buffer_Size = 0;
    end

    methods
        function self = HIK_Camera(FileSave_path, Camera_index, CameraLib_path, AutoOpen)
            % 第三个参数可指定 DLL 文件或其所在目录。
            % AutoOpen=false 用于先创建对象再手动连接，默认 true。
            if nargin < 1 || isempty(FileSave_path)
                FileSave_path = fullfile(pwd, 'ImgFileSave_folder');
            end
            if nargin >= 2 && ~isempty(Camera_index)
                self.Camera_index = Camera_index;
            end
            if nargin >= 3 && ~isempty(CameraLib_path)
                self.CameraLib_path = char(CameraLib_path);
            end
            if nargin < 4
                AutoOpen = true;
            end
            self.Creat_folder(FileSave_path);
            if AutoOpen
                try
                    self.Camera_Open();
                catch err
                    self.Camera_DisConnect();
                    rethrow(err);
                end
            end
        end

        function delete(self)
            self.Camera_DisConnect();
        end

        function flag = Camera_Connect(self)
            if self.Flag_Is_CameraConnect
                flag = true;
                return;
            end
            validateattributes(self.Camera_index, {'numeric'}, ...
                {'scalar', 'integer', 'positive', 'finite'});
            self.Load_Lib();
            try
                HIK_Camera.SDK_Reference(1);
                self.SDK_Acquired = true;
                devices = self.New_SDK_Struct('MV_CC_DEVICE_INFO_LIST');
                % 同时枚举 USB 和 GigE；不同于 Python 的 USB 优先回退。
                layer = bitor(uint32(double(MvCamCtrl.NET.MyCamera.MV_USB_DEVICE)), ...
                    uint32(double(MvCamCtrl.NET.MyCamera.MV_GIGE_DEVICE)));
                [ret, devices] = MvCamCtrl.NET.MyCamera.MV_CC_EnumDevices_NET(layer, devices);
                self.Check_Status(ret, '枚举相机');
                count = double(devices.nDeviceNum);
                if self.Camera_index > count
                    error('HIK_Camera:DeviceNotFound', ...
                        '发现 %d 台相机，Camera_index=%d；请检查连接、驱动和索引。', ...
                        count, self.Camera_index);
                end
                infoType = self.SDK_Type('MV_CC_DEVICE_INFO');
                info = System.Runtime.InteropServices.Marshal.PtrToStructure( ...
                    devices.pDeviceInfo(self.Camera_index), infoType);
                self.handle_camera = MvCamCtrl.NET.MyCamera();
                [ret, info] = self.handle_camera.MV_CC_CreateDevice_NET(info);
                self.Check_Status(ret, '创建设备句柄');
                self.Device_Created = true;
                self.Check_Status(self.handle_camera.MV_CC_OpenDevice_NET(), '打开设备');
                self.Device_Opened = true;
                self.Camera_Parameter.device_info = info;
                if uint32(double(info.nTLayerType)) == uint32(double(MvCamCtrl.NET.MyCamera.MV_GIGE_DEVICE))
                    packetSize = self.handle_camera.MV_CC_GetOptimalPacketSize_NET();
                    if packetSize > 0
                        ret = self.handle_camera.MV_CC_SetIntValueEx_NET( ...
                            'GevSCPSPacketSize', int64(packetSize));
                        self.Warn_Status(ret, '设置 GigE 包大小');
                    end
                end
                self.Flag_Is_CameraConnect = true;
            catch err
                self.Camera_DisConnect();
                rethrow(err);
            end
            flag = true;
        end

        function flag = Camera_Open(self)
            if self.Flag_Is_CameraOpen
                flag = true;
                return;
            end
            self.Camera_Connect();
            try
                % 与 Python 一样采用连续主动取帧，关闭外部/软件触发。
                self.Check_Status(self.handle_camera.MV_CC_SetEnumValue_NET( ...
                    'AcquisitionMode', uint32(2)), '设置连续采集模式');
                self.Check_Status(self.handle_camera.MV_CC_SetEnumValue_NET( ...
                    'TriggerMode', uint32(0)), '关闭触发模式');
                % 优先 Mono12，其次 Mono10；均不支持时检查当前格式。
                ret = self.handle_camera.MV_CC_SetEnumValue_NET('PixelFormat', uint32(hex2dec('01100005')));
                if ret ~= 0
                    self.handle_camera.MV_CC_SetEnumValue_NET('PixelFormat', uint32(hex2dec('01100003')));
                end
                self.Update_Image_Info();
                self.Flag_Is_CameraOpen = true;
                self.Camera_Set_exposure_time(self.exposure_time);
                self.Camera_Get_frame_period();
            catch err
                self.Camera_DisConnect();
                rethrow(err);
            end
            flag = true;
        end

        function flag = Camera_Start_Acquisition(self)
            self.Require_Open();
            if self.Flag_Is_CameraAcquiring
                flag = true;
                return;
            end
            self.Update_Image_Info();
            self.Allocate_Buffer();
            % 队列只保留最新一帧，连续预览时避免积累旧帧。
            strategy = System.Enum.ToObject(self.SDK_Type('MV_GRAB_STRATEGY'), int32(1));
            self.Check_Status(self.handle_camera.MV_CC_SetGrabStrategy_NET(strategy), '设置最新帧策略');
            self.Check_Status(self.handle_camera.MV_CC_StartGrabbing_NET(), '开始采集');
            self.Flag_Is_CameraAcquiring = true;
            self.Camera_Get_frame_period();
            flag = true;
        end

        function flag = Camera_Stop_Acquisition(self)
            if self.Flag_Is_CameraAcquiring
                self.Check_Status(self.handle_camera.MV_CC_StopGrabbing_NET(), '停止采集');
                self.Flag_Is_CameraAcquiring = false;
            end
            flag = true;
        end

        function flag = Camera_Flush_ImageQueue(self)
            % 清除已完成帧。正在曝光的帧仍可能在清空后到达。
            flag = false;
            if self.Flag_Is_CameraAcquiring
                self.Check_Status(self.handle_camera.MV_CC_ClearImageBuffer_NET(), '清空图像缓存');
                flag = true;
            end
        end

        function Img = Camera_GetImage(self)
            % 第一次读图自动开流；超时直接报错，不返回全零假图。
            self.Camera_Start_Acquisition();
            validateattributes(self.Timeout_ms, {'numeric'}, ...
                {'scalar', 'positive', 'finite', '<=', double(intmax('int32'))});
            waitMs = max(double(self.Timeout_ms), ceil(self.exposure_time * 1000) + 1000);
            if waitMs > double(intmax('int32'))
                error('HIK_Camera:TimeoutRange', '曝光时间超过 SDK 等待时间范围。');
            end
            frame = self.New_SDK_Struct('MV_FRAME_OUT_INFO_EX');
            [ret, frame] = self.handle_camera.MV_CC_GetOneFrameTimeout_NET( ...
                self.Frame_Buffer, uint32(self.Frame_Buffer_Size), frame, int32(waitMs));
            self.Check_Status(ret, '读取图像（请检查曝光、连接或 Timeout_ms）');
            nBytes = double(frame.nFrameLen);
            if nBytes <= 0 || nBytes > self.Frame_Buffer_Size
                error('HIK_Camera:FrameLength', 'SDK 返回的帧长度无效：%d。', nBytes);
            end
            data = NET.createArray('System.Byte', nBytes);
            System.Runtime.InteropServices.Marshal.Copy(self.Frame_Buffer, data, int32(0), int32(nBytes));
            raw = uint8(data);
            width = double(frame.nWidth);
            height = double(frame.nHeight);
            pixelType = uint32(double(frame.enPixelType));
            Img = HIK_Camera.Decode_Frame(raw, width, height, pixelType);
            self.Camera_ImageFrame = raw;
            self.Camera_ImageData = Img;
            if ndims(Img) == 2
                self.Camera_ImageData_2D = Img;
            else
                self.Camera_ImageData_2D = [];
            end
            self.Image_Width = width;
            self.Image_Height = height;
            self.array_size = [width, height];
            self.Camera_Parameter.frame_info = frame;
        end

        function flag = Camera_Set_exposure_time(self, time)
            % 秒 -> 微秒；关闭自动曝光，按设备范围限幅，回读实际值。
            self.Require_Open();
            validateattributes(time, {'numeric'}, {'scalar', 'real', 'positive', 'finite'});
            self.Check_Status(self.handle_camera.MV_CC_SetEnumValue_NET( ...
                'ExposureAuto', uint32(0)), '关闭自动曝光');
            value = self.Get_Float('ExposureTime');
            exposureUs = min(max(double(time) * 1e6, double(value.fMin)), double(value.fMax));
            self.Check_Status(self.handle_camera.MV_CC_SetFloatValue_NET( ...
                'ExposureTime', single(exposureUs)), '设置曝光时间');
            self.Camera_Get_exposure_time();
            self.Camera_Get_frame_period();
            if self.Flag_Is_CameraAcquiring
                self.Camera_Flush_ImageQueue();
            end
            flag = true;
        end

        function time = Camera_Get_exposure_time(self)
            self.Require_Open();
            value = self.Get_Float('ExposureTime');
            self.exposure_time = double(value.fCurValue) / 1e6;
            time = self.exposure_time;
        end

        function period = Camera_Get_frame_period(self)
            self.Require_Open();
            % 优先实际输出帧率，再回退到配置帧率。
            names = {'ResultingFrameRate', 'AcquisitionFrameRate'};
            self.Framerate = 0;
            self.Frame_period = 0;
            for k = 1:numel(names)
                value = self.New_SDK_Struct('MVCC_FLOATVALUE');
                [ret, value] = self.handle_camera.MV_CC_GetFloatValue_NET(names{k}, value);
                if ret == 0 && value.fCurValue > 0
                    self.Framerate = double(value.fCurValue);
                    self.Frame_period = 1 / self.Framerate;
                    break;
                end
            end
            period = self.Frame_period; % 秒；两节点均不可用时为 0
        end

        function bits = Camera_Get_bit_depth(self)
            self.Require_Open();
            [pixelType, ~] = self.Get_Pixel_Format();
            [self.BitDepth, ~] = HIK_Camera.Pixel_Description(pixelType);
            bits = self.BitDepth;
        end

        function flag = Camera_Set_PixelClock(~, ~)
            % IDS 特有接口。海康无统一的 PixelClock 节点，不能直接迁移。
            flag = false;
            warning('HIK_Camera:PixelClockUnsupported', ...
                '海康 MVS 不提供通用 PixelClock 设置，此调用未修改相机参数。');
        end

        function flag = Camera_Save_Img(self, Save_file_name, Save_file_type)
            if nargin < 3 || isempty(Save_file_type)
                Save_file_type = 'png';
            end
            if isempty(self.Camera_ImageData)
                error('HIK_Camera:NoImage', '请先调用 Camera_GetImage 获取图像。');
            end
            self.Creat_folder(self.ImgFileSave_path);
            fileType = lower(char(Save_file_type));
            if startsWith(fileType, '.')
                fileType = fileType(2:end);
            end
            savePath = fullfile(self.ImgFileSave_path, [char(Save_file_name), '.', fileType]);
            Img_data = self.Camera_ImageData; %#ok<NASGU> 与 IDS 的 MAT 变量名一致
            if strcmp(fileType, 'mat')
                save(savePath, 'Img_data');
            else
                % JPG/BMP 不保存高位深原值；明确拒绝隐式压缩成 8 位。
                if isa(self.Camera_ImageData, 'uint16') && ...
                        ~ismember(fileType, {'png', 'tif', 'tiff'})
                    error('HIK_Camera:SaveBitDepth', ...
                        'uint16 图像请保存为 png、tif、tiff 或 mat。');
                end
                imwrite(self.Camera_ImageData, savePath);
            end
            flag = true;
        end

        function flag = Camera_Close(self)
            % 关闭即停止采集、关闭设备、销毁句柄；可再次 Camera_Open。
            flag = self.Camera_DisConnect();
        end

        function flag = Camera_DisConnect(self)
            % 幂等清理；尽量完成全部步骤，各失败步骤保留状态供重试。
            flag = true;
            if self.Device_Opened
                if self.Flag_Is_CameraAcquiring
                    ret = self.handle_camera.MV_CC_StopGrabbing_NET();
                    flag = self.Warn_Status(ret, '停止采集') && flag;
                    if ret == 0
                        self.Flag_Is_CameraAcquiring = false;
                    end
                end
                ret = self.handle_camera.MV_CC_CloseDevice_NET();
                flag = self.Warn_Status(ret, '关闭设备') && flag;
                if ret == 0
                    self.Device_Opened = false;
                    self.Flag_Is_CameraOpen = false;
                    self.Flag_Is_CameraConnect = false;
                    self.Flag_Is_CameraAcquiring = false;
                end
            end
            if self.Device_Created && ~self.Device_Opened
                ret = self.handle_camera.MV_CC_DestroyDevice_NET();
                flag = self.Warn_Status(ret, '销毁设备句柄') && flag;
                if ret == 0
                    self.Device_Created = false;
                end
            end
            if ~self.Device_Opened
                self.Free_Buffer();
            end
            if ~self.Device_Created
                self.handle_camera = [];
                if self.SDK_Acquired
                    HIK_Camera.SDK_Reference(-1);
                    self.SDK_Acquired = false;
                end
            end
        end

        function self = Creat_folder(self, FileSave_path)
            if nargin < 2 || isempty(FileSave_path)
                FileSave_path = fullfile(pwd, 'ImgFileSave_folder');
            end
            self.ImgFileSave_path = char(FileSave_path);
            if exist(self.ImgFileSave_path, 'dir') ~= 7
                [ok, msg] = mkdir(self.ImgFileSave_path);
                if ~ok
                    error('HIK_Camera:SaveFolder', '无法创建保存目录：%s', msg);
                end
            end
        end

        function self = Load_Lib(self)
            if ~ispc || ~strcmp(computer('arch'), 'win64')
                error('HIK_Camera:Platform', '本类需要 Windows 64 位 MATLAB 和 MVS SDK。');
            end
            localDir = fileparts(mfilename('fullpath'));
            roots = {fullfile(getenv('ProgramFiles(x86)'), 'MVS'), ...
                fullfile(getenv('ProgramFiles'), 'MVS')};
            % 允许自定义安装（本机为 E:\hikvision\MVS），支持环境变量与注册表
            envRoot = getenv('MVS_ROOT');
            if isempty(envRoot)
                envRoot = getenv('MVS_PATH');
            end
            if ~isempty(envRoot)
                roots{end+1} = envRoot; %#ok<AGROW>
            end
            roots = [roots, HIK_Camera.Registry_Roots(), {'E:\hikvision\MVS'}];
            roots = unique(roots(~cellfun(@isempty, roots)));
            candidates = {};
            if ~isempty(self.CameraLib_path)
                if exist(self.CameraLib_path, 'dir') == 7
                    candidates = {fullfile(self.CameraLib_path, self.dll_name)};
                else
                    candidates = {self.CameraLib_path};
                end
            else
                candidates = {fullfile(localDir, self.CameraLib_floder_name, self.dll_name)};
                flavours = {{'win64', 'net40'}, {'win64', 'netstandard2.0'}, ...
                    {'AnyCpu', 'net40'}, {'AnyCpu', 'netstandard2.0'}, {'win64'}};
                for k = 1:numel(roots)
                    for f = 1:numel(flavours)
                        candidates{end+1} = fullfile(roots{k}, 'Development', ...
                            'DotNet', flavours{f}{:}, self.dll_name); %#ok<AGROW>
                    end
                end
            end
            dllPath = '';
            for k = 1:numel(candidates)
                if exist(candidates{k}, 'file') == 2
                    dllPath = candidates{k};
                    break;
                end
            end
            if isempty(dllPath)
                error('HIK_Camera:SDKNotFound', ...
                    '找不到 %s；请安装 MVS 开发组件，或通过第三个构造参数指定 net40 DLL。', self.dll_name);
            end
            % 官方原生运行库通常由 MVS 安装器加入 PATH；补充常见位置。
            runtimeDirs = {fileparts(dllPath), ...
                fullfile(getenv('CommonProgramFiles(x86)'), 'MVS', 'Runtime', 'Win64_x64'), ...
                fullfile(getenv('CommonProgramFiles'), 'MVS', 'Runtime', 'Win64_x64')};
            for k = 1:numel(roots)
                runtimeDirs{end+1} = fullfile(roots{k}, 'Runtime', 'Win64_x64'); %#ok<AGROW>
                runtimeDirs{end+1} = fullfile(roots{k}, 'Applications', 'Win64'); %#ok<AGROW>
            end
            for k = 1:numel(runtimeDirs)
                if exist(runtimeDirs{k}, 'dir') == 7
                    parts = strsplit(getenv('PATH'), pathsep);
                    if ~any(strcmpi(parts, runtimeDirs{k}))
                        setenv('PATH', [runtimeDirs{k}, pathsep, getenv('PATH')]);
                    end
                end
            end
            self.SDK_Assembly = NET.addAssembly(dllPath);
            self.CameraLib_path = fileparts(dllPath);
        end
    end

    methods (Access = private)
        function type = SDK_Type(self, name)
            % MATLAB 不支持直接构造 .NET 嵌套类型，必须通过反射。
            type = self.SDK_Assembly.AssemblyHandle.GetType(['MvCamCtrl.NET.MyCamera+', name]);
            if isempty(type)
                error('HIK_Camera:SDKType', 'SDK 缺少嵌套类型：%s。', name);
            end
        end

        function value = New_SDK_Struct(self, name)
            value = System.Activator.CreateInstance(self.SDK_Type(name));
        end

        function Require_Open(self)
            if ~self.Flag_Is_CameraOpen
                error('HIK_Camera:NotOpen', '相机未打开，请先调用 Camera_Open。');
            end
        end

        function value = Get_Float(self, name)
            value = self.New_SDK_Struct('MVCC_FLOATVALUE');
            [ret, value] = self.handle_camera.MV_CC_GetFloatValue_NET(name, value);
            self.Check_Status(ret, ['读取 ', name]);
        end

        function value = Get_Int(self, name)
            value = self.New_SDK_Struct('MVCC_INTVALUE_EX');
            [ret, value] = self.handle_camera.MV_CC_GetIntValueEx_NET(name, value);
            self.Check_Status(ret, ['读取 ', name]);
        end

        function [pixelType, value] = Get_Pixel_Format(self)
            value = self.New_SDK_Struct('MVCC_ENUMVALUE');
            [ret, value] = self.handle_camera.MV_CC_GetEnumValue_NET('PixelFormat', value);
            self.Check_Status(ret, '读取像素格式');
            pixelType = uint32(value.nCurValue);
        end

        function Update_Image_Info(self)
            [pixelType, ~] = self.Get_Pixel_Format();
            [self.BitDepth, mode] = HIK_Camera.Pixel_Description(pixelType);
            width = self.Get_Int('Width');
            height = self.Get_Int('Height');
            self.Image_Width = double(width.nCurValue);
            self.Image_Height = double(height.nCurValue);
            self.array_size = [self.Image_Width, self.Image_Height];
            % Width/Height.nMax 可能受当前 ROI 偏移限制，优先读完整尺寸节点。
            self.maxWidth = double(width.nMax);
            self.maxHeight = double(height.nMax);
            names = {'WidthMax', 'HeightMax', 'OffsetX', 'OffsetY'};
            values = [self.maxWidth, self.maxHeight, 0, 0];
            for k = 1:numel(names)
                v = self.New_SDK_Struct('MVCC_INTVALUE_EX');
                [ret, v] = self.handle_camera.MV_CC_GetIntValueEx_NET(names{k}, v);
                if ret == 0
                    values(k) = double(v.nCurValue);
                end
            end
            self.maxWidth = values(1);
            self.maxHeight = values(2);
            self.array_center = values(3:4) + self.array_size / 2 - values(1:2) / 2;
            self.Camera_Parameter.mode = mode;
            self.Camera_Parameter.pixel_format = pixelType;
            self.Camera_Parameter.img = struct('Width', self.Image_Width, ...
                'Height', self.Image_Height, 'Bits', self.BitDepth);
        end

        function Allocate_Buffer(self)
            payload = self.Get_Int('PayloadSize');
            nBytes = double(payload.nCurValue);
            validateattributes(nBytes, {'double'}, ...
                {'scalar', 'integer', 'positive', '<=', double(intmax('int32'))});
            if self.Frame_Buffer_Size ~= nBytes
                self.Free_Buffer();
                self.Frame_Buffer = System.Runtime.InteropServices.Marshal.AllocHGlobal(int32(nBytes));
                self.Frame_Buffer_Size = nBytes;
            end
        end

        function Free_Buffer(self)
            if ~isempty(self.Frame_Buffer)
                System.Runtime.InteropServices.Marshal.FreeHGlobal(self.Frame_Buffer);
                self.Frame_Buffer = [];
                self.Frame_Buffer_Size = 0;
            end
        end
    end

    methods (Static, Hidden)
        function Img = Decode_Frame(raw, width, height, pixelType)
            % 单独保留解码入口，可不连接相机验证图像方向和位深。
            [bits, mode] = HIK_Camera.Pixel_Description(pixelType);
            raw = uint8(raw(:));
            if strcmp(mode, 'RGB8Packed')
                count = width * height * 3;
            else
                count = width * height * (1 + (bits > 8));
            end
            if numel(raw) < count
                error('HIK_Camera:ShortFrame', '帧数据不足：需要 %d 字节，实际 %d 字节。', count, numel(raw));
            end
            % Payload 末尾可能含 Chunk；只取图像区，按实际帧头尺寸解码。
            raw = raw(1:count);
            if strcmp(mode, 'RGB8Packed')
                Img = permute(reshape(raw, [3, width, height]), [3, 2, 1]);
            elseif bits == 8
                Img = reshape(raw, [width, height]).';
            else
                % MVS 未打包 Mono10/12/16 是小端字节序，不依赖主机 typecast。
                pixels = bitor(uint16(raw(1:2:end)), bitshift(uint16(raw(2:2:end)), 8));
                Img = reshape(pixels, [width, height]).';
            end
        end
    end

    methods (Static, Access = private)
        function roots = Registry_Roots()
            % 从 MVS 卸载信息里反推安装根目录（支持非默认盘符安装）
            roots = {};
            subkeys = { ...
                'SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\HIK_MVS', ...
                'SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\HIK_MVS'};
            for k = 1:numel(subkeys)
                try
                    s = winqueryreg('HKEY_LOCAL_MACHINE', subkeys{k}, 'UninstallString');
                    root = fileparts(char(s));
                    if exist(fullfile(root, 'Development', 'DotNet'), 'dir') == 7
                        roots{end+1} = root; %#ok<AGROW>
                    end
                catch
                end
            end
        end

        function [bits, mode] = Pixel_Description(pixelType)
            switch double(pixelType)
                case hex2dec('01080001')
                    bits = 8; mode = 'Mono8';
                case hex2dec('01100003')
                    bits = 10; mode = 'Mono10';
                case hex2dec('01100005')
                    bits = 12; mode = 'Mono12';
                case hex2dec('01100007')
                    bits = 16; mode = 'Mono16';
                case hex2dec('02180014')
                    bits = 8; mode = 'RGB8Packed';
                otherwise
                    error('HIK_Camera:PixelFormat', ...
                        ['暂不支持像素格式 0x%08X；请在 MVS 中关闭压缩/Chunk，选择 ', ...
                        'Mono8、Mono10、Mono12、Mono16 或 RGB8Packed（非打包单色）。'], uint32(pixelType));
            end
        end

        function Check_Status(ret, action)
            if ret ~= 0
                % SDK 返回 Int32，按原始位模式显示完整十六进制错误码。
                code = typecast(int32(ret), 'uint32');
                error('HIK_Camera:SDK', '%s失败，MVS 错误码：0x%08X。', action, code);
            end
        end

        function flag = Warn_Status(ret, action)
            flag = ret == 0;
            if ~flag
                code = typecast(int32(ret), 'uint32');
                warning('HIK_Camera:Cleanup', '%s失败，MVS 错误码：0x%08X。', action, code);
            end
        end

        function SDK_Reference(change)
            % 同一 MATLAB 会话内，本类的多相机实例共享 SDK 生命周期。
            persistent users;
            if isempty(users)
                users = 0;
            end
            if change > 0
                if users == 0
                    HIK_Camera.Check_Status(MvCamCtrl.NET.MyCamera.MV_CC_Initialize_NET(), '初始化 SDK');
                end
                users = users + 1;
            elseif users > 0
                users = users - 1;
                if users == 0
                    HIK_Camera.Warn_Status(MvCamCtrl.NET.MyCamera.MV_CC_Finalize_NET(), '释放 SDK');
                end
            end
        end
    end
end
