param(
    [ValidateSet("amd64", "arm64")]
    [string]$Architecture = "amd64"
)

$ErrorActionPreference = "Stop"
$PythonVersion = "3.12.9"
$DestDir = "install/python"

# 创建目标目录
if (-not (Test-Path $DestDir)) {
    New-Item -ItemType Directory -Path $DestDir | Out-Null
}
Write-Host "create directory: $DestDir" -ForegroundColor Cyan

# 检查Python是否已经存在
$PythonExePath = Join-Path $DestDir "python.exe"
if (Test-Path $PythonExePath) {
    Write-Host "Python already exists in $DestDir, skip install." -ForegroundColor Yellow
} else {
    # 下载Python嵌入式包
    $PythonUrl = "https://www.python.org/ftp/python/$PythonVersion/python-$PythonVersion-embed-$Architecture.zip"
    $PythonZip = "python-embedded.zip"
    Write-Host "download Python: $PythonUrl" -ForegroundColor Cyan
    Invoke-WebRequest -Uri $PythonUrl -OutFile $PythonZip

    # 解压Python
    Write-Host "extract Python to: $DestDir" -ForegroundColor Cyan
    Expand-Archive -Path $PythonZip -DestinationPath $DestDir -Force
    Remove-Item $PythonZip
}

# 校验目标解释器架构，避免覆盖已有目录时混入不同架构的 Python。
$Image = [System.IO.File]::ReadAllBytes((Resolve-Path $PythonExePath).Path)
$Machine = [BitConverter]::ToUInt16($Image, [BitConverter]::ToInt32($Image, 0x3c) + 4)
$Expected = @{ amd64 = 0x8664; arm64 = 0xaa64 }
if ($Machine -ne $Expected[$Architecture]) {
    throw "Embedded Python does not match $Architecture"
}

$PthFile = Get-ChildItem -Path $DestDir -Filter "python*._pth" | Select-Object -First 1
if (-not $PthFile) { throw "Missing embedded Python ._pth file" }
$Paths = @(Get-Content $PthFile.FullName | Where-Object { $_ -and $_ -notmatch '^#|^import site$' })
$Paths += @(".\Lib", ".\Lib\site-packages", ".\DLLs", "import site")
$Paths | Select-Object -Unique | Set-Content -Path $PthFile.FullName -Encoding ascii

# x64 构建机不能直接运行 ARM64 Python。用宿主 Python 下载通用 pip wheel。
$WheelDir = Join-Path ([System.IO.Path]::GetTempPath()) ([guid]::NewGuid().ToString())
$SitePackages = Join-Path $DestDir "Lib/site-packages"
python -m pip download --no-deps --only-binary=:all: --python-version 3.12 --dest $WheelDir pip
if ($LASTEXITCODE -ne 0) { throw "Cannot download pip" }
$Wheel = Get-ChildItem -Path $WheelDir -Filter "pip-*-py3-none-any.whl" | Select-Object -First 1
if (-not $Wheel) { throw "Missing universal pip wheel" }
python -m zipfile -e $Wheel.FullName $SitePackages
if ($LASTEXITCODE -ne 0 -or -not (Test-Path "$SitePackages/pip/__main__.py")) {
    throw "Cannot install embedded pip"
}
if ($Architecture -eq "amd64") {
    & $PythonExePath -m pip --version
    if ($LASTEXITCODE -ne 0) { throw "Embedded pip is unavailable" }
}
