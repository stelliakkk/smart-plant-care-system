<#
=====================================================================
  一键启动开发环境 —— MQTT broker + 后端 + 前端
=====================================================================
用法:
    在 pro\ 目录里双击 start_dev.bat (推荐), 或者手动运行:
        powershell -ExecutionPolicy Bypass -File scripts\start_dev.ps1

参数:
    -NoBroker    不起 MQTT broker (只调前端样式时用, 少一个窗口)
    -WithSim     额外起一个"模拟设备", 没有硬件时页面也有数据在跳
    -NoBrowser   不自动打开浏览器
    -NetworkProfile <name>  跳过菜单，指定本次要生成给边缘端的网络档案

它替你做掉的三件烦事:
    1) 自动找到 Node 22 —— PATH 里的 node 是 v18, Vite 6 根本跑不起来
    2) 检查 .venv / node_modules 是否就绪, 缺什么直接说清楚怎么补
    3) MQTT broker 绑定所选 Wi-Fi 的 IPv4，网页默认支持同一局域网登录
=====================================================================
#>
[CmdletBinding()]
param(
    [switch]$NoBroker,
    [switch]$Lan = $true,
    [switch]$WithSim,
    [switch]$NoBrowser,
    [string]$NetworkProfile
)

$ErrorActionPreference = 'Stop'

# ---------------------------------------------------------------
# 控制台按 UTF-8 输出, 免得中文在旧版 PowerShell 里变成乱码
# ---------------------------------------------------------------
try {
    [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
    $OutputEncoding = [System.Text.Encoding]::UTF8
} catch { }

# ---------------------------------------------------------------
# 路径与端口
# ---------------------------------------------------------------
$root     = Split-Path -Parent $PSScriptRoot          # ...\pro
$backend  = Join-Path $root 'backend'
$frontend = Join-Path $root 'frontend'
$pyExe    = Join-Path $backend '.venv\Scripts\python.exe'
$networkProfilesFile = Join-Path $PSScriptRoot 'network_profiles.local.json'
$networkProfilesExample = Join-Path $PSScriptRoot 'network_profiles.local.example.json'
$edgeProjects = @(
    (Join-Path $root 'edge\esp32s3_plant_edge')
    (Join-Path $root 'edge\esp32cam_vision_edge')
)

$brokerPort   = 1883
$backendPort  = 8000
$frontendPort = 5173

# ---------------------------------------------------------------
# Node: 优先沿用项目本机 Node 22；否则从标准安装目录和 PATH 查找 Node 20+
# ---------------------------------------------------------------
$nodeDir = $null
$nodeCandidates = @(
    'D:\比赛\物联网设计\.tools\node-v22.23.1-win-x64',
    'C:\Program Files\nodejs'
)
$pathNode = Get-Command node.exe -CommandType Application -ErrorAction SilentlyContinue |
    Select-Object -First 1
if ($pathNode -and $pathNode.Source) {
    $nodeCandidates += Split-Path -Parent $pathNode.Source
}
$nodeCandidates = @($nodeCandidates | Select-Object -Unique)
foreach ($d in $nodeCandidates) {
    $candidateNode = Join-Path $d 'node.exe'
    if (-not (Test-Path $candidateNode)) { continue }
    $candidateVersion = & $candidateNode --version
    if ($candidateVersion -match '^v?(\d+)\.' -and [int]$Matches[1] -ge 20) {
        $nodeDir = $d
        break
    }
}

# ---------------------------------------------------------------
# 小工具函数
# ---------------------------------------------------------------

# 端口有没有被监听(也就是"这个服务是不是已经在跑了")
function Test-Listening([int]$Port) {
    return [bool](Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)
}

# 轮询等端口就绪, 避免服务还没起来就去开浏览器
function Assert-OwnedListener([string]$Name, [int]$Port, [string]$ExpectedAddress) {
    $record = Join-Path $backend "data/dev-process-$Name.json"
    if (Test-Path -LiteralPath $record) {
        $owner = Get-Content -Raw -LiteralPath $record | ConvertFrom-Json
        $process = Get-Process -Id $owner.id -ErrorAction SilentlyContinue
        if ($process -and $process.StartTime.ToUniversalTime().Ticks.ToString() -eq $owner.started -and
            $process.Path -eq $owner.executable) {
            foreach ($listener in Get-NetTCPConnection -LocalPort $Port -State Listen) {
                if ($ExpectedAddress -and $listener.LocalAddress -ne $ExpectedAddress) {
                    throw "$Name 已在其他地址监听。请先停止旧实例，再按本次网络配置启动。"
                }
                $next = $listener.OwningProcess
                while ($next -and $next -ne $owner.id) {
                    $child = Get-CimInstance Win32_Process -Filter "ProcessId=$next"
                    if (-not $child -or $child.CreationDate -lt $process.StartTime) { break }
                    $next = $child.ParentProcessId
                }
                if ($next -eq $owner.id) { return }
            }
        }
    }
    throw "端口 $Port 已被其他服务占用。请在启动本项目之前处理端口冲突。"
}

function Wait-Listening([int]$Port, [int]$TimeoutSec = 60) {
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    while ($sw.Elapsed.TotalSeconds -lt $TimeoutSec) {
        if (Test-Listening $Port) { return $true }
        Start-Sleep -Milliseconds 400
    }
    return $false
}

# 读取当前实际连接的 WLAN；后端无法替 Windows 切 WiFi，所以必须先校验。
function Get-CurrentWifi {
    $lines = netsh wlan show interfaces 2>$null
    $name = $null
    $ssid = $null
    foreach ($line in $lines) {
        if ($line -match '^\s*Name\s*:\s*(.+)$') { $name = $Matches[1].Trim(); continue }
        if ($line -match '^\s*SSID\s*:\s*(.+)$') { $ssid = $Matches[1].Trim(); break }
    }
    if (-not $name -or -not $ssid) { return $null }
    return [pscustomobject]@{ Interface = $name; Ssid = $ssid }
}

# 只取当前 WiFi 网卡的 IPv4，避免 Docker、VPN 或虚拟网卡的地址被误用。
function Get-WifiLanIp([string]$InterfaceName) {
    $addresses = Get-NetIPAddress -InterfaceAlias $InterfaceName -AddressFamily IPv4 -ErrorAction SilentlyContinue |
        Where-Object { $_.IPAddress -notlike '169.254.*' -and $_.PrefixOrigin -ne 'WellKnown' }
    return $addresses | Select-Object -First 1 -ExpandProperty IPAddress
}

function Escape-CString([string]$Value) {
    return $Value.Replace('\', '\\').Replace('"', '\"')
}

function Write-GeneratedNetworkConfig([object]$Profile, [string]$ProfileName, [string]$LanIp) {
    $broker = "mqtt://${LanIp}:$brokerPort"
    $body = @(
        '/* Generated by scripts/start_dev.ps1. Do not edit: select a network and run again. */',
        '#pragma once',
        "#define ACTIVE_NETWORK_PROFILE `"$(Escape-CString $ProfileName)`"",
        "#define LOCAL_WIFI_SSID `"$(Escape-CString $Profile.ssid)`"",
        "#define LOCAL_WIFI_PASSWORD `"$(Escape-CString $Profile.password)`"",
        "#define LOCAL_MQTT_BROKER_URI `"$broker`""
    )
    foreach ($project in $edgeProjects) {
        $target = Join-Path $project 'main\generated_network_config.h'
        Set-Content -LiteralPath $target -Value $body -Encoding utf8
    }
    return $broker
}

function Start-DevService([string]$Name, [string]$WorkDir, [string]$Exe, [string]$Arguments) {
    $logs = Join-Path $backend 'logs'
    [void][IO.Directory]::CreateDirectory($logs)
    $record = Join-Path $backend "data/dev-process-$Name.json"
    if (Test-Path -LiteralPath $record) {
        $owner = Get-Content -Raw -LiteralPath $record | ConvertFrom-Json
        $existing = Get-Process -Id $owner.id -ErrorAction SilentlyContinue
        if ($existing -and $existing.StartTime.ToUniversalTime().Ticks.ToString() -eq $owner.started) {
            Write-Host "  $Name 已启动"
            return
        }
    }
    $options = @{
        FilePath = $Exe; ArgumentList = $Arguments; WorkingDirectory = $WorkDir
        PassThru = $true; WindowStyle = 'Hidden'
        RedirectStandardOutput = Join-Path $logs "$Name.out.log"
        RedirectStandardError = Join-Path $logs "$Name.err.log"
    }
    $process = Start-Process @options
    @{ id=$process.Id; started=$process.StartTime.ToUniversalTime().Ticks.ToString(); executable=(Get-Item -LiteralPath $Exe).FullName } |
        ConvertTo-Json | Set-Content -LiteralPath $record -Encoding utf8
}

function Write-Step([string]$Text) {
    Write-Host ''
    Write-Host "  $Text" -ForegroundColor Cyan
}

# ===============================================================
#                          主流程
# ===============================================================

Write-Host ''
Write-Host '  =====================================================' -ForegroundColor DarkCyan
Write-Host '        植物养护系统 · 开发环境一键启动' -ForegroundColor Cyan
Write-Host '  =====================================================' -ForegroundColor DarkCyan

# ---------------------- 网络档案与边缘端配置 ----------------------
if (-not (Test-Path $networkProfilesFile)) {
    Write-Host "  X 找不到本机网络档案: $networkProfilesFile" -ForegroundColor Red
    Write-Host "    请复制模板后填写密码: Copy-Item '$networkProfilesExample' '$networkProfilesFile'" -ForegroundColor Yellow
    exit 1
}
try {
    $networkProfiles = Get-Content -LiteralPath $networkProfilesFile -Raw -Encoding UTF8 |
        ConvertFrom-Json -ErrorAction Stop
} catch {
    Write-Host "  X 网络档案 JSON 无法读取: $($_.Exception.Message)" -ForegroundColor Red
    exit 1
}
if (-not $NetworkProfile) {
    Write-Host ''
    Write-Host '  请选择本次要烧录给两块 ESP32 的网络:' -ForegroundColor Cyan
    $profileNames = @($networkProfiles.PSObject.Properties.Name)
    for ($i = 0; $i -lt $profileNames.Count; $i++) {
        $name = $profileNames[$i]
        $ssid = $networkProfiles.PSObject.Properties[$name].Value.ssid
        Write-Host ("    [{0}] {1} - {2}" -f ($i + 1), $name, $ssid)
    }
    $choice = (Read-Host '  输入编号或档案名称').Trim()
    if ($choice -match '^\d+$') {
        $index = [int]$choice - 1
        $NetworkProfile = if ($index -ge 0 -and $index -lt $profileNames.Count) {
            $profileNames[$index]
        } else { '' }
    } elseif ($networkProfiles.PSObject.Properties[$choice]) {
        $NetworkProfile = $choice
    } else {
        $NetworkProfile = ''
    }
}
if (-not $NetworkProfile -or -not $networkProfiles.PSObject.Properties[$NetworkProfile]) {
    Write-Host '  X 网络档案无效，启动已取消。' -ForegroundColor Red
    exit 1
}
$profile = $networkProfiles.PSObject.Properties[$NetworkProfile].Value
if (-not $profile.ssid -or -not $profile.password) {
    Write-Host "  X 档案 '$NetworkProfile' 未填写 SSID 或密码，启动已取消。" -ForegroundColor Red
    exit 1
}
$wifi = Get-CurrentWifi
if (-not $wifi) {
    Write-Host '  X 未检测到已连接的 WiFi；请先在 Windows 中连接目标网络。' -ForegroundColor Red
    exit 1
}
if ($wifi.Ssid -ne $profile.ssid) {
    Write-Host "  X 当前 WiFi 是 '$($wifi.Ssid)'，但选择的是 '$($profile.ssid)'。" -ForegroundColor Red
    Write-Host '    后端不能替 Windows 切换网络；请先切好 WiFi，再重新双击启动脚本。' -ForegroundColor Yellow
    exit 1
}
$lanIp = Get-WifiLanIp $wifi.Interface
if (-not $lanIp) {
    Write-Host "  X 未能从 WiFi 网卡 '$($wifi.Interface)' 取得 IPv4 地址，启动已取消。" -ForegroundColor Red
    exit 1
}
$brokerUri = Write-GeneratedNetworkConfig $profile $NetworkProfile $lanIp
Write-Host "  OK 网络档案: $NetworkProfile / $($profile.ssid)" -ForegroundColor Green
Write-Host "  OK 已生成两块 ESP32 的网络配置，MQTT: $brokerUri" -ForegroundColor Green

# ------------------------- [0] 环境自检 -------------------------
Write-Step '[0/4] 检查运行环境 ...'

if (-not (Test-Path $pyExe)) {
    Write-Host "  X 找不到后端虚拟环境: $pyExe" -ForegroundColor Red
    Write-Host '    补救: cd backend ; python -m venv .venv ; .venv\Scripts\pip install -r requirements.txt' -ForegroundColor Yellow
    exit 1
}
Write-Host "  OK Python  : $pyExe" -ForegroundColor Green

if (-not $nodeDir) {
    Write-Host '  X 没找到 Node 20 或更高版本，无法启动 Vite 6。' -ForegroundColor Red
    Write-Host "    已检查目录: $($nodeCandidates -join '; ')" -ForegroundColor Yellow
    Write-Host '    安装 Node 20+ 并加入 PATH 后，重新运行本脚本。' -ForegroundColor Yellow
    exit 1
}
$nodeVer = & (Join-Path $nodeDir 'node.exe') -v
Write-Host "  OK Node    : $nodeVer" -ForegroundColor Green

if (-not (Test-Path (Join-Path $frontend 'node_modules'))) {
    Write-Host '  X 前端依赖还没装' -ForegroundColor Red
    Write-Host "    补救: cd `"$frontend`" ; npm install --registry=https://registry.npmmirror.com" -ForegroundColor Yellow
    exit 1
}
Write-Host '  OK 前端依赖: 已安装' -ForegroundColor Green

# 让后面开出来的 cmd 窗口也优先用 Node 22
$env:PATH = "$nodeDir;$env:PATH"

Push-Location $backend
try {
    & $pyExe -m scripts.provision_access
    if ($LASTEXITCODE -ne 0) { throw "本机访问密钥初始化失败" }
} finally { Pop-Location }
if (-not $NoBroker) {
    $env:MQTT_HOST = $lanIp
    # Select this installation's backend identity even if .env names an external broker.
    $env:PLANT_LOCAL_BROKER = '1'
}
Write-Host '  网页登录密钥位于 backend/data/access.local.json（operator 可控制，viewer 只读）'
# ------------------------- [1] MQTT broker -------------------------
if ($NoBroker) {
    Write-Step '[1/4] MQTT broker: 已跳过 (-NoBroker)'
}
elseif (Test-Listening $brokerPort) {
    Assert-OwnedListener broker $brokerPort $lanIp
    Write-Step "[1/4] MQTT broker: 端口 $brokerPort 已在运行, 跳过"
}
else {
    Write-Step "[1/4] 启动 MQTT broker (监听 ${lanIp}:$brokerPort) ..."
    Start-DevService broker $backend $pyExe "-m scripts.dev_broker --host $lanIp --port $brokerPort"
    if (Wait-Listening $brokerPort 25) {
        Write-Host "  OK broker 已就绪 (板子连 mqtt://<本机IP>:$brokerPort)" -ForegroundColor Green
    }
    else {
        throw 'MQTT 启动失败，请检查 backend/logs/broker.err.log'
    }
}

# ------------------------- [2] 后端 -------------------------
if (Test-Listening $backendPort) {
    Assert-OwnedListener backend $backendPort '127.0.0.1'
    Write-Step "[2/4] 后端: 端口 $backendPort 已在运行, 跳过"
}
else {
    Write-Step "[2/4] 启动后端 uvicorn (127.0.0.1:$backendPort) ..."
    Start-DevService backend $backend $pyExe "-m uvicorn app.main:app --host 127.0.0.1 --port $backendPort"
    if (Wait-Listening $backendPort 45) {
        Write-Host '  OK 后端已就绪' -ForegroundColor Green
    }
    else {
        throw '后端启动失败，请检查 backend/logs/backend.err.log'
    }
}

# ------------------------- [3] 模拟设备(可选) -------------------------
if ($WithSim) {
    Write-Step '[3/4] 启动模拟设备 (每 3 秒造一条数据) ...'
    Start-DevService simulator $backend $pyExe "-m scripts.sim_device --interval 3"
    Start-Sleep -Seconds 2
}
else {
    Write-Step '[3/4] 模拟设备: 未启用 (加 -WithSim 可让没硬件时也有数据)'
}

# ------------------------- [4] 前端 -------------------------
$bind = if ($Lan) { '0.0.0.0' } else { '127.0.0.1' }
if (Test-Listening $frontendPort) {
    Assert-OwnedListener frontend $frontendPort $bind
    Write-Step "[4/4] 前端: 端口 $frontendPort 已在运行, 跳过"
}
else {
    Write-Step "[4/4] 启动前端 Vite ($frontendPort) ..."
    Start-DevService frontend $frontend (Join-Path $nodeDir 'node.exe') "node_modules/vite/bin/vite.js --host $bind --strictPort"
    if (Wait-Listening $frontendPort 90) {
        Write-Host '  OK 前端已就绪' -ForegroundColor Green
    }
    else {
        throw '前端启动失败，请检查 backend/logs/frontend.err.log'
    }
}

# ------------------------- 结果 -------------------------
$url   = "http://127.0.0.1:$frontendPort"

Write-Host ''
Write-Host '  =====================================================' -ForegroundColor DarkCyan
Write-Host '   启动完成 —— 把下面这个地址粘到浏览器里:' -ForegroundColor Green
Write-Host ''
Write-Host "          $url" -ForegroundColor Yellow
Write-Host ''
if ($Lan -and $lanIp) {
    Write-Host "   手机/平板(需同一个 WiFi): http://${lanIp}:$frontendPort" -ForegroundColor DarkGray
    if (-not $NoBroker) {
        Write-Host "   ESP32 要连的 broker     : mqtt://${lanIp}:$brokerPort" -ForegroundColor DarkGray
    }
}
Write-Host "   后端接口文档            : http://127.0.0.1:$backendPort/docs" -ForegroundColor DarkGray
Write-Host ''
Write-Host '   下一步：请重新编译并烧录两块板（网络已写入待编译配置）:' -ForegroundColor Yellow
Write-Host '   1) edge\esp32s3_plant_edge     → idf.py -p COMx build flash' -ForegroundColor DarkGray
Write-Host '   2) edge\esp32cam_vision_edge   → idf.py -p COMy build flash' -ForegroundColor DarkGray
Write-Host '  =====================================================' -ForegroundColor DarkCyan
Write-Host ''
Write-Host '   停止全部服务: 双击 stop_dev.bat' -ForegroundColor DarkGray
Write-Host ''

if (-not $NoBrowser) {
    Start-Process $url
}
