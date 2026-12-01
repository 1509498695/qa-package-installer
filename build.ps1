param(
    [string]$Python = "$PSScriptRoot\.venv\Scripts\python.exe",
    [string]$ZipName = "QA安装包助手-Windows-x64.zip",
    [string]$OutputDir = "$PSScriptRoot\dist"
)
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$required = @(
    'tools\adb\adb.exe', 'tools\adb\AdbWinApi.dll', 'tools\adb\AdbWinUsbApi.dll',
    'tools\hdc\hdc.exe', 'tools\hdc\libusb_shared.dll',
    'tools\java\bin\java.exe', 'tools\bundletool.jar'
)
foreach ($file in $required) {
    if (-not (Test-Path -LiteralPath $file -PathType Leaf)) { throw "缺少打包依赖 $file" }
}
$stage = Join-Path $PSScriptRoot (Join-Path 'build' ('distribution-' + [guid]::NewGuid().ToString('N')))
$originalPath = $env:Path
try {
    # Keep DLL discovery away from unrelated SDK and desktop application binaries.
    $env:Path = "$(Split-Path -Parent $Python);$env:SystemRoot\System32;$env:SystemRoot"
    & $Python -m PyInstaller --noconfirm --clean --distpath $stage --onedir --windowed --collect-data androguard --icon 'QA安装包助手-图标.ico' --name 'QA安装包助手' app.py
    $buildExit = $LASTEXITCODE
} finally {
    $env:Path = $originalPath
}
if ($buildExit -ne 0) { throw 'PyInstaller 构建失败' }
$folder = Join-Path $stage 'QA安装包助手'
Copy-Item -LiteralPath tools -Destination $folder -Recurse -Force
Copy-Item -LiteralPath README.md,wallpaper.png,'QA安装包助手-图标.ico' -Destination $folder

$probeFolder = Join-Path ([IO.Path]::GetTempPath()) ([guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $probeFolder | Out-Null
$probeResult = Join-Path $probeFolder 'result.json'
try {
    $exe = Join-Path $folder 'QA安装包助手.exe'
    $probe = Start-Process -FilePath $exe -ArgumentList "--nas-query `"$probeResult`" invalid invalid" -PassThru -WindowStyle Hidden
    if (!$probe.WaitForExit(20000)) {
        Stop-Process -Id $probe.Id
        throw '便携程序启动自检超时'
    }
    if ($probe.ExitCode -ne 0 -or !(Test-Path -LiteralPath $probeResult)) {
        throw '便携程序启动自检失败'
    }
    $payload = Get-Content -LiteralPath $probeResult -Raw | ConvertFrom-Json
    if ($payload.error -ne '渠道格式无效') { throw '便携程序启动自检结果不一致' }
} finally {
    if (Test-Path -LiteralPath $probeResult) { Remove-Item -LiteralPath $probeResult }
    Remove-Item -LiteralPath $probeFolder
}

$inventory = foreach ($file in $required) {
    $hash = (Get-FileHash -LiteralPath $file).Hash
    "$hash  $file"
}
$inventory | Set-Content -LiteralPath (Join-Path $folder '组件 SHA256.txt') -Encoding utf8
New-Item -ItemType Directory -Path $OutputDir -Force | Out-Null
$zip = Join-Path $OutputDir $ZipName
& tar.exe -a -cf $zip -C (Split-Path $folder) (Split-Path $folder -Leaf)
if ($LASTEXITCODE -ne 0) { throw 'ZIP 归档失败' }
Get-Item -LiteralPath $zip



