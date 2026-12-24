# Test fixtures

- `global_roi_20261224_1548_frames.csv`：v1.4.48 仅相机 Global 正式 ROI
  首次实测的 500 行逐帧标量数据（无图像），保留用于离线回放。它包含
  frame 204 / 432 前的两次取流缺口及对应的 segment 变化，供
  `tests/test_global_validation.py` 验证新的轻量验证路径。
