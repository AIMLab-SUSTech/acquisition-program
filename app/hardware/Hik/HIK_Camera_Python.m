classdef HIK_Camera_Python < handle
    % 海康相机的 Python 兜底驱动（MATLAB 通过 py.* 调用 hik_bridge.py）。
    %
    % 接口名与 HIK_Camera / CCD_HIK_V1 一致，二者可直接替换。
    %
    % 使用前先让 MATLAB 指向一个装好 numpy 的 Python（MVS Python 样例随附）：
    %   pyenv('Version', 'C:\Users\admin\miniconda3\envs\acq\python.exe', ...
    %         'ExecutionMode', 'OutOfProcess');
    %   cam = HIK_Camera_Python('D:\Images');
    %   cam.Camera_Set_exposure_time(0.02);
    %   img = cam.Camera_GetImage();
    %
    % 需要：MVS（含 Development\Samples\Python\MvImport）、Python 3.9–3.12、numpy。

    properties
        ImgFileSave_path;
        Camera_index = 1;     % MATLAB 1-based
        Timeout_ms = 1000;
    end

    properties (SetAccess = private)
        bridge = [];
        exposure_time = 0.003;
        Frame_period = 0;
        BitDepth = 0;
        Image_Width = 0;
        Image_Height = 0;
        Camera_ImageData = [];
        Flag_Is_CameraOpen = false;
        Flag_Is_CameraConnect = false;
        Flag_Is_CameraAcquiring = false;
    end

    methods
        function self = HIK_Camera_Python(FileSave_path, Camera_index, AutoOpen)
            if nargin < 1 || isempty(FileSave_path)
                FileSave_path = fullfile(pwd, 'ImgFileSave_folder');
            end
            if nargin >= 2 && ~isempty(Camera_index)
                self.Camera_index = Camera_index;
            end
            if nargin < 3
                AutoOpen = true;
            end
            self.Creat_folder(FileSave_path);
            self.Require_Python();
            self.bridge = py.hik_bridge.HikCameraBridge(int32(self.Camera_index - 1));
            self.bridge.ImgFileSave_path = self.ImgFileSave_path;
            if AutoOpen
                self.Camera_Open();
            end
        end

        function delete(self)
            try
                self.Camera_DisConnect();
            catch
            end
        end

        function flag = Camera_Connect(self)
            if self.Flag_Is_CameraConnect
                flag = true;
                return;
            end
            self.bridge.Camera_Connect();
            self.Flag_Is_CameraConnect = true;
            flag = true;
        end

        function flag = Camera_Open(self)
            if self.Flag_Is_CameraOpen
                flag = true;
                return;
            end
            self.bridge.Camera_Open();
            self.Flag_Is_CameraConnect = true;
            self.Flag_Is_CameraOpen = true;
            self.Update_Cached_Values();
            flag = true;
        end

        function flag = Camera_Start_Acquisition(self)
            self.bridge.Camera_Start_Acquisition();
            self.Flag_Is_CameraAcquiring = true;
            flag = true;
        end

        function flag = Camera_Stop_Acquisition(self)
            self.bridge.Camera_Stop_Acquisition();
            self.Flag_Is_CameraAcquiring = false;
            flag = true;
        end

        function flag = Camera_Flush_ImageQueue(self)
            flag = logical(self.bridge.Camera_Flush_ImageQueue());
        end

        function Img = Camera_GetImage(self)
            result = self.bridge.Camera_GetImageBytes();
            raw = uint8(result{1});
            height = double(result{2});
            width = double(result{3});
            dtype = char(result{4});
            channels = double(result{5});
            if channels == 3
                img = permute(reshape(raw, [3, width, height]), [3, 2, 1]);
            elseif strcmp(dtype, 'uint8')
                img = reshape(raw, [width, height]).';
            else
                pixels = typecast(raw, 'uint16');
                img = reshape(pixels, [width, height]).';
            end
            self.Camera_ImageData = img;
            self.Image_Width = width;
            self.Image_Height = height;
            self.Update_Cached_Values();
            Img = img;
        end

        function flag = Camera_Set_exposure_time(self, time)
            self.bridge.Camera_Set_exposure_time(double(time));
            self.Update_Cached_Values();
            flag = true;
        end

        function time = Camera_Get_exposure_time(self)
            self.exposure_time = double(self.bridge.Camera_Get_exposure_time());
            time = self.exposure_time;
        end

        function period = Camera_Get_frame_period(self)
            self.Frame_period = double(self.bridge.Camera_Get_frame_period());
            period = self.Frame_period;
        end

        function bits = Camera_Get_bit_depth(self)
            self.BitDepth = double(self.bridge.Camera_Get_bit_depth());
            bits = self.BitDepth;
        end

        function flag = Camera_Set_PixelClock(~, ~)
            % 海康 MVS 无通用 PixelClock 节点，保留接口兼容性
            flag = false;
            warning('HIK_Camera_Python:PixelClockUnsupported', ...
                '海康 MVS 不提供通用 PixelClock 设置，此调用未修改相机参数。');
        end

        function flag = Camera_Save_Img(self, Save_file_name, Save_file_type)
            if nargin < 3 || isempty(Save_file_type)
                Save_file_type = 'tif';
            end
            if isempty(self.Camera_ImageData)
                error('HIK_Camera_Python:NoImage', '请先调用 Camera_GetImage 获取图像。');
            end
            self.Creat_folder(self.ImgFileSave_path);
            fileType = lower(char(Save_file_type));
            fileType = regexprep(fileType, '^\.', '');
            savePath = fullfile(self.ImgFileSave_path, ...
                [char(Save_file_name), '.', fileType]);
            Img_data = self.Camera_ImageData; %#ok<NASGU>
            if strcmp(fileType, 'mat')
                save(savePath, 'Img_data');
            else
                if isa(self.Camera_ImageData, 'uint16') && ...
                        ~ismember(fileType, {'png', 'tif', 'tiff'})
                    error('HIK_Camera_Python:SaveBitDepth', ...
                        'uint16 图像请保存为 png、tif、tiff 或 mat。');
                end
                imwrite(self.Camera_ImageData, savePath);
            end
            flag = true;
        end

        function flag = Camera_Close(self)
            flag = self.Camera_DisConnect();
        end

        function flag = Camera_DisConnect(self)
            flag = true;
            if ~isempty(self.bridge)
                try
                    self.bridge.Camera_DisConnect();
                catch
                    flag = false;
                end
            end
            self.Flag_Is_CameraOpen = false;
            self.Flag_Is_CameraConnect = false;
            self.Flag_Is_CameraAcquiring = false;
        end

        function self = Creat_folder(self, FileSave_path)
            if nargin < 2 || isempty(FileSave_path)
                FileSave_path = fullfile(pwd, 'ImgFileSave_folder');
            end
            self.ImgFileSave_path = char(FileSave_path);
            if exist(self.ImgFileSave_path, 'dir') ~= 7
                [ok, msg] = mkdir(self.ImgFileSave_path);
                if ~ok
                    error('HIK_Camera_Python:SaveFolder', '无法创建保存目录：%s', msg);
                end
            end
        end
    end

    methods (Access = private)
        function Require_Python(~)
            pe = pyenv;
            if strlength(string(pe.Version)) == 0
                error('HIK_Camera_Python:PyEnv', ...
                    ['未配置 Python。请先运行：pyenv(''Version'', ', ...
                     '''C:\Users\admin\miniconda3\envs\acq\python.exe'', ', ...
                     '''ExecutionMode'', ''OutOfProcess'');']);
            end
            if ~isempty(pe.Executable) && ~isfile(char(pe.Executable))
                error('HIK_Camera_Python:PyEnv', 'pyenv 指向的 Python 不存在：%s', ...
                    char(pe.Executable));
            end
            try
                py.importlib.import_module('hik_bridge');
            catch err
                error('HIK_Camera_Python:Bridge', ...
                    ['无法导入 hik_bridge.py（确认它在当前目录或 addpath 中，', ...
                     '且 MVS Python 样例存在）：%s'], err.message);
            end
        end

        function Update_Cached_Values(self)
            try
                self.exposure_time = double(self.bridge.Camera_Get_exposure_time());
                self.Frame_period = double(self.bridge.Camera_Get_frame_period());
                self.BitDepth = double(self.bridge.Camera_Get_bit_depth());
            catch
            end
        end
    end
end
