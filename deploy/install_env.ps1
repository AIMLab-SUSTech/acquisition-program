param(
    [string]$EnvName = "acquisition_env",
    [switch]$AcceptTos
)

# 注意：Windows PowerShell 5.1 会把原生命令写到 stderr 的正常进度输出当作
# 终止错误（$ErrorActionPreference = "Stop" 时），conda/pip 会因此在下载
# 阶段被误判为失败。这里只用 $LASTEXITCODE 判断，致命错误用 throw。
$ErrorActionPreference = "Continue"
$root = Split-Path -Parent $PSScriptRoot
$app = Join-Path $root "app"
$yaml = Join-Path $app "project_environment.yaml"
$zip = Join-Path $root "vendor\PCO_SW_PCOPYTHON.zip"

# conda 只负责解释器；固定版本依赖一律走 pip。
# （conda 的 pyqt 是 PyQt5，与本项目要的 PyQt6 不是同一个包，
#   且这批固定版本混用 defaults/conda-forge 会解不出环境。）
# 改版本时请同步修改 app\project_environment.yaml 的 pip 段。
$PythonVersion = "3.11.18"
$PcoVersion = "2.6.0"      # 没放 vendor 离线包时从 PyPI 装这个版本
$PipPins = @(
    "numpy==2.4.6",
    "h5py==3.16.0",
    "matplotlib==3.11.2",
    "pillow==13.0.0",
    "scipy==1.17.1",
    "PyQt6==6.12.0",
    "pylablib==1.4.5",
    "newportxps==2026.1.1",
    "pythonnet==3.2.1",
    "requests==2.34.2"
)
# 固定版本在渠道上被下架时的兜底：去掉版本号重试，并在末尾打印实际版本。
$PipBare = @(
    "numpy", "h5py", "matplotlib", "pillow", "scipy",
    "PyQt6", "pylablib", "newportxps", "pythonnet", "requests"
)

Write-Host "=== 采集程序环境安装 (v1.1) ===" -ForegroundColor Cyan
Write-Host "包目录: $root"
Write-Host "环境名: $EnvName"
Write-Host ""

foreach ($cmd in @("conda")) {
    if (-not (Get-Command $cmd -ErrorAction SilentlyContinue)) {
        throw "找不到 $cmd。请先安装 Miniconda 并加入 PATH，然后重开 PowerShell。"
    }
}

if (-not (Test-Path $yaml)) {
    throw "找不到环境定义: $yaml"
}

if ($AcceptTos) {
    Write-Host "[0/5] 接受 Anaconda 默认频道 Terms of Service ..." -ForegroundColor Yellow
    # conda >= 25 需要显式接受 defaults 频道 ToS，否则非交互安装会直接失败。
    # 只有调用者显式加 -AcceptTos 才执行；旧版 conda 没有 tos 子命令，忽略错误。
    foreach ($channel in @(
        "https://repo.anaconda.com/pkgs/main",
        "https://repo.anaconda.com/pkgs/r",
        "https://repo.anaconda.com/pkgs/msys2"
    )) {
        & conda tos accept --override-channels --channel $channel 2>$null | Out-Null
    }
}

$envExists = $false
try {
    $envList = & conda env list 2>$null
    if ($envList -match "(?m)^\s*$([regex]::Escape($EnvName))\s") {
        $envExists = $true
    }
} catch {
    $envExists = $false
}

if ($envExists) {
    Write-Host "[1/5] 更新已有环境 $EnvName 的 Python/解释器 ..." -ForegroundColor Yellow
    # 只对齐解释器和 pip，不动已装的可选相机驱动。
    & conda install -n $EnvName "python=$PythonVersion" pip -y
} else {
    Write-Host "[1/5] 创建环境 $EnvName (Python $PythonVersion) ..." -ForegroundColor Yellow
    & conda create -n $EnvName "python=$PythonVersion" pip -y
}
if ($LASTEXITCODE -ne 0) {
    throw "conda 创建/更新环境失败（返回码 $LASTEXITCODE）。请把上面的报错发回。"
}

Write-Host "[2/5] 安装固定版本依赖 (pip) ..." -ForegroundColor Yellow
& conda run -n $EnvName python -m pip install --disable-pip-version-check @PipPins
if ($LASTEXITCODE -ne 0) {
    Write-Warning "固定版本安装失败，改用最新兼容版本重试（版本号见下方自检输出）。"
    & conda run -n $EnvName python -m pip install --disable-pip-version-check @PipBare
    if ($LASTEXITCODE -ne 0) {
        throw "pip 安装依赖失败（返回码 $LASTEXITCODE）。"
    }
}

Write-Host "[3/5] 检查并安装 PCO Python SDK ..." -ForegroundColor Yellow
$pcoOk = $false
try {
    & conda run -n $EnvName python -c "import pco" 2>$null | Out-Null
    if ($LASTEXITCODE -eq 0) { $pcoOk = $true }
} catch {
    $pcoOk = $false
}

if (-not $pcoOk) {
    if (Test-Path $zip) {
        Write-Host "  从离线包安装 pco wheel ..." -ForegroundColor Yellow
        $tmp = Join-Path $env:TEMP ("pco_wheel_" + [guid]::NewGuid().ToString("N"))
        New-Item -ItemType Directory -Path $tmp | Out-Null
        try {
            Expand-Archive -Path $zip -DestinationPath $tmp -Force
            $wheel = Get-ChildItem $tmp -Recurse -Filter "pco-*-win_amd64.whl" | Select-Object -First 1
            if (-not $wheel) {
                throw "离线包里没有 win_amd64 wheel"
            }
            & conda run -n $EnvName python -m pip install --no-deps $wheel.FullName
            if ($LASTEXITCODE -ne 0) { throw "pip 安装 pco wheel 失败" }
        } finally {
            Remove-Item $tmp -Recurse -Force -ErrorAction SilentlyContinue
        }
    } else {
        # 仓库版不含厂商离线包（体积大、且不便再分发）：直接从 PyPI 装固定版本。
        Write-Host "  未找到 vendor 离线包，改为从 PyPI 安装 pco ..." -ForegroundColor Yellow
        & conda run -n $EnvName python -m pip install --disable-pip-version-check "pco==$PcoVersion"
        if ($LASTEXITCODE -ne 0) {
            throw "pip 安装 pco 失败。可把 PCO 官方 PCOPYTHON 里的 pco-*-win_amd64.whl 手动装进环境。"
        }
    }
} else {
    Write-Host "  pco 已安装" -ForegroundColor Green
}

Write-Host "[4/5] 环境自检 ..." -ForegroundColor Yellow
# 注意：conda run 只把 -c 的第一个参数当代码，多行 here-string 会丢行，
# 这里用单行分号脚本，确保每个 print 都执行。
$checkCode = "import sys, numpy, h5py, matplotlib, PyQt6, pco, newportxps, pylablib, requests; print('python', sys.version.split()[0]); print('numpy', numpy.__version__); print('h5py', h5py.__version__); print('matplotlib', matplotlib.__version__); print('requests', requests.__version__); print('pco', getattr(pco, '__version__', 'ok'))"
& conda run -n $EnvName python -c $checkCode
if ($LASTEXITCODE -ne 0) {
    throw "环境自检失败：请检查上面的报错。"
}

Write-Host "[5/5] 完成。" -ForegroundColor Green
Write-Host ""
Write-Host "下一步：" -ForegroundColor Cyan
Write-Host "  conda activate $EnvName"
Write-Host "  cd `"$root\deploy`""
Write-Host "  python smoke_test.py"
Write-Host ""
Write-Host "可选：设置 XPS IP（默认 Newport 出厂 192.168.0.254）" -ForegroundColor Cyan
Write-Host "  setx XPS_IP 192.168.0.254"
Write-Host "可选：XPS 账号（默认 Administrator/Administrator）" -ForegroundColor Cyan
Write-Host "  setx XPS_USER Administrator"
Write-Host "  setx XPS_PASSWORD <密码>"
