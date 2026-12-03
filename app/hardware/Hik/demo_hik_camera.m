function demo_hik_camera(saveDir)
%DEMO_HIK_CAMERA 海康相机 MATLAB 驱动最小示例。
%
%   demo_hik_camera                 % 保存到当前目录 HikDemo
%   demo_hik_camera('D:\Images')    % 指定保存目录
%
% 依赖：Windows 64 位 MATLAB + MVS（含 MvCameraControl.Net.dll 与原生运行库）。

if nargin < 1 || isempty(saveDir)
    saveDir = fullfile(pwd, 'HikDemo');
end

cam = HIK_Camera(saveDir);          % 自动连接、打开第 1 台
cleanup = onCleanup(@() delete(cam)); %#ok<NASGU>

fprintf('相机已打开：%d x %d, %d bit, 帧周期 %.4f s\n', ...
    cam.Image_Width, cam.Image_Height, cam.Camera_Get_bit_depth(), ...
    cam.Camera_Get_frame_period());

cam.Camera_Set_exposure_time(0.02);  % 20 ms
fprintf('曝光：%.4f s，帧周期：%.4f s\n', ...
    cam.Camera_Get_exposure_time(), cam.Camera_Get_frame_period());

for k = 1:3
    t0 = tic;
    img = cam.Camera_GetImage();
    dt = toc(t0);
    fprintf('第 %d 帧：%d x %d %s，mean=%.1f，读取耗时 %.3f s\n', ...
        k, size(img, 1), size(img, 2), class(img), mean(img(:)), dt);
end

cam.Camera_Save_Img('demo_frame', 'tif');
fprintf('已保存：%s\n', fullfile(saveDir, 'demo_frame.tif'));

cam.Camera_Stop_Acquisition();
cam.Camera_Close();
end
